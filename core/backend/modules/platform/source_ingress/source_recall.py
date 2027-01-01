"""群里撤回一条消息以后怎么办：企业收件脚本和通用版各收件口（微信群、飞书、网页直投）共用这一份。

还没读的就不读了；记过账的，收款当场在账本里作废，别的单（付款、送货、收货、入库）不自动动，开一张“撤回复核”请人看；
作废被账本拒了（后面已有单引用、没权限）也开复核，写清是哪张、为什么。撤回后 2 分钟内同人重发、挂到同一笔的不打扰人；
复核开着的时候单子作废了（人作废的、照补发的那张改的），复核自己收掉；
同一批还没记账的其余消息重新排队读。
为什么：记进账以后才撤回，单子留在账上没人知道，账就悄悄错了（通用版以前到这里没有下文，#5042）；
“只有收款自动作废、其余交人看”是企业站 11-19 定的，重发不打扰是所有者 10-19 定的，两边同一套。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from backend.config import settings
from backend.kernel.runtime.public import acting_agent
from backend.modules.platform.agent_runtime.public import (
    SOURCE_RECALL_CLUSTER_REVIEW_REASON_CODE,
    SOURCE_RECALL_REVIEW_REASON_CODE,
    ReviewRetractionUnsupportedError,
    binding_for_group,
    bindings_in_digest_order,
    close_wechat_review_for_source_recall,
    open_source_recall_review,
    pending_source_recall_reviews,
    read_decision_store,
    rescope_pending_source_recall_review,
    retract_erpnext_source_message,
    review_todo_store,
    source_cluster_store,
    source_recall_review_message_ids,
)

from . import message_store, wecom_archive_receiver as receiver
from .message_store import SourceMessage, _operations

RECALL_CLUSTER_REFERENCE_KEYS = (
    "source_message_ids",
    "linked_context_message_ids",
    "primary_message_id",
    "linked_context_message_id",
)
# 撤回后即重发（所有者 10-19 定的规则）：同群同发送人同类型，发在原消息之后、撤回后
# 2 分钟内，且重发已挂到同一笔正式结果上（同一主消息/同一来源簇，或内容逐字节相同），
# 就保留正式结果、不建人工撤回复核；一次撤回只留一条复核（由审核 Owner 合并）。
RECALL_RESEND_WINDOW_SECONDS = 120
RECALL_REVIEW_REASON_CODE = SOURCE_RECALL_REVIEW_REASON_CODE
RECALL_CLUSTER_REVIEW_REASON_CODE = SOURCE_RECALL_CLUSTER_REVIEW_REASON_CODE
RECALL_RESEND_RULE = "source_recall_resend.v1"
RECALL_STATUSES = {"recalled", "recalled_review"}
PROCESSED_PARSE_STATUSES = {"imported", "reviewed", "parsed", "skipped"}
SETTLED_PARSE_STATUSES = frozenset({"parsed", "reviewed", "imported"})
NON_FORMAL_PARSED_TYPES = frozenset({
    "business_agent_review_context",
    "source_reference",
    "ignore",
    "growth_image_ignored",
    "ignored",
    "not_needed",
    "source_recall",
})


def _number(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


class MessageBuffer:
    """撤回这一轮里改过的群消息先记在这里，读的时候盖在消息口读到的上面；这一轮办完再一起写回消息口。"""

    def __init__(self) -> None:
        self.dirty: dict[int, SourceMessage] = {}

    def mark(self, message: SourceMessage) -> None:
        self.dirty[int(message.id)] = message

    async def get(self, message_id: int) -> SourceMessage | None:
        if int(message_id) in self.dirty:
            return self.dirty[int(message_id)]
        return await message_store.get_message(int(message_id), with_links=True)

    async def between(self, *, group_name: str, since: datetime, until: datetime) -> list[SourceMessage]:
        rows = await message_store.list_messages(groups=[group_name], since=since, until=until, with_links=True)
        merged = [self.dirty.get(int(row.id), row) for row in rows]
        return sorted(merged, key=lambda row: (row.wechat_timestamp or datetime.min, int(row.id)))

    async def flush(self) -> int:
        # 先写非撤回兄弟（如重排入队），最后写撤回目标本身：
        # 任一兄弟写回失败时目标仍停在未撤回态、游标不落盘，下轮重试能完整重演兄弟重排，
        # 避免“目标先落盘、兄弟失败→下轮误判 already_recalled 并补记序号”的部分成功吞错（#4210）。
        ordered = sorted(
            self.dirty.values(),
            key=lambda msg: (
                1
                if str(msg.parse_status or "").strip() in RECALL_STATUSES
                or str(msg.parsed_type or "").strip() == "source_recall"
                else 0,
                int(msg.id),
            ),
        )
        for message in ordered:
            await message_store.save_message(message)
        written = len(self.dirty)
        self.dirty.clear()
        return written


def _json_object(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _positive_ints(value: Any) -> list[int]:
    values = value if isinstance(value, list) else [value]
    result: list[int] = []
    for item in values:
        if isinstance(item, bool):
            continue
        try:
            number = int(item)
        except (TypeError, ValueError):
            continue
        if number > 0 and number not in result:
            result.append(number)
    return result


def _payload_message_ids(payload: dict[str, Any], message_id: int) -> list[int]:
    result = [int(message_id)]
    for key in RECALL_CLUSTER_REFERENCE_KEYS:
        for item in _positive_ints(payload.get(key)):
            if item not in result:
                result.append(item)
    return result


def _day_bounds(value: datetime) -> tuple[datetime, datetime]:
    start = value.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


async def _recall_cluster_rows(
    buf: MessageBuffer,
    *,
    row: SourceMessage,
    previous_payload: dict[str, Any],
) -> list[SourceMessage]:
    """只认确定性同批事实（#4210）：
    1. 持久化读单批次（source_cluster_store.source_history）中的真实同批成员；
    2. 消息投影中显式记录的 source_message_ids 等引用键。
    不按相邻时间推断同批关系，避免把同群不同发送人、不同业务的消息卷入撤回重排。"""
    message_id = int(row.id)
    referenced = set(_payload_message_ids(previous_payload, message_id))
    history = await source_cluster_store.source_history(
        source_refs=[f"wechat:{message_id}"],
        members=True,
    )
    if history:
        latest_cluster = history[0][1]
        for member in latest_cluster.members:
            if member.source_kind == "wechat" and str(member.source_id or "").isdigit():
                number = int(member.source_id)
                if number > 0:
                    referenced.add(number)
    if row.wechat_timestamp is None:
        same_day_rows = [row]
    else:
        since, until = _day_bounds(row.wechat_timestamp)
        same_day_rows = await buf.between(group_name=row.group_name, since=since, until=until)
    changed = True
    while changed:
        changed = False
        for candidate in same_day_rows:
            candidate_ids = set(_payload_message_ids(_json_object(candidate.parsed_data_json), int(candidate.id)))
            if candidate_ids & referenced and not candidate_ids.issubset(referenced):
                referenced.update(candidate_ids)
                changed = True
    by_id = {int(candidate.id): candidate for candidate in same_day_rows}
    for number in sorted(referenced - by_id.keys()):
        extra_row = await buf.get(number)
        if extra_row is not None:
            by_id[int(extra_row.id)] = extra_row
    result = [by_id[number] for number in referenced if number in by_id]
    return sorted(result, key=lambda item: (item.wechat_timestamp or datetime.min, int(item.id)))


def _is_queue_payload(row: SourceMessage) -> bool:
    parsed_type = str(row.parsed_type or "").strip()
    queue_types = {binding.runtime_spec.queue_parsed_type for binding in bindings_in_digest_order()}
    if parsed_type in queue_types or parsed_type.endswith("_queue"):
        return True
    payload = _json_object(row.parsed_data_json)
    return bool(payload.get("queued_at") and (payload.get("queue_reason") or payload.get("kind") in queue_types))


def _is_formally_settled_message(
    row: SourceMessage,
    *,
    formal_doc_ids: set[int] = frozenset(),
    consumed_write_ids: set[int] = frozenset(),
    approved_review_ids: set[int] = frozenset(),
    excluded_doc_names: set[str] = frozenset(),
) -> bool:
    """统一正式入账判据（替代老 SQLite 唯一认 parse_status == 'imported' 的死判据，#4210）：
    认正式挂单（Communication Link / Linked）、read_source_message_documents 已提交单据、
    consumed 写账 Decision、WechatReview approved/modified，以及非队列态/非待审占位态的 parsed/reviewed/imported。"""
    number = int(row.id)
    active_links = [
        pair for pair in (row.links or ())
        if not excluded_doc_names or str(pair[1]) not in excluded_doc_names
    ]
    if active_links:
        return True
    if number in formal_doc_ids or number in consumed_write_ids or number in approved_review_ids:
        return True
    parse_status = str(row.parse_status or "").strip()
    parsed_type = str(row.parsed_type or "").strip()
    payload = _json_object(row.parsed_data_json)
    if (
        parse_status in SETTLED_PARSE_STATUSES
        and not _is_queue_payload(row)
        and parsed_type not in NON_FORMAL_PARSED_TYPES
        and not payload.get("review_context")
    ):
        return True
    return False


async def _formally_settled_message_ids(
    rows: Iterable[SourceMessage],
    *,
    excluded_doc_names: set[str] = frozenset(),
    require_active_ledger_fact: bool = False,
) -> set[int]:
    """批量判定一组群消息哪些已正式入账/结案（零 N+1 查询）。"""
    items = list(rows)
    ids = sorted({int(item.id) for item in items if int(item.id) > 0})
    if not ids:
        return set()
    formal_doc_ids: set[int] = set()
    erp = _operations("ErpClient").from_settings()
    try:
        docs = await _operations("read_source_message_documents")(erp, ids)
    finally:
        await erp.close()
    for doc in docs:
        if excluded_doc_names and str(doc.get("name") or "") in excluded_doc_names:
            continue
        source_num = _number(doc.get("source_wechat_message_id") or doc.get(_operations("SOURCE_MESSAGE_FIELD")))
        if source_num is not None and source_num > 0:
            formal_doc_ids.add(source_num)
    consumed_write_ids = {
        int(decision.source_id)
        for decision in await read_decision_store.list_decisions(
            source_kind="wechat",
            source_ids=ids,
            states=("consumed", "applying"),  # 正在往账上记的也算：撤回那一刻单还没出来，几秒后就有了，不能当没记过
            blobs=(),
        )
        if str(decision.action or "") == "write" and str(decision.source_id or "").isdigit()
    }
    if require_active_ledger_fact:
        return formal_doc_ids | consumed_write_ids
    approved_review_ids = {
        int(item.wechat_message_id)
        for item in await review_todo_store.list_wechat_reviews(
            statuses=("approved", "modified"),
            source_ids=ids,
        )
    }
    return {
        int(item.id)
        for item in items
        if _is_formally_settled_message(
            item,
            formal_doc_ids=formal_doc_ids,
            consumed_write_ids=consumed_write_ids,
            approved_review_ids=approved_review_ids,
            excluded_doc_names=excluded_doc_names,
        )
    }


async def _standing(erp: Any, refs: Iterable[Iterable[str]]) -> list[list[str]]:
    """这几张单里还有效的，后记的在前：要作废也从它起。"""
    found = []
    for doctype, name in {tuple(ref) for ref in refs}:
        found += [(str(row["creation"]), doctype, name) for row in await erp.list(
            doctype, fields=["creation"], filters=[["name", "=", name], ["docstatus", "=", 1]], live=True)]
    return [[doctype, name] for _created, doctype, name in sorted(found, reverse=True)]


async def _standing_documents(messages: Iterable[SourceMessage], blocked: str = "") -> dict[str, Any]:
    """这几条消息记出、还没作废的单，写进复核给人看是哪张。

    挂在消息上的和“来源消息”栏写着它的都要查：付款单有的只写了来源、没挂上消息，只查一样会漏写单号。"""
    messages = list(messages)
    erp = _operations("ErpClient").from_settings()
    try:
        written = await _operations("read_source_message_documents")(erp, [message.id for message in messages])
        documents = await _standing(erp, [*(pair for message in messages for pair in message.links), *((doc["doctype"], doc["name"]) for doc in written)])
    finally:
        await erp.close()
    names = "、".join(f"{_operations('document_label')(doctype)} {name}" for doctype, name in documents)
    return {"documents": documents, "said": (f"还在账上的单：{names}。" if names else "")
            + (f"没能自动作废：{_operations('refusal_text')(blocked).rstrip('。.')}。" if blocked else "")}


async def _documents_gone(reviews: Iterable[Any]) -> bool:
    """复核里列的单都已经作废了（人在单上作废的、照补发的那张改过重开的）：没有要问的了。

    为什么：不收掉，卡上还问“这张作废还是留着”，老板顺手一点“作废”，会把刚改对的那张也作废（#5042 样板机上碰到的）。"""
    refs = [ref for review in reviews for ref in _json_object(review.suggested_data_json).get("documents") or ()]
    if not refs:
        return False
    erp = _operations("ErpClient").from_settings()
    try:
        return not await _standing(erp, refs)
    finally:
        await erp.close()


