from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.timeutils import utc_now
from backend.modules.platform.agent_attention.public import mail_reply_required_ids
from backend.modules.platform.agent_runtime.public import latest_source_technical_failures
from .mail_text_service import mail_display_body_text
from .mail_admission import apply_outgoing_mail_admission
from .mail_channel_profile import MailChannelProfile, mail_direction, require_mail_channel_profile
from backend.modules.platform.evidence.public import find_mail_attachment_files, resolve_mail_attachment_path
from . import mail_store
from .mail_store import MailAttachmentRecord, MailRecord
from backend.modules.platform.agent_runtime.public import review_todo_store

csv.field_size_limit(min(sys.maxsize, 50 * 1024 * 1024))

INFO_REVIEW_STATUSES = {"agent_processed"}
OPEN_REVIEW_STATUSES = {"pending", "needs_review", "failed"} | INFO_REVIEW_STATUSES
TECHNICAL_FAILURE_STATUSES = {"semantic_quarantined"}
TERMINAL_REVIEW_STATUSES = {"approved", "applied", "skipped", "rejected"}
# 沟通关闭保留已定案的业务审核结果。
DECIDED_BUSINESS_REVIEW_STATUSES = {"approved", "applied", "rejected"}


async def record_mail_communication_review(
    *,
    message: MailRecord,
    review_status: str,
    decision_type: str | None,
    final_data_json: str | None,
    reviewer: str,
    notes: str | None,
) -> review_todo_store.MailReview:
    """Record reply/read workflow only; never mutate business links."""

    if str(message.review_status or "") in DECIDED_BUSINESS_REVIEW_STATUSES:
        # 沟通关闭只清待回复：已定案的业务审核状态原样保留，
        # 消息状态改变，已经挂接的业务事实仍按原审核结果展示。
        message.status = "done"
    else:
        message.review_status = review_status
        message.status = (
            "done"
            if review_status in TERMINAL_REVIEW_STATUSES
            else review_status
        )
    if decision_type:
        message.agent_classification = decision_type
    return await review_todo_store.insert_review(review_todo_store.MailReview(
        mail_message_id=message.id,
        decision_status=review_status,
        decision_type=(decision_type or message.agent_classification),
        reviewer=reviewer,
        source="communication",
        final_data_json=final_data_json,
        notes=notes,
        reviewed_at=utc_now(),
    ))


def _profile() -> MailChannelProfile:
    return require_mail_channel_profile()


def _report_dir(path: str | Path | None = None) -> Path:
    return Path(path or _profile().report_dir())


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists() or path.stat().st_size == 0:
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def _parse_int(value: Any) -> int | None:
    try:
        text = str(value or "").strip()
        return int(float(text)) if text else None
    except (TypeError, ValueError):
        return None


