"""原件写了合计的，记进账的应收应付就等于它（#5273）。为什么：样单上的 21 读成 27，票面 546 悄悄记成 702。

合计让账本自己算，这里只比、只摊。自动摊只管最平常的：纸上写明的优惠、另加的税，摊进各行单价。别的一律停下来，只问每行实际多少钱。
不用账本的整单优惠栏：退几件、拒收几件时它不跟着减。税要不要单列由“进项税单独分”那条管（#5271），这里不写税行。"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Awaitable, Callable

from .native_direct import ROUNDING_TAIL, NeedsAnswer


def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), ROUND_HALF_UP)


def _spread(parts: list[Decimal], total: Decimal) -> list[Decimal]:
    """按各行的钱把 ``total`` 分到各行，到分；尾差落在最大那行。"""
    money = [_cents(value * total / sum(parts)) for value in parts]
    money[money.index(max(money))] += total - sum(money)
    return money


def included(doc, *, managed=False):
    if managed and not (doc.get("taxes_and_charges") or "").startswith("增值税 "):
        return False
    rows = doc.get("taxes") or []
    return bool(rows) and all(row.get("included_in_print_rate") and row.get("charge_type") == "On Net Total" for row in rows)


async def settle_total(erp, request, doc: dict[str, Any], tried: Callable[[dict[int, float]], Awaitable[list[float]]], *,
                       link: str, early: bool) -> tuple[Decimal | None, str, dict[int, float]]:
    """回（票面该付的数，没写合计也没写优惠、税、行金额的是空；写进备注的一句；改了单价的行 {第几行: 原价}）。

    ``tried`` 把货单交账本存草稿算一遍再退回，回［合计，各行金额…］；``early`` 是这几行订单早开过票。"""
    at = [next((index for index, line in enumerate(request.lines) if line.line and line.line == row.get(link)), same) for same, row in enumerate(doc["items"])]
    lines = [request.lines[index] for index in at]
    less, added, given = request.discount or Decimal(0), request.tax_added or Decimal(0), request.paper_total
    printed, own = [line.paper_amount for line in lines], [line.actual_amount for line in lines]
    if not any(line.qty for line in lines) or given is None and not (less or added) and not any(value is not None for value in [*printed, *own]):  # 一件都没收下的没有应付，不核
        return None, "", {}
    doc["grand_total"], *_ = await tried({})
    total, rates = Decimal(str(doc["grand_total"])), [Decimal(str(row["rate"])) if line.rate is None else line.rate for row, line in zip(doc["items"], lines)]
    gross = [_cents(rate * line.qty) for rate, line in zip(rates, lines)]
    level = sum(gross) + added - less  # 照纸上写的算，该付多少
    want = level if given is None else given
    # 行金额印成含税的：每行正好是加一个整数税率，各行加起来减优惠等于合计。只看加起来相等不够，数量读错时也相等。
    taxed = bool(added) and None not in printed and abs(sum(printed) - less - want) <= ROUNDING_TAIL and all(
        abs(paper - value * (100 + (round((paper / value - 1) * 100) if value else 0)) / 100) <= ROUNDING_TAIL and value <= paper for paper, value in zip(printed, gross))
    off = [f"第 {index + 1} 行“{line.item_name or line.item_code}”{float(line.qty):g} × {float(rate):g}，原件写的是 {float(paper):,.2f} 元" for index, line, rate, paper in zip(at, lines, rates, printed)
           if paper is not None and not taxed and all(abs(rate * qty - paper) > ROUNDING_TAIL for qty in (line.qty, line.qty + line.rejected_qty))]
    closed = not off and abs(level - want) <= ROUNDING_TAIL  # 数都对、只是分不清该算在哪的，不退给读单重读：退回去它会改单价凑过去
    answered = [index for index, value in enumerate(own) if value is not None]
    if total == want and not answered and (closed or not off and not (less or added)):
        return total, "", {}
    selling, open_rows = link != "purchase_order_item", [index for index, line in enumerate(lines) if line.qty]
    if early or doc.get("taxes") and not included(doc):
        goods, bill = ("发货", "应收") if selling else ("收货", "应付")
        raise NeedsAnswer(f"这张有优惠、另加的税，或者和票面对不上（票面 {float(want):,.2f} 元，照订单算 {float(total):,.2f} 元），" + ("订单上早开过票" if early else "订单上另外算了税") + f"，分不清该算在哪。货单和{bill}都还没记。"
                          f"请到账本打开订单 {request.original}，点“创建”记这次的{goods}，再从那张单点“创建”开剩下的票；" + ("早开的那张多出来的，开一张红字冲掉。" if early else "")
                          + "都对到票面了，回来点“不入账”", code="numeric_closure_failed" if closed else "source_text_conflict")
    codes = [row["item_code"] for row in doc["items"]]
    services = {row["name"] for row in await erp.list("Item", fields=["name"], live=True, filters=[["name", "in", codes], ["is_stock_item", "=", 0]])}
    mixed = len({line.kind == "service" if line.new_item else code in services for line, code in zip(lines, codes)}) > 1
    rate = round(added * 100 / sum(gross)) if sum(gross) else 0
    # 优惠、税怎么分到各行分得清：各行印了含税的；没有优惠和税（只差几分尾差）；或者全是货、全是服务，税又是一个整数税率。
    clear = taxed and not (less and mixed) or not (less or added) or not mixed and (len(lines) == 1 or abs(added - sum(gross) * rate / 100) <= ROUNDING_TAIL)
    odd = bool(less or added) and any(line.rejected_qty for line in lines)  # 优惠、税多半连拒收的一起算的，合格的该摊多少说不清
    settled = (answered == open_rows and given is not None and sum(own[index] for index in open_rows) == given) if answered else (
        closed and clear and not odd and 0 < want and less < sum(gross) + added)
    if not settled:
        paths, base = [f"/lines/{at[index]}/actual_amount" for index in open_rows], [gross[index] for index in open_rows]
        fills, shown = {}, None not in printed and sum(printed) == given
        if given and any(base) and (shown or clear and not mixed) and not any(line.rejected_qty for line in lines):  # 有拒收的，合计多半把拒收的也算进去了；分不清各行多少的，不替他分
            fills["照合计付", given] = [printed[index] for index in open_rows] if shown else _spread(base, given)
        if clear and any(base) and level > 0 and (closed or not odd) and ("照合计付", level) not in fills:
            fills["照各行付", level] = _spread(base, level)
        said = f"各行加起来 {float(sum(gross)):,.2f} 元" + "".join(f"，{word} {float(value):,.2f} 元" for word, value in (("另加税", added), ("减优惠", less)) if value)
        raise NeedsAnswer("；".join([*off, said + (f"，原件写的合计是 {float(given):,.2f} 元" if given is not None else "")]) + ("。加起来是对的，分不清优惠、税该算在哪几行：" if closed else "。数量、单价读错了就改；没读错，就") + "填每行实际多少钱（连税、减掉优惠以后的），加起来等于合计",
                          code="numeric_closure_failed" if closed else "source_text_conflict", asks=[*paths, "/paper_total"], owner_answers={
                              f"{word} {float(value):,.2f} 元": {"field_updates": {**dict(zip(paths, map(float, money))), "/paper_total": float(value)}} for (word, value), money in fills.items()})
    if want - total > ROUNDING_TAIL and any(line.line for line in lines):  # 比订单贵，账本当超额开票拦，说的是“像是记过”
        raise NeedsAnswer(f"这张比订单上的价贵 {float(want - total):,.2f} 元（另加了税，或者多收了）。先把订单的单价改成这张的，再回来点；不是这张订单的，把订单清空")
    money, was = [value or Decimal(0) for value in own] if answered else _spread(printed if taxed else gross, want), {}
    for index, (row, line, value) in enumerate(zip(doc["items"], lines, money)):
        if line.qty and value != _cents(Decimal(str(row["rate"])) * line.qty):
            was[index], row["rate"] = float(rates[index]), float(round(value / line.qty, 9))
    doc["grand_total"], *_ = await tried(was)
    if Decimal(str(doc["grand_total"])) != want:
        raise NeedsAnswer(f"票面是 {float(want):,.2f} 元，账本照着算出来是 {doc['grand_total']:,.2f} 元，没有记。请到账本里照原件办，办完回来点“不入账”")
    return want, "照老板填的每行实际多少钱记" if answered else "，".join(filter(None, (
        less and f"整单优惠 {float(less):g} 元，已摊进各行", added and f"票上另加的税 {float(added):g} 元已算进单价", want != level and f"尾差 {float(level - want):g} 元照原件合计"))), was