def _review_payload_mentions_ids(raw: str | None, message_ids: set[int]) -> bool:
    payload = _json_object(raw)
    return bool(set(_payload_message_ids(payload, 0)) & message_ids)


def _local_time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value or "").strip())
    except ValueError:
        return None


def _original_names(message: SourceMessage) -> list[str]:
    """认是不是同一张原图用的名字：企业收件是带指纹的文件名，通用收件的原件只记了指纹。"""
    return message.image_paths or [str(item["sha256"]) for item in message.source.get("media") or ()]


async def _recall_resend(buf: MessageBuffer, recalled_id: int) -> int | None:
    """撤回消息在窗口内由同一发送人重发、且重发挂到同一笔正式结果上时，返回重发消息号。"""

    row = await buf.get(int(recalled_id))
    if row is None or str(row.sender or "").strip() in {"", receiver.UNKNOWN_SENDER_NAME}:
        # 未映射发送人共用“未知成员”标签，分不清是不是同一个人，不判重发。
        return None
    payload = _json_object(row.parsed_data_json)
    recall = payload.get("_source_recall") if isinstance(payload.get("_source_recall"), dict) else {}
    sent_at = row.wechat_timestamp
    recalled_at = _local_time(recall.get("recalled_at"))
    if sent_at is None or recalled_at is None:
        return None
    deadline = recalled_at + timedelta(seconds=RECALL_RESEND_WINDOW_SECONDS)
    primaries = {int(row.id), *_positive_ints(payload.get("primary_message_id"))}
    formal_cluster = set(_positive_ints(payload.get("source_message_ids")))
    if deadline <= sent_at:
        return None
    candidates = [
        candidate
        for candidate in await buf.between(group_name=row.group_name, since=sent_at,
                                           until=deadline + timedelta(microseconds=1))
        if candidate.sender == row.sender and candidate.msg_type == row.msg_type and int(candidate.id) != int(row.id)
        and candidate.source.get("conversation") == row.source.get("conversation")  # 通用收件的群都记在同一个来源名下
    ]
    for candidate in candidates:
        candidate_at = candidate.wechat_timestamp
        status = str(candidate.parse_status or "").strip()
        if candidate_at is None or not sent_at < candidate_at <= deadline or status in RECALL_STATUSES:
            continue
        candidate_primaries = set(_positive_ints(_json_object(candidate.parsed_data_json).get("primary_message_id")))
        same_formal_result = bool(candidate_primaries & primaries) or int(candidate.id) in formal_cluster
        if row.msg_type == "text":
            same_content = (candidate.content or "") == (row.content or "")
        else:
            # 一条带几张原件的，每张都重发了、附的话也没变才算；只重发其中一张，剩下那张的单还得有人看。
            same_content = bool(_original_names(row)) and candidate.source.get("note") == row.source.get("note") and all(
                receiver.same_image_identity(candidate_paths=_original_names(candidate), candidate_media_sha256=None,
                                             existing_paths=[name])
                for name in _original_names(row)
            )
        if same_formal_result or (same_content and status in PROCESSED_PARSE_STATUSES):
            return int(candidate.id)
    return None


