"""读单记发货、收货：有没有订单都能记，货单和应收应付一次办成；像是记过的、认不准的先停下来问。

为什么（#4807 第二步）：新公司多半不先开订单，送货单一拍就要进库存和应收。单据、取价、开票全用账本自带的
（往来方带出、货品带出、“从货单生成发票”、预收预付自动核销），这里只拼好货单、问清楚、交给写账口一次办完。"""
from __future__ import annotations

import json
import logging
import uuid
from contextlib import nullcontext, suppress
from datetime import date
from decimal import Decimal
from typing import Any

from .public import digest_json

logger = logging.getLogger(__name__)

DIRECT = {"delivery": ("customer", "Customer", "Sales Order", "per_delivered", "Sales Invoice"),
          "purchase_receipt": ("supplier", "Supplier", "Purchase Order", "per_received", "Purchase Invoice"),
          # 订单只记订单：没有上一张单可对，也不出应收应付。
          "sales_order": ("customer", "Customer", "", "", ""), "purchase_order": ("supplier", "Supplier", "", "", "")}


ROUNDING_TAIL = Decimal("0.10")  # 逐行四舍五入的尾差：两边差这么点算同一个数（发票挂账、对账单核对共用）


class NeedsAnswer(ValueError):
    """缺一样东西或像是记过，要人答一句。``identity`` 是“这是另一张”这句答复认的那几张。

    ``choices`` 里 ``answers`` 是这一问的几种答法（{照抄的一句: 答复}），值班台只能从里面挑；``owner_answers`` 是多记一笔、改掉已记的、没写单号却说“已经记过”的，老板说过话才能挑。
    为什么每问各写各的：同一个“按原样入账”，问像不像时是“另一张”，问先来的票时却是“就是它的票”，猜反了会把先记的应付作废（#4945）。"""

    def __init__(self, text: str, *, code: str = "source_required_field_missing", identity: dict[str, Any] | None = None, **choices: dict[str, Any]):
        super().__init__(text)
        self.risk_code, self.identity, self.choices = code, identity, choices


NOT_BOOKED, AS_ASKED = {"disposition": "ignore_source"}, {"occurrence_decision": "distinct"}


def filled(**fields: Any) -> dict[str, Any]:
    return {"field_updates": {f"/{name}": value for name, value in fields.items()}, "confirm_as_is": True}


def refused(result: dict[str, Any], exc: Exception, *, field: str) -> dict[str, Any]:
    """记不成、要人答一句时的回话：``say`` 照放在卡上，``identity`` 是点“按原样入账”认下的那件事。"""
    from backend.architecture.profile_registry import get_runtime_registry

    identity = getattr(exc, "identity", None)
    said = get_runtime_registry().resolve_capability("platform.operations.composition", "refusal_text")(exc)
    return {**result, "error": said, "risk_code": getattr(exc, "risk_code", None) or "owner_lifecycle_conflict", "error_field": field,
            "no_write_right": getattr(exc, "status_code", None) == 403,
            "observed_value": {"say": said, **({"occurrence_identity": identity, **exc.choices} if identity else {})}}


