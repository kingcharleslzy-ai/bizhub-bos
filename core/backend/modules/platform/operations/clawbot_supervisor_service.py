"""微信私聊问答常驻循环与早晚报正文入口（定时早晚报、考勤、税局、来信已迁至账本定时与通知单，议题 #5517）。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from backend.config import settings
from backend.kernel.runtime.public import repository_root
from backend.modules.platform.agent_attention.public import business_history_session
from backend.modules.platform.source_ingress.public import (
    _is_daily_report_request,
    send_worktool_text_to_recipient,
    worktool_title_is_wechat_target,
)
from .ops_health_contract import BUSINESS_TZ
from .supervisor_policy import supervisor_policy
from .supervisor_service import run_supervisor_chat
from .supervisor_wechat_event_service import (
    _with_erp,
    delivery_identity,
    find_wechat_events,
    list_open_archive_qa,
    mark_archive_qa,
    safe_record_wechat_event,
    safe_update_wechat_event,
)
from .supervisor_worktool_send_service import send_and_record_worktool_text

logger = logging.getLogger(__name__)
REPO_ROOT = repository_root()

ARCHIVE_QA_RETRY_DELAY_SECONDS = 15
ARCHIVE_QA_RETRY_WINDOW_SECONDS = 600
ARCHIVE_QA_RETRY_BATCH_SIZE = 2
ARCHIVE_QA_RESUME_HOURS = 6


def _local_now() -> datetime:
    return datetime.now(BUSINESS_TZ)


class SupervisorBotError(RuntimeError):
    pass


async def build_brief_text(kind: str) -> str:
    policy = supervisor_policy()
    if kind == "evening":
        if policy.build_supervisor_daily_report is None:
            return ""
        return (await policy.build_supervisor_daily_report(title_label="晚报")).text
    if kind == "morning" and policy.build_supervisor_morning_brief is not None:
        return await policy.build_supervisor_morning_brief()
    from .morning_brief import build_generic_morning_brief

    return await build_generic_morning_brief()


async def build_supervisor_wechat_reply(*, content: str) -> dict[str, Any]:
    text = str(content or "").strip()
    outbound_event_type = "outbound_reply"
    extra_meta: dict[str, Any] = {}
    if not text:
        reply = "结论：我没有收到可识别的文本问题。"
    elif _is_daily_report_request(text):
        builder = supervisor_policy().build_supervisor_daily_report
        if builder is None:
            reply = "结论：当前部署未配置总监日报能力。"
            extra_meta = {"status": "unconfigured"}
        else:
            reply = (await builder()).text
        outbound_event_type = "manual_daily_report"
    else:
        async with business_history_session() as session:
            try:
                payload = await asyncio.wait_for(
                    run_supervisor_chat(db=session, content=text),
                    timeout=float(settings.clawbot_reply_timeout_seconds),
                )
                reply = str(payload["assistant_message"]["content"])
            except ValueError as exc:
                if str(exc) != "当前部署未配置总监问答能力":
                    raise
                reply = "结论：当前部署未配置总监问答能力。"
                extra_meta = {"status": "unconfigured"}
    return {"text": reply, "event_type": outbound_event_type, "meta": extra_meta}


def _archive_qa_state_path() -> Path:
    return Path(settings.wecom_supervisor_archive_qa_state_path).expanduser()


def _load_archive_qa_state() -> dict[str, Any]:
    path = _archive_qa_state_path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.exception("failed to load WeCom archive QA state: %s", path)
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_archive_qa_state(state: dict[str, Any]) -> None:
    path = _archive_qa_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _archive_qa_wake_path() -> Path | None:
    path_text = str(settings.wecom_archive_callback_wake_path or "").strip()
    return Path(path_text).expanduser() if path_text else None


def _archive_qa_wake_mtime() -> float:
    path = _archive_qa_wake_path()
    if path is None:
        return 0.0
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _archive_qa_wake_ingest_script_path() -> Path:
    raw = Path(str(settings.wecom_supervisor_archive_qa_wake_ingest_script or "scripts/run_wecom_archive_live_ingest.sh"))
    return raw.expanduser() if raw.is_absolute() else REPO_ROOT / raw


def _run_archive_qa_wake_ingest_sync() -> dict[str, Any]:
    script = _archive_qa_wake_ingest_script_path()
    if not script.exists():
        return {"status": "error", "detail": f"wake ingest script missing: {script}"}
    timeout = max(int(settings.wecom_supervisor_archive_qa_wake_ingest_timeout_seconds or 20), 5)
    try:
        result = subprocess.run(
            [str(script)], cwd=str(REPO_ROOT), env=os.environ.copy(),
            text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {"status": "timeout", "detail": str(exc)}
    detail = (result.stderr or result.stdout or "").strip()
    return {"status": "ok" if result.returncode == 0 else "error", "returncode": result.returncode, "detail": detail[-500:]}


async def _maybe_run_archive_qa_wake_ingest(state: dict[str, Any]) -> dict[str, Any]:
    if not settings.wecom_supervisor_archive_qa_wake_ingest_enabled:
        return state
    marker_mtime = _archive_qa_wake_mtime()
    if marker_mtime <= 0:
        return state
    try:
        last_seen_mtime = float(state.get("last_wake_mtime") or 0)
    except (TypeError, ValueError):
        last_seen_mtime = 0.0
    if marker_mtime <= last_seen_mtime:
        return state
    result = await asyncio.to_thread(_run_archive_qa_wake_ingest_sync)
    now_text = _local_now().isoformat()
    updated = {
        **state,
        "schema_version": "wecom_archive_supervisor_qa_state.v1",
        "last_wake_mtime": marker_mtime,
        "last_wake_ingest_at": now_text,
        "last_wake_ingest_status": result.get("status"),
        "last_wake_ingest_returncode": result.get("returncode"),
    }
    if detail := str(result.get("detail") or "").strip():
        updated["last_wake_ingest_detail"] = detail[-500:]
    if result.get("status") != "ok":
        logger.warning("WeCom archive QA wake ingest did not complete cleanly: %s", result)
    return updated


async def _load_qa_senders() -> dict[str, dict[str, str]]:
    """允许在微信问总管的名单统一读账本 User.social_logins + 角色「BizHub 问总管」。"""
    found = await _with_erp(lambda erp: erp.read_method_get("bizhub_erp.outbound_notify.qa_senders"))
    return found if isinstance(found, dict) else {}


def _archive_qa_target(row: dict[str, Any], senders: dict[str, dict[str, str]]) -> tuple[dict[str, str] | None, str]:
    content = str(row.get("content") or "").strip()
    if not content:
        return None, "empty_text"
    sender_id = str(row.get("sender_id") or "").strip()
    if sender_id in set(settings.wecom_supervisor_archive_qa_to_user_id_list):
        return None, "self_message"
    target = senders.get(sender_id)
    if not target:
        return None, "sender_not_allowed"
    if not worktool_title_is_wechat_target(target.get("wechat_title")):
        return None, "invalid_wechat_title"
    return target, "eligible"


def _archive_qa_error_reason(exc: Exception, *, limit: int = 500) -> str:
    text = " ".join(str(exc or "").split()).strip() or exc.__class__.__name__
    return text if len(text) <= limit else text[:limit]


async def _handle_archive_qa_row(row: dict[str, Any], *, target: dict[str, str]) -> None:
    seq = int(row.get("seq") or 0)
    content = str(row.get("content") or "").strip()
    sender_id = str(row.get("sender_id") or "").strip()
    recipient_name = str(target.get("name") or target.get("user") or target["wechat_title"])
    wechat_title = str(target["wechat_title"])
    try:
        reply_payload = await build_supervisor_wechat_reply(content=content)
    except TimeoutError:
        logger.exception("WeCom archive QA supervisor reply timed out seq=%s", seq)
        reply_payload = {
            "text": "结论：总监这轮查库超时了，未写任何业务表。请稍后重试，或把问题拆短一点。",
            "event_type": "outbound_reply",
            "meta": {"failure": "timeout"},
        }
    except Exception:
        logger.exception("WeCom archive QA supervisor reply failed seq=%s", seq)
        reply_payload = {
            "text": "结论：总监机器人处理失败，未写任何业务表。",
            "event_type": "outbound_reply",
            "meta": {"failure": "exception"},
        }
    text = str(reply_payload.get("text") or "")
    event_type = str(reply_payload.get("event_type") or "outbound_reply")
    reply_key = f"wecom_archive_qa:{seq}:{event_type}"
    try:
        await send_and_record_worktool_text(
            recipient_name=recipient_name,
            wechat_title=wechat_title,
            text=text,
            event_type=event_type,
            source="wecom_archive_qa",
            meta={"wecom_archive_seq": seq, "sender_id": sender_id, "wechat_title": wechat_title,
                  **(reply_payload.get("meta") if isinstance(reply_payload.get("meta"), dict) else {})},
            idempotency_key=reply_key,
        )
    except Exception as exc:
        logger.exception("WeCom archive QA delivery failed seq=%s recipient=%s", seq, recipient_name)
        await safe_record_wechat_event(
            event_type=event_type, direction="outbound", recipient_name=recipient_name,
            status="retry_pending", content=text, source="wecom_archive_qa",
            error=_archive_qa_error_reason(exc), idempotency_key=reply_key,
        )


async def _retry_failed_archive_qa_deliveries(senders: dict[str, dict[str, str]]) -> int:
    now = _local_now()
    rows = await find_wechat_events(
        direction="outbound", source_prefix="wecom_archive_qa",
        since=now - timedelta(seconds=ARCHIVE_QA_RETRY_WINDOW_SECONDS * 2), limit=50,
    )
    by_name = {info.get("name"): info["wechat_title"] for info in senders.values() if info.get("wechat_title")}
    due = [row for row in rows if row["status"] == "retry_pending"]
    retried = 0
    for row in sorted(due, key=lambda item: str(item.get("updated_at") or ""))[:ARCHIVE_QA_RETRY_BATCH_SIZE]:
        created = datetime.fromisoformat(str(row["created_at"])) if row.get("created_at") else now
        updated = datetime.fromisoformat(str(row["updated_at"])) if row.get("updated_at") else now
        if (now - created).total_seconds() > ARCHIVE_QA_RETRY_WINDOW_SECONDS:
            await safe_update_wechat_event(row["id"], status="retry_exhausted")
            continue
        if (now - updated).total_seconds() < ARCHIVE_QA_RETRY_DELAY_SECONDS:
            continue
        rec_name = str(row.get("recipient_name") or "")
        title = by_name.get(rec_name) or (rec_name if worktool_title_is_wechat_target(rec_name) else "")
        if not title:
            await safe_update_wechat_event(row["id"], status="retry_exhausted")
            continue
        try:
            message_ids = await send_worktool_text_to_recipient(
                recipient_name=rec_name, wechat_title=title, content=str(row.get("content") or ""),
                event_type=str(row.get("event_type") or "outbound_reply"),
                meta={"source": "wecom_archive_qa_retry", "retry_of_event_id": row["id"]},
                idempotency_key=f"wecom_archive_qa_retry:{row['id']}:{int(now.timestamp())}",
            )
        except Exception as exc:
            await safe_update_wechat_event(row["id"], status="retry_pending", error=_archive_qa_error_reason(exc))
            continue
        await safe_update_wechat_event(
            row["id"], status="retry_sent", sent_at=_local_now(),
            external_message_ids=[str(message_ids.get("message_id") or "")],
        )
        retried += 1
    return retried


async def _run_archive_qa_tick() -> int:
    senders = await _load_qa_senders()
    try:
        retried = await _retry_failed_archive_qa_deliveries(senders)
        if retried:
            logger.info("WeCom archive supervisor QA delivery retries sent=%s", retried)
    except Exception:
        logger.exception("WeCom archive supervisor QA delivery retry scan failed")
    state = await _maybe_run_archive_qa_wake_ingest(_load_archive_qa_state())
    rows = await list_open_archive_qa(since=_local_now() - timedelta(hours=ARCHIVE_QA_RESUME_HOURS))
    processed = 0
    for row in rows:
        seq = int(row.get("seq") or 0)
        target, reason = _archive_qa_target(row, senders)
        if not target:
            await mark_archive_qa(row["communication"], "Closed")
            state = {**state, "last_seq": seq, "last_reason": reason}
            continue
        reply_key = f"wecom_archive_qa:{seq}:outbound_reply"
        if await find_wechat_events(direction="outbound", identity=delivery_identity(reply_key), limit=1):
            await mark_archive_qa(row["communication"], "Replied")
            continue
        await _handle_archive_qa_row(row, target=target)
        if await find_wechat_events(direction="outbound", identity=delivery_identity(reply_key), limit=1):
            await mark_archive_qa(row["communication"], "Replied")
        processed += 1
        state = {**state, "last_seq": seq, "last_reason": "eligible", "last_processed_seq": seq}
    now_text = _local_now().isoformat()
    state = {**state, "schema_version": "wecom_archive_supervisor_qa_state.v2", "last_check_at": now_text, "updated_at": now_text}
    await asyncio.to_thread(_save_archive_qa_state, state)
    return processed


async def _wecom_archive_qa_loop() -> None:
    from backend.modules.platform.message_operations.public import connector_switch_enabled

    logger.info("WeCom archive supervisor QA loop starting")
    poll_seconds = max(int(settings.wecom_supervisor_archive_qa_poll_seconds or 10), 2)
    last_wake_mtime = _archive_qa_wake_mtime()
    while True:
        try:
            processed = await _run_archive_qa_tick() if connector_switch_enabled("ext:boss_wechat") else 0
            if processed:
                logger.info("WeCom archive supervisor QA processed=%s", processed)
        except Exception:
            logger.exception("WeCom archive supervisor QA loop failed")
            await asyncio.sleep(10)
        deadline = asyncio.get_running_loop().time() + poll_seconds
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                last_wake_mtime = _archive_qa_wake_mtime()
                break
            await asyncio.sleep(min(1.0, remaining))
            current_wake_mtime = _archive_qa_wake_mtime()
            if current_wake_mtime > last_wake_mtime:
                last_wake_mtime = current_wake_mtime
                break


async def run_clawbot_supervisor_bot() -> None:
    """常驻：仅保留企业微信私聊问答循环（收走会话存档，发走 WorkTool）；定时早晚报等已迁至账本。"""
    if not settings.worktool_supervisor_send_enabled:
        raise SupervisorBotError("supervisor WeChat sending is not enabled")
    if not settings.wecom_supervisor_archive_qa_enabled:
        raise SupervisorBotError("WeCom archive supervisor QA is not enabled")
    await _wecom_archive_qa_loop()
