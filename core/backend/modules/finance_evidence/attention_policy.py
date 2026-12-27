"""Finance-evidence provider for the generic on-duty attention slots."""

from __future__ import annotations

from backend.kernel.runtime.public import PROCUREMENT_WATCH, VAT_ALLOCATION_REMAINDER, VAT_SOURCE_CONFLICT
from backend.modules.platform.agent_attention.public import AttentionPolicyContribution, rule_catalog

from .bank_payment_proof_attention import BANK_PAYMENT_PROOF_OVERDUE

MODULE_ID = "finance_evidence"

# 同一张增值税发票后到的说法和已记的对不上：扩展包写口当场留原票、开一条待审（money_common._keep_recorded_vat），
# 编号是 procurement|sales:vat_invoice_source_conflict:原票单号:说法指纹，进“要你处理”。哪家企业都会遇到，
# 规则由通用增值税发票模块登记。
# 银行转账类收付款满期（通用可配天数与起算日，默认 90 天）仍无银行流水、清账日期或真实银行回单号：
# 站内定时巡检（bizhub_erp.bank_proof_attention）转入“关注”，补齐后自动关闭（所有者 2026-12-10 拍板，见 owner-decisions 第四节）。

# 同步进来、没有应付可挂的进项票交值班台补记，不推给老板（所有者 11-27“没录采购单但有核实进项发票的可按发票生成采购单并匹配”）。
# 提醒默认关着，哪家要就在自己的站点打开。一张票一件，拿不准一张一问：几张并一问，答完只办得了手上那张，其余会漏。
_TAX_INVOICE_HINT = (
    "依据填 source-evidence:tax-invoice，answer_text 写票面是什么、怎么记。同一家有没挂票的应付、采购单、收货单，先配上，不另建。"
    "都没有，再按价税合计查付款时已经记过的费用（采购发票的来源编号带 :expense:）：名字看得出是同一家（钱付分公司、票是总公司开的），把票的供应方改成收款那家再挂，不另建。"
    "也没有、是经营费用的：用 erpnext.document 按票面价税合计开采购发票并提交，再把这张票挂到它上面。"
    "票面看得出是什么费用的，直接按票面记科目，不问；同一家以前记过的，照以前那个科目记。"
    "同一家没核销的预付只有一笔、金额也一样，开单时才写 allocate_advances_automatically=1 冲掉；没有付款凭据只记应付，不写已付。"
    "要进库存的货、贵金属和加工费，配不上单的先查清再办。红字票看原票：原票没记过应付、或是自家公司互开的，不用记，finish 写 done、"
    "readback 写 no_entry=原因；原票记过的照票面冲回。真要问的，一张一问，一句话说清差什么。")


async def _tax_invoice_settled(event, *, db=None, owner_confirmation="", readback=None):
    from backend.modules.platform.operations.public import ErpClient

    erp = ErpClient.from_settings()
    try:
        vat = await erp.get("VAT Invoice", event["reference_name"], live=True)
    finally:
        await erp.close()
    if vat["docstatus"] == 2 or vat["invoice_status"] == "已作废" or abs(vat["unallocated_amount"]) < 0.01:
        return True
    # 不用记账的只认三种：红字票、没有供应方的（自家公司互开）、老板答过的；别的票不挂上应付就不算办完，防漏记。
    return bool((readback or {}).get("no_entry")) and (vat["grand_total"] < 0 or not vat.get("party") or bool(owner_confirmation))


_FINANCE_EVIDENCE_BEHAVIOR = {
    VAT_ALLOCATION_REMAINDER: {"native_kind": "待审", "native_scopes": (PROCUREMENT_WATCH,),
                               "duty_case_hint": _TAX_INVOICE_HINT, "duty_resolved": _tax_invoice_settled},
    VAT_SOURCE_CONFLICT: {"native_kind": "待审"},
    BANK_PAYMENT_PROOF_OVERDUE: {"native_kind": "关注"},
}
_FINANCE_EVIDENCE_RULES = {
    "procurement": (
        (VAT_ALLOCATION_REMAINDER, "进项票没有应付可挂", "", "", "增值税发票", "dashboard_only"),
        (VAT_SOURCE_CONFLICT, "同一张进项票两边对不上", "", "", "增值税发票", "dashboard_only"),
        (
            BANK_PAYMENT_PROOF_OVERDUE,
            "银行付款满期未补流水或凭证",
            "",
            "",
            "付款单",
            "dashboard_only",
            "补齐银行流水、清账日期或真实银行回单号后自动关闭。",
        ),
    ),
    "sales": (
        (VAT_SOURCE_CONFLICT, "同一张销项票两边对不上", "", "", "增值税发票", "dashboard_only"),
        (
            BANK_PAYMENT_PROOF_OVERDUE,
            "银行收款满期未补流水或凭证",
            "",
            "",
            "收款单",
            "dashboard_only",
            "补齐银行流水、清账日期或真实银行回单号后自动关闭。",
        ),
    ),
}


def attention_policy_contribution() -> AttentionPolicyContribution:
    return AttentionPolicyContribution(
        module_id=MODULE_ID,
        rules={
            rule_id: rule
            for scope, rows in _FINANCE_EVIDENCE_RULES.items()
            for rule_id, rule in rule_catalog(scope, rows, {row[0]: _FINANCE_EVIDENCE_BEHAVIOR[row[0]] for row in rows}).items()
        },
    )
