"""Prepare ERPNext's custom permission rows for the BizHub fixtures."""

import frappe
from frappe.permissions import add_permission, setup_custom_perms


def seed_missing_records():
    """扩展包自带的角色、权限行、属性设置（seed/ 下三份）只在站点上还没有时建，已有的一概不碰。

    为什么：以前放在 fixtures 里，Frappe 每次 migrate 都强制整条重写；E2 实测（12-21）客户管理员改过扩展包
    4 个角色的权限行、单价精度，升级一次就被打回，同角色同级的客户自建行还会被删。
    权限行按“同单据、同角色、同权限级、同仅本人”认已有（客户删了重建的、早年起了别名的都算），
    角色、属性设置按名字认。要改已有站点上的这几类行，另写补丁。
    """
    import json
    from pathlib import Path

    folder = Path(frappe.get_app_path("bizhub_erp", "seed"))
    for kind in ("role", "custom_docperm", "property_setter"):
        for row in json.loads((folder / f"{kind}.json").read_text(encoding="utf-8")):
            if kind == "custom_docperm":
                if not frappe.db.exists("DocType", row["parent"]) or frappe.db.exists("Custom DocPerm", {
                        key: row.get(key, 0) for key in ("parent", "role", "permlevel", "if_owner")}):
                    continue
                # Frappe 一有自定义权限行就整张替代标准权限表：先把标准行复制成自定义行再补本应用这一行。
                setup_custom_perms(row["parent"])
            elif frappe.db.exists(row["doctype"], row["name"]):
                continue
            elif kind == "property_setter" and not frappe.db.exists("DocType", row["doc_type"]):
                continue
            frappe.get_doc(row).insert(ignore_permissions=True, set_name=row["name"])


def prepare_fixtures():
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

    def field(name, label, kind="Data", **options):
        return {"fieldname": f"bizhub_{name}", "label": label, "fieldtype": kind,
                "read_only": 1, "no_copy": 1, "module": "BizHub ERP", **options}

    fields = {"Note": [
        field("office_date", "日报日期", "Date", search_index=1),
        field("office_title", "日报标题"),
        field("office_message", "来源消息", unique=1),
        field("office_group", "来源群"),
        field("office_sender", "发送人"),
        field("office_voided", "日报归档已撤回", "Check"),
        field("office_source_time", "报送时间", "Datetime"),
        field("attendance_date", "考勤导入日期", "Date", search_index=1),
        field("attendance_original_id", "原考勤批次编号"),
        field("attendance_source_sha256", "考勤源文件摘要"),
        field("attendance_row_count", "考勤导入行数", "Int"),
        field("attendance_source_time", "考勤导出时间", "Datetime"),
        field("electricity_checked_at", "国网同步采集时间", "Datetime", search_index=1),
        field("electricity_snapshot_sha256", "国网同步源摘要"),
        field("electricity_batch_status", "国网同步状态"),
        field("electricity_batch_ok", "国网同步成功", "Check"),
        field("electricity_company_count", "国网本次同步账号数", "Int"),
        field("electricity_daily_count", "国网本次同步日读数", "Int"),
        field("electricity_month_count", "国网本次同步月汇总数", "Int"),
    ]}
    # HRMS is optional for ordinary ERPNext sites.
    if "hrms" in frappe.get_installed_apps():
        fields["Employee Checkin"] = [field("source_key", "来源键", unique=1, hidden=1)]
        fields["Attendance"] = [
            field("source_key", "来源键", unique=1, hidden=1),
            field("attendance_identity", "原考勤员工标识"),
            field("attendance_result", "原考勤结果"),
            field("department", "原部门"),
            field("shift_name", "原班次"),
            field("morning_late_minutes", "上班迟到分钟", "Int"),
            field("late_minutes", "原迟到分钟", "Int"),
            field("early_leave_minutes", "原早退分钟", "Int"),
            field("leave_hours", "请假小时", "Float"),
            field("leave_type", "原请假类型"),
            field("attendance_imported_at", "考勤来源时间", "Datetime", search_index=1),
            field("attendance_batch", "导入源文件摘要"),
        ]
    if frappe.db.exists("Module Def", "BizHub ERP"):
        create_custom_fields(fields, update=False)
    if frappe.db.exists("Accounting Dimension", "Payer Entity") and not frappe.db.has_column("GL Entry", "payer_entity"):
        from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
            make_dimension_in_accounting_doctypes,
        )
        make_dimension_in_accounting_doctypes(doc=frappe.get_doc("Accounting Dimension", "Payer Entity"))
    # 考勤导入、后台考勤读数（大屏、早报、同步状态）用写账接口账号直接读员工、考勤、班次；
    # 写入走一次办完的口子，那里本来不查单据权限，所以只给“读”。人事模块装了才加（和上面考勤栏一样）。
    # 用 Frappe 自带 add_permission：先把标准权限复制成自定义行，已有同角色这一行就不动，重跑不重复。
    if "hrms" in frappe.get_installed_apps() and frappe.db.exists("Role", "BizHub Ledger Writer"):
        for doctype in ("Employee", "Attendance", "Shift Type"):
            add_permission(doctype, "BizHub Ledger Writer", 0)


