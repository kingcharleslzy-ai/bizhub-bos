from __future__ import annotations

import json
import hashlib
import re
import logging
from copy import deepcopy
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.timeutils import utc_now
from backend.modules.platform.agent_runtime.public import (
    latest_source_technical_failures,
    source_cluster_store,
    read_decision_store,
)
from . import message_store
from .message_store import SourceMessage
from .review_payload_normalization import normalize_final_payload_business_date
from .wechat_context_relation_registry import (
    WECHAT_CONFIRMED_CONTEXT_OVERRIDES,
)
from .workbench_policy import (
    HeadlineSource,
    WorkbenchRecordFetchContext,
    WorkbenchSliceContext,
    presentation_category_for_group,
    presentation_category_labels,
    wechat_final_type_labels,
    workbench_policy,
)
from backend.modules.platform.agent_runtime.public import (
    ACTIVE_DECISION_STATES,
    decisions_for_source_objects,
    historical_wechat_payload_summary,
    historical_wechat_review_ai_summary,
    historical_wechat_review_issue_projection,
    latest_owner_payload,
    v3_review_issue_projection,
)
from .business_message_presentations import (
    PRESENTATION_SCHEMA_VERSION,
    load_business_message_presentations,
    persisted_presentation_payload,
)
from backend.modules.platform.agent_runtime.public import REVIEW_VERSION
from .business_message_presentations import (
    MessagePresentation,
    save_business_message_presentations,
)
from backend.modules.platform.agent_runtime.public import review_todo_store


logger = logging.getLogger(__name__)

WechatReview = review_todo_store.WechatReview
_REVIEW_SOURCE_BATCH = 200


async def _reviews_for_messages(message_ids: Sequence[int], *, by_message: bool = False,
                                **conditions: Any) -> list[WechatReview]:
    """这几条消息上的微信待审（待审记在 ERPNext 待办上，经待审存取口取），按建立时刻倒序、号倒序
    （老写法 ``order_by(created_at.desc(), id.desc())``）；``by_message`` 再按消息号先后
    （老写法 ``order_by(wechat_message_id, created_at.desc(), id.desc())``）。消息号多时分批查。"""
    ids = sorted({int(value) for value in message_ids})
    found: list[WechatReview] = []
    for start in range(0, len(ids), _REVIEW_SOURCE_BATCH):
        found.extend(await review_todo_store.list_reviews(
            "wechat", source_ids=ids[start:start + _REVIEW_SOURCE_BATCH], **conditions))
    found.sort(key=lambda review: (review.created_at or datetime.min, review.id), reverse=True)
    if by_message:
        found.sort(key=lambda review: int(review.wechat_message_id or 0))
    return found

WECHAT_PRESENTATION_TERMINAL_CLUSTER_STATUSES = {
    "superseded",
    "cancelled",
}

WORKBENCH_OWNER_APPLY_PARSE_STATUSES = {"agent_ready"}
WORKBENCH_TECHNICAL_FAILURE_PARSE_STATUSES = {"failed", "semantic_quarantined"}
_PRESENTATION_RESOLVED_PARSE_STATUSES = {"parsed", "reviewed", "skipped", "ignored", "recalled"}
_MESSAGE_ID_CHUNK = 200


async def _messages_by_ids(message_ids: Sequence[int] | set[int], *, with_links: bool = False) -> list[SourceMessage]:
    """按号取群消息（经消息口），按号从小到大排，和原来按主键取回的顺序一样；号多时分几次取。"""

    ids = sorted({int(value) for value in message_ids if int(value) > 0})
    found: dict[int, SourceMessage] = {}
    for start in range(0, len(ids), _MESSAGE_ID_CHUNK):
        found.update(await message_store.get_messages(ids[start:start + _MESSAGE_ID_CHUNK], with_links=with_links))
    return [found[key] for key in sorted(found)]


# 图片已读取但没有业务结果的观察文案与人话版本（headline 与读时转换共用）。
AGENT_IMAGE_READ_TEXT = "图片内容已自动识别"
AGENT_IMAGE_READ_HUMAN_TEXT = "图片已看过，无新业务"
ACK_TEXTS = {
    "收到",
    "收",
    "ok",
    "okay",
    "好的",
    "好",
    "嗯",
    "明白",
    "了解",
    "已收到",
    "收到ok",
    "ok收到",
}


def _json_loads(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _is_linked_context_payload(payload: dict[str, Any], *, parsed_type: str = "") -> bool:
    kind = str(payload.get("kind") or "").strip()
    parsed = str(parsed_type or "").strip()
    return "linked_context" in kind or "linked_context" in parsed


def _is_review_context_payload(payload: dict[str, Any], *, parsed_type: str = "") -> bool:
    return bool(
        payload.get("review_context") is True
        or str(parsed_type or "").strip() == "business_agent_review_context"
    )


def _review_payload(review: WechatReview) -> dict[str, Any]:
    return _json_loads(review.final_data_json or review.suggested_data_json)


def _compact_display_text(value: Any, *, limit: int = 180) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return f"{text[:limit - 1]}..."


def _message_payload(message: SourceMessage) -> dict[str, Any]:
    return _json_loads(message.parsed_data_json)


def _payload_business_keys(payload: dict[str, Any]) -> list[str]:
    technical_keys = {
        "kind",
        "primary_message_id",
        "linked_context_message_ids",
        "context_message_ids",
        "source_message_ids",
        "source_review_message_ids",
        "evidence_message_ids",
    }
    return [
        key
        for key, value in payload.items()
        if not str(key).startswith("_")
        and key not in technical_keys
        and value not in (None, "", [], {})
    ]


def _payload_has_business_data(payload: dict[str, Any]) -> bool:
    return bool(_payload_business_keys(payload))


def _payload_text(payload: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, (list, dict)):
            continue
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _normalized_short_text(value: Any) -> str:
    text = str(value or "").strip().lower()
    for char in " \t\r\n。.!！,，、~～[]【】()（）":
        text = text.replace(char, "")
    return text


def _is_acknowledgement_text(message: SourceMessage, payload: dict[str, Any]) -> bool:
    reason = str(payload.get("reason") or payload.get("_review_reason") or "").strip()
    if reason == "acknowledgement_text":
        return True
    text = _normalized_short_text(message.content)
    if text in ACK_TEXTS:
        return True
    return len(text) <= 8 and (text.startswith("收到") or text in {"ok", "好的", "好"})


def _review_problem(review: WechatReview) -> tuple[str, str]:
    """这条待审给人看的问题：一句话概括，和逐条里的第一条。"""

    payload = _review_payload(review)
    if payload.get("schema_version") == REVIEW_VERSION:
        issues = v3_review_issue_projection(payload)
    else:
        issues = historical_wechat_review_issue_projection(
            payload=payload,
            review_status=review.review_status,
            final_type=review.final_type,
            suggested_type=review.suggested_type,
        )
    editable_errors, _system_errors, item_issues, problem_summary = issues
    return (
        problem_summary or str(payload.get("_review_reason") or "").strip(),
        str((editable_errors or item_issues or [""])[0] or ""),
    )


def _review_display_text(reviews: list[WechatReview]) -> str:
    for review in reviews:
        payload = _review_payload(review)
        problem, first_issue = _review_problem(review)
        ai_summary = (
            None if payload.get("schema_version") == REVIEW_VERSION
            else historical_wechat_review_ai_summary(payload)
        )
        text = problem or ai_summary or first_issue
        if text:
            return _compact_display_text(text, limit=220)
    return ""


def _payload_summary_text(payload: dict[str, Any]) -> str:
    direct = _payload_text(
        payload,
        "business_summary_zh",
        "ai_advice_zh",
        "human_review_hint_zh",
        "suggested_action_zh",
        "summary",
        "notes",
        "description",
        "reason",
    )
    if direct:
        return direct
    return historical_wechat_payload_summary(payload)


def _structured_display_value(value: Any, *, field: str = "") -> str:
    if value in (None, "", [], {}):
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple, set)):
        items = [_structured_display_value(item) for item in value]
        return "、".join(item for item in items if item)
    if isinstance(value, dict):
        return ""
    if isinstance(value, float) and value.is_integer():
        text = str(int(value))
    else:
        text = str(value).strip()
    if not text:
        return ""
    if field in {"weight_g", "total_weight_g"} and not text.lower().endswith("g"):
        return f"{text}g"
    if field == "quality":
        return {
            "good": "成品",
            "defective": "次品",
            "scrap": "废品",
        }.get(text.lower(), text)
    return text


