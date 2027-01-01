"""Reading one already-exposed original source for the director (bounded, native channel only).

The platform owns the mechanism: the native-channel refusal, the per-kind
dispatch, the "exposed by a successful read in this round" row scan, the
bounded byte read, the sha256 check, handing an image to the SDK sink, and the
bounded PDF page / workbook row window. WeChat message images are read here
because ``wechat_messages`` is a platform table. A deployment adds its own
source kinds as ``OriginalSourceReader`` entries (its tables, its gateways).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.agent_attention.public import fact_payload as _tool_payload


# 群消息：消息口（来源模块 ``message_store``）的一条 ``SourceMessage``。来源模块依赖本模块，
# 读单平台层不直接引用它，经来源模块登记的组合能力取（缺了就报错，不退回老表）。
SourceMessage = Any
_SOURCE_MESSAGE_CAPABILITY = "platform.source_ingress.composition"


def source_message_store() -> Any:
    """消息口：群消息的读、改读单状态、记一句。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability(_SOURCE_MESSAGE_CAPABILITY, "message_store")


def statement_choice(fields):
    # 选页的单另有外查引用，不能把这些引用当作随单整表。
    return "source_sheets" if "source_sheets" in fields else "attachment_refs"


def statement_parts(command):
    """选页和选整件共用随单清单。文件与部件没法一一对应时不能错位认领。"""
    catalog = command.get("evidence", {}).get("source_catalog") or {}
    for key in command.get("source_refs") or ():
        source = catalog.get(key) or {}
        refs, files = source.get("attachment_refs") or [], source.get("source_files") or []
        if len(files) == len(refs):
            for ref, file in zip(refs, files, strict=True):
                yield key, source, {**file, "part_ref": ref}


