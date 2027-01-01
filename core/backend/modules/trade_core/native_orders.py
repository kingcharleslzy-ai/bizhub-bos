"""客户订单、采购订单：新的记一张；后来的话（改数量、改单价、加一样、不要了）改原来那张，不多出一张。

为什么（#4807 第三步）：订单多半边谈边改，每说一句就多一张单，发货就对不上了。改行、关单用账本自带的“更新明细”“关闭订单”，
这里只把一句话对到原单的哪几行，写清改前改后，账本会拒的先用人话说出来。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from .native_direct import NeedsAnswer, carry_out, draft, new_masters, order_marks, same_party

# 目标单 →（交期栏，已办数量栏，怎么说已办的）
ORDERS = {"Sales Order": ("delivery_date", "delivered_qty", "发了"), "Purchase Order": ("schedule_date", "received_qty", "到了")}


def finish_order(request, doc: dict[str, Any], *, target: str, day: str) -> str:
    """拼好的货行补成订单：下单日、交期、客户订单号。回给人看的一句（没写交期的）。"""
    due, *_ = ORDERS[target]
    dates = [str(line.due_date or request.due_date or day) for line in request.lines]
    if min(dates) < day:
        raise NeedsAnswer(f"交期 {min(dates)} 比下单日 {day} 还早，看一眼是哪个写错了，改对再入账")
    for row, date in zip(doc["items"], dates, strict=True):
        row[due] = date
    doc.update({"transaction_date": day, due: max(dates), **({"po_no": request.voucher} if target == "Sales Order" else {})})
    return "" if request.due_date or all(line.due_date for line in request.lines) else f"原件没写交期，先按下单日 {day} 记，不算{'客户' if target == 'Sales Order' else '跟供应商'}定的"


def compare(request, order: dict[str, Any], *, target: str, applied: bool = False) -> tuple[list[dict[str, Any]], list[Any], list[str]]:
    """这次说的和原单逐行比：回（留下的行和要改的栏，原单上没有的行，给人看的改前改后）。没提到的行不动。

    ``applied`` 是这条消息已经改过这张订单：说不要的那一样，单上本来就该没有了。"""
    due, done, did = ORDERS[target]
    rows = {row["name"]: row for row in order["items"]}
    edits: dict[str, dict[str, Any]] = {name: {} for name in rows}
    fresh, shown = [], []
    agreed = request.paper_total is not None and request.paper_total == Decimal(str(order["grand_total"]))  # 合计没变、优惠摊进过单价的，原件上还是原价，不算改价（#5273）
    for line in request.lines:
        what = line.item_name or line.item_code
        # 客户的订单写了行号、批次的，同一样货会分几行几批，只按这两样认。
        hits = [row for row in rows.values() if (row["name"] == line.line if line.line else line.customer_line == (
            row.get("bizhub_customer_order_line") or "", row.get("bizhub_customer_delivery_batch") or "") if any(line.customer_line) else
            row["item_code"] == (line.item_code or line.item_name))]
        if not hits and line.qty and not line.line:
            fresh.append(line)
            continue
        if not hits and line.qty == 0 and applied:
            continue
        if len(hits) != 1:
            raise NeedsAnswer(f"订单 {order['name']} 上" + (f"“{what}”有好几行，分不清改哪一行" if hits else f"没有“{what}”")
                              + "，没有改。请到账本的这张订单上改，改完回来点“不入账”")
        row = hits[0]
        what, sent = row.get("item_name") or row["item_code"], Decimal(str(row.get(done) or 0))
        if line.uom and line.uom != row["uom"]:
            raise NeedsAnswer(f"“{what}”订单 {order['name']} 上按“{row['uom']}”算，这次写的是“{line.uom}”，把数量和单位改成订单上的再入账")
        if line.qty is not None and line.qty < sent:
            raise NeedsAnswer(f"“{what}”已经{did} {sent.normalize():f}，不能改成 {line.qty.normalize():f}。剩下的不要了，就把数量改成 {sent.normalize():f}")
        edits[row["name"]] = {name: value for name, value in (("qty", line.qty), ("rate", line.rate)) if value is not None and value not in {Decimal(str(row[key] or 0)) for key in (name, *(["price_list_rate"] if agreed and name == "rate" else []))}}
        date = line.due_date or request.due_date
        if date and str(date) != str(row[due]):
            edits[row["name"]][due] = str(date)
    for name, row in rows.items():  # 只说了整单的交期：没办完的行都跟着改
        if request.due_date and not request.lines and Decimal(str(row.get(done) or 0)) < Decimal(str(row["qty"])) and str(request.due_date) != str(row[due]):
            edits[name][due] = str(request.due_date)
    for name, edit in edits.items():
        row = rows[name]
        if edit.get("qty") == 0:
            shown.append(f"“{row.get('item_name') or row['item_code']}”不要了（原来 {Decimal(str(row['qty'])).normalize():f} {row['uom']}）")
        elif edit:
            shown.append(f"“{row.get('item_name') or row['item_code']}”" + "、".join(
                f"{label} {row[key] if key == due else format(Decimal(str(row[key])).normalize(), 'f')} → {edit[key] if key == due else format(edit[key].normalize(), 'f')}"
                for key, label in (("qty", "数量"), ("rate", "单价"), (due, "交期")) if key in edit))
    kept = [{"docname": name, **{key: value if key == due else float(value) for key, value in edit.items()}}
            for name, edit in edits.items() if edit.get("qty") != 0]
    return kept, fresh, shown + [f"加一样“{line.item_name or line.item_code}”{line.qty.normalize():f}" for line in fresh]


async def which(erp, request, *, target: str, company: str, party: str | None) -> tuple[str, str]:
    """要改的是哪张，回（订单号，给人看的一句）。选了的照选的，和写着的订单号对不上才停；没选的，写了订单号的认订单号，
    没写的，这家只有一张没办完、说的货都在上面，才认它；还有别的也对得上，或者只说整张不要了，停下来问。"""
    field, chosen = "customer" if target == "Sales Order" else "supplier", request.original
    if chosen and erp.replica_identity:
        return chosen, ""
    if chosen:
        party = (await erp.get(target, chosen, live=True)).get(field)
    number, codes = "po_no" if target == "Sales Order" else "name", {line.item_code for line in request.lines}
    rows = await erp.list(target, live=True, order_by="transaction_date desc", fields=[
        "name", "transaction_date", f"{number} as number", f"`tab{target} Item`.item_code as item_code"], filters=[
        ["company", "=", company], [field, "=", party], ["docstatus", "=", 1], ["status", "not in", ["Closed", "On Hold", "Completed"]]]) if party else []
    open_ones = {row["name"]: f"{row['name']}（{row['transaction_date']}{'，客户订单号 ' + row['number'] if number == 'po_no' and row['number'] else ''}）" for row in rows}
    quoted = {row["name"] for row in rows if request.voucher and request.voucher in (row["name"], row["number"])}
    fits = quoted or {row["name"] for row in rows if row["item_code"] in codes} or set(open_ones)
    if chosen and quoted <= {chosen}:
        return chosen, ""
    if not chosen and len(fits) == 1 and (quoted or len(open_ones) == 1 and codes and codes <= {row["item_code"] for row in rows}):
        return fits.pop(), "" if quoted else "没写是哪张，这家只有这一张没办完的。"
    if not fits:
        raise NeedsAnswer("这是改一张已有的订单，没认出是哪张。在下面选上那张再入账；那张自己也还等着点的，先去把它记了，再回来选",
                          code="formal_relation_ambiguous")
    raise NeedsAnswer("这是改一张已有的订单，" + (f"选的是 {chosen}，写的订单号却是另一张的" if chosen else "没写是哪张")
                      + f"，这家没办完的有 {'、'.join(open_ones.values())}。在下面选上是哪张再入账", code="formal_relation_ambiguous")


async def change(erp, request, *, target: str, company: str, party: str | None, said: str | None, preview: bool, grant: bool, linked: list[str]) -> tuple[str, bool, str, list[str]]:
    """改原来那张。回（订单号，账上是不是早就这样了，给人看的改前改后，加的那几样里用了账上价的）。只改说到的几行，提交交账本自带的更新明细、关闭订单。

    ``linked`` 是这条消息已经挂着的订单：改过一次的，再来还是那张。"""
    due, done, did = ORDERS[target]
    applied, found = not request.original and len(linked) == 1 or request.original in linked, ""
    if applied:
        request.original = request.original or linked[0]
    else:
        request.original, found = await which(erp, request, target=target, company=company, party=party)
    order = await erp.get(target, request.original, live=True)
    name, field = order["name"], "customer" if target == "Sales Order" else "supplier"
    if order.get("company") != company or order.get("docstatus") != 1:
        raise NeedsAnswer(f"{name} 不是本公司已入账的订单，请核对是哪一张")
    same_party(said, order, field)
    if request.action != "cancel" and not request.lines and not request.due_date:  # 没说要改什么：同一张再送一次，只补挂图和消息
        return name, True, "", []
    if order["status"] == "Closed" and (request.action == "cancel" or request.lines and not any(line.qty != 0 for line in request.lines)):
        return name, True, "", []
    if order["status"] in ("Closed", "On Hold"):
        raise NeedsAnswer(f"订单 {name} 已经关掉或暂停了，不能再改。要接着做，先到账本里把它重新打开")
    kept, fresh, shown = ([], [], []) if request.action == "cancel" else compare(request, order, target=target, applied=applied)
    if request.action != "cancel" and not shown:
        return name, True, "", []
    actions = []
    if not kept and not fresh:  # 整张不要了，或者每一样都不要了
        sent = "、".join(f"“{row.get('item_name') or row['item_code']}”{Decimal(str(row[done])).normalize():f}" for row in order["items"] if row.get(done))
        shown = ["整张不要了，关掉它" + (f"；已经{did}的 {sent} 不动，剩下的不再办" if sent else "")]
        actions = [{"op": "close_order", "doctype": target, "name": name}]
    else:
        rows = []
        if fresh:
            doc, masters = await draft(erp, request.model_copy(update={"lines": fresh}), target=target, company=company,
                                       party=order[field], day=str(order["transaction_date"]))
            actions = new_masters(f"{name}:{order['modified']}", masters)
            rows = [{**{key: row[key] for key in ("item_code", "qty", "rate", "uom", "conversion_factor", "warehouse") if row.get(key) is not None},
                     "description": line.item_name or line.item_code, **order_marks(line, row.get("item_name")), due: str(line.due_date or request.due_date or order[due])}
                    for line, row in zip(fresh, doc["items"], strict=True)]
            shown[-len(fresh):] = [f"{text}，单价 {row['rate']:g}" + ("（原件没写，用的是账上的）" if line.rate is None else "")
                                   for text, line, row in zip(shown[-len(fresh):], fresh, rows, strict=True)]
        actions.append({"op": "order_items", "doctype": target, "name": name, "items": [*kept, *rows], "allow_structural": True,
                        "expected_modified": str(order["modified"])})
        actions.append({"op": "verify", "doctype": target, "name": name, "rows": [
            {"table": "items", "index": index, "values": {key: row[key] for key in ("qty", "rate", due) if key in row}}
            for index, row in enumerate([*kept, *rows])]})
    told = "；".join(shown)
    actions.append({"op": "comment", "doctype": target, "name": name, "note": f"照后来的消息改：{told}"})
    if grant:
        await carry_out(erp, [name, str(order["modified"]), told], actions, preview=preview)
    return name, False, f"{found}这是改订单 {name}：{told}" + ("。没提到的行不动" if kept or fresh else ""), [text for text in shown if "用的是账上的" in text]