async def _open_recall_review(
    buf: MessageBuffer,
    *,
    message_id: int,
    suggested_type: str,
    payload: dict[str, Any],
) -> str:
    """撤回需不需要人：每条撤回都已重发并挂上正式结果的不建；其余交审核 Owner 建或并入在途复核。"""

    recalled, _ = source_recall_review_message_ids(message_id, payload)
    for item in recalled:
        if await _recall_resend(buf, item) is None:
            break
    else:
        if recalled:
            return "kept_by_resend"
    questions = review_todo_store.review_questions(payload, [{"observed_value": {"say": payload["_review_reason"]}}])
    if questions:
        payload["_review_reason"] = questions[0]
    return await open_source_recall_review(
        None,
        message_id=message_id,
        suggested_type=suggested_type,
        payload=payload,
    )


async def _mark_messages_recalled(buf: MessageBuffer, message_ids: Iterable[int]) -> None:
    for message_id in message_ids:
        message = await buf.get(int(message_id))
        if message is not None and message.parse_status == "recalled_review":
            message.parse_status = "recalled"
            buf.mark(message)


async def _settle_recall_reviews(buf: MessageBuffer, *, apply: bool) -> dict[str, Any]:
    pending = await pending_source_recall_reviews(None)
    incidents: list[dict[str, Any]] = []
    for review, payload in pending:
        recalled, involved = source_recall_review_message_ids(int(review.wechat_message_id), payload)
        incident = {"keeper": review, "recalled": set(recalled), "involved": set(involved), "merged": []}
        # 与已有事件有交集的全部并进来（含经本条桥接的多个事件），保留最早一条复核。
        for other in [item for item in incidents if item["involved"] & involved]:
            incidents.remove(other)
            first, second = sorted((other, incident), key=lambda item: int(item["keeper"].id))
            first["recalled"] |= second["recalled"]
            first["involved"] |= second["involved"]
            first["merged"] = sorted(
                [*first["merged"], second["keeper"], *second["merged"]], key=lambda row: int(row.id)
            )
            incident = first
        incidents.append(incident)
    incidents.sort(key=lambda item: int(item["keeper"].id))
    merged_ids: list[int] = []
    kept: list[dict[str, Any]] = []
    for incident in incidents:
        keeper_id = int(incident["keeper"].id)
        for review in incident["merged"]:
            merged_ids.append(int(review.id))
            if apply:
                await close_wechat_review_for_source_recall(
                    None,
                    review_id=int(review.id),
                    review_status="superseded",
                    reviewer="system:source_recall_resend",
                    reason_code="source_recall_review_merged",
                    final_type="source_recall",
                    final_data={"resolution": "merged_into_review", "review_id": keeper_id, "rule": RECALL_RESEND_RULE},
                )
        resends = {item: await _recall_resend(buf, item) for item in sorted(incident["recalled"])}
        gone = await _documents_gone([incident["keeper"], *incident["merged"]])
        if not gone and (not resends or any(value is None for value in resends.values())):
            if apply and incident["merged"]:
                await rescope_pending_source_recall_review(
                    None,
                    review_id=keeper_id,
                    recalled_ids=incident["recalled"],
                    involved_ids=incident["involved"],
                    merged=[_json_object(item.suggested_data_json) for item in incident["merged"]],
                )
            continue
        kept.append({"review_id": keeper_id, "resends": {str(key): value for key, value in resends.items()}})
        if apply:
            await close_wechat_review_for_source_recall(
                None,
                review_id=keeper_id,
                review_status="superseded",
                reviewer="system:source_recall_resend",
                reason_code="source_recall_documents_gone" if gone else "source_recall_resend_keeps_formal_result",
                final_type="source_recall",
                final_data={
                    "resolution": "documents_gone" if gone else "keep_formal_result",
                    "rule": RECALL_RESEND_RULE,
                    "resend_message_ids": {str(key): value for key, value in resends.items()},
                },
            )
            await _mark_messages_recalled(buf, list(resends))
    return {
        "pending_recall_reviews": len(pending),
        "merged_review_ids": merged_ids,
        "kept_formal_result": kept,
    }


