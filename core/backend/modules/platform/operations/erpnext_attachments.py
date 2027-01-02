"""ERPNext 单据挂原图（A2）：按单据的来源键找回当初的群图片和原件，交写账口建成 Frappe 私有附件。

- 写账：同模块的记账客户端 ``ErpClient.apply`` 提交前调 ``with_source_attachments``，放得下的图随同一个
  请求交给扩展包 ``bizhub_erp.ledger_apply.apply``，单和图在同一个事务里建成；放不下的、以及重放（已办过）时没挂上的，
  记完账紧接着由 ``finish_source_attachments`` 用扩展包的 ``attach`` 动作分批补上。补挂时账本暂时连不上就照样报
  “暂时不可用”，这笔记账整笔等账本恢复后重来（重来时单据认作已办过，只补缺的图），不会悄悄漏掉。

找图规则（只认来源，不猜）：
1. 来源键或动作声明中的消息引用 ``msg:<编号>``。来源键可能套几层编码，例如
   ``bos:<单据类型>:src:<编码后的来源>``。
2. ERPNext 单据的来源消息栏及群往来记录的正式挂接。
3. 切换前的单据用 ERPNext 私有迁移原档。
群原图交原图读取入口，其他原件也保留原始字节。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable
from urllib.parse import unquote


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

PRODUCTION_DOCUMENTS = ("Production Run", "Processing Task")
CLASSIFICATION_METHOD = "bizhub_erp.files.apply_attachment_classification_batch"
CLASSIFICATION_FIELDS = [
    "name", "file_name", "file_url", "attached_to_doctype", "attached_to_name", "_user_tags", "folder", "bizhub_source_key", "content_hash",
]
CLASSIFICATION_FILTERS = [
    ["is_folder", "=", 0], ["file_name", "not like", "legacy-%.json"], ["file_url", "not like", "%-source-file.json"],
]
# 请求体上限：ERPNext 门口 nginx 50MB；Frappe 普通接口按站点 max_file_size，正式和测试站点都没设，即 25MB。
# 附件转成 base64 放进 JSON 约大三分之一，所以原文件合计压在 12MB（上线约 16MB），单个文件不超过 10MB；
# 超出的不带（新单）或拆到下一批（记完账补挂）。
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_REQUEST_BYTES = 12 * 1024 * 1024
MAX_DOCUMENTS_PER_REQUEST = 20
DOCTYPES = (
    "Sales Invoice", "Purchase Invoice", "Payment Entry", "Sales Order", "VAT Invoice",
    "Purchase Receipt", "Stock Reconciliation", "Stock Entry", "Delivery Note",
)


async def apply_attachment_classifications(erp, items, *, preview):
    """Use the extension's single metadata writer for new and existing attachments."""
    payload = json.dumps({"preview": preview, "items": items}, ensure_ascii=False)
    method = erp.read_method if preview else erp.call
    return await method(CLASSIFICATION_METHOD, payload=payload)


async def classify_existing_attachments(erp, policy, *, preview, batch_size, scope, reviewed_items):
    """从正式读取入口分页归位；先分类，再摘重复挂接，保留合拍判断所需的关联。"""
    if type(preview) is not bool or not 1 <= batch_size <= 500:
        raise ValueError("请提供布尔预览方式和 1 到 500 的批量大小")
    result = {"preview": preview, "scanned": 0, "unchanged": 0, "classified": 0, "detached": 0, "skipped": []}
    if scope not in {"all", "source_fingerprints", "source_labels"}:
        raise ValueError("附件归位范围无效")
    filters = list(CLASSIFICATION_FILTERS)
    if scope != "all":
        result.update(changes=[], fingerprinted=0)
        if scope == "source_fingerprints":
            filters = [["is_folder", "=", 0], ["is_private", "=", 1],
                       ["file_url", "like", "/private/files/legacy/%"], ["content_hash", "is", "not set"]]
        else:
            filters.append(["attached_to_doctype", "in", ["Communication", "Delivery Note"]])
        if not preview:
            if reviewed_items is None:
                raise ValueError("请先预览本批附件归位明细")
            for start in range(0, len(reviewed_items), batch_size):
                batch = reviewed_items[start:start + batch_size]
                expected_op = "fingerprint" if scope == "source_fingerprints" else "classify"
                if any(item["op"] != expected_op for item in batch):
                    raise ValueError("归位操作和预览范围不一致")
                reply = await apply_attachment_classifications(erp, batch, preview=False)
                result["fingerprinted"] += len(reply.get("fingerprints", []))
                result["classified"] += reply["classified"]
                result["skipped"].extend(reply["skipped"])
            return result
    detaches = []
    after = ""

    async def apply(items):
        if items:
            reply = await apply_attachment_classifications(erp, items, preview=preview)
            result["classified"] += reply["classified"]
            result["detached"] += reply["detached"]
            result["skipped"].extend(reply["skipped"])

    while True:
        rows = await erp.read_method("frappe.client.get_list", doctype="File", fields=CLASSIFICATION_FIELDS,
                                     filters=[*filters, ["name", ">", after]],
                                     limit_page_length=batch_size, order_by="name asc")
        if not isinstance(rows, list):
            raise RuntimeError("附件列表返回不完整")
        if not rows:
            break
        after = rows[-1]["name"]
        result["scanned"] += len(rows)
        if scope == "source_fingerprints":
            items = [{"op": "fingerprint", "file": row["name"], "file_url": row["file_url"]} for row in rows]
            reply = await apply_attachment_classifications(erp, items, preview=True)
            hashes = {row["file"]: row["content_hash"] for row in reply.get("fingerprints", [])}
            result["changes"].extend(dict(item, expected_content_hash=hashes[item["file"]])
                                     for item in items if item["file"] in hashes)
            result["fingerprinted"] += len(hashes)
            result["skipped"].extend(reply["skipped"])
            continue
        items = await policy(erp, rows, backfill=True)
        if scope == "source_labels":
            result["changes"].extend(items)
        result["unchanged"] += len(rows) - len(items)
        detaches.extend(item for item in items if item["op"] == "detach_duplicate")
        await apply([item for item in items if item["op"] == "classify"])
    for start in range(0, len(detaches), batch_size):
        await apply(detaches[start:start + batch_size])
    return result