def allow_stock_balance_report():
    """库存结存报表放给本应用的只读角色：只往站点现有的报表角色里补这一个，不删也不覆盖站点自己配的。

    为什么：报表一有“自定义角色”（Custom Role），Frappe 就只认它（取第一条），不再看报表自带角色。
    以前把它当 fixtures 每次 migrate 整条重写、还删掉别的名字的那条，客户管理员在
    “页面和报表的角色权限”里改过的角色升级一次就没了。没有时按报表自带角色起底再加上本角色，和原 fixtures 内容一致。
    """
    role, report = "BizHub 库存结存报表只读", "Stock Balance"
    if not frappe.db.exists("Role", role) or not frappe.db.exists("Report", report):
        return
    name = frappe.db.get_value("Custom Role", {"report": report})
    if not name:
        roles = [row.role for row in frappe.get_doc("Report", report).roles]
        frappe.get_doc({"doctype": "Custom Role", "report": report, "roles": [
            {"role": item} for item in dict.fromkeys([*roles, role])]}).insert(
            ignore_permissions=True, set_name="bizhub-stock-balance-report")
        return
    doc = frappe.get_doc("Custom Role", name)
    if role not in {row.role for row in doc.roles}:
        doc.append("roles", {"role": role})
        doc.save(ignore_permissions=True)


def let_owner_answer():
    """老板岗位默认看得到待办和问话、回答得了、给单子收得了尾：收件和待办能看能改，留言能看（所有者 12-28 定，#5206）。

    为什么：老板不兼系统管理员时，官方只让他看自己建的、派给自己的待办，投完的单子问了什么看不到，点了确认单子也收不了尾。
    只在装机和升级补丁里各跑一次；老板岗位在那张单上已有权限行的（客户自己配的）不碰，以后改了、收回了也以他的为准。
    """
    from bizhub_erp.attention_board import OWNER_ROLE

    if not frappe.db.exists("Role", OWNER_ROLE):
        return
    for doctype, write in (("Communication", 1), ("ToDo", 1), ("Comment", 0)):
        if not frappe.db.exists("Custom DocPerm", {"parent": doctype, "role": OWNER_ROLE}):
            setup_custom_perms(doctype)
            frappe.get_doc({"doctype": "Custom DocPerm", "parent": doctype, "parenttype": "DocType", "parentfield": "permissions",
                            "role": OWNER_ROLE, "read": 1, "write": write, "export": 0}).insert(ignore_permissions=True)


def close_builtin_assistant():
    """官方自带的 AI 助手不开；“已连接应用”只留系统管理员能看。

    为什么：大模型钥匙存进官方“模型服务商”以后，只要再有人启用一个型号，官方助手就会用这把钥匙陪人聊天，
    绕开总管、多花一份钱。官方按“看不看得到助手对话”决定亮不亮按钮，收回看的权限就关上了。
    “已连接应用”官方默认所有登录的人都能看编号，收件机器人存进去后没必要给员工看。
    逐行收回，不删行：删光了会退回官方默认。只在装机和升级补丁里各跑一次，管理员以后在“角色权限管理”里改了就以他的为准。
    """
    for doctype, rows in (("Flow Session", {}), ("Connected App", {"role": "All"})):
        setup_custom_perms(doctype)
        for name in frappe.get_all("Custom DocPerm", filters={"parent": doctype, "read": 1, **rows}, pluck="name"):
            frappe.db.set_value("Custom DocPerm", name, "read", 0)
        frappe.clear_cache(doctype=doctype)


def sync_stocktake_check_permissions():
    """Keep site-specific read roles when standard stocktake permissions change."""
    doctype = "BizHub Stocktake Check"
    if not frappe.db.exists("Custom DocPerm", {"parent": doctype}):
        return

    for standard in frappe.get_doc("DocType", doctype).permissions:
        filters = {"parent": doctype, "role": standard.role,
                   "permlevel": standard.permlevel, "if_owner": standard.if_owner}
        name = frappe.db.get_value("Custom DocPerm", filters)
        custom = frappe.get_doc("Custom DocPerm", name) if name else frappe.new_doc("Custom DocPerm")
        rights = {key: standard.get(key) for key in ("read", "write", "create", "report")}
        if not name or any(custom.get(key) != value for key, value in rights.items()):
            custom.update({**filters, **rights, "parenttype": "DocType", "parentfield": "permissions"})
            custom.save()
