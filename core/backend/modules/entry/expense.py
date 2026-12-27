"""员工交报销（事项 #225，方案 FINAL-PLAN 2.1“日常费用、报销”）：只开一条待审批的 ERPNext 自带待办，不记任何凭证。

为什么这样做：
- 报销的负责方是 ``finance_evidence.expense_claims``（交 → 批 → 付三段）。它“交”这一段本来就只开待办、不动现金和账；
  批准、付款两段要建日记账，由审批人在这条待办上点“批准”（下面的 ``settle_claim``），照负责方现成的“批、付”记。员工在录入页只做“交”
  （所有者拍板四：员工报销只生成待办，不直接记账）。
- “交”不调负责方：它的预览要读职工档案，录单角色读不到。
  所以录入页只做负责方“交”那段同样的事：开一条待审批待办，待办编号放在报销同一类（``expense-claim:``）下，编号后半段就是报销编号。
- 待办用本人会话建（ERPNext 自带 ToDo 的权限是“所有人能建”，自己建的自己看得到），指给本人可选的审批人
  （和“交主管”同一份名单）；同一个请求号重发认回同一条，不会建两条。原件照片由页面经官方上传挂在这条待办上（私有附件）。
- 已装人事模块（HRMS）的站，报销走官方报销单（Expense Claim），这里拒办，免得两条路都付（负责方同一口径）。
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from backend.config import settings
from backend.modules.finance_evidence.public import expense_claims as owner
from backend.modules.platform.operations.public import LedgerError, refusal_text

from .prefill import suggest_account
from .service import EntryRefused, _decimal

_CENT = Decimal("0.01")


async def _employee(erp, user: str) -> str:
    """报销人的职工档案（用审批人的账号查）；没有就留空，批准时补建。"""
    try:
        rows = await erp.read_method_get("frappe.client.get_list", doctype="Employee", fields=json.dumps(["name"]),
                                         filters=json.dumps([["user_id", "=", user], ["status", "=", "Active"]]),
                                         limit_page_length=2)
    except Exception:
        return ""
    return str(rows[0]["name"]) if isinstance(rows, list) and len(rows) == 1 else ""


async def _todo(erp, key: str) -> dict | None:
    rows = await erp.read_method_get("frappe.client.get_list", doctype="ToDo",
                                     fields=json.dumps(["name", "status", "allocated_to"]),
                                     filters=json.dumps([["bizhub_todo_key", "=", key]]), limit_page_length=2)
    return rows[0] if isinstance(rows, list) and rows else None


async def submit(erp, *, company: str, user: str, account_name: str, request_id: str, amount: Any, reason: str,
                 approver: str, allowed: list[str], posting_date: str = "", payee: str = "") -> dict:
    try:
        request = str(uuid.UUID(str(request_id)))
    except ValueError as exc:
        raise EntryRefused("请求号不对，请刷新页面重试") from exc
    money = _decimal(amount, "金额").quantize(_CENT)
    if money <= 0:
        raise EntryRefused("报销金额要大于 0")
    reason = " ".join(str(reason or "").split())[:140]
    if not reason:
        raise EntryRefused("写一句报销事由")
    if approver not in allowed:
        raise EntryRefused("请选审批人")
    day = str(posting_date or "").strip() or date.today().isoformat()
    try:
        day = date.fromisoformat(day).isoformat()
    except ValueError as exc:
        raise EntryRefused("日期不对") from exc
    if await owner.hrms_installed(erp):
        raise EntryRefused("本站装了人事模块，报销请在 ERPNext 报销单里交")
    claim_ref = f"entry:{request}"
    todo_key = f"expense-claim:{claim_ref}"
    existing = await _todo(erp, todo_key)
    if existing:
        return {"status": "already_submitted", "todo": existing["name"], "claim_ref": claim_ref,
                "approver": existing.get("allocated_to")}
    who = account_name or user
    description = (f"原因：{who}报销 {money.normalize():f} 元：{reason}<br>日期：{day}"
                   + (f"<br>收款方：{payee.strip()[:60]}" if payee and payee.strip() else ""))
    doc = {"doctype": "ToDo", "allocated_to": approver, "description": description, "bizhub_todo_key": todo_key,
           "bizhub_source_key": f"manual_entry:expense:{request}",
           "date": day, "priority": "Medium", "status": "Open"}
    # 不走统一入口同步待办（12-18 第二期核过）：这里用员工本人会话，统一入口的同步只认接口写账账号。
    try:
        await erp.call("frappe.client.insert", doc=doc)
    except Exception:
        if not await _todo(erp, todo_key):
            raise
    saved = await _todo(erp, todo_key)
    if not saved:
        raise EntryRefused("报销结果待核，请刷新后再看")
    return {"status": "pending_approval", "todo": saved["name"], "claim_ref": claim_ref, "approver": approver,
            "amount": str(money)}


async def claim_card(erp, *, company: str, todo: dict) -> dict:
    """批准前要老板定的几样：记哪个费用科目（先给建议，能改）、钱给了没有；头一回报销、还没有职工档案的，多一栏入职日期。"""
    async def accounts(field: str, *wanted: str) -> list[str]:
        return [row["name"] for row in await erp.list("Account", fields=["name"], live=True, filters=[
            [field, "in", list(wanted)], ["company", "=", company], ["is_group", "=", 0], ["disabled", "=", 0]])]

    paid = {"path": "/paid_from", "label": "钱已经给他了，从哪付的（没给就空着）", "type": "select",
            "options": [{"value": name, "label": name.rpartition(" - ")[0]} for name in await accounts("account_type", "Bank", "Cash")]}
    joined = {"path": "/date_of_joining", "label": "他是哪天入职的", "type": "date"}
    if todo.get("reference_type") == "Purchase Invoice":  # 自己人垫钱买的：店家那张已经记了应付，批准只是转成欠他，不问科目；转多少看应付还欠多少（#5072）
        bill = await erp.get("Purchase Invoice", todo["reference_name"], live=True)
        name = (re.search("原因：(.*?)垫钱", todo["description"]) or ["", ""])[1]  # 只替老板先填上，记谁以他选的为准
        amount, employee, invoice = str(bill["outstanding_amount"]), "", bill["name"]
        staff = await erp.list("Employee", fields=["name", "employee_name"], live=True, filters=[["status", "=", "Active"], ["company", "=", company]])
        same = [row["name"] for row in staff if row.get("employee_name") == name]  # 有同名的不补建；两个以上同名，留给老板选
        fields = [{"path": "/employee", "label": "谁垫的", "type": "select", "value": same[0] if len(same) == 1 else "", "options": [
                      {"value": row["name"], "label": f"{name}（{row['name']}）" if row["name"] in same and len(same) > 1 else row.get("employee_name") or row["name"]} for row in staff]},
                  *([] if same or not name else [{**joined, "label": f"{name}还没有职工档案的，填上哪天入职的，批准时一起建好"}])]
        reasons = [f"{bill['supplier_name']}这张还欠 {bill['outstanding_amount']:g} 元，批准后转成欠垫钱的人" + ("" if bill["on_hold"] else "。有人在账本里放开了“暂缓付款”，先核对公司是不是已经付过")]
    else:
        amount, reason = re.search(  # 老板看见多少，记的就是多少；带“（日期），名字”的是 0.9.5 以前开的
            r"([\d.]+) 元(?:（[^）]*），[^：]*)?：(.*?)(?:；收款方|。报销编号|<br>|$)", todo["description"]).groups()
        guess = await asyncio.to_thread(suggest_account, reason, tuple(await accounts("root_type", "Expense")))
        employee, invoice, reasons = await _employee(erp, todo["owner"]), "", []
        person = {} if employee else (await erp.list("User", fields=["full_name", "creation"], live=True, filters=[["name", "=", todo["owner"]]]))[0]
        name = person.get("full_name")
        fields = [{"path": "/expense_account", "code_path": "/expense_account", "label": "费用科目", "type": "Account", "company": company, "suggested": guess},
                  *([] if employee else [{**joined, "value": str(person["creation"])[:10]}])]
    fields += [paid, {"path": "/payment_reference", "label": "付款流水号（给现金就写现金）", "type": "text"}]
    return {"confirm": "批准", "todo": todo["name"], "amount": amount, "employee": employee, "full_name": name, "invoice": invoice,
            "unknown": [], "reasons": reasons, "fields": [{"value": "", **row} for row in fields]}


async def settle_claim(erp, *, company: str, todo: dict, card: dict, edits: dict, note: str) -> str:
    """批准：照负责方现成的“批”记一张凭证，钱已经给了的接着“付”，连这条待办一起关，一次办完。早就记过、只剩关待办的，回记在哪几张上。"""
    chosen = {**{row["path"]: row["value"] for row in card["fields"]}, **edits}
    if not card["invoice"] and not chosen["/expense_account"]:
        raise EntryRefused("先选好这笔记到哪个费用科目")
    known = card["employee"] or chosen.get("/employee")
    if not known and not chosen.get("/date_of_joining"):
        raise EntryRefused("先选好是谁垫的；他还没有职工档案的，填上哪天入职的，批准时一起建好")
    # 没有职工档案记不了“欠谁的钱”，批准时补建：名字用开账号时的，入职日期是卡上老板看过的，生日这类没人说过的不填。
    hire = None if known else {
        "first_name": card["full_name"], "user_id": None if card["invoice"] else todo["owner"], "company": company, "status": "Active",
        "date_of_joining": chosen["/date_of_joining"], "create_user_permission": 0}
    plan = await owner.expense_preview(erp, company=company, today=datetime.now(ZoneInfo(settings.business_timezone)).date(), request=owner.ClaimRequest(
        claim_ref=todo["bizhub_todo_key"].partition(":")[2], employee=known or "$employee", amount=Decimal(card["amount"]),
        stage="paid" if chosen["/paid_from"] else "approved", expense_account=chosen.get("/expense_account") or "", invoice=card["invoice"],
        payable_account=await erp.read_method("erpnext.accounts.party.get_party_account", party_type="Employee", party=known or "", company=company),
        paid_from=chosen["/paid_from"] or "", payment_reference=chosen["/payment_reference"] or ""))
    if plan["status"] != "ready":
        return "、".join(filter(None, (plan["accrual"], plan["payment"])))
    try:
        await owner.expense_apply(erp, plan, user=todo["owner"], hire=hire, closes={
            "key": todo["bizhub_todo_key"], "note": f"已批准{note}", "expected": {todo["name"]: todo["modified"]}})
    except LedgerError as exc:
        raise EntryRefused("他还没有职工档案，只有老板的账号能建，请老板来点批准" if hire and exc.status_code == 403 else refusal_text(exc) or str(exc)) from exc
    return ""
