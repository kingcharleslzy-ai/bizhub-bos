"""销售负责方的账本物化；本地版本只保留决策和来源，钱不再写旧结算表。"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from sqlalchemy.ext.asyncio import AsyncSession
from .delivery_note_correction import requirement_labels
from .erpnext_ledger import Ledger


async def current_party_id(db: AsyncSession, party_id: Any) -> int | None:
    """主体合并过的往来方顺着“接替方”找到现在那一家（账本里旧客户已并过去，不能再按旧名建回来）。"""


    if party_id in (None, ""):
        return None
    return await _page_cached(("current_party_id",int(party_id)), lambda: _current_party_id(db,int(party_id)))


async def _current_party_id(db: AsyncSession, party_id: int) -> int:
    from backend.modules.master_data.public import entity_record

    current, seen = int(party_id), set()
    while current not in seen:
        seen.add(current)
        party = await entity_record(db, "party", current)
        if party is None or not party.successor_party_id:
            return current
        current = int(party.successor_party_id)
    return current


async def party_name(db: AsyncSession, party_id: Any, fallback: Any = "") -> str:
    from backend.modules.master_data.public import entity_record

    if party_id not in (None, ""):
        party = await entity_record(db, "party", await current_party_id(db, party_id))
        if party is not None:
            return str(party.canonical_name)
    name = " ".join(str(fallback or "").split())
    if not name:
        raise ValueError("sales_ledger_customer_missing")
    return name


async def read_sales_shipment_candidates(db, *, filters, limit, extension=None):
    """办事前现场核对，沿用销售原生发货候选。"""
    from backend.modules.sales.public import read_order_relation_candidates

    return await read_order_relation_candidates(db, filters=filters, limit=limit, extension=extension)


# 结算列只留在单据决定／审计中；销售域表继续保留出货列。
SALES_MONEY_FIELDS = ("unit_price", "receivable", "price_status", "paid", "unpaid",
    "pricing_segments_json", "pricing_quantity_value", "pricing_quantity_unit", "pricing_block_count",
    "pricing_input_unit_price", "pricing_unit_price_basis", "pricing_invoice_mode", "pricing_base_unit_price",
    "pricing_invoice_status", "pricing_tax_rate", "pricing_acceptance_rate", "pricing_updated_at", "pricing_updated_by")


def _shipment_batch_ids(line, field):
    return {str(item[field]) for item in line.get("items") or () if item.get(field)}


def _shipment_hint(line, values, number=None):
    from .policy import settlement_policy

    policy = settlement_policy()
    values = {**values, **{key: line[key] for key in SALES_MONEY_FIELDS if key in line},
              policy.shipment_items_field: line.get("items") or []}
    hint = {"party_id": line.get("customer_party_id"), "spec": policy.stock_item_key(line),
            "no_vat_invoice": bool(line.get("no_vat_invoice") or values.get("pricing_invoice_mode") == "no_invoice"),
            "po_no": str(line.get("customer_po_number") or "").strip() or None,   # 原单上的客户订单号，写进发货单“客户采购单号”栏
            "crystals": _shipment_batch_ids(line, policy.shipment_batch_field),
            # 这一行在来源单据里的行号（从 1 起）：同票同客户同规格几行合不成一条出货时，单据负责方给每条出货行带同一个
            # 行号（``sale_line``），库存写口按它取这一行的价、订单挂接和发货要求（事项 #230、#336）。
            "line": number,
            **policy.shipment_price(values)}
    if requirement := requirement_labels().get(str(line.get("logistics_requirement") or "")):
        hint["logistics_requirement"] = requirement
    return hint


async def _link_shipment_hints(db, label, lines, hints, *, document_id=None, orders=()):
    from .plan_orders import plan_order_links

    _ = document_id
    ledger = Ledger.open()
    try:
        links = await plan_order_links(db, ledger, lines, label=label)
    finally:
        await ledger.close()
    for index, link in links.items():
        hint = hints[index]
        if review := link.get("review"):
            identity = f"sales_order:{orders[index].id}" if orders else f"shipment:{label}:{index}"
            hint["_order_review"] = {"identity": identity, **review}
            continue
        hint.update({key: link[key] for key in ("sales_order", "so_detail", "before_delivery", "after_delivery") if key in link})
        hint["note"] = "；".join(filter(None, (hint.get("note"), link["basis"])))
    return hints


@asynccontextmanager
async def shipment_prices(db, label, lines):
    """新发货与更正共用一份价目、订单行挂接与待核对事项。"""
    from backend.modules.inventory.public.erpnext import DELIVERY_PRICES

    hints = await _link_shipment_hints(db, label, lines, [_shipment_hint(line, line, number)
                                                           for number, line in enumerate(lines, 1)])
    token = DELIVERY_PRICES.set({**(DELIVERY_PRICES.get() or {}), label: hints})
    try:
        yield
    finally:
        DELIVERY_PRICES.reset(token)


async def _page_cached(key, load):
    # 只读范围（网页查看请求、后台快照重算）里整个范围共用一份，不用各页面自己套
    from backend.kernel.runtime.public import read_request_cache
    request=read_request_cache()
    cache=request.setdefault("sales_page_read_cache",{}) if request is not None else None
    if cache is None:
        return await load()
    if key not in cache:
        cache[key]=await load()
    return cache[key]


SALES_WINDOW_REPORT = "Sales Window"


async def read_erpnext_sales_month(*, start, end):
    """一段日期的销售额，读通用扩展包报表 Sales Window（口径总管 11-18 定，写在报表里）：本期有效销售单行
    （按开单日，红字退货是负数照样冲减，标估价的另记）＋本期发货单里还没开完票的行（行上没价按连着的订单行单价）。
    类别（毛坯、晶片这类）由报表照站点企业包 ``salesCategories`` 认，不在分组里的记“未分组”。

    为什么改读报表（页面取数合同，所有者 12-12，#4271）：大屏本月、本年应收和总管“按页面取数”读同一张报表、
    同一组条件取到同一个数；这里只用服务账号取行、按行相加，不另算口径。
    """
    from decimal import Decimal as D
    from .erpnext_ledger import LedgerUnavailable

    ledger = Ledger.open()
    try:
        result = await ledger.erp.read_method(
            "frappe.desk.query_report.run", report_name=SALES_WINDOW_REPORT,
            filters={"company": ledger.config.company, "from_date": str(start), "to_date": str(end)},
            ignore_prepared_report=True, are_default_filters=False)
    finally:
        await ledger.close()
    rows = result.get("result") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise LedgerUnavailable("账本返回不完整：销售应收区间报表")
    def money(value):return D(str(value or 0))
    invoices, unbilled = [], []
    for row in rows:
        if not isinstance(row, dict) or row.get("voucher_type") not in {"Sales Invoice", "Delivery Note"}:
            continue
        line = {"document": row["voucher_no"], "customer": row.get("customer"),
                "customer_name": row.get("customer_name") or row.get("customer"), "date": str(row["posting_date"])[:10],
                "item_code": row.get("item_code"), "item_name": row.get("item_name"), "qty": money(row.get("qty")),
                "amount": money(row.get("amount")), "category": row.get("category") or "未分组"}
        if row["voucher_type"] == "Sales Invoice":
            invoices.append({**line, "uom": row.get("uom"), "rate": money(row.get("rate")),
                             "is_return": bool(row.get("is_return")), "estimated": bool(row.get("estimated"))})
        else:
            unbilled.append({**line, "priced_by_order": bool(row.get("priced_by_order"))})
    by_category = {}
    for row in invoices + unbilled:
        by_category[row["category"]] = by_category.get(row["category"], D(0)) + row["amount"]
    invoiced=sum((row["amount"] for row in invoices if not row["is_return"]),D(0))
    returned=sum((row["amount"] for row in invoices if row["is_return"]),D(0))
    open_deliveries=sum((row["amount"] for row in unbilled),D(0))
    estimated=sum((row["amount"] for row in invoices if row["estimated"]),D(0))
    return {"start":start,"end":end,"invoiced_total":invoiced,"return_total":returned,"unbilled_delivery_total":open_deliveries,
        "total":invoiced+returned+open_deliveries,"estimated_total":estimated,"by_category":by_category,
        "invoice_count":len({row["document"] for row in invoices if not row["is_return"]}),
        "delivery_count":len({row["document"] for row in unbilled}),"invoice_lines":invoices,"unbilled_delivery_lines":unbilled,
        "basis":"erpnext_invoices_plus_unbilled_deliveries"}
