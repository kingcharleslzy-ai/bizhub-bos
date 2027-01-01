"""销售的钱直写口子的后端薄壳（T9，总管 11-18 定）：读单、值班台、统一更正写销售的钱都经这里，调扩展包
``bizhub_erp.sales_money`` 的同名方法，在 ERPNext 里一次办完。

只转调用：本地不存任何决定，不另算规则（规矩在扩展包的方法和单据事件里，页面、后台手改都过同一处）。
- “只预览”（``preview_only``，统一更正入口的预演、读单的试做）自动带 ``preview: true``：ERPNext 照做一遍再整体回滚。
- 被拦（拒收）抛 ``LedgerError``，原因是扩展包给的大白话；连不上抛 ``LedgerUnavailable``，读单照等待重试走。
- 调用方要给 ``source_key``（消息／单据身份）和 ``basis``（只放给人看的话，不拼内部号）；同一来源键重交判已办、零写入。
接口全文见共享笔记 ``t9-sales-money-direct-interface.md``。
"""

from __future__ import annotations

import re
from typing import Any, Mapping

METHODS = ("receive_payment", "set_payment_allocations", "create_sales_invoice", "cancel", "set_vat_allocations",
           "set_vat_face_lines")


async def call(method: str, payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    """调扩展包 ``bizhub_erp.sales_money.<method>``，返回它的结果（``status``/``docs``/``summary``/``name``）。
    ``payload`` 里给 ``evidence_message_ids``（证据消息号）且传了 ``db`` 时，这里取出群图片随请求带上，挂在新单上。"""

    from backend.kernel.runtime.public import is_preview_only
    from backend.modules.platform.operations.public import call_ledger_method

    from .erpnext_ledger import Ledger

    if method not in METHODS:
        raise ValueError(f"sales_money_method_unknown:{method}")
    preview = is_preview_only()
    return await call_ledger_method(Ledger.open, f"bizhub_erp.sales_money.{method}", payload, preview=preview, db=db)


async def receive_payment(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("receive_payment", payload, db=db)


async def set_payment_allocations(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("set_payment_allocations", payload, db=db)


async def create_sales_invoice(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("create_sales_invoice", payload, db=db)


async def cancel(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("cancel", payload, db=db)


async def set_vat_allocations(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("set_vat_allocations", payload, db=db)


async def set_vat_face_lines(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    """改一张销项增值税发票的整份票面货品行（提交后可改，不作废重开）：``{vat_invoice, face_lines, basis}``，
    ``face_lines`` 原样交读单读出的票面行。"""
    from backend.modules.platform.operations.public import printed_face_lines

    return await call("set_vat_face_lines", {**payload, "face_lines": printed_face_lines(payload.get("face_lines")) or []}, db=db)


def vat_original_number(notes: Any) -> str | None:
    originals = {
        value
        for listed in re.findall(
            r"(?:原票号|蓝字[^\d:：=]{0,12}号码)\s*[:：=]\s*([A-Za-z0-9-]+(?:\s*[、,，/和及]\s*[A-Za-z0-9-]+)*)", str(notes or ""),
        )
        for value in re.split(r"\s*[、,，/和及]\s*", listed) if value
    }
    return next(iter(originals)) if len(originals) == 1 else None


async def recorded_vat_invoices(invoice_number: Any) -> list[dict[str, Any]]:
    """读单问到的票号在 ERPNext 已经记过的增值税发票（读单关系里摆出来，由模型认是不是同一张）。"""
    from .erpnext_ledger import Ledger

    number = str(invoice_number or "").strip()
    if not number:
        return []
    ledger = Ledger.open()
    try:
        return await ledger.erp.list("VAT Invoice", fields=["name", "invoice_no", "posting_date", "party", "grand_total",
                                                            "direction"],
                                     filters=[["invoice_no", "=", number], ["docstatus", "=", 1]])
    finally:
        await ledger.close()


async def read_crystal_return_origins(
    *, customer, posting_date, crystal_id=None, external_crystal_id=None, original_weight=None,
    reference=None, needed=0, physical=True, message_id=None, po_number=None, shipment_num=None,
    posted_before=None,
):
    from backend.modules.inventory.public.erpnext import InventoryLedger
    from backend.modules.platform.operations.public import remap_prior_names
    from backend.modules.sales.public import return_origin

    ledger = InventoryLedger()
    try:
        refs = {"return_origin": reference}
        if reference:
            await remap_prior_names(refs, names={}, references=frozenset(refs), erp=ledger.erp)
        return await return_origin.read_origins(
            ledger, customer=customer, item_codes=(), stock_unit="克", before=posting_date,
            crystal_id=crystal_id, customer_shipment_no=external_crystal_id, original_weight=original_weight,
            reference=refs["return_origin"], needed=needed, physical=physical, excluded=await return_origin.own_returns(ledger, message_id),
            po_number=po_number, shipment_number=shipment_num, posted_before=posted_before,
        )
    finally:
        await ledger.close()


# ---------------------------------------------------------------- 发货单行的价、更正退货时跟着换的红字

async def price_no_vat_rows(doc: dict[str, Any]) -> None:
    """不开票、单价留空的发货行：这家客户没有专属价、只能取通用价时，按通用价折回未税价写进单价。

    价目表存的是最终成交价（开票价），通用价没有不开票的版本；不开票成交按 N 记（所有者 11-27“N×1.13 的 N 是未税价”，
    12-06 定不开票带未税价）。有客户专属价的留空，照账本自带的取价带客户价。"""
    from decimal import ROUND_HALF_UP, Decimal

    from .buyer_prices import item_price_is_valid, selling_price_list
    from .erpnext_ledger import Ledger
    from .policy import settlement_policy

    customer = doc["customer"]
    rows = [row for row in doc["items"] if row.get("rate") is None and row.get("price_list_rate") is None
            and int(row.get("bizhub_no_vat_invoice") or 0) and row.get("item_code")]
    if not rows:
        return
    ledger = Ledger.open()
    try:
        price_list = await selling_price_list(ledger)
        if not price_list:
            return
        on = str(doc.get("posting_date") or "")
        listed = await ledger.erp.list("Item Price", fields=[
            "item_code", "uom", "price_list_rate", "customer", "valid_from", "valid_upto",
        ], filters=[
            ["price_list", "=", price_list], ["selling", "=", 1], ["item_code", "in", sorted({r["item_code"] for r in rows})],
            ["batch_no", "is", "not set"], ["packing_unit", "=", 0],
        ], live=True)
        listed = [price for price in listed if price.get("price_list_rate") is not None and (not on or item_price_is_valid(price, on))]
        stock_uoms = {item["name"]: str(item.get("stock_uom") or "") for item in await ledger.erp.list(
            "Item", fields=["name", "stock_uom"], filters=[["name", "in", sorted({r["item_code"] for r in rows})]])}
    finally:
        await ledger.close()
    factor = Decimal(1) + Decimal(str(settlement_policy().threshold("default_vat_rate")))
    for row in rows:
        code = row["item_code"]
        # 只认原生真会带出的客户价：ERPNext v16 get_price_list_rate_for 先按行单位（价目单位为空也算）找，
        # 行单位不是库存单位时再认库存单位的客户价（get_party_price_in_stock_uom）。单位都对不上的客户价原生不用，
        # 这里也不能当“有客户价”跳过，否则原生会带回含税通用价（#3580）。
        stock_uom = stock_uoms.get(code, "")
        row_uom = str(row.get("uom") or "") or stock_uom
        fits = {"", row_uom} | ({stock_uom} if row_uom != stock_uom else set())
        if any(price["item_code"] == code and price.get("customer") == customer
               and str(price.get("uom") or "") in fits for price in listed):
            continue   # 有适用的客户专属价：原生带客户价
        generic = {Decimal(str(price["price_list_rate"])) for price in listed
                   if price["item_code"] == code and not price.get("customer")
                   and (not row.get("uom") or not price.get("uom") or price["uom"] == row["uom"])}
        if len(generic) != 1 or factor <= 1:
            continue   # 没有或不止一个通用价：照旧留空交原生
        base, = generic
        row["rate"] = float((base / factor).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------- 切换后读钱：发货单行开出的销售单


# ---------------------------------------------------------------- 读单改价、补价：只改销售单（总管 11-18）