def attachment_classification(file, tags, folder, *, set_parent_image=False):
    current = [tag.strip() for tag in (file.get("_user_tags") or "").split(",") if tag.strip()]
    if current == tags and file.get("folder") == f"Home/{folder}" and not set_parent_image:
        return None
    return {"op": "classify", "file": file["name"], "tags": tags, "folder": folder,
            "set_parent_image": set_parent_image}


async def classify_document_attachments(erp, documents, *, content_hash=None):
    """Apply the active profile's rules to native attachments after their write commits."""
    if not documents:
        return
    try:
        from backend.architecture.profile_registry import get_runtime_registry

        registry = get_runtime_registry()
        capability = "operations.attachment_classification"
        if not any(capability in (module.get("capabilities") or {}).get("provides", ())
                   for module in registry.payload["modules"]):
            return
        policy = registry.resolve_capability(capability, "classify_attachment_rows")
        rows = []
        for kind, names in documents.items():
            rows.extend(await erp.list("File", fields=CLASSIFICATION_FIELDS, live=True, filters=[
                *CLASSIFICATION_FILTERS, *([["content_hash", "=", content_hash]] if content_hash else []), ["attached_to_doctype", "=", kind], ["attached_to_name", "in", sorted(names)],
            ]))
        # Preserve a label deliberately changed on a document in the normal course of work.
        items = await policy(erp, [row for row in rows if not row.get("_user_tags")], backfill=False)
        if items:
            result = await apply_attachment_classifications(
                erp, [{**item, "only_if_untagged": "expected_tags" not in item} for item in items], preview=False,
            )
            if result["skipped"]:
                logger.warning("attachment classification skipped %s files", len(result["skipped"]))
    except Exception:
        logger.warning("attachment classification did not complete", exc_info=True)


_MSG_RE = re.compile(r"(?<![A-Za-z0-9_])msg:(\d+)")
_LEGACY_ROWS = frozenset({"sales_orders", "procurements", "procurement_payments", "sales_payments", "tax_invoices"})
_LEGACY_ALIASES = {"sales:orders": "sales_orders", "sales:payments": "sales_payments",
                   "sales:tax_invoices": "tax_invoices"}


def _ledger():
    from .erpnext_client import ErpClient

    return ErpClient.from_settings()


@dataclass
class SourceRefs:
    """一张单该挂的东西：消息（群图片）、人工上传的原件、邮件附件。"""

    messages: list[int] = field(default_factory=list)
    assets: list[int] = field(default_factory=list)
    mail_attachments: list[int] = field(default_factory=list)
    unresolved_messages: list[int] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.messages or self.assets or self.mail_attachments or self.unresolved_messages)


@dataclass(frozen=True)
class SourceFile:
    file_name: str
    content: bytes
    file_url: str | None = None

    def payload(self):
        if self.file_url:
            return {"file_name": self.file_name, "file_url": self.file_url, "expected_content_hash": self.content_hash}
        return {"file_name": self.file_name, "content": base64.b64encode(self.content).decode("ascii")}

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.content).hexdigest()

    @property
    def content_hash(self) -> str:
        """和 Frappe ``File.content_hash`` 同一种算法（md5），用来认这张单上是否已挂。"""

        return hashlib.md5(self.content, usedforsecurity=False).hexdigest()


def _original(file_name: str, content: bytes) -> SourceFile:
    """挂到单据上的就是原件：字节原样，不缩、不转格式、不去拍摄信息（总管 11-25 定：原图原样留，
    换上回读要大小和指纹与盘上原图一致）。"""

    return SourceFile(Path(file_name).name, content)


def _unquoted(value: str) -> str:
    for _ in range(4):  # 来源键里来源可能被编码了几层（付款的来源套着读单批次的来源）
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded
    return value


def source_texts(source_key: str, sources: Iterable[str] = ()) -> list[str]:
    """原图只认来源键和写账动作声明的来源。"""

    return [str(source_key or ""), *(str(value or "") for value in sources)]


def message_ids(texts: Iterable[str]) -> list[int]:
    found: list[int] = []
    for value in texts:
        for match in _MSG_RE.finditer(_unquoted(str(value or ""))):
            number = int(match.group(1))
            if number > 0 and number not in found:
                found.append(number)
    return found


