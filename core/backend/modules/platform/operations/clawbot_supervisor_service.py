from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from datetime import datetime, time, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from backend.config import settings
from backend.kernel.runtime.public import repository_root
from backend.modules.platform.agent_attention.public import business_history_session
from .clawbot_supervisor_brief_state import LOCAL_TZ, due_briefs, local_now
from .mail_watch import watch_mail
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
from backend.modules.platform.source_ingress.public import (
    WorktoolBridgeClient,
    send_worktool_text_to_recipient,
    _is_daily_report_request,
    worktool_recipient_is_policy_allowed,
)

logger = logging.getLogger(__name__)
_MORNING_ATTENDANCE_TASKS: dict[str, asyncio.Task] = {}
# 本进程已办过的定时推送（接收人、种类、应发时刻）；重启后以往来记录为准。
_SCHEDULED_DONE: set[tuple[str, str, datetime]] = set()
REPO_ROOT = repository_root()

ARCHIVE_QA_RETRY_DELAY_SECONDS = 15
ARCHIVE_QA_RETRY_WINDOW_SECONDS = 600
ARCHIVE_QA_RETRY_BATCH_SIZE = 2
# 没答的私聊问题往回捡多久：进程被停（发布、重启）期间进来或答到一半的，重启后在这个时间内都接着答。
ARCHIVE_QA_RESUME_HOURS = 6
MORNING_ATTENDANCE_READY_DEADLINE = time(8, 45)
MORNING_ATTENDANCE_POLL_SECONDS = 15
# 往来记录停在“发送中”多久才当上一个进程没发完、重新发。
SCHEDULED_SENDING_GRACE = timedelta(minutes=15)


class SupervisorBotError(RuntimeError):
    pass


async def _build_brief_text(kind: str) -> str:
    policy = supervisor_policy()
    if kind == "evening":
        return (await policy.build_supervisor_daily_report(title_label="晚报")).text
    if policy.build_supervisor_morning_brief is not None:
        return await policy.build_supervisor_morning_brief()
    from .morning_brief import build_generic_morning_brief

    return await build_generic_morning_brief()


_SCHEDULED_BRIEF_TEXT_LOCK = asyncio.Lock()
_SCHEDULED_BRIEF_TEXT: dict[tuple[str, str], str] = {}


async def _scheduled_brief_text(kind: str, due_at: Any) -> str:
    """同一次定时早报、晚报只做一份，发给每位接收人的原文一样；做不出来下一位再做一次。"""
    key = (kind, due_at.isoformat())
    async with _SCHEDULED_BRIEF_TEXT_LOCK:
        if key not in _SCHEDULED_BRIEF_TEXT:
            text = await _build_brief_text(kind)
            _SCHEDULED_BRIEF_TEXT.clear()  # 只留最近这一次的
            _SCHEDULED_BRIEF_TEXT[key] = text
        return _SCHEDULED_BRIEF_TEXT[key]


async def build_supervisor_wechat_reply(
    *,
    content: str,
) -> dict[str, Any]:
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
            report = await builder()
            reply = report.text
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

    return {
        "text": reply,
        "event_type": outbound_event_type,
        "meta": extra_meta,
    }


def _scheduled_recipient_aliases() -> list[str]:
    allowed = settings.worktool_supervisor_allowed_recipient_alias_list
    return [alias for alias in settings.clawbot_recipient_list or allowed or ["wx-a"] if alias in set(allowed)]


