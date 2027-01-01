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
            NativeAction("purchase_return", "Purchase Receipt", "Purchase Receipt",
                         "erpnext.stock.doctype.purchase_receipt.purchase_receipt.make_purchase_return", "purchase_receipt_item"),
            NativeAction("purchase_order", "", "Purchase Order", "", ""))  # 只走读单写入口


__all__.append("native_actions")


def agent_contracts(*, identifier_grammar):
    from backend.modules.platform.agent_runtime.public import AgentContribution, movement_record_specs
    from backend.modules.trade_core.public import structure_movement_party

    return AgentContribution(module_id="procurement", records=(
        *movement_record_specs({"purchase_receipt": "采购收货，有采购订单的对订单，没有订单照送货单记；外包师傅、临时工的工钱也是这一种；退给供应商的货、委外加工也用这一种，写明不是收货"}, party="supplier",
                               owner_master_data=structure_movement_party, fields=("tracking_no", "not_receipt", "paid_by", "paper_total", "discount", "tax_added"),
                               line_fields=("kind", "rate", "paper_amount", "warehouse", "rejected_qty", "rejected_warehouse", "batch_no", "serial_nos")),
        *movement_record_specs({"purchase_order": "采购订单：我们下给供应商的单。新订单、改原来那张、整张不要了都用这一种"}, party="supplier",
                               owner_master_data=structure_movement_party, fields=("action", "due_date", "paper_total", "discount", "tax_added"), line_fields=("kind", "rate", "paper_amount", "due_date"))))


__all__.append("agent_contracts")


# 什么时候问见扩展包 money_common.paid_in_full_again；等票的值班台自己收掉，认不出才问老板。
_OVERPAID_HINT = (
    "先查抵掉那一截的是以前哪笔付款、付的是什么（付款凭证、备注、前后消息、合同），账上有没有它自己的单。"
    "是别的月份、别的货的钱，自己的单一直没来：是在等票，不问，finish 写 done、readback 写 no_entry=等哪笔的票。"
    "是同一份合同、同一批货的定金，或者认不出：ask，写清那笔哪天付的、多少钱、凭证上怎么写的，再问是不是多付了，答法写“是多付了，留着抵下一单”“是多付了，让对方退回来”“不是多付，在等票”。"
    "他答在等票、留着抵下一单：账不用动，finish 写 done，readback 写 no_entry=他的原话。"
    "他要对方退（点的、打字的都算）：finish 写 shelved，这笔余款不会被新来的单抵走。再领到时找退款的回单、流水：没退照样 shelved，不重问。"
    "到账了，用 erpnext.document 新建收款（Payment Entry，payment_type=Receive，party_type=Supplier，往来科目不写），再 ask：退款哪天到的、多少，已经记上，请他到账本的“付款对账”里选这家，把那笔付款和这笔退款对上，对完回一句。"
    "余款变 0 不等于退够，也不会自己关：退款单加起来够当初多付的，finish 写 done、readback 写 refund=退款单号；没退够的接着放。"
    "对不上的不硬来，ask 说清卡在哪：没退够还差多少，余款或退款先被挂到了哪张单、哪笔付款上，要先撤下来；他说就这样算了，finish 写 done、readback 写 no_entry=他的原话。")


async def _duty_checked(event, *, db=None, owner_confirmation="", readback=None):
    # 程序不判断多付的退够没有：退货、抵单、改单、撤定金都会让余款变 0，推三版错三版。值班台看过付款单和退款单，带着结论来才关（#5390）。
    return bool(readback)


async def _tax_list_settled(event, *, db=None, owner_confirmation="", readback=None):
    # 账本关掉挂完的清单。还有余票时，只收值班台按本人答复核过的原话及对应子集。
    chosen = (readback or {}).get("invoices")
    return bool(isinstance(chosen, dict) and chosen and owner_confirmation == (readback.get("no_entry"), chosen))


def attention_policy_contribution():
    from backend.kernel.runtime.public import OPENING_DEBT_BOOKED, PAYMENT_ALLOCATION_REMAINDER, PROCUREMENT_WATCH, VAT_LIST_REMAINDER
    from backend.modules.platform.agent_attention.public import AttentionPolicyContribution, rule_catalog

    return AttentionPolicyContribution(
        module_id="procurement",
        rules=rule_catalog("procurement", [
            (PAYMENT_ALLOCATION_REMAINDER, "付款可能多付了", "", "", "付款单", "dashboard_only"),
            (VAT_LIST_REMAINDER, "税票清单还有票没挂上单", "", "", "增值税发票", "dashboard_only"),
            (OPENING_DEBT_BOOKED, "补记了上年欠款", "", "", "记账凭证", "dashboard_only", "等老板看过，没问题点结案。"),
        ], {OPENING_DEBT_BOOKED: {"native_kind": "关注", "native_scopes": (PROCUREMENT_WATCH,)}, VAT_LIST_REMAINDER: {"native_kind": "待审", "native_scopes": (PROCUREMENT_WATCH,),
                "duty_case_hint": "照值班手册“税票清单”那一段办。", "duty_resolved": _tax_list_settled,
                "duty_standing_hold": "清单只剩等当月银行流水的进项票，次日九点再核，不催。"},
            PAYMENT_ALLOCATION_REMAINDER: {"native_kind": "待审", "native_scopes": (PROCUREMENT_WATCH,), "duty_case_hint": _OVERPAID_HINT,
            "duty_resolved": _duty_checked}}),
    )
