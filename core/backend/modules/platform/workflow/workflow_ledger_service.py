"""流程账本：记在 ERPNext 扩展包的单据“BizHub Workflow Run”（流程任务）上（消息块读单线第二轮）。

一次执行一张单；流程定义不单独存表，开单时原样记进单上的“流程定义”JSON 栏。现在只有审核说明补写在用。
- 执行号 ``id``＝单号（自增数字）；``db`` 参数留着不用。
- 时刻：对外仍是世界时、不带时区；单上存站点时间（北京时间）。
- 改单一律先读整张单、在这份上改、再原样保存（``frappe.client.save``）：ERPNext 拿单上的修改时间和库里比，
  对不上就拒，等于原来的“比对原状态再写”。

ERPNext 客户端从运维模块登记的组合能力取（运维模块依赖本模块，不能反过来直接引用），
做法和值班台待办同一处（``platform.message_operations.duty_todo_store``）。
"""

from __future__ import annotations

import json
import math
import weakref
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from backend.config import settings
from backend.timeutils import utc_now

# Stale-run sweep: a running record whose executor vanished is closed as
# "abandoned" only after a grace window, so a slow-but-alive executor and a
# normally queued run are never touched.
STALE_LEASE_GRACE_MIN_SECONDS = 600.0
STALE_READONLY_GRACE_SECONDS = 600.0
STALE_RUN_DEFAULT_TIMEOUT_SECONDS = 1800.0
STALE_RUN_SWEEP_BATCH_LIMIT = 200
# 排队超过这么久、期间无人认领或改动的记录：执行方早已退回且业务多已由其他途径收尾。
STALE_QUEUED_IDLE_SECONDS = 24 * 3600.0

DOCTYPE = "BizHub Workflow Run"
_LIST_FIELDS = ["name", "workflow_id", "status", "environment", "actor_kind", "actor_ref", "trigger_ref", "dedupe_key",
                "commit_short", "input_summary_json", "output_summary_json", "error_category", "error_detail",
                "backup_refs_json", "started_at", "finished_at", "creation", "modified"]


class WorkflowLedgerUnavailable(RuntimeError):
    """ERPNext 流程任务读写不通：这一次不记、不领，下次再来（不许退回老库）。"""


class WorkflowRunConflict(RuntimeError):
    """比对再写没对上：别人先改了这张流程任务。"""


class _SaveConflict(Exception):
    """保存时单上的修改时间和库里对不上：别人先改了这张单。"""


# ----------------------------------------------------------------- 返回对象（属性名和老模型一样）


