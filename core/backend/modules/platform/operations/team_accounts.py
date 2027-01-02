"""设置“成员和权限”：老板给普通员工建号、停用/启用、改登录名、重置密码、换普通岗位（事项 #241）。

只做转一手，账号还是 ERPNext 自带的 User 单据（FINAL-PLAN 3.5）：
- 一律用当前登录管理员本人的账本会话（``verified_session_client``），绝不借后端程序钥匙；本人要原生持有
  System Manager，且只认电脑端（请求头 ``X-BizHub-Surface: desktop``），手机打开设置页只读。新建例外：总管弹的卡
  本人在手机上也能点（所有者 12-11），小老板多半只拿着手机。
- 定位是“防误操作护栏”，不是防提权：持有 System Manager 的人本来就能进账本后台。护栏防的是手滑——
  动了带接口钥匙的程序账号（整单保存会清掉搬迁直写的钥匙密文，11-26 掉钥匙断连）、给员工发了老板权限、
  建出用户名被清空的半成品号、把自己或别的管理员停掉。
- 岗位只给普通受限岗位（所有者 12-13 拍板：下拉不放系统管理员）；服务器不收前端传来的任意角色。
- 每次写都带页面读到的修改时间，交 ERPNext 原生“是不是最新”核（冲突回 417），写后实时回读逐栏核对。
- 密码只在请求体里转给 ERPNext，不进回包、日志和诊断包。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from contextlib import asynccontextmanager
from typing import Any, Mapping

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.config import settings
from backend.routers.auth import (
    ENTRY_ROLES,
    ERPNEXT_VIEWER_ROLE,
    FINANCE_ROLE,
    MACHINE_ACCOUNT_PATTERN,
    MACHINE_ROLES,
    RESERVED_ERPNEXT_USERS,
    require_auth,
    verified_session_client,
)

router = APIRouter(prefix="/team-accounts", tags=["team-accounts"])

ADMIN_ROLE = "System Manager"
PAGE_WRITE_ROLE = "BizHub 页面写账"
QUERY_VIEWER_ROLE = "BizHub 只读查询"
_ASK_PROFILE = "BizHub 问总管"
# ERPNext 自动给的角色，不算岗位（读角色行时可能带上）。“Employee”是员工档案里填了登录账号时它给的。
_AUTOMATIC_ROLES = frozenset({"All", "Guest", "Desk User", "Employee", _ASK_PROFILE})
# 普通岗位（FINAL-PLAN 3.5 表）：键 → (岗位名, 首次建包的角色, 岗位说明)。录单三岗和财务可以兼任（小公司常一人兼两样）；只读、电视号只能单独一个角色。
# 财务（#4795）：网页门口认“BizHub 财务”，能记哪些账用 ERPNext 自带的“会计”，点得动入账按钮靠“页面写账”。
# 不用“会计经理”：它能进账本后台、改公司和账务设置，那是老板的事。
# 电视号必须单角色“BizHub 只读查看”：后端只在角色恰好等于它时才当大屏账号（auth.py dashboard_only）。
# 第三格是给老板看的一句人话，设置页、开号卡、总管都用这一句。
POSTS: dict[str, tuple[str, frozenset[str], str]] = {
    "sales_entry": ("销售录单员", frozenset({"BizHub 销售录单"}), "开销售订单，存着等您入账，看不到成本和毛利"),
    "warehouse_entry": ("仓管收发货员", frozenset({"BizHub 仓管录单"}), "收货、发货，存着等您入账；看得到订单和收货单上的单价、金额，看不到毛利"),
    "purchase_entry": ("采购录单员", frozenset({"BizHub 采购录单"}), "开采购订单，存着等您入账，看不到成本和毛利"),
    "finance": ("财务", frozenset({FINANCE_ROLE, "Accounts User", PAGE_WRITE_ROLE}), "记收款、付款、发票，点了就入账；改不了公司设置"),
    "viewer": ("只读查看员", frozenset({QUERY_VIEWER_ROLE}), "什么都能看，连进价也看得到，什么都改不了"),
    "screen_viewer": ("电视大屏只读号", frozenset({ERPNEXT_VIEWER_ROLE}), "挂在墙上的电视用，只放大屏"),
}
_ENTRY_POSTS = ("sales_entry", "warehouse_entry", "purchase_entry")
_COMBINABLE_POSTS = (*_ENTRY_POSTS, "finance")
# 电视号几台电视共用一个账号同时在线（上游默认只许 2 个会话）。
SCREEN_SESSIONS = 5
USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,30}$")
_RESERVED_USERNAMES = frozenset({"admin", "administrator", "guest", "root", "system"})
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_LIST_LIMIT = 500


class TeamRefused(ValueError):
    """护栏拦下或回读不一致：中文原因直接给页面。"""

    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


def _roles_of(doc: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(str(row.get("role") or "").strip() for row in doc.get("roles") or []
                     if isinstance(row, Mapping)) - _AUTOMATIC_ROLES - {""}


def _privileged_roles() -> frozenset[str]:
    return frozenset({ADMIN_ROLE, PAGE_WRITE_ROLE, str(settings.erpnext_owner_role or "").strip()}) - {""}


def post_for_roles(roles: frozenset[str]) -> list[str] | None:
    """角色集合正好是某个普通岗位（或能兼任的几个岗）时回岗位键，否则 None（自定义权限，只读展示）。"""
    if not roles:
        return None
    for key, (_label, wanted, _what) in POSTS.items():
        if key not in _COMBINABLE_POSTS and roles == wanted:
            return [key]
    held = [key for key in _COMBINABLE_POSTS if POSTS[key][1] <= roles]
    if held and roles == frozenset().union(*(POSTS[key][1] for key in held)):
        return held
    return None


def lock_reason(doc: Mapping[str, Any], me: str) -> str | None:
    """团队页不许动这个账号的原因；None＝可以停用/启用、改登录名、重置密码（FINAL-PLAN 3.5 绝对禁改名单）。"""
    name = str(doc.get("name") or "")
    roles = _roles_of(doc)
    if name in RESERVED_ERPNEXT_USERS:
        return "系统内置账号"
    if "api_key" not in doc:
        return "没核到是不是程序在用，先不能改"
    if doc.get("api_key"):
        return "程序在用，改了会断开"
    if MACHINE_ACCOUNT_PATTERN.match(name) or roles & MACHINE_ROLES:
        return "系统自己用"
    if name == me:
        return "您自己，在“我的账号”里改"
    # 财务岗自带“页面写账”，不因此算管理员，否则老板停用不了他、重置不了密码；没挂财务岗却有页面写账的照旧锁。
    if (roles - POSTS["finance"][1] if FINANCE_ROLE in roles else roles) & _privileged_roles():
        return "管理员账号，请在账本后台维护"
    return None


def _profiles(doc: Mapping[str, Any]) -> set[str]:
    names = {row["role_profile"] for row in doc.get("role_profiles") or []}
    if doc.get("role_profile_name"):
        names.add(doc["role_profile_name"])
    names.discard(_ASK_PROFILE)
    return names


def _member_posts(doc: Mapping[str, Any]) -> list[str] | None:
    if not (names := _profiles(doc)):
        return post_for_roles(_roles_of(doc))
    posts = [key for key, (name, _, _) in POSTS.items() if name in names]
    return posts if len(posts) == len(names) else None


def member_row(doc: Mapping[str, Any], me: str) -> dict[str, Any]:
    roles = _roles_of(doc)
    reason = lock_reason(doc, me)
    posts = None if reason else _member_posts(doc)
    return {
        "name": str(doc.get("name") or ""),
        "full_name": str(doc.get("full_name") or doc.get("first_name") or doc.get("name") or ""),
        "email": str(doc.get("email") or ""),
        "username": str(doc.get("username") or ""),
        "enabled": bool(int(doc.get("enabled") or 0)),
        "last_login": str(doc.get("last_login") or ""),
        "modified": str(doc.get("modified") or ""),
        "roles": sorted(roles),
        "program_account": bool(doc.get("api_key")) or bool(MACHINE_ACCOUNT_PATTERN.match(str(doc.get("name") or "")))
        or bool(roles & MACHINE_ROLES),
        "is_me": doc.get("name") == me,
        "lock_reason": reason,
        "posts": posts,
    }


# —— 本人会话 ——

def _surface_is_desktop(request: Request) -> bool:
    return str(request.headers.get("X-BizHub-Surface") or "").strip().lower() == "desktop"


@asynccontextmanager
async def _admin_session(claims, request: Request, *, write: bool, phone: bool = False):
    """本人会话，且本人现在仍原生持有 System Manager；写操作还要电脑端，``phone`` 的除外。"""
    from .public import LedgerError, LedgerUnavailable

    if claims.get("role") != "admin" or claims.get("credential_kind") != "session":
        raise HTTPException(403, "只有系统管理员本人登录才能管理团队成员")
    if write and not phone and not _surface_is_desktop(request):
        raise HTTPException(403, "手机上只能查看团队成员，请到电脑上办理")
    try:
        erp = await verified_session_client(claims, read_only=not write)
        try:
            roles = await erp.read_method_get("frappe.core.doctype.user.user.get_current_user_roles")
            if not isinstance(roles, list) or ADMIN_ROLE not in roles:
                raise HTTPException(403, "只有系统管理员才能管理团队成员")
            yield erp
        finally:
            await erp.close()
    except HTTPException:
        raise
    except TeamRefused as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except LedgerError as exc:
        message = str(exc)
        if "modified after you have opened" in message or "TimestampMismatch" in message:
            raise HTTPException(409, "这个账号刚被别人改过，请刷新后再办") from exc
        if "Throttled" in message:
            raise HTTPException(429, "1 小时内新建账号过多，请稍后再试") from exc
        raise HTTPException(403 if exc.status_code in (401, 403) else 409, _ledger_text(message)) from exc
    except LedgerUnavailable as exc:
        if "→ 429" in str(exc):
            raise HTTPException(429, "1 小时内新建账号过多，请稍后再试") from exc
        raise HTTPException(503, "账本暂时连不上，结果待核，请刷新列表核对") from exc


def _ledger_text(message: str) -> str:
    from .public import refusal_text

    return refusal_text(message)[:300] or "账本没有接受这次修改"


async def _get_list(erp, doctype: str, fields: list[str], filters: list, **extra) -> list[dict]:
    rows = await erp.read_method_get("frappe.client.get_list", doctype=doctype, fields=json.dumps(fields),
                                     filters=json.dumps(filters), limit_page_length=_LIST_LIMIT, **extra)
    if not isinstance(rows, list):
        raise TeamRefused("读不到账号列表，请用系统管理员本人登录", 403)
    return rows


_USER_FIELDS = ["name", "full_name", "first_name", "email", "username", "enabled", "api_key", "last_login",
                "modified", "role_profile_name"]


async def _members(erp, me: str) -> list[dict]:
    users = await _get_list(erp, "User", _USER_FIELDS, [["name", "!=", "Guest"]],
                            order_by="enabled desc, full_name asc, name asc")
    names = [row["name"] for row in users]
    role_rows = await _get_list(erp, "Has Role", ["parent", "role"],
                                [["parenttype", "=", "User"], ["parent", "in", names]], parent="User",
                                order_by="parent asc, idx asc") if names else []
    profile_rows = await _get_list(erp, "User Role Profile", ["parent", "role_profile"],
                                   [["parenttype", "=", "User"], ["parent", "in", names]], parent="User") if names else []
    roles: dict[str, list[dict]] = {}
    for row in role_rows:
        roles.setdefault(row["parent"], []).append({"role": row["role"]})
    profiles: dict[str, list[dict]] = {}
    for row in profile_rows:
        profiles.setdefault(row["parent"], []).append(row)
    return [member_row({**user, "roles": roles.get(user["name"], []),
                        "role_profiles": profiles.get(user["name"], [])}, me)
            for user in users]


async def _live_user(erp, name: str) -> dict:
    doc = await erp.get("User", name, live=True)
    if doc.get("name") != name:
        raise TeamRefused("没有读到这个账号，请刷新后再试", 404)
    if "api_key" not in doc:
        # 单据接口不输出空值栏：没挂钥匙的账号读回来就是缺这一栏，和“没权限看”分不开。列表接口有权看就会带出空值，用它分清。
        rows = await _get_list(erp, "User", ["name", "api_key"], [["name", "=", name]])
        if len(rows) == 1 and "api_key" in rows[0]:
            doc = {**doc, "api_key": rows[0]["api_key"]}
    return doc


async def _editable_user(erp, name: str, me: str, expected_modified: str) -> dict:
    doc = await _live_user(erp, name)
    reason = lock_reason(doc, me)
    if reason:
        raise TeamRefused(f"这个账号不能在这里修改：{reason}", 403)
    if str(doc.get("modified") or "") != expected_modified:
        raise TeamRefused("这个账号刚被别人改过，请刷新后再办")
    return doc


async def _username_taken(erp, value: str, *, exclude: str = "") -> bool:
    """登录名、手机号、账号名三处都不许撞（ERPNext 登录这三样都认）。"""
    for field in ("username", "mobile_no", "name"):
        filters = [[field, "=", value]] + ([["name", "!=", exclude]] if exclude else [])
        if await _get_list(erp, "User", ["name"], filters):
            return True
    return False


def _check_username(username: str) -> str:
    username = username.strip()
    if (not USERNAME_PATTERN.fullmatch(username) or username in _RESERVED_USERNAMES
            or username.startswith("bizhub-")):
        raise TeamRefused("登录用户名只能用小写字母、数字和 . _ -，2 到 31 位，不能用 admin 等保留名", 422)
    return username


async def _entry_roles_status(erp) -> dict:
    from .public import opening_setup

    try:
        preview = await opening_setup.entry_roles_preview(erp)
    except Exception:
        return {"status": "unknown", "blockers": []}
    return {"status": preview["status"], "blockers": preview["blockers"],
            "cost_pending": bool(preview["cost_setters"] or any(op.get("permlevel") == 1 for op in preview["operations"]))}


async def _open_posts(erp, posts: list[str], *, preview=False) -> tuple[list[dict], set[str]]:
    """角色以账本现有岗位包为准，确认前只读，不开角色、不写包。"""
    from .public import opening_setup

    keys = list(dict.fromkeys(posts))
    if not keys or any(key not in POSTS for key in keys):
        raise TeamRefused("请选择一个普通岗位", 422)
    if len(keys) > 1 and any(key not in _COMBINABLE_POSTS for key in keys):
        raise TeamRefused("只读查看员、电视大屏号不能和别的岗位兼任", 422)
    if not preview and "finance" in keys:
        result = await opening_setup.finance_role_apply(erp)
        if result["problems"]:
            raise TeamRefused("财务岗位的权限没有开通成：" + "；".join(result["problems"]))
    roles: set[str] = set()
    profiles = []
    for key in keys:
        name, defaults, _ = POSTS[key]
        actual = await opening_setup.prepare_profile(erp, name, defaults, preview=preview)
        protected = _privileged_roles() | MACHINE_ROLES
        if key == "finance" and FINANCE_ROLE in actual:
            protected -= {PAGE_WRITE_ROLE}
        if not actual or actual & protected:
            raise TeamRefused(f"「{name}」没有角色或含管理、程序权限，请在账本后台核对")
        if (key == "screen_viewer") != (ERPNEXT_VIEWER_ROLE in actual) or (key == "screen_viewer" and actual != defaults):
            raise TeamRefused("电视大屏号只能有大屏只读权限")
        roles.update(actual)
        profiles.append({"role_profile": name})
    if not preview:
        for role in roles:
            if not await _role_exists(erp, role):
                raise TeamRefused(f"本站还没有可用的「{role}」角色，请先在账本后台核对")
        if roles.intersection(ENTRY_ROLES) and (await _entry_roles_status(erp))["status"] != "already_done":
            raise TeamRefused("录单角色权限还没开通完，请先点“准备录单岗位”")
    return profiles, roles


def _matches(doc, profiles, roles):
    return (_profiles(doc) == ({row["role_profile"] for row in profiles} - {_ASK_PROFILE})
            and ({r["role"] for r in doc.get("roles", [])} - {_ASK_PROFILE}) == (roles - {_ASK_PROFILE})
            and (ERPNEXT_VIEWER_ROLE not in roles or doc.get("user_type") == "Website User"))


def _role_changes(roles):
    # 只在整岗增加或移除时用岗位说明；部分变动、包外权限逐条显示账本角色名。
    changes = []
    for label, defaults, what in POSTS.values():
        if defaults <= roles:
            changes.append(f"{label}（{what}）")
            roles = roles - defaults
    return changes + sorted(roles)


async def _role_exists(erp, role: str) -> bool:
    return bool(await _get_list(erp, "Role", ["name"], [["name", "=", role], ["disabled", "=", 0]]))


# —— 接口 ——

@router.get("/context")
async def team_context(request: Request, claims=Depends(require_auth)):
    """团队页读数：本站员工录入开没开（只读）、录单角色开通情况、能不能新建/改岗、可选岗位、成员列表。"""
    async with _admin_session(claims, request, write=False) as erp:
        me = str(claims["erpnext_user"])
        members = await _members(erp, me)
        entry_roles = await _entry_roles_status(erp)
        screen_role = await _role_exists(erp, ERPNEXT_VIEWER_ROLE)
        viewer_role = await _role_exists(erp, QUERY_VIEWER_ROLE)
    self_service = settings.team_self_service_enabled
    return {
        "manual_entry_enabled": settings.manual_entry_enabled,
        "manual_entry_source": "服务器环境配置" if settings.manual_entry_override is not None
        else ("通用版默认" if settings.generic_runtime else "企业档案默认"),
        "entry_roles": entry_roles,
        "can_create": self_service,
        "can_change_post": self_service,
        "editable_on_this_surface": _surface_is_desktop(request),
        "posts": [{"key": key, "label": label, "what": what, "roles": sorted(roles),
                   "available": (entry_roles["status"] == "already_done" if key in _ENTRY_POSTS
                                 else True if key == "finance"  # 选了就当场开通，见 _open_posts
                                 else screen_role if key == "screen_viewer" else viewer_role)}
                  for key, (label, roles, what) in POSTS.items()],
        "members": members,
    }


def _proof(claims, payload: Any) -> str:
    return hashlib.sha256(json.dumps([claims["jti"], payload], ensure_ascii=False, sort_keys=True,
                                     default=str).encode()).hexdigest()[:32]


class EntryRolesScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cost_only: bool = False


@router.post("/entry-roles/preview")
async def team_entry_roles_preview(request: Request, payload: EntryRolesScope = EntryRolesScope(), claims=Depends(require_auth)):
    """开通三套录单角色（开箱同一步，复用 opening_setup）；不受员工录入开关管，录入关着也能先开通。只读。"""
    from .public import opening_setup

    async with _admin_session(claims, request, write=False) as erp:
        preview = await opening_setup.entry_roles_preview(erp, cost_only=payload.cost_only)
    return {**preview, "preview_hash": _proof(claims, preview)}


class EntryRolesApplyIn(EntryRolesScope):
    expected_preview_hash: str = Field(min_length=1, max_length=64)


@router.post("/entry-roles/apply")
async def team_entry_roles_apply(payload: EntryRolesApplyIn, request: Request, claims=Depends(require_auth)):
    from .public import opening_setup

    async with _admin_session(claims, request, write=True, phone=True) as erp:
        preview = await opening_setup.entry_roles_preview(erp, cost_only=payload.cost_only)
        if not hmac.compare_digest(payload.expected_preview_hash, _proof(claims, preview)):
            raise HTTPException(409, detail={"message": "权限在预览之后有变化，请重新预览", "current": preview})
        try:
            return await opening_setup.entry_roles_apply(erp, preview)
        except opening_setup.OpeningRefused as exc:
            raise HTTPException(409, str(exc)) from exc


class CreateMemberIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    full_name: str = Field(min_length=1, max_length=60)
    username: str = Field(min_length=2, max_length=31)
    email: str = Field(default="", max_length=140)
    posts: list[str] = Field(min_length=1, max_length=4)
    password: str = Field(min_length=1, max_length=128, repr=False)


@router.post("/create")
async def team_create_member(payload: CreateMemberIn, request: Request, claims=Depends(require_auth)):
    """新建普通成员：先建成停用的，实时回读逐栏核对，全对了再带回读到的修改时间启用（FINAL-PLAN 3.5（4））。

    为什么分两步：ERPNext 遇到重名会把用户名静默清空、挂了角色模板会改写角色；直接建成启用的，出错那一刻
    半成品账号已经能登录。核不对就留着停用，报出哪里不对，不发登录信息。"""
    if not settings.team_self_service_enabled:
        raise HTTPException(403, "本站团队成员由管理员在账本后台新建")
    email = payload.email.lower()
    if email and not _EMAIL_PATTERN.fullmatch(email):
        raise HTTPException(422, "邮箱格式不对")
    async with _admin_session(claims, request, write=True, phone=True) as erp:
        username = _check_username(payload.username.lower())
        site = str(settings.erpnext_site or "").strip()
        name = email or (f"{username}@{site}" if site else "")
        if not name:
            raise TeamRefused("本站没配站点地址，请填写员工邮箱", 422)
        profiles, roles = await _open_posts(erp, payload.posts)
        roles.difference_update({"Employee", "Employee Self Service"})
        if await _username_taken(erp, username) or await _username_taken(erp, name):
            raise TeamRefused("这个登录用户名或邮箱已经有人用了，请换一个")
        doc: dict[str, Any] = {
            "email": name, "first_name": payload.full_name, "username": username, "enabled": 0, "language": "zh",
            "send_welcome_email": 0, "new_password": payload.password,
            "role_profiles": profiles,
        }
        if ERPNEXT_VIEWER_ROLE in roles:
            doc["simultaneous_sessions"] = SCREEN_SESSIONS
        await erp.insert("User", doc)
        created = await _live_user(erp, name)
        problems = []
        if created.get("username") != username:
            problems.append("登录用户名没有存上（可能和别的账号重名）")
        if not _matches(created, profiles, roles):
            problems.append("岗位角色和所选的不一致")
        if "api_key" not in created or created.get("api_key"):
            problems.append("无法确认账号没有挂接口钥匙")
        if ERPNEXT_VIEWER_ROLE in roles and int(created.get("simultaneous_sessions") or 0) != SCREEN_SESSIONS:
            problems.append("电视号同时在线数没有设成 5")
        if int(created.get("enabled") or 0):
            problems.append("账号建好时已是启用状态")
        if problems:
            raise TeamRefused(f"账号「{name}」已建好但保持停用：{'；'.join(problems)}。请在账本后台核对")
        await erp.update("User", name, {"enabled": 1, "modified": created["modified"]})
        after = await _live_user(erp, name)
        if not int(after.get("enabled") or 0):
            raise TeamRefused(f"账号「{name}」已建好但没能启用，请刷新后点“启用”")
        allow_username = await erp.read_method_get("frappe.client.get_single_value", doctype="System Settings",
                                                   field="allow_login_using_user_name")
    return {"status": "created", "member": member_row(after, str(claims["erpnext_user"])),
            "login_name": username if int(allow_username or 0) else name}


class UpdateMemberIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=140)
    modified: str = Field(min_length=1, max_length=40)
    username: str | None = Field(default=None, max_length=31)
    posts: list[str] | None = Field(default=None, max_length=4)
    preview: bool = False
    expected_preview_hash: str = Field(default="", max_length=64)


@router.post("/update")
async def team_update_member(payload: UpdateMemberIn, request: Request, claims=Depends(require_auth)):
    """改登录名或换普通岗位。普通岗位和岗位包一致的账号、未挂包的普通老账号才能换岗；别的账号岗位只读。"""
    me = str(claims["erpnext_user"])
    if payload.preview and (payload.posts is None or payload.username is not None):
        raise HTTPException(422, "只能预览岗位变动")
    if payload.username is None and payload.posts is None:
        raise HTTPException(422, "没有要改的内容")
    async with _admin_session(claims, request, write=True) as erp:
        doc = await _editable_user(erp, payload.name, me, payload.modified)
        values: dict[str, Any] = {"modified": doc["modified"]}
        username = None
        if payload.username is not None:
            username = _check_username(payload.username.lower())
            if username != doc.get("username"):
                if await _username_taken(erp, username, exclude=payload.name):
                    raise TeamRefused("这个登录用户名已经有人用了，请换一个")
                values["username"] = username
        roles = None
        if payload.posts is not None:
            if not settings.team_self_service_enabled:
                raise TeamRefused("本站岗位由管理员在账本后台维护", 403)
            if not _member_posts(doc):
                raise TeamRefused("这个账号是自定义权限，请在账本后台维护岗位", 403)
            if not payload.preview and not payload.expected_preview_hash:
                raise TeamRefused("请先核对岗位权限再确认")
            profiles, roles = await _open_posts(erp, payload.posts, preview=payload.preview)
            if any(row.get("role_profile") == _ASK_PROFILE for row in doc.get("role_profiles") or []):
                profiles = [*profiles, {"role_profile": _ASK_PROFILE}]
                roles = roles | {_ASK_PROFILE}
            current = {r["role"] for r in doc.get("roles", [])}
            if "Employee" not in current:
                roles.difference_update({"Employee", "Employee Self Service"})
            proof = _proof(claims, [doc["name"], doc["modified"], profiles, sorted(current), sorted(roles)])
            if payload.preview:
                return {"removed": _role_changes(current - roles - {_ASK_PROFILE}), "added": _role_changes(roles - current - {_ASK_PROFILE}),
                        "preview_hash": proof, "legacy": not _profiles(doc)}
            if not hmac.compare_digest(payload.expected_preview_hash, proof):
                raise TeamRefused("岗位权限有变化，请重新预览")
            if not _matches(doc, profiles, roles):
                values["role_profiles"] = profiles
                if ERPNEXT_VIEWER_ROLE in roles | _roles_of(doc):
                    # 换成电视号要放开 5 台同时在线；从电视号换走回到上游默认 2。
                    values["simultaneous_sessions"] = SCREEN_SESSIONS if ERPNEXT_VIEWER_ROLE in roles else 2
        if len(values) == 1:
            return {"status": "unchanged", "member": member_row(doc, me)}
        await erp.update("User", payload.name, values)
        after = await _live_user(erp, payload.name)
        if username is not None and after.get("username") != username:
            raise TeamRefused("登录用户名没有改成，可能和别的账号重复，请刷新核对")
        if roles is not None and not _matches(after, profiles, roles):
            raise TeamRefused("岗位没有按所选改成，请刷新核对")
    return {"status": "updated", "member": member_row(after, me)}


class ToggleMemberIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=140)
    modified: str = Field(min_length=1, max_length=40)
    enabled: bool


@router.post("/toggle-enabled")
async def team_toggle_member(payload: ToggleMemberIn, request: Request, claims=Depends(require_auth)):
    """停用（离职、休假）或重新启用；停用后这个人下一次操作就被 ERPNext 拒。"""
    me = str(claims["erpnext_user"])
    async with _admin_session(claims, request, write=True) as erp:
        doc = await _editable_user(erp, payload.name, me, payload.modified)
        if bool(int(doc.get("enabled") or 0)) == payload.enabled:
            return {"status": "unchanged", "member": member_row(doc, me)}
        await erp.update("User", payload.name, {"enabled": int(payload.enabled), "modified": doc["modified"]})
        after = await _live_user(erp, payload.name)
        if bool(int(after.get("enabled") or 0)) != payload.enabled:
            raise TeamRefused("账号状态没有改成，请刷新核对")
    return {"status": "updated", "member": member_row(after, me)}


class ResetPasswordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=140)
    modified: str = Field(min_length=1, max_length=40)
    new_password: str = Field(min_length=1, max_length=128, repr=False)


@router.post("/reset-password")
async def team_reset_password(payload: ResetPasswordIn, request: Request, claims=Depends(require_auth)):
    """管理员给员工重置密码，并让这个员工在所有设备上退出。走原生整单保存（带修改时间核“是不是最新”）。"""
    me = str(claims["erpnext_user"])
    async with _admin_session(claims, request, write=True) as erp:
        doc = await _editable_user(erp, payload.name, me, payload.modified)
        await erp.update("User", payload.name, {"new_password": payload.new_password, "logout_all_sessions": 1,
                                                "modified": doc["modified"]})
        after = await _live_user(erp, payload.name)
        if str(after.get("modified") or "") == str(doc.get("modified") or ""):
            raise TeamRefused("系统没有回报改动，请刷新核对")
    return {"status": "updated", "member": member_row(after, me)}