def _parse_archive_qa_sender_recipients(raw: str | None = None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for item in str(raw if raw is not None else settings.wecom_supervisor_archive_qa_sender_recipients or "").split(","):
        entry = item.strip()
        if not entry:
            continue
        if "=" in entry:
            sender_id, recipient_alias = entry.split("=", 1)
        elif ":" in entry:
            sender_id, recipient_alias = entry.split(":", 1)
        else:
            continue
        sender_id = sender_id.strip()
        recipient_alias = recipient_alias.strip()
        if sender_id and recipient_alias:
            mapping[sender_id] = recipient_alias
    return mapping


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
            [str(script)],
            cwd=str(REPO_ROOT),
            env=os.environ.copy(),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {"status": "timeout", "detail": str(exc)}
    detail = (result.stderr or result.stdout or "").strip()
    return {
        "status": "ok" if result.returncode == 0 else "error",
        "returncode": result.returncode,
        "detail": detail[-500:],
    }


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
    now_text = local_now().isoformat()
    updated = {
        **state,
        "schema_version": "wecom_archive_supervisor_qa_state.v1",
        "last_wake_mtime": marker_mtime,
        "last_wake_ingest_at": now_text,
        "last_wake_ingest_status": result.get("status"),
        "last_wake_ingest_returncode": result.get("returncode"),
    }
    detail = str(result.get("detail") or "").strip()
    if detail:
        updated["last_wake_ingest_detail"] = detail[-500:]
    if result.get("status") != "ok":
        logger.warning("WeCom archive QA wake ingest did not complete cleanly: %s", result)
    return updated


def _archive_qa_recipient_for_row(row: dict[str, Any]) -> tuple[str | None, str]:
    # 单聊、文字、发给机器人这三条由存档收件程序收的时候就筛过（只有这种才建私聊问题往来记录）。
    content = str(row.get("content") or "").strip()
    if not content:
        return None, "empty_text"
    sender_id = str(row.get("sender_id") or "").strip()
    if sender_id in set(settings.wecom_supervisor_archive_qa_to_user_id_list):
        return None, "self_message"
    mapping = _parse_archive_qa_sender_recipients()
    recipient = mapping.get(sender_id)
    if not recipient:
        return None, "sender_not_allowed"
    policy_allowed, policy_reason = worktool_recipient_is_policy_allowed(recipient)
    if not policy_allowed:
        return None, f"recipient_not_allowed:{policy_reason}"
    return recipient, "eligible"


async def _handle_archive_qa_row(row: dict[str, Any], *, recipient_name: str) -> None:
    seq = int(row.get("seq") or 0)
    msg_id = str(row.get("msg_id") or "")
    content = str(row.get("content") or "").strip()
    sender_id = str(row.get("sender_id") or "").strip()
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
            text=text,
            event_type=event_type,
            source="wecom_archive_qa",
            meta={
                "wecom_archive_seq": seq,
                "wecom_archive_msg_id": msg_id,
                "sender_id": sender_id,
                **(reply_payload.get("meta") if isinstance(reply_payload.get("meta"), dict) else {}),
            },
            idempotency_key=reply_key,
        )
    except Exception as exc:
        # 发不出去：答案照样记成这一问的回复往来记录（排着重发），问题随后标成已答，不再重答。
        logger.exception("WeCom archive QA delivery failed seq=%s recipient=%s", seq, recipient_name)
        await _record_archive_qa_delivery_failed(
            recipient_name=recipient_name, text=text, event_type=event_type, idempotency_key=reply_key, exc=exc
        )


def _archive_qa_error_reason(exc: Exception, *, limit: int = 500) -> str:
    text = " ".join(str(exc or "").split()).strip()
    if not text:
        text = exc.__class__.__name__
    return text if len(text) <= limit else text[:limit]


async def _record_archive_qa_delivery_failed(
    *, recipient_name: str, text: str, event_type: str, idempotency_key: str, exc: Exception
) -> None:
    # 和发送函数记的是同一条（同键同来源）：已有就更新成“排着重发”，没有就新建，保证“答没答”有据可查。
    await safe_record_wechat_event(
        event_type=event_type,
        direction="outbound",
        recipient_name=recipient_name,
        status="retry_pending",
        content=text,
        source="wecom_archive_qa",
        error=_archive_qa_error_reason(exc),
        idempotency_key=idempotency_key,
    )


