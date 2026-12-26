"""The control-room payload of the touchscreen: the assembly.

The platform owns the mechanism: card and metric construction, the
director's factual context, user-retained tracking, today's registration
counts, the activity snapshot read and the final payload. A deployment
registers one ``ControlRoomPolicy``: how to read its overview, which cards it
shows, and its own counts.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from typing import Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import read_snapshot

from backend.modules.platform.agent_attention.public import (
    allowed_read_modules,
    fold_anomaly_modules,
    full_read_modules,
    module_hosted_by,
    module_label,
    read_work_queue,
    require_dashboard_snapshot_row,
)
from backend.routers.auth import current_authenticated_actor, current_management_authorization
from backend.schemas.dashboard import (
    ControlRoomBeltRow,
    ControlRoomNow,
    ControlRoomPin,
    ControlRoomMetric,
    ControlRoomModule,
    ControlRoomModuleOrigin,
    DashboardControlRoom,
)

from .control_room_realtime import DocumentUpdates
from .erpnext_client import read_attention_board
from .company_activity_projection import LOCAL_ZONE, read_company_activity

CONTROL_ROOM_EVENT_LIMIT = 8
CONTROL_ROOM_ACTIVITY_SNAPSHOT_KEY = "control_room_activity"
# 分桶看公司动态每条的 registered_by：ai* 算 AI，human 算人工，system（旧账、导入、迁移）两边都不算。
AI_WORK_REGISTRATION_ACTIONS = {"submitted", "registered", "imported"}

@dataclass(frozen=True)
class ControlRoomPolicy:
    """One deployment's control room."""

    # async (db) -> the overview (anomaly_summary, today_flow, pending_messages,
    # pending_reviews, overview_generated_at, overview_stale and its own figures).
    read_overview: Callable[[AsyncSession], Awaitable[Any]]
    # (overview, anomaly_by_key) -> cards
    build_modules: Callable[[Any, Mapping[str, Mapping[str, Any]]], list[ControlRoomModule]]
    # The board title shown on the touchscreen.
    title: str = "控制室看板"
    # Page-level metric ids (definitions are registered in the module manifests).
    metric_ids: Mapping[str, str] = field(default_factory=dict)
    # Today's registrations per column: column -> unit, the module-name words
    # that put a registration in a column, and document types pinned to one.
    ai_work_columns: Mapping[str, str] = field(default_factory=dict)
    ai_work_column_keywords: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    ai_work_document_columns: Mapping[str, str] = field(default_factory=dict)
    # Local background publications consumed by this deployment.
    snapshot_keys: tuple[str, ...] = ()
    # async (db, *, today, lower, upper, ai_work): the deployment's own counts, added in place.
    extend_ai_work: Callable[..., Awaitable[None]] | None = None
    # (modules, ai_work): "today +N" on the cards.
    attach_today_deltas: Callable[[list[ControlRoomModule], Mapping[str, Any]], None] | None = None
    # async (db, context) -> the cached director summary shown on the board.
    read_director_summary: Callable[..., Awaitable[Any]] | None = None
    # Cards whose big number can be opened into its rows: card key -> the read
    # permission those rows need. A card left out cannot be opened (owner 12-09:
    # a pop-up repeating the card's own numbers is pointless).
    module_origin_permissions: Mapping[str, str] = field(default_factory=dict)
    # async (db, card key) -> the rows behind that card's big number, read
    # through the same reader that computed it.
    read_module_origin: Callable[[AsyncSession, str], Awaitable[ControlRoomModuleOrigin]] | None = None


