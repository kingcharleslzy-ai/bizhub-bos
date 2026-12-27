"""不装人事模块的通用费用报销（三方合议 6.1“费用报销和办公材料”、6.4“第 4 批的可选员工报销”）。

为什么这样记：员工垫款报销是两件事，审批时费用已经发生、公司欠员工；付款时只是还员工的钱。所以
- 申请（待审批）由员工在录入页交，只开原生待办给审批人，不记账（``entry.expense``，批准也从那条待办点进来）；
- 批准后记一张原生日记账凭证：借费用科目、贷员工往来（往来方类型 Employee，用站内已有职工，不凭登录名编造）；
- 银行付款再记一张银行凭证：借员工往来（挂批准那张凭证）、贷资金科目，只清往来，不再记一次费用；
- 每步按报销键查已记的凭证（来源键），同一单重投不再记、不再付；未付不记成已付，供应商预付款不算已发生费用，
  无金额的办公资料只留授权记录不产分录。
已装 HRMS 的企业走官方 Expense Claim，这里拒办，免得两条路都付（合议 6.1 表）。
私密材料只作私有附件挂在凭证上，凭证摘要只写“费用报销”和报销键，不写原文，日报不会读到明细。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from .native_funds import FundsRefused, _get_list, _need, money

STAGES = ("approved", "paid")
_CENT = Decimal("0.01")


@dataclass(frozen=True)
class ClaimRequest:
    claim_ref: str                 # 来源的稳定编号（原件摘要或消息号），同单重投同一个
    employee: str
    amount: Decimal | None         # None：无金额的普通办公资料
    stage: str                     # approved / paid
    expense_account: str = ""
    payable_account: str = ""      # 员工往来科目（应付类）
    paid_from: str = ""            # 付款的资金科目
    payment_reference: str = ""    # 银行流水号或回单号：没有就不算已付
    posting_date: str = ""
    purpose: str = ""              # expense / supplier_prepayment
    cost_center: str = ""
    invoice: str = ""              # 垫钱向店家买的、已经记了应付的那张：批准只把欠店家的转成欠员工，不再记一次费用


def claim_key(company: str, claim_ref: str) -> str:
    digest = hashlib.sha256(f"{company}|{claim_ref}".encode()).hexdigest()[:24]
    return f"bizhub:expense_claim:{digest}"


async def hrms_installed(erp) -> bool:
    """用“关于”窗口那份版本清单查：谁登录都能读。原来读的“已装应用”只有系统管理员看得到，财务和值班台批准就被拒。"""
    return "hrms" in await erp.read_method_get("frappe.utils.change_log.get_versions")


async def _journal(erp, key: str) -> dict | None:
    rows = await _get_list(erp, "Journal Entry", fields=["name", "docstatus", "posting_date"],
                           filters=[["bizhub_source_key", "=", key], ["docstatus", "=", 1]], limit=2)
    return rows[0] if rows else None


async def _leaf(erp, name: str, company: str, *, root: str | None = None, types: set[str] | None = None) -> dict:
    rows = await _get_list(erp, "Account", fields=["name", "company", "root_type", "account_type", "is_group", "disabled"],
                           filters=[["name", "=", name]], limit=1)
    account = rows[0] if rows else None
    if not account or account.get("company") != company or account.get("is_group") or account.get("disabled") \
            or (root and account.get("root_type") != root) or (types and account.get("account_type") not in types):
        raise FundsRefused(f"科目 {name or '（未填）'} 不合用")
    return account


async def _match_accrual(erp, name: str, request: ClaimRequest, amount: Decimal) -> None:
    """付款照批准那张凭证付：员工、往来科目和金额都要与批准时一致，只收全额一次付清；
    部分付款、改员工改科目都拒，转会计在原生页面处理，免得少付也被当成已付。"""
    accrual = await erp.get("Journal Entry", name, live=True)
    owed = [row for row in accrual.get("accounts") or [] if row.get("party_type") == "Employee"]
    if len(owed) != 1:
        raise FundsRefused("批准凭证里认不出员工往来行，请会计核")
    line = owed[0]
    if (line.get("party") != request.employee or line.get("account") != request.payable_account
            or money(line.get("credit_in_account_currency")) != amount):
        raise FundsRefused(f"付款须与批准一致：{line.get('party')}、{line.get('account')}、"
                           f"{money(line.get('credit_in_account_currency'))} 元；部分付款请转会计")


async def _match_payment(erp, payment: str, accrual: str, employee: str) -> None:
    """已有付款凭证须按批准额全额清了这位员工、挂这张批准凭证的往来，才算已付；对不上转会计，不报“已付清”。"""
    owed = [row for row in (await erp.get("Journal Entry", accrual, live=True)).get("accounts") or []
            if row.get("party_type") == "Employee" and row.get("party") == employee]
    paid = [row for row in (await erp.get("Journal Entry", payment, live=True)).get("accounts") or []
            if row.get("party_type") == "Employee" and row.get("party") == employee
            and row.get("reference_name") == accrual]
    if (len(owed) != 1 or sum((money(r.get("debit_in_account_currency")) for r in paid), Decimal(0))
            != money(owed[0].get("credit_in_account_currency"))):
        raise FundsRefused("已有的付款凭证与批准额不符，请会计核，不按已付清处理")


async def expense_preview(erp, *, company: str, request: ClaimRequest, today: date) -> dict:
    """算出这一步要记什么、已经记过什么；不写账。"""
    key = claim_key(company, request.claim_ref)
    base = {"action": "expense_claim", "company": company, "claim_key": key, "stage": request.stage,
            "employee": request.employee}
    if len(request.claim_ref) < 6:
        raise FundsRefused("报销要有稳定的来源编号（原件摘要或消息号），重投才认得出是同一单")
    if await hrms_installed(erp):
        raise FundsRefused("本站已装人事模块，请走官方报销单（Expense Claim），不在这里另记分录")
    if request.purpose == "supplier_prepayment":
        raise FundsRefused("付给供应商的预付款不是已发生费用，请走付款单预付，到货或收票后再核")
    if request.amount is None:
        return {**base, "status": "record_only", "entries": [],
                "reason": "无金额的办公资料只留授权记录，不产生分录"}
    if request.stage not in STAGES:
        raise FundsRefused("报销阶段只认 approved、paid")
    amount = request.amount.quantize(_CENT)
    if amount <= 0:
        raise FundsRefused("店家那张应付已经付清或抵掉了，没有钱要转给他。先核对是谁付的；不用报的点“不同意”" if request.invoice else "报销金额须大于 0")
    # 只按条件筛、不读栏位：财务和值班台对职工档案只有“能选”的权，栏位读回来是空的。
    if request.employee != "$employee" and not await _get_list(erp, "Employee", fields=["name"], limit=1, filters=[  # 批准时一起建的还没有档案
            ["name", "=", request.employee], ["company", "=", company], ["status", "=", "Active"]]):
        raise FundsRefused("报销人须是本公司在职职工档案，请先在职工档案里建好，不凭登录名编造")
    accrual_key, payment_key = f"{key}:approved", f"{key}:paid"
    accrual, payment = await _journal(erp, accrual_key), await _journal(erp, payment_key)
    when = request.posting_date or today.isoformat()
    base.update(amount=str(amount), posting_date=when, accrual=accrual and accrual["name"],
                payment=payment and payment["name"])
    await _leaf(erp, request.payable_account, company, root="Liability", types={"Payable"})
    entries = []
    if not accrual:
        spent = {"account": request.expense_account}
        if request.invoice:
            bill = await erp.get("Purchase Invoice", request.invoice, live=True)
            if bill["docstatus"] != 1 or money(bill["outstanding_amount"]) < amount:  # 已经付过的再转，钱就付两遍
                raise FundsRefused(f"{bill['supplier_name']}那张应付 {bill['name']} 只剩 {money(bill['outstanding_amount'])} 元没付，不够转 {amount} 元。先核对这笔钱到底是谁付的")
            spent = {"account": bill["credit_to"], "party_type": "Supplier", "party": bill["supplier"], "reference_type": "Purchase Invoice", "reference_name": bill["name"]}
        else:
            await _leaf(erp, request.expense_account, company, root="Expense")
        entries.append({"kind": "accrual", "source_key": accrual_key, "voucher_type": "Journal Entry", "lines": [
            {**spent, "debit": str(amount), "credit": "0",
             **({"cost_center": request.cost_center} if request.cost_center else {})},
            {"account": request.payable_account, "debit": "0", "credit": str(amount), "party_type": "Employee",
             "party": request.employee}]})
    if request.stage == "paid":
        if payment:
            if not accrual:
                raise FundsRefused("有付款凭证却找不到批准凭证，请会计核，不按已付清处理")
            await _match_payment(erp, payment["name"], accrual["name"], request.employee)
            return {**base, "status": "already_paid", "entries": [], "reason": "这张报销已付过，重投不再付"}
        if accrual:
            await _match_accrual(erp, accrual["name"], request, amount)
        if not request.payment_reference:
            raise FundsRefused("没有银行流水号或回单号，不能记成已付；先按已批准记往来")
        await _leaf(erp, request.paid_from, company, types={"Bank", "Cash"})
        entries.append({"kind": "payment", "source_key": payment_key, "voucher_type": "Bank Entry",
                        "cheque_no": request.payment_reference[:140], "lines": [
                            {"account": request.payable_account, "debit": str(amount), "credit": "0",
                             "party_type": "Employee", "party": request.employee, "reference_type": "Journal Entry",
                             "reference_name": accrual["name"] if accrual else "$accrual"},
                            {"account": request.paid_from, "debit": "0", "credit": str(amount)}]})
    elif accrual:
        return {**base, "status": "already_approved", "entries": [], "reason": "已批准记过往来，未付不记已付"}
    return {**base, "status": "ready", "entries": entries}


async def expense_apply(erp, preview: dict, *, user: str, hire: dict | None = None, closes: dict | None = None) -> dict:
    """按预览一次记完：关那条待办（``closes``）、补建职工（``hire``）、批准、付款，都成或都不成，不剩半截（#5072）。
    来源键已记过的预览里就没有了，账本也不收第二张（重投不重付）。"""
    from backend.modules.trade_core.public import carry_out

    key = preview["claim_key"]
    if preview["status"] != "ready":
        return {"status": preview["status"], "documents": []}
    await _need(erp, "Journal Entry", "create", "submit")
    # 先关待办：它关了，店家那张应付的“暂缓付款”才放开，账本才许转。
    actions = [{"op": "resolve_todo", "outcome": "close", **closes}] if closes else []
    if hire:
        actions.append({"ref": "employee", "op": "create", "doctype": "Employee", "key": f"{key}:employee", "doc": hire})
    for entry in preview["entries"]:
        accounts = [{"account": line["account"], "debit_in_account_currency": float(Decimal(line["debit"])),
                     "credit_in_account_currency": float(Decimal(line["credit"])),
                     **{name: line[name] for name in ("party_type", "party", "reference_type", "reference_name", "cost_center") if line.get(name)}}
                    for line in entry["lines"]]
        actions += [{"ref": entry["kind"], "op": "create", "doctype": "Journal Entry", "key": entry["source_key"], "doc": {
            "voucher_type": entry["voucher_type"], "company": preview["company"], "posting_date": preview["posting_date"],
            "user_remark": f"费用报销 {key}", "bizhub_source_key": entry["source_key"], "accounts": accounts,
            **({"cheque_no": entry["cheque_no"], "cheque_date": preview["posting_date"]} if entry.get("cheque_no") else {})}},
            {"op": "comment", "doctype": "Journal Entry", "name": f"${entry['kind']}", "note": "批准报销" if entry["kind"] == "accrual" else "报销的钱付了"}]
    done = await carry_out(erp, [key, preview["stage"]], actions, preview=False)
    return {"status": "recorded", "documents": [done["created"][entry["kind"]] for entry in preview["entries"]]}


def request_from_payload(payload: Any) -> ClaimRequest:
    amount = payload.get("amount")
    return ClaimRequest(
        claim_ref=str(payload.get("claim_ref") or "").strip(), employee=str(payload.get("employee") or "").strip(),
        amount=None if amount in (None, "") else money(amount), stage=str(payload.get("stage") or ""),
        expense_account=str(payload.get("expense_account") or ""), payable_account=str(payload.get("payable_account") or ""),
        paid_from=str(payload.get("paid_from") or ""), payment_reference=str(payload.get("payment_reference") or "").strip(),
        posting_date=str(payload.get("posting_date") or "")[:10],
        purpose=str(payload.get("purpose") or "expense"), cost_center=str(payload.get("cost_center") or ""))
