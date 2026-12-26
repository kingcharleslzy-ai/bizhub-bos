"""客户退货、折让：没写原单号的按客户和货品找回原单；应收记在原单上减，货到没到分开办。

为什么（#4807 第三步）：退货单上多半不写当初是哪张发货单；客户说要退、货还在路上时，应收要先减，货到了再入库，不能减两次。
单据、映射、收款对账全用账本自带的，这里只找原单、算这次还该减多少。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from .native_direct import NeedsAnswer, pinned

DUE = "sales-watch:return_goods_due"  # “待收退货实物”待办的编号


async def settle(erp, request, original: dict[str, Any] | None, *, source: str, company: str, party: str):
    """认准原单（退货是发货单，折让是应收单）和原单行，回（补好的请求，原单，给人看的一句）。退货再问清货到了没有。"""
    known, told = bool(original) and pinned(erp, request, original), ""
    if not known and (quoted := (request.original_quoted or "").strip()):
        booked = await _booked(erp, party, quoted)
        if not booked:
            # 为什么（#4795 走查）：退货单写着 CK-1225-01，那张还停着没记，照客户和货品找就挂到了另一张发货上，应收和余量都退错。
            raise NeedsAnswer(f"原件上写的原单号 {quoted}，账上没有。那张还没记的，先把它记上再回来点；"
                              "已经记过、只是账上没写这个号的，在下面选上是哪张再入账", code="formal_relation_ambiguous")
        if booked.get(source):  # 号对得上的就是它，不用再按货品猜；行按这张重新认
            known, request = True, request.model_copy(update={
                "original": booked[source], "lines": [line.model_copy(update={"line": None}) for line in request.lines]})
            original = await erp.get(source, request.original, live=True)
    if not known or source == "Delivery Note" and not all(line.line for line in request.lines):
        request, told = await _find(erp, request, known, source=source, company=company, party=party)
        original = await erp.get(source, request.original, live=True)
    if original.get("company") != company or original.get("docstatus") != 1 or original.get("is_return"):
        raise NeedsAnswer(f"{request.original} 不是本公司已入账的{'应收单' if source == 'Sales Invoice' else '发货单'}，请核对是哪一张")
    if source == "Delivery Note" and not request.goods_received:
        raise NeedsAnswer(f"{told}还差一句：货退回来了没有？在下面选一下。到了，退货入库和减应收一起记；没到，先减应收，货到了再入库")
    return request, original, told


async def _booked(erp, party: str, number: str) -> dict[str, str]:
    """原件上抄的那个号是这家的哪张：发货单（账本单号或送货凭证号）、应收单、销售订单（账本单号或客户订单号）。对着几张的单号写空。"""
    booked = {}
    for doctype, columns in (("Delivery Note", ("name", "instructions")), ("Sales Invoice", ("name",)), ("Sales Order", ("name", "po_no"))):
        if rows := await erp.list(doctype, fields=["name"], live=True, filters=[["customer", "=", party], ["docstatus", "=", 1]],
                                  or_filters=[[column, "in", [number, f"凭证 {number}"]] for column in columns]):
            booked[doctype] = rows[0]["name"] if len(rows) == 1 else ""
    if "Sales Invoice" not in booked and booked.get("Delivery Note"):  # 折让单上写的多半是送货单号：认那次发货开的应收单
        names = {row["name"] for row in await erp.list("Sales Invoice", fields=["name"], live=True, filters=[
            ["docstatus", "=", 1], ["is_return", "=", 0], ["Sales Invoice Item", "delivery_note", "=", booked["Delivery Note"]]])}
        booked["Sales Invoice"] = names.pop() if len(names) == 1 else ""
    return booked


async def _find(erp, request, known: bool, *, source: str, company: str, party: str):
    """按客户和货品找原单和原单行；定死了是哪张的（``known``）只认行。几张都像、一张都没有，停下来问。"""
    allowance, chosen = source == "Sales Invoice", request.original
    if not known:  # 读单挑的那张只当建议，行也重新认
        request = request.model_copy(update={"original": None, "lines": [line.model_copy(update={"line": None}) for line in request.lines]})
    child, codes = f"`tab{source} Item`", sorted({line.item_code for line in request.lines if line.item_code})
    fields = ["name", "posting_date", *(f"{child}.{column} as {alias}" for column, alias in (
        ("name", "line"), ("item_code", "item_code"), ("qty", "qty"), ("uom", "uom"), ("rate", "rate"),
        *(() if allowance else (("returned_qty", "returned"), ("conversion_factor", "factor")))))]
    rows = await erp.list(source, live=True, order_by="posting_date desc, creation desc", fields=fields, filters=[
        ["company", "=", company], ["docstatus", "=", 1], ["is_return", "=", 0],
        ["name", "=", request.original] if request.original else ["customer", "=", party],
        *([[f"{source} Item", "item_code", "in", codes]] if codes else [])])

    def left(row: dict[str, Any]) -> Decimal:  # 已退数量账本按库存单位记，换回原单单位
        return Decimal(str(row["qty"])) - Decimal(str(row.get("returned") or 0)) / Decimal(str(row.get("factor") or 1))

    def takes(name: str):
        """这张单接得住这次的每一样：回认好行的明细；有一样接不住、分不清是哪行的回空。"""
        picked = []
        for line in request.lines:
            fit = [row for row in rows if row["name"] == name and line.line in (None, row["line"]) and line.item_code in (None, row["item_code"])
                   and line.uom in (None, "", row["uom"]) and (request.original or allowance or left(row) >= line.qty)]
            if not fit or len({row["rate"] for row in fit}) > 1:
                return None
            picked.append(line if allowance else line.model_copy(update={"line": fit[0]["line"]}))
        return picked if allowance or len({line.line for line in picked}) == len(picked) else None

    dates = {row["name"]: row["posting_date"] for row in rows}
    found = {name: lines for name in dates if (lines := takes(name)) is not None}
    if len(found) == 1 and chosen in (None, *found):
        (name, lines), = found.items()
        told = "" if request.original else f"原件没写原来是哪张，认的是{'应收单' if allowance else '发货单'} {name}（{dates[name]}）。"
        return request.model_copy(update={"original": name, "lines": lines}), told
    what = "应收单" if allowance else "发货单"
    if found:
        shown = "、".join(f"{name}（{dates[name]}）" for name in list(found)[:6])
        raise NeedsAnswer(f"原件没写原来是哪张，这家的这几张{what}都对得上：{shown}。"
                          + (f"看着是 {chosen}：是它就按原样入账，不是就在下面换一张" if chosen in found else "在下面选上是哪张再入账"),
                          code="formal_relation_ambiguous")
    names = "、".join(dict.fromkeys(line.item_name or line.item_code or "" for line in request.lines))
    remains = "、".join(f"{row['name']} 的“{row['item_code']}”还剩 {left(row).normalize():f} {row['uom']}" for row in rows[:6] if left(row) > 0)
    raise NeedsAnswer((f"没有一张{what}一次接得住这些：{remains}。核对数量和单位；分在几张上发的，就分几张退" if remains and not allowance else
                       f"账上没有给这家开过{what}" + (f"、上面有“{names}”的" if names else "") + "，核对客户和货品；当时没记的先补记"),
                      code="formal_relation_ambiguous")


async def overpaid(erp, invoice: dict[str, Any], amount: Decimal) -> list[tuple[str, Decimal, Decimal]]:
    """红字比原单没收的多时，先从哪几张收款单上撤下多少（收款单、原来挂多少、撤多少），撤下的留作预收。

    为什么（所有者 12-16“退货立刻就冲红 应收就减掉”）：账本规定红字超过原单没收的数就改成另挂，原单会照旧显示没付清；
    撤下来的留在收款单上，下一张应收自动抵。"""
    over, moved = (amount - Decimal(str(invoice["outstanding_amount"]))).quantize(Decimal("0.01")), []
    for row in await erp.list("Payment Entry", live=True, order_by="posting_date desc", filters=[
            ["docstatus", "=", 1], ["Payment Entry Reference", "reference_name", "=", invoice["name"]]],
            fields=["name", "`tabPayment Entry Reference`.allocated_amount as paid"]) if over > 0 else []:
        paid = Decimal(str(row["paid"]))
        moved.append((row["name"], paid, min(over, paid)))
        over -= moved[-1][2]
    if over > 0:
        raise NeedsAnswer(f"应收 {invoice['name']} 有一部分不是用收款单收的（比如日记账抵的），减多少要人看，没有记。请到账本的这张应收单上办，办完回来点“不入账”")
    return [row for row in moved if row[2]]


async def credit_for(erp, request, original: dict[str, Any], total: Decimal) -> tuple[dict[str, Any] | None, bool]:
    """退货要减的红字单：从原应收单生成、记在原单上。回（红字单，货是不是都到齐了）；没开过应收、上次已经先减过的不再开。

    说要退、货没到时先减过的，从原应收单的红字行上现算：到货时只补还没减的那一截。"""
    ahead, child = request.goods_received == "no", "`tabSales Invoice Item`"
    sold = {row["name"]: row for row in original["items"] if row["name"] in {line.line for line in request.lines}}

    async def lines_of(field: str, values: list[str], *, credit: int = 0) -> list[dict[str, Any]]:
        return await erp.list("Sales Invoice", live=True, filters=[
            ["docstatus", "=", 1], ["is_return", "=", credit], ["Sales Invoice Item", field, "in", values]],
            fields=["name", *(f"{child}.{name} as {alias}" for name, alias in (
                ("name", "line"), ("dn_detail", "dn_detail"), ("so_detail", "so_detail"), ("sales_invoice_item", "against"), ("qty", "qty")))]) if values else []

    rows = await lines_of("dn_detail", sorted(sold))
    rows += [row for row in await lines_of("so_detail", sorted(row["so_detail"] for row in sold.values() if row.get("so_detail")))
             if not row.get("dn_detail")]  # 发货前就按订单开好的应收，不带发货单行
    hits = [(line, row) for line in request.lines for row in rows
            if row.get("dn_detail") == line.line or not row.get("dn_detail") and row["so_detail"] == sold[line.line].get("so_detail")]
    if not hits:
        return None, True
    invoices = sorted({row["name"] for _, row in hits})
    if len(invoices) > 1 or len(hits) > len(request.lines):
        raise NeedsAnswer(f"这次退的货开在 {'、'.join(invoices)} 上，不止一处，分不清各减多少，没有记。请到账本的原应收单上办退货，办完回来点“不入账”")
    credits = await lines_of("sales_invoice_item", sorted({row["line"] for _, row in hits}), credit=1)
    back, complete = {}, True
    for line, row in hits:
        credited = -sum((Decimal(str(credit["qty"])) for credit in credits if credit["against"] == row["line"]), Decimal(0))
        returned = Decimal(str(sold[line.line].get("returned_qty") or 0)) / Decimal(str(sold[line.line].get("conversion_factor") or 1))
        if ahead and credited + line.qty > Decimal(str(row["qty"])):
            raise NeedsAnswer(f"“{line.item_name or sold[line.line]['item_code']}”在应收 {row['name']} 上已经减过 {credited.normalize():f}，"
                              f"只剩 {(Decimal(str(row['qty'])) - credited).normalize():f} 没减，核对这次的数量；是同一次退货就点“不入账”")
        back[row["line"]] = line.qty if ahead else max(Decimal(0), min(line.qty, returned + line.qty - credited))
        complete = complete and (not ahead and credited <= returned + line.qty)
    invoice = await erp.get("Sales Invoice", invoices[0], live=True)
    rates = {line.line: Decimal(str(sold[line.line].get("rate") or 0)) for line in request.lines}
    worth = sum(line.qty * rates[line.line] for line in request.lines) or Decimal(1)
    amount = abs(total) / worth * sum(back[row["line"]] * rates[line.line] for line, row in hits)
    if not amount:
        return None, complete
    return {"doctype": "Sales Invoice", "from": {"doctype": "Sales Invoice", "name": invoice["name"]},
            # 旧合计要清掉：账本重算之前先拿它比原单没收的数，照整张退的合计比，会把这张改成另挂、原单不减。
            "doc": {"update_outstanding_for_self": 0, "grand_total": 0, "rounded_total": 0},
            # 账本默认把整张应收都带进红字，这里只留这次退的那几行。
            "rows": [{"table": "items", "row": row["name"], **({"values": {"qty": -float(back[row["name"]])}} if back.get(row["name"]) else {"delete": True})}
                     for row in invoice["items"] if row["qty"]],
            "against": invoice["name"], "amount": amount, "moved": await overpaid(erp, invoice, amount)}, complete


async def allowance_for(erp, request, invoice: dict[str, Any]) -> dict[str, Any]:
    """折让：原应收单上减一笔，不动货，也不占以后退货的数量（账本按货品行算已退，这一行不写货品）。"""
    amount = request.allowance_total or sum(((line.qty or 0) * (line.allowance_rate or 0) for line in request.lines), Decimal(0))
    if not amount:
        raise NeedsAnswer("没看出少收多少：整单少收的填“一共少收”，按件让的填每件让多少")
    if amount > Decimal(str(invoice["grand_total"])):
        raise NeedsAnswer(f"应收 {invoice['name']} 一共才 {float(invoice['grand_total']):g} 元，不能少收 {float(amount):g} 元，请核对")
    if any(row["charge_type"] not in ("On Net Total", "Actual") for row in invoice.get("taxes") or []):
        raise NeedsAnswer(f"应收 {invoice['name']} 上的税费是分层算的，少收多少税要人看，没有记。请到账本的这张应收单上办，办完回来点“不入账”")
    first, each = invoice["items"][0], "、".join(
        f"{line.item_name or line.item_code or '货'} {line.qty.normalize():f} 件每件让 {line.allowance_rate.normalize():f}"
        for line in request.lines if line.qty and line.allowance_rate)
    return {"doctype": "Sales Invoice", "against": invoice["name"], "amount": amount, "moved": await overpaid(erp, invoice, amount), "doc": {
        "company": invoice["company"], "customer": invoice["customer"], "currency": invoice["currency"], "debit_to": invoice["debit_to"],
        "is_return": 1, "return_against": invoice["name"], "update_outstanding_for_self": 0, "update_stock": 0, "ignore_pricing_rule": 1,
        "items": [{"item_name": "折让", "description": each or "整单少收", "qty": -1, "rate": float(amount), "uom": first["uom"],
                   "conversion_factor": 1, "income_account": first["income_account"], "cost_center": first["cost_center"]}],
        # 说少收多少，说的是连税一共少收多少。
        "taxes": [{**{key: row.get(key) for key in ("charge_type", "account_head", "description", "rate", "cost_center")}, "included_in_print_rate": 1}
                  for row in invoice.get("taxes") or [] if row["charge_type"] == "On Net Total"]}}


async def credit_only(erp, request, original: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """只减应收、不动货：折让，或客户说要退、货还没到。回（红字单，给查重用的那张单的样子）。"""
    if request.record_type == "allowance":
        money = await allowance_for(erp, request, original)
        rows = [{"qty": -float(money["amount"])}]  # 折让行都是一行“折让”，按货品数量比会张张都像，只比金额
    else:
        rates = {row["name"]: Decimal(str(row["rate"])) for row in original["items"]}
        taxed = Decimal(str(original["grand_total"])) / Decimal(str(original["net_total"] or 1))
        money, _ = await credit_for(erp, request, original, taxed * sum(line.qty * rates[line.line] for line in request.lines))
        if not money:
            raise NeedsAnswer("原来那次发货没开过应收，没有可以先减的。等货到了，选“到了”再入账")
        rows = [{"item_code": line.item_code, "qty": -float(line.qty)} for line in request.lines]
    return money, {"customer": original["customer"], "grand_total": -float(money["amount"]), "items": rows}


def same_credit(doc: dict[str, Any], request) -> bool:
    """同一个凭证号已经减过的那张，和这次是不是一回事。"""
    if request.record_type == "allowance":
        wanted = request.allowance_total or sum(((line.qty or 0) * (line.allowance_rate or 0) for line in request.lines), Decimal(0))
        return abs(Decimal(str(doc["grand_total"]))) == wanted
    return sorted((row["item_code"], -Decimal(str(row["qty"]))) for row in doc["items"]) == sorted((line.item_code, line.qty) for line in request.lines)


def credit_text(request, money: dict[str, Any] | None) -> str:
    """应收怎么减，说给点的人听。"""
    if not money:
        return "应收不用再动（原来没开过，或者说要退的时候已经减过了）"
    back = sum(row[2] for row in money["moved"])
    return f"应收 {money['against']} 减 {float(money['amount']):g} 元" + (
        f"；这张收过款，多出来的 {float(back):g} 元留作这家客户的预收，下一张应收自动抵" if back else "")


async def follow_up(records, original: dict[str, Any], request, *, key: str, complete: bool) -> None:
    """说要退、货没到的挂一条待办；货到齐了把它关掉。用读单账号存取：谁来点都关得掉。"""
    from backend.config import settings

    mine = [["bizhub_todo_key", "like", f"{DUE}:{original['name']}:%"]]
    if request.goods_received == "no":
        number = f"{DUE}:{original['name']}:{key[-12:]}"
        if not await records.list("ToDo", fields=["name"], live=True, filters=[["bizhub_todo_key", "=", number]]):
            goods = "、".join(f"{line.item_name or line.item_code} {line.qty.normalize():f}" for line in request.lines)
            await records.insert("ToDo", {  # 和待审单一样派给老板
                "bizhub_todo_key": number, "allocated_to": await records._todo_recipient(roles=[settings.erpnext_owner_role]), "reference_type": "Delivery Note", "reference_name": original["name"], "description":
                f"对象：{original.get('customer_name') or original['customer']} {goods}\n原因：客户说要退，应收已经先减了，货还没到。到货后把退货单或照片发进来，就记退货入库，应收不会再减。"})
    elif complete:
        for row in await records.list("ToDo", fields=["name"], live=True, filters=[*mine, ["status", "=", "Open"]]):
            await records.update("ToDo", row["name"], {"status": "Closed"})