async def _insert_cluster_retraction_review(
    buf: MessageBuffer,
    *,
    primary: SourceMessage,
    recalled_ids: list[int],
    cluster_ids: list[int],
    standing: dict[str, Any],
) -> int:
    payload = {
        "_review_reason": "同一批里有一条撤回了，可这批已经记上账。系统不自动删，作废还是留着请您定。" + standing["said"],
        "documents": standing["documents"],
        "_review_reason_code": RECALL_CLUSTER_REVIEW_REASON_CODE,
        "source_message_ids": cluster_ids,
        "recalled_source_message_ids": recalled_ids,
        "primary_message_id": int(primary.id),
    }
    outcome = await _open_recall_review(
        buf,
        message_id=int(primary.id),
        suggested_type=str(primary.parsed_type or "source_recall"),
        payload=payload,
    )
    return 1 if outcome == "created" else 0


def _empty_cluster_result(**overrides: int) -> dict[str, int]:
    return {
        "cluster_messages_requeued": 0,
        "cluster_all_sources_recalled": 0,
        "cluster_pending_reviews_superseded": 0,
        "cluster_retraction_reviews_created": 0,
        **overrides,
    }


async def _reschedule_cluster_after_recall(
    buf: MessageBuffer,
    *,
    recalled_row: SourceMessage,
    previous_payload: dict[str, Any],
) -> dict[str, int]:
    cluster_rows = await _recall_cluster_rows(buf, row=recalled_row, previous_payload=previous_payload)
    cluster_ids = sorted(int(item.id) for item in cluster_rows)
    recalled_ids = sorted(
        int(item.id)
        for item in cluster_rows
        if str(item.parse_status or "").strip() in {"recalled", "recalled_review"}
        or str(item.parsed_type or "").strip() == "source_recall"
    )
    active_rows = [item for item in cluster_rows if int(item.id) not in set(recalled_ids)]
    if not active_rows:
        return _empty_cluster_result(cluster_all_sources_recalled=1)

    active_ids = [int(item.id) for item in active_rows]
    settled_ids = await _formally_settled_message_ids(active_rows)
    formal_rows = [item for item in active_rows if int(item.id) in settled_ids]
    if formal_rows:
        primary = sorted(formal_rows, key=lambda item: int(item.id))[0]
        created = await _insert_cluster_retraction_review(
            buf,
            primary=primary,
            recalled_ids=recalled_ids,
            cluster_ids=cluster_ids,
            standing=await _standing_documents(formal_rows),
        )
        return _empty_cluster_result(cluster_retraction_reviews_created=created)

    superseded = 0
    pending_rows = await review_todo_store.list_wechat_reviews(
        statuses=("pending",), source_ids=active_ids,
    ) if active_ids else []
    cluster_id_set = set(cluster_ids)
    for review in pending_rows:
        if not (
            _review_payload_mentions_ids(review.suggested_data_json, cluster_id_set)
            or _review_payload_mentions_ids(review.final_data_json, cluster_id_set)
        ):
            continue
        await close_wechat_review_for_source_recall(
            None,
            review_id=int(review.id),
            review_status="superseded",
            reviewer="system:source_recall_reprocess",
            reason_code="source_recall_cluster_reprocess",
        )
        superseded += 1

    requeued = 0
    recalled_set = set(recalled_ids)
    for active in active_rows:
        binding = binding_for_group(str(active.group_name or ""))
        if binding is None:
            continue
        queue_type = binding.runtime_spec.queue_parsed_type
        previous = _json_object(active.parsed_data_json)
        marker = sorted(_positive_ints(previous.get("recalled_source_message_ids")))
        if (
            str(active.parsed_type or "") == queue_type
            and str(active.parse_status or "") == "agent_pending"
            and marker == recalled_ids
        ):
            continue
        payload = {
            "kind": queue_type,
            "business_date": active.wechat_timestamp.date().isoformat() if active.wechat_timestamp else None,
            "queued_at": datetime.now(UTC).isoformat(),
            "source_message_id": active.source_message_id,
            "queue_reason": "source_recall_cluster_reprocess",
            "source_message_ids": cluster_ids,
            "recalled_source_message_ids": recalled_ids,
            "active_source_message_ids": [item for item in cluster_ids if item not in recalled_set],
            "_previous_parse_state": {
                "parsed_type": active.parsed_type,
                "parse_status": active.parse_status,
            },
        }
        active.parsed_type = queue_type
        active.parsed_data_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        active.parse_status = "agent_pending"
        active.parse_confidence = 1.0
        buf.mark(active)
        requeued += 1
    return _empty_cluster_result(
        cluster_messages_requeued=requeued,
        cluster_pending_reviews_superseded=superseded,
    )


