"""微信群（企业微信会话存档）渠道：每分钟拉一次新消息，勾上的群走通用收件口。

和企业微信打交道的那几段（组件、拉取、解密、下原图、游标）用 ``wecom_archive_receiver`` 同一份代码；
去重、取不到再补、超时关单、挂附件、交读单都走 ``channel_intake``，和飞书、钉钉一样。
单聊一概不看也不留：存档会带上开通了的那位同事的全部私聊，那不是收件。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from backend.config import settings

from . import channel_intake as intake, intake_groups, message_store as store, wecom_archive_receiver as archive

logger = logging.getLogger(__name__)

CHANNEL = "wecom_archive"
CURSOR_FILE = "wecom-archive-cursor-{}.json"  # 消息序号是各企业各排各的，换了企业编号不能接着上一家的数
_POLL_SECONDS = 60
_BATCH, _BATCHES = 200, 5      # 一轮最多一千条；拉满了就接着拉，不等下一分钟
_group_names: dict[str, str] = {}
_wrong_key = False            # 上次收到的全解不开；解开一条新的才算好


def _open() -> tuple[archive.WeComFinanceSdk, Any]:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    pem = settings.wecom_archive_private_key.encode() or Path(settings.wecom_archive_private_key_path).read_bytes()
    library = (Path(settings.wecom_archive_sdk_lib_path) if settings.wecom_archive_sdk_lib_path
               else archive.official_sdk(Path(settings.deploy_path("data", "wecom-archive-cache"))))
    return (archive.WeComFinanceSdk(library, settings.wecom_archive_corp_id, settings.wecom_archive_secret),
            load_pem_private_key(pem, password=None))


async def run() -> None:
    intake.report(CHANNEL, "connecting")
    sdk, key = await asyncio.to_thread(_open)

    async def fetch(ref: dict[str, Any], index: int) -> tuple[str, bytes]:
        return await _fetch(sdk, ref, index)

    try:
        while True:
            full = await _round(sdk, key, fetch)
            await intake.sweep(CHANNEL, lambda _message: fetch)
            if not full:
                await asyncio.sleep(_POLL_SECONDS)
    except Exception:
        sdk.close()  # 被取消时不关：线程里可能还在用它，进程反正要退
        raise


async def _round(sdk: archive.WeComFinanceSdk, key: Any, fetch: intake.Fetcher) -> bool:
    """拉一轮，返回是不是拉满了。游标只推到处理完的那条：账本一时写不进就停在那里，下一轮接着；重来的靠收件幂等键挡。"""
    global _wrong_key
    path = Path(settings.deploy_path("data", CURSOR_FILE.format(settings.wecom_archive_corp_id)))
    done = int((archive.load_cursor(path) or {}).get("last_seq") or 0)
    try:
        pulled = await asyncio.to_thread(archive.pull_window, sdk, key, start_seq=done, last_seq=done,
                                         limit=_BATCH, new_batches=_BATCHES, timeout=10)
    except RuntimeError as exc:
        # 组件只回一个数字，再直接问一次企业微信，页面才说得清是哪一步没办好。
        _ok, missing = await asyncio.to_thread(archive.check_archive, settings.wecom_archive_corp_id,
                                               settings.wecom_archive_secret)
        raise ConnectionError(missing or f"企业微信这次没给消息，过一会儿再试（{exc}）") from None
    before = done
    try:
        for row in pulled["rows"]:
            await _take(row, fetch)
            done = row["seq"]
        done = pulled["max_seq"]
    finally:
        if done != before:
            archive.save_cursor(path, last_seq=done, floor_seq=None, attempts={}, recall_targets={}, window_start=done)
    _wrong_key = bool(pulled["decrypt_failed"] or _wrong_key) and not pulled["rows"]
    if _wrong_key:
        intake.report(CHANNEL, "error", "收到了消息但解不开：企业微信后台登记的公钥不是这台服务器的，请重新复制登记；"
                      "刚重新登记过的，在群里再发一条就好")
    else:
        intake.report(CHANNEL, "ready")
    return pulled["fetched_count"] >= _BATCH * _BATCHES


async def _take(row: dict[str, Any], fetch: intake.Fetcher) -> None:
    for event in archive.recall_events([row]):
        await store.recall_channel_message(CHANNEL, event["original_wecom_msg_id"],
                                           at=archive.wecom_time_to_beijing(row["msg_time_ms"]))
    room, sender = row["room_id"], row["sender_id"]
    if not room or not sender or row["action"] != "send" or sender.startswith("wb"):  # 单聊、撤回通知、机器人发的
        return
    at = archive.wecom_time_to_beijing(row["msg_time_ms"])
    if room not in _group_names:
        _group_names[room] = await _ask_name(room)
    # 外部联系人只有一串编号，没有名字：照实写“微信用户”。
    shown = "微信用户" if sender.startswith(("wm", "wo")) else sender
    if not intake_groups.seen(CHANNEL, room, name=_group_names[room], sender=shown, at=at):
        return
    try:
        refs, text = _originals(row)
    except (AttributeError, KeyError, TypeError, ValueError):  # 平台给的内容读不懂：跳过这一条，不挡后面的
        logger.warning("wecom archive message %s not understood", row["seq"])
        return
    try:
        close = ""
        try:
            refs = intake.originals_or_text(refs, text)
        except intake.Told as exc:  # 张数太多：这里回不了话，照样留一条，让老板看得到
            refs, close = refs[:intake._MAX_REFS], str(exc)
        message = await intake.admit(intake.ChannelItem(
            channel=CHANNEL, org=settings.wecom_archive_corp_id, app="msgaudit", conversation=room, sender=sender,
            external_id=row["msg_id"], refs=refs, note=text[:4000],
            sent_at=at, sender_name=shown if shown != sender else "", evidence=dict(seq=row["seq"], message_type=row["msg_type"])))
        await intake.finish(message, fetch, close_reason=close)
    except intake.FetchFailed as exc:
        logger.info("wecom archive original not ready: %s", exc)  # 已留收件，补取那一轮再取
    except intake._not_taken() as exc:
        if intake._local_fault(exc):
            raise
        logger.info("wecom archive message not taken: %s", exc)


async def _ask_name(room: str) -> str:
    try:
        return await asyncio.to_thread(archive.internal_group_name, settings.wecom_archive_corp_id,
                                       settings.wecom_archive_secret, room)
    except RuntimeError:
        return ""


def _originals(row: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """文字、图片、文件和图文混排；语音、视频、表情这些不收（和现行规则一样）。"""
    message = row["msg"]
    parts = [(row["msg_type"], message.get(row["msg_type"]) or {})]
    if row["msg_type"] == "mixed":
        parts = [(str(item.get("type")), json.loads(item.get("content") or "{}")) for item in message["mixed"].get("item") or []]
    refs, texts = [], []
    for kind, body in parts:
        if kind == "text":
            texts.append(str(body.get("content") or ""))
        elif kind in {"image", "file"} and body.get("sdkfileid"):
            refs.append(dict(kind=kind, key=body["sdkfileid"], name=str(body.get("filename") or "")[:140],
                             md5=str(body.get("md5sum") or "").lower(), bytes=int(body.get("filesize") or 0)))
    return refs, "\n".join(texts).strip()


async def _fetch(sdk: archive.WeComFinanceSdk, ref: dict[str, Any], index: int) -> tuple[str, bytes]:
    if ref["bytes"] > intake._file_limit():
        raise intake.MediaRefused(intake.too_big(ref["bytes"], ref["name"]))
    with TemporaryDirectory(prefix="wecom-archive-") as folder:
        path = Path(folder, "original")
        try:
            await asyncio.to_thread(sdk.download_media, ref["key"], path, 60)
        except RuntimeError as exc:
            if "ret=10010" in str(exc):
                raise intake.MediaGone("原件过了企业微信的保留期，请重新发送") from None
            raise
        raw = intake._checked(path.read_bytes())
    if ref["md5"] and hashlib.md5(raw, usedforsecurity=False).hexdigest() != ref["md5"]:
        raise RuntimeError("原件没下完整")
    return intake.guess_filename(raw, ref["name"], f"wechat-{index}"), raw
