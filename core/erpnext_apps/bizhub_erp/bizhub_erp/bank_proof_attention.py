"""银行转账类收付款满期仍没有银行流水、清账日期或真实回单号：转“关注”，补齐后自动关。

为什么（所有者 2026-12-10 拍板，owner-decisions 第四节）：群里报已收、已付时先暂记正式收付款（清账日期留空），
免得卡住对账；但记进银行户的暂记款不能长期没有真实流水或回单，所以从单据日期起满可配天数（默认 90 天）转关注。
现金不算；承兑汇票有真实票号就算有凭证。日后撤回对账又缺凭证的，按单据修改时间重新打开提醒。

巡检和“调天数前先预演”用同一个 ``_missing_proof``，预演按调用人自己的单据权限算。
"""

import base64
import json
from collections import defaultdict
from datetime import timedelta
from html import escape

import frappe
from frappe.utils import nowdate

from bizhub_erp.attention_keys import todo_key
from bizhub_erp.ledger_apply import _sync_todos
from bizhub_erp.native_attention import attention_paused, day
from bizhub_erp.stock_attention import quantity

RULE = "bank_payment_proof_overdue"
ROLES = {"sales": ["Sales Manager"], "procurement": ["Purchase Manager"]}
# 系统自己填的占位参考号，不是银行回单号。
PLACEHOLDERS = ("bos:", "bizhub:", "opening:", "msg:", "wechat:", "mail:", "acc-", "sales_payments:",
                "procurement_payments:", "bank_transactions:", "payment_entry:")
THRESHOLD_NOTE = "owner-thresholds:v1"  # 所有者改过的阈值，后端 owner_threshold_service 写的私有便笺
DEFAULT_DAYS = 90
THRESHOLD = "finance_evidence/bank_payment_proof_attention_days"


def _settings():
    """``(天数, 起算日)``：天数以所有者改过的为准，起算日来自企业包；配了企业包却没配这项的站点不跑。"""
    native = (frappe.conf.get("bizhub_profile_pack") or {}).get("nativeAttention")
    config = (native or {}).get("bank-proof")
    if native and not config:
        return 0, None
    content = frappe.db.get_value("Note", {"bizhub_source_key": THRESHOLD_NOTE, "public": 0}, "content")
    stored = json.loads(base64.b64decode(content, validate=True)).get("overrides", {}) if content else {}
    return max(0, int(float(stored.get(THRESHOLD, DEFAULT_DAYS)))), day((config or {}).get("from"))


def _missing_proof(days, start, **filters):
    """满 ``days`` 天还没有任何凭证的银行收付款；0 天表示关掉。"""
    before = day(nowdate()) - timedelta(days=days)
    if not days or (start and before < start):
        return {}
    payments = [row for row in frappe.get_list("Payment Entry", filters={
        "docstatus": 1, "payment_type": ["in", ["Receive", "Pay"]], "clearance_date": ["is", "not set"],
        "posting_date": ["between", [start, before]] if start else ["<=", before], **filters,
    }, or_filters={"paid_from_account_type": "Bank", "paid_to_account_type": "Bank"}, fields=[
        "name", "modified", "posting_date", "payment_type", "party", "party_name", "paid_amount", "received_amount",
        "paid_from_account_currency", "paid_to_account_currency", "mode_of_payment", "reference_no",
    ], order_by="posting_date asc, name asc", limit_page_length=0) if not _is_cash(row.mode_of_payment)]
    references = {ref for row in payments if (ref := _reference(row))}
    # 参考号填的其实是发票号，也不算回单号。
    invoices = {number for doctype, field in (("VAT Invoice", "invoice_no"), ("Purchase Invoice", "bill_no"))
                for number in frappe.get_all(doctype, filters={field: ["in", sorted(references)]}, pluck=field)
                } if references else set()
    waiting = {row.name: row for row in payments if (ref := _reference(row)) is None or ref in invoices}
    linked = frappe.get_all("Bank Transaction Payments", filters={
        "docstatus": 1, "payment_document": "Payment Entry", "payment_entry": ["in", sorted(waiting)],
    }, pluck="payment_entry") if waiting else ()
    for name in linked:
        waiting.pop(name, None)
    return waiting