def _legacy_row(source_key: str) -> tuple[str, int] | None:
    parts = str(source_key or "").split(":")
    if len(parts) >= 3 and parts[0] in {"bizhub", "opening"} and parts[2].isdigit() and parts[1] in _LEGACY_ROWS:
        return parts[1], int(parts[2])
    if len(parts) >= 4 and parts[0] == "bizhub" and parts[3].isdigit():
        table = _LEGACY_ALIASES.get(f"{parts[1]}:{parts[2]}")
        if table:
            return table, int(parts[3])
    return None


async def document_message_ids(erp, doctype: str, name: str, *, include_origin: bool = True) -> list[int]:
    from backend.modules.platform.source_ingress.public import message_store

    links = await erp.list("Communication Link", parent="Communication", fields=["parent"], filters=[
        ["link_doctype", "=", doctype], ["link_name", "=", name],
    ])
    wechat = ["bizhub_source_key", "like", message_store.KEY_PREFIX + "%"]
    rows = await erp.list("Communication", fields=["bizhub_source_key"], live=True, filters=[
        wechat, ["reference_doctype", "=", doctype], ["reference_name", "=", name],
    ], order_by="name asc")
    if links:
        rows.extend(await erp.list("Communication", fields=["bizhub_source_key"], live=True, filters=[
            wechat, ["name", "in", sorted({row["parent"] for row in links})],
        ], order_by="name asc"))
    numbers = [number for row in rows if (number := message_store.message_number(row["bizhub_source_key"]))]
    if include_origin and doctype in SOURCE_MESSAGE_DOCTYPES:
        doc = await erp.get(doctype, name, live=True)
        origin = str(doc.get(SOURCE_MESSAGE_FIELD) or "")
        if origin.isdecimal() and int(origin) > 0:
            numbers.append(int(origin))
    return numbers


async def source_refs(db: AsyncSession | None, source_key: str, *, sources: Iterable[str] = (),
                      erp=None, document: dict[str, Any] | None = None) -> SourceRefs:
    """只从声明的来源、单据来源栏及 ERPNext 的正式群消息挂接认原图。"""
    from backend.modules.platform.source_ingress.public import message_store

    numbers = message_ids(source_texts(source_key, sources))
    document = document or {}
    number = str(document.get(SOURCE_MESSAGE_FIELD) or "")
    if number.isdecimal() and int(number) > 0:
        numbers.append(int(number))
    legacy = _legacy_row(source_key)
    if not numbers and legacy and not document.get("name"):
        # 旧键重送和旧账卡尚无明确单号。只有认到唯一的同类型有效单据才读取其来源。
        table, row_id = legacy
        kind = document.get("doctype")
        if not kind and table in {"sales_payments", "procurement_payments"}:
            kind = "Payment Entry"
        lookup = _ledger()
        try:
            targets = {(target["doctype"], target["name"]) for target in
                       await lookup.lookup_legacy_reference(table=table, legacy_id=row_id)
                       if target["doctype"] in DOCTYPES and (not kind or kind == target["doctype"])
                       and int(target["docstatus"]) == 1}
            if len(targets) == 1:
                target_kind, target_name = next(iter(targets))
                row = await lookup.get(target_kind, target_name)
                return await source_refs(db, source_key, erp=lookup,
                                         document={**row, "doctype": target_kind, "name": target_name})
            logger.warning("could not resolve an exact ERPNext document for attachment source %s", source_key)
        finally:
            await lookup.close()
    if erp is not None and document.get("name") and (legacy or source_key.startswith("bizhub:vat_invoice:")):
        numbers += await document_message_ids(erp, document["doctype"], document["name"], include_origin=False)
    numbers = list(dict.fromkeys(numbers))
    found = await message_store.get_messages(numbers) if numbers else {}
    return SourceRefs(messages=[number for number in numbers if number in found
                                and found[number].msg_type in {"image", "mixed"}],
                      unresolved_messages=[number for number in numbers if number not in found])


async def _message_files(
    db: AsyncSession | None, message_id: int, *, erp=None, file_issues: list[dict[str, Any]] | None = None,
) -> list[SourceFile]:
    """群消息里的原图，字节原样挂（不借给模型看图的那份缩小版）。"""

    from backend.modules.platform.agent_runtime.public import (
        BusinessAgentSourceImageRecheckError, read_source_message_originals)

    try:
        found = await read_source_message_originals(db, message_id=message_id, file_issues=file_issues)
    except BusinessAgentSourceImageRecheckError:
        return []
    when = str(found.get("time") or "")
    stamp = f" {when[:10]} {when[11:13]}{when[14:16]}" if len(when) >= 16 else ""
    from backend.modules.platform.source_ingress.public import message_store
    from .erpnext_client import LedgerError, LedgerUnavailable

    # 自己投的、发给收件邮箱的不是群里的图：以前也叫“群图片”，没有微信群的公司看不懂。
    kind = "原图" if found.get("group") == message_store.DIRECT_GROUP else "群图片"
    urls = {}
    if found["files"]:
        lookup = erp or _ledger()
        try:
            parents = await lookup.list("Communication", fields=["name"], live=True,
                                     filters=[["bizhub_source_key", "=", message_store.source_key(message_id)]])
            if len(parents) == 1:
                rows = await lookup.list("File", fields=["content_hash", "file_url"], live=True, filters=[
                    ["attached_to_doctype", "=", "Communication"], ["attached_to_name", "=", parents[0]["name"]],
                    ["is_private", "=", 1], ["is_folder", "=", 0],
                ])
                urls = {r["content_hash"]: r["file_url"] for r in rows if r.get("content_hash")
                        and (r.get("file_url") or "").startswith("/private/files/")}
        except (LedgerError, LedgerUnavailable):  # 记账的人自己看不到收件附件时，把原图内容一起交
            logger.warning("Could not read the private attachment reference for message %s", message_id)
        finally:
            if erp is None:
                await lookup.close()
    originals = []
    for position, item in enumerate(found["files"], start=1):
        original = SourceFile(f"{kind}{stamp} 第{position}张{item['suffix']}", item["content"])
        originals.append(SourceFile(original.file_name, original.content, urls.get(original.content_hash)))
    return originals