def to_number(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def to_int(value: Any) -> int:
    return int(to_number(value))


def fmt_number(value: Any, digits: int = 0) -> str:
    number = to_number(value)
    return f"{number:,.{digits}f}" if digits else f"{int(round(number)):,}"


def fmt_money(value: Any) -> str:
    amount = to_number(value)
    if abs(amount) >= 10_000:
        return f"{amount / 10_000:,.1f}万"
    return fmt_number(amount)


def spec_summary(rows: Any, *, limit: int = 3, empty: str = "暂无明细") -> str:
    if not isinstance(rows, list):
        return empty
    parts = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        quantity = to_int(row.get("quantity"))
        if quantity <= 0:
            continue
        spec = str(row.get("spec") or "未标规格")
        parts.append(f"{spec} {fmt_number(quantity)}片")
        if len(parts) >= limit:
            break
    return " · ".join(parts) if parts else empty


def _status_from_anomaly(anomaly: Mapping[str, Any] | None) -> tuple[str, int, str]:
    if not anomaly:
        return "ok", 0, "ok"
    count = sum((anomaly.get("anomaly_type_counts") or {}).values())
    if count <= 0:
        return "ok", 0, "ok"
    severity = str(anomaly.get("highest_severity") or "warning")
    if severity == "critical":
        return "critical", count, severity
    return "warning", count, severity


def control_room_metric(label: str, value: Any, unit: str = "", tone: str = "neutral", *, metric_id: str = "", note: str = "") -> ControlRoomMetric:
    return ControlRoomMetric(label=label, value=str(value), unit=unit, tone=tone, metric_id=metric_id, note=note)


def control_room_module(
    *,
    anomaly_by_key: Mapping[str, Mapping[str, Any]],
    key: str,
    title: str,
    route: str,
    primary_label: str,
    primary_value: str,
    primary_unit: str = "",
    summary: str,
    metrics: list[ControlRoomMetric],
    facts: Mapping[str, Any] | None = None,
    metric_ids: Mapping[str, str] | None = None,
) -> ControlRoomModule:
    anomaly = anomaly_by_key.get(key)
    status, anomaly_count, severity = _status_from_anomaly(anomaly)
    return ControlRoomModule(
        key=key,
        title=title,
        route=route,
        primary_label=primary_label,
        primary_value=primary_value,
        primary_unit=primary_unit,
        status=status,
        anomaly_count=anomaly_count,
        current_anomaly_count=anomaly_count,
        severity=severity,
        summary=summary,
        display_summary=anomaly_display_summary(anomaly or {}),
        metrics=metrics,
        facts=dict(facts or {}),
        metric_ids=dict(metric_ids or {}),
    )


def spec_facts(rows: Any, *, limit: int = 6) -> list[dict[str, Any]]:
    """规格→数量的小汇总，给大屏画占比条；超出显示上限的规格归入其他。"""
    if not isinstance(rows, list) or limit <= 0:
        return []
    valid: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        quantity = to_int(row.get("quantity"))
        if quantity <= 0:
            continue
        valid.append({"spec": str(row.get("spec") or "未标规格"), "quantity": quantity})
    if len(valid) <= limit:
        return valid
    tail_sum = sum(item["quantity"] for item in valid[limit - 1 :])
    return [*valid[: limit - 1], {"spec": "其他", "quantity": tail_sum}]


def _anomaly_modules(summary: Any) -> dict[str, Mapping[str, Any]]:
    if not isinstance(summary, Mapping):
        return {}
    rows = summary.get("modules")
    if not isinstance(rows, list):
        return {}
    modules = {
        str(row.get("key")): row
        for row in rows
        if isinstance(row, Mapping) and row.get("key")
    }
    for key, counts in (summary.get("display_type_counts") or {}).items():
        modules[key] = {**modules.get(key, {}), **counts}
    return modules


def _anomaly_type_label(type_key: Any) -> str:
    from backend.modules.platform.agent_attention.public import anomaly_type_label_zh

    return anomaly_type_label_zh(type_key, default="事项")


def type_rollup_text(type_counts: Mapping[str, Any], *, limit: int = 2, unit: str = "条") -> str:
    rows = sorted(type_counts.items(), key=lambda item: (-to_int(item[1]), _anomaly_type_label(item[0])))
    parts = [
        f"{_anomaly_type_label(key)}{fmt_number(count)}{unit}"
        for key, count in rows[:limit]
        if to_int(count) > 0
    ]
    return "、".join(parts)


def top_anomaly_type(type_counts: Mapping[str, Any]) -> str:
    rows = sorted(type_counts.items(), key=lambda item: (-to_int(item[1]), str(item[0])))
    return str(rows[0][0]) if rows else ""


def _compact_text(text: Any, *, limit: int = 96) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return f"{value[:limit - 1]}…"


def anomaly_display_summary(anomaly: Mapping[str, Any]) -> str:
    parts = []
    for field, label, unit in (("anomaly_type_counts", "异常", "条"), ("attention_type_counts", "关注", "件")):
        counts = anomaly.get(field) or {}
        count = sum(counts.values())
        if count:
            types = (_anomaly_type_label(top_anomaly_type(counts)) if len(counts) == 1
                     else type_rollup_text(counts, unit=unit))
            parts.append(f"{label} {fmt_number(count)} {unit}：{_compact_text(types, limit=30)}")
    return "；".join(parts)


def _director_metric_context(metric: ControlRoomMetric) -> dict[str, str]:
    return {"label": metric.label, "value": metric.value, "unit": metric.unit}


def _director_module_context(module: ControlRoomModule) -> dict[str, Any]:
    return {
        "key": module.key,
        "title": module.title,
        "route": module.route,
        "status": module.status,
        "anomaly_count": module.current_anomaly_count,
        "formal_anomaly_count": module.anomaly_count,
        "retained_tracking_count": module.retained_attention_count,
        "primary": f"{module.primary_label} {module.primary_value}{module.primary_unit}",
        "summary": module.summary,
        "display_summary": module.display_summary,
        "metrics": [_director_metric_context(metric) for metric in module.metrics[:3]],
    }


def _business_date(overview: Any) -> str:
    today_flow = overview.today_flow if isinstance(overview.today_flow, Mapping) else {}
    return str(today_flow.get("business_date") or datetime.now().date().isoformat())


def _control_room_activity(activity: dict[str, Any]) -> dict[str, Any]:
    """Keep the ticker and counts while the message view owns expanded detail."""
    fields = (
        "activity_ref", "module", "action", "effect_kind", "business_date", "recorded_at",
        "recorded_date", "is_late_entry", "source_ref", "title", "document_type", "registered_by", "view_target",
        "tag_label", "belt_amount", "screen_text",
    )
    items = [
        {**{key: row[key] for key in fields if key in row},
         "business_summary": str(row.get("business_summary") or "")[:400]}
        for row in activity["items"][:CONTROL_ROOM_EVENT_LIMIT]
    ]
    result = {**activity, "items": items}
    if "late_entries" in result:
        result["late_entries"] = {key: value for key, value in result["late_entries"].items() if key != "items"}
    return result


def _apply_user_retained_attention(modules: list[ControlRoomModule], queue: Mapping[str, Any]) -> None:
    """Project the unified queue's one row per numbered ToDo onto the cards."""

    retained = Counter(item["owner_module_id"] for item in queue["items"] if item["category"] == "retained_attention")
    for module in modules:
        module.retained_attention_count = sum(retained[key] for key in {module.key, *module_hosted_by(module.key)})


def _build_cards(
    policy: ControlRoomPolicy, overview: Any, queue: Mapping[str, Any],
) -> tuple[list[ControlRoomModule], str]:
    """Use the same formal counts and watch tier for cards and director inputs."""
    modules = policy.build_modules(overview, fold_anomaly_modules(_anomaly_modules(overview.anomaly_summary)))
    _apply_user_retained_attention(modules, queue)
    status = "critical" if any(module.status == "critical" for module in modules) else (
        "warning" if any(module.status == "warning" for module in modules) else "ok"
    )
    return modules, status


def _build_director_context(
    *, business_date: str, status: str, modules: list[ControlRoomModule], company_activity: dict[str, Any],
) -> dict[str, Any]:
    return {
        "business_date": business_date,
        "control_room_status": status,
        "company_activity": company_activity,
        "modules": [_director_module_context(module) for module in modules[:10]],
    }


async def build_director_brief_context(db: AsyncSession, policy: ControlRoomPolicy) -> dict[str, Any]:
    """Build the bounded factual input used by the director-agent brief."""
    overview = await policy.read_overview(db)
    company_activity = _control_room_activity(
        await read_company_activity(db, limit=CONTROL_ROOM_EVENT_LIMIT, date_basis="business_date"))
    modules, status = _build_cards(
        policy, overview, await read_work_queue(db, category="retained_attention", include_operational=False))
    return _build_director_context(
        business_date=_business_date(overview), status=status, modules=modules, company_activity=company_activity)


def _ai_work_column(policy: ControlRoomPolicy, module: str) -> str | None:
    name = module.lower()
    return next(
        (key for key, words in policy.ai_work_column_keywords.items() if any(word in name for word in words)),
        None,
    )


async def _build_ai_work(
    db: AsyncSession, policy: ControlRoomPolicy, *, scope_modules: frozenset[str] | None = None,
) -> dict[str, Any]:
    """今天 AI 自己干了多少：读了几条消息、自动登记几条、每栏 AI 与人工各几条。

    只是大屏上的计数，读不出来就返回空（大屏显示“?”），不能因此拖垮整块看板。
    """
    try:
        return await _count_ai_work(db, policy, scope_modules=scope_modules)
    except Exception:  # noqa: BLE001
        return {}


async def _count_ai_work(
    db: AsyncSession, policy: ControlRoomPolicy, *, scope_modules: frozenset[str] | None = None,
) -> dict[str, Any]:
    today = datetime.now(LOCAL_ZONE).date()
    lower = datetime.combine(today, time.min, tzinfo=LOCAL_ZONE).astimezone(timezone.utc).replace(tzinfo=None)
    upper = lower + timedelta(days=1)
    from backend.modules.platform.source_ingress.public import message_store

    # 今天收进来的群消息条数（按收进 ERPNext 往来记录的时刻；采集时刻按消息口口径给世界时，即本地零点换成的 lower）。
    wechat = await message_store.count_messages(collected_since=lower)
    # 工作量数的是“今天登记了多少”（含补记以前的），按登记日读；今日动态本身按发生日。
    activity = await read_company_activity(db, start_date=today, end_date=today, limit=200, scope_modules=scope_modules,
                                           date_basis="recorded_at")
    modules = {key: {"ai": 0, "manual": 0, "unit": unit} for key, unit in policy.ai_work_columns.items()}
    counts = {"ai": 0, "manual": 0}
    for item in activity.get("items") or []:
        if item.get("action") not in AI_WORK_REGISTRATION_ACTIONS:
            continue
        registered_by = str(item.get("registered_by") or "")
        bucket = "ai" if registered_by.startswith("ai") else "manual" if registered_by == "human" else None
        if bucket is None:
            continue
        counts[bucket] += 1
        module_key = policy.ai_work_document_columns.get(str(item.get("document_type") or "")) or _ai_work_column(
            policy, str(item.get("module") or ""))
        if module_key:
            modules[module_key][bucket] += 1
    ai_work = {
        "date": today.isoformat(),
        "messages_read": int(wechat or 0),
        "auto_registered": counts["ai"],
        "manual_registered": counts["manual"],
        "modules": modules,
        "truncated": bool(activity.get("truncated")),
    }
    if policy.extend_ai_work is not None:
        await policy.extend_ai_work(db, today=today, lower=lower, upper=upper, ai_work=ai_work)
    return ai_work


async def _read_activity_days(db: AsyncSession, *, scope_modules: frozenset[str] | None = None):
    today = datetime.now(LOCAL_ZONE).date()
    primary = _control_room_activity(await read_company_activity(db, start_date=today, end_date=today,
        limit=CONTROL_ROOM_EVENT_LIMIT, scope_modules=scope_modules, date_basis="business_date"))
    if len(primary["items"]) >= 4:
        return primary, None
    yesterday = today - timedelta(days=1)
    previous = _control_room_activity(await read_company_activity(db, start_date=yesterday, end_date=yesterday,
        limit=CONTROL_ROOM_EVENT_LIMIT, scope_modules=scope_modules, date_basis="business_date"))
    return primary, previous


async def compute_control_room_activity(db: AsyncSession, policy: ControlRoomPolicy) -> dict[str, Any]:
    """后台快照同时提供显示日及补位用的昨日，浏览器不再直读业务单据。"""
    scope = full_read_modules()
    activity, previous = await _read_activity_days(db, scope_modules=scope)
    return {"company_activity": activity, "previous_activity": previous,
            "ai_work": await _build_ai_work(db, policy, scope_modules=scope)}


async def _read_control_room_activity(db: AsyncSession, policy: ControlRoomPolicy):
    if allowed_read_modules() == full_read_modules():
        row = await require_dashboard_snapshot_row(db, CONTROL_ROOM_ACTIVITY_SNAPSHOT_KEY, label="今日动态")
        payload = json.loads(row.payload_json)
        today = datetime.now(LOCAL_ZONE).date().isoformat()
        if payload["company_activity"]["scope"]["start_date"] != today:
            from backend.kernel.runtime.public import SnapshotPreparing

            raise SnapshotPreparing("今日动态")
        return _control_room_activity(payload["company_activity"]), payload.get("previous_activity"), payload["ai_work"]
    activity, previous = await _read_activity_days(db)
    return activity, previous, await _build_ai_work(db, policy)


_TECHNICAL_SOURCE = ("wechat-technical:", "mail-technical:")


def _control_room_pins(board, queue) -> tuple[list[ControlRoomPin], bool]:
    """大屏“需要你看”：读工作台同一张报表 Attention Board，“要你处理”栏出黄点、“异常”栏出红点、值班台停住的置顶。

    为什么：原来按后台工作队列另算一套分栏，和工作台分法不一样（12-19 体检 P1-11，所有者 12-01“三处统一读原生待办
    同一口径”）。读单故障不在账本里，报表不管（工作台也是照旧叠后台工作队列这一路），这里同样从工作队列补上。"""
    paused_pins: list[ControlRoomPin] = []
    pins: list[ControlRoomPin] = []
    # 报表按账本权限给行，这里再按当前账号能看的业务模块筛（和原来工作队列同一范围）：只看某几个模块的账号不亮别的模块的点。
    allowed = allowed_read_modules()
    full = allowed is None or allowed == full_read_modules()

    def visible(module):
        if full:
            return True
        return module in allowed or any(item.rsplit(".", 1)[-1] == module for item in allowed)

    def add(key, tab, module, label, paused):
        (paused_pins if paused else pins).append(ControlRoomPin(
            key=sha256(str(key).encode()).hexdigest()[:20], tone="red" if tab == "anomaly" else "amber",
            text=f"{module} · {label}", route=f"/messages/attention?tab={tab}", pinned=paused))

    for row in (board or {}).get("items") or []:
        tab = row.get("tab")
        if tab not in ("todo", "anomaly") or row.get("technical") or not visible(str(row.get("module") or "")):
            continue
        work = row.get("work") or {}
        paused = work.get("state") == "paused"
        label = ("值班台停滞" if paused else "待确认" if tab == "todo"
                 else work.get("handoff_label") or ("交开发处理" if work.get("state") == "dev" else "业务异常"))
        module = "其他" if row.get("module") in (None, "", "__other__") else module_label(str(row["module"]))
        add(row["key"], "anomaly" if paused else tab, module, label, paused)
    for row in queue["items"]:
        if row.get("category") != "business_anomaly" or not str(row.get("source_ref") or "").startswith(_TECHNICAL_SOURCE):
            continue
        paused = (row.get("duty_handoff") or {}).get("state") == "paused"
        label = "值班台停滞" if paused else (row.get("duty_handoff") or {}).get("label") or "读单出错"
        add(row["item_key"], "anomaly", module_label(row["owner_module_id"]), label, paused)
    return paused_pins + pins, board is None or queue.get("total") is None


def _control_room_now(activity, previous, queue, board, *, dashboard_only=False) -> ControlRoomNow:
    """Only display labels, a financial total, and view routes cross the screen boundary."""
    pins, pins_unknown = _control_room_pins(board, queue)
    belt: list[ControlRoomBeltRow] = []
    for data, day_label in [(activity, ""), (previous, "昨天")]:
        if not data:
            continue
        for row in data["items"]:
            key = sha256(str(row["activity_ref"]).encode()).hexdigest()[:20]
            date = row.get("business_date") or data["scope"]["start_date"]
            at = datetime.fromisoformat(row["recorded_at"]).astimezone(LOCAL_ZONE)
            # Prefer the registered document name. Never copy free-form business summaries or remarks.
            kind = str(row.get("document_type") or "")
            title = row.get("screen_text") or _SCREEN_EVENT_LABELS.get(kind) or module_label(row["module"])
            change = {"amended": "更正", "cancelled": "作废"}.get(row.get("action"))
            if change:
                title += f" · {change}"
            belt.append(ControlRoomBeltRow(key=key, time=day_label or at.strftime("%H:%M"),
                text=title, amount=None if dashboard_only else row.get("belt_amount"), route=f"/messages?business_date={date}"))
    return ControlRoomNow(belt=belt[:CONTROL_ROOM_EVENT_LIMIT], pins=pins,
        belt_unknown=activity.get("total") is None,
        pins_unknown=pins_unknown)


_SCREEN_EVENT_LABELS = {
    "sales_payment": "收款", "sales_return_inbound": "销售退货", "sales_batch": "销售发货",
    "procurement_batch": "采购到货", "Stock Reconciliation": "库存盘点",
}

# 控制室（大屏）按统一口径（所有者 12-05 同意大屏可晚一两分钟）：先给最近算好的一份，ERPNext 有变动、有人看且离上次算
# 超过半分钟就后台补一次。原来任一待办、评论变动即作废，读单几秒写一次，算一份约 22 秒又存不下（#3542）。
# 换日即现算。重启后也先给存着的上一份（#3693），所以键里只放跨进程不变的值。

_UPDATES = DocumentUpdates()


def erpnext_change_marker(*kinds):
    """ERPNext 待办、评论、沟通、主要单据的变动标记（跟官方 Socket.IO 通知，120 秒对账一次）；还没连上回 None。
    给先给最近一份的读口（kernel read_snapshot）判断要不要后台补算。给了单据类型就只跟这几类。"""

    _UPDATES.start()
    return _UPDATES.version(kinds)


async def get_control_room(db: AsyncSession, policy: ControlRoomPolicy) -> DashboardControlRoom:
    from backend.config import settings
    from backend.kernel.runtime.public import current_acting_agent, read_request_scope, shared_cache_revision
    from backend.routers.auth import current_management_permissions
    from .erpnext_client import ErpClient

    actor = current_authenticated_actor()
    if (not actor or getattr(db, "bind", None) is not None or not policy.snapshot_keys
            or allowed_read_modules() != full_read_modules()):
        return await _build_control_room(db, policy)

    auth = current_management_authorization("dashboard.read")
    erp = ErpClient.from_settings()
    # 后台快照（总览、今日动态、总监简报）换新版只算“有变动”，放进变动标记，不放进缓存键：放进键时每换一版
    # （白天约一两分钟一次）下一次读就找不到旧的、当场现算 5～10 秒（12-06 回读 control-room p95 5.5 秒、
    # 超 5 秒 87 次，#3693）。放进标记后照统一口径先给上一份、后台补算。日期仍在键里：翻日第一读按新的一天现算。
    # 认看板用标题和快照键，不用 id(policy)：id 每个进程不同，重启后就找不到存着的那份。
    key = (erp.site_identity, settings.erpnext_company, policy.title, policy.snapshot_keys, actor, current_acting_agent(),
           auth["dashboard_only"], current_management_permissions(), datetime.now(LOCAL_ZONE).date())
    erp_marker = erpnext_change_marker()
    marker = None if erp_marker is None else (erp_marker, *(shared_cache_revision(k) for k in policy.snapshot_keys))

    async def compute(session):
        async with read_request_scope(follow_external=True):
            return await _build_control_room(session, policy)

    return await read_snapshot("dashboard.control_room", key, compute, value_type=DashboardControlRoom, marker=marker)


async def _build_control_room(db: AsyncSession, policy: ControlRoomPolicy) -> DashboardControlRoom:
    """Build the shared lightweight control-room payload."""
    overview = await policy.read_overview(db)
    business_date = _business_date(overview)
    company_activity, previous_activity, ai_work = await _read_control_room_activity(db, policy)
    queue = await read_work_queue(db)
    board = await read_attention_board()
    modules, status = _build_cards(policy, overview, queue)
    if policy.attach_today_deltas is not None:
        policy.attach_today_deltas(modules, ai_work)
    if policy.read_module_origin is not None:
        for module in modules:
            module.origin_permission = policy.module_origin_permissions.get(module.key, "")
    director_context = _build_director_context(
        business_date=business_date, status=status, modules=modules, company_activity=company_activity)
    director = (
        {"director_summary": await policy.read_director_summary(db, context=director_context)}
        if policy.read_director_summary is not None else {}
    )

    dashboard_only = bool(current_authenticated_actor()
                          and current_management_authorization("dashboard.read")["dashboard_only"])
    return DashboardControlRoom(
        generated_at=datetime.now(timezone.utc).isoformat(),
        business_date=business_date,
        overview_generated_at=overview.overview_generated_at,
        overview_stale=bool(overview.overview_stale),
        title=policy.title,
        status=status,
        modules=modules,
        now=_control_room_now(company_activity, previous_activity, queue, board, dashboard_only=dashboard_only),
        ai_work=ai_work,
        **director,
        metric_ids=dict(policy.metric_ids),
    )


async def get_control_room_module_origin(db: AsyncSession, policy: ControlRoomPolicy, key: str) -> ControlRoomModuleOrigin:
    """The rows behind one card's big number, read when the card is opened."""
    from fastapi import HTTPException

    permission = policy.module_origin_permissions.get(key)
    if not permission or policy.read_module_origin is None:
        raise HTTPException(status_code=404, detail="这一栏没有明细")
    # The screen-only account keeps aggregates; rows carry document and object references.
    if current_management_authorization(permission)["dashboard_only"]:
        raise HTTPException(status_code=403, detail="这个账号只看大屏汇总")
    return await policy.read_module_origin(db, key)
