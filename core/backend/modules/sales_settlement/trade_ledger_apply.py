"""读单客户下单，交给销售计划的原生单据写口。"""

from __future__ import annotations

import re

from sqlalchemy.ext.asyncio import AsyncSession
from backend.kernel.runtime.public import PAGE_LINES_KEY, SourceKey, finite_decimal

from backend.modules.platform.agent_runtime.public import (
    require_trade_record_module_enabled,
)

from backend.modules.platform.source_ingress.public import SourceMessage
from .policy import settlement_policy


async def apply_customer_order_payload(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    confirmed_correction: bool = False,
    dry_run: bool = False,
) -> dict:
    """客户订单（T1 销售计划）正式入口：直接记成原生销售订单（读单写入、人工审核共用）。

    payload 即客户订单消息的解析结果；同源重放零写入，模型判成已有计划的补充证据时只核对不写。``dry_run`` 是读单预览，
    预览、拦下的原因都由通用的计划负责方给（``sales_settlement.apply_sales_plan``）。
    """

    from backend.modules.sales_settlement.public import apply_sales_plan

    require_trade_record_module_enabled("customer_order")
    # 读单模型看过同订单号下已有的计划、判定这条消息就是那张的补充证据时写 sales_plan_document:<ERPNext 销售订单号>。
    linked = re.fullmatch(r"sales_plan_document:(\S+)", str((payload or {}).get("linked_formal_record") or "").strip())
    plan = dict(payload or {})
    entries = plan.get("entries") or []
    lines = []
    for index, entry in enumerate(entries):
        quantity = finite_decimal(entry.get("quantity"))
        unit = entry.get("unit") or entry.get("quantity_unit")
        weight = finite_decimal(entry.get("weight_g"))
        if quantity is None and weight is not None and unit in (None, "g", "克"):
            quantity, unit = weight, "克"
        rate = finite_decimal(entry.get("unit_price"))
        missing = None
        if quantity is None or quantity <= 0:
            missing = ("quantity", "订单行缺少有效的订货数量")
        else:
            rate, missing = settlement_policy().plan_entry_rate(entry, quantity, unit, rate, bool(linked))
        if not missing and not linked and entry.get("commercial_purpose") != "free_sample" and (rate is None or rate <= 0):
            missing = ("unit_price", "订单行缺可用成交单价")
        if missing:
            field, reason = missing
            return {"type": "customer_order", "status": "blocked", "created": 0, "skipped": 1,
                    "risk_code": "source_required_field_missing",
                    "error_field": f"entries[{index}].{field}", "error": reason}
        lines.append({
            "ordered_quantity_num": quantity, "quantity_unit": unit, "unit_price": rate,
            "product_name": entry.get("product_name") or entry.get("item_name") or plan.get("product_name"),
            "spec_hint": entry.get("spec") or plan.get("spec_hint"),
            "requested_delivery_date": entry.get("requested_delivery_date") or plan.get("requested_delivery_date"),
            "order_line": entry.get("order_line") or (index + 1 if len(entries) > 1 else plan.get("order_line")),
            "batch_no": entry.get("batch_no") or plan.get("batch_no"),
            # 读单选定的 ERPNext 货品编码（#4070）：企业按它核货品，不再按品名、规格文字另认。
            "item_code": entry.get("item_code"),
        })
    if len(lines) == 1:
        plan.update(lines[0])
    elif lines:
        plan[PAGE_LINES_KEY] = lines
    result = await apply_sales_plan(
        db,
        source=SourceKey("msg", str(int(message.id))),
        payload=plan,
        message=message,
        supplement_of=linked.group(1) if linked else None,
        dry_run=dry_run,
    )
    return {
        "type": "customer_order",
        "created": result["created"],
        "updated": result.get("updated", 0),
        "skipped": result["skipped"],
        "status": result["status"],
        **({"duplicate": True} if result.get("decision") in {"same_source", "supplement"} else {}),
        **{key: result[key] for key in ("error", "risk_code", "error_field", "observed_value", "no_write_right", "erp_doctype", "erp_docname") if result.get(key)},
    }
