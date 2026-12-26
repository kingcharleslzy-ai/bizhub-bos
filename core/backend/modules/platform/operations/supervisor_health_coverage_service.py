from __future__ import annotations

import asyncio
import logging
import json
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from .external_sync_service import build_external_sync_status_payload
from .external_sync_providers import external_sync_sources
from .ops_health_contract import external_sync_sources_to_health_coverage
from backend.modules.platform.source_ingress.public import WorktoolBridgeClient

logger = logging.getLogger(__name__)

CLAWBOT_SUPERVISOR_SERVICE = "bizhub-clawbot-supervisor-bot.service"
WECOM_INGEST_RUNNING_GRACE_SECONDS = 10 * 60
WECOM_ARCHIVE_QA_DEFAULT_STALE_SECONDS = 120
# 微信这几项（私聊问答、平板发送、会话存档收件）每项只在算快照那一刻取一次样，快照 10 分钟一份：
# 平板心跳晚到 15 秒、服务重启那一两秒、收件某一分钟没成，大屏就红 10 分钟，哪怕几秒后就好了。
# 所有者 12-10：“今天在大屏上 偶尔会有几分钟 闪过微信通道异常 今天我看到好几次”（#4104，当天逐个对过快照时刻）。
# 照 Kubernetes 探针 failureThreshold／periodSeconds 的成熟做法：没过的项隔 45 秒再探，连着 3 次都没过才算
# （共 90 秒：盖住每分钟一轮的收件，也盖住发布时服务停的那一分钟），中间有一次过了就算好。真断了照样在这一轮报出来，只晚 90 秒。
WECHAT_CHANNEL_CONFIRM_PROBES = 3
WECHAT_CHANNEL_CONFIRM_INTERVAL_SECONDS = 45
_SETTLED_COVERAGE_STATUSES = {"ok", "disabled"}
_DEDICATED_COVERAGE_ALERT_MODULES = {
    "wechat_ops",
    "growth",
    "processing",
    "trade",
    "external_sync",
    "attendance",
    "logistics",
    "mail",
    "electricity",
}


def _trim_text(value: Any, *, limit: int = 4000) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return text if len(text) <= limit else f"{text[:limit - 1]}..."


def _parse_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _status_word(status: str | None) -> str:
    normalized = str(status or "").strip().lower()
    if normalized in {"ok", "healthy", "success", "imported", "unchanged", "no_waybills"}:
        return "正常"
    if normalized in {"warning", "watch", "unknown", ""}:
        return "需关注"
    return "异常"


def _systemd_unit_state(unit: str) -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["systemctl", "is-active", unit],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1.5,
        )
    except Exception as exc:
        return {"checked": False, "state": "unknown", "error": _trim_text(exc, limit=160)}
    state = str(result.stdout or "").strip() or "unknown"
    return {"checked": True, "state": state, "active": state == "active", "error": _trim_text(result.stderr, limit=160)}


def _wecom_archive_qa_coverage() -> dict[str, Any]:
    if not settings.wecom_supervisor_archive_qa_enabled:
        return {
            "name": "企业微信私聊问答",
            "status": "disabled",
            "detail": "状态：未启用。",
        }
    unit_state = _systemd_unit_state(CLAWBOT_SUPERVISOR_SERVICE)
    if unit_state.get("checked") and not unit_state.get("active"):
        state = unit_state.get("state") or "unknown"
        return {
            "name": "企业微信私聊问答",
            "status": "error",
            "detail": f"状态：异常。说明：后台服务未运行，systemd 状态为 {state}。",
        }
    if not settings.wecom_supervisor_archive_qa_sender_recipients.strip():
        return {
            "name": "企业微信私聊问答",
            "status": "error",
            "detail": "状态：异常。说明：私聊 sender 到发送别名的映射未配置。",
        }
    state_path = Path(settings.wecom_supervisor_archive_qa_state_path).expanduser()
    try:
        state_text = state_path.read_text(encoding="utf-8")
    except OSError:
        return {
            "name": "企业微信私聊问答",
            "status": "warning",
            "detail": "状态：需关注。说明：尚未看到私聊问答游标状态。",
        }
    try:
        state = json.loads(state_text)
    except ValueError:
        state = {}
    if not isinstance(state, dict):
        state = {}
    checked_at = _parse_datetime(state.get("last_check_at") or state.get("updated_at"))
    if checked_at is None:
        return {
            "name": "企业微信私聊问答",
            "status": "warning",
            "detail": "状态：需关注。说明：私聊问答游标时间不可解析。",
        }
    age_seconds = (datetime.now(UTC) - checked_at).total_seconds()
    stale_seconds = max(int(settings.wecom_supervisor_archive_qa_poll_seconds or 10) * 6, WECOM_ARCHIVE_QA_DEFAULT_STALE_SECONDS)
    if age_seconds > stale_seconds:
        return {
            "name": "企业微信私聊问答",
            "status": "warning",
            "detail": f"状态：需关注。说明：私聊问答游标已 {int(age_seconds)} 秒未刷新。",
        }
    return {
        "name": "企业微信私聊问答",
        "status": "ok",
        "detail": f"状态：正常。说明：会话存档私聊收消息为主问答入口，最新游标 seq={state.get('last_seq') or 0}。",
    }