async def _retry_failed_archive_qa_deliveries() -> int:
    """发送失败、记成“排着重发”的私聊回复：从往来记录里捡（不靠内存），十分钟内重发，过了改成“重发用完”。"""

    now = local_now()
    rows = await find_wechat_events(direction="outbound", source_prefix="wecom_archive_qa",
                                    since=now - timedelta(seconds=ARCHIVE_QA_RETRY_WINDOW_SECONDS * 2), limit=50)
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
        try:
            message_ids = await send_worktool_text_to_recipient(
                recipient_name=str(row.get("recipient_name") or ""), content=str(row.get("content") or ""),
                event_type=str(row.get("event_type") or "outbound_reply"),
                meta={"source": "wecom_archive_qa_retry", "retry_of_event_id": row["id"]},
                idempotency_key=f"wecom_archive_qa_retry:{row['id']}:{int(now.timestamp())}",
            )
        except Exception as exc:
            await safe_update_wechat_event(row["id"], status="retry_pending", error=_archive_qa_error_reason(exc))
            continue
        await safe_update_wechat_event(row["id"], status="retry_sent", sent_at=local_now(),
                                       external_message_ids=[str(message_ids.get("message_id") or "")])
        retried += 1
    return retried


async def _run_archive_qa_tick() -> int:
    """捡还没答的私聊问题（往来记录状态 Open）挨个答；答完记 Replied、不用答的记 Closed。

    “答没答”只看往来记录，不看内存和本地游标：发布或重启时答到一半的，重启后仍是 Open，接着答。
    """

    try:
        retried = await _retry_failed_archive_qa_deliveries()
        if retried:
            logger.info("WeCom archive supervisor QA delivery retries sent=%s", retried)
    except Exception:
        logger.exception("WeCom archive supervisor QA delivery retry scan failed")
    state = await _maybe_run_archive_qa_wake_ingest(_load_archive_qa_state())
    rows = await list_open_archive_qa(since=local_now() - timedelta(hours=ARCHIVE_QA_RESUME_HOURS))
    processed = 0
    for row in rows:
        seq = int(row.get("seq") or 0)
        recipient, reason = _archive_qa_recipient_for_row(row)
        if not recipient:
            await mark_archive_qa(row["communication"], "Closed")
            state = {**state, "last_seq": seq, "last_reason": reason}
            continue
        reply_key = f"wecom_archive_qa:{seq}:outbound_reply"
        if await find_wechat_events(direction="outbound", identity=delivery_identity(reply_key), limit=1):
            # 回复已记下（上一个进程答完、还没来得及标记就停了），不重答；没送到的由上面的重发捡。
            await mark_archive_qa(row["communication"], "Replied")
            continue
        await _handle_archive_qa_row(row, recipient_name=recipient)
        if await find_wechat_events(direction="outbound", identity=delivery_identity(reply_key), limit=1):
            await mark_archive_qa(row["communication"], "Replied")
        processed += 1
        state = {**state, "last_seq": seq, "last_reason": "eligible", "last_processed_seq": seq}
    now_text = local_now().isoformat()
    state = {**state, "schema_version": "wecom_archive_supervisor_qa_state.v2", "last_check_at": now_text,
             "updated_at": now_text}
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


def _brief_is_configured(kind: str) -> bool:
    return kind == "morning" or supervisor_policy().build_supervisor_daily_report is not None


async def _scheduled_status(event_type: str, *, recipient_name: str, due_at: datetime) -> str:
    """这一次定时推送在往来记录里的状态；没记过、或停在“发送中”太久（进程被停）返回空，可以（重新）发。"""

    from .supervisor_wechat_event_service import due_identity

    rows = await find_wechat_events(
        direction="outbound", event_type=event_type,
        identity=due_identity(event_type, recipient_name, due_at), limit=1,
    )
    if not rows:
        return ""
    updated = datetime.fromisoformat(str(rows[0]["updated_at"] or rows[0]["created_at"]))
    stale = rows[0]["status"] == "sending" and local_now() - updated > SCHEDULED_SENDING_GRACE
    return "" if stale else rows[0]["status"]