def _written_section(
    title: str,
    rows: list[dict[str, Any]],
    fields: Sequence[str],
    value_labels: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """正式表回读的几行摆成一段（标题＋有值的栏）。栏里的英文值怎么说由写这张表的模块给。"""

    normalized: list[dict[str, str]] = []
    for row in rows:
        values = {
            field: _presentation_business_text(_structured_display_value(
                (value_labels or {}).get(field, {}).get(str(row.get(field) or "").strip(), row.get(field)),
                field=field,
            ), limit=500)
            for field in fields
        }
        if values := {field: value for field, value in values.items() if value}:
            normalized.append(values)
    return [{"title": title, "rows": normalized}] if normalized else []


def _wechat_formal_sections(business_records: dict[str, Any]) -> list[dict[str, Any]]:
    """已写成的业务事实，只从正式表回读，不用读单草稿。"""

    sections = _written_section("已写入的单据", _document_rows(business_records),
                                ("doc_label", "business_date", "party_name", "goods", "amount"))
    for section in workbench_policy().written_sections:
        sections += _written_section(section.title, business_records.get(section.record_key) or [],
                                     section.fields, section.value_labels)
    return sections


def _business_record_summary(business_records: dict[str, Any] | None) -> str:
    if not business_records:
        return ""
    summary = business_records.get("summary") if isinstance(business_records, dict) else {}
    if not isinstance(summary, dict):
        return ""
    # 先说 ERPNext 里写出的单据（“销售发货单 1 张”），再说各模块逐行回读的。
    documents = [f"{label} {int(count)} 张" for label, count in summary.get("erpnext_document_labels") or ()
                 if int(count or 0) > 0]
    parts: list[tuple[str, Any]] = []
    for source in workbench_policy().record_sources:
        if source.summary_rows is None:
            continue
        parts.extend(source.summary_rows(summary))
    # 计数说成带单位的说法（“客户退货事件 2 条”），不再拼“事件2”这类系统话。
    visible = [f"{label} {int(value)} 条" for label, value in parts if int(value or 0) > 0]
    return "、".join([*documents, *visible])


def _linked_context_primary_message_id(message: SourceMessage) -> int | None:
    payload = _json_loads(message.parsed_data_json)
    if not _is_linked_context_payload(payload, parsed_type=str(message.parsed_type or "").strip()):
        return None
    raw_id = payload.get("primary_message_id")
    if isinstance(raw_id, bool):
        return None
    try:
        primary_id = int(raw_id)
    except (TypeError, ValueError):
        return None
    if primary_id <= 0 or primary_id == message.id:
        return None
    return primary_id


def _review_context_primary_message_id(message: SourceMessage) -> int | None:
    payload = _json_loads(message.parsed_data_json)
    if not _is_review_context_payload(
        payload,
        parsed_type=str(message.parsed_type or "").strip(),
    ):
        return None
    raw_ids = payload.get("review_projection_source_ids")
    if not isinstance(raw_ids, list):
        return None
    primary_ids: list[int] = []
    for raw_id in raw_ids:
        if isinstance(raw_id, bool):
            continue
        try:
            primary_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if primary_id > 0 and primary_id != message.id and primary_id not in primary_ids:
            primary_ids.append(primary_id)
    return primary_ids[0] if len(primary_ids) == 1 else None


async def _workbench_review_target(db: AsyncSession, message: SourceMessage) -> SourceMessage:
    primary_id = _review_context_primary_message_id(message)
    if primary_id is None:
        primary_id = _linked_context_primary_message_id(message)
    if primary_id is None:
        return message
    primary = await message_store.get_message(primary_id)
    if primary is None:
        return message
    return primary


def _business_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


# 消息写出的 ERPNext 已提交单据（按“来源消息”栏一次读回）：外壳自己的记录键，各模块的回读都在它旁边。
ERPNEXT_DOCUMENT_KEY = "erpnext_documents"
# 模块行里指向库存凭证的栏：模块已经逐行说过的凭证，“已写入的单据”不再列一遍。
_DOCUMENT_REFERENCE_FIELDS = ("stock_entry", "stock_entries")


async def _read_message_documents(message_ids: Sequence[int]) -> list[dict[str, Any]]:
    """按来源消息栏读回单据；没接 ERPNext 的部署没有单据。这条消息记成了什么是程序要读全的事实，通用版用读单账号读。"""
    try:
        erp = message_store._operations("ErpClient").for_reader_records()
    except message_store._operations("LedgerUnavailable"):
        return []
    try:
        return await message_store._operations("read_source_message_documents")(erp, message_ids)
    finally:
        await erp.close()


def _document_goods(lines: list[dict[str, Any]]) -> str:
    groups: dict[tuple[str, str], list[Decimal]] = {}
    for line in lines:
        key = (str(line.get("item_name") or line.get("item_code") or "").strip(), str(line.get("uom") or "").strip())
        groups.setdefault(key, []).append(Decimal(str(line.get("qty") or 0)))
    parts = []
    for (item, uom), quantities in groups.items():
        total = f"{sum(quantities, Decimal(0)).normalize():f} {uom}".strip()
        parts.append(f"{item} {len(quantities)} 件，共 {total}" if len(quantities) > 1 else f"{item} {total}")
    return "；".join(part for part in parts if part.strip())


def _document_rows(records: dict[str, Any]) -> list[dict[str, Any]]:
    """“已写入的单据”一栏：每张单一行；模块已逐行说过的库存凭证不重复。"""
    covered: set[str] = set()
    for key, rows in records.items():
        if key == ERPNEXT_DOCUMENT_KEY or not isinstance(rows, list):
            continue
        for row in rows:
            for field_name in _DOCUMENT_REFERENCE_FIELDS:
                value = row.get(field_name) if isinstance(row, dict) else None
                covered.update(str(item) for item in (value if isinstance(value, (list, tuple)) else [value]) if item)
    return [
        {"id": doc["name"], "doctype": doc["doctype"], "doc_label": doc["label"],
         "business_date": _business_value(doc.get("posting_date")), "party_name": doc.get("party_name"),
         "goods": "；".join(filter(None, (_document_goods(doc.get("lines") or []), doc.get("advance") and f"先前付的已抵 {doc['advance']:.2f} 元"))),
         "amount": _business_value(doc.get("amount")),
         "source_wechat_message_id": doc["source_wechat_message_id"]}
        for doc in records.get(ERPNEXT_DOCUMENT_KEY) or []
        if doc["name"] not in covered
    ]


def _summarize_workbench_business_records(
    records: dict[str, Any],
    *,
    message_ids: list[int],
) -> dict[str, Any]:
    labels: dict[str, int] = {}
    for doc in records.get(ERPNEXT_DOCUMENT_KEY) or []:
        labels[doc["label"]] = labels.get(doc["label"], 0) + 1
    summary: dict[str, Any] = {"message_ids": list(message_ids),
                               "erpnext_document_count": sum(labels.values()),
                               "erpnext_document_labels": sorted(labels.items())}
    for source in workbench_policy().record_sources:
        if source.summarize is None:
            continue
        for key, value in (source.summarize(records) or {}).items():
            if key in summary:
                raise ValueError(f"workbench_business_summary_duplicate:{key}")
            summary[key] = value
    return summary


def _slice_workbench_business_records(
    records: dict[str, Any],
    *,
    message_ids: list[int],
) -> dict[str, Any]:
    context = WorkbenchSliceContext(
        records=records,
        selected_ids={int(value) for value in message_ids},
        projection_index=records.get("_projection_source_index") or {},
    )
    sliced: dict[str, Any] = {ERPNEXT_DOCUMENT_KEY: context.direct(
        records.get(ERPNEXT_DOCUMENT_KEY) or [], "source_wechat_message_id")}
    for source in workbench_policy().record_sources:
        if source.slice is None:
            continue
        sliced.update(source.slice(context) or {})
    sliced["summary"] = _summarize_workbench_business_records(
        sliced,
        message_ids=message_ids,
    )
    return sliced


async def _workbench_business_records(
    db: AsyncSession,
    *,
    message_ids: list[int],
    include_projection_index: bool = False,
) -> dict[str, Any]:
    """Read back the formal business facts each Owner module writes.

    The queries, row shapes and per-table counts belong to those Owners and
    arrive as ordered ``record_sources``; this shell only resolves the shared
    source context once and assembles the contributions in the frozen order.
    """

    record_sources = workbench_policy().record_sources
    normalized_ids = sorted({int(item) for item in message_ids if int(item) > 0})
    if not normalized_ids:
        empty: dict[str, Any] = {
            record_key: []
            for source in record_sources
            for record_key in source.record_keys
        }
        empty[ERPNEXT_DOCUMENT_KEY] = []
        empty["summary"] = {}
        return empty
    source_details = [f"message:{message_id}" for message_id in normalized_ids]

    source_messages = await _messages_by_ids(normalized_ids)
    review_source_rows = [
        (review.id, review.wechat_message_id) for review in await _reviews_for_messages(normalized_ids)
    ]
    review_source_message_ids = {
        f"review:{int(review_id)}": int(message_id)
        for review_id, message_id in review_source_rows
    }

    documents = await _read_message_documents(normalized_ids)
    records: dict[str, Any] = {ERPNEXT_DOCUMENT_KEY: documents}
    projection_index: dict[str, dict[str, list[int]]] = {}
    context = WorkbenchRecordFetchContext(
        message_ids=tuple(normalized_ids),
        source_details=tuple(source_details),
        source_messages=tuple(source_messages),
        review_source_message_ids=review_source_message_ids,
        business_value=_business_value,
        produced=records,
        projection_index=projection_index,
        documents=tuple(documents),
    )
    for source in record_sources:
        if source.fetch is None:
            continue
        records.update(await source.fetch(db, context) or {})
    if include_projection_index:
        records["_projection_source_index"] = projection_index
    records["summary"] = _summarize_workbench_business_records(
        records,
        message_ids=normalized_ids,
    )
    return records


def _linked_document_summary(messages: Iterable[SourceMessage]) -> str:
    """客户订单、增值税发票没有“来源消息”栏，按栏读不到，但单已经挂在消息上：照挂的单说一句（“增值税发票 1 张”）。

    为什么：不然已经入账的发票，消息上写的是“没认出要记的业务，看看是不是漏记了”（#4795）。"""

    document_label = message_store._operations("document_label")
    kinds = Counter(doctype for doctype, _name in dict.fromkeys(link for message in messages for link in message.links)
                    if doctype not in {"Contact", "Customer", "Supplier", "Communication", "File", "ToDo"})
    return "、".join(f"{document_label(doctype)} {count} 张" for doctype, count in sorted(kinds.items()))


def _wechat_presentation_category(group_name: str) -> str:
    return presentation_category_for_group(group_name)


def _presentation_business_text(value: Any, *, limit: int = 1000) -> str:
    text_value = " ".join(str(value or "").split()).strip()
    text_value = re.sub(r"\[(?:review|business_agent_[^\]]+)\]\s*", "", text_value)
    text_value = (
        text_value.replace("未上盘废片", "未上盘次品")
        .replace("废片数量", "未上盘次品数量")
        .replace("formal_structured", "已正式写入")
        .replace("linked_context", "关联上下文")
        .replace("图片内容已由 Agent 读取", AGENT_IMAGE_READ_TEXT)
    )
    if len(text_value) <= limit:
        return text_value
    return f"{text_value[: max(1, limit - 1)]}…"


def _formal_business_summary(
    *,
    category: str,
    business_records: dict[str, Any],
) -> str:
    summary = business_records.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    category_summary = workbench_policy().category_formal_summaries.get(category)
    if category_summary is not None:
        owned_summary = category_summary(summary)
        if owned_summary:
            return owned_summary
    return _presentation_business_text(
        _business_record_summary(business_records),
        limit=500,
    )


def _decision_wechat_source_ids(row: Any) -> list[int]:
    payload = _json_loads(row.decision_json)
    owner_command = payload.get("owner_command")
    owner_command = owner_command if isinstance(owner_command, dict) else {}
    source_refs = owner_command.get("source_refs")
    if not isinstance(source_refs, list):
        source_refs = []
    result: list[int] = []
    for raw_ref in source_refs:
        text = str(raw_ref or "")
        if not text.startswith("wechat:"):
            continue
        raw_id = text.removeprefix("wechat:")
        if raw_id.isdigit() and int(raw_id) not in result:
            result.append(int(raw_id))
    return result


async def _wechat_decision_relation_ids(
    db: AsyncSession,
    *,
    source_ids: list[int],
) -> dict[int, list[int]]:
    """Project explicit multi-source Decision relations symmetrically."""

    normalized_ids = sorted({int(value) for value in source_ids if int(value) > 0})
    if not normalized_ids:
        return {}
    # 读单决定在 ERPNext：原来一句“来源号在这些里，或决定内容里提到 wechat:<号>”拆成按来源号查一次、每个号按内容查一次。
    matched_rows = list(await read_decision_store.list_decisions(
        source_kind="wechat", source_ids=[str(value) for value in normalized_ids], blobs=()))
    for source_id in normalized_ids:
        matched_rows.extend(await read_decision_store.list_decisions(
            source_kind="wechat", json_contains=f'"wechat:{source_id}"', blobs=()))
    source_keys = sorted({str(row.source_key) for row in matched_rows})
    if not source_keys:
        return {}
    # 同一来源键里新的在前（原来按来源键、号倒序）。
    rows = sorted(await read_decision_store.list_decisions(source_keys=source_keys, newest_first=True),
                  key=lambda row: str(row.source_key))
    by_key: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        by_key[str(row.source_key)].append(row)
    target_set = set(normalized_ids)
    relations: dict[int, list[int]] = defaultdict(list)
    for source_rows in by_key.values():
        selected = next(
            (row for row in source_rows if row.state in ACTIVE_DECISION_STATES),
            source_rows[0],
        )
        relation_ids = _decision_wechat_source_ids(selected)
        if len(relation_ids) < 2 or not target_set.intersection(relation_ids):
            continue
        for source_id in relation_ids:
            for related_id in relation_ids:
                if related_id not in relations[source_id]:
                    relations[source_id].append(related_id)
    return dict(relations)


def _wechat_ids_from_source_refs(raw_refs: Any) -> list[int]:
    if not isinstance(raw_refs, list):
        return []
    result: list[int] = []
    for raw_ref in raw_refs:
        text = str(raw_ref or "").strip()
        if not text.startswith("wechat:"):
            continue
        raw_id = text.removeprefix("wechat:")
        if raw_id.isdigit() and int(raw_id) not in result:
            result.append(int(raw_id))
    return result


def _confirmed_context_override_source_ids(
    cluster_id: str,
) -> list[int]:
    override = WECHAT_CONFIRMED_CONTEXT_OVERRIDES.get(str(cluster_id or ""))
    if not override:
        return []
    return _wechat_ids_from_source_refs(
        [
            step.get("source_ref")
            for step in override.get("steps") or []
            if isinstance(step, dict)
        ]
    )


def _wechat_prior_context_ids(cluster: Any) -> list[int]:
    prior = _json_loads(cluster.result_json).get("prior_context")
    return _wechat_ids_from_source_refs(prior.get("source_refs")) if isinstance(prior, dict) else []


async def _wechat_source_business_dates(
    db: AsyncSession,
    source_ids: set[int],
) -> dict[int, str]:
    """Each source's business day from its latest non-terminal SourceCluster.

    A source no Agent run covered (e.g. a chat line it skipped) keeps the day it was sent.
    """

    pairs = await source_cluster_store.source_history(
        source_kind="wechat",
        source_ids=[str(value) for value in source_ids],
        exclude_statuses=tuple(WECHAT_PRESENTATION_TERMINAL_CLUSTER_STATUSES),
    )
    # 按批次号从小到大，后来的批次盖前面的（原来 order by 批次号）。
    pairs.sort(key=lambda pair: pair[1].id)
    dates = {int(member.source_id): str(cluster.business_date) for member, cluster in pairs}
    uncovered = set(source_ids) - set(dates)
    if uncovered:
        dates.update(
            (int(message.id), message.wechat_timestamp.date().isoformat())
            for message in await _messages_by_ids(uncovered)
            if message.wechat_timestamp is not None
        )
    return dates


def _wechat_cluster_relation_groups(
    cluster: Any,
    *,
    member_source_ids: list[int],
    business_dates: dict[int, str],
) -> list[dict[str, Any]]:
    """Return business-event relations inside a transport SourceCluster.

    A SourceCluster bounds one model run; it is not itself proof that every
    source belongs to one business event.  The Agent's context_groups are the
    cross-candidate authority. Candidate source_refs remain the relation for a
    single candidate, while a narrow owner-confirmed override can preserve a
    historical decision made before context_groups existed.
    """

    member_set = set(member_source_ids)
    result_payload = _json_loads(cluster.result_json)
    candidate_rows: list[dict[str, Any]] = []
    for key in ("compiled", "executions"):
        candidate_rows.extend(
            item
            for item in result_payload.get(key) or []
            if isinstance(item, dict)
        )
    semantic = result_payload.get("semantic_candidates")
    if isinstance(semantic, dict):
        candidate_rows.extend(
            item
            for item in semantic.get("candidates") or []
            if isinstance(item, dict)
        )
    for window in result_payload.get("window_results") or []:
        if not isinstance(window, dict):
            continue
        window_semantic = window.get("semantic_candidates")
        if not isinstance(window_semantic, dict):
            continue
        candidate_rows.extend(
            item
            for item in window_semantic.get("candidates") or []
            if isinstance(item, dict)
        )

    groups: list[dict[str, Any]] = []
    seen: set[tuple[int, ...]] = set()
    semantic_payloads: list[dict[str, Any]] = []
    if isinstance(semantic, dict):
        semantic_payloads.append(semantic)
    semantic_payloads.extend(
        window.get("semantic_candidates")
        for window in result_payload.get("window_results") or []
        if isinstance(window, dict)
        and isinstance(window.get("semantic_candidates"), dict)
    )
    for semantic_payload in semantic_payloads:
        for context_group in semantic_payload.get("context_groups") or []:
            if not isinstance(context_group, dict):
                continue
            steps = [
                dict(step)
                for step in context_group.get("steps") or []
                if isinstance(step, dict)
            ]
            relation_ids = [
                source_id
                for source_id in _wechat_ids_from_source_refs(
                    [step.get("source_ref") for step in steps]
                )
                if source_id in member_set
            ]
            relation_key = tuple(dict.fromkeys(relation_ids))
            if len(relation_key) < 2 or relation_key in seen:
                continue
            seen.add(relation_key)
            groups.append(
                {
                    "source_ids": list(relation_key),
                    "basis": "agent_context_group",
                    "context_steps": steps,
                }
            )

    prior_context_payload = result_payload.get("prior_context")
    prior_context_payload = (
        prior_context_payload
        if isinstance(prior_context_payload, dict)
        else {}
    )
    supplied_prior_ids = set(
        _wechat_ids_from_source_refs(prior_context_payload.get("source_refs"))
    )
    for context_group in result_payload.get("historical_context_groups") or []:
        if not isinstance(context_group, dict):
            continue
        steps = [
            dict(step)
            for step in context_group.get("steps") or []
            if isinstance(step, dict)
        ]
        relation_key = tuple(
            dict.fromkeys(
                _wechat_ids_from_source_refs(
                    [step.get("source_ref") for step in steps]
                )
            )
        )
        relation_set = set(relation_key)
        if (
            len(relation_key) < 2
            or not relation_set.intersection(member_set)
            or relation_set.issubset(member_set)
            or not (relation_set - member_set).issubset(supplied_prior_ids)
            or relation_key in seen
        ):
            continue
        seen.add(relation_key)
        # 一个包是一件事：只并同一业务日互补的来源；别的业务日的来源只是参考，
        # 否则“今天的接着昨天的”会一天连一天，把多天的明细拼进同一个包。
        same_day = [
            source_id
            for source_id in relation_key
            if source_id in member_set
            or business_dates.get(source_id) == str(cluster.business_date)
        ]
        if len(same_day) < 2:
            continue
        groups.append(
            {
                "source_ids": same_day,
                "basis": "agent_historical_context_group",
                "context_steps": [
                    step
                    for step in steps
                    if set(_wechat_ids_from_source_refs([step.get("source_ref")])) & set(same_day)
                ],
            }
        )

    confirmed_override = WECHAT_CONFIRMED_CONTEXT_OVERRIDES.get(
        str(cluster.cluster_id or "")
    )
    if confirmed_override:
        steps = [dict(step) for step in confirmed_override.get("steps") or []]
        relation_key = tuple(
            source_id
            for source_id in _wechat_ids_from_source_refs(
                [step.get("source_ref") for step in steps]
            )
            if source_id in member_set
        )
        if len(relation_key) > 1 and relation_key not in seen:
            seen.add(relation_key)
            groups.append(
                {
                    "source_ids": list(relation_key),
                    "basis": "business_owner_confirmed",
                    "context_steps": steps,
                }
            )

    for candidate in candidate_rows:
        relation_ids = [
            source_id
            for source_id in _wechat_ids_from_source_refs(
                candidate.get("source_refs")
            )
            if source_id in member_set
        ]
        relation_key = tuple(dict.fromkeys(relation_ids))
        if not relation_key or relation_key in seen:
            continue
        seen.add(relation_key)
        groups.append(
            {
                "source_ids": list(relation_key),
                "basis": "semantic_candidate",
                "context_steps": [],
            }
        )
    return groups


async def _wechat_relation_clusters(
    frontier_source_ids: set[int],
    override_cluster_ids: list[str],
) -> list[Any]:
    """还没结束的读单批次里：有群消息成员属于这些来源的，加上点名确认过关联的那几批（要有群消息成员）。
    原来是“成员 join 批次 where 群消息 and (来源在内 or 批次号在内) and 状态不是终态”。"""

    terminal = tuple(WECHAT_PRESENTATION_TERMINAL_CLUSTER_STATUSES)
    found: dict[int, Any] = {}
    if frontier_source_ids:
        members = await source_cluster_store.list_members(
            source_kind="wechat",
            source_ids=[str(value) for value in sorted(frontier_source_ids)],
        )
        for cluster in await source_cluster_store.list_clusters(
            ids={member.cluster_id for member in members},
            exclude_statuses=terminal,
            blobs=("result_json",),
        ) if members else []:
            found[int(cluster.id)] = cluster
    if override_cluster_ids:
        named = await source_cluster_store.list_clusters(
            cluster_ids=override_cluster_ids,
            exclude_statuses=terminal,
            blobs=("result_json",),
        )
        with_wechat = {
            member.cluster_id
            for member in await source_cluster_store.list_members(
                cluster_ids=[int(cluster.id) for cluster in named],
                source_kind="wechat",
            )
        } if named else set()
        for cluster in named:
            if int(cluster.id) in with_wechat:
                found.setdefault(int(cluster.id), cluster)
    return list(found.values())


async def _wechat_event_packages(
    db: AsyncSession,
    *,
    source_ids: list[int],
) -> dict[int, dict[str, Any]]:
    normalized_ids = sorted({int(value) for value in source_ids if int(value) > 0})
    if not normalized_ids:
        return {}
    override_cluster_ids = [
        cluster_id
        for cluster_id in WECHAT_CONFIRMED_CONTEXT_OVERRIDES
        if set(_confirmed_context_override_source_ids(cluster_id))
        & set(normalized_ids)
    ]
    selected_cluster_by_source: dict[int, Any] = {}
    clusters_by_row_id: dict[int, Any] = {}
    members_by_cluster: dict[int, list[Any]] = defaultdict(list)
    explored_source_ids: set[int] = set()
    business_dates: dict[int, str] = {}
    frontier_source_ids = set(normalized_ids)
    include_overrides = True
    while frontier_source_ids or include_overrides:
        cluster_rows = await _wechat_relation_clusters(
            frontier_source_ids,
            override_cluster_ids if include_overrides else [],
        )
        explored_source_ids.update(frontier_source_ids)
        include_overrides = False
        new_cluster_ids: list[int] = []
        for cluster in cluster_rows:
            cluster_row_id = int(cluster.id)
            if cluster_row_id in clusters_by_row_id:
                continue
            clusters_by_row_id[cluster_row_id] = cluster
            new_cluster_ids.append(cluster_row_id)
        if not new_cluster_ids:
            frontier_source_ids = set()
            continue
        connected_source_ids = set(explored_source_ids)
        new_members = await source_cluster_store.list_members(
            cluster_ids=new_cluster_ids,
            source_kind="wechat",
        )
        for member in new_members:
            members_by_cluster[int(member.cluster_id)].append(member)
        undated = {
            source_id
            for cluster_row_id in new_cluster_ids
            for source_id in _wechat_prior_context_ids(clusters_by_row_id[cluster_row_id])
        } - set(business_dates)
        if undated:
            business_dates.update(await _wechat_source_business_dates(db, undated))
        next_frontier: set[int] = set()
        for cluster_row_id in new_cluster_ids:
            cluster = clusters_by_row_id[cluster_row_id]
            member_source_ids = [
                int(member.source_id)
                for member in members_by_cluster[cluster_row_id]
                if str(member.source_id or "").isdigit()
            ]
            for relation_group in _wechat_cluster_relation_groups(
                cluster,
                member_source_ids=member_source_ids,
                business_dates=business_dates,
            ):
                relation_ids = {
                    int(value)
                    for value in relation_group.get("source_ids") or []
                }
                if relation_ids & connected_source_ids:
                    next_frontier.update(relation_ids - explored_source_ids)
        frontier_source_ids = next_frontier

    selected_cluster_by_key = {
        str(cluster.cluster_id or ""): cluster
        for cluster in clusters_by_row_id.values()
    }
    clusters_by_source: dict[int, list[Any]] = defaultdict(list)
    for cluster_row_id, members in members_by_cluster.items():
        cluster = clusters_by_row_id[cluster_row_id]
        for member in members:
            raw_source_id = str(member.source_id or "")
            if raw_source_id.isdigit():
                clusters_by_source[int(raw_source_id)].append(cluster)
    for source_id, clusters in clusters_by_source.items():
        selected_cluster_by_source[source_id] = max(
            clusters,
            key=lambda cluster: int(cluster.id),
        )
    for cluster_id in override_cluster_ids:
        cluster = selected_cluster_by_key.get(cluster_id)
        if cluster is None:
            continue
        for override_source_id in _confirmed_context_override_source_ids(
            cluster_id
        ):
            selected_cluster_by_source.setdefault(override_source_id, cluster)
    # Every non-terminal cluster touching the target set contributes only its
    # Agent/Owner-confirmed relation edges.  A newer singleton execution must
    # not erase a relation already confirmed by an older execution.
    cluster_ids = sorted(clusters_by_row_id)
    explicit_cluster_relation_source_ids: set[int] = set()
    for cluster_row_id, cluster in clusters_by_row_id.items():
        member_source_ids = [
            int(member.source_id)
            for member in members_by_cluster[cluster_row_id]
            if str(member.source_id or "").isdigit()
        ]
        for relation_group in _wechat_cluster_relation_groups(
            cluster,
            member_source_ids=member_source_ids,
            business_dates=business_dates,
        ):
            explicit_cluster_relation_source_ids.update(
                int(source_id)
                for source_id in relation_group.get("source_ids") or []
            )

    expanded_member_ids = sorted(
        set(normalized_ids)
        | {
            int(member.source_id)
            for members in members_by_cluster.values()
            for member in members
            if str(member.source_id or "").isdigit()
        }
        | {
            source_id
            for cluster_id in override_cluster_ids
            for source_id in _confirmed_context_override_source_ids(cluster_id)
        }
        | explicit_cluster_relation_source_ids
    )
    target_messages = await _messages_by_ids(expanded_member_ids)
    target_messages_by_id = {int(message.id): message for message in target_messages}
    target_reviews = await _reviews_for_messages(expanded_member_ids, by_message=True)
    latest_review_by_message: dict[int, WechatReview] = {}
    for review in target_reviews:
        latest_review_by_message.setdefault(int(review.wechat_message_id), review)

    def explicit_relation_ids(message: SourceMessage) -> list[int]:
        review = latest_review_by_message.get(int(message.id))
        review_payload = _review_payload(review) if review else {}
        payload = (
            review_payload
            if _payload_has_business_data(review_payload)
            else _message_payload(message)
        )
        result_ids: list[int] = []
        primary_id = payload.get("primary_message_id")
        candidates: list[Any] = []
        if primary_id is not None:
            candidates.append(primary_id)
        for key in (
            "source_message_ids",
            "linked_context_message_ids",
            "review_projection_source_ids",
            "linked_customer_order_message_ids",
            "fulfilled_by_wechat_message_ids",
        ):
            raw_ids = payload.get(key)
            if isinstance(raw_ids, list):
                candidates.extend(raw_ids)
        if primary_id is None:
            candidates.insert(0, int(message.id))
        else:
            candidates.append(int(message.id))
        for raw_id in candidates:
            if isinstance(raw_id, bool):
                continue
            try:
                related_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if related_id > 0 and related_id not in result_ids:
                result_ids.append(related_id)
        return result_ids or [int(message.id)]

    # A detail/upsert request often starts from only one source. Expand typed
    # payload and Owner Decision relations before building the global graph so
    # every sibling gets the same package even outside a full-year rebuild.
    decision_relations: dict[int, list[int]] = {}
    for _ in range(4):
        decision_relations = await _wechat_decision_relation_ids(
            db,
            source_ids=expanded_member_ids,
        )
        discovered_ids = {
            related_id
            for relation_ids in decision_relations.values()
            for related_id in relation_ids
        }
        for message in target_messages_by_id.values():
            discovered_ids.update(explicit_relation_ids(message))
        missing_ids = sorted(
            value
            for value in discovered_ids
            if value > 0 and value not in target_messages_by_id
        )
        if not missing_ids:
            break
        missing_messages = await _messages_by_ids(missing_ids)
        if not missing_messages:
            break
        target_messages.extend(missing_messages)
        target_messages_by_id.update(
            {int(message.id): message for message in missing_messages}
        )
        missing_reviews = await _reviews_for_messages(missing_ids, by_message=True)
        target_reviews.extend(missing_reviews)
        for review in missing_reviews:
            latest_review_by_message.setdefault(
                int(review.wechat_message_id),
                review,
            )
        expanded_member_ids = sorted(
            set(expanded_member_ids)
            | {int(message.id) for message in missing_messages}
        )

    parent: dict[int, int] = {value: value for value in expanded_member_ids}

    def find(value: int) -> int:
        parent.setdefault(value, value)
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(values: list[int]) -> None:
        normalized = [
            int(value)
            for value in dict.fromkeys(values)
            if int(value) > 0
        ]
        if not normalized:
            return
        root = find(normalized[0])
        for value in normalized[1:]:
            other = find(value)
            if other != root:
                parent[other] = root

    relation_groups: list[dict[str, Any]] = []
    for cluster_id in cluster_ids:
        cluster = clusters_by_row_id[cluster_id]
        source_members = members_by_cluster.get(cluster_id, [])
        member_source_ids = list(
            dict.fromkeys(
                [
                    int(member.source_id)
                    for member in source_members
                    if str(member.source_id or "").isdigit()
                ]
                + _confirmed_context_override_source_ids(
                    str(cluster.cluster_id or "")
                )
            )
        )
        for raw_group in _wechat_cluster_relation_groups(
            cluster,
            member_source_ids=member_source_ids,
            business_dates=business_dates,
        ):
            group = {
                **raw_group,
                "cluster_row_id": cluster_id,
            }
            relation_groups.append(group)
            if len(group.get("source_ids") or []) > 1:
                union([int(value) for value in group["source_ids"]])

    for message in sorted(target_messages, key=lambda row: int(row.id)):
        relation_ids = explicit_relation_ids(message)
        if len(relation_ids) > 1:
            relation_groups.append(
                {
                    "source_ids": relation_ids,
                    "basis": "explicit_payload_relation",
                    "context_steps": [],
                    "cluster_row_id": None,
                }
            )
            union(relation_ids)
    seen_decision_relations: set[tuple[int, ...]] = set()
    for relation_ids in decision_relations.values():
        relation_key = tuple(dict.fromkeys(int(value) for value in relation_ids))
        if len(relation_key) < 2 or relation_key in seen_decision_relations:
            continue
        seen_decision_relations.add(relation_key)
        relation_groups.append(
            {
                "source_ids": list(relation_key),
                "basis": "owner_decision_relation",
                "context_steps": [],
                "cluster_row_id": None,
            }
        )
        union(list(relation_key))

    basis_priority = {
        "agent_context_group": 0,
        "agent_historical_context_group": 1,
        "business_owner_confirmed": 2,
        "owner_decision_relation": 3,
        "explicit_payload_relation": 4,
        "semantic_candidate": 5,
    }
    result: dict[int, dict[str, Any]] = {}
    for source_id in normalized_ids:
        component_root = find(source_id)
        component_set = {
            value
            for value in parent
            if find(value) == component_root
            and value in target_messages_by_id
        } or {source_id}
        component_groups = [
            group
            for group in relation_groups
            if any(int(value) in component_set for value in group.get("source_ids") or [])
            and all(find(int(value)) == component_root for value in group.get("source_ids") or [])
        ]
        component_groups.sort(
            key=lambda group: (
                basis_priority.get(str(group.get("basis") or ""), 99),
                -len(group.get("source_ids") or []),
                int(group.get("cluster_row_id") or 0),
            )
        )
        component_source_ids: list[int] = []
        for group in component_groups:
            for value in group.get("source_ids") or []:
                normalized_value = int(value)
                if (
                    normalized_value in component_set
                    and normalized_value not in component_source_ids
                ):
                    component_source_ids.append(normalized_value)
        component_source_ids.extend(
            value
            for value in sorted(component_set)
            if value not in component_source_ids
        )

        context_steps: list[dict[str, Any]] = []
        seen_context_source_ids: set[int] = set()
        for group in component_groups:
            for step in group.get("context_steps") or []:
                if not isinstance(step, dict):
                    continue
                step_ids = _wechat_ids_from_source_refs([step.get("source_ref")])
                if not step_ids or step_ids[0] in seen_context_source_ids:
                    continue
                seen_context_source_ids.add(step_ids[0])
                context_steps.append(dict(step))
        explicit_context_order = _wechat_ids_from_source_refs(
            [step.get("source_ref") for step in context_steps]
        )
        if explicit_context_order:
            component_source_ids = [
                value
                for value in explicit_context_order
                if value in component_set
            ] + [
                value
                for value in component_source_ids
                if value not in explicit_context_order
            ]

        bases = {
            str(group.get("basis") or "")
            for group in component_groups
        }
        relation_basis = next(
            (
                basis
                for basis in basis_priority
                if basis in bases
            ),
            "single_source",
        )
        actionable_source_ids = [
            value
            for value in component_source_ids
            if (
                latest_review_by_message.get(value) is not None
                and latest_review_by_message[value].review_status
                in {"pending", "review_failed"}
            )
            or str(
                getattr(target_messages_by_id.get(value), "parse_status", "")
                or ""
            )
            in (
                WORKBENCH_TECHNICAL_FAILURE_PARSE_STATUSES
                | WORKBENCH_OWNER_APPLY_PARSE_STATUSES
            )
        ]
        primary_context_ids = _wechat_ids_from_source_refs(
            [
                step.get("source_ref")
                for step in context_steps
                if str(step.get("role") or "") == "primary_fact"
            ]
        )
        canonical_source_id = (
            actionable_source_ids[0]
            if actionable_source_ids
            else primary_context_ids[0]
            if primary_context_ids
            else component_source_ids[0]
        )
        cluster = selected_cluster_by_source.get(canonical_source_id)
        if cluster is None:
            cluster = next(
                (
                    selected_cluster_by_source[value]
                    for value in component_source_ids
                    if value in selected_cluster_by_source
                ),
                None,
            )

        coverage_by_source: dict[int, str] = {}
        # 每条来源的覆盖取它所在的最新一次读单批次（和上面 selected_cluster_by_source 同一口径）。
        # 为什么：同一条消息常有多次读单批次，前几次超时、隔离、挂待审，最后一次读成。以前按发现顺序取第一个，
        # 旧批次的“隔离”“等审核”盖过了最新批次的“完成”，展示摘要一直停在没办完，巡检就报“群消息没读完”
        # （12-07 消息 20799 旧批次 184 隔离、最新 227 完成；20826 旧批次 211 待审、最新 228 完成）。
        for cluster_row_id, cluster_members in sorted(
            members_by_cluster.items(), key=lambda item: int(item[0]), reverse=True
        ):
            if not any(
                str(member.source_id or "").isdigit()
                and int(member.source_id) in component_set
                for member in cluster_members
            ):
                continue
            for member in cluster_members:
                if not str(member.source_id or "").isdigit():
                    continue
                member_source_id = int(member.source_id)
                if member_source_id in component_set:
                    coverage_by_source.setdefault(
                        member_source_id,
                        str(member.coverage_status or ""),
                    )
        for value in component_source_ids:
            message = target_messages_by_id.get(value)
            if value not in coverage_by_source:
                coverage_by_source[value] = (
                    "recalled_context"
                    if str(getattr(message, "parse_status", "") or "")
                    in {"recalled", "recalled_review"}
                    else "owner_confirmed_context"
                )

        all_sources_recalled = all(
            str(getattr(target_messages_by_id.get(value), "parse_status", "") or "")
            in {"recalled", "recalled_review"}
            or str(getattr(target_messages_by_id.get(value), "parsed_type", "") or "")
            == "source_recall"
            for value in component_source_ids
        )
        result[source_id] = {
            "kind": "confirmed_context" if len(component_source_ids) > 1 else "single_source",
            "cluster_row_id": int(cluster.id) if cluster is not None else None,
            "cluster_id": str(cluster.cluster_id or "") if cluster is not None else None,
            "business_date": str(cluster.business_date or "") if cluster is not None else None,
            "agent_name": str(cluster.agent_name or "") if cluster is not None else None,
            "source_ids": component_source_ids,
            "canonical_source_id": canonical_source_id,
            "relation_basis": relation_basis,
            "context_steps": context_steps,
            "coverage": [
                {"source_id": value, "status": coverage_by_source[value]}
                for value in component_source_ids
            ],
            "all_sources_recalled": all_sources_recalled,
        }
    return result


_CONTEXT_ROLE_LABELS = {
    "primary_fact": "主事实",
    "supporting_evidence": "补充证据",
    "related_fact": "关联事实",
    "follow_up_confirmation": "后续确认",
    "correction": "纠错说明",
    "superseded_source": "已撤回前文",
}


def _wechat_source_roles(
    *,
    primary_id: int,
    package: dict[str, Any],
    messages_by_id: dict[int, SourceMessage],
) -> list[dict[str, Any]]:
    """事件包里每条消息的角色（主事实、补充证据等），按归并时认定的先后排。"""

    source_ids = [int(value) for value in package.get("source_ids") or [primary_id]]
    explicit_roles = {
        source_id: str(step.get("role") or "")
        for step in package.get("context_steps") or []
        for source_id in _wechat_ids_from_source_refs([step.get("source_ref")])
    }
    package_messages = [messages_by_id[value] for value in source_ids if value in messages_by_id]
    text_ids = [int(item.id) for item in package_messages if str(item.msg_type or "").strip() != "image"]
    if explicit_roles:
        source_ids.sort(key=lambda value: list(explicit_roles).index(value) if value in explicit_roles else len(explicit_roles))
        primary_fact_id = next((value for value in source_ids if explicit_roles.get(value) == "primary_fact"), source_ids[0])
    elif len(package_messages) > 1 and len(text_ids) == 1:
        primary_fact_id = text_ids[0]
        source_ids.sort(key=lambda value: value != primary_fact_id)
    else:
        primary_fact_id = source_ids[0]

    roles: list[dict[str, Any]] = []
    for source_id in source_ids:
        message = messages_by_id.get(source_id)
        if message is None:
            continue
        parsed_type = str(message.parsed_type or "").strip()
        if explicit_roles.get(source_id) in _CONTEXT_ROLE_LABELS:
            role = explicit_roles[source_id]
        elif source_id == primary_fact_id:
            role = "primary_fact"
        elif parsed_type == "correction_note":
            role = "correction"
        elif parsed_type in {"confirmation_reply", "source_recall"}:
            role = "follow_up_confirmation"
        elif (
            str(message.msg_type or "").strip() == "image"
            or parsed_type.endswith("_linked_context")
            or parsed_type == "business_agent_review_context"
        ):
            role = "supporting_evidence"
        else:
            role = "related_fact"
        roles.append({"id": source_id, "context_role": role})
    return roles


def _wechat_agent_observations(
    *,
    package: dict[str, Any],
    messages_by_id: dict[int, SourceMessage],
    reviews_by_message: dict[int, list[WechatReview]],
    include_review_reasons: bool,
) -> list[dict[str, Any]]:
    observations: list[dict[str, Any]] = []
    for raw_source_id in package.get("source_ids") or []:
        source_id = int(raw_source_id)
        message = messages_by_id.get(source_id)
        if message is None:
            continue
        reviews = reviews_by_message.get(source_id, [])
        review_candidates = [
            review
            for review in reviews
            if review.review_status in {"pending", "review_failed"}
            and _payload_has_business_data(_review_payload(review))
        ]
        candidates: list[tuple[WechatReview | None, dict[str, Any]]] = [
            (review, _review_payload(review)) for review in review_candidates
        ]
        if not candidates:
            latest_review = reviews[0] if reviews else None
            review_payload = _review_payload(latest_review) if latest_review else {}
            candidates = [
                (
                    latest_review,
                    review_payload
                    if _payload_has_business_data(review_payload)
                    else _message_payload(message),
                )
            ]
        for candidate_review, payload in candidates:
            record_type = str(
                (candidate_review.final_type if candidate_review else "")
                or (candidate_review.suggested_type if candidate_review else "")
                or message.parsed_type
                or payload.get("record_type")
                or ""
            ).strip()
            review_reason = (
                _review_display_text([candidate_review] if candidate_review else reviews)
                if include_review_reasons else ""
            )
            summary = (
                "已确认办公室日报页面；正文不读取，仅归档日期和原图。"
                if record_type == "office_daily_report"
                else (
                    review_reason
                    or _payload_summary_text(payload)
                    or _compact_display_text(message.content, limit=260)
                    or (
                        AGENT_IMAGE_READ_TEXT
                        if str(message.msg_type or "") == "image"
                        else "消息内容待核对"
                    )
                )
            )
            observations.append(
                {
                    "source_id": source_id,
                    "business_type": wechat_final_type_labels().get(
                        record_type,
                        _presentation_business_text(record_type, limit=80) or "业务待判断",
                    ),
                    "summary": _presentation_business_text(summary, limit=500),
                }
            )
    return observations


def _wechat_review_items(
    *,
    reviews_by_message: dict[int, list[WechatReview]],
    package_source_ids: list[int],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    pending: list[dict[str, Any]] = []
    corrections: list[dict[str, Any]] = []
    for source_id in package_source_ids:
        for review in reviews_by_message.get(int(source_id), []):
            payload = _review_payload(review)
            correction_audit = next(
                (
                    candidate
                    for candidate in (
                        _json_loads(review.final_data_json),
                        _json_loads(review.suggested_data_json),
                    )
                    if candidate.get("schema_version")
                    == "business_source_correction_audit.v1"
                ),
                {},
            )
            if review.review_status in {"pending", "review_failed"}:
                pending.append(
                    {
                        "review_id": int(review.id),
                        "source_id": int(source_id),
                        "business_type": wechat_final_type_labels().get(
                            str(review.final_type or review.suggested_type or ""),
                            "业务待确认",
                        ),
                        "reason": _presentation_business_text(
                            next(filter(None, _review_problem(review)), "")
                            or "请核对原文、原图和正式关系。",
                            limit=500,
                        ),
                    }
                )
            if (
                review.review_status == "modified"
                and correction_audit
            ):
                corrections.append(
                    {
                        "source_id": int(source_id),
                        "status": "人工更正已核对",
                        "business_type": wechat_final_type_labels().get(
                            str(
                                correction_audit.get("record_type")
                                or review.final_type
                                or ""
                            ),
                            "正式业务",
                        ),
                    }
                )
    return pending, corrections


def _wechat_workbench_visibility(
    *,
    message: SourceMessage,
    package: dict[str, Any],
) -> dict[str, str]:
    """Keep audit sources durable while hiding confirmed standalone noise.

    Agent/source coverage is the semantic authority.  Legacy ingestion already
    persisted ``acknowledgement_text`` as a typed reason, so old acknowledgements
    can follow the same display rule without re-reading their wording here.
    Confirmed context packages remain visible even when one supporting source is
    non-business on its own.
    """

    source_ids = [
        int(value)
        for value in package.get("source_ids") or [message.id]
        if str(value).isdigit()
    ]
    if bool(package.get("all_sources_recalled")):
        return {
            "state": "hidden",
            "reason_code": "recalled_context_without_active_fact",
        }
    if len(source_ids) > 1:
        return {"state": "visible", "reason_code": "confirmed_context"}
    coverage = [
        item
        for item in package.get("coverage") or []
        if isinstance(item, dict)
        and int(item.get("source_id") or 0) == int(message.id)
    ]
    payload = _message_payload(message)
    if (
        any(str(item.get("status") or "") == "not_business" for item in coverage)
        and _is_acknowledgement_text(message, payload)
    ):
        return {
            "state": "hidden",
            "reason_code": "agent_confirmed_acknowledgement",
        }
    if str(payload.get("reason") or "").strip() == "acknowledgement_text":
        return {
            "state": "hidden",
            "reason_code": "legacy_typed_acknowledgement",
        }
    return {"state": "visible", "reason_code": "business_or_audit_source"}


def _presentation_headline_label(
    *,
    category: str,
    package: dict[str, Any],
    messages_by_id: dict[int, SourceMessage],
    reviews_by_message: dict[int, list[WechatReview]],
    decisions_by_message: dict[str, list[dict[str, Any]]],
    business_records: dict[str, Any],
) -> str:
    """Let the category Owner name this package from typed fields only."""

    default_label = presentation_category_labels()[category]
    resolver = workbench_policy().category_headline_labels.get(category)
    if resolver is None:
        return default_label

    sources: list[HeadlineSource] = []
    for raw_source_id in package.get("source_ids") or []:
        source_id = int(raw_source_id)
        message = messages_by_id.get(source_id)
        source_decisions = [
            decision
            for decision in decisions_by_message.get(str(source_id), [])
            if str(decision.get("state") or "")
            not in {"superseded", "invalidated"}
        ]
        owner_payload, owner_record_type = latest_owner_payload(source_decisions)
        sources.append(
            HeadlineSource(
                source_id=source_id,
                parsed_type=(
                    str(message.parsed_type or "") if message is not None else ""
                ),
                message_payload=(
                    _message_payload(message) if message is not None else None
                ),
                review_payloads=tuple(
                    (
                        str(review.final_type or review.suggested_type or ""),
                        _review_payload(review),
                    )
                    for review in reviews_by_message.get(source_id, [])
                ),
                active_decision_record_types=tuple(
                    str(decision.get("record_type") or "")
                    for decision in source_decisions
                ),
                owner_payload=owner_payload,
                owner_record_type=str(owner_record_type or ""),
            )
        )
    return resolver(
        default_label=default_label,
        sources=tuple(sources),
        business_records=business_records,
    )


_SKIP_REASONS = {
    "processing_pickup_required": "没认出对应的领料单",
    "processing_pickup_mismatch": "领料单和这块对不上",
    "manual_correction_conflict": "账上已记过这道，内容不一样",
    "formal_processing_relation_not_closed": "当天账上这块不在加工中",
    "duplicate_processing_task_after_resolution": "和同条消息里另一行重复",
    "processing_task_source_id_malformed": "晶体号认不出",
}


def _skipped_lines(decisions: list[dict[str, Any]]) -> list[dict[str, str]]:
    """已办完的读单决定里按规则跳过、没写进账的明细行，说成人话给消息详情看。

    为什么（所有者 12-23）：工序对不上可以跳过，但详情要写明跳过了哪几道、为什么，不能只写“不用记”或“已入账”。"""
    lines: list[dict[str, str]] = []
    for decision in decisions:
        if decision.get("state") != "consumed":
            continue
        result = (decision.get("readback") or {}).get("owner_result") or (
            decision.get("owner_preview") or {}).get("preview_result") or {}
        entries = ((decision.get("owner_command") or {}).get("payload") or {}).get("entries") or []
        for row in result.get("skipped_details") or []:
            crystal, operation = row.get("crystal_id") or row.get("observed_crystal_id"), row.get("operation")
            reported = next((entry.get("quantity") for entry in entries
                             if (entry.get("crystal_id"), entry.get("operation")) == (crystal, operation)), None)
            # 写入程序的说明带“领料单号 / 晶体号：”开头，单号不给人看。
            detail = re.sub(r"^\S+ / \S+：", "", str(row.get("detail") or ""))
            reason = _SKIP_REASONS.get(str(row.get("reason"))) or (
                detail if re.search(r"[\u4e00-\u9fff]", detail) else "和账上对不上")
            line = {
                "text": " ".join(str(value) for value in (crystal, operation or row.get("spec")) if value),
                "reason": f"原报 {reported} 片，{reason}" if reported else reason,
            }
            if line["text"] and line not in lines:
                lines.append(line)
    return lines


async def _unrecorded_lines(source_ids: list[int]) -> dict[int, list[dict[str, str]]]:
    """读单交单时写下的“原文提到、没记成单据”的句子和理由，取最近真记了账的那次；重读只当参考的那次没有这份交代。

    为什么：读单自己先跳过的到不了写账那一步，决定里没有跳过明细，消息页就一个字没有（21256 的 K5-253，#4791）。"""
    lines: dict[int, list[dict[str, str]]] = {}
    recorded: set[int] = set()
    for member, batch in await source_cluster_store.source_history(
            source_refs=[f"wechat:{source_id}" for source_id in source_ids], blobs=("result_json",)):
        ref = str(member.source_ref)
        source_id = int(ref.removeprefix("wechat:"))
        read = ((json.loads(batch.result_json or "{}") or {}).get("inference_tool_trace") or {}).get("simple_reader")
        if not read or source_id in recorded:
            continue
        found = [{"text": str(item["text"]).strip(), "reason": str(item["reason_zh"]).strip()}
                 for item in read.get("not_recorded") or [] if item.get("source_ref") == ref]
        if any(ref in record["source_refs"] and record["action"] in ("write", "review") for record in read.get("records") or []):
            recorded.add(source_id)
            lines[source_id] = found
        else:
            lines.setdefault(source_id, found)
    return lines


def _wechat_presentation_payload(
    *,
    primary: SourceMessage,
    package: dict[str, Any],
    messages_by_id: dict[int, SourceMessage],
    reviews_by_message: dict[int, list[WechatReview]],
    decisions_by_message: dict[str, list[dict[str, Any]]],
    business_records: dict[str, Any],
    technical_failures: dict[str, dict[str, Any]],
    persisted: MessagePresentation | None,
    unrecorded: list[dict[str, str]],
) -> dict[str, Any]:
    category = _wechat_presentation_category(primary.group_name)
    source_ids = [int(value) for value in package.get("source_ids") or [primary.id]]
    workbench_visibility = _wechat_workbench_visibility(
        message=primary,
        package=package,
    )
    source_roles = _wechat_source_roles(
        primary_id=int(primary.id),
        package=package,
        messages_by_id=messages_by_id,
    )
    formal_sections = _wechat_formal_sections(business_records)
    # 类目 Owner 先从正式回读的几段说一句人话；说不出再用各模块的计数。
    headline_hook = workbench_policy().category_section_headlines.get(category)
    formal_summary = headline_hook(formal_sections).strip() if headline_hook is not None else ""
    if not formal_summary and len(formal_sections) == 1 and formal_sections[0].get("title") == "已写入的单据":
        voucher_rows = formal_sections[0].get("rows") or []
        if len(voucher_rows) == 1 and voucher_rows[0].get("doc_label") and voucher_rows[0].get("goods"):
            formal_summary = f"{voucher_rows[0]['doc_label']}：{voucher_rows[0]['goods']}"
    if not formal_summary:
        formal_summary = _formal_business_summary(
            category=category,
            business_records=business_records,
        )
    pending_reviews, corrections = _wechat_review_items(
        reviews_by_message=reviews_by_message,
        package_source_ids=source_ids,
    )
    has_formal = bool(formal_summary or formal_sections)
    source_failures = []
    for source_id in source_ids:
        failure = technical_failures.get(f"wechat:{source_id}")
        if failure is None:
            continue
        message = messages_by_id.get(source_id)
        status = message.parse_status if message is not None else None
        if status in _PRESENTATION_RESOLVED_PARSE_STATUSES or (
            message is not None and has_formal and not pending_reviews
            and status not in WORKBENCH_TECHNICAL_FAILURE_PARSE_STATUSES
        ):
            continue
        source_failures.append(failure)
    if not has_formal and not source_failures and not pending_reviews:
        formal_summary = _linked_document_summary(messages_by_id[item] for item in source_ids if item in messages_by_id)
        has_formal = bool(formal_summary)
    persisted_payload = persisted_presentation_payload(persisted)
    if (
        source_failures and not has_formal
        and (persisted_payload.get("formal_result") or {}).get("status") == "recorded"
    ):
        preserved = deepcopy(persisted_payload)
        preserved["technical"] = {
            "status": "failed",
            "status_label": "自动读单异常",
            "message": _presentation_business_text(
                source_failures[0].get("reason") or "本次自动读单失败，继续展示上一次入账结果。",
                limit=500,
            ),
        }
        preserved["last_good_preserved"] = True
        return preserved

    requires_action = bool(pending_reviews or source_failures)
    if source_failures:
        formal_status = "technical_failure"
    elif pending_reviews and has_formal:
        formal_status = "partial_review"
    elif pending_reviews:
        formal_status = "review_pending"
    elif has_formal:
        formal_status = "recorded"
    else:
        formal_status = "no_formal_fact"

    observations = _wechat_agent_observations(
        package=package,
        messages_by_id=messages_by_id,
        reviews_by_message=reviews_by_message,
        include_review_reasons=formal_status != "recorded",
    )
    business_date = str(package.get("business_date") or "")
    if not business_date:
        source_time = primary.occurred_at
        business_date = source_time.date().isoformat() if source_time else ""
    date_label = business_date
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", business_date):
        date_label = f"{int(business_date[5:7])}月{int(business_date[8:10])}日"
    headline_category_label = _presentation_headline_label(
        category=category,
        package=package,
        messages_by_id=messages_by_id,
        reviews_by_message=reviews_by_message,
        decisions_by_message=decisions_by_message,
        business_records=business_records,
    )
    if formal_summary:
        # 类目 Owner 的一句人话若自带“类目：”前缀（下单计划/加工日报），
        # 组装日期标题时去掉，避免出现“下单计划：下单计划：…”。
        owned_prefix = f"{headline_category_label}："
        if formal_summary.startswith(owned_prefix):
            formal_summary = formal_summary[len(owned_prefix):]
        headline = f"{date_label}{headline_category_label}：{formal_summary}"
    elif observations:
        # 图片读了但没有业务结果时说人话，不把 Agent 流程话放进标题。
        observation_lead = observations[0]["summary"]
        if observation_lead == AGENT_IMAGE_READ_TEXT:
            observation_lead = AGENT_IMAGE_READ_HUMAN_TEXT
        headline = f"{date_label}{headline_category_label}：{observation_lead}"
    else:
        headline = f"{date_label}{headline_category_label}，内容待核对"
    relation_basis_labels = {
        "agent_context_group": "系统已核实上下文关联",
        "business_owner_confirmed": "业务负责人已确认的上下文关系",
        "owner_decision_relation": "系统已核实来源关联",
        "explicit_payload_relation": "系统已核实上下文关联",
        "semantic_candidate": "同一业务候选的来源关系",
        "single_source": "单条独立消息",
    }
    relation_basis = str(package.get("relation_basis") or "single_source")
    if len(source_roles) > 1:
        source_summary = (
            f"已按{relation_basis_labels.get(relation_basis, '明确业务关系')}聚合 {len(source_roles)} 条消息："
            + " → ".join(
                f"{_CONTEXT_ROLE_LABELS[item['context_role']]} #{item['id']}"
                for item in source_roles
            )
        )
    else:
        source_summary = (
            f"独立消息 #{source_roles[0]['id']} · "
            + (_presentation_business_text(messages_by_id[source_roles[0]["id"]].sender, limit=120) or "发送人未识别")
            if source_roles
            else "原始消息待核对"
        )
    if source_failures:
        ai_advice = "这次没读成，账上原来记的没有动；请对着原文或原图看要不要重读。"
    elif pending_reviews:
        ai_advice = f"还有 {len(pending_reviews)} 项等人核对；同一份原件里已经记好的不用动。"
    elif has_formal:
        ai_advice = ""
    else:
        ai_advice = "没认出要记的业务；请看一眼原文或原图，确认是不是漏记了。"
    skipped_lines = [*_skipped_lines(decisions_by_message.get(str(primary.id)) or []), *unrecorded]
    return {
        "schema_version": PRESENTATION_SCHEMA_VERSION,
        "source": {
            "channel": "wechat",
            "id": int(primary.id),
            "group_name": primary.group_name,
            "sender": primary.sender,
            "sent_at": (
                primary.occurred_at
            ).isoformat()
            if primary.occurred_at
            else None,
        },
        "event_package": {
            **{key: value for key, value in package.items() if key not in {"context_steps", "coverage"}},
            "business_date": business_date,
            "message_count": len(source_roles),
            "relation_basis_label": relation_basis_labels.get(
                relation_basis,
                "明确业务关系",
            ),
        },
        "workbench_visibility": workbench_visibility,
        "category": category,
        "category_label": presentation_category_labels()[category],
        "headline": _presentation_business_text(headline, limit=600),
        "ai_advice": ai_advice,
        "source_summary": _presentation_business_text(source_summary, limit=1200),
        "source_evidence": source_roles,
        "agent_understanding": {
            "summary": "；".join(
                f"#{item['source_id']} {item['business_type']}：{item['summary']}"
                for item in observations
            )
            or "暂未形成可展示的业务摘要。",
            "observations": observations,
        },
        "formal_result": {
            "status": formal_status,
            "summary": formal_summary or "当前没有可回读的正式业务记录。",
            "sections": formal_sections,
        },
        "differences": corrections,
        # 没有跳过的就不带这一栏，没变的老消息不重记摘要。
        **({"skipped_lines": skipped_lines} if skipped_lines else {}),
        "review": {
            "requires_action": requires_action,
            "items": pending_reviews,
        },
        "technical": {
            "status": "failed" if source_failures else "ok",
            "status_label": "自动读单异常" if source_failures else "链路已完成",
            "message": _presentation_business_text(
                source_failures[0].get("reason") if source_failures else "",
                limit=500,
            ),
        },
        "content_status": (
            "formal_or_reviewed"
            if has_formal
            else "agent_observation"
            if observations
            else "source_fallback"
        ),
        "fallback_level": "formal" if has_formal else "agent" if observations else "source",
        "business_date": business_date,
        "formal_status": formal_status,
        "requires_action": requires_action,
    }


async def build_wechat_presentations(
    db: AsyncSession,
    *,
    source_ids: list[int],
) -> dict[int, dict[str, Any]]:
    target_ids = sorted({int(value) for value in source_ids if int(value) > 0})
    if not target_ids:
        return {}
    packages = await _wechat_event_packages(db, source_ids=target_ids)
    expanded_ids = sorted(
        {
            int(source_id)
            for package in packages.values()
            for source_id in package.get("source_ids") or []
        }
        | set(target_ids)
    )
    # 主消息都在展开后的号里，一次取回（原来先取主消息、再取展开的全部，两次）。
    messages_by_id = {int(message.id): message for message in await _messages_by_ids(expanded_ids, with_links=True)}
    target_by_id = {source_id: messages_by_id[source_id] for source_id in target_ids if source_id in messages_by_id}
    reviews = await _reviews_for_messages(expanded_ids, by_message=True)
    reviews_by_message: dict[int, list[WechatReview]] = defaultdict(list)
    for review in reviews:
        reviews_by_message[int(review.wechat_message_id)].append(review)
    decisions_by_message = await decisions_for_source_objects(
        db=db,
        source_kind="wechat",
        source_ids=expanded_ids,
    )
    technical_failures = await latest_source_technical_failures(
        db,
        source_refs=(f"wechat:{source_id}" for source_id in expanded_ids),
    )
    unrecorded = await _unrecorded_lines(target_ids)
    existing = await load_business_message_presentations(
        db,
        source_channel="wechat",
        source_ids=target_ids,
    )
    all_business_records = await _workbench_business_records(
        db,
        message_ids=expanded_ids,
        include_projection_index=True,
    )
    records_by_package: dict[tuple[int, ...], dict[str, Any]] = {}
    result: dict[int, dict[str, Any]] = {}
    for source_id in target_ids:
        primary = target_by_id.get(source_id)
        if primary is None:
            continue
        package = packages.get(source_id) or {
            "kind": "single_source",
            "source_ids": [source_id],
        }
        package_key = tuple(int(value) for value in package.get("source_ids") or [source_id])
        if package_key not in records_by_package:
            records_by_package[package_key] = _slice_workbench_business_records(
                all_business_records,
                message_ids=list(package_key),
            )
        own_records = (
            records_by_package[package_key]
            if package_key == (source_id,)
            else _slice_workbench_business_records(
                all_business_records,
                message_ids=[source_id],
            )
        )
        effective_records = (
            own_records
            if _wechat_formal_sections(own_records)
            else records_by_package[package_key]
        )
        result[source_id] = _wechat_presentation_payload(
            primary=primary,
            package=package,
            messages_by_id=messages_by_id,
            reviews_by_message=reviews_by_message,
            decisions_by_message=decisions_by_message,
            business_records=effective_records,
            technical_failures=technical_failures,
            persisted=existing.get(source_id),
            unrecorded=unrecorded.get(source_id) or [],
        )
    return result


async def persist_wechat_presentation_payloads(
    db: AsyncSession,
    *,
    projections: dict[int, dict[str, Any]],
) -> dict[str, int]:
    existing = await load_business_message_presentations(
        db,
        source_channel="wechat",
        source_ids=projections,
    )
    messages_by_id = {int(message.id): message for message in await _messages_by_ids(list(projections))}
    now = utc_now()
    created = 0
    updated = 0
    records: list[MessagePresentation] = []
    for source_id, projection in projections.items():
        row = existing.get(source_id)
        if row is None:
            created += 1
        else:
            updated += 1
        message = messages_by_id.get(source_id)
        # 展示摘要记成这条群消息往来记录上的【读单】评论（内容没变不再记）。
        records.append(MessagePresentation(
            source_channel="wechat",
            source_id=source_id,
            schema_version=PRESENTATION_SCHEMA_VERSION,
            category=str(projection.get("category") or "other"),
            category_label=str(projection.get("category_label") or "其他消息"),
            headline=str(projection.get("headline") or "微信群消息待核对"),
            source_summary=str(projection.get("source_summary") or "原始消息待核对"),
            ai_advice=str(projection.get("ai_advice") or ""),
            payload_json=json.dumps(
                projection,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
            content_status=str(projection.get("content_status") or "source_fallback"),
            technical_status=str(
                (projection.get("technical") or {}).get("status") or "ok"
            ),
            source_updated_at=message.collected_at if message else None,
            last_good_at=(
                row.last_good_at
                if row is not None and projection.get("last_good_preserved")
                else now
            ),
            created_at=row.created_at if row is not None else now,
            updated_at=now,
        ))
    await save_business_message_presentations(records, previous=existing)
    # 评论相同也要核原生状态，覆盖上轮中断以及只在同簇主单上挂接的消息。
    await message_store.restate_messages(projections)
    return {
        "created": created,
        "updated": updated,
        "total": len(projections),
    }


async def upsert_wechat_presentations(
    db: AsyncSession,
    *,
    source_ids: list[int],
) -> dict[str, int]:
    projections = await build_wechat_presentations(db, source_ids=source_ids)
    related_source_ids = sorted(
        {
            int(value)
            for projection in projections.values()
            for value in (projection.get("event_package") or {}).get("source_ids") or []
        }
        | {int(value) for value in source_ids if int(value) > 0}
    )
    if set(related_source_ids) != set(projections):
        projections = await build_wechat_presentations(
            db,
            source_ids=related_source_ids,
        )
    return await persist_wechat_presentation_payloads(
        db,
        projections=projections,
    )


async def refresh_wechat_presentations_for_sources_safely(
    db: AsyncSession,
    *,
    source_ids: list[int],
) -> bool:
    """Post-commit hook after a source's business resolution.

    Every formal resolution of a source (Owner apply, Review closure, duty-desk
    answer execution, rerun) calls this after its business commit, so it also
    triggers the targeted attention recheck of the subjects it touched.
    Neither step can undo or fail the committed business write.
    """

    refreshed = True
    try:
        await upsert_wechat_presentations(db, source_ids=source_ids)
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception(
            "wechat presentation refresh failed after business commit: source_ids=%s",
            sorted({int(value) for value in source_ids}),
        )
        refreshed = False
    return refreshed


async def ensure_workbench_review(
    db: AsyncSession,
    *,
    message_id: int,
    suggested_type: str | None = None,
    suggested_data_json: str | None = None,
    reviewer: str = "admin",
) -> WechatReview | None:
    message = await message_store.get_message(message_id)
    if message is None:
        return None
    message = await _workbench_review_target(db, message)
    message_id = message.id

    existing = next(iter(await _reviews_for_messages([message_id], statuses=("pending",))), None)
    if existing is not None:
        return existing

    latest_review = next(iter(await _reviews_for_messages([message_id])), None)

    seed_type = (
        str(suggested_type or "").strip()
        or str(message.parsed_type or "").strip()
        or str((latest_review.final_type if latest_review else "") or "").strip()
        or str((latest_review.suggested_type if latest_review else "") or "").strip()
        or "unknown"
    )
    seed_json = (
        suggested_data_json
        or message.parsed_data_json
        or (latest_review.final_data_json if latest_review else None)
        or (latest_review.suggested_data_json if latest_review else None)
        or "{}"
    )
    seed_json = normalize_final_payload_business_date(
        final_type=seed_type,
        final_data_json=seed_json,
        suggested_data_json=(latest_review.suggested_data_json if latest_review else None),
        message=message,
    ) or seed_json

    # 待审单记在 ERPNext 待办上：当场建好（经待审存取口），读回的那张带审核号。
    review = await review_todo_store.insert_review(WechatReview(
        wechat_message_id=message_id,
        suggested_type=seed_type,
        suggested_data_json=seed_json,
        reviewer=reviewer,
    ))

    needs_state = message.parse_status != "pending_review"
    if needs_state:
        message.parse_status = "pending_review"

    # 先落待审单，再改消息的读单状态（写消息口失败照样往上抛，重跑时按待审单接上）。
    await db.commit()
    if needs_state:
        await message_store.set_parse_state(message.id, "pending_review")
    return review


class WorkbenchEntryRelayError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


async def relay_owner_workbench_entry(
    db: AsyncSession,
    *,
    message_id: int,
    record_type: str,
    payload: dict[str, Any],
    owner_quote: str,
    relay_agent: str,
    relay_session_ref: str | None = None,
    apply: bool = False,
    expected_preview_hash: str | None = None,
    requested_by: str | None = None,
    evidence_message_ids: list[int] | None = None,
) -> dict[str, Any]:
    """外部 Agent 会话给一条消息补记一笔：转交工作台“补审核单 → 确认”同一入口。

    依据和署名与统一更正入口同一处（``relay_attribution``）：所有者原话（``requested_by="owner"``）、
    别人交来的单子（``requested_by`` 写提单方）或值班自己重看的来源消息（``evidence_message_ids``）三选一，
    都没有就拒收；审核人记成那一处给的编辑人，依据原句随补审核单留痕。

    补审核单用 ``ensure_workbench_review``，确认用 ``apply_workbench_manual_edit``（Owner 预览、执行、
    回读都在里面），与管理页面两次点击完全同一条路。这条消息已有待审单时不在这里补，走待审单自己的回答入口。
    执行必须带预览返回的 ``preview_hash``：Owner 预览或这条消息的审核单状态变了就拒收，同一笔补记不会写第二次。
    """

    from backend.modules.platform.agent_runtime.public import (
        BusinessAgentManualReviewError,
        apply_workbench_manual_edit,
        preview_workbench_manual_edit,
        stable_json,
    )
    from backend.modules.platform.evidence.public import BusinessEditError, owner_relay_identity, relay_attribution

    try:
        agent, quote = owner_relay_identity(relay_agent=relay_agent, owner_quote=owner_quote)
        reviewer, basis = await relay_attribution(
            db, relay_agent=agent, owner_quote=quote, evidence_message_ids=evidence_message_ids, action="补记",
            requested_by=requested_by)
    except BusinessEditError as exc:
        raise WorkbenchEntryRelayError(exc.code, str(exc)) from exc
    record_type = str(record_type or "").strip()
    if not record_type or not isinstance(payload, dict) or not payload:
        raise WorkbenchEntryRelayError("workbench_entry_payload_empty", "补记要给出记录类型和内容")
    found = await message_store.get_message(int(message_id))
    if found is None:
        raise WorkbenchEntryRelayError("workbench_entry_message_missing", f"消息 {message_id} 不存在")
    message = await _workbench_review_target(db, found)
    linked = {int(value) for value in payload.get("source_message_ids") or []} - {int(message.id)}
    if linked:
        raise WorkbenchEntryRelayError("workbench_entry_linked_sources", "跨多条消息的补记请在管理页面做")
    reviews = [(review.id, review.review_status)
               for review in await review_todo_store.list_reviews("wechat", source_ids=[int(message.id)])]
    if any(status == "pending" for _review_id, status in reviews):
        raise WorkbenchEntryRelayError("workbench_entry_review_pending", "这条消息已有待审单，请回答那张待审单")
    final_data_json = normalize_final_payload_business_date(
        final_type=record_type,
        final_data_json=stable_json(payload),
        suggested_data_json=None,
        message=message,
    ) or stable_json(payload)
    edited_payload = json.loads(final_data_json)
    try:
        preview = await preview_workbench_manual_edit(
            db, message=message, record_type=record_type, edited_payload=edited_payload, reviewer=reviewer,
        )
    except BusinessAgentManualReviewError as exc:
        raise WorkbenchEntryRelayError("workbench_entry_compile_rejected", str(exc)) from exc
    normalized_payload = preview.normalized_command.get("payload") or {}
    preview_hash = hashlib.sha256(stable_json({
        "message": [int(message.id), message.parse_status, message.parsed_type,
                    hashlib.sha256((message.parsed_data_json or "").encode("utf-8")).hexdigest()],
        "reviews": [[int(review_id), status] for review_id, status in reviews],
        "record_type": record_type,
        "normalized_payload": normalized_payload,
        "owner_status": preview.status,
        "formal_state_version": preview.formal_state_version,
        "risks": sorted(str(risk.get("code") or "") for risk in preview.risks),
        "reviewer": reviewer,
    }).encode("utf-8")).hexdigest()[:32]
    summary = {
        "message_id": int(message.id),
        "record_type": record_type,
        "attribution": {"reviewer": reviewer, "basis": basis},
        "owner_status": preview.status,
        "normalized_payload": normalized_payload,
        "risks": list(preview.risks),
        "existing_reviews": [{"review_id": int(review_id), "status": status} for review_id, status in reviews],
    }
    if not apply:
        return {"mode": "preview", **summary, "preview_hash": preview_hash}
    if str(expected_preview_hash or "").strip() != preview_hash:
        raise WorkbenchEntryRelayError("workbench_entry_preview_mismatch", "预览已经变化或没有先预览，请重新预览后再执行")
    session_note = str(relay_session_ref or "").strip()[:160] or None
    seed = {**edited_payload, "relay": {"agent": agent, "reviewer": reviewer, "basis": basis, "session_ref": session_note}}
    review = await ensure_workbench_review(
        db, message_id=int(message.id), suggested_type=record_type,
        suggested_data_json=stable_json(seed), reviewer=reviewer,
    )
    # 补审核单那一步已把读单状态改成待审并写回消息口；接着确认要从那份最新的往下改
    # （原来同一会话里是同一个对象）。
    message = await message_store.get_message(int(message.id)) or message
    try:
        result = await apply_workbench_manual_edit(
            db=db, review=review, message=message, record_type=record_type,
            edited_payload=edited_payload, reviewer=reviewer,
            terminal_review_status="approved", authenticated_actor=reviewer,
        )
    except BusinessAgentManualReviewError as exc:
        await db.rollback()
        raise WorkbenchEntryRelayError("workbench_entry_owner_rejected", f"{exc}（审核单 {review.id} 留在待审）") from exc
    await db.commit()
    # 确认时 Owner 收尾改的是这条消息的读单状态：老表先落，再写回消息口（按号连挂单一起重取再写）。
    await message_store.set_parse_state(
        message.id, message.parse_status, parsed_type=message.parsed_type,
        parsed_data_json=message.parsed_data_json, parse_confidence=message.parse_confidence,
    )
    await refresh_wechat_presentations_for_sources_safely(db, source_ids=[int(message.id)])
    review = await review_todo_store.get_wechat_review(review.id) or review
    return {
        "mode": "apply",
        **summary,
        "review_id": int(review.id),
        "review_status": review.review_status,
        "status": result.get("status"),
        "decision_id": result.get("decision_id"),
        "readback": result.get("readback"),
    }


async def run_owner_workbench_entry_relay(
    session_factory: Any,
    *,
    message_id: int,
    record_type: str,
    payload: dict[str, Any] | None,
    owner_quote: str,
    relay_agent: str = "",
    relay_session_ref: str | None = None,
    mode: str = "preview",
    expected_preview_hash: str | None = None,
    requested_by: str | None = None,
    evidence_message_ids: list[int] | None = None,
) -> dict[str, Any]:
    """消息补记的事务编排入口（MCP 与云端值班台进程内直调共用）。"""

    from backend.database import begin_write_transaction

    if mode not in {"preview", "apply"}:
        raise WorkbenchEntryRelayError("mode_invalid", "mode must be preview or apply")
    if not str(owner_quote or "").strip():
        raise WorkbenchEntryRelayError(
            "quote_missing",
            "owner_quote must carry the basis: the owner's words, the request's content, or your finding",
        )
    if mode == "apply" and not str(expected_preview_hash or "").strip():
        raise WorkbenchEntryRelayError(
            "preview_required",
            "run mode=preview first and pass its preview_hash as expected_preview_hash",
        )
    async with session_factory() as session:
        if mode == "apply":
            await begin_write_transaction(session)
        try:
            result = await relay_owner_workbench_entry(
                session,
                message_id=int(message_id or 0),
                record_type=str(record_type or ""),
                payload=dict(payload or {}),
                owner_quote=str(owner_quote or ""),
                relay_agent=str(relay_agent or ""),
                relay_session_ref=str(relay_session_ref or "") or None,
                apply=mode == "apply",
                expected_preview_hash=str(expected_preview_hash or "") or None,
                requested_by=str(requested_by or "") or None,
                evidence_message_ids=list(evidence_message_ids or []),
            )
        except WorkbenchEntryRelayError:
            await session.rollback()
            raise
        if mode == "preview":
            await session.rollback()
    return result