async def statement_originals(erp, command, *, selected=None):
    """原卡与改选后核账都只用本人本次读到的原件；同名或旧缓存不能代替。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.modules.platform.evidence.public import document_original_files, find_mail_attachment_file, read_evidence_file

    store = source_message_store()
    resolve = get_runtime_registry().resolve_capability
    error = resolve("platform.operations.composition", "LedgerError")
    messages = {}
    for key, source, file in statement_parts(command):
        if selected is not None and file["part_ref"] not in selected:
            continue
        if not file.get("sha256") or not str(file.get("filename") or "").lower().endswith((".xls", ".xlsx", ".xlsm")):
            continue
        try:
            mid = int(source.get("message_id") or 0)
            if key == f"mail:{mid}":
                if key not in messages:
                    messages[key] = await resolve(_SOURCE_MESSAGE_CAPABILITY, "mail_store").get_mail(mid, erp=erp)
                mail = messages[key]
                if not mail or mail.id != mid or mail.external_message_id != source.get("source_message_id"):
                    continue
                matches = [a for a in mail.attachments if a.sha256 == file["sha256"]]
                original = await find_mail_attachment_file(erp, mail, matches[0]) if len(matches) == 1 else None
                if not original:
                    continue
                raw = await read_evidence_file(erp, {**original, "source_sha256": file["sha256"]})
            elif key == f"wechat:{mid}":
                if key not in messages:
                    messages[key] = await store.personal_message(erp, mid)
                message = messages[key]
                if not message or message.id != mid or message.source_message_id != source.get("source_message_id"):
                    continue
                attachments = [] if message.source.get("media") else await document_original_files(erp, "Communication", message.name)
                media = store.original_entry(message, file, attachments)
                if not media:
                    continue
                raw = await store.read_original(erp, "Communication", message.name, media)
            else:
                continue
            yield file, raw
        except (PermissionError, store.OriginalMismatch, error, ValueError, OSError):
            continue


def by_message_time(messages: Iterable[SourceMessage]) -> list[SourceMessage]:
    """按消息时间、消息号排（和老表 ``order_by(wechat_timestamp, id)`` 一样，没时间的排最前）。"""
    return sorted(messages, key=lambda message: (message.wechat_timestamp or datetime.min, int(message.id)))


# 一次交齐的收件：网页直投一次交一组原件，邮件一封就是一件，后面不会再补一句。
_WHOLE_SUBMISSION_CHANNELS = frozenset({"direct", "imap"})


def submitted_whole(message: SourceMessage) -> bool:
    """这条收件是不是一次交齐的（不陪静默、自己成一批）。群消息不是。"""
    return (message.source or {}).get("channel") in _WHOLE_SUBMISSION_CHANNELS


def message_conversation(message: SourceMessage) -> str:
    """这条消息在哪个会话里：通用收件几个渠道共用一个收件组，真正的群（会话）记在来源里；普通群消息就是群名。"""
    source = message.source or {}
    conversation = str(source.get("conversation") or "")
    return f"{message.group_name}|{source.get('channel')}|{conversation}" if conversation else str(message.group_name or "")


def source_conversation_title(message: SourceMessage) -> str:
    """通用收件的这个群在连接器页上叫什么；不是通用收件的群、没起名的回空。"""
    from backend.architecture.profile_registry import get_runtime_registry

    channel, conversation = (str((message.source or {}).get(key) or "") for key in ("channel", "conversation"))
    groups = get_runtime_registry().resolve_capability(_SOURCE_MESSAGE_CAPABILITY, "intake_groups")
    return groups.title(channel, conversation) if conversation else ""


def carries_files(message: SourceMessage) -> bool:
    """收件带的是图片或文件（群里只有文字的消息，原件就是那段话，不算）。"""
    source = message.source or {}
    return bool(source.get("media")) and not any(ref.get("kind") == "text" for ref in source.get("refs") or [])


async def list_messages_on_dates(
    db: AsyncSession, *, groups: Iterable[str], business_dates: Iterable[str],
) -> list[SourceMessage]:
    """这几个群在这几天（消息时间的日期，``YYYY-MM-DD``）的全部群消息，一天一查。"""
    found: list[SourceMessage] = []
    group_names = tuple(groups)
    for text in sorted({str(value) for value in business_dates if value}):
        try:
            day = date.fromisoformat(text)
        except ValueError:
            continue
        start = datetime.combine(day, datetime.min.time())
        found.extend(await list_source_messages(db, groups=group_names, since=start, until=start + timedelta(days=1)))
    return found



async def save_parse_state(message: SourceMessage, parse_status: str, **changes: Any) -> SourceMessage:
    """改读单状态：先改手上这条（同一轮后面接着用它），再写回消息口；写不进去原样往上抛。"""
    message.parse_status = parse_status
    for key, value in changes.items():
        setattr(message, key, value)
    saved = await source_message_store().set_parse_state(int(message.id), parse_status, **changes)
    message.name = saved.name
    message.links = saved.links
    return message


async def load_source_message(db: AsyncSession, message_id: int) -> SourceMessage | None:
    """读一条群消息（从消息口读）。"""
    return await source_message_store().get_message(int(message_id))


async def load_source_messages(db: AsyncSession, message_ids: Iterable[int]) -> dict[int, SourceMessage]:
    """按消息号读几条群消息（同 ``load_source_message``），没有的不在结果里。"""
    ids = {int(value) for value in message_ids}
    return await source_message_store().get_messages(sorted(ids)) if ids else {}


async def list_source_messages(
    db: AsyncSession, *, groups: Iterable[str] | None = None, states: Iterable[str] | None = None,
    since: datetime | None = None, until: datetime | None = None, with_links: bool = False,
) -> list[SourceMessage]:
    """按群、读单状态、消息时间（含 since、不含 until）查群消息，按消息时间、消息号排。"""
    groups = None if groups is None else tuple(groups)
    states = None if states is None else tuple(states)
    found = {
        int(message.id): message
        for message in await source_message_store().list_messages(
            groups=groups, states=states, since=since, until=until, with_links=with_links,
        )
    }

    def matches(message: SourceMessage) -> bool:
        when = message.wechat_timestamp
        return ((groups is None or message.group_name in groups)
                and (states is None or message.parse_status in states)
                and (since is None or (when is not None and when >= since))
                and (until is None or (when is not None and when < until)))

    return by_message_time(message for message in found.values() if matches(message))


@dataclass(frozen=True)
class OriginalSourceReader:
    """One source kind of ``original_source_read``."""

    # async (db, *, params, tool_results, sink, enabled_modules) -> result
    read: Callable[..., Awaitable[dict[str, Any]]]
    # Business tool whose module gate must pass before this kind is read.
    requires_tool: str = ""


# Fixed supervisor budgets for one original-source read: pages / workbook rows
# / text chars per call, raw image and document bytes. One constant block, no
# per-intent dictionaries.
ORIGINAL_SOURCE_PDF_PAGE_WINDOW_MAX = 10
ORIGINAL_SOURCE_EXCEL_ROW_WINDOW_MAX = 200
ORIGINAL_SOURCE_TEXT_CHAR_BUDGET = 24000
ORIGINAL_SOURCE_IMAGE_MAX_BYTES = 15 * 1024 * 1024
ORIGINAL_SOURCE_DOCUMENT_MAX_BYTES = 20 * 1024 * 1024
ORIGINAL_SOURCE_IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".heic", ".heif", ".tiff",
}


def original_source_ok_rows(tool_results: list[dict[str, Any]], tool_name: str) -> list[dict[str, Any]]:
    def _ok_rows_of(result: dict[str, Any]) -> list[dict[str, Any]]:
        if str(result.get("tool") or "") != tool_name or str(result.get("status") or "") != "ok":
            return []
        candidates = result.get("rows")
        return [item for item in candidates if isinstance(item, dict)] if isinstance(candidates, list) else []

    rows: list[dict[str, Any]] = []
    for result in tool_results:
        if not isinstance(result, dict):
            continue
        rows.extend(_ok_rows_of(result))
        # business_tool reads arrive wrapped in the supervisor_data_tools
        # envelope; only its ok sub-results can expose a source id.
        if str(result.get("tool") or "") == "supervisor_data_tools" and str(result.get("status") or "") == "ok":
            for item in result.get("results") or []:
                if isinstance(item, dict):
                    rows.extend(_ok_rows_of(item))
    return rows


def _prior_wechat_detail_exposes(
    tool_results: list[dict[str, Any]], *, message_id: int, image_index: int,
) -> bool:
    for row in original_source_ok_rows(tool_results, "wechat_message_detail"):
        try:
            if int(row.get("message_id")) != message_id:
                continue
            if int(row.get("image_count") or 0) > image_index:
                return True
        except (TypeError, ValueError):
            continue
    return False


def original_source_hash_fields(data: bytes, expected_sha256: str | None) -> dict[str, Any]:
    import hashlib

    observed = hashlib.sha256(data).hexdigest()
    if expected_sha256:
        if observed != str(expected_sha256).strip().lower():
            raise ValueError(
                "original_source_hash_mismatch: 原件内容与已登记 sha256 不一致，本次读取按失败处理，不返回内容。"
            )
        return {
            "sha256": observed,
            "sha256_verified_against_record": True,
            "hash_note": "实际读取字节计算的 sha256 与来源记录一致。",
        }
    return {
        "sha256": observed,
        "sha256_verified_against_record": False,
        "hash_note": "来源记录没有预期哈希；本值是本次实际读取字节的观测版本，不代表历史版本已验证。",
    }


def read_original_file_bytes(path: Path, *, max_bytes: int) -> bytes:
    """The one bounded local read every original-source branch reuses.

    Oversize files are refused by stat before any I/O; the read itself is
    capped at ``max_bytes + 1`` so a file growing between stat and read still
    cannot occupy unbounded memory. The returned bytes are the snapshot every
    hash and every later document parse must use.
    """

    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(
            f"original_source_too_large: 原件 {size} 字节超过单次读取上限 {max_bytes} 字节。"
        )
    with open(path, "rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(
            f"original_source_too_large: 原件读取超过单次上限 {max_bytes} 字节。"
        )
    return data


async def emit_original_image(
    sink: Any,
    *,
    data: bytes,
    mime_type: str,
    source_ref: str,
    hash_fields: dict[str, Any],
    source_suffix: str = "",
) -> None:
    """Hand one verified original image to the SDK-only native output sink.

    The transport view is produced by the shared semantic-overview preparer
    (wxgf/HEVC/HEIF decode, dimension and byte limits, JPEG/PNG only), so the
    model never receives an unsupported or oversized rendering. The durable
    identity stays the original bytes' sha256; the transport is a same-source
    transformation, never presented as the original hash.
    """
    import asyncio
    import base64
    import io
    import tempfile

    from PIL import Image

    from backend.modules.platform.agent_runtime.public import (
        prepare_agent_semantic_overview_local_path,
    )

    if len(data) > ORIGINAL_SOURCE_IMAGE_MAX_BYTES:
        raise ValueError(
            f"original_source_image_too_large: 原图 {len(data)} 字节超过单次读取上限 "
            f"{ORIGINAL_SOURCE_IMAGE_MAX_BYTES} 字节。"
        )
    suffix = str(source_suffix or "").strip().lower()
    if suffix and not suffix.startswith("."):
        suffix = f".{suffix}"
    with tempfile.TemporaryDirectory(prefix="bizhub-original-source-") as tmp_dir:
        # Keep a reliable extension: raw hevc/h265 payloads are only
        # recognized for conversion through their suffix, not magic bytes.
        source = Path(tmp_dir) / f"source{suffix or '.bin'}"
        source.write_bytes(data)
        try:
            prepared = await asyncio.to_thread(
                prepare_agent_semantic_overview_local_path,
                source, output_dir=tmp_dir, output_stem="transport",
            )
        except RuntimeError as exc:
            raise ValueError(
                f"original_source_image_transport_failed: 原图无法解码为可传输格式：{exc}"
            ) from exc
        if prepared and Path(prepared) != source:
            transport_data = Path(prepared).read_bytes()
            transport_mime = "image/jpeg"
        else:
            # Within-limit JPEG/PNG originals pass through unchanged.
            transport_data = data
            transport_mime = (
                mime_type if mime_type in {"image/jpeg", "image/png"} else "image/png"
            )

        def verify() -> None:
            with Image.open(io.BytesIO(transport_data)) as image:
                image.verify()

        await asyncio.to_thread(verify)
    data_url = f"data:{transport_mime};base64," + base64.b64encode(transport_data).decode("ascii")
    await sink({
        "kind": "image",
        "data_url": data_url,
        "mime_type": transport_mime,
        "source_ref": source_ref,
        "sha256": hash_fields["sha256"],
    })


async def _read_wechat_message_image(
    db: AsyncSession,
    *,
    params: dict[str, Any],
    tool_results: list[dict[str, Any]],
    sink: Any,
    enabled_modules: frozenset[str] | None,
) -> dict[str, Any]:
    from backend.modules.platform.evidence.public import resolve_live_media_path_async

    try:
        message_id = int(params.get("message_id"))
        image_index = int(params.get("image_index", 0))
    except (TypeError, ValueError):
        return _tool_payload(
            tool="original_source_read",
            params=params,
            status="error",
            message="wechat_message_image 需要 message_id 和 image_index 两个整数。",
        )
    if image_index < 0:
        return _tool_payload(
            tool="original_source_read", params=params, status="error",
            message="image_index 从 0 开始，不能为负。",
        )
    if not _prior_wechat_detail_exposes(
        tool_results, message_id=message_id, image_index=image_index,
    ):
        return _tool_payload(
            tool="original_source_read",
            params=params,
            status="error",
            message=(
                "该图片尚未在本轮取证中暴露：先用 wechat_message_detail 读到所属消息，"
                "再按其 image_count 内的精确序号读取。"
            ),
        )
    row = await source_message_store().get_message(message_id)
    if row is None:
        return _tool_payload(
            tool="original_source_read", params=params, status="empty",
            message=f"消息 {message_id} 不存在。",
        )
    try:
        paths = json.loads(row.image_paths_json or "[]")
    except (TypeError, ValueError):
        paths = []
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list) or not paths:
        return _tool_payload(
            tool="original_source_read", params=params, status="empty",
            message=f"消息 {message_id} 没有图片文件记录，无法读图。",
        )
    if image_index >= len(paths):
        return _tool_payload(
            tool="original_source_read",
            params=params,
            status="error",
            summary={"message_id": message_id, "image_count": len(paths)},
            message=(
                f"图片序号 {image_index} 不存在（该消息共 {len(paths)} 个图片文件记录）；"
                "缺失即缺失，不会自动改读其它图片。"
            ),
        )
    # Exactly the requested entry: no "first available" scan, no silent
    # substitution of a later image when the first is missing.
    selected = str(paths[image_index] or "").strip()
    resolved = await resolve_live_media_path_async([selected]) if selected else None
    if resolved is None:
        return _tool_payload(
            tool="original_source_read",
            params=params,
            status="empty",
            summary={"source_ref": f"wechat:{message_id}/image/{image_index}"},
            sources=["wechat_messages"],
            message="选定序号的原图当前不可用（本机无缓存且归档解析失败）；这是读取缺口。",
        )
    import asyncio

    data = await asyncio.to_thread(
        read_original_file_bytes, resolved, max_bytes=ORIGINAL_SOURCE_IMAGE_MAX_BYTES,
    )
    source_ref = f"wechat:{message_id}/image/{image_index}"
    hash_fields = original_source_hash_fields(data, None)
    suffix = resolved.suffix.casefold()
    mime_type = {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".bmp": "image/bmp", ".gif": "image/gif",
        ".heic": "image/heic", ".heif": "image/heif", ".tiff": "image/tiff",
    }.get(suffix, "image/jpeg")
    await emit_original_image(
        sink, data=data, mime_type=mime_type, source_ref=source_ref,
        hash_fields=hash_fields, source_suffix=suffix,
    )
    summary = {
        "source_kind": "wechat_message_image",
        "source_ref": source_ref,
        "message_id": message_id,
        "image_index": image_index,
        "file_size": len(data),
        "observation_required": True,
        **hash_fields,
    }
    return _tool_payload(
        tool="original_source_read",
        params=params,
        summary=summary,
        rows=[{key: value for key, value in summary.items() if key != "hash_note"}],
        sources=["wechat_messages"],
        status="ok",
        message=(
            "已交出微信消息第 {} 张原图；finish_query 必须为该 source_ref 提交观察"
            "（model_observation）或明确 gap，不能看过图后静默丢弃。".format(image_index)
        ),
    )


def _resolve_window_bounds(
    start: Any, end: Any, *, limit: int, unit: str, params: dict[str, Any],
) -> tuple[int, int] | dict[str, Any]:
    """Default-fill and hard-validate an inclusive 1-based window.

    Returns the resolved ``(start, end)`` or an error payload: an explicit
    range is validated, never silently widened, and the span cap holds even
    when both endpoints were supplied.
    """

    try:
        if start is None and end is None:
            start, end = 1, limit
        elif start is None:
            start = max(1, int(end) - limit + 1)
            end = int(end)
        elif end is None:
            start = int(start)
            end = start + limit - 1
        else:
            start, end = int(start), int(end)
    except (TypeError, ValueError):
        return _tool_payload(
            tool="original_source_read", params=params, status="error",
            message=f"窗口起止必须是整数（{unit}）。",
        )
    if start < 1 or end < start:
        return _tool_payload(
            tool="original_source_read", params=params, status="error",
            message=f"窗口起止无效：需要 1<=start<=end（收到 {start}..{end}）。",
        )
    if end - start + 1 > limit:
        return _tool_payload(
            tool="original_source_read", params=params, status="error",
            message=(
                f"窗口跨度超过上限：{start}..{end} 共 {end - start + 1} {unit}，"
                f"单次最多 {limit} {unit}；请缩小范围分次读取。"
            ),
        )
    return start, end


async def read_document_window(
    data: bytes,
    *,
    params: dict[str, Any],
    summary: dict[str, Any],
    source_ref: str,
    kind: str,
    sources: list[str],
    sink: Any,
) -> dict[str, Any]:
    """Parse the already-hashed bounded snapshot, never the mutable source.

    The bytes handed in are exactly what the sha256 in ``summary`` was computed
    over; they are written to a throwaway snapshot file for the Owner parsers
    and removed afterwards, so a source replaced mid-read can never yield
    text=B with hash=A.
    """
    import asyncio
    import tempfile

    with tempfile.TemporaryDirectory(prefix="bizhub-original-doc-") as tmp_dir:
        raw_name = str(summary.get("filename") or params.get("filename") or "").strip()
        real_suffix = (Path(raw_name).suffix.casefold() if raw_name else "") or (".pdf" if kind == "pdf" else (".xlsx" if kind == "excel" else ".txt"))
        temp_path = Path(tmp_dir) / f"source{real_suffix}"
        temp_path.write_bytes(data)
        from backend.modules.platform.evidence.public import read_source_file, scanned_page_images

        if kind in {"pdf", "document"}:
            p_start, p_end = params.get("page_start"), params.get("page_end")
            if p_start is None and p_end is None and params.get("page") is not None:
                p_start = p_end = params.get("page")
            bounds = _resolve_window_bounds(p_start, p_end, limit=ORIGINAL_SOURCE_PDF_PAGE_WINDOW_MAX, unit="页", params=params)
            if isinstance(bounds, dict):
                return bounds
            window = {"page_start": bounds[0], "page_end": bounds[1]} if kind == "pdf" else {}
            text, metadata = await asyncio.to_thread(read_source_file, temp_path, filename=temp_path.name, **window)
            # 没有文字的页交页面图，和照片一样自己看：原来只回一句“要人工看图”，整页扫描的合同等于没看到（#5028）。
            pages, unseen = await asyncio.to_thread(scanned_page_images, temp_path, Path(tmp_dir) / "pages", meta=metadata,
                                                    first_page=bounds[0], max_pages=bounds[1] - bounds[0] + 1)
            for number, image in pages:
                await emit_original_image(sink, data=image.read_bytes(), mime_type="image/png" if image.suffix == ".png" else "image/jpeg",
                                          source_ref=f"{source_ref}/page/{number}", hash_fields=summary, source_suffix=image.suffix)
            if pages or unseen:
                summary.update(page_images=[number for number, _ in pages], pages_not_seen=unseen)
            picture_note = "".join((
                f"第 {[number for number, _ in pages]} 页是图（没有或只有几个字），页面图按页附上了，请直接看图。" if pages else "",
                f"第 {unseen} 页是图、这次没看到，别当看过；页数多用 page_start 接着看。" if unseen else "",
            ))
        else:
            r_start, r_end = params.get("row_start"), params.get("row_end")
            if r_start is None and params.get("start_row") is not None:
                r_start = params.get("start_row")
                with_span = str(r_start).lstrip("-").isdigit() and r_end is None
                r_end = int(r_start) + ORIGINAL_SOURCE_EXCEL_ROW_WINDOW_MAX - 1 if with_span else r_end
            bounds = _resolve_window_bounds(r_start, r_end, limit=ORIGINAL_SOURCE_EXCEL_ROW_WINDOW_MAX, unit="行", params=params)
            if isinstance(bounds, dict):
                return bounds
            text, metadata = await asyncio.to_thread(read_source_file, temp_path, filename=temp_path.name,
                                                     sheet=params.get("sheet") or None, row_start=bounds[0], row_end=bounds[1])
    if kind == "document":
        has_text = bool(text.strip())
        summary.update(parser=metadata.get("parser"), text_truncated=len(text) > ORIGINAL_SOURCE_TEXT_CHAR_BUDGET,
                       **({"converted_via": metadata["converted_via"]} if metadata.get("converted_via") else {}))
        return _tool_payload(tool="original_source_read", params=params, summary=summary,
                             rows=[{"source_ref": source_ref, "text": text[:ORIGINAL_SOURCE_TEXT_CHAR_BUDGET]}],
                             sources=sources, status="ok" if has_text or pages else "empty",
                             message=("已返回原件正文摘录。" if has_text else "原件未提取到可见文字。") + picture_note)
    if kind == "pdf":
        # Structured page outcomes decide evidence: page markers and headers
        # surviving in the joined text are never counted as content.
        pages_with_text = [int(item) for item in metadata.get("pages_with_text") or []]
        unavailable_pages = [int(item) for item in metadata.get("unavailable_pages") or []]
        # 扫描页上垫的那几个字不算读到了正文，那几页看页面图。
        has_text = bool(set(pages_with_text) - {int(item) for item in metadata.get("scanned_pages") or []})
        summary.update({
            "page_count": int(metadata.get("page_count") or 0),
            "page_window": metadata.get("page_window") or {},
            "pages_with_text": pages_with_text,
            "pages_without_text": [int(item) for item in metadata.get("pages_without_text") or []],
            "unavailable_pages": unavailable_pages,
            "text_truncated": len(text) > ORIGINAL_SOURCE_TEXT_CHAR_BUDGET,
            **({"preview_error": metadata["preview_error"]} if metadata.get("preview_error") else {}),
        })
        message = "已按页窗口返回 PDF 文本；文字窗口本身就是证据。" if has_text else "这几页没有抽出正文。"
        message += picture_note
        if unavailable_pages:
            message += f"第 {unavailable_pages} 页提取失败，是未读缺口。"
        if summary["page_count"] > bounds[1]:
            message += f"共 {summary['page_count']} 页，这次只看到第 {bounds[1]} 页，后面的用 page_start 接着看。"
        return _tool_payload(
            tool="original_source_read",
            params=params,
            summary=summary,
            rows=[{"source_ref": source_ref, "text": text[:ORIGINAL_SOURCE_TEXT_CHAR_BUDGET]}],
            sources=sources,
            status="ok" if pages_with_text or pages else "empty",
            message=message,
        )
    nonempty_rows = int(metadata.get("returned_nonempty_row_count") or 0)
    anchor_nonempty_rows = int(metadata.get("merged_anchor_nonempty_count") or 0)
    selected_sheet = metadata.get("selected_sheet")
    summary.update({
        "sheet_count": metadata.get("source_sheet_count"),
        "sheets": metadata.get("sheets"),
        "selected_sheet": selected_sheet,
        "sheet_max_row": metadata.get("sheet_max_row"),
        "row_window": metadata.get("row_window") or {},
        "returned_row_count": metadata.get("returned_row_count"),
        "returned_nonempty_row_count": nonempty_rows,
        "rows_beyond_window": metadata.get("rows_beyond_window"),
        "unread_rows_before_window": metadata.get("unread_rows_before_window"),
        "other_sheet_count": metadata.get("other_sheet_count"),
        "preview_truncated": bool(metadata.get("preview_truncated")),
        "merged_range_count": metadata.get("merged_range_count"),
        "merged_anchor_nonempty_count": anchor_nonempty_rows,
        "cells_beyond_column_budget": metadata.get("cells_beyond_column_budget"),
        "text_truncated": len(text) > ORIGINAL_SOURCE_TEXT_CHAR_BUDGET,
        "formula_note": "单元格值是公式源（data_only=False），不是计算结果。",
    })
    if not nonempty_rows and not anchor_nonempty_rows:
        summary["requires_visual"] = True
        return _tool_payload(
            tool="original_source_read",
            params=params,
            summary=summary,
            rows=[{"source_ref": source_ref, "text": text[:ORIGINAL_SOURCE_TEXT_CHAR_BUDGET]}],
            sources=sources,
            status="empty",
            message=(
                f"工作簿 {selected_sheet} 的行窗口内没有非空行"
                f"（窗口 {metadata.get('row_window') or {}}，该 sheet 最大行 "
                f"{metadata.get('sheet_max_row')}）；超过末行不是成功读取的业务内容。"
            ),
        )
    message = "已按行窗口返回工作簿行（真实行号保留）；文字窗口本身就是证据。"
    if not nonempty_rows:
        # The window itself has no standalone non-empty row, but merged
        # anchors intersecting it carry readable content; that is evidence,
        # not an empty sheet.
        message = (
            f"工作簿 {selected_sheet} 的行窗口内没有独立非空行，但保留了与窗口相交的"
            "合并单元格锚点值；锚点备注就是本窗口可读内容，不是空内容。"
        )
    return _tool_payload(
        tool="original_source_read",
        params=params,
        summary=summary,
        rows=[{"source_ref": source_ref, "text": text[:ORIGINAL_SOURCE_TEXT_CHAR_BUDGET]}],
        sources=sources,
        status="ok",
        message=message,
    )


async def _read_todo_attachment(
    db: AsyncSession, *, params: dict[str, Any], tool_results: list[dict[str, Any]],
    sink: Any, enabled_modules: frozenset[str] | None,
) -> dict[str, Any]:
    _ = db, enabled_modules
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.modules.platform.evidence.public import IMAGE_EXTENSIONS, document_original_files, read_evidence_file

    raw_id = str(params.get("source_id") or params.get("todo_name") or params.get("task_id") or "").strip()
    if not raw_id:
        return _tool_payload(tool="original_source_read", params=params, status="error", message="todo_attachment 需要 source_id。")
    try:
        file_index = int(params.get("file_index", 0))
        if file_index < 0:
            raise ValueError
    except (TypeError, ValueError):
        return _tool_payload(tool="original_source_read", params=params, status="error", message="file_index 必须是非负整数。")
    erp = get_runtime_registry().resolve_capability("platform.operations.composition", "ErpClient").from_settings()
    try:
        # “单据类型:编号”（如 Batch:<批号>）看这张单、这块货名下的原件；待办编号的范围名都是小写开头，不会混。
        doctype, _, document = raw_id.partition(":") if raw_id[0].isupper() and ":" in raw_id else ("ToDo", "", raw_id)
        filters = [["bizhub_todo_key" if doctype == "ToDo" and ":" in raw_id else "name", "=", document]]
        todos = await erp.list(doctype, fields=["name", *(["bizhub_todo_key"] if doctype == "ToDo" else [])], filters=filters, live=True)
        if not todos:
            return _tool_payload(tool="original_source_read", params=params, status="empty", message=f"{raw_id} 不存在。")
        todo_name, todo_key = str(todos[0]["name"]), str(todos[0].get("bizhub_todo_key") or "")
        exposed = json.dumps(tool_results, ensure_ascii=False, default=str)
        if todo_name not in exposed and (not todo_key or todo_key not in exposed):
            return _tool_payload(tool="original_source_read", params=params, status="error", message="该待办尚未在本轮取证中暴露。")
        # “File:<编号>”就是那份附件本身，不去找挂在它名下的。
        files = await erp.list("File", fields=["name", "file_name", "file_url", "content_hash", "is_private"], filters=filters,
                               live=True) if doctype == "File" else await document_original_files(erp, doctype, todo_name)
        if not files:
            return _tool_payload(tool="original_source_read", params=params, status="empty", sources=["ERPNext File"],
                                 summary={"todo_name": todo_name, "todo_key": todo_key, "file_count": 0}, message=f"{todo_name} 无附件。")
        if file_index >= len(files):
            return _tool_payload(tool="original_source_read", params=params, status="error",
                                 summary={"todo_name": todo_name, "file_count": len(files)}, message=f"附件序号 {file_index} 超出范围。")
        chosen = files[file_index]
        file_url = str(chosen.get("file_url") or "")
        file_name = str(chosen.get("file_name") or Path(file_url).name or "source.bin")
        data = await read_evidence_file(erp, chosen)
    finally:
        await erp.close()

    source_ref, suffix = f"todo:{todo_name}/file/{file_index}", Path(file_name).suffix.casefold()
    if suffix not in IMAGE_EXTENSIONS and len(data) > ORIGINAL_SOURCE_DOCUMENT_MAX_BYTES:
        raise ValueError(f"original_source_too_large: 原件 {len(data)} 字节超过单次读取上限 {ORIGINAL_SOURCE_DOCUMENT_MAX_BYTES} 字节。")
    expected_hash = str(chosen.get("content_hash") or "").strip().lower()
    if len(expected_hash) == 32:
        import hashlib
        if hashlib.md5(data, usedforsecurity=False).hexdigest() != expected_hash:
            raise ValueError("original_source_hash_mismatch: 原件内容与已登记 MD5 不一致，本次读取按失败处理，不返回内容。")
    hash_fields = original_source_hash_fields(data, expected_hash if len(expected_hash) == 64 else None)
    base_summary = {"source_kind": "todo_attachment", "source_ref": source_ref, "todo_name": todo_name, "todo_key": todo_key,
                    "file_index": file_index, "file_count": len(files), "filename": file_name, "file_size": len(data), **hash_fields}
    if suffix in IMAGE_EXTENSIONS:
        mime = {".png": "image/png", ".webp": "image/webp", ".bmp": "image/bmp", ".gif": "image/gif",
                ".heic": "image/heic", ".heif": "image/heif", ".tiff": "image/tiff"}.get(suffix, "image/jpeg")
        await emit_original_image(sink, data=data, mime_type=mime, source_ref=source_ref, hash_fields=hash_fields, source_suffix=suffix)
        base_summary["observation_required"] = True
        return _tool_payload(tool="original_source_read", params=params, summary=base_summary, sources=["ERPNext File"], status="ok",
                             rows=[{k: v for k, v in base_summary.items() if k != "hash_note"}], message=f"已交出 {todo_name} 图片附件。")
    doc_kind = "pdf" if suffix == ".pdf" else ("excel" if suffix in {".xls", ".xlsx", ".xlsm"} else "document")
    return await read_document_window(data, params=params, summary=base_summary, source_ref=source_ref, kind=doc_kind, sources=["ERPNext File"], sink=sink)


PLATFORM_ORIGINAL_SOURCE_READERS: Mapping[str, OriginalSourceReader] = {
    "wechat_message_image": OriginalSourceReader(
        read=_read_wechat_message_image, requires_tool="wechat_message_detail",
    ),
    "todo_attachment": OriginalSourceReader(
        read=_read_todo_attachment, requires_tool=None,
    ),
}


async def read_original_source(
    db: AsyncSession,
    *,
    params: dict[str, Any],
    tool_results: list[dict[str, Any]],
    native_output_sink: Any = None,
    enabled_modules: frozenset[str] | None = None,
    readers: Mapping[str, OriginalSourceReader] | None = None,
    require_tool: Callable[[str, frozenset[str] | None], None] | None = None,
) -> dict[str, Any]:
    """Read one already-exposed original source through its formal Owner.

    Only the native tool-call channel (Responses API SDK) may carry original
    media: every other dispatch is refused here instead of silently degrading
    to a text-only answer. Source ids must have been exposed by a successful
    business read in the same round; failures and user text never authorize a
    source. ``readers`` are the deployment's own source kinds, added to the
    platform's; ``require_tool`` is the director's module gate.
    """
    if native_output_sink is None:
        return _tool_payload(
            tool="original_source_read",
            params=params,
            status="error",
            message=(
                "original_source_read 只在原生工具调用通道（Responses API SDK）可用；"
                "当前通道不支持原件媒体输出，直接拒绝而不是降级。"
            ),
        )
    kinds = {**PLATFORM_ORIGINAL_SOURCE_READERS, **(readers or {})}
    source_kind = str(params.get("source_kind") or "").strip()
    reader = kinds.get(source_kind)
    if reader is None:
        return _tool_payload(
            tool="original_source_read",
            params=params,
            status="error",
            message=f"source_kind 只支持 {sorted(kinds)}。",
        )
    from backend.modules.platform.evidence.public import SourceFileReadError

    if reader.requires_tool:
        if require_tool is None:
            from .query_contract import require_business_tool as require_tool
        require_tool(reader.requires_tool, enabled_modules)
    try:
        return await reader.read(
            db, params=params, tool_results=tool_results, sink=native_output_sink,
            enabled_modules=enabled_modules,
        )
    except SourceFileReadError as exc:
        # The document Owner's expected read failures (unknown sheet, budget
        # limits, unreadable workbook) are this source's gap, not a crash of
        # the whole round; the model can correct the sheet or name the gap.
        return _tool_payload(
            tool="original_source_read",
            params=params,
            status="error",
            message=f"原件解析失败（{exc}）；这是该来源的读取缺口，请修正参数或明确 gap。",
        )
    except ValueError as exc:
        return _tool_payload(
            tool="original_source_read", params=params, status="error", message=str(exc),
        )
    except OSError as exc:
        return _tool_payload(
            tool="original_source_read",
            params=params,
            status="error",
            message=f"原件读取失败（{type(exc).__name__}）：{exc}；这是读取缺口。",
        )
