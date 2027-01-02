from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.modules.platform.operations.ops_health_contract import BUSINESS_TZ
from backend.modules.platform.operations.supervisor_wechat_event_service import safe_record_wechat_event, safe_update_wechat_event
from backend.modules.platform.source_ingress.public import (
    WorktoolBridgeError,
    send_worktool_text_to_recipient,
)


def worktool_failure_status(exc: Exception) -> str:
    text = str(exc).lower()
    if "blocked by" in text or "not_allowed" in text:
        return "blocked_policy"
    if "not ready" in text:
        return "failed_bridge_unready"
    if "duplicate send suppressed" in text:
        return "failed_duplicate"
    if "did not deliver to tablet" in text or "execution_result failed" in text:
        return "failed_not_delivered"
    if "timed out" in text:
        return "failed_delivery_unconfirmed"
    return "failed_send"


# 私聊问答回复发不出去时记成“排着重发”（往来记录 Scheduled），由私聊问答循环从往来记录里捡起来重发，重启不丢。


async def send_and_record_worktool_text(
    *,
    recipient_name: str,
    wechat_title: str | None = None,
    text: str,
    event_type: str,
    source: str,
    severity: str = "info",
    due_at: Any | None = None,
    meta: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    recorded: str | None = None,
    allow_unrecorded: bool = False,
) -> list[str]:
    """``recorded``：往来记录里改记这一句。正文带一次性链接时用，员工也看得到往来记录；没记上就不发，免得下一轮查不到又发一遍。"""
    event_id = await safe_record_wechat_event(
        event_type=event_type,
        direction="outbound",
        recipient_name=recipient_name or None,
        severity=severity,
        status="sending",
        content=recorded or text,
        source=source,
        due_at=due_at,
        meta=meta,
        idempotency_key=idempotency_key,
    )
    if recorded and not event_id and not allow_unrecorded:
        raise WorktoolBridgeError("往来记录没写进去，先不发")
    try:
        result = await send_worktool_text_to_recipient(
            recipient_name=recipient_name,
            wechat_title=wechat_title,
            content=text,
            event_type=event_type,
            meta={"source": source, "event_type": event_type, "idempotency_key": idempotency_key},
            idempotency_key=idempotency_key,
        )
    except Exception as exc:
        status = worktool_failure_status(exc) if isinstance(exc, WorktoolBridgeError) else "failed_send"
        if source == "wecom_archive_qa":
            status = "retry_pending"
        await safe_update_wechat_event(event_id, status=status, error=str(exc))
        raise
    message_id = str(result.get("message_id") or "")
    await safe_update_wechat_event(
        event_id,
        status="sent",
        sent_at=datetime.now(BUSINESS_TZ),
        external_message_ids=[message_id] if message_id else [],
    )
    return [message_id] if message_id else []
