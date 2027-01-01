"""Read-only control-plane status for external collectors.

By design this module never starts collectors, triggers imports, or writes
business facts. It only assembles the per-source status branches contributed by
the enabled modules into a small status payload for the operations page.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.kernel.runtime.public import business_iso

from .erpnext_client import LedgerError, LedgerUnavailable
from .ops_health_contract import (
    SyncSchedule,
    sync_freshness,
    external_sync_coverage_name,
    external_sync_runtime_key,
    external_sync_source_alert_reason,
)

from .external_sync_providers import ExternalSyncContext, external_sync_sources

EXTERNAL_SYNC_STATUS_DIR_ENV = "BIZHUB_EXTERNAL_SYNC_STATUS_DIR"
EXTERNAL_SYNC_BROWSER_TABS_PATH_ENV = "BIZHUB_EXTERNAL_SYNC_BROWSER_TABS_PATH"

DEFAULT_TENCENT_LOCAL_HEALTH_DIR = settings.deploy_path("data", "local-health")
# 采集器跑在 Mac 上时写状态的根目录，只作“没配专门路径、本机 local-health 也没有”时的最后一个候选；
# 正式机读 data/local-health，不走这里。目录名不写死在通用代码里：用 BIZHUB_MAC_STATE_ROOT 指定，默认通用名 bizhub
# （第五期 5.1 公开前清私有词；企业沿用老目录的在环境里写老目录即可）。
MAC_STATE_ROOT = Path(
    os.environ.get("BIZHUB_MAC_STATE_ROOT") or Path.home() / "Library" / "Application Support" / "bizhub"
).expanduser()
DEFAULT_MAC_EXTERNAL_BROWSER_STATE_DIR = MAC_STATE_ROOT / "external-sync-browser"

OK_STATUSES = {"ok", "unchanged", "imported"}


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    # 交给页面的时刻经内核统一出口带 +08:00；不带时区的按世界时（和 _parse_datetime 同口径，#3880）。
    return business_iso(value, naive="utc")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_stat_mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    except OSError:
        return None


def _confirmed_failure(
    *,
    now: datetime,
    checked_at: datetime | None,
    first_failed_at: datetime | None,
    consecutive_failures: int,
    min_consecutive: int,
    grace_minutes: int,
) -> bool:
    if consecutive_failures >= min_consecutive:
        return True
    first_seen = first_failed_at or checked_at
    if first_seen is None:
        return False
    return (now - first_seen.astimezone(UTC)).total_seconds() / 60 >= grace_minutes


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _local_health_dir() -> Path:
    configured = os.environ.get(EXTERNAL_SYNC_STATUS_DIR_ENV)
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_TENCENT_LOCAL_HEALTH_DIR


def _first_existing(candidates: list[Path]) -> tuple[Path | None, dict[str, Any]]:
    for candidate in candidates:
        if candidate.is_file():
            payload = _read_json_file(candidate)
            if payload:
                return candidate, payload
    return None, {}


def _browser_tabs_payload(*, local_health_dir: Path) -> tuple[Path | None, dict[str, Any]]:
    configured_path = os.environ.get(EXTERNAL_SYNC_BROWSER_TABS_PATH_ENV)
    candidates = [Path(configured_path).expanduser()] if configured_path else [
        local_health_dir / "external_sync_browser_tabs.json",
        DEFAULT_MAC_EXTERNAL_BROWSER_STATE_DIR / "external_sync_browser_tabs.json",
    ]
    return _first_existing(candidates)


def _browser_tab_detail(payload: dict[str, Any], source_key: str) -> dict[str, Any]:
    tabs = payload.get("tabs") if isinstance(payload.get("tabs"), dict) else {}
    tab = tabs.get(source_key) if isinstance(tabs.get(source_key), dict) else {}
    observed_missing = payload.get("observed_missing_tabs") if isinstance(payload.get("observed_missing_tabs"), list) else []
    return {
        "browser_status": payload.get("status"),
        "browser_checked_at": payload.get("checked_at"),
        "browser_tab_present": bool(tab.get("present")) if tab else None,
        "browser_tab_created": bool(tab.get("created")) if tab else None,
        "browser_tab_required": bool(tab.get("required", True)) if tab else None,
        "browser_tab_observed_missing": source_key in observed_missing,
        "browser_tab_target": tab.get("target") if isinstance(tab.get("target"), dict) else None,
    }


_FAILED_SEVERITIES = frozenset({"error", "critical", "blocked"})


def _source_status(
    *,
    now: datetime,
    source_key: str,
    display_name: str,
    ok: bool,
    status: str,
    severity: str,
    stage: str,
    checked_at: datetime | None,
    schedule: SyncSchedule,
    links: dict[str, Any],
    last_success_at: datetime | None = None,
    last_data_at: datetime | None = None,
    consecutive_failures: int = 0,
    first_failed_at: datetime | None = None,
    error_code: str | None = None,
    error_message_zh: str | None = None,
    needs_human: bool = False,
    human_action_zh: str | None = None,
    counts: dict[str, Any] | None = None,
    freshness: dict[str, Any] | None = None,
    detail: dict[str, Any] | None = None,
    hard_failure: bool = False,
    alert_eligible: bool | None = None,
) -> dict[str, Any]:
    """The one place that judges lateness and whether a person is needed.

    Adapters declare their schedule and report run facts: the last success,
    and ``needs_human`` / ``hard_failure`` only for a run that really failed and
    will not recover by itself. Lateness is never an adapter decision: missing
    the latest due run turns the source yellow; missing
    ``schedule.overdue_after_missed`` runs in a row also needs a person.
    """

    freshness = {**(freshness or {}), **sync_freshness(now, last_success_at, schedule)}
    late = freshness["status"] in {"stale", "overdue"}
    if severity == "ok" and freshness["status"] != "fresh":
        ok, severity = False, "warning"
        if late:
            status = freshness["status"]
            error_code = error_code or f"sync_{status}"
            missed_at = datetime.fromisoformat(freshness["missed_due_at"]).strftime("%m-%d %H:%M")
            error_message_zh = error_message_zh or (
                f"{missed_at} 该同步的还没有新数据" if status == "stale"
                else f"已连续 {freshness['missed_runs']} 次没同步成功，最近一次该在 {missed_at}"
            )
        else:
            status = "never_succeeded"
            error_code = error_code or "sync_never_succeeded"
            error_message_zh = error_message_zh or "尚无成功同步记录"
    needs_human = bool(
        needs_human
        or hard_failure
        or severity in _FAILED_SEVERITIES
        or freshness["status"] == "overdue"
    )
    if needs_human and not human_action_zh:
        human_action_zh = f"检查{display_name}的采集任务是否还在按时运行"
    item = {
        "source_key": source_key,
        "display_name": display_name,
        "category": "external_sync",
        "runtime_service_key": external_sync_runtime_key(source_key),
        "coverage_name": external_sync_coverage_name(source_key, display_name),
        "ok": ok,
        "status": status,
        "severity": severity,
        "stage": stage,
        "checked_at": _iso(checked_at),
        "last_success_at": _iso(last_success_at),
        "last_data_at": _iso(last_data_at),
        "next_run_at": _iso(schedule.next_run(now)),
        "schedule_label": schedule.label,
        "consecutive_failures": consecutive_failures,
        "first_failed_at": _iso(first_failed_at),
        "error_code": error_code,
        "error_message_zh": error_message_zh,
        "needs_human": needs_human,
        "human_action_zh": human_action_zh if needs_human else None,
        "hard_failure": bool(hard_failure),
        "alert_eligible": bool(hard_failure) if alert_eligible is None else bool(alert_eligible),
        "counts": counts or {},
        "freshness": freshness,
        "links": links,
        "detail": detail or {},
    }
    item["alert_reason_zh"] = external_sync_source_alert_reason(item) if item["alert_eligible"] else None
    return item


def _latest_file_time(paths: list[Path]) -> datetime | None:
    values = [_safe_stat_mtime(path) for path in paths if path.is_file()]
    return max(values) if values else None


def _office_sync_result(logs: Path) -> tuple[str, str, datetime | None]:
    # 唯一定时入口分别追加轮次摘要和失败记录，手投也会改索引，不能用文件时间证明同步成功。
    def last(stream: str, key: str) -> dict:
        try:
            with (logs / f"sync.{stream}.log").open("rb") as file:
                file.seek(max(0, file.seek(0, 2) - 65536))
                return next((row for line in reversed(file.read().splitlines()) if (row := json.loads(line)).get(key)), {})
        except (OSError, ValueError, AttributeError):
            return {}

    # 只重读指定几份的那种不去员工电脑，小结里没有来源，不算一趟；算进去页面上这一行会整个不见。
    summary, error = last("stdout", "sources"), last("stderr", "started")
    finished = _parse_datetime(summary.get("finished"))
    sources = [r for r in summary.get("sources") or [] if isinstance(r, dict)]
    states = {r.get("status") for r in sources}
    # 少读了要说：哪几份、为什么、怎么办，跟着这一行走，不另开提醒（#5037）。
    names = [name for r in sources for name in r.get("too_large") or ()]
    large = (f"有 {len(names)} 份太大没读：{'、'.join(names[:5])}{' 等' if len(names) > 5 else ''}。"
             f"一份最多 {max(r.get('limit_mb') or 0 for r in sources)} MB，拆小了放回原处，下一趟自动补上") if names else ""

    def say(result: str) -> str:
        return f"{result}。{large}" if large else result

    if error.get("started") and error["started"] >= str(summary.get("started") or ""):
        return (say("部分失败" if error.get("failures") else "同步失败"), "error",
                _parse_datetime(error.get("finished") or error["started"]))
    if not states or not finished:
        return "暂无定时结果", "info", None
    if "offline_skipped" in states:
        return say("来源离线"), "notice", finished
    if states != {"synced"} or any((summary.get("counts") or {}).get(k) for k in ("batch_failed", "item_failed")):
        return say("部分失败"), "error", finished
    return large, "done", finished


def _overall_status(sources: list[dict[str, Any]]) -> str:
    severities = {str(item.get("severity") or "") for item in sources}
    if "blocked" in severities:
        return "blocked"
    if "error" in severities:
        return "error"
    if "warning" in severities:
        return "warning"
    return "ok"


def _summary(sources: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(sources),
        "ok": sum(1 for item in sources if item.get("severity") == "ok"),
        "warning": sum(1 for item in sources if item.get("severity") == "warning"),
        "error": sum(1 for item in sources if item.get("severity") == "error"),
        "blocked": sum(1 for item in sources if item.get("severity") == "blocked"),
        "needs_human": sum(1 for item in sources if item.get("needs_human")),
        "hard_failure": sum(1 for item in sources if item.get("hard_failure")),
        "alert_eligible": sum(1 for item in sources if item.get("alert_eligible")),
        "stale": sum(1 for item in sources if (item.get("freshness") or {}).get("status") in {"stale", "overdue"}),
    }


_NEEDS_HUMAN_SEVERITIES = frozenset({"critical", "error", "blocked"})
_NEEDS_HUMAN_STATUSES = frozenset({
    "blocked",
    "login_required",
    "security_check_required",
    "collector_unavailable",
    "login_failed",
    "import_failed",
})


def external_sync_needs_human_count(payload: dict[str, Any]) -> int:
    """Sources that currently need a person (login, blocked, hard failure)."""

    sources = payload.get("sources") if isinstance(payload.get("sources"), list) else []
    source_count = sum(
        1
        for item in sources
        if isinstance(item, dict)
        and (
            bool(item.get("needs_human"))
            or str(item.get("severity") or "").lower() in _NEEDS_HUMAN_SEVERITIES
            or str(item.get("status") or "").lower() in _NEEDS_HUMAN_STATUSES
        )
    )
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    return max(source_count, int(summary.get("needs_human") or 0))


_UNREADABLE_SCHEDULE = SyncSchedule(label="—", every_minutes=24 * 60)


async def _status_or_unreadable(source: Any, context: ExternalSyncContext) -> dict[str, Any]:
    """一项的运行记录读不到（账本拒绝、连不上）：这一项照实标“读不到”，不拖垮整页状态（通用站首日真机 500，12-12）。"""
    from backend.modules.platform.source_ingress.public import MailStoreUnavailable, MessageStoreUnavailable

    try:
        return await source.status(context)
    except (LedgerError, LedgerUnavailable, MailStoreUnavailable, MessageStoreUnavailable, PermissionError) as exc:
        logging.getLogger(__name__).warning("external sync source %s unreadable: %s", source.key, type(exc).__name__)
        return _source_status(
            now=context.now, source_key=source.key, display_name=source.coverage_name or source.key, ok=False,
            status="unreadable", severity="warning", stage="read", checked_at=context.now,
            schedule=_UNREADABLE_SCHEDULE, links={}, error_code="status_unreadable",
            error_message_zh="这一项的运行记录暂时读不到", alert_eligible=False,
        )


# 回包里的服务器本机绝对路径（状态文件位置、采集器写进快照的浏览器目录、报表目录、命令输出里的路径）
# 一律只留文件名：路径里有用户主目录、部署目录和仓库名，登录用户都看得到，通用站空白机录包时也被安装器扫描挡下（#4385）。
# 各采集来源只管照实读，脱敏在这一个汇总出口做一次；"/ops/electricity" 这类页面链接不以这些系统目录开头，不受影响。
_LOCAL_ABSOLUTE_PATH_RE = re.compile(
    r"(?<![\w.:/-])/(?:home|Users|root|opt|srv|var|private|tmp|Volumes|mnt|Library)/[^\"'\n\r\t<>|]*"
)


def _strip_local_paths(value: Any) -> Any:
    if isinstance(value, str):
        return _LOCAL_ABSOLUTE_PATH_RE.sub(lambda match: os.path.basename(match.group(0).rstrip("/")), value)
    if isinstance(value, dict):
        return {key: _strip_local_paths(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_strip_local_paths(item) for item in value]
    return value


def _wecom_archive_ingest_path() -> Path:
    return settings.deploy_path("state", "wecom_archive_ingest_status.json")


# 连接器页、插件页和总管任务板同一套说法。
_STATE_ZH = {"ok": "接通了", "waiting": "正在连", "notice": "要留意", "error": "断了", "off": "停用了", "empty": "还没接", "closed": "这一路没开"}


def _hub_row(key: str, label: str, state: str, note: str = "", *, last_success_at: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"key": key, "label": label, "state": state, "status_zh": _STATE_ZH[state], "note": str(note or "").strip(),
            "last_success_at": last_success_at, **extra}


async def _server_archive_groups() -> list[dict[str, Any]]:
    """服务器上定时收件的那几个群（设置页只显示、不给改），带最近一条是谁、几点发的。"""
    from backend.modules.platform.source_ingress.public import MessageStoreUnavailable, message_store, wecom_archive_receiver

    if not _wecom_archive_ingest_path().is_file():
        return []
    rows = []
    for name in wecom_archive_receiver.server_group_names():
        try:
            last = await message_store.list_messages(groups=[name], newest_first=True, limit=1, with_content=False)
        except MessageStoreUnavailable:
            last = []
        at = last[0].wechat_timestamp if last else None
        rows.append({"id": name, "name": name, "sender": last[0].sender if last else "", "on_server": True, "enabled": True,
                     "at": at.replace(tzinfo=wecom_archive_receiver.BEIJING_TZ).isoformat() if at else None})
    return rows


def _intake_rows(switches: dict[str, Any]) -> list[dict[str, Any]]:
    """邮箱、企业微信、飞书、钉钉、微信群：收件工人写下的状态，换成页面的几种说法。"""
    from backend.modules.platform.message_operations.public import connector_switch_enabled
    from backend.modules.platform.source_ingress.public import intake_channel_status, intake_groups, message_store

    rows = []
    for ch in intake_channel_status():
        channel, state, reason = str(ch["channel"]), str(ch["state"]), str(ch.get("reason") or "")
        switch = f"{channel}_intake"
        extra = {"last_success_at": _iso(_parse_datetime(ch.get("last_success_at"))),
                 "last_message_at": _iso(_parse_datetime(ch.get("last_message_at")))}
        if not settings.erpnext_ingress_user or channel == "imap" and not message_store.mail_intake_configured():
            shown, note, extra = "closed", "这套系统没装收件服务，要先让装系统的人打开，才接得了", {}
        elif reason == "未装官方客户端":
            shown, note = "closed", "收件服务里少装了这一家的官方客户端，请装系统的人补上"
        elif state == "disabled" and reason != "已手动关闭":
            shown, note = "empty", ""
        elif not connector_switch_enabled(switch, switches):
            shown, note = "off", "停用以后发来的没有收"
        elif state in ("ready", "connecting"):
            shown, note = {"ready": "ok", "connecting": "waiting"}[state], ""
        else:
            shown, note = "error", reason.removeprefix("异常：")
        if shown not in ("empty", "closed"):
            extra["switch"] = switch
            if channel in message_store.LONG_CONNECTION_CHANNELS:
                extra["groups"] = intake_groups.listing(channel)
        rows.append(_hub_row({"imap": "mail"}.get(channel, channel), str(ch["label"]).removesuffix("收件"), shown, note, **extra))
    return rows


def build_connector_hub_payload(*, sources: list[dict[str, Any]], local_health_dir: Path | None = None,
                                archive_groups: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """每个连接现在怎么样（连接器页、插件页和总管任务板同源）。教程和名字在扩展包的登记里（``bizhub_erp.connectors``），
    按 ``key`` 对上；这里只报这套系统真有的，没有的不列。"""
    from backend.modules.platform.message_operations.public import connector_switch_enabled, load_ai_patrol_push_state, plugins

    from .web_keys import model_use

    health_dir = local_health_dir or _local_health_dir()
    sw = load_ai_patrol_push_state()
    rows = _intake_rows(sw)

    office = settings.deploy_path("data", "office-sync")
    note, meaning, finished = _office_sync_result(office / "logs")
    if finished or meaning != "info":  # 从来没同步过的不摆出来
        on = connector_switch_enabled("office_folder_sync", sw)
        activity = _latest_file_time([health_dir / "office_folder_sync.json", office / "index/office_sync_v2_state.sqlite",
                                      office / "index/office_folder_inbox.sqlite"])
        rows.append(_hub_row("office_folder", "办公文件夹", {"done": "ok"}.get(meaning, meaning) if on else "off",
                             note, last_success_at=_iso(finished) if meaning == "done" else None,
                             last_message_at=_iso(activity), switch="office_folder_sync"))
    packs = {one["key"]: one for one in plugins()}
    for src in sources:
        severity = str(src.get("severity") or "")
        state = {"ok": "ok", "warning": "notice"}.get(severity, "error" if severity in _FAILED_SEVERITIES else "waiting")
        rows.append(_hub_row(str(src.get("source_key")), str(src.get("display_name") or "外部采集"), state,
                             "" if state == "ok" else src.get("error_message_zh") or src.get("human_action_zh") or "",
                             last_success_at=src.get("last_success_at"), schedule=src.get("schedule_label"),
                             **({"switch": f"ext:{src['source_key']}"} if src.get("source_key") in packs else {})))
    # 只有页面和助手的插件没有“通不通”，只有开着、关着；关掉的采集不再去看，也从这里补一行，好再打开。
    for key, one in packs.items():
        on = connector_switch_enabled(f"ext:{key}", sw)
        if one["block"] == "pack" or not on:
            rows.append(_hub_row(key, one["name"], "ok" if on else "off", "" if on else "停用以后不再干活，记过的都在",
                                 status_zh="开着" if on else "关着", switch=f"ext:{key}"))
    if _wecom_archive_ingest_path().is_file():
        ing = _read_json_file(_wecom_archive_ingest_path())
        rows.append(_hub_row("wecom_archive", "微信群", "ok" if ing.get("ok") else "error",
                             "" if ing.get("ok") else "最近一轮没收成，下一轮会接着收",
                             last_success_at=_iso(_parse_datetime(ing.get("finished_at") or ing.get("recorded_at"))), groups=archive_groups))
    return {"connectors": rows, "model_use": model_use(), "updated_at": sw.get("updated_at"), "updated_by": sw.get("updated_by")}


async def tax_fetch_status() -> dict[str, Any]:
    """自动取税票现在怎么样（账本 ``bizhub_erp.tax_fetch``）；未配置返回空，断线不能说成没接。"""
    from .supervisor_wechat_event_service import _with_erp

    try:
        return await _with_erp(lambda erp: erp.read_method_get("bizhub_erp.tax_fetch.status")) or {}
    except (LedgerError, LedgerUnavailable) as exc:
        if isinstance(exc, LedgerError) and exc.status_code in (401, 403):
            return {}
        return {"state": "notice", "note": "取票状态暂时读不到"}


async def _boss_wechat_row() -> dict[str, Any] | None:
    """老板微信：装了主动发微信的才有。通不通问发送那头，最近发过看发送记录。"""
    from backend.modules.platform.message_operations.public import connector_switch_enabled

    if not settings.worktool_supervisor_send_enabled or not connector_switch_enabled("ext:boss_wechat"):
        return None

    from .supervisor_health_coverage_service import _worktool_send_coverage
    from .supervisor_wechat_event_service import find_wechat_events

    try:
        coverage, events = await asyncio.gather(_worktool_send_coverage(), find_wechat_events(direction="outbound", limit=20))
    except (LedgerError, LedgerUnavailable):
        return _hub_row("boss_wechat", "老板微信", "notice", "发送记录暂时读不到", switch="ext:boss_wechat")
    status = coverage["status"]
    sent = next((row for row in events if row["status"] == "sent"), None)
    return _hub_row("boss_wechat", "老板微信", {"ok": "ok", "warning": "notice"}.get(status, "error"),
                    "" if status == "ok" else "发微信的那台平板没有回话", last_message_at=_iso(_parse_datetime((sent or {}).get("updated_at"))),
                    switch="ext:boss_wechat",
                    toggles=[{"key": key, "label": label, "enabled": connector_switch_enabled(key)} for key, label in (
                        ("daily_brief_push_enabled", "每天发早报、晚报和考勤条"), ("runtime_alert_enabled", "系统出大毛病时马上发一条"))])


async def build_external_sync_status_payload(
    db: AsyncSession | None = None,
    *,
    now: datetime | None = None,
    local_health_dir: Path | None = None,
) -> dict[str, Any]:
    from backend.modules.platform.message_operations.public import connector_switch_enabled, load_ai_patrol_push_state

    current = now or _now()
    health_dir = local_health_dir or _local_health_dir()
    browser_tabs_path, browser_tabs = _browser_tabs_payload(local_health_dir=health_dir)
    switches = load_ai_patrol_push_state()
    context = ExternalSyncContext(
        db=db,
        now=current,
        local_health_dir=health_dir,
        browser_tabs=browser_tabs,
    )
    # 各来源独立读取。先排除停用项，按登记顺序收回；从未用过才隐藏，失败仍显示。
    enabled = [source for source in external_sync_sources() if connector_switch_enabled(f"ext:{source.key}", switches)]
    archive, boss, tax, *rows = await asyncio.gather(
        _server_archive_groups(), _boss_wechat_row(), tax_fetch_status(),
        *(_status_or_unreadable(source, context) for source in enabled),
    )
    sources = [row for row in rows if not row.get("never_used")]
    hub = build_connector_hub_payload(sources=sources, local_health_dir=health_dir, archive_groups=archive)
    if boss:
        hub["connectors"].append(boss)
    if tax:
        hub["connectors"].append(_hub_row("lemon_invoice", "柠檬云", tax["state"], tax["note"], last_message_at=_iso(_parse_datetime(tax.get("at"))),
                                          schedule=f"每月 {tax['day']} 号上午" if tax.get("day") else None, **({"status_zh": "正在取"} if tax["state"] == "waiting" else {})))
    return _strip_local_paths({
        "checked_at": _iso(current),
        "status": _overall_status(sources),
        "summary": _summary(sources),
        "sources": sources,
        "connector_hub": hub,
        "contract": {
            "path": "docs/current-contracts/external-sync-center.md",
            "phase": "phase-1-to-3-control-plane",
            "read_only": True,
            "browser_tabs_path": str(browser_tabs_path) if browser_tabs_path else None,
        },
    })