async def _send_brief(*, recipient_name: str, kind: str, due_at: datetime) -> None:
    text = await _scheduled_brief_text(kind, due_at)
    message_ids = await send_and_record_worktool_text(
        recipient_name=recipient_name,
        text=text,
        event_type=f"{kind}_brief",
        source="scheduled_brief",
        due_at=due_at,
        meta={"brief_kind": kind},
        idempotency_key=f"scheduled_brief:{recipient_name}:{kind}:{due_at.isoformat()}",
    )
    logger.info("supervisor scheduled brief sent recipient=%s kind=%s message_count=%s",
                recipient_name, kind, len(message_ids))


def _schedule_morning_attendance_followup(*, recipient_name: str, due_at: datetime) -> None:
    policy = supervisor_policy()
    if policy.attendance_module_is_enabled is None or policy.build_morning_attendance_brief_result is None:
        return
    if not policy.attendance_module_is_enabled():
        return
    task_key = f"{recipient_name}:{due_at.isoformat()}"
    existing = _MORNING_ATTENDANCE_TASKS.get(task_key)
    if existing is not None and not existing.done():
        return
    task = asyncio.create_task(_send_morning_attendance_followup(recipient_name=recipient_name, due_at=due_at))
    _MORNING_ATTENDANCE_TASKS[task_key] = task

    def _cleanup(completed: asyncio.Task) -> None:
        if _MORNING_ATTENDANCE_TASKS.get(task_key) is completed:
            _MORNING_ATTENDANCE_TASKS.pop(task_key, None)

    task.add_done_callback(_cleanup)


async def _send_morning_attendance_followup(*, recipient_name: str, due_at: datetime) -> None:
    """早报后跟一条考勤条：打卡没齐就等到截止时刻再发；没发成下一轮再来，发成了才算办过。"""

    done_key = (recipient_name, "morning_attendance", due_at)
    try:
        if await _scheduled_status("morning_attendance", recipient_name=recipient_name, due_at=due_at) != "sent":
            target_date = due_at.astimezone(LOCAL_TZ).date()
            deadline = datetime.combine(target_date, MORNING_ATTENDANCE_READY_DEADLINE, tzinfo=LOCAL_TZ)
            while True:
                result = await supervisor_policy().build_morning_attendance_brief_result(target_date=target_date)
                now = local_now()
                if result.ready or now >= deadline:
                    break
                await asyncio.sleep(min(MORNING_ATTENDANCE_POLL_SECONDS, max((deadline - now).total_seconds(), 0)))
            await send_and_record_worktool_text(
                recipient_name=recipient_name,
                text=result.text,
                event_type="morning_attendance",
                source="scheduled_brief",
                severity="info" if result.ready else "warning",
                due_at=due_at,
                meta={"brief_kind": "morning_attendance", "attendance_ready": result.ready,
                      "ready_deadline": deadline.isoformat()},
                idempotency_key=f"scheduled_brief:{recipient_name}:morning_attendance:{due_at.isoformat()}",
            )
        _SCHEDULED_DONE.add(done_key)
    except Exception:
        logger.exception("supervisor morning attendance follow-up failed recipient=%s", recipient_name)


async def _run_scheduled_brief_tick() -> None:
    from backend.modules.platform.message_operations.public import connector_switch_enabled

    if not connector_switch_enabled("daily_brief_push_enabled") or not connector_switch_enabled("ext:boss_wechat"):
        return
    due_items = [item for item in due_briefs(local_now()) if _brief_is_configured(item[0])]
    if not due_items:
        return
    # If the service was down earlier today, do not dump several missed briefs
    # at once. The current due brief is the only proactive candidate.
    kind, due_at = max(due_items, key=lambda item: item[1])
    for recipient_name in _scheduled_recipient_aliases():
        attendance_key = (recipient_name, "morning_attendance", due_at)
        if (recipient_name, kind, due_at) not in _SCHEDULED_DONE:
            status = await _scheduled_status(f"{kind}_brief", recipient_name=recipient_name, due_at=due_at)
            if status == "sending":
                continue
            _SCHEDULED_DONE.add((recipient_name, kind, due_at))  # 一次定时只发一回，失败不自动重发
            if not status:
                try:
                    await _send_brief(recipient_name=recipient_name, kind=kind, due_at=due_at)
                    status = "sent"
                except Exception:
                    logger.exception("supervisor scheduled brief failed recipient=%s kind=%s", recipient_name, kind)
            if status != "sent":
                _SCHEDULED_DONE.add(attendance_key)  # 早报没发成，考勤条也不跟
        if kind == "morning" and attendance_key not in _SCHEDULED_DONE:
            _schedule_morning_attendance_followup(recipient_name=recipient_name, due_at=due_at)