async def _asset_file(erp, asset_id: int) -> list[SourceFile]:
    from backend.modules.platform.evidence.public import (
        BusinessEvidenceMediaError, resolve_managed_business_evidence_asset)

    try:
        content, filename, _media_type = await resolve_managed_business_evidence_asset(erp, asset_id=asset_id)
    except BusinessEvidenceMediaError:
        return []
    return [_original(filename, content)]


async def _stored_mail_original(erp, attachment, item) -> SourceFile | None:
    from backend.modules.platform.evidence.public import verify_mail_attachment_content

    content = await erp.read_private_file(item["file_url"])
    if not content or not verify_mail_attachment_content(attachment, content):
        return None
    original = _original(attachment.attachment_name or item["file_name"], content)
    if item.get("content_hash") and item["content_hash"] != original.content_hash:
        return None
    recorded_size = int(item.get("file_size") or 0)
    if recorded_size and recorded_size != len(content):
        return None
    return SourceFile(original.file_name, content, item["file_url"])


async def _mail_file(erp, attachment_id: int) -> list[SourceFile]:
    from backend.modules.platform.evidence.public import resolve_mail_attachment_path
    from backend.modules.platform.source_ingress.public import mail_store

    found = await mail_store.get_attachment(attachment_id)
    if found is None:
        return []
    mail, attachment = found
    if erp is not None:
        from backend.modules.platform.evidence.public import find_mail_attachment_file

        item = await find_mail_attachment_file(erp, mail, attachment)
        if item is None:
            return []
        original = await _stored_mail_original(erp, attachment, item)
        return [original] if original is not None else []
    # 邮件挂接提交之前，收件入口保存的原件可能还没有对应的 ERPNext File。
    path = resolve_mail_attachment_path(attachment)
    return [_original(attachment.attachment_name or path.name, path.read_bytes())] if path is not None else []


async def load_files(
    db: AsyncSession | None, refs: SourceRefs, *, file_issues: list[dict[str, Any]] | None = None, erp=None,
) -> list[SourceFile]:
    """记账时跳过读不了的文件，补挂预览时把缺口交给审核人。"""

    unique: dict[str, SourceFile] = {}
    if file_issues is not None:
        file_issues.extend({"source": f"msg:{number}", "path": None, "reason": "ERPNext 中读不到来源群消息"}
                           for number in refs.unresolved_messages)
    for kind, loader, context, values in (("msg", _message_files, db, refs.messages),
            ("asset", _asset_file, erp, refs.assets), ("mail_attachment", _mail_file, erp, refs.mail_attachments)):
        for value in values:
            issues: list[dict[str, Any]] = []
            try:
                if kind == "msg":
                    loaded = await _message_files(db, value, erp=erp, file_issues=issues)
                else:
                    loaded = await loader(context, value)
            except Exception as error:  # noqa: BLE001 - 一份原件出错不挡别的原件，也不挡记账。
                logger.warning("source attachment unreadable: %s %s", loader.__name__, value, exc_info=True)
                loaded = []
                issues.append({"path": getattr(error, "filename", None), "reason": "来源文件读取失败"})
            for item in loaded:
                if 0 < len(item.content) <= MAX_FILE_BYTES:
                    unique.setdefault(item.digest, item)
                else:
                    issues.append({"path": item.file_name, "reason": "来源文件为空或超过附件上限"})
            if file_issues is not None:
                if not loaded and not issues:
                    issues.append({"path": None, "reason": "没有可读取的来源文件"})
                file_issues.extend({"source": f"{kind}:{value}", **issue} for issue in issues)
    return list(unique.values())


class _Payload:
    """一次写账请求里的附件：同一份内容只传一次，合计不超过上限。"""

    def __init__(self) -> None:
        self.files: dict[str, dict[str, str]] = {}
        self.size = 0

    def refs(self, files: list[SourceFile]) -> list[str]:
        refs: list[str] = []
        for item in files:
            ref = item.digest[:16]
            if ref not in self.files:
                if self.size + len(item.content) > MAX_REQUEST_BYTES:
                    continue
                self.size += len(item.content)
                self.files[ref] = item.payload()
            refs.append(ref)
        return refs


