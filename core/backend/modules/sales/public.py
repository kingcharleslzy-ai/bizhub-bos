"""Stable facade for generic sales helpers, pricing, returns, and relation reads."""

from __future__ import annotations

from . import return_origin, return_writes
from .relation_reads import (
    SalesRelationExtension,
    plan_settled,
    read_latest_capacity_sale,
    read_order_by_external_item,
    read_order_preview,
    read_order_relation_candidates,
    read_return_case_candidates,
)
from .return_origin import returned_quantity
from .return_todos import ATTENTION_FIELDS as RETURN_TODO_ATTENTION_FIELDS, return_todo_attention
from .segmented_pricing import calculate_segmented_pricing

__all__ = [
    "RETURN_TODO_ATTENTION_FIELDS",
    "SalesRelationExtension",
    "calculate_segmented_pricing",
    "plan_settled",
    "read_latest_capacity_sale",
    "read_order_by_external_item",
    "read_order_preview",
    "read_order_relation_candidates",
    "read_return_case_candidates",
    "return_origin",
    "return_todo_attention",
    "return_writes",
    "returned_quantity",
]


def native_actions():
    from backend.modules.trade_core.public import NativeAction
    return (
        NativeAction("delivery", "Sales Order", "Delivery Note",
                     "erpnext.selling.doctype.sales_order.sales_order.make_delivery_note", "so_detail", "delivered_qty"),
        NativeAction("sales_return", "Delivery Note", "Delivery Note",
                     "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_return", "dn_detail"),
        # 下面两种没有“从原单生成”的映射，只走读单写入口，不进收件逐行确认那条窄路。
        NativeAction("allowance", "Sales Invoice", "Sales Invoice", "", ""),
        NativeAction("sales_order", "", "Sales Order", "", ""),
    )


__all__.append("native_actions")


def agent_contracts(*, identifier_grammar):
    from backend.modules.platform.agent_runtime.public import (
        AgentContribution, movement_record_specs, record_spec, strict_object_schema,
    )
    from backend.modules.trade_core.public import structure_movement_party

    return AgentContribution(module_id="sales", records=(
        *movement_record_specs({"delivery": "销售发货，和已经干完的活（安装、维修、施工）；有销售订单的对订单，没有订单照原件记"}, party="customer",
                               owner_master_data=structure_movement_party, fields=("tracking_no", "received_amount", "payment_method", "reference_no", "paper_total", "discount", "tax_added"),
                               line_fields=("kind", "rate", "paper_amount", "warehouse", "batch_no", "serial_nos")),
        *movement_record_specs({"sales_order": "客户订单：客户要我们供货或干活，还没做完的。新订单、改原来那张、整张不要了都用这一种"}, party="customer",
                               owner_master_data=structure_movement_party, fields=("action", "due_date", "paper_total", "discount", "tax_added"), line_fields=("kind", "rate", "paper_amount", "due_date")),
        *movement_record_specs({"sales_return": "客户实物退回，或客户说要退"}, party="customer",
                               owner_master_data=structure_movement_party, fields=("goods_received",),
                               line_fields=("warehouse", "batch_no", "serial_nos")),
        *movement_record_specs({"allowance": "只少收钱、不退货：整单少收多少，或每件让多少"}, party="customer",
                               owner_master_data=structure_movement_party, fields=("allowance_total",), line_fields=("allowance_rate",)),
        record_spec("waybill", agents=("generic-reader",), owner="waybill", effect="write", compiler="waybill", context=(),
                    identity=("original", "tracking_no"), required=("original",),
                    description="发货以后才来的快递单号，或后来才说的自提、走别家快递，补到原来那张发货单上，不另记一张发货",
                    facts=strict_object_schema({
                        "original": {"type": ["string", "null"], "description": "已提交的那张发货单号（Delivery Note 的 name）"},
                        "tracking_no": {"type": ["string", "null"], "description": "快递单号，照原件写"},
                        "logistics_requirement": {"type": ["string", "null"], "enum": ["pickup", "other_carrier", None],
                                                  "description": "没有快递单号才填：说自提的写 pickup，说走别家快递、没给单号的写 other_carrier"}}))))


__all__.append("agent_contracts")
