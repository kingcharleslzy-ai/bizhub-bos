"""读单记发货、收货：有没有订单都能记，货单和应收应付一次办成；像是记过的、认不准的先停下来问。

为什么（#4807 第二步）：新公司多半不先开订单，送货单一拍就要进库存和应收。单据、取价、开票全用账本自带的
（往来方带出、货品带出、“从货单生成发票”、预收预付自动核销），这里只拼好货单、问清楚、交给写账口一次办完。"""
from __future__ import annotations

from erpnext_apps.bizhub_erp.bizhub_erp.same_one import BILLED_FIRST, same_one

import json
import uuid
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Awaitable, Callable

from .public import digest_json

DIRECT = {"delivery": ("customer", "Customer", "Sales Order", "per_delivered", "Sales Invoice"),
          "purchase_receipt": ("supplier", "Supplier", "Purchase Order", "per_received", "Purchase Invoice"),
          # 订单只记订单：没有上一张单可对，也不出应收应付。
          "sales_order": ("customer", "Customer", "", "", ""), "purchase_order": ("supplier", "Supplier", "", "", "")}


def role_of(record_type: str) -> str:
    return "supplier" if record_type.startswith("purchase_") else "customer"


ROUNDING_TAIL = Decimal("0.10")  # 逐行四舍五入的尾差：两边差这么点算同一个数（发票挂账、对账单核对共用）


class NeedsAnswer(ValueError):
    """缺一样东西或像是记过，要人答一句。``identity`` 是“这是另一张”这句答复认的那几张。

    ``choices`` 里 ``answers`` 是这一问的几种答法（{照抄的一句: 答复}），值班台只能从里面挑；``owner_answers`` 是多记一笔、改掉已记的、没写单号却说“已经记过”的，老板说过话才能挑。
    为什么每问各写各的：同一个“按原样入账”，问像不像时是“另一张”，问先来的票时却是“就是它的票”，猜反了会把先记的应付作废（#4945）。"""

    def __init__(self, text: str, *, code: str = "source_required_field_missing", field: str | None = None, identity: dict[str, Any] | None = None, **choices: dict[str, Any]):
        super().__init__(text)
        self.risk_code, self.field, self.identity, self.choices = code, field, identity, choices

    @classmethod
    def choose_bank(cls, party, amount, banks, *, receive=True):
        where = "进了哪个户" if receive else "从哪个户付的"
        return cls(f"{party}这笔 {float(amount):,.2f} 元{where}？", field="bank_account",
                   owner_answers={name: {"field_updates": {"/bank_account": name}} for name in banks})


@dataclass
class Prepared:
    """按批号、按克重出货的公司，库存那边已经拼好的一张发货单，交给共用入口去记。只有读出来的数，查重、开应收、收现金、写账都还在这里（#5281）。

    ``settle``：认定没记过以后才核的几样（同一块别处出过库、违规），记不得就回为什么；重发的已经出过库，先核会把它拦成错误。
    ``before``、``after``：货单前后跟着办的（建缺的批号仓库、订单行换成克；少发结清、待办）。"""
    doc: dict[str, Any]
    settle: Callable[[], Awaitable[dict[str, Any] | None]]
    before: list[dict[str, Any]] = field(default_factory=list)
    after: list[dict[str, Any]] = field(default_factory=list)
    terms: dict[str, Any] = field(default_factory=dict)  # 应收上另填的几栏


NOT_BOOKED, AS_ASKED, SAME_ONE = {"disposition": "ignore_source"}, {"occurrence_decision": "distinct"}, {"occurrence_decision": "same"}


def filled(**fields: Any) -> dict[str, Any]:
    return {"field_updates": {f"/{name}": value for name, value in fields.items()}, "confirm_as_is": True}


def refused(result: dict[str, Any], exc: Exception, *, field: str) -> dict[str, Any]:
    """记不成、要人答一句时的回话：``say`` 照放在卡上，``identity`` 是点“按原样入账”认下的那件事。"""
    from backend.architecture.profile_registry import get_runtime_registry

    identity = getattr(exc, "identity", None)
    said = get_runtime_registry().resolve_capability("platform.operations.composition", "refusal_text")(exc)
    return {**result, "error": said, "risk_code": getattr(exc, "risk_code", None) or "owner_lifecycle_conflict", "error_field": getattr(exc, "field", None) or field,
            "no_write_right": getattr(exc, "status_code", None) == 403,
            "observed_value": {"say": said, **({"occurrence_identity": identity} if identity else {}), **getattr(exc, "choices", {})}}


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


async def off_stock(erp, request) -> bool:
    """只补应付的，或者没有订单、买的又全是不管库存的（账本货品上的“管理库存”没勾）：没有东西要进仓，只开应付，不多出一张空的收货单。"""
    return request.only in ("bill", "late_bill") or not request.original and not any(line.rejected_qty for line in request.lines) and not any([
        line.kind != "service" if line.new_item else (await erp.get("Item", line.item_code, live=True)).get("is_stock_item") for line in request.lines])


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


NO_REJECTS = "坏了不能卖的该进不良品仓，账上没有勾成“拒收仓”的仓、或者不止一个，先退回原来的仓"


async def settle_rejects(erp, request, company: str):
    """有拒收、没写放哪的，和退回来坏了不能卖的，放进公司勾了“拒收仓”的那个仓（仓库自带的勾）；没有或不止一个就留空：
    拒收的照旧停下来问，退回来的照旧进原来的仓、备注说一句（样板机上写着“瓶子碎了”的退进了能卖的仓，12-29）。

    为什么（#4795 走查）：新公司第一张有拒收的送货单就停住，要先去账本后台建仓、回来再选。安装包现在建好这个仓，这里直接用。"""
    field = "warehouse" if request.goods_received == "damaged" else "rejected_warehouse"
    bad = [not getattr(line, field) and bool(field == "warehouse" or line.rejected_qty) for line in request.lines]
    if not any(bad):
        return request
    rows = await erp.list("Warehouse", fields=["name"], live=True, filters=[
        ["company", "=", company], ["is_rejected_warehouse", "=", 1], ["is_group", "=", 0], ["disabled", "=", 0]])
    if len(rows) != 1:
        return request if field != "warehouse" else request.model_copy(update={"remarks": "；".join(filter(None, (request.remarks, NO_REJECTS)))})
    return request.model_copy(update={"lines": [
        line.model_copy(update={field: rows[0]["name"]}) if put else line for line, put in zip(request.lines, bad, strict=True)]})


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
        prices = {Decimal(str(rows[0].get(name) or 0)) for name in ("rate", *(["price_list_rate"] if request.paper_total is not None else []))}  # 优惠摊进过单价的订单，送货单上还是原价：对不对得上看合计
        if request.tax_added and any(tax.get("included_in_print_rate") for tax in order.get("taxes") or []):
            prices.add(Decimal(str(rows[0]["net_rate"])))  # 原件未税单价＋税，随后仍逐行核票面合计
        if (line.rate is not None and line.rate not in prices
                or line.uom and line.uom != rows[0].get("uom") and (line.rate is None or (await erp.get("Item", rows[0]["item_code"], live=True)).get("is_stock_item"))):
            raise NeedsAnswer(f"第 {index} 行“{what}”和订单 {order['name']} 对不上：订单上按“{rows[0].get('uom')}”算、"
                              f"单价 {rows[0].get('rate')}。照订单记，把单位和单价改成订单上的；订单错了，先改订单")
        lines.append(line)
    if len({line.line for line in lines}) != len(lines):
        raise NeedsAnswer("原件上有两行对到了订单的同一行，请核对数量")
    return request.model_copy(update={"lines": lines})