def _recall_result(**overrides: int) -> dict[str, int]:
    return {
        "marked_recalled": 0,
        "already_recalled": 0,
        "pending_reviews_retracted": 0,
        "retraction_reviews_created": 0,
        **_empty_cluster_result(),
        **overrides,
    }


async def mark_planned_message_recalled(buf: MessageBuffer, detail: dict[str, Any]) -> dict[str, int]:
    existing_match = detail.get("existing_match") if isinstance(detail.get("existing_match"), dict) else {}
    message_id = existing_match.get("id")
    if not message_id:
        return _recall_result()
    row = await buf.get(int(message_id))
    if row is None:
        return _recall_result()

    recall = detail.get("recall") if isinstance(detail.get("recall"), dict) else {}
    previous_type = str(row.parsed_type or "").strip()
    previous_status = str(row.parse_status or "").strip()
    payload = _json_object(row.parsed_data_json)
    existing_recall = payload.get("_source_recall") if isinstance(payload.get("_source_recall"), dict) else {}
    if (
        previous_type == "source_recall"
        and previous_status in {"recalled", "recalled_review"}
        and (
            not existing_recall
            or (
                existing_recall.get("revoke_seq") == recall.get("revoke_seq")
                and existing_recall.get("original_wecom_msg_id") == recall.get("original_wecom_msg_id")
            )
            or existing_recall.get("original_wecom_msg_id") == recall.get("original_wecom_msg_id")
        )
    ):
        return _recall_result(already_recalled=1)
    payload["_source_recall"] = recall
    payload.setdefault(
        "_previous_parse_state",
        {
            "parsed_type": previous_type or None,
            "parse_status": previous_status or None,
        },
    )
    # 直写 ERPNext 的单据（如收款）按消息号当场作废；若上一轮已自动作废并让决定失效但消息写回中断，
    # 本轮 retract 返回空，也要认出已因本条撤回作废过的决定，只按剩余活跃账本事实判定是否仍需人工复核（#4210）。
    blocked, erpnext_cancelled = "", []
    try:
        erpnext_cancelled = await retract_erpnext_source_message(None, message_id=int(message_id))
    except ReviewRetractionUnsupportedError as exc:
        # 账本不让作废（后面已有单引用它、没权限）：账没动，交人看。以前这里直接报错，整轮收件每分钟卡在这一条。
        blocked = str(exc)
    prior_retracted = False
    if not erpnext_cancelled:
        invalidated = await read_decision_store.list_decisions(
            source_kind="wechat",
            source_ids=[int(message_id)],
            states=("invalidated",),
        )
        recall_reason = f"source_message_recalled:{int(message_id)}"
        prior_retracted = any(
            (decision.payload.get("invalidation") or {}).get("reason") == recall_reason
            for decision in invalidated
        )
    already_settled = int(row.id) in await _formally_settled_message_ids(
        [row],
        excluded_doc_names=set(erpnext_cancelled),
        require_active_ledger_fact=bool(erpnext_cancelled or prior_retracted),
    )
    needs_review = already_settled or bool(blocked)
    row.parsed_type = "source_recall"
    row.parsed_data_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    row.parse_status = "recalled_review" if needs_review else "recalled"
    row.parse_confidence = None
    buf.mark(row)

    pending_reviews_retracted = 0
    retraction_reviews_created = 0
    if needs_review:
        standing = await _standing_documents([row], blocked)
        review_payload = {
            "_source_recall": recall,
            "_review_reason": "这条消息撤回了，可单子已经记上账。系统不自动删，作废还是留着请您定。" + standing["said"],
            "documents": standing["documents"],
            "_review_reason_code": RECALL_REVIEW_REASON_CODE,
            # 同一批的都写上：一张单的几张照片挨个撤，只留一张复核（所有者 10-19“一次撤回只留一条”）。
            "source_message_ids": [int(item.id) for item in await _recall_cluster_rows(buf, row=row, previous_payload=payload)],
            "previous_parsed_type": previous_type or None,
            "previous_parse_status": previous_status or None,
        }
        outcome = await _open_recall_review(
            buf,
            message_id=int(message_id),
            suggested_type=previous_type or "source_recall",
            payload=review_payload,
        )
        retraction_reviews_created = 1 if outcome == "created" else 0
        if outcome == "kept_by_resend":
            row.parse_status = "recalled"
            buf.mark(row)
    else:
        pending_reviews = await review_todo_store.list_wechat_reviews(
            statuses=("pending",), source_ids=[int(message_id)],
        )
        for pending_review in pending_reviews:
            await close_wechat_review_for_source_recall(
                None,
                review_id=int(pending_review.id),
                review_status="retracted",
                reviewer="system:wecom_recall",
                reason_code="wecom_source_recalled",
                final_type="source_recall",
            )
            pending_reviews_retracted += 1
    cluster_result = (
        _empty_cluster_result()
        if already_settled or erpnext_cancelled or prior_retracted
        else await _reschedule_cluster_after_recall(buf, recalled_row=row, previous_payload=payload)
    )
    return {
        "marked_recalled": 1,
        "already_recalled": 0,
        "pending_reviews_retracted": pending_reviews_retracted,
        "retraction_reviews_created": retraction_reviews_created,
        "erpnext_documents_cancelled": len(erpnext_cancelled),
        **cluster_result,
    }


