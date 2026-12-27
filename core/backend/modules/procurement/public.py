"""通用采购对外的名字：采购单生成收货单、采购行金额核对规则。"""

from __future__ import annotations

__all__ = [
    "attention_policy_contribution",
]


def native_actions():
    from backend.modules.trade_core.public import NativeAction
    return (NativeAction("purchase_receipt", "Purchase Order", "Purchase Receipt",
                         "erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_receipt",
                         "purchase_order_item", "received_qty"),
            NativeAction("purchase_order", "", "Purchase Order", "", ""))  # 只走读单写入口


__all__.append("native_actions")


def agent_contracts(*, identifier_grammar):
    from backend.modules.platform.agent_runtime.public import AgentContribution, movement_record_specs
    from backend.modules.trade_core.public import structure_movement_party

    return AgentContribution(module_id="procurement", records=(
        *movement_record_specs({"purchase_receipt": "采购收货，有采购订单的对订单，没有订单照送货单记；外包师傅、临时工的工钱也是这一种；退给供应商的货、委外加工也先用这一种，写明不是收货"}, party="supplier",
                               owner_master_data=structure_movement_party, fields=("tracking_no", "not_receipt", "paid_by"),
                               line_fields=("kind", "rate", "warehouse", "rejected_qty", "rejected_warehouse", "batch_no", "serial_nos")),
        *movement_record_specs({"purchase_order": "采购订单：我们下给供应商的单。新订单、改原来那张、整张不要了都用这一种"}, party="supplier",
                               owner_master_data=structure_movement_party, fields=("action", "due_date"), line_fields=("kind", "rate", "due_date"))))


__all__.append("agent_contracts")


def attention_policy_contribution():
    from backend.modules.platform.agent_attention.public import AttentionPolicyContribution, rule_catalog

    # 采购原文金额已照记，数量乘单价对不上时，在同一张采购单上留异常供核对。
    return AttentionPolicyContribution(
        module_id="procurement",
        rules=rule_catalog("procurement", [
            ("line_amount_mismatch", "采购行数量乘单价与金额不符", "", "", "采购单", "dashboard_only"),
        ]),
    )