@dataclass(eq=False)
class WorkflowDefinitionRecord:
    workflow_id: str
    module: str = ""
    title: str = ""
    owner: str = ""
    runner_kind: str = "manual"
    data_change_kind: str = "read_only"
    can_write_live: bool = False

    def to_json(self) -> str:
        return json.dumps(self.__dict__, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(eq=False)
class WorkflowRunRecord:
    id: int
    workflow_id: str = ""
    status: str = "queued"
    environment: str = "local"
    actor_kind: str = "manual"
    actor_ref: str = ""
    trigger_ref: str = ""
    dedupe_key: str | None = None
    commit_short: str | None = None
    input_summary_json: str = "{}"
    output_summary_json: str = "{}"
    error_category: str | None = None
    error_detail: str | None = None
    backup_refs_json: str = "[]"
    definition_json: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    modified: str = ""
    # 整张单（读的是整张单时才有）：改单时在这份上改、带着它的修改时间保存。
    doc: dict[str, Any] | None = field(default=None, repr=False)


# 本进程里同一个执行号只给一个对象（同老库会话的身份表）：收尾后调用方手里那个对象跟着变。
_LIVE_RUNS: "weakref.WeakValueDictionary[int, WorkflowRunRecord]" = weakref.WeakValueDictionary()
# 流程定义不单独存表：本进程登记过的定义，开单时原样记到单上。
_DEFINITIONS: dict[str, WorkflowDefinitionRecord] = {}


# ----------------------------------------------------------------- 时刻、JSON


def _json_dumps(value: Any, *, empty: Any) -> str:
    payload = empty if value is None else value
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_loads(text: str | None, *, empty: Any) -> Any:
    if not text:
        return empty
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return empty


def _site_zone() -> ZoneInfo:
    return ZoneInfo(settings.business_timezone)


def _site(value: datetime | None) -> str | None:
    """世界时（不带时区当世界时）→ 单上存的站点时间。"""
    if value is None:
        return None
    instant = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return instant.astimezone(_site_zone()).replace(tzinfo=None).isoformat(sep=" ")


def _utc(value: Any) -> datetime | None:
    """单上的站点时间 → 世界时、不带时区。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        instant = value
    else:
        try:
            instant = datetime.fromisoformat(str(value).strip().replace(" ", "T"))
        except ValueError:
            return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=_site_zone())
    return instant.astimezone(timezone.utc).replace(tzinfo=None)


# ----------------------------------------------------------------- 连 ERPNext


def _operations(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _ledger_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


@asynccontextmanager
async def _erp():
    from backend.kernel.runtime.public import acting_agent

    try:
        # 流程任务账是平台自己的账：钥匙取平台写账账号，不跟着调用方的助手走（总监是只读账号，写不进）。
        with acting_agent(None):
            erp = _operations("ErpClient").for_platform_records()
    except _ledger_errors() as exc:
        raise WorkflowLedgerUnavailable(f"ERPNext 流程任务连不上：{exc}") from exc
    try:
        yield erp
    finally:
        await erp.close()


async def _get_doc(run_id: Any) -> dict[str, Any] | None:
    """整张单（带步骤、产物），直读账本；没有这张单返回 None。"""
    try:
        number = int(run_id)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    ledger_error = _operations("LedgerError")
    async with _erp() as erp:
        try:
            return await erp.get(DOCTYPE, str(number), live=True)
        except ledger_error as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务 {number} 读不到：{exc}") from exc
        except _ledger_errors() as exc:
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务 {number} 读不到：{exc}") from exc


async def _insert_doc(doc: Mapping[str, Any]) -> dict[str, Any]:
    """建一张单并整张读回（拿到单号、子表行号和修改时间）。"""
    async with _erp() as erp:
        try:
            row = await erp.insert(DOCTYPE, {key: value for key, value in doc.items() if value is not None})
        except _ledger_errors() as exc:
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务写不进去：{exc}") from exc
    fresh = await _get_doc(row.get("name"))
    if fresh is None:
        raise WorkflowLedgerUnavailable("ERPNext 流程任务建了但读不回")
    return fresh


async def _save(doc: Mapping[str, Any]) -> dict[str, Any]:
    """整张单原样保存（带着读出时的修改时间）；对不上抛 ``_SaveConflict``。返回存好的整张单。"""
    try:
        async with _erp() as erp:
            saved = await erp.call("frappe.client.save", doc=dict(doc))
    except _ledger_errors() as exc:
        # 保存被拒：库里那张的修改时间已经变了就是别人先改了；没变就是别的毛病，照实报不可用。
        current = await _get_doc(doc.get("name"))
        if current is None or str(current.get("modified") or "") != str(doc.get("modified") or ""):
            raise _SaveConflict(str(exc)) from exc
        raise WorkflowLedgerUnavailable(f"ERPNext 流程任务 {doc.get('name')} 存不进去：{exc}") from exc
    if not isinstance(saved, dict) or not saved.get("name"):
        fresh = await _get_doc(doc.get("name"))
        if fresh is None:
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务 {doc.get('name')} 存了但读不回")
        return fresh
    return saved


async def _list(filters: list, *, fields: list[str] | None = None, order_by: str = "name desc",
                limit: int | None = None) -> list[dict[str, Any]]:
    async with _erp() as erp:
        try:
            if limit:
                rows = await erp.read_method("frappe.client.get_list", doctype=DOCTYPE, fields=fields or _LIST_FIELDS,
                                             filters=filters, order_by=order_by, limit_page_length=int(limit))
                if not isinstance(rows, list):
                    raise _operations("LedgerUnavailable")("账本返回不完整：流程任务列表")
                return rows
            return await erp.list(DOCTYPE, fields=fields or _LIST_FIELDS, filters=filters, order_by=order_by, live=True)
        except _ledger_errors() as exc:
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务读不到：{exc}") from exc


# ----------------------------------------------------------------- 单 ↔ 返回对象


def _text(value: Any, default: str = "") -> str:
    return default if value is None else str(value)


def _run(doc: Mapping[str, Any], *, full: bool = False) -> WorkflowRunRecord:
    """``full``：读的是整张单（带子表），返回对象带上整张单，改单时在它上面改。"""
    run_id = int(doc["name"])
    values: dict[str, Any] = dict(
        workflow_id=_text(doc.get("workflow_id")), status=_text(doc.get("status"), "queued"),
        environment=_text(doc.get("environment"), "local"), actor_kind=_text(doc.get("actor_kind"), "manual"),
        actor_ref=_text(doc.get("actor_ref")), trigger_ref=_text(doc.get("trigger_ref")),
        dedupe_key=doc.get("dedupe_key") or None, commit_short=doc.get("commit_short") or None,
        input_summary_json=_text(doc.get("input_summary_json"), "{}") or "{}",
        output_summary_json=_text(doc.get("output_summary_json"), "{}") or "{}",
        error_category=doc.get("error_category") or None, error_detail=doc.get("error_detail") or None,
        backup_refs_json=_text(doc.get("backup_refs_json"), "[]") or "[]",
        started_at=_utc(doc.get("started_at")), finished_at=_utc(doc.get("finished_at")),
        created_at=_utc(doc.get("creation")), updated_at=_utc(doc.get("modified")),
        modified=_text(doc.get("modified")),
    )
    if "definition_json" in doc:
        values["definition_json"] = _text(doc.get("definition_json"))
    if full:
        values["doc"] = dict(doc)
    run = _LIVE_RUNS.get(run_id)
    if run is None:
        run = WorkflowRunRecord(id=run_id, **values)
        _LIVE_RUNS[run_id] = run
    else:
        for key, value in values.items():
            setattr(run, key, value)
    return run


async def get_workflow_run(run_id: Any) -> WorkflowRunRecord | None:
    """整张流程任务（带步骤、产物），直读账本；没有就是 None。"""
    doc = await _get_doc(run_id)
    return _run(doc, full=True) if doc is not None else None


async def save_workflow_run_doc(doc: Mapping[str, Any]) -> WorkflowRunRecord:
    """比对再写：带着读出时修改时间的整张单保存；被别人抢先改了抛 ``WorkflowRunConflict``。"""
    try:
        return _run(await _save(doc), full=True)
    except _SaveConflict as exc:
        raise WorkflowRunConflict(str(exc)) from exc


async def list_workflow_runs(
    db: Any = None,
    *,
    workflow_id: str | None = None,
    actor_ref: str | None = None,
    environment: str | None = None,
    statuses: Iterable[str] | None = None,
    trigger_refs: Iterable[str] | None = None,
    dedupe_key: str | None = None,
    order_by: str = "name desc",
    limit: int | None = None,
) -> list[WorkflowRunRecord]:
    """按流程、发起方、环境、状态、触发（一组原值）、防重键查流程任务（不带步骤、产物）。
    ``order_by`` 用单上的栏名（执行号＝``name``、改动时刻＝``modified``）。"""
    filters: list = []
    if workflow_id is not None:
        filters.append(["workflow_id", "=", workflow_id])
    if actor_ref is not None:
        filters.append(["actor_ref", "=", actor_ref])
    if environment is not None:
        filters.append(["environment", "=", environment])
    if statuses is not None:
        wanted = sorted({str(status) for status in statuses if status})
        if not wanted:
            return []
        filters.append(["status", "in", wanted])
    refs: set[str] | None = None
    if trigger_refs is not None:
        refs = {str(ref) for ref in trigger_refs}
        if not refs:
            return []
        filters.append(["trigger_ref", "in", sorted(refs)])
    if dedupe_key is not None:
        filters.append(["dedupe_key", "=", dedupe_key])
    rows = await _list(filters, order_by=order_by, limit=limit)
    runs = [_run(row) for row in rows]
    # 文字匹配里大小写、全半角可能放宽：按原值再精确核一遍。
    if refs is not None:
        runs = [run for run in runs if run.trigger_ref in refs]
    return runs


# ----------------------------------------------------------------- 登记和开单


async def ensure_workflow_definition(db: Any, **definition: Any) -> WorkflowDefinitionRecord:
    """登记流程定义（本进程里），开单时原样记进那张单的“流程定义”栏；不再单独存表。"""
    record = WorkflowDefinitionRecord(**definition)
    _DEFINITIONS[record.workflow_id] = record
    return record


def workflow_definition(workflow_id: str) -> WorkflowDefinitionRecord | None:
    return _DEFINITIONS.get(str(workflow_id or "").strip())


def _run_doc(
    *,
    workflow_id: str,
    environment: str,
    actor_kind: str,
    actor_ref: str,
    trigger_ref: str,
    commit_short: str | None,
    input_summary: Mapping[str, Any] | None,
    backup_refs: Sequence[str] | None,
    status: str,
    started_at: datetime | None,
) -> dict[str, Any]:
    definition = _DEFINITIONS.get(workflow_id)
    if definition is None:
        raise ValueError(f"unknown workflow_id: {workflow_id}")
    return {
        "doctype": DOCTYPE,
        "workflow_id": workflow_id,
        "status": status,
        "environment": str(environment or "local"),
        "actor_kind": str(actor_kind or "manual"),
        "actor_ref": str(actor_ref or ""),
        "trigger_ref": str(trigger_ref or ""),
        "commit_short": commit_short,
        "input_summary_json": _json_dumps(dict(input_summary or {}), empty={}),
        "output_summary_json": "{}",
        "backup_refs_json": _json_dumps(list(backup_refs or []), empty=[]),
        "definition_json": definition.to_json(),
        "started_at": _site(started_at or utc_now()),
    }


async def insert_workflow_run(doc: Mapping[str, Any]) -> WorkflowRunRecord:
    return _run(await _insert_doc(doc), full=True)


def _task_lease_state(run: WorkflowRunRecord) -> dict[str, Any] | None:
    """Return the fenced task lease this run carries, or None for plain runs."""
    try:
        state = json.loads(run.output_summary_json or "")["task"]
        valid = (
            isinstance(state, dict) and state.get("version") == 1
            and isinstance(state.get("token"), str) and bool(state["token"])
            and math.isfinite(float(state["lease_until"]))
        )
    except (ValueError, TypeError, KeyError):
        return None
    return state if valid else None


def _stale_run_reason(run: WorkflowRunRecord, now: datetime) -> str | None:
    """Explain why this running record is dead, or None while it may still be alive.

    Leased tasks (task store runs) are judged by their expired lease plus a
    grace of twice the lease duration (at least 10 minutes). Lease-less
    workflow records are judged by started_at plus their declared
    timeout_seconds (default 30 minutes) plus a 10-minute grace. Queued runs
    are normal queueing until they sit untouched for 24 hours; then nobody
    will claim them again (the executor released them and moved on).
    """
    if run.status == "queued":
        idle_since = run.updated_at or run.started_at
        if idle_since is None or now <= idle_since + timedelta(seconds=STALE_QUEUED_IDLE_SECONDS):
            return None
        return (
            f"排队超过 {int(STALE_QUEUED_IDLE_SECONDS // 3600)} 小时无人认领（最后变动于 {idle_since.isoformat()}），"
            "由周期兜底改判为已中断；同一请求再来仍可重新认领。"
        )
    state = _task_lease_state(run)
    if state is not None:
        lease_until = datetime.fromtimestamp(float(state["lease_until"]), tz=timezone.utc).replace(tzinfo=None)
        try:
            lease_seconds = float(state.get("lease_seconds") or 0)
        except (TypeError, ValueError):
            lease_seconds = 0.0
        grace = timedelta(seconds=max(2.0 * lease_seconds, STALE_LEASE_GRACE_MIN_SECONDS))
        if now <= lease_until + grace:
            return None
        return (
            f"执行租约过期未收尾：租约到期于 {lease_until.isoformat()}，"
            f"已超过宽限 {int(grace.total_seconds())} 秒仍无人续期或写终态，由周期兜底改判为已中断。"
        )
    input_summary = _json_loads(run.input_summary_json, empty={})
    timeout_seconds = STALE_RUN_DEFAULT_TIMEOUT_SECONDS
    if isinstance(input_summary, dict):
        try:
            candidate = float(input_summary["timeout_seconds"])
        except (KeyError, TypeError, ValueError):
            candidate = 0.0
        if math.isfinite(candidate) and candidate > 0:
            timeout_seconds = candidate
    if run.started_at is None:
        return None
    deadline = run.started_at + timedelta(
        seconds=timeout_seconds + STALE_READONLY_GRACE_SECONDS,
    )
    if now <= deadline:
        return None
    return (
        f"无租约工作流超过 timeout_seconds（{int(timeout_seconds)} 秒）加 "
        f"{int(STALE_READONLY_GRACE_SECONDS)} 秒宽限仍无终态（开始于 {run.started_at.isoformat()}），"
        "由周期兜底改判为已中断。"
    )


async def abandon_stale_workflow_runs(
    db: Any,
    *,
    now: datetime | None = None,
) -> int:
    """Close running records nobody will ever finish; never delete or rewrite them.

    Only status/finished_at/error fields move to the terminal "abandoned"
    state. Input, output and checkpoint bytes stay untouched, so a later claim
    of the same request key still sees its readback fence. At most
    ``STALE_RUN_SWEEP_BATCH_LIMIT`` running records are examined per call.
    """
    effective_now = now or utc_now()
    candidates = await list_workflow_runs(statuses=("running", "queued"),
                                          order_by="started_at asc, name asc",
                                          limit=STALE_RUN_SWEEP_BATCH_LIMIT)
    abandoned = 0
    for listed in candidates:
        listed_status, listed_output = listed.status, listed.output_summary_json
        reason = _stale_run_reason(listed, effective_now)
        if reason is None:
            continue
        # Guarded like a task transition: a reclaim that landed between the
        # read above and this write keeps its fresh lease and wins.
        doc = await _get_doc(listed.id)
        if doc is None or doc.get("status") != listed_status or (doc.get("output_summary_json") or "{}") != listed_output:
            continue
        doc.update(status="abandoned", error_category="interrupted", error_detail=reason,
                   finished_at=_site(effective_now))
        try:
            _run(await _save(doc), full=True)
        except _SaveConflict:
            continue
        abandoned += 1
    return abandoned
