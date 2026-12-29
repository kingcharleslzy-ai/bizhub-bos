"""“定制 → 助手”存在官方助手单（Flow Agent）里，答话、查账的是后台的总管（#4835）。

官方那套助手后台不起，所以这里补上它不管的一件：
- ``mine``：登录的人能找哪几位。员工没有、也不发“能用助手”岗位，读不到官方助手单，由这里照单子上勾的岗位回给他。
"""

import re

import frappe

BUILTIN_DISPATCH = "frappe.flow.triggers.dispatch_scheduled"
# 官方助手单的“型号”必填，而多数人选的是“跟全公司一样”。这条占位型号停用、没有钥匙，后台见到它就照总管现在的模型走。
COMPANY_MODEL = "跟全公司一样"
# 官方自带工具里标了“改之前先要人点头”的两样；勾着才出改账确认卡，没勾就是只查账。
CHANGE_TOOLS = {"frappe/create", "frappe/update"}


def prepare():
    """装机和每次升级后各跑一次。官方每 5 分钟会自己拿启用的定时去跑，它的后台没起，到点只会报错并占掉“上次触发时间”。"""
    frappe.db.set_value("Scheduled Job Type", {"method": BUILTIN_DISPATCH}, "stopped", 1)
    if not frappe.db.exists("Flow Model", COMPANY_MODEL):
        frappe.get_doc({"doctype": "Flow Model", "title": COMPANY_MODEL, "model_id": "custom_openai/company",
                        "enabled": 0}).insert(ignore_permissions=True)


@frappe.whitelist(methods=["GET"])
def mine():
    """这个人能找的助手；系统管理员看到全部。停用的只给能改助手单的看。没勾岗位的，照官方的意思是谁都能找。"""
    if frappe.db.get_value("User", frappe.session.user, "user_type") != "System User":
        return []
    roles = set(frappe.get_roles())
    boss = "System Manager" in roles
    edits = frappe.has_permission("Flow Agent", "write")
    names = frappe.get_all("Flow Agent", {"is_system_generated": 0, **({} if edits else {"enabled": 1})},
                           pluck="name", order_by="creation asc")
    rows = [_assistant(name) for name in names]
    return [row for row in rows if boss or not row["roles"] or roles & set(row["roles"])]


def follow_rename(doc, method, old, new, merge=False):
    """规矩一行一条写在系统设置“给 AI 的说明”里，行首“（只给甲、乙）”认的是助手名字，改了名要跟着换。"""
    text = frappe.db.get_single_value("System Settings", "agent_instructions") or ""
    changed = re.sub(r"（只给([^（）]+)）", lambda mark: "（只给" + "、".join(
        new if name.strip() == old else name for name in mark[1].split("、")) + "）", text)
    if changed != text:
        frappe.db.set_single_value("System Settings", "agent_instructions", changed)


def _assistant(name):
    doc = frappe.get_doc("Flow Agent", name)
    return {
        "name": doc.name, "creation": str(doc.creation), "enabled": bool(doc.enabled), "instructions": doc.instructions, "model": doc.model,
        "model_id": "" if doc.model == COMPANY_MODEL else frappe.db.get_value("Flow Model", doc.model, "model_id"),
        "tools": [row.tool for row in doc.tools], "can_change": bool(CHANGE_TOOLS & {row.tool for row in doc.tools}),
        "roles": [row.role for row in doc.roles], "modified": str(doc.modified),
    }