async def draft(erp, request, *, target: str, company: str, party: str, day: str, asker: str = "", likely: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """没有订单的：照账本自带的往来方、货品带出拼货单，回（货单，要先建的主数据）。没价、单位对不上就停下来问。
    ``likely``：账上像是有这一张了，没价的先不问，接着一定会停下来问是不是同一张：是同一张就照账上的价，不用人填；答了是另一张再问价（#5281）。"""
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
            if unit and item.get("is_stock_item") and not (target == "Sales Order" and unit == "块"):  # 按块下单时还不知道多重，发货按实发的改；账本那头也只放过这一种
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
        if rate is None and not likely:
            missing.append(f"第 {index} 行“{name}”原件没写单价，账上也没有这个单位的价，填上单价再入账；白送的填 0")
        if line.rejected_qty and not line.rejected_warehouse:
            missing.append(f"第 {index} 行“{name}”有拒收，选好放拒收货的不良品仓再入账；货当场退回去了的，把拒收改成 0")
        rows.append({
            "item_code": detail["item_code"], "qty": float(line.qty), "uom": detail.get("uom"),
            "conversion_factor": detail.get("conversion_factor"), "rate": float(rate or 0),
            "warehouse": line.warehouse or detail.get("warehouse"), "batch_no": line.batch_no, "serial_no": "\n".join(line.serial_nos),
            "use_serial_batch_fields": int(bool(line.batch_no or line.serial_nos)), **free_line_fields(rate),
            **({"price_list_rate": float(rate or 0)} if target in ("Purchase Invoice", "Purchase Receipt", "Sales Order") else {}), **order_marks(line, detail.get("item_name")),
            **({"received_qty": float(line.qty + line.rejected_qty), "rejected_qty": float(line.rejected_qty),
                "rejected_warehouse": line.rejected_warehouse} if target == "Purchase Receipt" else {})})
    if missing:  # 价多半就在没办完的订单上，先提那张
        orders = await open_orders(erp, request, party, [line.item_code for line in request.lines if line.item_code], asker=asker)
        raise NeedsAnswer((f"这家还有没办完的订单 {'、'.join(orders)}，上面也有这些货。是这张订单的，在下面选上订单就行；不是的话，" if orders else "") + "。".join(missing))
    return {"company": company, field: party, "ignore_pricing_rule": 1, "items": rows,
            **{key: value for key in (prices, "currency") if (value := (head or {}).get(key))}}, masters


def order_marks(line, item_name: Any = "") -> dict[str, Any]:
    """客户订单一行上，客户自己的行号、批次、规格和这一行从哪来。没写的不出这几栏。"""
    return {key: value for key, value in (("bizhub_customer_order_line", line.order_line), ("bizhub_customer_delivery_batch", line.delivery_batch),
                                          ("bizhub_line_key", line.source), ("description", line.description or line.spec and " · ".join(filter(None, (str(item_name or line.item_name or ""), line.spec))))) if value}


def answerable(field: str, record_type: str) -> bool:
    """这种单子的读单表上有没有这一栏：没有的，点了选了都写不回去，不问。"""
    from backend.modules.platform.agent_runtime.public import get_runtime_record_spec, owner_payload_schema_for_record

    return get_runtime_record_spec(record_type) is None or field in owner_payload_schema_for_record(record_type)["properties"]


async def open_orders(erp, request, party: str, codes: list[str], *, asker: str = "") -> list[str]:
    """这家没办完、也有这些货的订单。``asker`` 是谁读出来的那种单子：它没有“原单号”那一栏的不问（群里报的采购，从来是直接记）。"""
    if not answerable("original", asker or request.record_type):
        return []
    field, _, order, progress, _ = DIRECT.get(request.record_type, ("customer", "", "", "", ""))
    return sorted({row["name"] for row in await erp.list(order, fields=["name"], live=True, filters=[
        [field, "=", party], ["docstatus", "=", 1], ["status", "not in", ["Closed", "On Hold"]], [progress, "<", 100],
        [f"{order} Item", "item_code", "in", codes]])}) if order and codes else []


def goods_of(said: dict[str, Any], record_type: str) -> list[dict[str, Any]]:
    """这一张上的货，照账本认单的样子：货品、合格数和拒收数；折让不看货品，只看一共少收多少。"""
    lines = said.get("lines") or []
    if record_type == "allowance":
        return [{"amount": str(said.get("allowance_total") or sum((Decimal(str(line.get("qty") or 0)) * Decimal(str(line.get("allowance_rate") or 0)) for line in lines), Decimal(0)))}]
    return [{"item_code": line.get("item_code") or line.get("item_name"), "qty": str(line.get("qty") or 0), "rejected_qty": str(line.get("rejected_qty") or 0),
             **({"amount": str(Decimal(str(line.get("qty") or 0)) * Decimal(str(line["rate"])))} if record_type in ("purchase_receipt", "purchase_return") and line.get("rate") is not None else {})} for line in lines]


def companion_goods(said: dict[str, Any], record_type: str, day) -> list[dict[str, Any]]:
    """同批别张单的货。旧决定一张可列几家，按各家各自的货、重量和单号交给账本，不能拿第一家代整批。"""
    role = role_of(record_type)
    dated = str(said.get("business_date") or day or "")[:10]
    if "entries" not in said:
        return [{"party": said.get(f"{role}_canonical_name") or said.get(f"{role}_code") or "",
                 "goods": goods_of(said, record_type), "day": dated, "number": said.get("voucher"), "waybill": said.get("tracking_no")}]
    groups = {}
    for row in said.get("entries") or ():
        if record_type == "purchase_receipt":
            party = row.get("supplier_canonical_name") or row.get("supplier") or said.get("supplier") or ""
            item = row.get("item_code") or row.get("material_canonical_name") or row.get("item_name")
            qty = row.get("quantity") or 1
        else:
            party = row.get("customer_canonical_name") or row.get("customer_name") or said.get("customer_canonical_name") or said.get("customer_name") or ""
            item = row.get("item_code") or row.get("product_name") or row.get("item_name")
            qty = (row.get("weight_g") or row.get("quantity_num") or row.get("quantity") if record_type == "delivery"
                   else row.get("quantity") or row.get("weight_g"))
        groups.setdefault(party, []).append({"item_code": item, "qty": str(qty or 0), "rejected_qty": "0",
            **({"amount": str(row["total_amount"])} if record_type == "purchase_receipt" and row.get("total_amount") is not None else {})})
    return [{"party": party, "goods": goods, "day": dated,
             "number": (said.get("customer_order_no") or said.get("order_no")) if record_type == "sales_order" else None,
             "waybill": said.get("tracking_no") if record_type == "delivery" else None} for party, goods in groups.items()]


def asked_goods(goods: list[dict[str, Any]]) -> str:
    """问“是不是记过”时的货，答复按它认：金额不算在里面，只有一样金额的（折让）才算。哪里问都用这一个，不然答过一次还会再问。"""
    return digest_json([{name: value for name, value in row.items() if name != "amount" or len(row) == 1} for row in goods])


async def earlier_pages(ids: list[int]) -> list[Any]:
    """读单说这张还包含前面停着的那几页：把那几件待审取出来。少一件都不记，免得只补上半张。"""
    from backend.architecture.profile_registry import get_runtime_registry

    reviews = get_runtime_registry().resolve_capability("platform.agent_runtime.composition", "review_todo_store")
    found = await reviews.list_wechat_reviews(ids=ids)
    if {int(page.id) for page in found} != {int(number) for number in ids}:
        raise ValueError("前几页停着的那几件没有找全")
    return found


async def seen_before(erp, request, message: Any, *, target: str, company: str, party: str, day: str, key: str, batch: dict[str, Any] | None = None) -> dict[str, Any]:
    """账上记过没有、像不像，只问账本里那一处（扩展包 ``same_one``，#4985）。回它的话，加上是哪种单（``target``）、有人答过不是哪几张（``denied``）、问的时候的货（``goods``）。
    ``batch``：一条读数里报了几家采购的（见 ``read_together``），几家一起对，这一家换成在账上认准的样子。"""
    from backend.modules.platform.agent_runtime.public import read_together

    goods = goods_of(request.model_dump(), request.record_type)
    days = (batch or {}).pop("days", 3)  # 常买同规格的公司自己收窄（``days``）：隔几天再买一样多是常事，天天问没意思
    own, asked = {"party": party, "goods": goods, "day": day, "number": request.voucher, "waybill": request.tracking_no,
                  **({"against": request.original} if target in ("Delivery Note", "Purchase Receipt") and request.record_type in ("sales_return", "purchase_return") else {})}, asked_goods(goods)
    if batch:
        batch = {**batch, "own": list(batch["own"])}
        batch["own"][batch["index"]] = {**batch["own"][batch["index"]], **own}
    else:
        batch = {"record_type": "purchase_receipt" if request.record_type == "purchase_return" else request.record_type, "own": own}
    batch.setdefault("shape", lambda said: companion_goods(said, request.record_type, day))
    known = await read_together(message, doctype=target, goods=asked, **batch) if message else {"rows": [{**own, "messages": []}], "index": 0, "distinct_from": [], "redo": False}

    # ``paper``：纸上写的，补开应收应付之前拿去和账上那张对。只写了优惠、税没写合计的，照纸上算该付多少（同 ``paper_total``）。
    total = request.paper_total
    if total is None and (request.discount or request.tax_added) and all(line.rate is not None for line in request.lines):
        total = sum(line.rate * line.qty for line in request.lines) + (request.tax_added or 0) - (request.discount or 0)
    paper = {
        "total": total if total is None else str(total), "lines": [{name: value if value is None or name in ("item_code", "uom") else str(value) for name, value in (
            ("item_code", line.item_code or line.item_name), ("uom", line.uom), ("qty", line.qty), ("rejected_qty", line.rejected_qty), ("rate", line.rate))} for line in request.lines]}
    # 只有要记货的那张才比原货单，不能把分批履行的订单或只补应付的来源当成这次收发货。
    row = known["rows"][known["index"]]
    if _OWES.get(target) == request.record_type and request.only not in ("bill", "late_bill"):
        row["paper"] = paper
        if known.get("same_as") and not row.get("formal_refs"):
            # 本次用来查账的已答原单不写回提问行，否则再次确认时和最初无引用的交单对不上。
            known["rows"][known["index"]] = {**row, "formal_refs": [f"{target}:{known['same_as']}"]}
    seen = await erp.read_method("bizhub_erp.same_one.look", payload=json.dumps({
        "doctype": target, "where": {"company": company, **({} if target in ("Sales Order", "Purchase Order") else {"is_return": int(request.record_type in ("sales_return", "purchase_return", "allowance"))})},
        **known, "redo": known["redo"] or bool(erp.replica_identity), "days": days, "pages": True, "source_key": key,
        "include_bills": request.record_type == "purchase_receipt" and not request.original and not known.get("same_as")}, ensure_ascii=False))
    target = seen.get("target", target)
    if same := known.get("same_as"):  # 答过同一张后，原单若变了也不能落到新记货（#5281）。
        if seen["names"] != [same] or seen.get("kind") not in (None, "alike", "paper"):
            raise NeedsAnswer(f"答复指明的原单 {same} 与当前核到的单不一致，请重新核对原单。")
        seen = {**seen, "status": "recorded", "names": [same], "same": True, "fills": known.get("fills")}
    return {**seen, "target": target, "denied": known["distinct_from"], "goods": asked, "paper": paper, "rows": [row],
            "where": {"company": company, "is_return": 0} if row.get("paper") else {}}


def at_party(stopped: dict[str, Any], party: str, parties: int) -> dict[str, Any]:
    """一条消息报了几家、有一家记不了：停下来的话里写明卡在哪一家，不然看的人要拿原件一家一家对（总管 12-29）。"""
    if parties < 2:
        return stopped
    lead, asked = f"这条消息报了 {parties} 家，卡在“{party}”：", stopped.get("observed_value")
    return {**stopped, "error": f"{lead}{stopped['error']}", **({"observed_value": {**asked, "say": f"{lead}{asked['say']}"}} if isinstance(asked, dict) and asked.get("say") else {})}


def likely_recorded(seen: dict[str, Any], target: str) -> NeedsAnswer:
    from backend.modules.platform.operations.public import recorded_question

    asked = recorded_question(seen, doctype=target, goods=seen["goods"], rows=seen["rows"], where=seen["where"])
    return NeedsAnswer(asked.pop("say"), code="formal_relation_ambiguous", identity=asked.pop("occurrence_identity"), **asked)


async def require_distinct_movement(erp, request, doc: dict[str, Any], seen: dict[str, Any], *, target: str, order: dict[str, Any] | None,
                                    unpriced: list[str], collect: Callable[..., Awaitable[Any]], company: str, asker: str = "", day: str = "") -> None:
    """像是记过的那张（``seen``），或者没选订单、这家却有没办完的订单也是这些货：先停下来问。答过“是另一张”的才往下记。
    选了订单的照选的记：是哪张由看过原图的认，这里不再拿别的订单去驳（所有者 12-27）。

    为什么：同一张送货单换个说法、隔几天再发，或先发文字后补照片，没有凭证号就认不出是同一张，会多发一次货、多一笔应收。"""
    field = role_of(request.record_type)
    codes = sorted({row["item_code"] for row in doc["items"] if row.get("item_code")})
    alike, ordering = seen["names"] if seen["status"] == "ask" else [], target in ("Sales Order", "Purchase Order")
    # 没有货要收、只记应付的：发票先来、付款时已经记过的那张就是这一笔，留着它（#5281）。有货要收的见 ``billed_before``。
    if not alike and request.record_type != "purchase_return" and (target == "Purchase Invoice" or request.only in ("bill", "late_bill")) and (same := [
            row for row in await waiting_bills(erp, doc, day=day) if row["name"] not in seen["denied"]]):
        alike, seen = [same[0]["name"]], {**seen, "doctype": "Purchase Invoice", "numbered": True, "fact": f"{billed_when(same[0])}已经记过应付 {same[0]['name']}，金额正好一样。",
                                          "then": "就是这一笔，点“不入账”；是另外买的，点“按原样入账”。"}
    fills, scope = await missing_from(erp, request, seen, collect=collect, day=day, company=company) if alike else ("", {})
    # 一条来源拆成几家，哪怕这张开足了也只认这张。整条“不入账”会把其余新货一起关掉（#5281）。
    if not fills and scope and "at" in seen["rows"][0] and seen["rows"][0].get("paper") and seen.get("doctype") == target:
        fills = "这张只补凭据，同报的其余单据各自核对"
    if fills:
        seen = {**seen, "then": seen["then"].replace("点“不入账”", f"点“是同一张”，货不再记，{fills}")}
    orders = [] if order else [name for name in await open_orders(erp, request, doc[field], codes, asker=asker) if name not in seen["denied"]]
    if not alike and not orders:
        return
    identity = {**({"check": seen["check"]} if seen.get("check") else {}), "doctype": seen["doctype"] if alike else target, "rows": seen["rows"], "where": seen["where"], "recorded": alike, "orders": orders, **({"goods": seen["goods"]} if alike else {}), **({"fills": scope} if fills else {}), "why": "".join((
        f"{seen['fact']}{'' if not ordering else '要改那张，在下面选上它；' if answerable('original', asker or request.record_type) else '要照这次的改，到账本的那张订单上改，改完点“不入账”；'}{seen['then']}" if alike else "",
        f"这家还有没办完的订单 {'、'.join(orders)}，上面也有这些货。是这张订单的，在下面选上订单；不是，点“按原样入账”。" if orders else "",
        *(f"{text}。" for text in unpriced)))}  # 价一起摆上，点一次两样都算：分两张卡问，后一张会把前一张的答复冲掉，来回问
    other = {"，".join(filter(None, (f"是另一张，不是已记的 {'、'.join(alike)}" if alike else "", orders and "不是这几张订单的"))): AS_ASKED} if seen.get("other", True) else {}
    skip = {f"是同一张：货不再记，{fills}": SAME_ONE} if fills else {"已经记过或不用记：不入账": NOT_BOOKED}
    raise NeedsAnswer(identity["why"], code="formal_relation_ambiguous", identity=identity, answers={
        **{f"是订单 {name} 的": filled(original=name, **{f"lines/{index}/line": None for index in range(len(request.lines))}) for name in orders},
        **({} if alike and not seen["numbered"] else skip if alike else other)},
        owner_answers={**(other if alike else {}), **(skip if alike else {})})


def blank_numbers(request, doc: dict[str, Any]) -> dict[str, str]:
    """纸上写着、账上那张空着的单号和运单号：{栏: 填什么}。写着别的号的不动。"""
    if doc["doctype"] == "Purchase Receipt":
        said = {"supplier_delivery_note": request.voucher, "lr_no": request.tracking_no}
        return {field: value for field, value in said.items() if value and not doc.get(field)}
    written = str(doc.get("instructions") or "")
    return {"instructions": "；".join(filter(None, (written, f"凭证 {request.voucher}")))} if request.voucher and "凭证" not in written else {}


def cash_key(doc: dict[str, Any]) -> str:
    """补当场收的钱认哪把来源键：跟着账上那张货单，不跟着这次的消息，隔几天换一条消息再发也认得出收过（#5281）。
    改过的货单键后面多了 ``~n``，收款还是改之前那把；手工录的没有键，拿单号当。"""
    amended = doc.get("amended_from")
    key = doc.get("bizhub_source_key") or f"bos:fulfillment:{doc['name'].rpartition('-')[0] if amended else doc['name']}"
    return key.partition("~")[0] if amended else key


async def still_owed(erp, request, doc: dict[str, Any], paper: dict[str, Any]) -> dict[str, Any] | None:
    """账上这张货单还差多少应收应付没开，和纸上写的对不对得上（``differs``），只在账本里算。没有要开的回 None。"""
    due = await erp.read_method("bizhub_erp.ledger_apply.bill_due", doctype=doc["doctype"], name=doc["name"], paper=json.dumps(paper), **await spot_ask(request))
    prices = ""
    if due and due["unpriced"]:
        prices = "、".join(f"{line['item_name']} 每{line['uom']} {float(line['rate']):.12g} 元" for line in doc["items"])
        prices = f"（纸上没写价，账上是{prices}）"
    return due and {**due, "says": f"账上那张和这张对不上（{due['differs']}），先把 {doc['name']} 改对再答，再补开{'应收' if doc['doctype'] == 'Delivery Note' else '应付'}" if due["differs"]
                    else f"补开{'应收' if doc['doctype'] == 'Delivery Note' else '应付'} {due['amount']:.12g} 元{prices}"}


async def ask_unbilled(erp, request, doc: dict[str, Any], seen: dict[str, Any], *, party: str, day: str, collect: Callable[..., Awaitable[Any]], company: str, asker: str) -> None:
    """同源或同号的货单已记，可应收应付一张没开：照像是同一张那样问，答了由 ``fill_in`` 比合计、补开。开过的照旧算记过，不问。

    为什么：收货先手工记了、没开应付，送货单再来只认单号就回“记好了”，少记一笔应付，纸上合计不一样也没人知道（样板机 12-30，#5281）。"""
    if doc["doctype"] not in _OWES or request.record_type not in _OWES.values() or request.only:
        return
    if not blank_numbers(request, doc) and not await still_owed(erp, request, doc, seen["paper"]):
        return
    await require_distinct_movement(erp, request, {role_of(request.record_type): party, "items": []}, {
        **seen, "status": "ask", "doctype": doc["doctype"], "numbered": True, "other": False, "fact": f"货已经记在 {doc['name']}。",
        "then": "核实缺项后点“不入账”。"}, target=doc["doctype"], order=doc, unpriced=[], collect=collect, company=company, asker=asker, day=day)


async def spot_ask(request) -> dict[str, int]:
    """发货的来源没说收没收钱的，请账本看这家是不是现结客户、要不要当场替他记现金（只在账本 ``_spot_cash`` 判）。同批另有一笔收款写明付的就是这张的，账本还看不到，由这里告诉它。"""
    from backend.modules.platform.agent_runtime.public import paid_in_batch

    return {"spot": 1, "coming": int(await paid_in_batch())} if request.record_type == "delivery" and request.received_amount is None else {}


def spot_text(due: dict[str, Any] | None) -> str:
    return f"现结客户，记收现金 {due['amount']:.12g} 元" if due and due["spot"] == "" else ""


async def bill_for(erp, request, doc: dict[str, Any], *, target: str) -> dict[str, Any] | None:
    """这张还没记的货单要跟着开多少应收应付：只问账本，写的时候也由它照记好的货单开（``bill_goods``）。不用开的回 None。"""
    if not DIRECT[request.record_type][4] or request.only == "goods":
        return None
    asked = await spot_ask(request)
    due = await erp.read_method("bizhub_erp.ledger_apply.bill_due", goods=json.dumps({
        "doctype": target, **{field: doc.get(field) for field in ("company", "customer", "supplier")}, "items": [{field: row[field] for field in (
            "item_code", "qty", "rate", "conversion_factor", "rejected_qty", "bizhub_no_vat_invoice", "so_detail", "against_sales_order", "purchase_order_item", "purchase_invoice") if row.get(field) is not None} for row in doc["items"]]}, default=str), **asked)
    return due and {**due, "op": "bill_goods", "asked": asked}


def _fill_scope(request, doc, due, cash):
    """把当时摆出来的补项和原单绑在一起。账上后来才缺的那笔钱不能靠早先的“只补凭据”开出来（#5281）。"""
    role = role_of(request.record_type)
    scope = {"name": doc["name"], "company": doc["company"], "party": doc[role], **blank_numbers(request, doc)}
    if due:
        scope["bill_goods"] = {key: due[key] for key in ("doctype", "amount", "rows", "spot", "differs")}
    if cash and request.received_amount:
        scope["receive_payment"] = [str(request.received_amount), request.payment_method, request.reference_no]
    return scope


async def missing_from(erp, request, seen: dict[str, Any], *, collect: Callable[..., Awaitable[Any]], day: str, company: str) -> tuple[str, dict]:
    """账上那张像的，照这张纸还缺什么，说成“补开应收 1760 元，记收现金 500 元”；什么都不缺回空，照原来那句问。

    为什么（#5281）：总管先记了发货、没开应收，送货单再来，答“是同一张”就整张关掉，应收和当场收的 500 都没了，也没有提醒（样板机 12-29）。"""
    from backend.kernel.runtime.public import TradeMasterDataError

    if len(seen["names"]) != 1 or seen.get("doctype") not in _OWES or request.record_type not in _OWES.values() or request.only:
        return "", {}
    doc = await erp.get(seen["doctype"], seen["names"][0], live=True)
    if doc.get("docstatus") != 1:
        return "", {}
    due, cash = await still_owed(erp, request, doc, seen["paper"]), ""
    if due and not due["differs"]:
        cash = spot_text(due)
    if request.received_amount:
        cash = f"记收{request.payment_method or '款'} {float(request.received_amount):.12g} 元"
        try:  # 收过没有，照旧由收款那一处认
            cash = cash if (await collect(day=day, delivery=doc["name"], preview=True, key=cash_key(doc)))[0] else ""
        except NeedsAnswer:  # 答完接着问，不许把纸上写的这笔丢了
            cash = f"当场收的 {float(request.received_amount):.12g} 元账上像是有了，接着再问"
        except TradeMasterDataError:  # 没写用什么付的：先认是不是同一张，再问这个
            cash += "（用什么付的接着再问）"
    numbers = written_numbers(request, blank_numbers(request, doc), tracking=not doc.get("lr_no"))
    says = "，".join(filter(None, (due and due["says"], cash, numbers and f"补上{numbers}")))
    return says, _fill_scope(request, doc, due, cash)


def written_numbers(request, blank: dict[str, str], *, tracking: bool) -> str:
    return "、".join(filter(None, (request.voucher and blank.keys() & {"instructions", "supplier_delivery_note"} and f"单号 {request.voucher}",
                                  request.tracking_no and tracking and f"运单号 {request.tracking_no}")))


async def fill_in(erp, request, doc: dict[str, Any], *, seen: dict[str, Any], terms: dict[str, Any], key: str, collect: Callable[..., Awaitable[Any]], day: str, company: str,
                  preview: bool, held: list[dict[str, Any]] | None = None) -> dict[str, str]:
    """认下是同一张以后，货单不动，补开它的应收应付、记当场收的钱、补上空着的单号，同成同败。没有要补的什么都不写。
    真办之前再和纸上对一遍：问和答之间账上那张可能改过。对不上的停下，那张改对了再答。"""
    due, ref, actions = await still_owed(erp, request, doc, seen["paper"]), doc["name"].replace(".", "-"), []
    cash = request.received_amount and (await collect(day=day, delivery=doc["name"], preview=True))[2]
    blank = blank_numbers(request, doc)
    if not (due or blank or cash):
        return {}
    current = _fill_scope(request, doc, due, cash)
    agreed = seen.get("fills")
    if (due and due["differs"] or not isinstance(agreed, dict)
            or any(agreed.get(key) != value for key, value in current.items())):
        # 卡片指纹没变也可能有应付撤销、退货或收款变化。再把当前会补的逐项给人看，不沿用旧答复。
        await require_distinct_movement(erp, request, doc, {
            **seen, "status": "ask", "doctype": doc["doctype"], "numbered": False, "other": False,
            "fact": f"{doc['name']} 要补的内容变了，请重新核实。", "then": "核实缺项后点“不入账”。"},
            target=doc["doctype"], order=doc, unpriced=[], collect=collect, company=company, day=day)
    if blank:
        fresh = await erp.get(doc["doctype"], doc["name"], live=True)  # 运单号刚补过的，版本已经变了
        actions.append({"op": "change", "doctype": doc["doctype"], "name": doc["name"], "expected_modified": fresh["modified"],
                        "values": blank, "note": f"原件再来，补上{written_numbers(request, blank, tracking='lr_no' in blank)}"})
    if due:
        actions += [{"op": "bill_goods", "ref": f"bill-{ref}", "doctype": doc["doctype"], "name": doc["name"], "key": key, "note": f"货单 {doc['name']} 早记过、没开，原件再来时补开",
                     "paper": seen["paper"], "fills": current["bill_goods"], "doc": terms, **await spot_ask(request), **({"paid_now": cash["amount"]} if cash else {})}]
    if cash:  # 应收早开过、只差收钱的也在这里记，和单号同成同败
        actions += [{"op": "receive_payment", "ref": f"cash-{ref}", "payload": {**cash, **({"original": doc["name"]} if due else {})}}]
    if held is not None:
        await hold(erp, key, held, actions)
        return {"held": ref}
    created = (await carry_out(erp, [key, "same", str(doc["modified"])], actions, preview=preview))["created"]
    return ({doc["doctype"]: doc["name"]} if blank else {}) | {doctype: created[name] for name, doctype in ((f"bill-{ref}", DIRECT[request.record_type][4]), (f"bill-{ref}c", "Payment Entry"), (f"cash-{ref}", "Payment Entry")) if created.get(name)}


_OWES = {"Delivery Note": "delivery", "Purchase Receipt": "purchase_receipt"}
def billed_when(bill: dict[str, Any]) -> str:
    return f"发票 {bill['bill_no']} 来的时候" if BILLED_FIRST[0] in bill["bizhub_source_key"] else f"{str(bill['posting_date'])[:10]} 付款的时候"


async def waiting_bills(erp, doc: dict[str, Any], *, day: str) -> list[dict[str, Any]]:
    """货还没记、应付先记了的（``BILLED_FIRST``），从早到晚：前后三个月里同一家、一样多钱、还没有收货单挂着的才算。
    人手记的应付不算：上个月同价买过一次、只记了应付的，会被当成这批货的，少记一笔欠款。"""
    worth = goods_worth(doc)
    currency = doc.get("currency") or next(iter([row["default_currency"] for kind, name in (("Supplier", doc["supplier"]), ("Company", doc["company"]))  # 货单没写币种，账本照这个先后取
        for row in await erp.list(kind, fields=["default_currency"], filters=[["name", "=", name]], live=True) if row["default_currency"]]), "")
    rows = [row for mark in BILLED_FIRST for row in await erp.list("Purchase Invoice", live=True, fields=["name", "modified", "bill_no", "posting_date", "bizhub_source_key", "bizhub_source_message", "total_taxes_and_charges"], filters=[
        ["docstatus", "=", 1], ["company", "=", doc["company"]], ["supplier", "=", doc["supplier"]], ["is_return", "=", 0], ["bizhub_source_key", "like", f"%{mark}%"],
        ["is_opening", "=", "No"], ["update_stock", "=", 0], ["currency", "=", currency],
        ["grand_total", "between", [float(worth - ROUNDING_TAIL), float(worth + ROUNDING_TAIL)]],
        ["posting_date", "between", [str(date.fromisoformat(day) + timedelta(days=step)) for step in (-92, 92)]]])] if worth else []
    hung = {row["bill"] for row in await erp.list("Purchase Receipt", live=True, fields=["`tabPurchase Receipt Item`.purchase_invoice as bill"], filters=[
        ["docstatus", "=", 1], ["Purchase Receipt Item", "purchase_invoice", "in", [row["name"] for row in rows]]])} if rows else set()
    return sorted((row for row in rows if row["name"] not in hung), key=lambda row: (str(row["posting_date"]), row["name"]))


async def billed_before(erp, request, doc: dict[str, Any], *, day: str, message: Any) -> dict[str, Any] | None:
    """这批货的应付早就记了的，回那一张：旧应付不撤，货单只记入库，挂到它上面（自带的两栏，账本就把货单算成已开票；旧应付的费用科目由
    扩展包 ``procurement_money.take_bill`` 改成“货到票未到”）。同一条消息里又有票又有货的直接挂；别的哪怕只有一张也问，谁跟谁有关系不由程序猜。

    为什么（#5278）：撤掉旧应付重开，挂着的付款、专票、锁了账的月份全要跟着搬，搬一样漏一样。"""
    from . import paper_total

    from backend.kernel.runtime.public import document_choices
    from backend.modules.platform.agent_runtime.public import BusinessAgentOwnerStateChanged

    if request.billed == "keep":
        return None
    rows = {row["name"]: row for row in await waiting_bills(erp, doc, day=day)}
    choices = document_choices.get()
    key = digest_json(["before", doc["supplier"], day, str(goods_worth(doc)), request.billed, getattr(message, "id", None)])
    versions = {name: str(row["modified"]) for name, row in rows.items()}
    if choices is not None and (key in choices or not isinstance(choices, dict)):
        if key not in choices or choices[key]["versions"] != versions:
            raise BusinessAgentOwnerStateChanged("owner_state_changed_after_preview:early_invoice")
        bill = rows.get(choices[key]["bill"])
    else:
        own = [row for row in rows.values() if message and str(row["bizhub_source_message"]) == str(message.id)]
        selected = [rows[request.billed]] if request.billed in rows else [] if request.billed else own
        bill = same_one(groups=[("invoice", rows, selected)]).get("match") if rows else None
        if choices is not None:
            choices[key] = {"bill": bill and bill["name"], "versions": versions}
    if not rows and not request.billed:
        return None
    said = {name: f"{billed_when(row)}记的 {name}" for name, row in rows.items()}
    if not bill:
        why = (f"选的 {request.billed} 已经挂了别的收货单，或者改过、作废了。" if request.billed else "") + (
            f"这批货的应付像是早就记过了，一样多钱的有 {len(said)} 张：{'；'.join(said.values())}。在“先记的那一笔”里选是哪一张，货只记入库，不再多记应付；" if said else "") + "都不是，选“是另外一笔”。选好再入账。"
    elif (float(bill["total_taxes_and_charges"] or 0) and not paper_total.included(await erp.get("Purchase Invoice", bill["name"], live=True), managed=True)
          or float(doc.get("total_taxes_and_charges") or 0) and not paper_total.included(doc, managed=True) or await erp.list("Item", fields=["name"], live=True, filters=[["name", "in", [row["item_code"] for row in doc["items"]]], ["is_stock_item", "=", 0]])):
        why = f"先记的应付 {bill['name']} 或者这张货单单列了税，或者这批货里有不进库存的，账上分不开，挂不上去。请到账本把那张应付作废，再回来入账，货和应付一起重记；不是同一笔的，选“是另外一笔”。"
    else:
        line = (await erp.get("Purchase Invoice", bill["name"], live=True))["items"][0]["name"]
        for row in doc["items"]:
            row.update(purchase_invoice=bill["name"], purchase_invoice_item=line)
        return bill
    raise NeedsAnswer(why, code="formal_relation_ambiguous", identity={"doctype": "Purchase Invoice", "billed": {**said, "keep": "是另外一笔，再记一张应付"}, "defaults": {"/billed": None}, "why": why},
                      answers={f"是这一张的货：{text}": filled(billed=name) for name, text in said.items()}, owner_answers={"都不是，是另外一笔：再记一张应付": filled(billed="keep")})


def bill_terms(request) -> dict[str, Any]:
    """跟着货单开的、单独开的应收应付都填的几栏：到期日让账本自己算；先收先付的钱自动抵上。
    自己人垫的不拿这家的预付抵（#5072）；供应商档案上勾了“这家付款先挂着”的，账本的应付单自己不抵。
    发货的应收，抵不抵、带不带税表和条款由企业定（``delivery_bill_terms``，总管卡和值班台也用这一份）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    ours = get_runtime_registry().resolve_capability("sales_settlement.invoices", "settlement_policy")().delivery_bill_terms if request.record_type == "delivery" else {}
    return {"due_date": None, "payment_schedule": [], "allocate_advances_automatically": int(not request.paid_by), **ours,
            **({"bill_date": request.bill_date.isoformat()} if request.bill_date else {}), **({"remarks": request.remarks} if request.remarks else {})}


def bill_from(request, original: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """只补一笔应付、不动货的：从原来那张收货单（货早收了、价后定）或订单（外协的加工费）用账本自带的“生成发票”开，价和数照这次的。
    回（要开的那张，这几行长什么样给查重和看的人用）。原单上没说到的行这次不开。"""
    said, rows = {line.line: line for line in request.lines}, original.get("items") or []
    if len(said) != len(request.lines) or None in said or not said.keys() <= {row["name"] for row in rows}:
        raise NeedsAnswer(f"{original['name']} 上找不全这几行，核对是哪张单、哪一行再入账", code="formal_relation_ambiguous")
    if original.get("is_return") or original.get("status") == "Closed" or request.only == "late_bill" and any(Decimal(str(row.get("billed_amt") or 0)) for row in rows if row["name"] in said):
        raise NeedsAnswer(f"{original['name']} 是退货的、已经关了，或者这几行开过应付了，不能再开。核对是哪次收的货再入账", code="formal_relation_ambiguous")
    for row in rows:
        if (line := said.get(row["name"])) and (line.rate is None or line.uom and line.uom != row["uom"] or request.only == "late_bill" and line.qty != Decimal(str(row["qty"]))):
            raise NeedsAnswer(f"“{row.get('item_name') or row['item_code']}”和 {original['name']} 对不上：那张上是 {float(row['qty']):g} {row['uom']}，这次写的是 {float(line.qty):g} {line.uom or row['uom']}。对着原件核好再入账",
                              code="numeric_closure_failed")
    # 说的多少就欠多少：原单上的税、整单优惠、抹零不跟过来，开出来不是这个数就整笔不记。
    owed = sum((line.qty * line.rate).quantize(Decimal("0.01"), ROUND_HALF_UP) for line in said.values())
    if owed != (want := owed + (request.tax_added or 0) - (request.discount or 0) if request.paper_total is None else request.paper_total):
        raise NeedsAnswer(f"各行加起来 {float(owed):,.2f} 元，原件要付的是 {float(want):,.2f} 元，没有记。数量、单价读错了就改；有优惠、另加税的，把单价改成实际付的，“优惠”“税”清空", code="source_text_conflict")
    return ({"doctype": "Purchase Invoice", "from": {"doctype": original["doctype"], "name": original["name"]}, "owed": float(owed), "doc": {
        "taxes_and_charges": None, "taxes": [], "discount_amount": 0, "additional_discount_percentage": 0, "disable_rounded_total": 1}, "rows": [
        {"table": "items", "row": row["name"], **({"values": {"qty": float(line.qty), "rate": float(line.rate), **({"description": line.description} if line.description else {})}} if (line := said.get(row["name"])) else {"delete": True})} for row in rows]},
        {"company": original["company"], "supplier": original["supplier"], "items": [
            {"item_code": row["item_code"], "qty": float(line.qty), "uom": row["uom"], "rate": float(line.rate)} for row in rows if (line := said.get(row["name"]))]})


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
    edit = {"op": "change", "doctype": "Item", "name": code, "expected_modified": str(item["modified"]), "note": note}
    with suppress(LedgerError):  # 单上用过的改不动
        await carry_out(erp, [code, "unstock", str(item["modified"])], [{**edit, "values": {"is_stock_item": 0}}], preview=False)
        return code
    new = f"{code}（不管库存）"
    actions = new_masters(f"unstock:{code}", [{"doctype": "Item", "doc": {
        **{field: item[field] for field in ("item_name", "item_group", "stock_uom")}, "item_code": new, "is_stock_item": 0}}])
    for order, progress, due in (("Sales Order", "per_delivered", "delivery_date"), ("Purchase Order", "per_received", "schedule_date")):
        for name in {row["name"] for row in await erp.list(order, fields=["name"], live=True, filters=[
                ["docstatus", "=", 1], ["status", "not in", ["Closed", "On Hold"]], [progress, "<", 100], [f"{order} Item", "item_code", "=", code]])}:
            doc = await erp.get(order, name, live=True)
            actions.append({"op": "change", "doctype": order, "name": name, "expected_modified": str(doc["modified"]), "note": f"“{code}”{note}", "items": [
                {"docname": row["name"]} if row["item_code"] != code else
                {"item_code": new, **{field: row[field] for field in ("qty", "rate", "uom", "conversion_factor", due)}} for row in doc["items"]]})
    await carry_out(erp, [code, "replace", str(item["modified"])], [*actions, {**edit, "values": {"disabled": 1}, "note": f"{note}，换成 {new}"}], preview=False)
    return new


async def claim_for(records, request, *, supplier: str, day: str) -> dict[str, Any]:
    """自己人垫钱的那条报销待办，指着店家那张应付，等老板批。它开着，应付就暂缓付款（扩展包 hold_lent_bill）；多少钱看应付，这里不写（#5072）。"""
    from backend.config import settings

    goods = "、".join(dict.fromkeys(line.item_name or line.item_code for line in request.lines))
    return {"bizhub_todo_key": f"expense-claim:entry:{uuid.uuid4()}", "allocated_to": await records._todo_recipient(roles=[settings.erpnext_owner_role]),
            "date": day, "reference_type": "Purchase Invoice", "description": f"原因：{request.paid_by}垫钱向{supplier}买 {goods[:80]}，批准后转成欠{request.paid_by}"}


async def lent_claim(erp, records, request, receipt: str, *, target: str, preview: bool) -> str:
    """员工垫钱的那张收货，替他开的那条报销待办：和应付一起开的（``book``）。记的时候没说、后来才说是谁垫的，这时补开。"""
    bills = await records.list("Purchase Invoice", live=True, fields=["name", "supplier_name", "posting_date", "grand_total", "rounded_total", "outstanding_amount"], filters=[
        ["docstatus", "=", 1], ["is_return", "=", 0], ["name", "=", receipt] if target == "Purchase Invoice" else ["Purchase Invoice Item", "purchase_receipt", "=", receipt]])
    if found := bills and await records.list("ToDo", fields=["name"], live=True, filters=[
            ["bizhub_todo_key", "like", "expense-claim:entry:%"], ["reference_type", "=", "Purchase Invoice"], ["reference_name", "in", [bill["name"] for bill in bills]]]):
        return found[0]["name"]
    if not bills or bills[0]["outstanding_amount"] < (bills[0]["rounded_total"] or bills[0]["grand_total"]):
        raise NeedsAnswer(f"{receipt} 早就记过了，它的应付已经付过或抵掉了，没有替{request.paid_by}交报销。先核对是谁付的：不是自己人垫的，把“谁先垫的钱”清空；真是垫的，先到账本里把挂上的付款撤下来，再点一次")
    claim = await claim_for(records, request, supplier=bills[0]["supplier_name"], day=str(bills[0]["posting_date"]))
    return (await carry_out(erp, claim["bizhub_todo_key"], [
        {"ref": "claim", "op": "create", "doctype": "ToDo", "key": claim["bizhub_todo_key"], "doc": {**claim, "reference_name": bills[0]["name"]}},
        {"op": "comment", "doctype": "Purchase Invoice", "name": bills[0]["name"], "note": f"{request.paid_by}垫的钱，先暂缓付款，等老板批"}], preview=preview))["created"]["claim"]


async def open_prices(erp, prepared: Prepared, *, company: str, party: str, likely: bool = False) -> dict[str, Any] | None:
    """拼好的发货单上来源没写价的行补价：先用挂着的订单那一行的价（单位一样的），没有的照账本自带的取价（这家客户的价目表、通用价），和 ``draft`` 同一个取法；
    照价目表补的不是谈定的价，应收打“估价”。中间核一遍 ``settle``，记不得就回为什么。
    一行价都没有的停下来：开出来是 0 元、账本当成已收清，应收凭空没了（所有者 12-14）。写明 0 价的赠样、一部分价待定的照记。``likely`` 同 ``draft``。"""
    doc = prepared.doc
    for name in {row["against_sales_order"] for row in doc["items"] if row.get("rate") is None and row.get("so_detail")}:
        agreed = {line["name"]: line for line in (await erp.get("Sales Order", name, live=True))["items"]}
        for row in doc["items"]:
            if row.get("rate") is None and (line := agreed.get(row.get("so_detail"))) and line["uom"] == row["uom"] and line["rate"]:
                row["rate"] = line["rate"]
    unpriced = [row for row in doc["items"] if row.get("rate") is None]
    if stopped := await prepared.settle():
        return stopped
    waiting = [row for row in unpriced if row.get("rate") is None]
    head = await erp.read_method("erpnext.accounts.party.get_party_details", party=party, party_type="Customer", company=company, doctype="Delivery Note", posting_date=doc["posting_date"]) if waiting else {}
    for row in waiting:
        detail = await _entry("item_details")(erp, company=company, doctype="Delivery Note", item_code=row["item_code"], party=party, qty=row["qty"],
                                              uom=row.get("uom") or "", warehouse=row.get("warehouse") or "", transaction_date=doc["posting_date"],
                                              price_list=str((head or {}).get("selling_price_list") or ""), currency=str((head or {}).get("currency") or ""))
        row["rate"] = float(detail.get("rate") or detail.get("price_list_rate") or 0)
    if any(row["rate"] for row in unpriced):  # 没补上、还待定的那行不算估价
        prepared.terms["bizhub_estimated"] = 1
    if waiting and not likely and not any(row["rate"] for row in doc["items"]):
        raise NeedsAnswer(f"{party} 这票货一行价都没有（来源没写价，价目表也没有这家客户或通用价），不能记成 0 元已收：补上价再记；确是赠样、免费的，写明后再记")
    return None


async def take_cash(erp, request, message: Any, *, db: Any, party: str, day: str, key: str, seen: dict[str, Any], company: str, delivery: str = "", preview: bool, asker: str = "", writes: bool = True) -> tuple[str, str, dict[str, Any] | None]:
    """当场收的钱跟着这张单记一笔收款（账本自带的“现结”），走收款唯一的那个写入口，先挂这张单的应收。回给人看的一句（早就记过的回空）、收款单号，和交给那个写入口的整份（货单还没记的，交给 ``book`` 一起记）。
    为什么（#5072）：“通下水道，收现金 200”只记了收款，成了客户预付，这笔活不算收入。销售单上点“当场收款”账本也行，可是收款单里看不到它，同一笔再发来会收两遍。
    ``writes``：没有记账权的账号先来看一眼的，写入口不收他的，直接问账本记过没有（同一处认）。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.kernel.runtime.public import preview_only
    from backend.modules.platform.agent_runtime.public import owner_threshold
    from backend.modules.platform.operations.public import chosen_payment_mode, payment_together, unverified_mode_note

    # 这张单自己收过的那笔认来源键：没写日期的隔几天重拍，日子对不上，会再收一遍。
    mine, amount = await erp.list("Payment Entry", fields=["name"], live=True, filters=[["docstatus", "=", 1], ["bizhub_source_key", "like", f"{key}:cash%"]]), str(request.received_amount)
    together = await payment_together(message, record_type=request.record_type, role="customer", asker=asker, own={
        "party": party, "amount": amount, "day": day, "number": request.reference_no, **({"doc": mine[0]["name"]} if mine else {})})
    mode = await chosen_payment_mode(request.payment_method, ask_unstated=not mine and bool(owner_threshold("procurement_settlement", "ask_unstated_payment_method")))
    owed = delivery and await erp.list("Sales Invoice", fields=["name"], live=True, filters=[["docstatus", "=", 1], ["outstanding_amount", ">", 0], ["Sales Invoice Item", "delivery_note", "=", delivery]])
    asking = {"customer": party, "posting_date": day, "amount": amount, "mode_of_payment": mode, "reference_no": request.reference_no, "bank_account": request.bank_account,
              "allocations": [], "original": delivery if owed else "", "auto_allocate": True, "source_key": f"{key}:cash", "source_message": str(int(message.id)),
              "basis": unverified_mode_note(mode, "", {"payment_entry": mine}), "days": 3, "redo": bool(erp.replica_identity), **{field: together[field] for field in ("rows", "index", "distinct_from")}}
    paid = asking["payment_choice"] = await erp.payment_choice(asking, company, True)
    if not writes or paid["status"] == "ask":
        paid = {**paid, "status": "already_done", "name": paid["names"][0]} if paid["status"] == "recorded" else paid
    with preview_only() if preview else nullcontext():
        paid = paid if not writes or paid["status"] == "ask" else await get_runtime_registry().resolve_capability("sales_settlement.receipts", "sales_money").receive_payment({**asking, "evidence_message_ids": [int(message.id)]}, db=db)
    said = f"当场收 {float(request.received_amount):g} 元（{mode or '付款方式未核实'}）"
    if paid["status"] == "choose_bank":
        raise NeedsAnswer.choose_bank(party, amount, paid["banks"])
    if paid["status"] != "ask":
        return ("", paid.get("name") or "", None) if paid["status"] == "already_done" else (f"{said}，一起记收款", paid.get("name") or "", asking)
    clear = answerable("received_amount", asker or request.record_type)
    raise NeedsAnswer(f"{said}。{paid['fact']}就是那一笔，{'把“当场收了多少”清空再入账' if clear else '先到那张收款单上把钱空出来，再点“按原样入账”，会先用它抵'}；是另外一笔，点“按原样入账”。", code="formal_relation_ambiguous",
                      identity={"distinct_from": paid["names"], "rows": [together["rows"][together["index"]]]},  # 当场收款的答复只管钱，不能排除同源货单
                      answers={"就是那一笔：这张照记，收款不再记": filled(received_amount=None)} if clear else {}, owner_answers={"是另外一笔：都记": AS_ASKED})


async def carry_out(erp, key: Any, actions: list[dict[str, Any]], *, preview: bool) -> dict[str, Any]:
    """一串动作一次办完：都成或都不成。本人在点的走页面确认口（按他本人权限判），写账账号走一次办完的口子。"""
    if erp.replica_identity:
        return await erp.page_apply({"key": digest_json(key)[:32], "actions": actions}, preview=preview)
    return await erp.apply(actions, preview=preview)


def _numbered(action: Any, refs: dict[str, str]) -> Any:
    """几家的动作拼在一起交：每家自己的“这张货单、这张应付”换成带号的，不串。"""
    if isinstance(action, dict):
        return {name: refs.get(f"${value}", f"${value}")[1:] if name == "ref" else _numbered(value, refs) for name, value in action.items()}
    if isinstance(action, list):
        return [_numbered(value, refs) for value in action]
    if not isinstance(action, str):
        return action
    ref, dot, rest = action.partition(".")  # “$goods.items.0”指的是刚开那张的哪一行
    return f"{refs.get(ref, ref)}{dot}{rest}"


async def hold(erp, key: str, held: list[dict[str, Any]], actions: list[dict[str, Any]]) -> None:
    """一条消息报了几家的，这一家的动作攒进去，等几家齐了一起交；新记的和补开的都走这里。"""
    refs = {f"${one['ref']}": f"${one['ref']}_{len(held)}" for one in actions if one.get("ref")}
    made = [one["doc"] for one in held if one["op"] == "create"]  # 两家都要新建的同一个单位只建一次
    held += [_numbered(one, refs) for one in actions if one["op"] != "create" or one["doc"] not in made]
    paid = [one["payload"] for one in held if one["op"] == "receive_payment" and not one["payload"].get("payment_choice")]
    # 几家都当场收了钱：互相写明，不把前一家刚记的当成这一家记过的。
    rows = [pay["rows"][pay["index"]] for pay in paid] + [row for pay in paid[-1:] for at, row in enumerate(pay["rows"]) if at != pay["index"]]
    for index, pay in enumerate(paid):
        pay.update(rows=rows, index=index)
    await carry_out(erp, [key, "held"], held, preview=True)  # 连前几家一起试算：抢同一批货这类，单看一家看不出；卡住了也知道是哪一家


def new_masters(key: str, masters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"ref": f"master{index}", "op": "create", "key": f"{key}:{index}", **master} for index, master in enumerate(masters)]


async def book(erp, doc: dict[str, Any] | None, *, target: str, key: str, note: str, message_id: int | None, day: str,
               masters: list[dict[str, Any]], money: dict[str, Any] | list[dict[str, Any]] | None, preview: bool, claim: dict[str, Any] | None = None,
               cash: dict[str, Any] | None = None, prepared: Prepared | None = None, held: list[dict[str, Any]] | None = None,
               due: Decimal | None = None, fixed: dict[int, float] | None = None, trial: bool = False) -> dict[str, str]:
    """单据和应收应付（退货、折让是红字单）、当场收的钱一次办完，都成或都不成。先收先付的款由账本自带的自动核销挂上。

    ``doc`` 是货单或订单，只减应收、不动货的没有；``money`` 是跟着开的那张（照货单开的见 ``bill_for``，由账本开；退的货开在几张应收上的，是几张红字），``before``、``after`` 是开红字前后要在收付款单、旧红字上办的动作；
    ``claim`` 是自己人垫钱的报销待办，指着跟着开的那张应付；``cash`` 见 ``take_cash``。
    ``held``：一条消息报了几家的，只把动作攒进去，几家齐了一起交（见 ``record_movement`` 的 ``batch``）；``due``：记成不是这个数就整笔退回；``fixed``、``trial`` 见 ``settle_total``。"""
    bills = money if isinstance(money, list) else [money] if money else []
    source = {"bizhub_source_key": key, "bizhub_source_message": str(message_id or ""), "posting_date": day, "set_posting_time": 1}
    actions = [*new_masters(key, masters), *(prepared.before if prepared else ()), *(step for bill in bills for step in bill.get("before", ()))]
    if doc:
        actions += [*({"op": "take_bill", "doctype": "Purchase Invoice", "name": name} for name in sorted({row["purchase_invoice"] for row in doc["items"] if row.get("purchase_invoice")})),
                    {"ref": "goods", "op": "create", "doctype": target, "key": key, "submit": not trial, "fixed": fixed or {}, "doc": {**doc, **source}},
                    {"op": "verify", "doctype": target, "name": "$goods", "fields": {} if due is None else {"grand_total": float(due)}, "rows": [
                        {"table": "items", "index": index, "values": {name: row[name] for name in ("item_code", "qty", "rate")}}
                        for index, row in enumerate(doc["items"])]},
                    {"op": "comment", "doctype": target, "name": "$goods", "note": note}, *(prepared.after if prepared else ())]
    for index, bill in enumerate(bills):
        if bill.get("op") == "bill_goods":
            actions.append({"op": "bill_goods", "ref": "money", "doctype": target, "name": "$goods", "key": key, "note": note, "doc": bill["doc"], **bill["asked"], **({"paid_now": cash["amount"]} if cash else {})})
            if bill["due"] is not None:
                actions.append({"op": "verify", "doctype": bill["doctype"], "name": "$money", "fields": {"grand_total": float(bill["due"])}})
            continue
        ref, own, owed = f"money{index or ''}", f"{key}:bill{index}" if index else key, bill.get("owed")
        bill = {name: value for name, value in bill.items() if name not in ("amount", "back", "before", "after", "against", "owed", "taken")}
        actions += [{"ref": ref, "op": "create", "key": own, **bill, "doc": {**bill["doc"], **source, "bizhub_source_key": own}},
                    *([{"op": "verify", "doctype": bill["doctype"], "name": f"${ref}", "fields": {"update_outstanding_for_self": 0}}]
                      if "update_outstanding_for_self" in bill["doc"] else []),  # 红字真挂在原单上才算数，不是就整笔退回
                    *([{"op": "verify", "doctype": bill["doctype"], "name": f"${ref}", "fields": {"grand_total": owed}}] if owed is not None else []),
                    {"op": "comment", "doctype": bill["doctype"], "name": f"${ref}", "note": note}]
    if claim:
        actions.append({"ref": "claim", "op": "create", "doctype": "ToDo", "key": claim["bizhub_todo_key"], "doc": {**claim, "reference_name": "$money" if bills else "$goods"}})
    if cash:
        actions.append({"ref": "cash", "op": "receive_payment", "payload": {**cash, "original": "$goods" if bills else ""}})
    actions += [step for bill in bills for step in bill.get("after", ())]
    if held is not None:
        await hold(erp, key, held, actions)
        return {}
    if trial:
        return (await carry_out(erp, [key, "book"], actions, preview=True))["totals"]["goods"]
    created = (await carry_out(erp, [key, "book"], actions, preview=preview))["created"]
    credits = [created[f"money{index}"] for index in range(1, len(bills)) if created.get(f"money{index}")]
    return {doctype: name for ref, doctype in (("goods", target), ("money", bills and bills[0]["doctype"]), ("moneyc", "Payment Entry"), ("cash", "Payment Entry")) if (name := created.get(ref))} | ({"credits": credits} if credits else {})


def unpriced_text(request, rows: list[dict[str, Any]]) -> list[str]:
    """原件没写单价、用了账上价的那几行，给人看的原话。老板看过这几句才算点过这个价。"""
    return [f"“{line.item_name or line.item_code}”原件没写单价，用的是账上的 {float(row['rate']):g} 元"
            for line, row in zip(request.lines, rows, strict=True) if line.rate is None and row["rate"]]


def goods_worth(doc: dict[str, Any]) -> Decimal:
    return Decimal(str(doc.get("grand_total") or 0)) or sum(Decimal(str(row["qty"])) * Decimal(str(row["rate"])) for row in doc["items"])


def ready_text(request, doc: dict[str, Any]) -> str:
    """发货、收货、订单预演过了、等人点时给他看的一句：合计多少，哪个价是账上取的、不是原件写的。"""
    return "；".join([f"货款合计 {float(goods_worth(doc)):g} 元", *unpriced_text(request, doc["items"])])


def business_day(payload: dict[str, Any], message: Any, original: dict[str, Any] | None) -> str:
    """单据日期照原件，没写用发来那天；原单补得晚的不早于原单日期（账本不许）。订单没写哪天下的、发来又比最早的交期还晚，
    就算最早交期那天下的，不问：客户晚发、补发订单是常事，交期没写错（总管 12-29，#5281）。"""
    day = date.fromisoformat(str(payload.get("business_date") or payload.get("sent_on") or message.wechat_timestamp.date())[:10]).isoformat()
    if not payload.get("business_date"):
        day = min([day, *(str(row["due_date"])[:10] for row in (payload, *(payload.get("lines") or ())) if row.get("due_date"))])
    return max(day, str((original or {}).get("transaction_date") or (original or {}).get("posting_date") or "")[:10])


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
