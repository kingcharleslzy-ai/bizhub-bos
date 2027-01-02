"""账本主动发消息的后端内部投递口、只读告警副本与微信配对绑定（议题 #5517）。"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request

from backend.config import settings
from backend.kernel.runtime.business_year import business_iso
from backend.modules.platform.source_ingress.public import (
    WorktoolBridgeClient,
    WorktoolBridgeError,
    worktool_title_is_wechat_target,
)
from backend.timeutils import utc_now
from .clawbot_supervisor_service import build_brief_text
from .supervisor_policy import supervisor_policy
from .supervisor_worktool_send_service import send_and_record_worktool_text, worktool_failure_status

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/internal/outbound", tags=["internal-outbound"])


def runtime_alert_snapshot_path() -> Path:
    return Path(settings.deploy_path("state", "runtime_alert_snapshot.json")).expanduser()


def write_runtime_alert_snapshot(*, enabled: bool, recipients: list[dict[str, Any]]) -> dict[str, Any]:
    clean = [{"user": str(r.get("user") or ""), "name": str(r.get("name") or ""), "wechat_title": str(r.get("wechat_title") or "")}
             for r in recipients if isinstance(r, dict) and worktool_title_is_wechat_target(r.get("wechat_title"))]
    payload = {"version": 1, "updated_at": business_iso(utc_now(), naive="utc"), "enabled": bool(enabled), "recipients": clean}
    path = runtime_alert_snapshot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)
    return payload


def read_runtime_alert_snapshot() -> dict[str, Any] | None:
    try:
        data = json.loads(runtime_alert_snapshot_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


async def _require_erpnext_nonce(request: Request) -> None:
    nonce = str(request.headers.get("X-BizHub-Internal-Nonce") or "").strip()
    base = str(settings.erpnext_base_url or "").strip().rstrip("/")
    if not nonce or not base:
        raise HTTPException(401, "missing internal nonce")
    headers = {"Accept": "application/json", **({"Host": settings.erpnext_site} if settings.erpnext_site else {})}
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.post(f"{base}/api/method/bizhub_erp.outbound_notify.verify_internal_nonce",
                                     headers=headers, json={"nonce": nonce})
        body = resp.json().get("message") if resp.status_code == 200 else None
    except Exception as exc:
        raise HTTPException(503, "unable to verify internal nonce") from exc
    if not isinstance(body, dict) or not body.get("ok"):
        raise HTTPException(401, "invalid or expired internal nonce")


@router.get("/status", dependencies=[Depends(_require_erpnext_nonce)])
async def outbound_status() -> dict[str, Any]:
    from backend.modules.platform.message_operations.public import connector_switch_enabled

    on = bool(settings.worktool_supervisor_send_enabled and connector_switch_enabled("ext:boss_wechat"))
    ready = False
    if on:
        try:
            ready = bool((await WorktoolBridgeClient().check_health()).get("worktoolReady"))
        except Exception:
            ready = False
    return {"connected": ["wechat"] if on else [], "wechat_ready": ready,
            "has_evening": supervisor_policy().build_supervisor_daily_report is not None}


@router.post("/build", dependencies=[Depends(_require_erpnext_nonce)])
async def outbound_build(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    kind = str(payload.get("kind") or "")
    if kind == "attendance":
        p = supervisor_policy()
        if not (p.attendance_module_is_enabled and p.build_morning_attendance_brief_result and p.attendance_module_is_enabled()):
            return {"ready": False, "text": ""}
        try:
            res = await p.build_morning_attendance_brief_result()
        except Exception as exc:
            logger.warning("attendance brief build unavailable: %s", exc)
            return {"ready": False, "text": ""}
        return {"ready": bool(res.ready), "text": res.text}
    if kind in ("morning", "evening"):
        return {"ready": True, "text": await build_brief_text(kind)}
    raise HTTPException(400, f"unsupported brief kind: {kind}")


@router.post("/send", dependencies=[Depends(_require_erpnext_nonce)])
async def outbound_send(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    from backend.modules.platform.message_operations.public import connector_switch_enabled
    from .supervisor_wechat_event_service import _DELIVERY_STATUS, _identity, _subject, find_wechat_events, wechat_event_key

    if not settings.worktool_supervisor_send_enabled or not connector_switch_enabled("ext:boss_wechat"):
        return {"status": "disabled", "message_ids": []}
    due_raw = str(payload.get("due_at") or "").strip()
    due_dt = datetime.fromisoformat(due_raw) if due_raw else None
    meta = {"recipient_user": payload.get("recipient_user") or ""}
    ev, src, sev, rname = payload["event_type"], payload.get("source") or "outbound_notify", payload.get("severity") or "info", payload["recipient_name"]
    ident = _identity(event_type=ev, recipient_name=rname, due_at=due_dt, idempotency_key=payload["idempotency_key"], meta=meta)
    try:
        prior = await find_wechat_events(direction="outbound", event_type=ev, identity=ident, limit=1)
        if prior and prior[0].get("status") == "sent":
            return {"status": "sent", "message_ids": prior[0].get("external_message_ids") or []}
    except Exception:
        pass
    if payload.get("require_ready"):
        try:
            await WorktoolBridgeClient().require_ready()
        except WorktoolBridgeError as exc:
            return {"status": "not_ready", "message_ids": [], "detail": str(exc)}
    key = wechat_event_key(direction="outbound", event_type=ev, severity=sev, source=src, identity=ident)
    subj = _subject(event_type=ev, severity=sev, recipient_name=rname, direction="outbound")
    comm = (lambda st, mids="", err="": {"bizhub_source_key": key, "subject": subj, "recipients": rname,
        "content": (payload.get("recorded") or payload["text"])[:20000], "delivery_status": _DELIVERY_STATUS.get(st, "Error"),
        "message_id": mids[:900], "error": err[:8000]})
    try:
        mids = await send_and_record_worktool_text(
            recipient_name=rname, wechat_title=payload["wechat_title"], text=payload["text"],
            recorded=payload.get("recorded") or None, event_type=ev, source=src, severity=sev,
            due_at=due_dt, meta=meta, idempotency_key=payload["idempotency_key"],
            allow_unrecorded=bool(settings.generic_runtime),
        )
    except WorktoolBridgeError as exc:
        st = worktool_failure_status(exc)
        kind = "not_sent" if st in ("blocked_policy", "failed_bridge_unready", "failed_not_delivered") else "failed"
        return {"status": kind, "message_ids": [], "detail": str(exc), **({"comm": comm(st, err=str(exc))} if settings.generic_runtime else {})}
    return {"status": "sent", "message_ids": mids, **({"comm": comm("sent", ",".join(mids))} if settings.generic_runtime else {})}


@router.post("/snapshot", dependencies=[Depends(_require_erpnext_nonce)])
async def outbound_snapshot(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    snap = write_runtime_alert_snapshot(enabled=bool(payload.get("enabled", True)), recipients=list(payload.get("recipients") or []))
    if settings.worktool_supervisor_send_enabled:
        client = WorktoolBridgeClient()
        for title in payload.get("titles") or []:
            if worktool_title_is_wechat_target(title):
                try:
                    await client.add_whitelist(str(title))
                except Exception:
                    logger.warning("worktool whitelist add failed: %s", title)
        for title in payload.get("remove_titles") or []:
            try:
                await client.remove_whitelist(str(title))
            except Exception:
                logger.warning("worktool whitelist remove failed: %s", title)
    return {"ok": True, "updated_at": snap["updated_at"]}


@router.post("/pair-verify", dependencies=[Depends(_require_erpnext_nonce)])
async def outbound_pair_verify(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """管理员在平板改完备注后真发一条试发：白名单放行、平板找到人并回报送达才算通过。"""
    if not settings.worktool_supervisor_send_enabled:
        return {"ok": False, "message": "发微信通道还没打开，请先启用平板发送"}
    client, remark = WorktoolBridgeClient(), str(payload.get("remark_title") or "").strip()
    try:
        await client.require_ready()
    except WorktoolBridgeError:
        return {"ok": False, "message": "发微信的那台平板现在没连上，连上后再点“发一条试试”"}
    await client.add_whitelist(remark)
    try:
        await client.send_text_and_wait(
            recipient=client.recipient(alias=str(payload.get("user") or remark), title=remark),
            content="已配对成功，之后可以在这里收消息。",
            meta={"source": "wechat_pair", "user": payload.get("user") or ""},
            idempotency_key=f"wechat_pair_verify:{payload.get('code') or ''}:{remark}:{uuid.uuid4().hex[:8]}",
        )
    except WorktoolBridgeError as exc:
        st = worktool_failure_status(exc)
        if st == "failed_bridge_unready":
            return {"ok": False, "message": "发微信的那台平板刚断线了，连上后再试"}
        if st == "failed_delivery_unconfirmed":
            return {"ok": False, "message": "平板半天没回报结果，请看对方微信收到没有；没收到就核对备注后再试"}
        return {"ok": False, "message": f"平板上还没有叫「{remark}」的人，备注改好再试"}
    return {"ok": True, "message": ""}