# 带“来源消息”栏（扩展包自定义栏 ``bizhub_source_message``）的单据类型：写账带栏、补搬决定包、按消息回读单据
# 都认这一份，不另抄名单。
SOURCE_MESSAGE_DOCTYPES = frozenset({
    "Sales Invoice", "Delivery Note", "Purchase Invoice", "Purchase Receipt", "Payment Entry", "Stock Entry",
})
SOURCE_MESSAGE_FIELD = "bizhub_source_message"


def with_source_messages(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """写账一处带上来源消息：新建的销售单、发货单、应付单、收货单，“来源消息”栏写这张单来源里的第一条消息号
    （来源键、动作声明的来源里的 ``msg:<号>``，和找原图同一认法）；同一请求里从刚建的发货单行开的销售单
    （``"$<引用>.items.<行>"``）没有自己的消息就带那张发货单的。已写了的不动；认不出消息的留空。"""

    found: dict[str, str] = {}
    result: list[dict[str, Any]] = []
    for action in actions:
        op, doc = action.get("op"), action.get("doc")
        doctype = str(action.get("doctype") or "")
        if op not in ("submit", "invoice_from", "change") or not isinstance(doc, dict) or (
                op != "invoice_from" and doctype not in SOURCE_MESSAGE_DOCTYPES):
            result.append(action)
            continue
        numbers = message_ids(source_texts(str(doc.get("bizhub_source_key") or ""), action.get("sources") or ()))
        message = str(doc.get(SOURCE_MESSAGE_FIELD) or "") or (str(numbers[0]) if numbers else "")
        if not message and op == "invoice_from":
            refs = {str(line.get(field) or "")[1:].split(".", 1)[0] for line in action.get("lines") or ()
                    for field in ("dn_detail", "so_detail") if str(line.get(field) or "").startswith("$")}
            messages = {found[ref] for ref in refs if found.get(ref)}
            message = messages.pop() if len(messages) == 1 else ""
        if action.get("ref") and message:
            found[str(action["ref"])] = message
        if message and doc.get(SOURCE_MESSAGE_FIELD) != message:
            action = {**action, "doc": {**doc, SOURCE_MESSAGE_FIELD: message}}
        result.append(action)
    return result


# 记成单的动作（建并提交、从发货单开销售单、办公记录、导入单据、站内生产轮次与加工任务）；主数据、批次、改栏、评论不挂消息。
_DOCUMENT_OPS = frozenset({
    "submit", "invoice_from", "office_sync", "import_document",
    "production_upsert", "production_growth_daily", "production_processing_tasks", "production_confirm_stage",
})


def acting_message_ids() -> list[int]:
    """读单交负责方执行时声明的来源（``wechat:<号>``）里的群消息号。"""

    from backend.kernel.runtime.public import current_acting_sources

    return [int(ref.split(":", 1)[1]) for ref in current_acting_sources()
            if ref.startswith("wechat:") and ref.split(":", 1)[1].isdigit()]


def source_message_documents(actions: list[dict[str, Any]]) -> list[tuple[str, str, list[int]]]:
    """这次写账每张单来自哪几条群消息（引用、单据类型、消息号）：单据自己的来源（来源键、动作声明的来源里的
    ``msg:<号>``、“来源消息”栏，和找原图同一认法），加上读单这次交执行时声明的来源。写成后按引用找单号，挂回消息。"""

    acting = acting_message_ids()
    found: list[tuple[str, str, list[int]]] = []
    for action in actions:
        doc = action.get("doc") if isinstance(action.get("doc"), dict) else {}
        if action.get("op") not in _DOCUMENT_OPS and not (action.get("op") == "change" and doc):
            continue
        ref = str(action.get("ref") or doc.get("bizhub_source_key") or action.get("bizhub_source_key") or action.get("name") or "")
        numbers = message_ids([*source_texts(str(doc.get("bizhub_source_key") or action.get("bizhub_source_key") or ""), action.get("sources") or ()),
                               f"msg:{doc.get(SOURCE_MESSAGE_FIELD) or action.get('source_ref') or ''}"])
        numbers += [number for number in acting if number not in numbers]
        if ref and action.get("doctype") and numbers:
            found.append((ref, str(action["doctype"]), numbers))
    return found


async def link_source_messages(documents: list[tuple[str, str, list[int]]], created: dict[str, Any], replaced: Iterable[str] = ()) -> list[str]:
    """写成的单挂回来源消息（消息口一处写）；挂不上照样往外报，这笔记账整笔重来（单据认作已办过，只补挂）。
    ``replaced`` 是这次作废重开掉的旧单，从这几条消息上换下来，一张单不显示成两张。"""

    from backend.modules.platform.source_ingress.public import message_store

    from .erpnext_client import LedgerUnavailable

    named = [(doctype, str(created[ref]), numbers) for ref, doctype, numbers in documents if created.get(ref)]
    try:
        for index, (doctype, name, numbers) in enumerate(named):
            if doctype == "VAT Invoice" and len(numbers) > 1:  # 只挂票在的那条。同组不止一条带图就分不清哪张是票，不挂：12-22 一组第一张是明细、第二张才是票
                pictured = [number for number, row in (await message_store.get_messages(numbers)).items() if row.media or row.image_paths or row.source.get("media")]
                named[index] = (doctype, name, pictured if len(pictured) == 1 else [])
        return await message_store.link_documents(named, replaced=replaced) if named else []
    except message_store.MessageStoreUnavailable as exc:
        raise LedgerUnavailable(str(exc)) from exc


# 按消息回读单据时每种单据读哪几栏：往来方、金额两栏的栏名各单据不一样，明细子表名也不一样。
_SOURCE_MESSAGE_READ = {
    "Delivery Note": ("customer_name", "grand_total", "Delivery Note Item"),
    "Sales Invoice": ("customer_name", "grand_total", "Sales Invoice Item"),
    "Purchase Invoice": ("supplier_name", "grand_total", "Purchase Invoice Item"),
    "Purchase Receipt": ("supplier_name", "grand_total", "Purchase Receipt Item"),
    "Payment Entry": ("party_name", "paid_amount", None),
    "Stock Entry": (None, None, "Stock Entry Detail"),
}
_SOURCE_MESSAGE_LINE_FIELDS = ("parent", "idx", "item_code", "item_name", "item_group", "qty", "uom", "batch_no")


async def read_source_message_documents(erp: Any, message_ids: Iterable[int]) -> list[dict[str, Any]]:
    from .erpnext_client import _DOCUMENT_LABELS

    """按“来源消息”栏回读这些消息写出的已提交单据（名单就是 ``SOURCE_MESSAGE_DOCTYPES``），带明细行。

    消息详情“已写入记录”、消息列表“正式业务已回读”都读这一份；每张单原样给栏，怎么说人话归各模块。"""

    ids = sorted({str(int(value)) for value in message_ids if int(value) > 0})
    documents: list[dict[str, Any]] = []
    if not ids:
        return documents
    for doctype in sorted(SOURCE_MESSAGE_DOCTYPES):
        party, amount, child = _SOURCE_MESSAGE_READ[doctype]
        fields = ["name", "posting_date", SOURCE_MESSAGE_FIELD, *(field for field in (party, amount) if field)]
        if doctype == "Payment Entry":
            fields.append("payment_type")
        elif doctype == "Stock Entry":
            fields.append("stock_entry_type")
        else:
            fields.extend(["is_return", *(["total_advance"] if doctype == "Purchase Invoice" else [])])
        headers: list[dict[str, Any]] = []
        for start in range(0, len(ids), 200):
            headers.extend(await erp.list(doctype, fields=fields, filters=[
                [SOURCE_MESSAGE_FIELD, "in", ids[start:start + 200]], ["docstatus", "=", 1]]))
        lines: dict[str, list[dict[str, Any]]] = {}
        names = sorted(row["name"] for row in headers)
        for start in range(0, len(names), 200) if child else ():
            line_fields = [*_SOURCE_MESSAGE_LINE_FIELDS, "s_warehouse", "t_warehouse", "basic_amount"] \
                if doctype == "Stock Entry" else [*_SOURCE_MESSAGE_LINE_FIELDS, "rate", "amount"]
            for line in await erp.list(child, parent=doctype, fields=line_fields,
                                       filters=[["parent", "in", names[start:start + 200]]]):
                lines.setdefault(line["parent"], []).append(line)
        for row in headers:
            label = ("收款单" if row.get("payment_type") == "Receive" else "付款单") if doctype == "Payment Entry" \
                else _DOCUMENT_LABELS.get(doctype, doctype)
            documents.append({
                "doctype": doctype, "name": row["name"], "posting_date": row.get("posting_date"),
                "label": f"{label}（退货）" if row.get("is_return") else label,
                "source_wechat_message_id": int(row[SOURCE_MESSAGE_FIELD]),
                "party_name": row.get(party) if party else None, "amount": row.get(amount) if amount else None, "advance": row.get("total_advance"),
                "is_return": bool(row.get("is_return")), "payment_type": row.get("payment_type"),
                "stock_entry_type": row.get("stock_entry_type"),
                "lines": sorted(lines.get(row["name"], ()), key=lambda line: int(line.get("idx") or 0)),
            })
    return sorted(documents, key=lambda doc: (str(doc["posting_date"] or ""), doc["doctype"], doc["name"]))


def without_declared_sources(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """动作上声明的来源（``sources``）只给这里找图用，不交给账本。"""

    return [{key: value for key, value in action.items() if key != "sources"} if "sources" in action else action
            for action in actions]


@dataclass
class AttachmentPlan:
    """一次写账请求里每张新单该挂的全部文件，和其中已随请求带过去的。"""

    # (账本回读里这张单的键：动作的 ref 或来源键, 单据类型, 全部文件, 已随请求带过去的内容指纹)
    entries: list[tuple[str, str, list[SourceFile], set[str]]] = field(default_factory=list)


def source_attachment_payload(action: dict[str, Any], files: list[SourceFile]):
    """Share the ordinary inline limits and follow-up attachment plan."""
    payload = _Payload()
    refs = payload.refs(files)
    plan = AttachmentPlan([(action["ref"], action["doctype"], files,
                            {item.digest for item in files if item.digest[:16] in refs})])
    return {**action, "attachments": refs}, payload.files, plan


async def link_mail_communication(db, erp, mail_id, targets):
    """将原邮件及其私有附件挂到指定单据，执行后回读挂接和附件。"""
    from backend.kernel.runtime.public import ROW_REFS_KEY, is_preview_only
    from backend.modules.platform.evidence.public import find_mail_attachment_files
    from backend.modules.platform.source_ingress.public import (
        MailStoreUnavailable, mail_communication_key, mail_communication_targets, mail_store, read_mail_communication,
    )
    from .erpnext_client import LedgerError

    # 往来记录收到邮件时就已建好：挂单只改挂接，不再新建。
    try:
        message = await mail_store.get_mail(mail_id, with_body=False)
    except MailStoreUnavailable as exc:
        raise LedgerError(f"原邮件读不到：{exc}") from exc
    if message is None or not message.name:
        raise LedgerError("ERPNext 往来记录里没有这封原邮件")
    key = mail_communication_key(mail_id)
    action = {
        "op": "sync_communication", "doctype": "Communication", "ref": key,
        "targets": [{"doctype": kind, "name": name} for kind, name in targets],
    }
    existing_files = await find_mail_attachment_files(erp, [message])
    attachment_ids, verified = [], []
    for attachment in sorted(message.attachments, key=lambda item: item.id):
        item = existing_files.get(attachment.id)
        if item is None:
            attachment_ids.append(attachment.id)
            continue
        original = await _stored_mail_original(erp, attachment, item)
        if original is None:
            raise LedgerError("原邮件的既有附件与原件指纹或大小不一致")
        verified.append((attachment, original.digest))
    issues = []
    originals = await load_files(db, SourceRefs(mail_attachments=attachment_ids), file_issues=issues)
    if issues:
        raise LedgerError("原邮件有附件读不到或超出附件上限")
    action, files, plan = source_attachment_payload(action, originals)
    preview = is_preview_only()
    overflow = len(files) < len(originals)
    # Complete any follow-up batches before publishing the business links.
    request = dict(action, targets=[], prepare=True) if overflow and not preview else action
    result = await erp.apply([request], files=files, preview=preview)
    name = (result.get("created") or {}).get(key)
    if not preview:
        await finish_source_attachments(erp, plan, result)
        if overflow:
            result = await erp.apply([dict(action, attachments=[])], files={})
            name = (result.get("created") or {}).get(key)
        row = await read_mail_communication(erp, mail_id, live=True)
        if (not row or row["name"] != name or row["status"] != "Linked"
                or not set(map(tuple, targets)).issubset(mail_communication_targets(row))):
            raise LedgerError("往来记录挂接回读不一致")
        if originals:
            attachments = await erp.list("File", fields=["file_size", "content_hash"], live=True, filters=[
                ["attached_to_doctype", "=", "Communication"], ["attached_to_name", "=", name],
                ["is_private", "=", 1],
            ])
            stored = {(int(item["file_size"]), item["content_hash"]) for item in attachments
                      if item.get("file_size") is not None and item.get("content_hash")}
            if any((len(item.content), item.content_hash) not in stored for item in originals):
                raise LedgerError("往来记录的私有附件与原件指纹或大小不一致")
        if verified:
            existing_files = await find_mail_attachment_files(erp, [message])
            for attachment, expected in verified:
                item = existing_files.get(attachment.id)
                original = await _stored_mail_original(erp, attachment, item) if item is not None else None
                if original is None or original.digest != expected:
                    raise LedgerError("往来记录的私有附件回读不一致")
    return {"header_id": None, ROW_REFS_KEY: [], "communication": name, "mail_message_id": mail_id}


async def with_source_attachments(
        actions: list[dict[str, Any]], *, erp=None) -> tuple[list[dict[str, Any]], dict[str, Any], AttachmentPlan]:
    """记账客户端提交前调用：给每个“建并提交”的动作带上放得下的来源原图。找图出错只记日志，不挡记账。"""

    pairs = [(without_declared_sources([action])[0], action.get("sources") or ()) for action in actions]
    actions = [action for action, _sources in pairs]
    declared = {id(action): sources for action, sources in pairs}
    plan = AttachmentPlan()
    submits = [action for action in actions
               if ((action.get("op") in ("submit", "change") or (action.get("op") == "office_sync" and action.get("doctype") == "Note"))
                   and (action.get("doc") or {}).get("bizhub_source_key"))
               or action.get("op") in {"production_upsert", "production_growth_daily", "production_processing_tasks", "production_confirm_stage"}]
    if not submits:
        return actions, {}, plan
    payload = _Payload()
    refs_by_action: dict[int, list[str]] = {}
    try:
        for action in submits:
            doc = action.get("doc") or {}
            source_key = str(doc.get("bizhub_source_key") or action.get("bizhub_source_key") or "")
            refs = await source_refs(None, source_key, sources=declared.get(id(action), ()),
                                     document={**doc, "doctype": action["doctype"]})
            files = await load_files(None, refs, erp=erp) if refs else []
            if not files:
                continue
            inline = payload.refs(files)
            refs_by_action[id(action)] = inline
            ref_key = str(action.get("ref") or source_key or action.get("name") or "")
            plan.entries.append((ref_key, str(action["doctype"]), files,
                                 {item.digest for item in files if item.digest[:16] in inline}))
    except Exception:  # noqa: BLE001 - 找图失败不挡记账；补挂包回读能看到还差哪些。
        logger.warning("source attachments skipped for ledger apply", exc_info=True)
        return actions, {}, AttachmentPlan()
    actions = [{**action, "attachments": refs_by_action[id(action)]} if refs_by_action.get(id(action)) else action
               for action in actions]
    return actions, payload.files, plan


def _attach_batches(documents: list[tuple[str, str, list[SourceFile]]]) -> list[tuple[list[dict[str, Any]], dict[str, Any]]]:
    """补挂动作分批：一次请求最多 20 张单、原文件合计不超 12MB；一张单的文件多了就分到几批里。"""

    batches: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []
    payload, actions = _Payload(), []
    for doctype, name, files in documents:
        for item in files:
            current = actions[-1] if actions and actions[-1]["name"] == name and actions[-1]["doctype"] == doctype else None
            full = payload.size + len(item.content) > MAX_REQUEST_BYTES or (
                current is None and len(actions) >= MAX_DOCUMENTS_PER_REQUEST)
            if actions and full:
                batches.append((actions, payload.files))
                payload, actions, current = _Payload(), [], None
            refs = payload.refs([item])
            if not refs:
                continue  # 单个文件已按 10MB 封顶，空的一批一定放得下；这里只防万一
            if current is None:
                current = {"op": "attach", "doctype": doctype, "name": name, "attachments": []}
                actions.append(current)
            if refs[0] not in current["attachments"]:
                current["attachments"].append(refs[0])
    if actions:
        batches.append((actions, payload.files))
    return batches


async def finish_source_attachments(erp: Any, plan: AttachmentPlan, result: dict[str, Any]) -> int:
    """记完账紧接着补上没随请求挂上的图（放不下的；重放“已办过”时整张单的图）。

    已挂上的按内容指纹跳过，补挂动作本身也认“已挂过”。账本暂时连不上照样往外报，让这笔记账整笔重来。"""

    if not plan.entries or result.get("status") not in {"applied", "already_done"}:
        return 0
    created = result.get("created") or {}
    prod_docs = result.get("production_documents") or ()
    replay = result.get("status") == "already_done"
    wanted: list[tuple[str, str, list[SourceFile]]] = []
    for key, doctype, files, inline in plan.entries:
        rest = files if replay else [item for item in files if item.digest not in inline]
        if not rest:
            continue
        if name := created.get(key):
            wanted.append((doctype, str(name), rest))
        elif key in {"growth_daily", "processing_tasks"}:
            for row in prod_docs:
                if row.get("doctype") == doctype and row.get("name"):
                    wanted.append((doctype, str(row["name"]), rest))
    if not wanted:
        return 0
    have: set[tuple[str, str, str]] = set()
    for doctype in {doctype for doctype, _name, _files in wanted}:
        names = [name for other, name, _files in wanted if other == doctype]
        filters = [["attached_to_doctype", "=", doctype], ["attached_to_name", "in", names]]
        if doctype == "Communication":
            filters.append(["is_private", "=", 1])
        for row in await erp.list("File", fields=["attached_to_name", "content_hash"], filters=filters):
            have.add((doctype, str(row.get("attached_to_name")), str(row.get("content_hash"))))
    missing = [(doctype, name, [item for item in files if (doctype, name, item.content_hash) not in have])
               for doctype, name, files in wanted]
    attached = 0
    for actions, files in _attach_batches([entry for entry in missing if entry[2]]):
        attached += len((await erp.apply(actions, files=files)).get("attached") or [])
    return attached


async def attach_group_photos(erp: Any, messages: Iterable[int], documents: list[tuple[str, str]], mails: Iterable[int] = ()) -> None:
    """微信群里的原图、来信的附件挂到刚记成的单上，挂过的跳过。账已经记成了，挂不上只记日志，不退账。"""
    from backend.modules.platform.source_ingress.public import MailStoreUnavailable, mail_store

    from .erpnext_client import LedgerError, LedgerUnavailable

    plan = AttachmentPlan()
    try:
        letters = [await mail_store.get_mail(number, with_body=False) for number in mails]
        if files := await load_files(None, SourceRefs(messages=list(messages), mail_attachments=[item.id for letter in letters if letter for item in letter.attachments]), erp=erp):
            plan.entries = [(name, doctype, files, set()) for doctype, name in documents]
        await finish_source_attachments(erp, plan, {"status": "applied", "created": {name: name for _, name in documents}})
    except (LedgerError, LedgerUnavailable, MailStoreUnavailable):
        logger.warning("group photos not attached to %s", documents, exc_info=True)


# ---------------------------------------------------------------- 老单补挂（决定包：预览 → 执行 → 回读）


def production_sources(document):
    if document["doctype"] == "Processing Task":
        detail = str(document.get("source_detail") or "")
        if detail.startswith("message:"):
            detail = "msg:" + detail.removeprefix("message:")
        return [detail]
    return [f"msg:{number}" for number in dict.fromkeys((
        document.get("plan_source_message"), document.get("lift_plan_source_message"),
        *(row.get("source_message") for row in document.get("stages", ())),
    )) if str(number).isdecimal()]