def _entry(name: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("entry.manual-drafts", name)


async def structure_movement_party(db, *, payload: dict[str, Any], source_scope: str) -> dict[str, Any]:
    """没写原单的先认往来方（和收付款同一套）；写了原单的，往来方以原单为准。"""
    from backend.modules.master_data.public import chosen_party, resolve_reference

    role = "customer" if "customer_name" in payload else "supplier"
    if payload.get("original") or payload.get("action") in ("change", "cancel"):  # 改订单、取消订单：往来方以那张订单为准
        return payload
    known = payload.get(f"{role}_party_id") or None
    party = await resolve_reference(
        db, payload=payload, domain="party", raw_text=str(payload.get(f"{role}_name") or ""), explicit_id=known,
        selected=None if known else await chosen_party(db, payload.get(f"{role}_code"), doctype=role.title(), field=f"{role}_code"),
        role=role, source_scope=source_scope, risk_field=f"{role}_name")
    payload.update({f"{role}_party_id": party.entity_id, f"{role}_canonical_name": party.label})
    return payload


async def ledger_party(db, payload: dict[str, Any], role: str) -> str:
    """认准的往来方在账上的档名。"""
    from backend.modules.master_data.public import entity_record

    party = await entity_record(db, "party", payload[f"{role}_party_id"])
    if party is None:
        raise NeedsAnswer("往来方在账上找不到了，请重新选一家")
    return str(party.canonical_name)


def same_party(said: str | None, doc: dict[str, Any], role: str) -> None:
    """原件上认出的那家和选中的原单不是一家，停下来。为什么：各家的订单号会撞，卡上也会挑到别家的单，不停就记到别人头上。"""
    if said and said != doc.get(role):
        raise NeedsAnswer(f"原件上是“{said}”，{doc['name']} 却是“{doc.get(role)}”的。核对是哪张单、哪一家，改对再入账", code="formal_relation_ambiguous")


async def settle_items(erp, request, original: dict[str, Any] | None = None, *, creatable: bool = True):
    """每行先认准账上的货品（指明了原单哪一行的，就是那一行的货）。认不准的一次说全。退货、折让的货账上一定有，不许建新的（``creatable``）。"""
    match, lines, unknown = _entry("match_master"), [], []
    sold = {row["name"]: row.get("item_code") for row in (original or {}).get("items") or []}
    for index, line in enumerate(request.lines, 1):
        if line.line in sold:
            line = line.model_copy(update={"item_code": sold[line.line]})
        elif not line.new_item and not (request.amending and line.line):  # 改订单指明了哪一行的，后面按行认
            hit = await match(erp, "Item", line.item_code or line.item_name) if line.item_code or line.item_name else {"candidates": []}
            if not hit.get("exact"):  # 只有一个像的也不替人认：先问
                like = "、".join(dict.fromkeys(row["label"].split(",")[0].strip() for row in hit["candidates"]))
                unknown.append(f"第 {index} 行“{line.item_name or line.item_code or '没写是什么货'}”账上没认出来"
                               + (f"，像的有 {like}：是其中一个就在下面挑" if like else "")
                               + (("；是新货品，点“建档并记这张单”" if line.kind else "；是新的，先选好它是货还是人工，再点“建档并记这张单”") if creatable else "" if like else "，在下面挑一件账上的"))
                continue
            line = line.model_copy(update={"item_code": hit["value"]})
        lines.append(line)
    if unknown:
        raise NeedsAnswer("。".join(unknown), code="master_data_ambiguous")
    return request.model_copy(update={"lines": lines})


async def settle_warehouses(erp, request, company: str):
    """原件上写的仓，照账上的全名或简称认；对不上、对上两个的，停下来问是哪个仓。

    为什么（#4795 走查）：单上印“原料仓”，账上叫“原料仓 - 公司缩写”。照原样交上去，账本回“没有权限”，卡上就写成账号没权限，老板自己点也过不去。"""
    plain, known = (lambda text: "".join(str(text).split()).lower()), {}
    said = [name for line in request.lines for name in (line.warehouse, line.rejected_warehouse) if name]
    rows = said and await erp.list("Warehouse", fields=["name", "warehouse_name"], live=True, filters=[
        ["company", "=", company], ["is_group", "=", 0], ["disabled", "=", 0]])
    for name in said:
        hits = [row["name"] for row in rows if plain(name) in (plain(row["name"]), plain(row["warehouse_name"]))]
        if len(hits) != 1:
            raise NeedsAnswer(f"单上写的仓库“{name}”账上{'不止一个' if hits else '没有'}，是哪个仓？在下面挑一个再入账", code="master_data_ambiguous")
        known[name] = hits[0]
    return request.model_copy(update={"lines": [line.model_copy(update={
        "warehouse": known.get(line.warehouse), "rejected_warehouse": known.get(line.rejected_warehouse)}) for line in request.lines]})


async def settle_rejects(erp, request, company: str):
    """有拒收、没写放哪的，放进公司勾了“拒收仓”的那个仓（仓库自带的勾）；没有或不止一个就留空，照旧停下来问。

    为什么（#4795 走查）：新公司第一张有拒收的送货单就停住，要先去账本后台建仓、回来再选。安装包现在建好这个仓，这里直接用。"""
    if all(line.rejected_warehouse or not line.rejected_qty for line in request.lines):
        return request
    rows = await erp.list("Warehouse", fields=["name"], live=True, filters=[
        ["company", "=", company], ["is_rejected_warehouse", "=", 1], ["is_group", "=", 0], ["disabled", "=", 0]])
    if len(rows) != 1:
        return request
    return request.model_copy(update={"lines": [
        line.model_copy(update={"rejected_warehouse": rows[0]["name"]}) if line.rejected_qty and not line.rejected_warehouse else line
        for line in request.lines]})


async def settle_rows(erp, request, order: dict[str, Any], link: str):
    """有订单的，每行认到订单的哪一行；单价、单位和订单不一样就停下来。"""
    lines = []
    for index, line in enumerate(request.lines, 1):
        what = line.item_name or line.item_code
        rows = [row for row in order.get("items") or [] if (row["name"] == line.line if line.line else
                row.get("item_code") == (line.item_code or line.item_name)
                and Decimal(str(row.get("qty") or 0)) > Decimal(str(row.get(link) or 0)))]
        if len(rows) > 1 and line.rate is not None:  # 同一样货有要钱的、有白送的（买 10 送 1）：原件写了单价就按单价认
            rows = [row for row in rows if Decimal(str(row.get("rate") or 0)) == line.rate] or rows
        if len(rows) != 1:
            raise NeedsAnswer(f"订单 {order['name']} 上“{what}”"
                              + ("有好几行，分不清是哪一行，请到“录入”里照原件记" if rows else "没有，或者已经办完了，请核对订单"))
        line = line.model_copy(update={"line": rows[0]["name"]})
        if (line.rate is not None and line.rate != Decimal(str(rows[0].get("rate") or 0))
                or line.uom and line.uom != rows[0].get("uom") and (line.rate is None or (await erp.get("Item", rows[0]["item_code"], live=True)).get("is_stock_item"))):
            raise NeedsAnswer(f"第 {index} 行“{what}”和订单 {order['name']} 对不上：订单上按“{rows[0].get('uom')}”算、"
                              f"单价 {rows[0].get('rate')}。照订单记，把单位和单价改成订单上的；订单错了，先改订单")
        lines.append(line)
    if len({line.line for line in lines}) != len(lines):
        raise NeedsAnswer("原件上有两行对到了订单的同一行，请核对数量")
    return request.model_copy(update={"lines": lines})


async def draft(erp, request, *, target: str, company: str, party: str, day: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """没有订单的：照账本自带的往来方、货品带出拼货单，回（货单，要先建的主数据）。没价、单位对不上就停下来问。"""
    from backend.modules.platform.operations.public import free_line_fields

    field, party_type, *_ = DIRECT[request.record_type]
    head = await erp.read_method("erpnext.accounts.party.get_party_details", party=party, party_type=party_type,
                                 company=company, doctype=target, posting_date=day)
    prices = "selling_price_list" if field == "customer" else "buying_price_list"
    rows, masters, missing = [], [], []
    for index, line in enumerate(request.lines, 1):
        name = line.item_name or line.item_code
        if line.new_item and not line.kind:
            missing.append(f"第 {index} 行“{name}”是新的，看不出是货还是人工、运费这类，在下面选好再入账")
            continue
        if line.new_item:
            stock = await erp.read_method_get("frappe.client.get_value", doctype="Stock Settings", fieldname='["stock_uom", "item_group"]') or {}
            unit = line.uom or stock.get("stock_uom") or "Nos"
            group = stock.get("item_group") or (await erp.list(
                "Item Group", fields=["name"], filters=[["is_group", "=", 0]], order_by="lft asc", live=True))[0]["name"]
            masters.append({"doctype": "Item", "doc": {"item_code": name, "item_name": name, "item_group": group, "stock_uom": unit, "is_stock_item": int(line.kind == "goods")}})
            detail = {"item_code": name, "uom": unit, "conversion_factor": 1}
        else:
            item = await erp.get("Item", line.item_code, live=True)
            units = {item["stock_uom"], *(row["uom"] for row in item.get("uoms") or [])}
            # 斤和千克这种换算固定的，账本自带的表里有，直接折（所有者 12-27：“不应该是自动的吗”）；袋、箱各货不同，查不到才问。
            # 折算数由扩展包 settle_unit_factor 一处填，这里只看查不查得到。
            unit = line.uom if line.uom and line.uom not in units and not await erp.read_method_get(
                "erpnext.stock.doctype.item.item.get_uom_conv_factor", uom=line.uom, stock_uom=item["stock_uom"]) else ""
            if unit and item.get("is_stock_item"):
                missing.append(f"第 {index} 行“{name}”原件按“{line.uom}”算，账上按“{'、'.join(sorted(units))}”算，把数量和单位改成账上的再入账")
                continue
            detail = await _entry("item_details")(
                erp, company=company, doctype=target, item_code=line.item_code, party=party, qty=line.qty or line.rejected_qty,
                uom=line.uom or "", warehouse=line.warehouse or "", transaction_date=day,
                price_list=str((head or {}).get(prices) or ""), currency=str((head or {}).get("currency") or ""))
            if unit:  # 人工、运费这类没有库存要对：账上按“个”、单子写“次”，照单子的单位记，不停下来问（#5072）；账上的价是“个”的，不拿来用。
                detail = {**detail, "uom": unit, "rate": 0, "price_list_rate": 0}
        fresh = {"doctype": "UOM", "doc": {"uom_name": unit}}
        if unit and fresh not in masters and not await erp.list("UOM", fields=["name"], filters=[["name", "=", unit]], live=True):
            masters.insert(0, fresh)
        rate = line.rate if line.rate is not None else Decimal(str(detail.get("rate") or detail.get("price_list_rate") or 0)) or None
        if rate is None:
            missing.append(f"第 {index} 行“{name}”原件没写单价，账上也没有这个单位的价，填上单价再入账；白送的填 0")
        if line.rejected_qty and not line.rejected_warehouse:
            missing.append(f"第 {index} 行“{name}”有拒收，选好放拒收货的不良品仓再入账；货当场退回去了的，把拒收改成 0")
        rows.append({
            "item_code": detail["item_code"], "qty": float(line.qty), "uom": detail.get("uom"),
            "conversion_factor": detail.get("conversion_factor"), "rate": float(rate or 0),
            "warehouse": line.warehouse or detail.get("warehouse"), "batch_no": line.batch_no, "serial_no": "\n".join(line.serial_nos),
            "use_serial_batch_fields": int(bool(line.batch_no or line.serial_nos)), **free_line_fields(rate),
            **({"received_qty": float(line.qty + line.rejected_qty), "rejected_qty": float(line.rejected_qty),
                "rejected_warehouse": line.rejected_warehouse} if target == "Purchase Receipt" else {})})
    if missing:  # 价多半就在没办完的订单上，先提那张
        orders = await open_orders(erp, request, party, [line.item_code for line in request.lines if line.item_code])
        raise NeedsAnswer((f"这家还有没办完的订单 {'、'.join(orders)}，上面也有这些货。是这张订单的，在下面选上订单就行；不是的话，" if orders else "") + "。".join(missing))
    return {"company": company, field: party, "ignore_pricing_rule": 1, "items": rows,
            **{key: value for key in (prices, "currency") if (value := (head or {}).get(key))}}, masters


async def open_orders(erp, request, party: str, codes: list[str]) -> list[str]:
    """这家没办完、也有这些货的订单。"""
    field, _, order, progress, _ = DIRECT.get(request.record_type, ("customer", "", "", "", ""))
    return sorted({row["name"] for row in await erp.list(order, fields=["name"], live=True, filters=[
        [field, "=", party], ["docstatus", "=", 1], ["status", "not in", ["Closed", "On Hold"]], [progress, "<", 100],
        [f"{order} Item", "item_code", "in", codes]])}) if order and codes else []


def goods_of(said: dict[str, Any], record_type: str) -> list[dict[str, Any]]:
    """这一张上的货，照账本认单的样子：货品、合格数和拒收数；折让不看货品，只看一共少收多少。"""
    lines = said.get("lines") or []
    if record_type == "allowance":
        return [{"amount": str(said.get("allowance_total") or sum((Decimal(str(line.get("qty") or 0)) * Decimal(str(line.get("allowance_rate") or 0)) for line in lines), Decimal(0)))}]
    return [{"item_code": line.get("item_code") or line.get("item_name"), "qty": str(line.get("qty") or 0), "rejected_qty": str(line.get("rejected_qty") or 0)} for line in lines]


async def earlier_pages(ids: list[int]) -> list[Any]:
    """读单说这张还包含前面停着的那几页：把那几件待审取出来。少一件都不记，免得只补上半张。"""
    from backend.architecture.profile_registry import get_runtime_registry

    reviews = get_runtime_registry().resolve_capability("platform.agent_runtime.composition", "review_todo_store")
    found = await reviews.list_wechat_reviews(ids=ids)
    if {int(page.id) for page in found} != {int(number) for number in ids}:
        raise ValueError("前几页停着的那几件没有找全")
    return found


async def seen_before(erp, request, message: Any, *, target: str, company: str, party: str, day: str, key: str) -> dict[str, Any]:
    """账上记过没有、像不像，只问账本里那一处（扩展包 ``same_one``，#4985）。回它的话，加上有人答过不是哪几张（``denied``）、问的时候的货（``goods``）。"""
    from backend.modules.platform.agent_runtime.public import read_together

    role, goods = DIRECT.get(request.record_type, ("customer",))[0], goods_of(request.model_dump(), request.record_type)
    known = await read_together(message, record_type=request.record_type, goods=digest_json(goods), own={"party": party, "goods": goods, "day": day, "number": request.voucher, "waybill": request.tracking_no},
        shape=lambda said: {"party": said.get(f"{role}_canonical_name") or said.get(f"{role}_code") or "", "goods": goods_of(said, request.record_type),
                            "day": str(said.get("business_date") or "")[:10], "number": said.get("voucher"), "waybill": said.get("tracking_no")})
    seen = await erp.read_method("bizhub_erp.same_one.look", payload=json.dumps({
        "doctype": target, "where": {"company": company, **({} if target in ("Sales Order", "Purchase Order") else {"is_return": int(request.record_type in ("sales_return", "allowance"))})},
        **known, "redo": known["redo"] or bool(erp.replica_identity), "days": 3, "pages": True, "source_key": key}, ensure_ascii=False))
    return {**seen, "denied": known["distinct_from"], "goods": digest_json(goods)}


def likely_recorded(seen: dict[str, Any], target: str) -> NeedsAnswer:
    from backend.modules.platform.operations.public import recorded_question

    asked = recorded_question(seen, doctype=target, goods=seen["goods"])
    return NeedsAnswer(asked.pop("say"), code="formal_relation_ambiguous", identity=asked.pop("occurrence_identity"), **asked)


async def require_distinct_movement(erp, request, doc: dict[str, Any], seen: dict[str, Any], *, target: str, order: dict[str, Any] | None,
                                    unpriced: list[str]) -> list[str]:
    """像是记过的那张（``seen``），或者没选订单、这家却有没办完的订单也是这些货：先停下来问。答过“是另一张”的才往下记。
    选了订单的照选的记：是哪张由看过原图的认，这里不再拿别的订单去驳（所有者 12-27）。
    返回要换掉的应付：发票先来时按票面补记的，正是这批货的。

    为什么：同一张送货单换个说法、隔几天再发，或先发文字后补照片，没有凭证号就认不出是同一张，会多发一次货、多一笔应收。"""
    field = DIRECT.get(request.record_type, ("customer",))[0]
    codes = sorted({row["item_code"] for row in doc["items"] if row.get("item_code")})
    alike, ordering = seen["names"] if seen["status"] == "ask" else [], target in ("Sales Order", "Purchase Order")
    # 发票先来、按票面补记过应付的，后来又收到送货单：再记收货会多开一笔应付。
    worth = sum(Decimal(str(row["qty"])) * Decimal(str(row["rate"])) for row in doc["items"]) if target == "Purchase Receipt" else 0
    billed = [row for row in (await erp.list("Purchase Invoice", fields=["name", "bill_no", "grand_total"], live=True, order_by="posting_date asc, name asc", filters=[
        ["docstatus", "=", 1], ["supplier", "=", doc[field]], ["bizhub_source_key", "like", "bos:invoice:%"]])
        if worth and request.billed != "keep" else [])
              if abs(Decimal(str(row["grand_total"])) - worth) <= ROUNDING_TAIL][:1]
    orders = [] if order else [name for name in await open_orders(erp, request, doc[field], codes) if name not in seen["denied"]]
    replaced = [row["name"] for row in billed]
    asked = [] if request.billed or set(replaced) & set(seen["denied"]) else billed
    if not alike and not orders and not asked:
        return replaced
    identity = {"doctype": seen["doctype"] if alike else target if not asked else "Purchase Invoice", "recorded": alike or replaced, "orders": orders,
                **({"goods": seen["goods"]} if alike else {}), **({"billed": replaced, "defaults": {"/billed": "swap"}} if asked else {}), "why": "".join((
        f"{seen['fact']}{'要改那张，在下面选上它；' if ordering else ''}{seen['then']}" if alike else "",
        f"发票 {asked[0]['bill_no']} 来的时候按票面记过应付 {asked[0]['name']}，金额正好一样，像是这批货的票。是就点“按原样入账”：货进库存，应付只留一笔，票跟着挂过来。是另外一笔，"
        "在“先来的那张票”里选“两笔都留”再入账；不进库存的（比如办公用品），点“不入账”。" if asked else "",
        f"这家还有没办完的订单 {'、'.join(orders)}，上面也有这些货。是这张订单的，在下面选上订单；不是，点“按原样入账”。" if orders else "",
        *(f"{text}。" for text in unpriced)))}  # 价一起摆上，点一次两样都算：分两张卡问，后一张会把前一张的答复冲掉，来回问
    other = {"，".join(filter(None, (f"是另一张，不是已记的 {'、'.join(alike)}" if alike else "", orders and "不是这几张订单的"))): AS_ASKED} if not asked else {}
    skip = {"已经记过或不用记：不入账": NOT_BOOKED}
    raise NeedsAnswer(identity["why"], code="formal_relation_ambiguous", identity=identity, answers={
        **({f"是这批货的票：货进库存，先记的应付 {asked[0]['name']} 换成这张的，只留一笔": filled(billed="swap")} if asked else {}),
        **{f"是订单 {name} 的": filled(original=name, **{f"lines/{index}/line": None for index in range(len(request.lines))}) for name in orders},
        **({} if alike and not seen["numbered"] else skip if alike or asked else other)},
        owner_answers={**({"是另外一笔，两笔应付都留": filled(billed="keep")} if asked else other if alike else {}), **(skip if alike else {})})


async def void_billed(erp, names: list[str]) -> None:
    """撤掉发票先来时按票面补记的应付：账本一次放开税票、作废那张。"""
    for name in names:
        await erp.call("bizhub_erp.procurement_money.cancel", payload=json.dumps({
            "doctype": "Purchase Invoice", "name": name, "basis": "货到了，换成收货单的应付", "preview": False}, ensure_ascii=False))


async def hang_ticket(erp, booked: dict[str, str], party: str) -> None:
    """票先到、货后到：应收应付刚开出来，同一家正好有一张这个数、还没挂的票，就挂上（票后到的，记发票时自己找应收应付挂）。"""
    from backend.modules.platform.operations.public import LedgerError

    for doctype, direction, module, field in (("Sales Invoice", "销项", "sales", "sales_invoice"), ("Purchase Invoice", "进项", "procurement", "purchase_invoice")):
        if not (name := booked.get(doctype)):
            continue
        try:
            total = Decimal(str((await erp.get(doctype, name, live=True))["grand_total"]))
            waiting = [row for row in await erp.list("VAT Invoice", fields=["name", "grand_total", "unallocated_amount"], live=True, order_by="posting_date asc", filters=[
                ["docstatus", "=", 1], ["direction", "=", direction], ["party", "=", party], ["invoice_status", "=", "正常"], ["unallocated_amount", ">", 0]])
                       if row["unallocated_amount"] == row["grand_total"] and abs(Decimal(str(row["grand_total"])) - total) <= ROUNDING_TAIL]
            if waiting:
                await erp.call(f"bizhub_erp.{module}_money.set_vat_allocations", payload=json.dumps({
                    "vat_invoice": waiting[0]["name"], "allocations": [{field: name, "amount": min(float(total), waiting[0]["grand_total"])}],
                    "basis": "货后到，挂上先到的票", "preview": False}, ensure_ascii=False))
        except LedgerError:  # 单已经记好了，票挂不上不退回；它还在税票页“没挂的”里，能再挂
            logger.warning("no waiting ticket hung on %s", name, exc_info=True)


async def billed_ahead(erp, action, bills: str, lines: list[str]) -> dict[str, Decimal]:
    """订单每一行开过票、货还没走（没到）的净数量，按库存单位：开过的减收发过的，红字、退货都算进去；没有剩的不回。

    为什么按行自己减（#5171）：看整张订单开满没满、直接开过没有，都漏开、重开过。账本自带的两种摊法也用不上：按金额摊的，应收价和订单价
    一不一样就摊错；按数量摊的照货单日期先后，补记早日子的货会占掉别张的份，也认不出我们不带货单行的红字。"""
    left: dict[str, Decimal] = {}
    for doctype, link, sign, only in ((bills, "po_detail" if bills == "Purchase Invoice" else "so_detail", 1, ["update_stock", "=", 0]), (
            action.target, action.link, -1, ["Purchase Receipt Item", "return_qty_from_rejected_warehouse", "=", 0] if bills == "Purchase Invoice" else None)):
        for row in await erp.list(doctype, live=True, fields=[f"`tab{doctype} Item`.{field}" for field in ("name as row", f"{link} as line", "stock_qty as qty")], filters=[
                ["docstatus", "=", 1], [f"{doctype} Item", link, "in", lines], *filter(None, [only])]) if lines else []:
            left[row["line"]] = left.get(row["line"], Decimal(0)) + sign * Decimal(str(row["qty"]))
    return {line: qty for line, qty in left.items() if qty > 0}


def invoice_for(request, doc: dict[str, Any], *, target: str, link: str, ahead: dict[str, Decimal]) -> dict[str, Any] | None:
    """这张货单要开的应收应付（账本“从货单生成”）。订单上早开过的数先抵掉；抵完没剩、全是白送的，不开。"""
    rows = [(row, max(Decimal(0), Decimal(str(row["qty"])) - ahead.get(row.get(link), 0) / Decimal(str(row.get("conversion_factor") or 1)))) for row in doc["items"]]
    if not DIRECT[request.record_type][4] or not any(qty * Decimal(str(row["rate"])) for row, qty in rows):
        return None
    return {"doctype": DIRECT[request.record_type][4], "from": {"doctype": target, "name": "$goods"},
            "doc": {"due_date": None, "payment_schedule": [], "allocate_advances_automatically": int(not request.paid_by)},  # 自己人垫的，不拿这家的预付抵（#5072）
            # 拒收的不付钱：账本默认按到货总数开应付，这里只留合格数。
            "rows": [{"table": "items", "row": row.get(link) or row["item_code"], **({"values": {"qty": float(qty)}} if qty else {"delete": True})}
                     for row, qty in rows if row.get("rejected_qty") or qty != Decimal(str(row["qty"]))]}


async def never_stocked(erp, request) -> list[int]:
    """账上当库存货、却从来没进出过库的是哪几行（从 0 数）。"""
    return [index for index, line in enumerate(request.lines)
            if (line.kind != "service" if line.new_item else await erp.list("Item", fields=["name"], live=True, filters=[["name", "=", line.item_code], ["is_stock_item", "=", 1]]))
            and not await erp.list("Stock Ledger Entry", fields=["name"], live=True, limit_page_length=1, filters=[["item_code", "=", line.item_code or line.item_name], ["is_cancelled", "=", 0]])]


async def unstock(erp, code: str) -> str:
    """把当初建成了库存货的人工、运费改成不管库存，回现在的编码。单上用过的账本不许改这一格，照账本的说法另建一个不管库存的，
    没办完的订单一起换过去，旧的停用：不停用，下回又挑到它，又报库存不够。"""
    from backend.modules.platform.operations.public import LedgerError

    item, note = await erp.get("Item", code, live=True), "这是人工、运费这类，改成不管库存"
    edit = {"op": "edit", "doctype": "Item", "name": code, "expected_modified": str(item["modified"])}
    said = {"op": "comment", "doctype": "Item", "name": code, "note": note}
    with suppress(LedgerError):  # 单上用过的改不动
        await carry_out(erp, [code, "unstock", str(item["modified"])], [{**edit, "values": {"is_stock_item": 0}}, said], preview=False)
        return code
    new = f"{code}（不管库存）"
    actions = new_masters(f"unstock:{code}", [{"doctype": "Item", "doc": {
        **{field: item[field] for field in ("item_name", "item_group", "stock_uom")}, "item_code": new, "is_stock_item": 0}}])
    for order, progress, due in (("Sales Order", "per_delivered", "delivery_date"), ("Purchase Order", "per_received", "schedule_date")):
        for name in {row["name"] for row in await erp.list(order, fields=["name"], live=True, filters=[
                ["docstatus", "=", 1], ["status", "not in", ["Closed", "On Hold"]], [progress, "<", 100], [f"{order} Item", "item_code", "=", code]])}:
            doc = await erp.get(order, name, live=True)
            actions += [{"op": "order_items", "doctype": order, "name": name, "allow_structural": True, "expected_modified": str(doc["modified"]), "items": [
                {"docname": row["name"]} if row["item_code"] != code else
                {"item_code": new, **{field: row[field] for field in ("qty", "rate", "uom", "conversion_factor", due)}} for row in doc["items"]]},
                {"op": "comment", "doctype": order, "name": name, "note": f"“{code}”{note}"}]
    await carry_out(erp, [code, "replace", str(item["modified"])], [*actions, {**edit, "values": {"disabled": 1}}, {**said, "note": f"{note}，换成 {new}"}], preview=False)
    return new


async def claim_for(records, request, *, supplier: str, day: str) -> dict[str, Any]:
    """自己人垫钱的那条报销待办，指着店家那张应付，等老板批。它开着，应付就暂缓付款（扩展包 hold_lent_bill）；多少钱看应付，这里不写（#5072）。"""
    from backend.config import settings

    goods = "、".join(dict.fromkeys(line.item_name or line.item_code for line in request.lines))
    return {"bizhub_todo_key": f"expense-claim:entry:{uuid.uuid4()}", "allocated_to": await records._todo_recipient(roles=[settings.erpnext_owner_role]),
            "date": day, "reference_type": "Purchase Invoice", "description": f"原因：{request.paid_by}垫钱向{supplier}买 {goods[:80]}，批准后转成欠{request.paid_by}"}


async def lent_claim(erp, records, request, receipt: str, *, preview: bool) -> str:
    """员工垫钱的那张收货，替他开的那条报销待办：和应付一起开的（``book``）。记的时候没说、后来才说是谁垫的，这时补开。"""
    bills = await records.list("Purchase Invoice", live=True, fields=["name", "supplier_name", "posting_date", "grand_total", "rounded_total", "outstanding_amount"], filters=[
        ["docstatus", "=", 1], ["is_return", "=", 0], ["Purchase Invoice Item", "purchase_receipt", "=", receipt]])
    if found := bills and await records.list("ToDo", fields=["name"], live=True, filters=[
            ["bizhub_todo_key", "like", "expense-claim:entry:%"], ["reference_type", "=", "Purchase Invoice"], ["reference_name", "in", [bill["name"] for bill in bills]]]):
        return found[0]["name"]
    if not bills or bills[0]["outstanding_amount"] < (bills[0]["rounded_total"] or bills[0]["grand_total"]):
        raise NeedsAnswer(f"{receipt} 早就记过了，它的应付已经付过或抵掉了，没有替{request.paid_by}交报销。先核对是谁付的：不是自己人垫的，把“谁先垫的钱”清空；真是垫的，先到账本里把挂上的付款撤下来，再点一次")
    claim = await claim_for(records, request, supplier=bills[0]["supplier_name"], day=str(bills[0]["posting_date"]))
    return (await carry_out(erp, claim["bizhub_todo_key"], [
        {"ref": "claim", "op": "create", "doctype": "ToDo", "key": claim["bizhub_todo_key"], "doc": {**claim, "reference_name": bills[0]["name"]}},
        {"op": "comment", "doctype": "Purchase Invoice", "name": bills[0]["name"], "note": f"{request.paid_by}垫的钱，先暂缓付款，等老板批"}], preview=preview))["created"]["claim"]


async def take_cash(erp, request, message: Any, *, db: Any, party: str, day: str, key: str, seen: dict[str, Any], delivery: str = "", preview: bool) -> tuple[str, str, dict[str, Any] | None]:
    """当场收的钱跟着这张单记一笔收款（账本自带的“现结”），走收款唯一的那个写入口，先挂这张单的应收。回给人看的一句（早就记过的回空）、收款单号，和交给那个写入口的整份（货单还没记的，交给 ``book`` 一起记）。
    为什么（#5072）：“通下水道，收现金 200”只记了收款，成了客户预付，这笔活不算收入。销售单上点“当场收款”账本也行，可是收款单里看不到它，同一笔再发来会收两遍。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.kernel.runtime.public import preview_only
    from backend.modules.platform.operations.public import chosen_payment_mode, payment_together

    # 这张单自己收过的那笔认来源键：没写日期的隔几天重拍，日子对不上，会再收一遍。
    mine, amount = await erp.list("Payment Entry", fields=["name"], live=True, filters=[["docstatus", "=", 1], ["bizhub_source_key", "like", f"{key}:cash%"]]), str(request.received_amount)
    together = await payment_together(message, record_type=request.record_type, role="customer", own={
        "party": party, "amount": amount, "day": day, "number": request.reference_no, **({"doc": mine[0]["name"]} if mine else {})})
    mode = await chosen_payment_mode(request.payment_method, ask_unstated=not mine)
    owed = delivery and await erp.list("Sales Invoice", fields=["name"], live=True, filters=[["docstatus", "=", 1], ["outstanding_amount", ">", 0], ["Sales Invoice Item", "delivery_note", "=", delivery]])
    asking = {"customer": party, "posting_date": day, "amount": amount, "mode_of_payment": mode, "reference_no": request.reference_no,
              "allocations": [], "original": delivery if owed else "", "auto_allocate": True, "source_key": f"{key}:cash", "source_message": str(int(message.id)),
              "days": 3, "redo": bool(erp.replica_identity), **{field: together[field] for field in ("rows", "index", "distinct_from")}}
    with preview_only() if preview else nullcontext():
        paid = await get_runtime_registry().resolve_capability("sales_settlement.receipts", "sales_money").receive_payment({**asking, "evidence_message_ids": [int(message.id)]}, db=db)
    said = f"当场收 {float(request.received_amount):g} 元（{mode}）"
    if paid["status"] != "ask":
        return ("", paid.get("name") or "", None) if paid["status"] == "already_done" else (f"{said}，一起记收款", paid.get("name") or "", asking)
    raise NeedsAnswer(f"{said}。{paid['fact']}就是那一笔，把“当场收了多少”清空再入账；是另外一笔，点“按原样入账”。", code="formal_relation_ambiguous",
                      identity={"recorded": [*paid["names"], *seen["denied"]], "goods": seen["goods"]},  # 答过不是哪几张货单的也带上：一张卡只存得下最后一句答复，不带就两头来回问
                      answers={"就是那一笔：这张照记，收款不再记": filled(received_amount=None)}, owner_answers={"是另外一笔：都记": AS_ASKED})


async def carry_out(erp, key: Any, actions: list[dict[str, Any]], *, preview: bool) -> dict[str, Any]:
    """一串动作一次办完：都成或都不成。本人在点的走页面确认口（按他本人权限判），写账账号走一次办完的口子。"""
    if erp.replica_identity:
        return await erp.page_apply({"key": digest_json(key)[:32], "actions": actions}, preview=preview)
    return await erp.apply(actions, preview=preview)


def new_masters(key: str, masters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"ref": f"master{index}", "op": "create", "key": f"{key}:{index}", **master} for index, master in enumerate(masters)]


async def book(erp, doc: dict[str, Any] | None, *, target: str, key: str, note: str, message_id: int, day: str,
               masters: list[dict[str, Any]], money: dict[str, Any] | None, preview: bool, claim: dict[str, Any] | None = None,
               cash: dict[str, Any] | None = None) -> dict[str, str]:
    """单据和应收应付（退货、折让是红字单）、当场收的钱一次办完，都成或都不成。先收先付的款由账本自带的自动核销挂上。

    ``doc`` 是货单或订单，只减应收、不动货的没有；``money`` 是跟着开的那张，``moved`` 是要先从原单撤下来的收款；
    ``claim`` 是自己人垫钱的报销待办，指着跟着开的那张应付；``cash`` 见 ``take_cash``。"""
    moved, against = (money or {}).get("moved", []), {"reference_doctype": "Sales Invoice", "reference_name": (money or {}).get("against")}
    money = {name: value for name, value in (money or {}).items() if name not in ("amount", "moved", "against")}
    source = {"bizhub_source_key": key, "bizhub_source_message": str(message_id), "posting_date": day, "set_posting_time": 1}
    actions = [*new_masters(key, masters), *(
        {"op": "unreconcile", "doctype": "Payment Entry", "name": name, "references": [against]} for name, *_ in moved)]
    if doc:
        actions += [{"ref": "goods", "op": "create", "doctype": target, "key": key, "doc": {**doc, **source}},
                    {"op": "verify", "doctype": target, "name": "$goods", "rows": [
                        {"table": "items", "index": index, "values": {name: row[name] for name in ("item_code", "qty", "rate")}}
                        for index, row in enumerate(doc["items"])]},
                    {"op": "comment", "doctype": target, "name": "$goods", "note": note}]
    if money:
        actions += [{"ref": "money", "op": "create", "key": key, **money, "doc": {**money["doc"], **source}, **({"paid_now": cash["amount"]} if cash else {})},  # 当场收的先抵这张，旧预收只补差的（#5278）
                    *([{"op": "verify", "doctype": money["doctype"], "name": "$money", "fields": {"update_outstanding_for_self": 0}}]
                      if "update_outstanding_for_self" in money["doc"] else []),  # 红字真挂在原单上才算数，不是就整笔退回
                    {"op": "comment", "doctype": money["doctype"], "name": "$money", "note": note}]
    if claim:
        actions.append({"ref": "claim", "op": "create", "doctype": "ToDo", "key": claim["bizhub_todo_key"], "doc": {**claim, "reference_name": "$money"}})
    if cash:
        actions.append({"ref": "cash", "op": "receive_payment", "payload": {**cash, "original": "$goods" if money else ""}})
    actions += [{"op": "reconcile", "doctype": "Payment Entry", "name": name, "allocations": [{**against, "allocated_amount": float(paid - back)}]}
                for name, paid, back in moved if paid > back]
    created = (await carry_out(erp, [key, "book"], actions, preview=preview))["created"]
    return {doctype: name for ref, doctype in (("goods", target), ("money", money.get("doctype")), ("cash", "Payment Entry")) if (name := created.get(ref))}


def unpriced_text(request, rows: list[dict[str, Any]]) -> list[str]:
    """原件没写单价、用了账上价的那几行，给人看的原话。老板看过这几句才算点过这个价。"""
    return [f"“{line.item_name or line.item_code}”原件没写单价，用的是账上的 {float(row['rate']):g} 元"
            for line, row in zip(request.lines, rows, strict=True) if line.rate is None]


def ready_text(request, rows: list[dict[str, Any]]) -> str:
    """发货、收货、订单预演过了、等人点时给他看的一句：合计多少，哪个价是账上取的、不是原件写的。"""
    total = sum(Decimal(str(row["qty"])) * Decimal(str(row["rate"])) for row in rows)
    return "；".join([f"货款合计 {float(total):g} 元", *unpriced_text(request, rows)])


def business_day(payload: dict[str, Any], message: Any, original: dict[str, Any] | None) -> str:
    """单据日期照原件，没写用发来那天；原单补得晚的不早于原单日期（账本不许）。"""
    day = date.fromisoformat(str(payload.get("business_date") or message.wechat_timestamp.date())[:10])
    return max(day.isoformat(), str((original or {}).get("transaction_date") or (original or {}).get("posting_date") or "")[:10])


async def record_waybill(*, record_type: str, payload: dict[str, Any], message: Any, db: Any = None,
                         source_kind: str = "", dry_run: bool = False) -> dict[str, Any]:
    """后到的快递单号、自提或别家快递补到原发货单的空栏（账本原生改，提交后可改的栏）；补不了就停下来问，不另记一张发货。
    怎么补、什么时候不补和别的读单口子同一份（``late_waybill_actions``）。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.config import settings

    resolve = get_runtime_registry().resolve_capability
    target, name, asked = "Delivery Note", str(payload.get("original") or ""), "original"
    said = {field: payload.get(field) for field in ("tracking_no", "logistics_requirement")}
    result = {"type": record_type, "created": 0, "erp_doctype": target, "erp_docname": name}
    erp = resolve("platform.operations.composition", "ErpClient").from_settings()
    try:
        doc = await erp.get(target, name, live=True)
        if doc.get("company") != settings.erpnext_company or doc.get("docstatus") != 1 or doc.get("is_return"):
            raise NeedsAnswer(f"{name} 不是本公司已入账的发货单，请核对是哪一张")
        if not any(said.values()):
            asked = "tracking_no"
            raise NeedsAnswer("看不出快递单号，也没说是自提还是走别家快递")
        actions, kept = await resolve("sales_settlement.waybill-backfill", "late_waybill_actions")([(target, doc)], **said)
        if kept:
            raise NeedsAnswer(f"发货单 {name} {kept}，这次的 {said['tracking_no'] or '物流要求'} 没有补上。确实要补，到账本的发货单上改，改完回来点“不入账”")
        if not actions:
            return {**result, "deduplicated": True}
        await carry_out(erp, [name, said], actions, preview=dry_run)
    except (PermissionError, ValueError, resolve("platform.operations.composition", "LedgerError")) as exc:
        return refused(result, exc, field=asked)
    finally:
        await erp.close()
    if not dry_run:
        store = resolve("platform.source_ingress.composition", "message_store")
        await store.link_documents([(target, name, sorted({int(message.id), *map(int, payload.get("source_message_ids") or [])}))])
    return {**result, "created": 1}