def _is_cash(mode):
    mode = str(mode or "").strip()
    return mode.casefold() == "cash" or "现金" in mode


def _reference(row):
    text = str(row.reference_no or "").strip()
    return None if not text or text.casefold().startswith(PLACEHOLDERS) else text


def print_plain_reference(doc, method=None, settings=None):
    """收付款没有真流水号时，纸上印“微信 12-25”，不印内部编码：那串字会交到客户、供应商手上（#4795）。

    只换打印的这一份，不写回：查重、补流水、催凭证都靠账里那串内部编码认出“还没有真流水号”。
    """
    if doc.reference_no and not _reference(doc):
        plain = " ".join(filter(None, (doc.mode_of_payment, f"{day(doc.posting_date):%m-%d}")))
        doc.remarks = str(doc.remarks or "").replace(doc.reference_no, plain)   # 账本自动写的备注也抄了一遍这串字
        doc.reference_no = plain


def _amount(row):
    own, other = ("received", "paid") if row.payment_type == "Receive" else ("paid", "received")
    side = own if row[f"{own}_amount"] else other
    currency = row.paid_to_account_currency if side == "received" else row.paid_from_account_currency
    return row[f"{side}_amount"], f"{quantity(row[f'{side}_amount']):,.2f} {'元' if currency in (None, '', 'CNY') else currency}"


def patrol():
    if attention_paused():
        return None
    days, start = _settings()
    today = day(nowdate())
    items, reopen = defaultdict(list), defaultdict(dict)
    keys = defaultdict(set)
    for key in frappe.get_all("ToDo", filters={"status": "Open", "bizhub_todo_key": ["like", f"%:{RULE}:%"]},
                              pluck="bizhub_todo_key"):
        keys[key.partition(":")[0]].add(key)
    for row in _missing_proof(days, start).values():
        scope, direction = ("sales", "收款") if row.payment_type == "Receive" else ("procurement", "付款")
        key, amount, age = todo_key(scope, RULE, row.name), _amount(row)[1], (today - day(row.posting_date)).days
        lines = (("对象", f"{row.party_name or row.party or '往来方'} {direction} {amount}"),
                 ("原因", f"{row.posting_date} 记入银行户的{direction} {amount}，已满 {age} 天（满 {days} 天转关注）仍未补银行流水、"
                        "清账日期或有效转账凭证，请核对银行流水并补齐后自动关闭。"),
                 ("业务时间", str(row.posting_date)))
        keys[scope].add(key)
        items[scope].append({"key": key, "reference_doctype": "Payment Entry", "reference_name": row.name,
                             "description": "<br>".join(f"{label}：{escape(value)}" for label, value in lines)})
        reopen[scope][key] = str(row.modified)
    for scope, roles in ROLES.items():
        if keys[scope]:
            _sync_todos({"scope": scope, "key_prefix": f"{scope}:{RULE}:", "roles": roles, "keys": sorted(keys[scope]),
                         "items": items[scope], "reopen_closed": False, "reopen_after": reopen[scope]}, execute=True)
    return {scope: len(items[scope]) for scope in ROLES}


@frappe.whitelist(methods=["GET", "POST"])
def threshold_impact(company, current_days, new_days):
    """只读预演：把天数从 ``current_days`` 改成 ``new_days``，关注会多出或少掉哪些收付款。"""
    frappe.has_permission("Payment Entry", "read", throw=True)
    start = _settings()[1]
    before, after = (_missing_proof(int(days), start, company=company) for days in (current_days, new_days))
    more = len(after) >= len(before)
    changed = [row for name, row in (after if more else before).items() if name not in (before if more else after)]
    changed.sort(key=lambda row: (str(row.posting_date), row.name), reverse=True)
    return {"direction": "increase" if more else "decrease", "start_date": str(start or ""), "count": len(changed),
            "samples": [{"单号": row.name, "过账日期": str(row.posting_date),
                         "收付方向": "收款" if row.payment_type == "Receive" else "付款",
                         "往来方": row.party_name or row.party or "", "金额": _amount(row)[0],
                         "流水号": row.reference_no or "未填"} for row in changed[:5]]}