async def _tell_boss(kind: str, ref: str, text: str, recorded: str, link: str = "") -> bool:
    """跟早报同一份接收人，一句一人只发一回，都有着落了回 True。平板没连上就先不动，连上再发；确定没发出去的隔十分钟补发；
    发到一半重启的马上再发（微信桥十分钟内认得同一句，收过的会挡下）；别的说不准送没送到，不重发。"""
    told = bool(recipients := _scheduled_recipient_aliases())
    for recipient_name in recipients:
        key = f"{kind}:{recipient_name}:{ref}"
        try:
            old = await find_wechat_events(direction="outbound", identity=delivery_identity(key), limit=1)
            status = old[0]["status"] if old else ""
            ago = local_now() - datetime.fromisoformat(old[0]["updated_at"]) if old else timedelta.max
            if not status or status == "sending" and ago < timedelta(minutes=8) or status == "not_sent" and ago > timedelta(minutes=10):
                await WorktoolBridgeClient().require_ready()
                words = text
                if link:  # 微信里的换成不用登录的链接，一人一条
                    words = text.replace(link, await _with_erp(lambda erp: erp.call("bizhub_erp.tax_fetch.code_link", id=ref)))
                await send_and_record_worktool_text(recipient_name=recipient_name, text=words, recorded=recorded, event_type=kind,
                                                    source=kind, idempotency_key=key)
            elif status == "not_sent":
                told = False
        except Exception:  # 一条没发成，别的照发
            told = False
            logger.exception("%s notice failed", kind)
    return told


async def _run_tax_fetch_tick() -> None:
    """账本取税票要跟老板说的话（填验证码、结果、换钥匙）照原样发到老板微信。"""
    from backend.modules.platform.message_operations.public import connector_switch_enabled
    from .external_sync_service import tax_fetch_status

    if not connector_switch_enabled("ext:boss_wechat"):
        return
    for line in (await tax_fetch_status()).get("say") or []:
        await _tell_boss("tax_fetch", line["id"], line["text"], line["text"], line.get("link") or "")


async def _scheduled_brief_loop() -> None:
    logger.info("supervisor scheduled brief loop starting")
    while True:
        try:
            await _run_scheduled_brief_tick()
        except Exception:
            logger.exception("supervisor scheduled brief loop tick failed")
        try:
            await _run_tax_fetch_tick()
        except Exception:
            logger.exception("tax fetch notice failed")
        try:
            await watch_mail(partial(_tell_boss, "mail_watch"))
        except Exception:
            logger.exception("mail watch failed")
        await asyncio.sleep(max(int(settings.clawbot_scheduled_brief_poll_seconds), 10))


async def run_clawbot_supervisor_bot() -> None:
    """常驻：定时早晚报、考勤条，和企业微信私聊问答；收走会话存档，发走 WorkTool。"""

    if not settings.worktool_supervisor_send_enabled:
        raise SupervisorBotError("supervisor WeChat sending is not enabled")
    tasks: list[asyncio.Task] = []
    if settings.clawbot_scheduled_briefs_enabled:
        tasks.append(asyncio.create_task(_scheduled_brief_loop()))
    if settings.wecom_supervisor_archive_qa_enabled:
        tasks.append(asyncio.create_task(_wecom_archive_qa_loop()))
    if not tasks:
        raise SupervisorBotError("no supervisor WeChat channel is enabled")
    await asyncio.gather(*tasks)
