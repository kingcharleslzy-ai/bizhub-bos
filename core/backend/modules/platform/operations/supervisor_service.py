from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.kernel.runtime.public import (
    business_aware,
    business_iso,
)
from backend.modules.platform.agent_runtime.public import (
    bindings_in_digest_order,
    build_group_agent_runtime_snapshot,
    build_group_image_chain_snapshot,
)
from backend.timeutils import utc_now
from .erpnext_client import ErpClient
from .supervisor_health_coverage_service import (
    build_supervisor_health_coverage,
)
from .supervisor_policy import supervisor_policy

logger = logging.getLogger(__name__)
SUPERVISOR_CRITICAL_PIPELINE_STALE_MINUTES = 30
SUPERVISOR_MESSAGE_GAP_ALERT_MINUTES = 90
SUPERVISOR_PENDING_REVIEW_WARNING_THRESHOLD = 8
SUPERVISOR_IMAGE_CHAIN_ALERT_LOOKBACK_HOURS = 24
WECOM_ARCHIVE_INGEST_STATUS_SCHEMA_VERSION = (
    "wecom_archive_ingest_status.v1"
)
WORK_HOUR_START = 6
WORK_HOUR_END = 19
SUPERVISOR_IMAGE_CHAIN_LABELS = {
    "growth": "生长图片链",
    "processing": "加工图片链",
    "trade": "采购销售图片链",
}


def _trim_text(value: Any, limit: int = 240) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) <= limit:
        return text
    return f"{text[: max(1, limit - 1)]}…"


def _plain_failure_message(value: Any, *, fallback: str) -> str:
    text = _trim_text(value, limit=180)
    if not text:
        return fallback
    replacements = {
        "scheduled wechat pipeline": "企业微信定时采集",
        "wechat pipeline": "企业微信采集链",
        "decrypt refresh": "企微解密刷新",
        "live compatibility endpoint unavailable": "live 兼容入口不可用",
        "pending review": "待人工复核",
        "ingest": "采集入库",
        "failed": "失败",
        "timeout": "超时",
    }
    for raw, readable in replacements.items():
        text = re.sub(re.escape(raw), readable, text, flags=re.IGNORECASE)
    text = text.replace("企微解密刷新 失败", "企微解密刷新失败")
    return re.sub(r"\b[a-z]+_[a-z0-9_]+\b", lambda match: match.group(0).replace("_", " "), text)


