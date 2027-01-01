"""客户退货、折让，和我们退给供应商的：没写原单号的按往来方和货品找回原单；应收应付记在原单上减，货到没到分开办。

为什么（#4807 第三步）：退货单上多半不写当初是哪张发货单；客户说要退、货还在路上时，应收要先减，货到了再入库，不能减两次。
单据、映射、收款对账全用账本自带的，这里只找原单、算这次还该减多少。"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from .native_direct import NeedsAnswer, book, filled, goods_of

DUE = "sales-watch:return_goods_due"  # “待收退货实物”待办的编号
# 每种原单怎么叫；退给供应商的货，买来就记费用、不管库存的没有收货单，原单是那张应付。
_CALLED = {"Delivery Note": "发货单", "Sales Invoice": "应收单", "Purchase Receipt": "收货单", "Purchase Invoice": "应付单"}


async def settle(erp, request, original: dict[str, Any] | None, *, source: str, company: str, party: str, messages=()):
    """认准原单（退货是发货单，折让是应收单，退给供应商是收货单或应付）和原单行，回（补好的请求，原单，给人看的一句）。退货再问清货到了没有。
    选了原单的照选的；原件写着号的以号为准，人点的除外。"""
    told = ""
    if not erp.replica_identity and (quoted := (request.original_quoted or "").strip()):
        booked = await _booked(erp, party, quoted, company=company, buying=source.startswith("Purchase"))
        if not booked:
            # 为什么（#4795 走查）：退货单写着 CK-1225-01，那张还停着没记，照客户和货品找就挂到了另一张发货上，应收和余量都退错。
            raise NeedsAnswer(f"原件上写的原单号 {quoted}，账上没有。那张还没记的，先把它记上再回来点；"
                              "已经记过、只是账上没写这个号的，在下面选上是哪张再入账", code="formal_relation_ambiguous")
        if booked.get(source) not in (None, "", request.original):  # 号对得上的就是它，不用再按货品猜；行按这张重新认
            request = request.model_copy(update={
                "original": booked[source], "lines": [line.model_copy(update={"line": None}) for line in request.lines]})
            original = await erp.get(source, request.original, live=True)
    if not request.original or source != "Sales Invoice" and not (erp.replica_identity and all(line.line for line in request.lines)):
        request, told = await _find(erp, request, source=source, company=company, party=party, messages=messages)
        original = await erp.get(source, request.original, live=True)
    if original.get("company") != company or original.get("docstatus") != 1 or original.get("is_return"):
        raise NeedsAnswer(f"{request.original} 不是本公司已入账的{_CALLED[source]}，请核对是哪一张")
    if source == "Delivery Note" and not request.goods_received:
        raise NeedsAnswer(f"{told}还差一句：货退回来了没有，还能不能卖？在下面选一下。到了，退货入库和减应收一起记，坏的放不良品仓；没到，先减应收，货到了再入库")
    return request, original, told


async def _booked(erp, party: str, number: str, *, company: str, buying: bool = False) -> dict[str, str]:
    """原件上抄的那个号是这家的哪张：发货单（账本单号或送货凭证号）、应收单、销售订单（账本单号或客户订单号）；退给供应商的看收货单、应付、采购订单。对着几张的单号写空。"""
    booked = {}
    for doctype, columns in (("Purchase Receipt", ("name", "supplier_delivery_note")), ("Purchase Invoice", ("name", "bill_no")), ("Purchase Order", ("name",))) if buying else (
            ("Delivery Note", ("name", "instructions")), ("Sales Invoice", ("name",)), ("Sales Order", ("name", "po_no"))):
        if rows := await erp.list(doctype, fields=["name"], live=True, filters=[["company", "=", company], ["supplier" if buying else "customer", "=", party], ["docstatus", "=", 1]],
                                  or_filters=[[column, "in", [number, f"凭证 {number}"]] for column in columns]):
            booked[doctype] = rows[0]["name"] if len(rows) == 1 else ""
    if "Sales Invoice" not in booked and booked.get("Delivery Note"):  # 折让单上写的多半是送货单号：认那次发货开的应收单
        names = {row["name"] for row in await erp.list("Sales Invoice", fields=["name"], live=True, filters=[
            ["company", "=", company], ["docstatus", "=", 1], ["is_return", "=", 0], ["Sales Invoice Item", "delivery_note", "=", booked["Delivery Note"]]])}
        booked["Sales Invoice"] = names.pop() if len(names) == 1 else ""
    return booked


async def _find(erp, request, *, source: str, company: str, party: str, messages=()):
    """没选原单的按客户和货品找，选了的只认行。几张都像、一张都没有，停下来问。"""
    allowance, role, what = source == "Sales Invoice", "supplier" if source.startswith("Purchase") else "customer", _CALLED[source]
    child, codes = f"`tab{source} Item`", sorted({line.item_code for line in request.lines if line.item_code})
    sold = []
    if source == "Delivery Note":
        facts = await erp.read_method("bizhub_erp.return_credits.origins", company=company, customer=party, codes=codes,
                                      names=[request.original] if request.original else [], messages=list(map(str, messages)))
        rows = [r for r in reversed(facts) if r["doctype"] == source]
        sold = sorted({r["name"] for r in facts if r["doctype"] == "Sales Invoice" and codes and
                       (r["left"] is None or r["left"] > 0)}) if not request.original else []
    else:
        fields = ["name", "posting_date", *(f"{child}.{column} as {alias}" for column, alias in (
            ("name", "line"), ("item_code", "item_code"), ("qty", "qty"), ("uom", "uom"), ("rate", "rate"),
            *((("returned_qty", "returned"), ("conversion_factor", "factor")) if source == "Purchase Receipt" else ())))]
        rows = await erp.list(source, live=True, order_by="posting_date desc, creation desc", fields=fields, filters=[
            ["company", "=", company], ["docstatus", "=", 1], ["is_return", "=", 0],
            ["name", "=", request.original] if request.original else [role, "=", party],
            *([[f"{source} Item", "item_code", "in", codes]] if codes else [])])

    def left(row: dict[str, Any]) -> Decimal:  # 已退数量账本按库存单位记，换回原单单位
        if source == "Delivery Note":
            return Decimal(str(row["left"]))
        return Decimal(str(row["qty"])) - Decimal(str(row.get("returned") or 0)) / Decimal(str(row.get("factor") or 1))

    unclear = {}

    def takes(name: str):
        """这张单接得住这次的每一样：回认好行的明细；有一样接不住、分不清是哪行的回空。"""
        picked = []
        for line in request.lines:
            fit = [row for row in rows if row["name"] == name and line.line in (None, row["line"]) and line.item_code in (None, row["item_code"])
                   and line.uom in (None, "", row["uom"])]
            if source == "Delivery Note" and any(row["left"] is None for row in fit):
                unclear[name] = "有旧退货没有认到原行，请先核对已退数量"
                return None
            # 指定了原单，即使已全退，也先交后面的查重判断是不是重送。
            fit = [row for row in fit if request.original or allowance or left(row) >= line.qty]
            if source == "Delivery Note" and len(fit) > 1:
                unclear[name] = "有多行同货，请指定退哪一行"
                return None
            if not fit or len({row["rate"] for row in fit}) > 1:
                return None
            picked.append(line if allowance else line.model_copy(update={"line": fit[0]["line"]}))
        return picked if allowance or len({line.line for line in picked}) == len(picked) else None

    dates = {row["name"]: row["posting_date"] for row in rows}
    found = {name: lines for name in dates if (lines := takes(name)) is not None}
    # 直接卖货的只有一张会减库存的销售单，没有发货单（#5251）：不说一声，会退到这家碰巧也有这货的那张发货上。
    if sold:
        raise NeedsAnswer(f"这些货直接记在销售单 {'、'.join(sold[:6])} 上卖过。退的是那张，请到账本的那张销售单上办退货，办完回来点“不入账”"
                          + (f"；退的是发货单上的，在下面选上是哪张再入账（{'、'.join(list(found)[:6])}）" if found else ""), code="formal_relation_ambiguous")
    if unclear:
        raise NeedsAnswer("；".join(f"发货单 {n} {why}" for n, why in list(unclear.items())[:6]), code="formal_relation_ambiguous")
    if len(found) == 1:
        (name, lines), = found.items()
        told = "" if request.original else f"原件没写原来是哪张，认的是{what} {name}（{dates[name]}）。"
        return request.model_copy(update={"original": name, "lines": lines}), told
    if found:
        shown = "、".join(f"{name}（{dates[name]}）" for name in list(found)[:6])
        raise NeedsAnswer(f"原件没写原来是哪张，这家的这几张{what}都对得上：{shown}。在下面选上是哪张再入账", code="formal_relation_ambiguous")
    names = "、".join(dict.fromkeys(line.item_name or line.item_code or "" for line in request.lines))
    remains = "、".join(f"{row['name']} 的“{row['item_code']}”还剩 {left(row).normalize():f} {row['uom']}" for row in rows[:6] if (source != "Delivery Note" or row["left"] is not None) and left(row) > 0)
    if role == "supplier" and not remains:
        raise NeedsAnswer(f"账上没有从这家进过{f'“{names}”' if names else '货'}的{what}，核对供应商和货品；进货那张当时没记的，先补记", code="formal_relation_ambiguous")
    raise NeedsAnswer((f"没有一张{what}一次接得住这些：{remains}。核对数量和单位；分在几张上的，就分几张退" if remains and not allowance else
                       f"账上没有给这家开过{what}" + (f"、上面有“{names}”的" if names else "") + "，核对客户和货品；开账以后发的、当时没记的先补记。"
                       # 为什么：开账只带进来一笔欠款和库存，没有发货单；照原来的话补一张发货再退，两样都冲回去，等于没退（#5047）。
                       + ("开账以前的应收没登记货品：只写一共少收多少元、不写货品，再发一次" if allowance else
                          f"开账以前发的别补记：发一句“给{party}少收多少元”，只写钱、不写货品，减在开账那笔应收上；货在“库存”页点“盘点”加回去；都办完，这张点“不入账”")),
                      code="formal_relation_ambiguous")


async def credit_for(erp, request, original: dict[str, Any], came: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """退货要减的红字单（退给供应商的减应付）。减哪张、减多少只在账本里算（扩展包 ``return_credits``，总管的卡也用它），这里只问和转述。
    ``came``：同一次记的退货单每行退的是哪一行，红字挂到那几行上。"""
    due = await _ask(erp, "credit_due", doctype=original["doctype"], received="yes" if request.goods_received in (None, "damaged") else request.goods_received, same=request.billed or "", lines=json.dumps([
        {"line": line.line, "qty": str(line.qty), "rate": None if line.rate is None else str(line.rate), "said": line.item_name} for line in request.lines]),
        hang=json.dumps({row: ["$goods", f"$goods.items.{came.index(row)}"] for row in came if row}))
    if loose := due.get("loose"):  # 是不是同一件事，账上看不出来，问一句
        said = {"same": f"是同一件事：撤掉 {'、'.join(loose)}，照原单退", "keep": "不是同一件事：两样都减"}
        why = "；".join(f"{_CALLED[red['doctype']]} {red['against']} 已经有一张红字 {name}，一共减了 {float(red['amount']):.12g} 元，没写减的是哪一行" for name, red in loose.items()) + "。和这次退的是不是同一件事？在“先记的那一笔”里选好再入账"
        raise NeedsAnswer(why, code="formal_relation_ambiguous", identity={"doctype": next(iter(loose.values()))["doctype"], "billed": said, "defaults": {"/billed": None}, "why": why},
                          owner_answers={text: filled(billed=name) for name, text in said.items()})
    return [{**bill, "doc": {**bill["doc"], **({"remarks": request.remarks} if request.remarks else {})}} for bill in due["credits"]]


async def _ask(erp, method: str, **values) -> dict[str, Any]:
    answer = await erp.read_method(f"bizhub_erp.return_credits.{method}", **values)
    if answer.get("ask"):
        raise NeedsAnswer(answer["ask"])
    return answer


async def allowance_for(erp, request, invoice: dict[str, Any]) -> dict[str, Any]:
    """折让：原应收单上减一笔，不动货，也不占以后退货的数量（账本按货品行算已退，这一行不写货品）。"""
    amount = request.allowance_total or sum(((line.qty or 0) * (line.allowance_rate or 0) for line in request.lines), Decimal(0))
    if not amount:
        raise NeedsAnswer("没看出少收多少：整单少收的填“一共少收”，按件让的填每件让多少")
    if amount > Decimal(str(invoice["grand_total"])):
        raise NeedsAnswer(f"应收 {invoice['name']} 一共才 {float(invoice['grand_total']):g} 元，不能少收 {float(amount):g} 元，请核对")
    if any(row["charge_type"] not in ("On Net Total", "Actual") for row in invoice.get("taxes") or []):
        raise NeedsAnswer(f"应收 {invoice['name']} 上的税费是分层算的，少收多少税要人看，没有记。请到账本的这张应收单上办，办完回来点“不入账”")
    each = "、".join(
        f"{line.item_name or line.item_code or '货'} {line.qty.normalize():f} 件每件让 {line.allowance_rate.normalize():f}"
        for line in request.lines if line.qty and line.allowance_rate)
    income = invoice["items"][0]["income_account"]
    if invoice.get("is_opening") == "Yes" and (await erp.get("Account", income, live=True)).get("account_type") == "Temporary":
        # 开账那笔应收的对方是“临时开账”，开完账该是零；现在少收的是今年的收入，照公司默认收入科目减（#5047）。
        income = (await erp.get("Company", invoice["company"], live=True)).get("default_income_account") or income
    first = invoice["items"][0]
    return {"doctype": "Sales Invoice", "against": invoice["name"], "amount": float(amount), **await _ask(erp, "room_for", doctype="Sales Invoice", name=invoice["name"], amount=str(amount)), "doc": {
        "company": invoice["company"], "customer": invoice["customer"], "currency": invoice["currency"], "debit_to": invoice["debit_to"],
        "payer_entity": invoice.get("payer_entity"), "bizhub_no_vat_invoice": invoice.get("bizhub_no_vat_invoice") or 0,  # 哪家收款、开不开票跟原单
        "is_return": 1, "return_against": invoice["name"], "posting_time": invoice.get("posting_time"), "update_outstanding_for_self": 0, "update_stock": 0, "ignore_pricing_rule": 1,
        "items": [{"item_name": "折让", "description": each or "整单少收", "qty": -1, "rate": float(amount), "uom": first["uom"],
                   "conversion_factor": 1, "income_account": income, "cost_center": first["cost_center"]}],
        # 说少收多少，说的是连税一共少收多少。
        "taxes": [{**{key: row.get(key) for key in ("charge_type", "account_head", "description", "rate", "cost_center")}, "included_in_print_rate": 1}
                  for row in invoice.get("taxes") or [] if row["charge_type"] == "On Net Total"]}}


async def credit_only(erp, request, original: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """只减应收、不动货：折让，或客户说要退、货还没到、不退了只扣钱。回（红字单，给查重用的那张单的样子）。"""
    if request.record_type == "allowance":
        money = [await allowance_for(erp, request, original)]
        rows = [{"qty": -float(money[0]["amount"])}]  # 折让行都是一行“折让”，按货品数量比会张张都像，只比金额
    else:
        money = await credit_for(erp, request, original)
        if not money:
            raise NeedsAnswer("原来那次发货没开过应收，没有可以减的" + ("" if request.goods_received == "never" else "。等货到了，选“到了”再入账"))
        rows = [{"item_code": line.item_code, "qty": -float(line.qty)} for line in request.lines]
    return money, {role: original.get(role) for role in ("customer", "supplier")} | {"grand_total": -float(sum(bill["amount"] for bill in money)), "items": rows}


def credit_text(request, money: list[dict[str, Any]]) -> str:
    """应收、应付怎么减，说给点的人听。"""
    buying = request.record_type == "purchase_return"
    if not money:
        return f"{'应付' if buying else '应收'}不用再动（原来没开过，或者说要退的时候已经减过了）"
    return "；".join("".join(f"以前只扣一部分的红字 {name} 撤掉，" for name in bill.get("taken", ())) + f"{'应付' if buying else '应收'} {bill['against']} 减 {bill['amount']:.12g} 元" + (
        f"；这张收过款，多出来的 {bill['back']:.12g} 元" + ("留作这家供应商的预付，下一张应付自动抵，他还没有退给我们" if buying else "留作这家客户的预收，下一张应收自动抵，还没有退给他") if bill["back"] else "") for bill in money)


async def await_goods(records, original: dict[str, Any], request, *, key: str) -> None:
    """客户说要退、应收先减了：挂一条“货还没到”的待办。货到齐了由账本自己关（扩展包 return_claims），从哪条路记的退货都算。"""
    from backend.config import settings

    number = f"{DUE}:{original['name']}:{key[-12:]}"
    if not await records.list("ToDo", fields=["name"], live=True, filters=[["bizhub_todo_key", "=", number]]):
        goods = "、".join(f"{line.item_name or line.item_code} {line.qty.normalize():f}" for line in request.lines)
        await records.insert("ToDo", {  # 和待审单一样派给老板
            "bizhub_todo_key": number, "allocated_to": await records._todo_recipient(roles=[settings.erpnext_owner_role]), "reference_type": "Delivery Note", "reference_name": original["name"], "description":
            f"对象：{original.get('customer_name') or original['customer']} {goods}\n原因：客户说要退，应收已经先减了，货还没到。到货后把退货单或照片发进来，就记退货入库，应收不会再减。"})


def by_original(rows: list[dict[str, Any]], *, customer: str, day: str, remarks: str = "") -> list[dict[str, Any]]:
    """认好的退货行（``original`` 哪张发货单、``line`` 哪一行、``qty``、``warehouse`` 退到哪、``comes`` 货来不来）分成几张：一张原发货单一张，
    退到另一个仓的再分开。只扣钱的排前面：同一条消息里退货带出的红字，不会被当成它。"""
    houses: dict[tuple, dict[str, Any]] = {}
    for row in sorted(rows, key=lambda row: row["comes"]):
        house = houses.setdefault((row["comes"], row["original"], row.get("warehouse")), {
            "customer_code": customer, "customer_canonical_name": customer, "business_date": day, "original": row["original"],
            "goods_received": "yes" if row["comes"] else "never", "notes": [remarks], "lines": []})
        house["notes"].append(row.get("note"))
        house["lines"].append({key: row.get(key) for key in ("line", "item_code", "item_name", "qty", "warehouse", "batch_no", "rate")})
    return [{**house, "remarks": "；".join(dict.fromkeys(filter(None, house.pop("notes")))) or None} for house in houses.values()]


async def record_returns(rows: list[dict[str, Any]], *, record_type: str, customer: str, day: str, remarks: str, payload: dict[str, Any],
                         others: Any, message: Any, db: Any, dry_run: bool) -> dict[str, Any]:
    """一条消息报的退货，按原发货单一张张交共用入口。先全部预演，都能记才真记；后一张停了，前面记好的不退，再来一遍认得出。
    ``others``：同一条消息另一份读数里报的退货，照它自己写的认好，回（客户，行，哪天），认不出回空；查重时一起对。"""
    from .native_fulfillment import record_movement

    def booked_as(houses, received):  # 记到账上的样子
        return [{"party": one["customer_code"], "goods": goods_of(one, "sales_return"), "day": one["business_date"], "against": one["original"] if received == "yes" else None}
                for one in houses if one["goods_received"] == received]

    houses, results = by_original(rows, customer=customer, day=day, remarks=remarks), []
    for preview in (True,) if dry_run else (True, False):
        results = []
        for house in houses:
            received = house["goods_received"]

            async def shape(said, received=received):
                return booked_as(by_original(read[1], customer=read[0], day=read[2]), received) if (read := await others(said)) else []

            result = await record_movement(record_type="sales_return", payload={**house, "source_message_ids": payload.get("source_message_ids")}, message=message, db=db, dry_run=preview, batch={
                "record_type": record_type, "index": [one for one in houses if one["goods_received"] == received].index(house), "shape": shape, "own": booked_as(houses, received)})
            if result.get("error"):
                return {**result, "type": record_type, "error_field": "entries" if result.get("error_field") in (None, "lines", "original") else result["error_field"]}
            results.append(result)
    return {**results[0], "type": record_type, "erp_documents": [(row["erp_doctype"], row["erp_docname"]) for row in results], "created": sum(row["created"] for row in results), "deduplicated": all(row["deduplicated"] for row in results),
            "no_write_right": any(row["no_write_right"] for row in results), "look_first": [text for row in results for text in row["look_first"] or ()]}


async def deduct(rows: list[dict[str, Any]], *, customer: str, day: str, remarks: str, source: str, message_id: int | str, preview: bool, held: list | None = None) -> str:
    """退货待办、往来邮件里说定只减应收的：没有群消息可认，按来源认是不是记过。减应收和 ``record_returns`` 同一个算法、同一个写入口。
    ``held``：和退货待办一次提交的，动作只攒进去、试算过，由待办那边一起交。回红字的来源键，交完好挂原图（``hang_originals``）。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.config import settings

    from .native_fulfillment import Movement
    from .public import digest_json

    erp = get_runtime_registry().resolve_capability("platform.operations.composition", "ErpClient").from_settings()
    try:
        # 几块分在几张发货单上、却开在同一张应收或扣在同一张旧红字上的常有：归成一次算完，旧红字撤一次、收款放一次；一张张算，后一张拿到的是旧数。
        house, = by_original([{**row, "original": rows[0]["original"]} for row in rows], customer=customer, day=day, remarks=remarks)
        request = Movement.model_validate({"record_type": "sales_return", **{key: value for key, value in house.items() if key in Movement.model_fields and value is not None},
                                           "lines": [{key: value for key, value in line.items() if value is not None} for line in house["lines"]]})
        key = "bos:fulfillment:" + digest_json([settings.erpnext_company, "sales_return", customer, source]) + ":ahead"
        sold = [await erp.get("Delivery Note", name, live=True) for name in sorted({row["original"] for row in rows})]
        original = {**sold[0], "items": [row for one in sold for row in one["items"]]}
        units = {row["name"]: Decimal(str(row.get("conversion_factor") or 1)) for row in original["items"]}
        if booked := await erp.list("Sales Invoice", fields=["name", *(f"`tabSales Invoice Item`.{name} as {name}" for name in ("qty", "conversion_factor"))], live=True,
                                    filters=[["docstatus", "=", 1], ["bizhub_source_key", "like", f"{key}%"]]):
            if abs(sum(abs(Decimal(str(row["qty"]))) * Decimal(str(row.get("conversion_factor") or 1)) for row in booked) - sum(line.qty * units[line.line] for line in request.lines)) > Decimal("0.001"):
                raise NeedsAnswer(f"这件已经减过应收（{'、'.join(sorted({row['name'] for row in booked}))}），这次写的扣重不一样。改数先改那张红字单", code="formal_relation_ambiguous")
            return key
        money, _ = await credit_only(erp, request, original)
        await book(erp, None, target="Sales Invoice", key=key, note=credit_text(request, money), message_id=message_id, day=day, masters=[], money=money, preview=preview, held=held)
    finally:
        await erp.close()
    return key


async def hang_originals(key: str, *, messages: tuple[int, ...] = (), mails: tuple[int, ...] = ()) -> None:
    """退货待办、往来邮件里减应收的红字，提交后挂上来件的原图和邮件附件，登记到那条消息上。再送一遍的，缺的补上。"""
    from backend.architecture.profile_registry import get_runtime_registry

    resolve = get_runtime_registry().resolve_capability
    erp = resolve("platform.operations.composition", "ErpClient").from_settings()
    try:
        papers = [("Sales Invoice", row["name"]) for row in await erp.list("Sales Invoice", fields=["name"], live=True, filters=[
            ["docstatus", "=", 1], ["bizhub_source_key", "like", f"{key}%"]])]
        await resolve("platform.operations.composition", "attach_group_photos")(erp, messages, papers, mails=mails)
    finally:
        await erp.close()
    if messages:
        await resolve("platform.source_ingress.composition", "message_store").link_documents([(*paper, messages) for paper in papers])