def _has_reader() -> bool:
    """通用版只配了收件、没配读单账号的，没人读过，账上不会有它的单；去查账会报缺钥匙，把后面的收件全卡住。"""
    return bool(settings.erpnext_reader_agent_api_token) or not settings.generic_runtime


async def _being_read(message_id: int) -> bool:
    """正读着、正记着的先只标撤回，读完再由 ``settle_recalls`` 照规则办：这会儿账上还没有它的单，几秒后就记出来了，现在收掉就没人问。"""
    return any(batch.lease_expires_at is None or batch.lease_expires_at > message_store.utc_now()
               for _, batch in await source_cluster_store.source_history(
                   source_refs=[f"wechat:{message_id}"], statuses=("running", "awaiting_owner_apply", "promotion_running")))


async def recall_message(message_id: int, *, at: datetime, original_id: str) -> None:
    """通用收件口说这条撤回了（``at`` 是业务时间）。账和待审都用读单员自己的账号办，单本来就是它记的。"""
    message = await message_store.get_message(message_id, with_links=_has_reader())
    message.source["media_status"] = "recalled"
    if not _has_reader():
        message.parse_status = "recalled"
        await message_store.save_message(message)
        return
    with acting_agent("reader_agent"):
        if await _being_read(message_id):
            if message.parse_status not in RECALL_STATUSES:
                message.parse_status = "recalled"
                await message_store.save_message(message)
            return
        buf = MessageBuffer()
        buf.mark(message)
        await mark_planned_message_recalled(buf, {"existing_match": {"id": message_id}, "recall": {
            "recalled_at": receiver.format_wechat_timestamp(at), "original_wecom_msg_id": original_id}})
        await buf.flush()


async def settle_recalls() -> None:
    """通用收件口每分钟顺带收一次：撤回后马上重发、已经挂到同一笔的，单子已经作废的，把开着的复核收掉；只标了撤回的（网页上撤的、撤的时候正读着的），照同一套规则办完。

    只办一天内撤的：以前的版本撤回不动账，老早撤过、人已经处理好的，升级后不回头去作废。"""
    if not _has_reader():
        return
    async with message_store.ingress_lock():  # 看完到收掉之间，不能又有一条撤回并进来被一起收了
        with acting_agent("reader_agent"):
            buf = MessageBuffer()
            await _settle_recall_reviews(buf, apply=True)
            await buf.flush()
        for message in await message_store.list_messages(groups=[message_store.DIRECT_GROUP], states=RECALL_STATUSES, with_content=False):
            at = datetime.fromisoformat(str(message.modified))
            if message.parsed_type != "source_recall" and at > message_store.business_time(message_store.utc_now()) - timedelta(days=1):
                await recall_message(message.id, at=at, original_id=message.source["external_id"])