async def _latest_archive_qa_delivery_issue(db: AsyncSession) -> dict[str, Any] | None:
    from .supervisor_wechat_event_service import find_wechat_events

    del db
    for row in await find_wechat_events(direction="outbound", source_prefix="wecom_archive_qa", limit=20):
        status = row["status"]
        if status == "sent":
            return None
        if status != "sending":
            return {
                "event_id": row["id"],
                "status": status,
                "recipient_name": row["recipient_name"],
                "updated_at": row["updated_at"],
            }
    return None


async def _worktool_send_coverage(delivery_issue: dict[str, Any] | None = None) -> dict[str, Any]:
    if not settings.worktool_supervisor_send_enabled:
        return {
            "name": "WorkTool 主动微信发送",
            "status": "disabled",
            "detail": "状态：未启用。主动早晚报和告警不会使用 WorkTool bridge。",
        }
    try:
        payload = await WorktoolBridgeClient().check_health()
    except Exception as exc:
        return {
            "name": "WorkTool 主动微信发送",
            "status": "error",
            "detail": f"状态：异常。说明：bridge /health 读取失败：{_trim_text(exc, limit=120)}。",
        }
    warnings = payload.get("warnings") if isinstance(payload.get("warnings"), list) else []
    if not payload.get("worktoolReady"):
        return {
            "name": "WorkTool 主动微信发送",
            "status": "error",
            "detail": f"状态：异常。说明：平板 WorkTool 未 ready；robot_count={payload.get('robotCount') or 0}。",
        }
    if warnings:
        return {
            "name": "WorkTool 主动微信发送",
            "status": "warning",
            "detail": f"状态：需关注。说明：bridge ready，但有诊断 warning：{'；'.join(str(item) for item in warnings[:3])}。",
        }
    if delivery_issue:
        status = str(delivery_issue.get("status") or "")
        retry_text = "系统会继续重发原答案" if status == "retry_pending" else "请检查目标备注或发送结果"
        return {
            "name": "WorkTool 主动微信发送",
            "status": "warning",
            "detail": f"状态：需关注。说明：bridge 在线，但最近一条总监私聊答案未送达；{retry_text}。",
        }
    return {
        "name": "WorkTool 主动微信发送",
        "status": "ok",
        "detail": "状态：正常。说明：bridge ready，主动早晚报和 runtime 告警可发送。",
    }


def _wecom_ingest_coverage(latest_ingest: dict[str, Any]) -> dict[str, Any]:
    if not latest_ingest:
        return {"name": "企业微信 ingest", "status": "warning", "detail": "尚无企业微信 ingest 运行记录。"}
    status_text = str(latest_ingest.get("status") or "").strip().lower()
    run_id = latest_ingest.get("run_id") or latest_ingest.get("id") or "unknown"
    try:
        error_count = int(latest_ingest.get("error_count") or 0)
    except (TypeError, ValueError):
        error_count = 0
    ok_flag = latest_ingest.get("ok")
    detail = f"最近同步：任务 {run_id}，状态 {_status_word(status_text)}，错误 {error_count} 条。"
    if status_text == "running":
        started_at = _parse_datetime(latest_ingest.get("started_at"))
        if started_at and (datetime.now(UTC) - started_at).total_seconds() <= WECOM_INGEST_RUNNING_GRACE_SECONDS:
            return {"name": "企业微信 ingest", "status": "ok", "detail": detail}
    if latest_ingest.get("error"):
        return {
            "name": "企业微信 ingest",
            "status": "warning",
            "detail": "企业微信 ingest 状态暂时不可读；保留消息时间和下一轮心跳继续判断，不据此认定主链停更。",
        }
    if status_text not in {"", "ok"} or error_count > 0 or ok_flag is False:
        return {"name": "企业微信 ingest", "status": "error", "detail": detail}
    if ok_flag is True or status_text == "ok":
        return {"name": "企业微信 ingest", "status": "ok", "detail": detail}
    return {"name": "企业微信 ingest", "status": "warning", "detail": detail}


