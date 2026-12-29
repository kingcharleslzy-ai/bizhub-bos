"""通用采购对外的名字：采购单生成收货单、采购行金额核对规则。"""

from __future__ import annotations

import re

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


# 什么时候问见扩展包 money_common.paid_in_full_again；等票的值班台自己收掉，认不出才问老板。
_OVERPAID_HINT = (
    "先查抵掉那一截的是以前哪笔付款、付的是什么（付款凭证、备注、前后消息、合同），账上有没有它自己的单。"
    "是别的月份、别的货的钱，自己的单一直没来：是在等票，不问，finish 写 done、readback 写 no_entry=等哪笔的票。"
    "是同一份合同、同一批货的定金，或者认不出：ask，写清那笔哪天付的、多少钱、凭证上怎么写的，再问是不是多付了。"
    "他答在等票、留着抵下一单：账不用动，finish 写 done；是他自己打字说的，readback 写 no_entry=他的原话。"
    "他要对方退（点的、打字的都算）：finish 写 shelved，这笔余款不会被新来的单抵走。再领到时（parked）找退款的回单、流水：没退照样 shelved，不重问。"
    "到账了，用 erpnext.document 新建收款（Payment Entry，payment_type=Receive，party_type=Supplier，往来科目不写），再 ask：退款哪天到的、多少，已经记上，请他到账本的“付款对账”里选这家，把那笔付款和这笔退款对上；退够的对平了自己就结，没退够的请他对完回一句，接着放。"
    "对不上的不硬来，ask 说清卡在哪：没退够还差多少，余款或退款先被挂到了哪张单、哪笔付款上，要先撤下来。")
_KEEP, _REFUND, _NO_BILL = "是多付了，留着抵下一单", "是多付了，让对方退回来", "不是多付，在等票（这笔不再问）"


async def _overpaid_settled(event, *, db=None, owner_confirmation="", readback=None):
    from backend.modules.platform.operations.public import ErpClient

    erp = ErpClient.from_settings()
    try:
        payment = await erp.get("Payment Entry", event["reference_name"], live=True)
        asked = await erp.list("ToDo", fields=["description"], filters=[["bizhub_todo_key", "=", event["todo_key"]]], live=True)
    finally:
        await erp.close()
    kept = owner_confirmation in (_KEEP, _NO_BILL) or (readback or {}).get("no_entry") or not owner_confirmation and payment["unallocated_amount"] < 0.01
    if payment["docstatus"] == 2 or kept and owner_confirmation != _REFUND and not event.get("parked"):
        return True
    # 要退的只认钱：余款没了，而且是被退款对掉的，加起来不少于当初问的那截（问话里写着）。旧答复、余款被别的单抵掉，都不算。
    left = re.search(r"剩 ([\d.]+) 元", asked[0]["description"]) if asked else None
    return bool(left) and payment["unallocated_amount"] < 0.01 and sum(
        row["allocated_amount"] for row in payment["references"] if row["reference_doctype"] == "Payment Entry") > float(left[1]) - 0.005


def attention_policy_contribution():
    from backend.kernel.runtime.public import PAYMENT_ALLOCATION_REMAINDER, PROCUREMENT_WATCH
    from backend.modules.platform.agent_attention.public import AttentionPolicyContribution, rule_catalog

    # 采购原文金额已照记，数量乘单价对不上时，在同一张采购单上留异常供核对。
    return AttentionPolicyContribution(
        module_id="procurement",
        rules=rule_catalog("procurement", [
            ("line_amount_mismatch", "采购行数量乘单价与金额不符", "", "", "采购单", "dashboard_only"),
            (PAYMENT_ALLOCATION_REMAINDER, "付款可能多付了", "", "", "付款单", "dashboard_only"),
        ], {PAYMENT_ALLOCATION_REMAINDER: {"native_kind": "待审", "native_scopes": (PROCUREMENT_WATCH,), "duty_case_hint": _OVERPAID_HINT,
            "duty_suggestions": (_KEEP, _REFUND, _NO_BILL), "duty_resolved": _overpaid_settled}}),
    )