def _load_latest_wecom_archive_ingest_run() -> dict[str, Any]:
    status_path = Path(
        os.environ.get(
            "WECOM_ARCHIVE_INGEST_STATUS_PATH",
            str(settings.deploy_path("state", "wecom_archive_ingest_status.json")),
        )
    )
    if status_path.is_file():
        try:
            status_payload = json.loads(
                status_path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return {
                "source": "wecom_archive_live_ingest_status",
                "status_path": str(status_path),
                "error": f"ingest_status_unreadable:{type(exc).__name__}",
            }
        if (
            not isinstance(status_payload, dict)
            or status_payload.get("schema_version")
            != WECOM_ARCHIVE_INGEST_STATUS_SCHEMA_VERSION
        ):
            return {
                "source": "wecom_archive_live_ingest_status",
                "status_path": str(status_path),
                "error": "ingest_status_schema_invalid",
            }
        try:
            return {
                "source": "wecom_archive_live_ingest",
                "evidence_contract": (
                    WECOM_ARCHIVE_INGEST_STATUS_SCHEMA_VERSION
                ),
                "evidence_source": "backend_state_file",
                "status_path": str(status_path),
                "run_id": status_payload.get("run_id"),
                "recorded_at": status_payload.get("recorded_at"),
                "started_at": status_payload.get("started_at"),
                "finished_at": status_payload.get("finished_at"),
                "status": status_payload.get("status"),
                "ok": bool(status_payload.get("ok")),
                "start_seq": int(
                    status_payload.get("start_seq") or 0
                ),
                "end_seq": int(status_payload.get("end_seq") or 0),
                "fetched_count": int(
                    status_payload.get("fetched_count") or 0
                ),
                "decrypted_count": int(
                    status_payload.get("decrypted_count") or 0
                ),
                "media_downloaded_count": int(
                    status_payload.get("media_downloaded_count") or 0
                ),
                "error_count": int(
                    status_payload.get("error_count") or 0
                ),
                "run_error": _trim_text(
                    status_payload.get("error"),
                    limit=240,
                ),
            }
        except (TypeError, ValueError):
            return {
                "source": "wecom_archive_live_ingest_status",
                "status_path": str(status_path),
                "error": "ingest_status_payload_invalid",
            }
    # 收件状态只看收件程序写的状态文件；存档影子库已拿掉（消息块第 1 步），没有状态文件就当还没跑过。
    return {}


def _ingest_time(ingest: dict[str, Any]) -> datetime | None:
    """最近一次收件的时刻（先看结束、再看开始），带时区。"""

    value = _parse_iso_datetime(ingest.get("finished_at") or ingest.get("started_at"))
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _compact_group_agent_for_snapshot(agent_payload: dict[str, Any]) -> dict[str, Any]:
    backoff = dict(agent_payload.get("backoff") or {})
    return {
        "label": agent_payload.get("label"),
        "status": agent_payload.get("status"),
        "summary": _trim_text(agent_payload.get("summary"), limit=240),
        "pending_count": int(agent_payload.get("pending_count") or 0),
        "pending_business_date_count": int(agent_payload.get("pending_business_date_count") or 0),
        "pending_business_dates": list(agent_payload.get("pending_business_dates") or [])[:8],
        "oldest_pending_at": agent_payload.get("oldest_pending_at"),
        "newest_pending_at": agent_payload.get("newest_pending_at"),
        "oldest_pending_minutes": agent_payload.get("oldest_pending_minutes"),
        "latest_queue_activity_at": agent_payload.get("latest_queue_activity_at"),
        "queue_quiet_seconds": agent_payload.get("queue_quiet_seconds"),
        "queue_quiet_remaining_seconds": agent_payload.get("queue_quiet_remaining_seconds"),
        "queue_ready_age_minutes": agent_payload.get("queue_ready_age_minutes"),
        "settling_business_dates": list(agent_payload.get("settling_business_dates") or [])[:8],
        "durable_running_business_dates": list(
            agent_payload.get("durable_running_business_dates") or []
        )[:8],
        "backoff": {
            "consecutive_failures": int(backoff.get("consecutive_failures") or 0),
            "failure_category": backoff.get("failure_category"),
            "first_failed_at": backoff.get("first_failed_at"),
            "next_retry_at": backoff.get("next_retry_at"),
            "last_error": _trim_text(backoff.get("last_error"), limit=240),
            "last_failed_at": backoff.get("last_failed_at"),
            "last_success_at": backoff.get("last_success_at"),
            "failure_duration_seconds": backoff.get("failure_duration_seconds"),
            "model_retryable": bool(backoff.get("model_retryable")),
            "model_alert_after_seconds": backoff.get("model_alert_after_seconds"),
            "alert_eligible": bool(backoff.get("alert_eligible")),
            "circuit_open": bool(backoff.get("circuit_open")),
            "circuit_opened_at": backoff.get("circuit_opened_at"),
            "backoff_active": bool(backoff.get("backoff_active")),
        },
    }


def _group_agent_alert_title(agent_name: str, agent_payload: dict[str, Any]) -> str:
    label = str(agent_payload.get("label") or agent_name)
    backoff = dict(agent_payload.get("backoff") or {})
    if backoff.get("alert_eligible"):
        return f"{label} 持续失败"
    if backoff.get("backoff_active"):
        return f"{label} 正在退避重试"
    return f"{label} 队列阻塞"


def _group_agent_alert_message(agent_payload: dict[str, Any]) -> str:
    pending_count = int(agent_payload.get("pending_count") or 0)
    backoff = dict(agent_payload.get("backoff") or {})
    failures = int(backoff.get("consecutive_failures") or 0)
    next_retry_at = str(backoff.get("next_retry_at") or "").strip()
    last_error = _plain_failure_message(backoff.get("last_error"), fallback="")
    parts: list[str] = []
    if backoff.get("alert_eligible"):
        duration_minutes = round(
            float(backoff.get("failure_duration_seconds") or 0) / 60,
            1,
        )
        parts.append(
            f"当前还有 {pending_count} 条待消费，连续失败 {failures} 次，"
            f"已持续 {duration_minutes} 分钟。"
        )
    elif backoff.get("backoff_active"):
        parts.append(f"当前还有 {pending_count} 条待消费，连续失败 {failures} 次，正在等待下一轮自动重试。")
    else:
        summary = _plain_failure_message(agent_payload.get("summary"), fallback="")
        parts.append(summary or f"当前还有 {pending_count} 条待消费，已超过阻塞阈值。")
    if next_retry_at:
        parts.append(f"下次重试时间：{next_retry_at}。")
    if last_error:
        parts.append(f"最近错误：{last_error}")
    return "".join(parts)


async def _build_group_agents_digest(db: AsyncSession) -> dict[str, Any]:
    try:
        from backend.modules.platform.agent_runtime.public import bindings_in_digest_order

        return await build_group_agent_runtime_snapshot(
            db=db,
            specs=[
                (binding.runtime_spec, binding.resolve_business_date)
                for binding in bindings_in_digest_order()
            ],
        )
    except Exception as exc:
        logger.exception("failed to build group agent digest")
        return {
            "status": "warning",
            "summary": f"群 agent 运行快照暂时不可用：{_trim_text(exc, limit=160)}",
            "blocked_agents": [],
            "queued_agents": [],
            "running_agents": [],
            "total_pending_count": 0,
            "agents": {},
        }


async def _build_image_chains_digest(db: AsyncSession) -> dict[str, Any]:
    try:
        from backend.modules.platform.agent_runtime.public import bindings_in_digest_order

        return await build_group_image_chain_snapshot(
            db=db,
            specs=[
                binding.runtime_spec
                for binding in bindings_in_digest_order()
            ],
            lookback_hours=SUPERVISOR_IMAGE_CHAIN_ALERT_LOOKBACK_HOURS,
        )
    except Exception as exc:
        logger.exception("failed to build image chain digest")
        return {
            "status": "warning",
            "summary": f"图片链快照暂时不可用：{_trim_text(exc, limit=160)}",
            "lookback_hours": SUPERVISOR_IMAGE_CHAIN_ALERT_LOOKBACK_HOURS,
            "total_issue_count": 0,
            "error_agents": [],
            "warning_agents": [],
            "agents": {},
        }


def _is_work_hours(now: datetime | None = None) -> bool:
    current = now or datetime.now()
    return WORK_HOUR_START <= current.hour < WORK_HOUR_END
SUPERVISOR_BUSINESS_TZ = timezone(timedelta(hours=8))


def _iso(value: Any) -> str | None:
    # 巡检快照里的时刻都交给页面：不带时区的是程序记的世界时，经内核统一出口带 +08:00；群消息时间这类
    # 北京时间先用 business_aware 带上时区再进来（全站北京时间口径，#3880）。
    if value is None:
        return None
    if isinstance(value, datetime):
        return business_iso(value, naive="utc")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _status_text(overall_status: str, alerts: list[dict[str, Any]]) -> str:
    critical_count = sum(1 for item in alerts if item.get("severity") == "critical")
    warning_count = sum(1 for item in alerts if item.get("severity") == "warning")
    if critical_count:
        return f"当前有 {critical_count} 个关键异常，优先处理红色报警。"
    if warning_count:
        return f"当前有 {warning_count} 个待关注项。"
    return "当前主链运行正常。"


def _parse_iso_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


async def _overdue_wechat_messages(groups: Mapping[str, Any]) -> list[int]:
    """近一天内读单真没跑完的群消息号（“群消息没读完”异常按它报，100% 只读）：没进批次排队超时、
    批次停在没跑完或整批技术隔离超时的才算，判法只在消息口 ``unresolved_open_messages`` 一处（事项 #404）。"""
    from backend.modules.platform.agent_runtime.public import source_cluster_store
    from backend.modules.platform.source_ingress.public import message_store

    now_utc = utc_now()
    site_now = datetime.now(SUPERVISOR_BUSINESS_TZ).replace(tzinfo=None)
    group_quiet_seconds: dict[str, int] = {}
    group_agent_names: dict[str, str] = {}
    group_business_date_resolvers: dict[str, Any] = {}
    for binding in bindings_in_digest_order():
        spec = binding.runtime_spec
        for group_name in spec.group_names:
            group_quiet_seconds[group_name] = int(getattr(spec, "queue_quiet_seconds", 0) or 0)
            group_agent_names[group_name] = str(spec.label)
            group_business_date_resolvers[group_name] = binding.resolve_business_date
    active_clusters = await source_cluster_store.list_clusters(
        statuses=("running", "promotion_running"),
        blobs=(),
    )
    active_agent_names = {
        str(cluster.agent_name)
        for cluster in active_clusters
        if cluster.lease_expires_at is not None
        and (
            cluster.lease_expires_at.astimezone(timezone.utc).replace(tzinfo=None)
            if cluster.lease_expires_at.tzinfo is not None
            else cluster.lease_expires_at
        ) > now_utc
    }
    overdue = await message_store.unresolved_open_messages(
        groups=groups,
        received_since=site_now - timedelta(days=1),
        now_utc=now_utc,
        group_quiet_seconds=group_quiet_seconds,
        group_agent_names=group_agent_names,
        group_business_date_resolvers=group_business_date_resolvers,
        active_agent_names=active_agent_names,
    )
    if not overdue:
        return overdue
    # 批次正按排定时间等库存的消息不是没读完：到点它会转值班台（那时由值班待办接管）；排定时间过了没人领的照常报。
    waiting = {
        str(member.source_ref)
        for cluster in await source_cluster_store.inventory_waiting_clusters(now_utc=now_utc, members=True)
        for member in cluster.members
    }
    return [number for number in overdue if f"wechat:{number}" not in waiting]


async def _build_wechat_ops_digest(db: AsyncSession) -> dict[str, Any]:
    from backend.modules.platform.source_ingress.public import message_store

    async def latest_at(groups: list[str] | None = None) -> datetime | None:
        # 消息时间是北京时间、不带时区，带上时区再交出去：下面“消息断档”判断和值班页都把不带时区的当世界时（#3880）。
        newest = await message_store.list_messages(groups=groups, newest_first=True, limit=1)
        return business_aware(newest[0].occurred_at) if newest else None

    latest_message_at = await latest_at()
    from backend.modules.platform.agent_runtime.public import review_todo_store

    pending_reviews = await review_todo_store.count_reviews(review_todo_store.WECHAT, statuses=["pending"])
    group_latest: dict[str, str | None] = {}
    for group_name in dict.fromkeys(
        name for binding in bindings_in_digest_order() for name in binding.runtime_spec.group_names
    ):
        group_latest[group_name] = _iso(await latest_at([group_name]))
    overdue = await _overdue_wechat_messages(group_latest)
    latest_ingest = _load_latest_wecom_archive_ingest_run()
    build_growth_images = supervisor_policy().build_growth_daily_image_digest
    return {
        "latest_message_at": _iso(latest_message_at),
        "pending_reviews": int(pending_reviews),
        "overdue_message_ids": overdue,
        "groups": group_latest,
        "latest_wecom_archive_ingest_run": latest_ingest,
        "growth_daily_images": await build_growth_images(db, latest_ingest=latest_ingest) if build_growth_images else {},
    }


async def build_supervisor_health_snapshot(db: AsyncSession | None) -> dict[str, Any]:
    now = datetime.now()
    now_utc = datetime.now(timezone.utc)
    alerts: list[dict[str, Any]] = []

    bindings = bindings_in_digest_order()
    wechat_enabled = bool(bindings)
    wechat_ops = await _build_wechat_ops_digest(db) if wechat_enabled else {}
    group_agents = await _build_group_agents_digest(db) if wechat_enabled else {}
    image_chains = await _build_image_chains_digest(db) if wechat_enabled else {}

    latest_ingest = wechat_ops.get("latest_wecom_archive_ingest_run") or {}
    latest_ingest_at = _ingest_time(latest_ingest)
    stale_minutes = (now_utc - latest_ingest_at).total_seconds() / 60 if latest_ingest_at is not None else None

    if wechat_enabled and _is_work_hours(now):
        pipeline_stale = latest_ingest_at is None or (
            stale_minutes is not None and stale_minutes >= SUPERVISOR_CRITICAL_PIPELINE_STALE_MINUTES
        )
        ingest_probe_unavailable = bool(latest_ingest.get("error"))
        latest_message_at = _parse_iso_datetime(wechat_ops.get("latest_message_at"))
        if latest_message_at is not None and latest_message_at.tzinfo is None:
            latest_message_at = latest_message_at.replace(tzinfo=timezone.utc)
        message_gap = False
        if latest_message_at is None:
            message_gap = True
        else:
            message_gap = (
                (now_utc - latest_message_at.astimezone(timezone.utc)).total_seconds() / 60
                >= SUPERVISOR_MESSAGE_GAP_ALERT_MINUTES
            )
        if (
            pipeline_stale
            and message_gap
            and not ingest_probe_unavailable
        ):
            alerts.append(
                {
                    "severity": "critical",
                    "module": "wechat_ops",
                    "title": "疑似微信掉线",
                    "message": (
                        "工作时段长时间无新消息，且企业微信定时采集已停更，疑似微信掉线；请检查云主机上的企微会话存档采集入库。"
                        if latest_ingest_at
                        else "工作时段长时间无新消息，且企业微信定时采集没有最近运行记录，疑似微信掉线；请检查云主机上的企微会话存档采集入库。"
                    ),
                    "detected_at": _iso(latest_message_at) or _iso(latest_ingest_at) or _iso(now),
                }
            )
        elif pipeline_stale and not ingest_probe_unavailable:
            alerts.append(
                {
                    "severity": "critical",
                    "module": "wechat_ops",
                    "title": "微信主链停更",
                    "message": (
                        "企业微信定时采集长时间没有更新，疑似主链停住。"
                        if latest_ingest_at
                        else "企业微信定时采集当前没有任何最近运行记录。"
                    ),
                    "detected_at": _iso(latest_ingest_at) or _iso(now),
                }
            )
        elif (
            latest_message_at is None
            and not ingest_probe_unavailable
        ):
            alerts.append(
                {
                    "severity": "critical",
                    "module": "wechat_ops",
                    "title": "微信链异常",
                    "message": "工作时段内没有检测到任何最近消息，疑似微信掉线；请检查云主机上的企微会话存档采集入库。",
                    "detected_at": _iso(now),
                }
            )

    if latest_ingest.get("finished_at") and not latest_ingest.get("ok"):
        alerts.append(
            {
                "severity": "critical",
                "module": "wechat_ops",
                "title": "企微解密刷新失败",
                "message": _plain_failure_message(
                    latest_ingest.get("run_error"), fallback="企微解密刷新失败，请查看健康证据里的失败详情。",
                ),
                "detected_at": _iso(latest_ingest_at) or _iso(now),
            }
        )

    growth_daily_images = wechat_ops.get("growth_daily_images") or {}
    if bool(growth_daily_images.get("should_alert")):
        alerts.append(
            {
                "severity": "warning",
                "module": "wechat_ops",
                "title": "生长群今日图片未入库",
                "message": str(
                    growth_daily_images.get("message")
                    or "生长群按规则每日应有图，但今天图片还没有进入解密或图片链。"
                ),
                "detected_at": growth_daily_images.get("settle_after") or _iso(now),
            }
        )

    # 群消息超时没读完不在这里报一般告警：它是“群消息没读完”异常，由系统问题同步按 overdue_message_ids 报（所有者 12-07）。

    if int(wechat_ops.get("pending_reviews") or 0) >= SUPERVISOR_PENDING_REVIEW_WARNING_THRESHOLD:
        alerts.append(
            {
                "severity": "warning",
                "module": "wechat_ops",
                "title": "待审消息堆积",
                "message": f"当前待人工复核消息已到 {int(wechat_ops.get('pending_reviews') or 0)} 条，需要人工处理。",
                "detected_at": _iso(now),
            }
        )

    for agent_name in group_agents.get("blocked_agents") or []:
        agent_payload = (group_agents.get("agents") or {}).get(agent_name) or {}
        alerts.append(
            {
                "severity": "critical",
                "module": agent_name,
                "title": _group_agent_alert_title(agent_name, agent_payload),
                "message": _group_agent_alert_message(agent_payload),
                "detected_at": agent_payload.get("oldest_pending_at") or _iso(now),
            }
        )

    for agent_name in image_chains.get("error_agents") or []:
        agent_payload = (image_chains.get("agents") or {}).get(agent_name) or {}
        alerts.append(
            {
                "severity": "critical",
                "module": agent_name,
                "title": f"{SUPERVISOR_IMAGE_CHAIN_LABELS.get(agent_name, agent_name)}异常",
                "message": _plain_failure_message(agent_payload.get("summary"), fallback="图片链异常"),
                "detected_at": agent_payload.get("oldest_issue_at") or _iso(now),
            }
        )

    for agent_name in image_chains.get("warning_agents") or []:
        agent_payload = (image_chains.get("agents") or {}).get(agent_name) or {}
        alerts.append(
            {
                "severity": "warning",
                "module": agent_name,
                "title": f"{SUPERVISOR_IMAGE_CHAIN_LABELS.get(agent_name, agent_name)}待关注",
                "message": _plain_failure_message(agent_payload.get("summary"), fallback="图片链待关注"),
                "detected_at": agent_payload.get("oldest_issue_at") or _iso(now),
            }
        )

    overall_status = "ok"
    if any(item.get("severity") == "critical" for item in alerts):
        overall_status = "critical"
    elif alerts:
        overall_status = "warning"

    payload = {
        "overall_status": overall_status,
        "generated_at": _iso(now),
        "status_text": _status_text(overall_status, alerts),
        "alerts": alerts,
        "checks": {"wechat_ops": wechat_ops} if wechat_enabled else {},
        "module_digests": {
            "wechat_ops": {"latest_message_at": wechat_ops.get("latest_message_at")},
            "group_agents": {
                "status": group_agents.get("status"),
                "summary": group_agents.get("summary"),
                "agents": {
                    name: _compact_group_agent_for_snapshot(payload)
                    for name, payload in (group_agents.get("agents") or {}).items()
                },
            },
        } if wechat_enabled else {},
    }
    payload["health_coverage"] = await build_supervisor_health_coverage(
        db, payload, latest_wecom_ingest_loader=_load_latest_wecom_archive_ingest_run)
    return payload


SUPERVISOR_HEALTH_SNAPSHOT_CACHE_KEY = "supervisor_health_snapshot"


async def _log_snapshot_refresh_error(exc: Exception) -> None:
    try:
        erp = ErpClient.from_settings()
        try:
            await erp.insert("Error Log", {"method": "运行快照刷新失败", "error": _trim_text(repr(exc), limit=4000)})
        finally:
            await erp.close()
    except Exception:
        logger.exception("failed to write ERPNext error log for supervisor snapshot refresh")


async def read_latest_supervisor_health_snapshot() -> dict[str, Any]:
    """Read the latest persisted snapshot without creating or refreshing one."""

    from backend.kernel.runtime.public import read_shared_cache

    stored = read_shared_cache(SUPERVISOR_HEALTH_SNAPSHOT_CACHE_KEY)
    if stored is not None and isinstance(stored[0], dict):
        return {**stored[0], "generated_at": business_iso(stored[1], naive="utc")}
    return {
        "overall_status": "warning",
        "generated_at": None,
        "status_text": "总监健康快照尚未生成，后台健康任务会自动刷新。",
        "alerts": [],  # 没有快照不算告警：没装健康任务的公司永远等不到它，门牌会一直黄着
        "checks": {},
        "module_digests": {},
        "health_coverage": [],
    }


async def refresh_supervisor_health_snapshot(*, db: AsyncSession | None = None) -> dict[str, Any]:
    from backend.kernel.runtime.public import write_shared_cache

    try:
        payload = await build_supervisor_health_snapshot(db)
    except Exception as exc:
        logger.exception("failed to refresh supervisor health snapshot")
        await _log_snapshot_refresh_error(exc)
        # 本轮没算成：沿用最近一份，另挂一条“刷新失败”；不写回缓存，系统问题同步据此只开不关。
        cached = await read_latest_supervisor_health_snapshot()
        alerts = [*cached["alerts"], {
            "severity": "warning",
            "module": "supervisor",
            "title": "总监健康快照刷新失败",
            "message": f"本轮健康快照刷新失败，已沿用最近一次快照：{_trim_text(exc, limit=160)}",
            "detected_at": _iso(utc_now()),
        }]
        overall = "critical" if any(item.get("severity") == "critical" for item in alerts) else "warning"
        return {**cached, "alerts": alerts, "overall_status": overall, "status_text": _status_text(overall, alerts)}
    return {**payload, "generated_at": write_shared_cache(SUPERVISOR_HEALTH_SNAPSHOT_CACHE_KEY, payload)}


async def _run_supervisor_health_tick() -> None:
    snapshot = await refresh_supervisor_health_snapshot()
    # 系统自己出的问题（故障、告警、外部来源、定时任务、排队、规则对不上）整份同步成编号待办上的异常或关注。
    from .system_issues import sync_system_issues

    try:
        await sync_system_issues(snapshot)
    except Exception as exc:
        logger.exception("system issue sync failed: %s", exc)
    from backend.modules.platform.workflow.public import abandon_stale_workflow_runs

    try:
        abandoned = await abandon_stale_workflow_runs(None)
    except Exception as exc:
        logger.warning("stale workflow run sweep failed: %s", exc)
        return
    if abandoned:
        logger.info("stale workflow run sweep closed %d abandoned runs", abandoned)


async def supervisor_health_loop() -> None:
    await asyncio.sleep(15)
    while True:
        try:
            await _run_supervisor_health_tick()
        except Exception as exc:
            logger.exception("Supervisor health loop failed: %s", exc)
        await asyncio.sleep(600 if _is_work_hours() else 3600)


async def get_supervisor_alerts_payload() -> dict[str, Any]:
    snapshot = await read_latest_supervisor_health_snapshot()
    critical_count = sum(1 for item in snapshot.get("alerts") or [] if item.get("severity") == "critical")
    warning_count = sum(1 for item in snapshot.get("alerts") or [] if item.get("severity") == "warning")
    return {
        "overall_status": snapshot.get("overall_status") or "ok",
        "generated_at": snapshot.get("generated_at"),
        "critical_count": critical_count,
        "warning_count": warning_count,
        "alerts": snapshot.get("alerts") or [],
    }


async def run_supervisor_chat(
    *,
    db: AsyncSession | None = None,
    content: str,
    task_id: str | None = None,
    authorization: Any = None,
    session_id: str | None = None,
    bound_user: str = "",
) -> dict[str, Any]:
    """薄转发壳：将企微机器人/外部问答入口无缝转交新版 Agno v3 总管团队（只读、零静默写账）。"""
    del task_id, authorization
    question = str(content or "").strip()
    if not question:
        raise ValueError("问题不能为空")

    from backend.architecture.profile_registry import get_runtime_registry

    try:
        run_team = get_runtime_registry().resolve_capability(
            "platform.agent_interface.read",
            "run_supervisor_team_reply",
        )
    except Exception as exc:
        raise ValueError("当前部署未配置总监问答能力") from exc

    reply_text = await run_team(
        question,
        db=db,
        session_id=session_id,
        **({"user_id": "wecom:" + bound_user, "claims": {
            "erpnext_user": bound_user, "credential_kind": "wecom",
            "verified_company": settings.erpnext_company,
        }} if bound_user else {}),
    )
    return {
        "assistant_message": {
            "id": 0,
            "role": "assistant",
            "content": str(reply_text or "").strip() or "结论：总管没有返回有效回答。",
        }
    }