def _backend_coverage(snapshot: dict[str, Any]) -> dict[str, Any]:
    overall_status = str(snapshot.get("overall_status") or "ok").strip().lower()
    alerts = [item for item in (snapshot.get("alerts") or []) if isinstance(item, dict)]
    alert_modules = {str(item.get("module") or "").strip() for item in alerts}
    only_dedicated_children = bool(alert_modules) and alert_modules <= _DEDICATED_COVERAGE_ALERT_MODULES
    if overall_status in {"critical", "error", "warning"} and only_dedicated_children:
        return {
            "key": "backend",
            "name": settings.live_target_label,
            "status": "ok",
            "detail": "状态：正常。说明：后端快照和接口可读；下游连接或业务链异常只在对应独立卡片展示，不在后端卡重复计数。",
        }
    return {
        "key": "backend",
        "name": settings.live_target_label,
        "status": overall_status,
        "detail": f"状态：{_status_word(overall_status)}。说明：{snapshot.get('status_text') or '当前主链运行正常。'}",
    }


async def build_supervisor_health_coverage(
    db: AsyncSession,
    snapshot: dict[str, Any],
    *,
    latest_wecom_ingest_loader: Callable[[], dict[str, Any]],
) -> list[dict[str, Any]]:
    wechat_ops = snapshot["checks"].get("wechat_ops")
    group_agents = snapshot["module_digests"].get("group_agents")
    external_sync_coverage = []
    if external_sync_sources():
        try:
            external_sync_payload = await build_external_sync_status_payload(db)
            external_sync_coverage = external_sync_sources_to_health_coverage(external_sync_payload.get("sources") or [])
        except Exception as exc:
            logger.exception("failed to build external sync health coverage")
            external_sync_coverage = [
                {
                    "name": "外部采集中心",
                    "status": "warning",
                    "detail": f"状态：观察。来源：外部采集中心。原因：统一状态读取失败：{_trim_text(exc, limit=120)}。",
                }
            ]
    coverage = [_backend_coverage(snapshot)]
    if wechat_ops is not None:

        async def probe_wechat_channels(ingest: dict[str, Any]) -> list[dict[str, Any]]:
            try:
                archive_qa_delivery_issue = await _latest_archive_qa_delivery_issue(db)
            except Exception:
                logger.exception("failed to read latest archive QA delivery result")
                archive_qa_delivery_issue = None
            return [
                _wecom_archive_qa_coverage(),
                await _worktool_send_coverage(archive_qa_delivery_issue),
                _wecom_ingest_coverage(ingest),
            ]

        wechat_items = await probe_wechat_channels(wechat_ops.get("latest_wecom_archive_ingest_run") or {})
        for _ in range(1, WECHAT_CHANNEL_CONFIRM_PROBES):
            failing = [index for index, item in enumerate(wechat_items)
                       if str(item.get("status") or "") not in _SETTLED_COVERAGE_STATUSES]
            if not failing:
                break
            await asyncio.sleep(WECHAT_CHANNEL_CONFIRM_INTERVAL_SECONDS)
            # 再探时收件状态现读状态文件，不用快照开头那一份。
            fresh = await probe_wechat_channels(latest_wecom_ingest_loader())
            for index in failing:
                wechat_items[index] = fresh[index]
        coverage.extend(wechat_items)
    if group_agents:
        coverage.append({
            "name": "三群 agent" if len(group_agents.get("agents") or {}) == 3 else "已启用群 agent",
            "status": group_agents.get("status") or "unknown",
            "detail": f"状态：{_status_word(group_agents.get('status'))}。说明：{group_agents.get('summary') or '读取自动消费队列和退避状态。'}",
        })
    return [*coverage, *external_sync_coverage]