def _parse_dt(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _stable_external_message_id(row: dict[str, Any]) -> str:
    message_id = str(row.get("message_id") or "").strip()
    if message_id:
        return message_id
    digest = hashlib.sha1(
        "|".join(
            [
                str(row.get("received") or ""),
                str(row.get("from_email") or ""),
                str(row.get("subject") or ""),
            ]
        ).encode("utf-8")
    ).hexdigest()
    return f"{_profile().synthetic_message_id_prefix}{digest}"


def _canonical_agent_classification(value: str | None) -> str:
    text = str(value or "").strip()
    if text == "statement_confirmation":
        return "customer_statement"
    return text


def _load_raw_attachment_rows(report_dir: Path) -> dict[str, list[dict[str, str]]]:
    rows = _read_csv(report_dir / _profile().raw_attachments_csv)
    output: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        message_id = str(row.get("message_id") or "").strip()
        if not message_id:
            continue
        output.setdefault(message_id, []).append(row)
    return output


def _raw_sync_batch_id(report_dir: Path, rows: list[dict[str, str]]) -> str:
    for row in rows:
        value = str(row.get("sync_batch_id") or "").strip()
        if value:
            return value
    bundle_path = report_dir / _profile().raw_bundle_json
    try:
        bundle = json.loads(bundle_path.read_text(encoding="utf-8")) if bundle_path.exists() else {}
        summary = bundle.get("summary") if isinstance(bundle.get("summary"), dict) else {}
        value = str(summary.get("sync_batch_id") or "").strip()
        if value:
            return value
    except (OSError, json.JSONDecodeError):
        pass
    raw_path = report_dir / _profile().raw_messages_csv
    source = str(raw_path.stat().st_mtime if raw_path.exists() else utc_now())
    return hashlib.sha1(source.encode("ascii", errors="ignore")).hexdigest()[:16]


def _report_artifact_path(report_dir: Path, raw_path: str | None) -> str:
    raw = str(raw_path or "").strip()
    if not raw:
        return ""
    path = Path(raw)
    if path.exists():
        return str(path)
    parts = path.parts
    artifact_root = _profile().artifact_root
    if artifact_root in parts:
        marker_index = parts.index(artifact_root)
        return str(report_dir.joinpath(*parts[marker_index:]))
    if not path.is_absolute():
        return str(report_dir / path)
    return raw


def _non_empty_text(value: Any) -> str:
    return str(value or "").strip()


def _find_existing_raw_mail_attachment(
    attachments: list[MailAttachmentRecord],
    *,
    external_attachment_id: str,
    attachment_name: str,
    sha256: str,
    artifact_path: str,
    source_saved_path: str,
) -> MailAttachmentRecord | None:
    """Match a raw attachment without allowing blank legacy fields to duplicate it."""

    def matches(item: MailAttachmentRecord) -> bool:
        return bool(
            (external_attachment_id and item.external_attachment_id == external_attachment_id)
            or (artifact_path and item.artifact_path == artifact_path)
            or (source_saved_path and item.source_saved_path == source_saved_path)
            or (sha256 and item.sha256 == sha256)
            or (attachment_name and item.attachment_name == attachment_name)
        )

    if not any((external_attachment_id, artifact_path, source_saved_path, sha256, attachment_name)):
        return None
    candidates = [item for item in attachments if matches(item)]
    if not candidates:
        return None

    exact_external_id = [
        item
        for item in candidates
        if external_attachment_id
        and _non_empty_text(item.external_attachment_id) == external_attachment_id
    ]
    if exact_external_id:
        return min(exact_external_id, key=lambda item: item.id)

    # 已知不同的外部附件 ID 是必须分行的强事实：把这些兄弟行从候选剔除，
    # 但不能因它们的存在放弃匹配——空 ID 的 legacy 行仍可走路径/SHA/同名
    # 兜底补身份，否则会产生重复附件行。
    matchable = candidates
    if external_attachment_id:
        matchable = [
            item
            for item in candidates
            if not _non_empty_text(item.external_attachment_id)
        ]
    if not matchable:
        return None

    exact_paths = [
        item
        for item in matchable
        if (
            artifact_path
            and _non_empty_text(item.artifact_path) == artifact_path
        )
        or (
            source_saved_path
            and _non_empty_text(item.source_saved_path) == source_saved_path
        )
    ]
    if exact_paths:
        return min(
            exact_paths,
            key=lambda item: (
                not bool(_non_empty_text(item.external_attachment_id)),
                not bool(_non_empty_text(item.attachment_name)),
                item.id,
            ),
        )

    sha_candidates = [
        item for item in matchable if sha256 and _non_empty_text(item.sha256) == sha256
    ]
    identified_sha_candidates = {
        _non_empty_text(item.external_attachment_id)
        for item in sha_candidates
        if _non_empty_text(item.external_attachment_id)
    }
    if len(identified_sha_candidates) <= 1 and sha_candidates:
        return min(
            sha_candidates,
            key=lambda item: (
                not bool(_non_empty_text(item.external_attachment_id)),
                not bool(_non_empty_text(item.attachment_name)),
                item.id,
            ),
        )

    if attachment_name:
        exact_names = [
            item
            for item in matchable
            if _non_empty_text(item.attachment_name) == attachment_name
        ]
        if len(exact_names) == 1:
            return exact_names[0]
    return None


def _raw_attachment_match_target(
    attachment: MailAttachmentRecord,
    attachments: list[MailAttachmentRecord],
) -> MailAttachmentRecord | None:
    """Return a unique safe canonical row for one blank-identity duplicate."""

    if _non_empty_text(attachment.external_attachment_id) or _non_empty_text(
        attachment.attachment_name
    ):
        return None

    artifact_path = _non_empty_text(attachment.artifact_path)
    source_saved_path = _non_empty_text(attachment.source_saved_path)
    sha256 = _non_empty_text(attachment.sha256)
    exact_paths = [
        item
        for item in attachments
        if item.id != attachment.id
        and (
            (artifact_path and _non_empty_text(item.artifact_path) == artifact_path)
            or (
                source_saved_path
                and _non_empty_text(item.source_saved_path) == source_saved_path
            )
        )
    ]
    if exact_paths:
        fingerprints = {_non_empty_text(item.sha256) for item in [attachment, *exact_paths]} - {""}
        if len(fingerprints) > 1:
            return None
        return min(
            [attachment, *exact_paths],
            key=lambda item: (
                not bool(_non_empty_text(item.external_attachment_id)),
                not bool(_non_empty_text(item.attachment_name)),
                item.id,
            ),
        )

    if not sha256:
        return None
    sha_candidates = [
        item
        for item in attachments
        if item.id != attachment.id and _non_empty_text(item.sha256) == sha256
    ]
    identified_ids = {
        _non_empty_text(item.external_attachment_id)
        for item in sha_candidates
        if _non_empty_text(item.external_attachment_id)
    }
    if len(identified_ids) != 1:
        return None
    return min(
        sha_candidates,
        key=lambda item: (
            not bool(_non_empty_text(item.attachment_name)),
            item.id,
        ),
    )


def _merge_raw_attachment_metadata(
    canonical: MailAttachmentRecord,
    duplicate: MailAttachmentRecord,
) -> None:
    for field in (
        "external_attachment_id",
        "attachment_name",
        "content_type",
        "attachment_size",
        "source_saved_path",
        "artifact_path",
        "sha256",
        "preview_status",
        "file_name",
    ):
        if not getattr(canonical, field) and getattr(duplicate, field):
            setattr(canonical, field, getattr(duplicate, field))
    canonical.merged_ids = tuple(sorted({*canonical.merged_ids, duplicate.id, *duplicate.merged_ids}))
    preferred_statuses = {"downloaded", "exists_same_hash", "raw_synced"}
    if (
        duplicate.download_status in preferred_statuses
        and canonical.download_status not in preferred_statuses
    ):
        canonical.download_status = duplicate.download_status


async def reconcile_raw_mail_attachment_duplicates(
    db: AsyncSession,
) -> dict[str, int]:
    """Merge only provably identical blank-identity rows through the mail owner.

    附件清单记在邮件往来记录的读单结果里：在每封邮件的清单里合并、删掉重复的；老库里还指着重复附件号的
    审核记录、证据原件照旧改指到留下的那个（先提交老库，再写回邮件）。"""

    messages = [
        mail for mail in await mail_store.list_mails(with_body=False)
        if mail.source == "outlook" and mail.customer_key == _profile().customer_key
    ]
    duplicate_to_canonical: dict[int, int] = {}
    attachment_by_id: dict[int, MailAttachmentRecord] = {}
    mail_by_attachment: dict[int, MailRecord] = {}
    unresolved = 0
    for message in messages:
        attachments = list(message.attachments)
        attachment_by_id.update({item.id: item for item in attachments})
        mail_by_attachment.update({item.id: message for item in attachments})
        for attachment in attachments:
            if _non_empty_text(attachment.external_attachment_id) or _non_empty_text(
                attachment.attachment_name
            ):
                continue
            target = _raw_attachment_match_target(attachment, attachments)
            if target is None or target.id == attachment.id:
                unresolved += 1
                continue
            duplicate_to_canonical[attachment.id] = target.id

    def resolve_target(attachment_id: int) -> int:
        seen: set[int] = set()
        target_id = duplicate_to_canonical[attachment_id]
        while target_id in duplicate_to_canonical and target_id not in seen:
            seen.add(target_id)
            target_id = duplicate_to_canonical[target_id]
        return target_id

    duplicate_to_canonical = {
        duplicate_id: resolve_target(duplicate_id)
        for duplicate_id in duplicate_to_canonical
    }
    duplicate_ids = set(duplicate_to_canonical)
    duplicate_to_canonical = {
        duplicate_id: canonical_id
        for duplicate_id, canonical_id in duplicate_to_canonical.items()
        if canonical_id not in duplicate_ids and canonical_id != duplicate_id
    }
    if not duplicate_to_canonical:
        return {
            "removed_duplicates": 0,
            "reassigned_references": 0,
            "unresolved_blank_identity_rows": unresolved,
        }

    for duplicate_id, canonical_id in duplicate_to_canonical.items():
        _merge_raw_attachment_metadata(
            attachment_by_id[canonical_id],
            attachment_by_id[duplicate_id],
        )

    reassigned_references = 0
    # 邮件待审记在 ERPNext 待办上（待审存取口）：指到重复附件的改指到留下的那个，当场写回。
    for review in await review_todo_store.list_reviews("mail", attachment_ids=sorted(duplicate_to_canonical)):
        review.mail_attachment_id = duplicate_to_canonical[review.mail_attachment_id]
        await review_todo_store.save_review(review)
        reassigned_references += 1
    touched: dict[int, MailRecord] = {}
    for duplicate_id in duplicate_to_canonical:
        touched[mail_by_attachment[duplicate_id].id] = mail_by_attachment[duplicate_id]
    for message in touched.values():
        await mail_store.update_mail(
            message.id, expected_modified=message.modified,
            attachments=[item for item in message.attachments if item.id not in duplicate_to_canonical],
        )
    return {
        "removed_duplicates": len(duplicate_to_canonical),
        "reassigned_references": reassigned_references,
        "unresolved_blank_identity_rows": unresolved,
    }


# 收件导入会改到的邮件栏（老邮件只写回真改了的栏）。
_IMPORT_FIELDS = (
    "customer_key", "workflow_key", "received_at", "conversation_id", "folder", "from_email", "from_name",
    "subject", "body_text", "body_html", "body_sha1", "sync_batch_id", "sync_source", "status", "agent_status",
    "agent_classification", "agent_summary", "agent_suggestion_json", "review_status", "review_reason",
    "action_hint",
)


async def import_raw_mail_bundle_from_report(
    db: AsyncSession,
    *,
    report_dir: str | Path | None = None,
) -> dict[str, Any]:
    profile = _profile()
    profile.require_enabled()
    """Import Mac-synced raw mail bundle rows into durable mail tables."""

    root = _report_dir(report_dir)
    raw_rows = _read_csv(root / profile.raw_messages_csv)
    attachment_rows = _load_raw_attachment_rows(root)
    sync_batch_id = _raw_sync_batch_id(root, raw_rows)
    imported_messages = 0
    updated_messages = 0
    imported_attachments = 0
    silent_outgoing_non_invoice_ids: set[int] = set()
    silent_outgoing_invoice_ids: set[int] = set()

    # 收过的邮件一次取回（同来源、同外部邮件号认作同一封，取号最小的那封）。
    known: dict[str, MailRecord] = {}
    wanted_ids = [_stable_external_message_id(row) for row in raw_rows]
    for mail in await mail_store.list_mails(external_message_ids=wanted_ids) if wanted_ids else []:
        if mail.source == "outlook" and (
            mail.external_message_id not in known or mail.id < known[mail.external_message_id].id
        ):
            known[mail.external_message_id] = mail

    for row in raw_rows:
        external_message_id = _stable_external_message_id(row)
        existing = known.get(external_message_id)
        message_attachment_rows = attachment_rows.get(external_message_id, [])
        if existing is None:
            message = MailRecord(
                id=0,
                source="outlook",
                customer_key=profile.customer_key,
                workflow_key=profile.workflow_key,
                external_message_id=external_message_id,
                conversation_id=row.get("conversation_id") or None,
                folder=row.get("folder") or None,
                received_at=_parse_dt(row.get("received")),
                from_email=row.get("from_email") or None,
                from_name=row.get("from_name") or None,
                subject=row.get("subject") or None,
                body_text=row.get("body_text") or None,
                body_html=row.get("body_html") or None,
                body_sha1=row.get("body_sha1") or None,
                sync_batch_id=sync_batch_id,
                sync_source=profile.sync_source,
                status="pending",
                agent_status="not_run",
                review_status="needs_review",
                review_reason=row.get("raw_filter_reason") or profile.raw_candidate_review_reason,
                action_hint=profile.agent_action_hint,
                created_at=utc_now(),
            )
            before: dict[str, Any] | None = None
        else:
            message = existing
            before = {name: getattr(message, name) for name in _IMPORT_FIELDS}
            message.customer_key = profile.customer_key
            message.workflow_key = profile.workflow_key
            message.received_at = message.received_at or _parse_dt(row.get("received"))
            message.conversation_id = row.get("conversation_id") or message.conversation_id
            message.folder = row.get("folder") or message.folder
            message.from_email = row.get("from_email") or message.from_email
            message.from_name = row.get("from_name") or message.from_name
            message.subject = row.get("subject") or message.subject
            message.body_text = row.get("body_text") or message.body_text
            message.body_html = row.get("body_html") or message.body_html
            message.body_sha1 = row.get("body_sha1") or message.body_sha1
            message.sync_batch_id = sync_batch_id
            message.sync_source = profile.sync_source
            message.agent_status = message.agent_status or "not_run"
            if message.review_status not in TERMINAL_REVIEW_STATUSES:
                message.status = message.status if message.status not in {"done"} else "pending"
                message.review_status = message.review_status or "needs_review"
                message.review_reason = row.get("raw_filter_reason") or message.review_reason
                message.action_hint = message.action_hint or profile.agent_action_hint
            updated_messages += 1

        admission = apply_outgoing_mail_admission(
            message,
            attachment_names=tuple(
                str(item.get("attachment_name") or "")
                for item in message_attachment_rows
            ),
            evidence_types=tuple(
                "raw_mail_attachment" for _ in message_attachment_rows
            ),
            content_types=tuple(
                str(item.get("content_type") or "")
                for item in message_attachment_rows
            ),
        )
        if existing is None:
            # 收到就建往来记录（邮件号由邮件口接着往下排），附件随后挂上再写回清单。
            message = await mail_store.insert_mail(message)
            known[external_message_id] = message
            imported_messages += 1
        attachments_before = [dict(vars(item)) for item in message.attachments]

        for attachment_row in message_attachment_rows:
            attachment_name = str(attachment_row.get("attachment_name") or "").strip()
            external_attachment_id = str(
                attachment_row.get("attachment_id") or ""
            ).strip()
            sha256 = str(attachment_row.get("sha256") or "").strip()
            artifact_path = _report_artifact_path(
                root,
                attachment_row.get("artifact_path"),
            )
            source_saved_path = str(
                attachment_row.get("saved_path") or ""
            ).strip()
            existing_attachment = _find_existing_raw_mail_attachment(
                message.attachments,
                external_attachment_id=external_attachment_id,
                attachment_name=attachment_name,
                sha256=sha256,
                artifact_path=artifact_path,
                source_saved_path=source_saved_path,
            )
            if existing_attachment is None:
                now = utc_now()
                existing_attachment = MailAttachmentRecord(
                    id=mail_store.next_attachment_id(message), mail_message_id=message.id,
                    created_at=now, updated_at=now,
                )
                message.attachments.append(existing_attachment)
                imported_attachments += 1
            if external_attachment_id:
                existing_attachment.external_attachment_id = external_attachment_id
            if attachment_name:
                existing_attachment.attachment_name = attachment_name
            if attachment_row.get("content_type"):
                existing_attachment.content_type = attachment_row.get("content_type")
            if attachment_row.get("attachment_size") not in (None, ""):
                existing_attachment.attachment_size = _parse_int(
                    attachment_row.get("attachment_size")
                )
            existing_attachment.evidence_type = "raw_mail_attachment"
            incoming_download_status = str(
                attachment_row.get("download_status") or ""
            ).strip()
            good_download_statuses = {"downloaded", "exists_same_hash", "raw_synced"}
            if incoming_download_status and not (
                incoming_download_status == "failed"
                and existing_attachment.download_status in good_download_statuses
            ):
                existing_attachment.download_status = incoming_download_status
            if source_saved_path:
                existing_attachment.source_saved_path = source_saved_path
            if artifact_path:
                existing_attachment.artifact_path = artifact_path
            if sha256:
                existing_attachment.sha256 = sha256
            existing_attachment.preview_status = "raw_synced" if existing_attachment.artifact_path else existing_attachment.preview_status

        # 原件字节原样挂成这条往来记录的私有附件（同指纹挂过的邮件口跳过）；挂好的记下文件号，随清单一起写回。
        for attachment in message.attachments:
            if attachment.file_name:
                continue
            path = resolve_mail_attachment_path(attachment)
            if path is not None:
                attachment.file_name = await mail_store.attach_original(message, attachment, path.read_bytes())

        changes: dict[str, Any] = {}
        if [dict(vars(item)) for item in message.attachments] != attachments_before:
            changes["attachments"] = message.attachments
        if before is not None:
            changes.update({
                name: getattr(message, name) for name in _IMPORT_FIELDS if getattr(message, name) != before[name]
            })
        # 只有收件批次号变了（每次收件都会变）不写：往来记录每改一次 ERPNext 都记一条修改记录。
        if changes and set(changes) != {"sync_batch_id"}:
            message = await mail_store.update_mail(message.id, expected_modified=message.modified if "attachments" in changes else None, **changes)
            known[external_message_id] = message

        if admission == "outgoing_non_invoice":
            silent_outgoing_non_invoice_ids.add(int(message.id))
        elif admission == "outgoing_invoice":
            silent_outgoing_invoice_ids.add(int(message.id))

    attachment_reconciliation = (
        await reconcile_raw_mail_attachment_duplicates(db)
    )
    await db.commit()
    return {
        "report_dir": str(root),
        "raw_message_rows": len(raw_rows),
        "raw_attachment_rows": sum(len(items) for items in attachment_rows.values()),
        "imported_messages": imported_messages,
        "updated_messages": updated_messages,
        "imported_attachments": imported_attachments,
        "silent_outgoing_non_invoice": len(silent_outgoing_non_invoice_ids),
        "silent_outgoing_invoice": len(silent_outgoing_invoice_ids),
        "attachment_reconciliation": attachment_reconciliation,
    }


async def import_mail_workbench_from_report(
    db: AsyncSession,
    *,
    report_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Import the raw mail bundle synced into the report directory."""

    _profile().require_enabled()

    raw = await import_raw_mail_bundle_from_report(db, report_dir=report_dir)
    return {
        "report_dir": raw.get("report_dir"),
        "raw": raw,
        "report_consumed_messages": 0,
        "business_followup_notices": 0,
        "explanation_backfills": 0,
        "agent_runtime": "business_agent_semantic_runtime.v1",
        "raw_message_rows": raw.get("raw_message_rows", 0),
        "raw_attachment_rows": raw.get("raw_attachment_rows", 0),
        "imported_messages": int(raw.get("imported_messages", 0)),
        "updated_messages": int(raw.get("updated_messages", 0)),
        "imported_attachments": int(raw.get("imported_attachments", 0)),
    }


def is_outgoing_self(mail: Any) -> bool:
    """我方自己发出的邮件（发件地址是我方、或在“已发送”文件夹，且不是对方地址）。"""

    email = str(mail.from_email or "").lower()
    folder = str(mail.folder or "").lower()
    params = _profile().direction
    return all(str(token).lower() not in email for token in params.counterparty_email_tokens) and (
        any(str(token).lower() in email for token in params.own_email_tokens)
        or any(str(token).lower() in folder for token in params.sent_folder_tokens)
    )


def _newest_first(mails: list[MailRecord]) -> list[MailRecord]:
    """收到时刻倒序（没有收到时刻的排最后）、号倒序。"""

    return sorted(
        mails,
        key=lambda mail: (mail.received_at is not None, mail.received_at or datetime.min, mail.id),
        reverse=True,
    )


async def _customer_mails(customer_key: str, *, with_body: bool = False) -> list[MailRecord]:
    return [mail for mail in await mail_store.list_mails(with_body=with_body) if mail.customer_key == customer_key]


async def _display_mail_files(mails: list[MailRecord]) -> dict[int, dict[str, Any]]:
    if not any(mail.attachments for mail in mails):
        return {}
    erp = mail_store._ledger()
    try:
        return await find_mail_attachment_files(erp, mails)
    finally:
        await erp.close()


def _normalize_subject_for_report_match(value: Any) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"^(回复|答复|转发|fw|fwd|re)\s*[:：]\s*", "", text, flags=re.I)
    text = re.sub(r"\s+", " ", text)
    return text


def _thread_group_key(item: MailRecord) -> str:
    conversation_id = str(item.conversation_id or "").strip()
    if not conversation_id:
        return f"message:{item.id}"
    classification = _canonical_agent_classification(item.agent_classification) or "unclassified"
    if classification in _profile().thread_split_classifications:
        received_day = item.received_at.date().isoformat() if item.received_at else "no-date"
        subject = _normalize_subject_for_report_match(item.subject) or "no-subject"
        return f"conversation:{conversation_id}:{classification}:{received_day}:{subject}"
    return f"conversation:{conversation_id}:{classification}"


def _json_or_empty(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        loaded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _suggests_reply(mail: MailRecord) -> bool:
    """还没办结的客户来件，读单建议里说了要我方回复（或给了回复稿）。"""

    if mail.review_status not in OPEN_REVIEW_STATUSES - {"failed"} or mail_direction(mail)[0] != "incoming_customer":
        return False
    candidate = _json_or_empty(mail.agent_suggestion_json)
    understanding = candidate.get("mail_understanding")
    understanding = understanding if isinstance(understanding, dict) else {}
    followup = candidate.get("business_followup_summary")
    followup = followup if isinstance(followup, dict) else {}

    def first_text(*values: Any) -> str:
        return next((text for value in values if (text := " ".join(str(value or "").split())) and text != "-"), "")

    suggested_reply = first_text(
        understanding.get("suggested_reply_zh"), followup.get("suggested_reply_zh"), candidate.get("suggested_reply_zh"))
    combined = " ".join(filter(None, (
        suggested_reply,
        first_text(understanding.get("requested_action_zh"), candidate.get("business_next_step_zh"),
                   candidate.get("suggested_action_zh")),
        first_text(understanding.get("counterparty_intent_zh"), candidate.get("business_intent_summary_zh"),
                   candidate.get("business_summary_zh")),
    )))
    if not combined or any(token in combined[:240] for token in (
        "无需回复", "无须回复", "不需要回复", "不用回复", "无需单独回复", "不建议回复",
    )):
        return False
    return bool(suggested_reply or candidate.get("reply_assist_allowed")) or any(
        word in combined for word in ("回复", "答复", "告知", "确认", "补发", "重新发送", "提供", "请查收", "请确认"))


async def reply_required_mail_ids(db: AsyncSession) -> list[int]:
    """还等我方回复的客户邮件号，按会话最新来件先后；同一会话只出一封（读单出错的那封优先代表，出错的不算待回复）。"""

    customer_key = _profile().customer_key
    mails = await _customer_mails(customer_key)
    reply_ids = await mail_reply_required_ids(db, _profile().reply_tracking, mails, thread_mails=mails)
    pending = _newest_first([
        mail for mail in mails
        if not is_outgoing_self(mail) and (
            str(mail.agent_status or "") in TECHNICAL_FAILURE_STATUSES
            or mail.review_status in OPEN_REVIEW_STATUSES
            or mail.id in reply_ids
        )
    ])
    failures = await latest_source_technical_failures(db, source_refs=(f"mail:{mail.id}" for mail in pending))
    threads: dict[str, list[MailRecord]] = {}
    for mail in pending:
        threads.setdefault(_thread_group_key(mail), []).append(mail)
    found: list[int] = []
    for thread in threads.values():
        failed = next((mail for mail in thread if failures.get(f"mail:{mail.id}")), None)
        mail = failed or thread[0]
        if (failed is None and mail.id in reply_ids) or _suggests_reply(mail):
            found.append(int(mail.id))
    return found


async def get_mail_workbench_message_detail(db: AsyncSession, *, message_id: int) -> dict[str, Any] | None:
    """一封邮件的正文、状态和附件（总管读正文、复核回读状态用；页面直读往来记录）。"""

    row = await mail_store.get_mail(int(message_id))
    if row is None:
        return None
    files = await _display_mail_files([row])
    return {
        **{name: getattr(row, name) for name in (
            "external_message_id", "subject", "from_name", "from_email", "received_at", "status", "review_status",
            "customer_key", "body_sha1", "body_text",
        )},
        "mail_direction": mail_direction(row)[0],
        "display_body_text": mail_display_body_text(row),
        "attachment_count": len(row.attachments or []),
        "attachments": [
            {
                "id": item.id,
                "attachment_name": item.attachment_name or (files.get(item.id) or {}).get("file_name"),
                "content_type": item.content_type,
                "attachment_size": item.attachment_size,
                "download_status": item.download_status,
                "sha256": item.sha256,
                "has_artifact": files.get(item.id) is not None,
            }
            for item in row.attachments
        ],
    }
