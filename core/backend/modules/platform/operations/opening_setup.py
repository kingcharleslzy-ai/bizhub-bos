"""开箱五步共用进度、零期初确认与开通录单角色。

老账期初全部在 ERPNext 自带页面办：库存用盘点单（Opening Stock），往来用期初发票创建工具，其余科目用期初分录。
这里只读各步状态，另登记“零期初直接开工”；读不到的写“未知”，不当已完成。
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Any, Mapping

from backend.routers.auth import COST_ROLES, FINANCE_ROLE, cost_restricted_role

from .erpnext_client import LedgerError, document_label
from .team_accounts import POSTS, _ENTRY_POSTS, ERPNEXT_VIEWER_ROLE

ZERO_OPENING_MARKER = "bizhub:zero_opening_confirmed:v1"


class OpeningRefused(ValueError):
    """本次期初不能办，原因写给本人和会计。"""


def _digest(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]


async def _rows(erp, doctype: str, fields: list[str], filters: list) -> list[dict]:
    """本人会话直接问账本（live），不走进程共享的只读副本。"""
    return await erp.list(doctype, fields=fields, filters=filters, live=True)


async def _zero_opening_confirmed(erp, company: str) -> bool:
    """零 DDL 读取零期初确认标记：公司档案登记栏为主（只读与管理身份均可读），兼容配置包与时间线备注。"""
    company_doc = await erp.get("Company", company, live=True)
    if ZERO_OPENING_MARKER in str(company_doc.get("registration_details") or ""):
        return True
    try:
        boot = await erp.read_method_get("bizhub_erp.api.desktop_boot")
        pack = boot.get("bizhub_profile_pack") if isinstance(boot, Mapping) else None
        if isinstance(pack, Mapping) and pack.get("openingZeroConfirmed"):
            return True
    except Exception:
        pass
    try:
        return any(ZERO_OPENING_MARKER in item for item in await erp.document_comments("Company", company))
    except Exception:
        return False


# —— 五步开箱共用进度 ——

def _step(number: int, title: str, missing: list[str], *, unknown: list[str] | None = None, facts=None) -> dict:
    status = "unknown" if unknown else "pending" if missing else "done"
    return {"step": number, "title": title, "status": status, "missing": missing, "unknown": unknown or [],
            "facts": facts or {}}


async def setup_progress(erp, *, company: str, today: date, runtime: Mapping[str, Any]) -> dict:
    """五步各自状态。``runtime`` 是部署侧事实（模型、值班、备份、渠道），读不到就为 None，显示“未知”。"""
    steps = []
    try:
        rows = await _rows(erp, "Company", ["name", "default_currency", "country", "chart_of_accounts"],
                           [["name", "=", company]])
        try:
            system = await erp.get("System Settings", "System Settings")
            tz_value = system.get("time_zone")
        except LedgerError as exc:
            if exc.status_code != 403:
                raise
            boot = await erp.read_method_get("bizhub_erp.api.desktop_boot")
            tz_value = boot.get("time_zone") if isinstance(boot, Mapping) else None
        years = await _rows(erp, "Fiscal Year", ["name"], [["year_start_date", "<=", today.isoformat()],
                                                           ["year_end_date", ">=", today.isoformat()],
                                                           ["disabled", "=", 0]])
        accounts = await _rows(erp, "Account", ["name"], [["company", "=", company], ["is_group", "=", 0]]) if rows else []
        info = rows[0] if rows else {}
        missing = [label for label, ok in (("公司主体", bool(rows)), ("本位币", info.get("default_currency")),
                                           ("国家", info.get("country")), ("时区", tz_value),
                                           ("当前财年", years), ("科目表", accounts)) if not ok]
        steps.append(_step(1, "公司主体、币种、时区、财年和科目表", missing,
                           facts={"currency": info.get("default_currency"), "time_zone": tz_value,
                                  "fiscal_year": years[0]["name"] if years else None}))
    except Exception as exc:  # 读不到就是未知，不当完成
        steps.append(_step(1, "公司主体、币种、时区、财年和科目表", [], unknown=[str(exc)[:120]]))
    workflow_conflicts: list[str] = []
    try:
        if await _rows(erp, "Role", ["name"], [["name", "in", list(ENTRY_ROLE_PERMISSIONS)]]):
            workflow_conflicts = await _active_workflow_conflicts(erp)
    except Exception:
        workflow_conflicts = []
    conflict_facts = {"workflow_conflicts": workflow_conflicts} if workflow_conflicts else {}
    try:
        installed = await erp.get("Installed Applications", "Installed Applications")
        apps = [row.get("app_name") for row in installed.get("installed_applications") or []]
        steps.append(_step(2, "预设与模块", [] if "erpnext" in apps else ["ERPNext 未安装"],
                           facts={"apps": apps, "hrms": "hrms" in apps, **conflict_facts}))
    except LedgerError as exc:
        if exc.status_code == 403:
            steps.append(_step(2, "预设与模块", [], unknown=["已装应用清单需系统管理员核对"], facts=conflict_facts))
        else:
            steps.append(_step(2, "预设与模块", [], unknown=[str(exc)[:120]], facts=conflict_facts))
    except Exception as exc:
        steps.append(_step(2, "预设与模块", [], unknown=[str(exc)[:120]], facts=conflict_facts))
    third = [(label, runtime.get(key)) for key, label in (("model", "读单模型"), ("duty", "值班"), ("backup", "离机备份"))]
    missing = [label for label, value in third[:2] if value is False]
    if runtime.get("backup") is False:
        missing.append("还没设异地备份，这台机器坏了账就找不回来")
    steps.append(_step(3, "模型、值班和备份", missing,
                       unknown=[f"{label}状态读不到，由安装员核" for label, value in third if value is None]))
    channels = runtime.get("channels")
    steps.append(_step(4, "收件渠道", [] if channels else ["至少接一个直投或获授权渠道"] if channels is not None else [],
                       unknown=None if channels is not None else ["渠道状态读不到"],
                       facts={"channels": runtime.get("channel_details", channels or [])}))
    try:
        opened = await opening_state(erp, company=company)
        missing = [] if opened["mode"] in {"opened", "new_books"} else ["选新账或导入老账期初"]
        steps.append(_step(5, "新账或老账期初", missing, facts=opened))
    except Exception as exc:
        steps.append(_step(5, "新账或老账期初", [], unknown=[str(exc)[:120]]))
    return {"company": company, "steps": steps, "done": all(step["status"] == "done" for step in steps),
            "next": next((step["step"] for step in steps if step["status"] != "done"), None)}


async def opening_state(erp, *, company: str) -> dict:
    """期初现状：官方期初单据各有几张；没有期初也已有业务单据算“新账已开始”。"""
    counts = {
        "opening_stock": len(await _rows(erp, "Stock Reconciliation", ["name"],
                                         [["company", "=", company], ["purpose", "=", "Opening Stock"],
                                          ["docstatus", "=", 1]])),
        "opening_sales": len(await _rows(erp, "Sales Invoice", ["name"], [["company", "=", company],
                                                                          ["is_opening", "=", "Yes"], ["docstatus", "=", 1]])),
        "opening_purchase": len(await _rows(erp, "Purchase Invoice", ["name"], [["company", "=", company],
                                                                                ["is_opening", "=", "Yes"], ["docstatus", "=", 1]])),
        "opening_entries": len(await _rows(erp, "Journal Entry", ["name"], [["company", "=", company],
                                                                            ["voucher_type", "=", "Opening Entry"],
                                                                            ["docstatus", "=", 1]])),
    }
    business = await _rows(erp, "GL Entry", ["name"], [["company", "=", company], ["is_cancelled", "=", 0],
                                                       ["is_opening", "=", "No"]])
    zero_confirmed = False
    if not any(counts.values()) and not business:
        zero_confirmed = await _zero_opening_confirmed(erp, company)
    mode = "opened" if any(counts.values()) else "new_books" if (business or zero_confirmed) else "undecided"
    return {"mode": mode, "zero_opening_confirmed": zero_confirmed, **counts}


async def zero_opening_preview(erp, *, company: str) -> dict:
    """零期初直接开工预览：不改任何表结构，核明尚无老账期初单据后即可登记纯数据确认标记。"""
    state = await opening_state(erp, company=company)
    if state["mode"] == "opened":
        raise OpeningRefused("本公司已存在期初单据，不能再标记为零期初")
    already = bool(state.get("zero_opening_confirmed") or state["mode"] == "new_books")
    return {"action": "zero_opening", "company": company,
            "status": "already_confirmed" if already else "ready",
            "zero_opening_confirmed": already}


async def zero_opening_apply(erp, preview: dict, *, user: str) -> dict:
    """零 DDL 纯数据写入公司标准登记栏并回读确认。"""
    if preview["status"] == "already_confirmed":
        return {"status": "already_recorded", "zero_opening_confirmed": True, "mode": "new_books"}
    company_name = preview["company"]
    company_doc = await erp.get("Company", company_name, live=True)
    existing_reg = str(company_doc.get("registration_details") or "").rstrip()
    if ZERO_OPENING_MARKER not in existing_reg:
        marker_line = f"# {ZERO_OPENING_MARKER}"
        updated_reg = f"{existing_reg}\n{marker_line}" if existing_reg else marker_line
        await erp.update("Company", company_name, {"registration_details": updated_reg})
    try:
        await erp.call("frappe.desk.form.utils.add_comment", reference_doctype="Company",
                       reference_name=company_name, content=f"零期初直接开工确认（{ZERO_OPENING_MARKER}）",
                       comment_email=user, comment_by=user)
    except LedgerError as exc:
        if exc.status_code != 403:
            raise
    after = await opening_state(erp, company=company_name)
    if not after.get("zero_opening_confirmed") and after["mode"] != "new_books":
        raise OpeningRefused("零期初确认标记回读未生效，请稍后重试")
    return {"status": "recorded", "zero_opening_confirmed": True, "mode": after["mode"]}


# —— 开通录单角色（员工手动录入，事项 #220） ——
#
# 为什么这样开（方案终稿 1.2、1.4，第零期核对 2.1）：
# - 只用 ERPNext 自带的权限管理方法（permission_manager.add / update），绝不直接插 Custom DocPerm：某类单据只要有
#   一行自定义权限，标准权限就整张不认了；官方方法会先把标准行原样抄过来，原有角色的权限一个字不变。
# - 官方“添加”判重只认“不限本人”那一行，录单角色改成“只看自己建的”后再跑一遍会多插一行“能看全部”（越权）。
#   所以每个（单据，角色）先查有没有这个角色的行：有就只改不一致的栏，没有才加；有两行以上就停下交人核。
# - update 的值一律传字符串 "1"/"0"：官方用字符串比较，传整数时“设了只看本人就自动关报表”那步不触发。
# - 新行官方默认 read=1、export=1（Custom DocPerm 字段默认值），录单角色不给导出，逐栏改到位。
# - 录单角色不给提交、取消、删除：员工只存草稿，入账永远要有权的人点（所有者 12-13 拍板二、四）；
#   丢弃草稿走账本自带的“丢弃”，只要写权限，不物理删除（所有者 12-10）。不给 Item Price 读（防看到进价，拍板三）。
# - 不启用审批流（Workflow）：它的“只许谁改”服务器不核，还会改写单据状态（方案 1.5）；装了就停。
# - 开完逐行回读：除录单角色外，受影响单据上所有角色的权限行逐栏不变；录单角色每单据恰好 1 行、逐栏和下表一致。

ENTRY_ROLE_PROFILES = {POSTS[key][0]: POSTS[key][1] for key in _ENTRY_POSTS}


async def prepare_profile(erp, name: str, roles: frozenset[str], *, preview=False) -> frozenset[str]:
    # 后绑职工会重存用户，未绑时原生自动摘 Employee。电视号不能带它，否则先被转为后台用户。
    wanted = roles if ERPNEXT_VIEWER_ROLE in roles else roles | {"Employee"}
    rows = [{"role": role} for role in sorted(wanted)]
    try:
        doc = await erp.get("Role Profile", name, live=True)
    except LedgerError as exc:
        if exc.status_code != 404:
            raise
        if not preview:
            await erp.insert("Role Profile", {"role_profile": name, "roles": rows})
        return wanted
    actual = frozenset(row["role"] for row in doc.get("roles", []))
    # 仅无人使用的开箱旧录单包补员工。客户定制包原样用，已挂人的包一律不改。
    if (name in ENTRY_ROLE_PROFILES and actual == roles
            and not await _rows(erp, "User", ["name"], [["role_profile_name", "=", name]])
            and not await _rows(erp, "User", ["name"], [["User Role Profile", "role_profile", "=", name]])):
        if not preview:
            await erp.update("Role Profile", name, {"modified": doc["modified"], "roles": rows})
        return wanted
    return actual


# 角色 → (单据, 给哪几项, 只看本人建的)。仓管要从全公司订单转发货、收货，订单读不限本人。
# 工序卡三岗都给：手机扫码报工是给员工用的，卡是工单带出来的，不限本人建的（#4795）；工单里有成本，不给。
ENTRY_ROLE_PERMISSIONS: dict[str, tuple[tuple[str, tuple[str, ...], bool], ...]] = {
    "BizHub 销售录单": (
        ("Sales Order", ("read", "write", "create"), True),
        ("Customer", ("read",), False),
        ("Item", ("read",), False),
        ("Price List", ("select",), False),
        # 客户和客户组都没设价目表时，录入取价要读“销售设置 → 默认价目表”（官方 get_single_value 核读权）。
        # 只给读：销售设置里没有成本和进价，写、提交、删除一律不给（事项 #227）。
        ("Selling Settings", ("read",), False),
        ("Job Card", ("read", "write", "create"), False),
    ),
    "BizHub 仓管录单": (
        ("Sales Order", ("read",), False),
        ("Purchase Order", ("read",), False),
        # 从订单生成发货单、收货单时 ERPNext 会核往来方读权（空白机实测 make_delivery_note 403「Customer」）。
        ("Customer", ("read",), False),
        ("Supplier", ("read",), False),
        ("Delivery Note", ("read", "write", "create"), True),
        ("Purchase Receipt", ("read", "write", "create"), True),
        ("Item", ("read",), False),
        ("Warehouse", ("read",), False),
        ("Bin", ("read",), False),  # 扫货品码看各仓还有多少；估值和金额在成本字段里
        ("Job Card", ("read", "write", "create"), False),
    ),
    "BizHub 采购录单": (
        ("Purchase Order", ("read", "write", "create"), True),
        ("Supplier", ("read",), False),
        ("Item", ("read",), False),
        ("Price List", ("select",), False),
        ("Job Card", ("read", "write", "create"), False),
    ),
}
_PTYPES = ("read", "write", "create", "delete", "submit", "cancel", "amend", "mask", "report", "export",
           "import", "share", "print", "email", "select")
_PERM_METHOD = "frappe.core.page.permission_manager.permission_manager."
_ENTRY_DOCTYPES = tuple(sorted({row[0] for rows in ENTRY_ROLE_PERMISSIONS.values() for row in rows}))
# 录单场景涉及、也不许开审批流的核心单据。
_NO_WORKFLOW_DOCTYPES = ("Sales Order", "Purchase Order", "Delivery Note", "Purchase Receipt")


def _wanted_columns(ptypes: tuple[str, ...], if_owner: bool) -> dict[str, int]:
    return {**{ptype: int(ptype in ptypes) for ptype in _PTYPES}, "if_owner": int(if_owner)}


def _columns(row: Mapping[str, Any]) -> dict[str, int]:
    return {key: int(row.get(key) or 0) for key in (*_PTYPES, "if_owner")}


async def _permission_rows(erp) -> list[dict]:
    """受影响单据当前生效的权限行：有自定义行就只认自定义行，否则认标准行（和 ERPNext get_valid_perms 同口径）。"""
    fields = json.dumps(["parent", "role", "permlevel", "if_owner", *_PTYPES])
    filters = json.dumps([["parent", "in", [*_ENTRY_DOCTYPES, "Bin"]]])
    custom = await erp.read_method_get("frappe.client.get_list", doctype="Custom DocPerm", fields=fields,
                                       filters=filters, limit_page_length=0)
    standard = await erp.read_method_get("frappe.client.get_list", doctype="DocPerm", parent="DocType",
                                         fields=fields, filters=filters, limit_page_length=0)
    if not isinstance(custom, list) or not isinstance(standard, list):
        raise OpeningRefused("读不到单据权限表，请用系统管理员本人登录")
    customised = {row["parent"] for row in custom}
    return [*custom, *(row for row in standard if row["parent"] not in customised)]


def _others_snapshot(rows: list[dict], *, cost_only: bool) -> list:
    entry_roles = set() if cost_only else set(ENTRY_ROLE_PERMISSIONS)
    return sorted(
        ([row["parent"], row["role"], int(row.get("permlevel") or 0), sorted(_columns(row).items())]
         for row in rows if row["role"] not in entry_roles),
        key=lambda item: json.dumps(item, ensure_ascii=False),
    )


# 仅保护成本和毛利。成交价、价目表价必须仍在零级，否则录单员保存会被账本清空。
_COST_FIELDS = {
    "Item": ("valuation_rate", "last_purchase_rate", "standard_rate"),
    "Sales Order Item": ("valuation_rate", "gross_profit"),
    "Delivery Note Item": ("incoming_rate",),
    "Bin": ("valuation_rate", "stock_value"),
    "Job Card": ("hour_rate",),
}
_COST_PARENTS = ("Item", "Sales Order", "Delivery Note", "Bin", "Job Card")


async def _cost_setters(erp) -> list[dict]:
    existing = await _rows(erp, "Property Setter", ["name", "doc_type", "field_name", "value", "property_type"],
                           [["doc_type", "in", list(_COST_FIELDS)], ["property", "=", "permlevel"],
                            ["doctype_or_field", "=", "DocField"]])
    changes = []
    for dt, fields in _COST_FIELDS.items():
        for fieldname in fields:
            matches = [r for r in existing if r["doc_type"] == dt and r["field_name"] == fieldname]
            if len(matches) > 1 or (matches and str(matches[0]["value"]) not in ("0", "1")):
                raise OpeningRefused(f"{dt}.{fieldname} 已有冲突的权限级别，请先核对")
            if not matches or str(matches[0]["value"]) != "1" or matches[0]["property_type"] != "Int":
                changes.append({"doc_type": dt, "field_name": fieldname, "name": matches[0]["name"] if matches else None})
    return changes


def _cost_permissions(rows: list[dict], operations: list[dict]) -> list:
    # Frappe 要求同角色先有零级，不能为字段权限扩大整单读取范围。模拟改后的行供保存后逐列比对。
    missing = []
    for dt in _COST_PARENTS:
        for row in rows.copy():
            if row["parent"] == dt and int(row["permlevel"] or 0) == 1 and cost_restricted_role(row["role"]):
                operations.append({"doctype": dt, "role": row["role"], "permlevel": 1, "action": "remove",
                                   "if_owner": _columns(row)["if_owner"]})
                rows.remove(row)
        for role in COST_ROLES:
            mine = [r for r in rows if r["parent"] == dt and r["role"] == role]
            base = [r for r in mine if not int(r["permlevel"] or 0)]
            if not base:
                missing.append([dt, role])
                continue
            grants = [r for r in mine if int(r["permlevel"] or 0) == 1 and not _columns(r)["if_owner"]]
            if len(grants) > 1:
                raise OpeningRefused(f"{dt} 上「{role}」一级权限重复，请先核对")
            if not grants:
                row = dict(parent=dt, role=role, permlevel=1, **_wanted_columns(("read", "export"), False))
                rows.append(row)
            else:
                row = grants[0]
            wanted = {"read": 1, "write": int(any(_columns(r)["write"] and not _columns(r)["if_owner"] for r in base))}
            if not grants:
                wanted["export"] = 0
            changes = {k: str(v) for k, v in wanted.items() if _columns(row)[k] != v}
            if changes or not grants:
                operations.append({"doctype": dt, "role": role, "permlevel": 1,
                                   "action": "update" if grants else "add", "changes": changes})
                row.update(changes)
    return missing


async def _active_workflow_conflicts(erp) -> list[str]:
    workflows = await erp.read_method_get(
        "frappe.client.get_list", doctype="Workflow", fields=json.dumps(["name", "document_type"]),
        filters=json.dumps([["document_type", "in", list(_NO_WORKFLOW_DOCTYPES)], ["is_active", "=", 1]]),
        limit_page_length=0)
    conflicts: list[str] = []
    for flow in workflows if isinstance(workflows, list) else []:
        dt = str(flow.get("document_type") or "")
        flow_name = str(flow.get("name") or "")
        conflicts.append(
            f"「{document_label(dt)}」当前启用了活动审批流「{flow_name}」，与简化录单岗位（员工存草稿、主管审单提交）冲突；"
            "请在底层管理后台停用这四类核心单据（销售订单、采购订单、销售发货单、采购收货单）的活动审批流后再启用录单岗位"
            "（其他单据审批流不受影响；若确需订单多级审批，请停用简化录单岗并改走标准后台角色）。"
        )
    return conflicts


async def entry_roles_preview(erp, *, cost_only: bool = False) -> dict:
    """要开的录单角色、模板和逐行权限改动；有审批流或重复行就不放行。只读。"""
    rows = await _permission_rows(erp)
    operations: list[dict] = []
    setters = await _cost_setters(erp)
    missing = _cost_permissions(rows, operations)
    existing_roles = {row["name"] for row in await _rows(erp, "Role", ["name"], [["name", "in", list(ENTRY_ROLE_PERMISSIONS)]])}
    workflow_conflicts = await _active_workflow_conflicts(erp) if (not cost_only or existing_roles) else []
    preview = {
        "cost_only": cost_only,
        "cost_setters": setters,
        "missing_base_permissions": missing,
        "operations": operations,
        "others_digest": _digest(_others_snapshot(rows, cost_only=cost_only)),
        "workflow_conflicts": workflow_conflicts,
    }
    # 已有站点可以只收紧字段。不开新岗位，不碰任何零级权限，回读时连录单角色也逐行核对。
    if cost_only:
        return {**preview, "status": "ready" if operations or setters else "already_done",
                "roles_to_create": [], "profiles_to_create": [], "blockers": []}
    blockers: list[str] = list(workflow_conflicts)
    existing_profiles = {row["name"] for row in await _rows(erp, "Role Profile", ["name"],
                                                             [["name", "in", list(ENTRY_ROLE_PROFILES)]])}
    for role, grants in ENTRY_ROLE_PERMISSIONS.items():
        for doctype, ptypes, if_owner in grants:
            mine = [row for row in rows if row["parent"] == doctype and row["role"] == role
                    and int(row.get("permlevel") or 0) == 0]
            wanted = _wanted_columns(ptypes, if_owner)
            if len(mine) > 1:
                blockers.append(f"{doctype} 上「{role}」已有 {len(mine)} 行权限，请在权限管理里核对后只留一行")
                continue
            current = _columns(mine[0]) if mine else {**_wanted_columns(("read", "export"), False)}
            changes = {key: str(value) for key, value in wanted.items() if current.get(key) != value}
            if mine and not changes:
                continue
            operations.append({"doctype": doctype, "role": role, "action": "update" if mine else "add",
                               "changes": changes})
    return {
        **preview,
        "status": "blocked" if blockers else "ready" if operations or setters or len(existing_roles) < len(ENTRY_ROLE_PERMISSIONS)
        or len(existing_profiles) < len(ENTRY_ROLE_PROFILES) else "already_done",
        "blockers": blockers,
        "roles_to_create": [role for role in ENTRY_ROLE_PERMISSIONS if role not in existing_roles],
        "profiles_to_create": [name for name in ENTRY_ROLE_PROFILES if name not in existing_profiles],
    }


async def entry_roles_apply(erp, preview: dict) -> dict:
    """按预览开通，开完逐行回读。回读不一致就报“结果待核”和哪几行，不再往下改。"""
    if preview["status"] == "blocked":
        raise OpeningRefused("；".join(preview["blockers"]))
    if preview["status"] == "already_done":
        return {"status": "already_done", "problems": []}
    for role in preview["roles_to_create"]:
        # 录单员要能登录我们的页面（拿防伪令牌靠后台会话），角色保留后台访问。
        await erp.insert("Role", {"role_name": role, "desk_access": 1})
    for name in preview["profiles_to_create"]:
        await prepare_profile(erp, name, ENTRY_ROLE_PROFILES[name])
    for op in preview["operations"]:
        level = op.get("permlevel", 0)
        if op["action"] == "remove":
            await erp.call(_PERM_METHOD + "remove", doctype=op["doctype"], role=op["role"],
                           permlevel=level, if_owner=op["if_owner"])
            continue
        if op["action"] == "add":
            await erp.call(_PERM_METHOD + "add", parent=op["doctype"], role=op["role"], permlevel=level)
        if_owner = op["changes"].get("if_owner", "1" if any(
            dt == op["doctype"] and owner for dt, _p, owner in ENTRY_ROLE_PERMISSIONS.get(op["role"], ())) else "0")
        # 先开后关（官方每改一栏就校验“至少留一项基本权限”，价目表要先开“可选”再关“读”），最后设只看本人
        # （官方设只看本人时顺手关报表）。
        for ptype, value in sorted(op["changes"].items(), key=lambda item: (item[0] == "if_owner", item[1] == "0")):
            await erp.call(_PERM_METHOD + "update", doctype=op["doctype"], role=op["role"], permlevel=level,
                           ptype=ptype, value=value, if_owner=if_owner)
    for change in preview["cost_setters"]:
        values = {"value": "1", "property_type": "Int"}
        if change["name"]:
            await erp.update("Property Setter", change["name"], values)
        else:
            await erp.insert("Property Setter", {**values, "doctype_or_field": "DocField", "property": "permlevel",
                                                 "doc_type": change["doc_type"], "field_name": change["field_name"]})
    after = await _permission_rows(erp)
    problems: list[str] = []
    if await _cost_setters(erp):
        problems.append("成本和毛利字段的权限级别未全部生效")
    if any(r["parent"] in _COST_PARENTS and int(r["permlevel"] or 0) == 1 and cost_restricted_role(r["role"])
           for r in after):
        problems.append("录单或只读角色仍有成本字段权限")
    if _digest(_others_snapshot(after, cost_only=preview["cost_only"])) != preview["others_digest"]:
        problems.append("开通后其他角色在录入相关单据上的权限和预览不一致，请在权限管理里逐行核对")
    for role, grants in (() if preview["cost_only"] else ENTRY_ROLE_PERMISSIONS.items()):
        for doctype, ptypes, if_owner in grants:
            mine = [row for row in after if row["parent"] == doctype and row["role"] == role
                    and int(row.get("permlevel") or 0) == 0]
            if len(mine) != 1:
                problems.append(f"{doctype} 上「{role}」应恰好 1 行，实际 {len(mine)} 行")
            elif _columns(mine[0]) != _wanted_columns(ptypes, if_owner):
                problems.append(f"{doctype} 上「{role}」的权限和预期不一致")
    return {"status": "done" if not problems else "needs_review", "problems": problems,
            "checked_doctypes": list(_ENTRY_DOCTYPES)}


# 财务岗位（#4795）记账靠 ERPNext 自带的“会计”，这里只补它缺、办账又要用的几行。
# 客户、供应商给建档：新公司账上是空的，派给他的付款、发票卡片大半是新来往方，建不了档这张单就办不下去。
# 消息给看给写、评论给看：不然卡片上看不到原图，“要你处理”整张清单打不开，单记完了消息标不成“办完”、卡片还留着。
# 邮件仍由账本按本人邮箱挡着。
_FINANCE_GRANTS = {
    "Customer": ("read", "write", "create"), "Supplier": ("read", "write", "create"),
    "Purchase Order": ("read",), "Subcontracting Order": ("read",), "Communication": ("read", "write"), "Comment": ("read",),
}


async def finance_role_apply(erp) -> dict:
    """开通门口认人用的“BizHub 财务”角色，已开通就什么都不动。老板第一次给人选“财务”时用他本人的登录开，
    所以新装的和升级上来的客户都不用多做一步；没人选过的站点不会多出角色和权限行。"""
    if not await _rows(erp, "Role", ["name"], [["name", "=", FINANCE_ROLE]]):
        await erp.insert("Role", {"role_name": FINANCE_ROLE, "desk_access": 1})
    problems = []
    for doctype, ptypes in _FINANCE_GRANTS.items():
        row = [["parent", "=", doctype], ["role", "=", FINANCE_ROLE], ["permlevel", "=", 0]]
        done = row + [[ptype, "=", 1] for ptype in ptypes]
        if await _rows(erp, "Custom DocPerm", ["name"], done):
            continue
        if not await _rows(erp, "Custom DocPerm", ["name"], row):
            await erp.call(_PERM_METHOD + "add", parent=doctype, role=FINANCE_ROLE, permlevel=0)
        for ptype in ptypes:
            await erp.call(_PERM_METHOD + "update", doctype=doctype, role=FINANCE_ROLE, permlevel=0,
                           ptype=ptype, value="1", if_owner="0")
        if not await _rows(erp, "Custom DocPerm", ["name"], done):
            problems.append(f"「{document_label(doctype)}」的权限没开成")
    return {"problems": problems}
