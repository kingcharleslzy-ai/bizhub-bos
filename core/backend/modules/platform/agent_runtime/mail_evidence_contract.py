"""Shared completeness and deterministic envelope/context contract for Mail evidence."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import re
from typing import Any

from backend.kernel.runtime.public import find_customer_po_numbers

from .business_agent_semantic_contract import candidate_rows
from .semantic_fact_helpers import (
    SERVER_CONTEXT_BINDING_ORIGIN,
    append_semantic_root_note as _append_root_note,
    fact_text,
    semantic_text_value,
)

# 客户对账单不在内：读单对它提的问题（哪一行差多少）就是待审原因。原来塞进备注，待审只剩一句“缺少可核对的原件”。
MAIL_CONTEXT_RECORD_TYPES = {
    "business_note",
    "unknown",
}

_SCHEDULE_REVIEW_NUMBER_RE = re.compile(r"评审单号")
_SCHEDULE_REVIEW_REQUEST_RE = re.compile(
    r"(?:评审.{0,24}交期|交期.{0,24}评审)",
    re.DOTALL,
)
_EXPLICIT_PO_LITERAL_RE = re.compile(
    r"(?:\bPURCHASE\s+ORDER\b|\bPO\s*(?:NUMBER|NO\.?|#)\b|"
    r"(?:采购)?订单(?:编号|号码|号)|PO\s*号)",
    re.IGNORECASE,
)
_BATCH_LABEL_RE = re.compile(r"(?:^|\n)\s*批次\s*[:：]\s*([^\s\n]+)", re.IGNORECASE)


_CONTEXT_RETAINED_FIELDS = frozenset({"message_date", "subject", "sender", "attachment_refs", "notes"})


def _keep_as_context(candidate: dict[str, Any], *, purpose: str, summary: str, requires_reply: bool) -> None:
    """改记成往来备注：只留信头几栏和概括，明细、疑问都不带。"""
    candidate.update({
        "record_type": "business_note",
        "business_purpose": purpose,
        "facts": {**{field: value for field, value in (candidate.get("facts") or {}).items() if field in _CONTEXT_RETAINED_FIELDS},
                  "summary": summary, "requires_reply": requires_reply},
        "evidence": [
            ev for ev in candidate.get("evidence") or []
            if not str(ev.get("item_ref") or "").strip() and ev.get("field") in _CONTEXT_RETAINED_FIELDS | {"business_purpose"}
        ],
        "uncertainties": [],
    })


def _mail_po_items_are_complete(candidate: dict[str, Any]) -> bool:
    rows = [row for _, row in candidate_rows(candidate.get("facts") or {})]
    return bool(rows) and all(
        all(row.get(field) not in (None, "") for field in ("item_name", "unit", "requested_delivery_date"))
        and any(row.get(field) not in (None, "") for field in ("quantity", "weight_g"))
        for row in rows)


def _normalize_outgoing_mail_thread_context(
    candidate: dict[str, Any],
    *,
    source_catalog: dict[str, dict[str, Any]],
) -> None:
    """Do not re-book quoted/requested events from our outgoing reply."""
    record_type = str(candidate.get("record_type") or "")
    if record_type not in {"po_order", "customer_statement", "quality_reject", "return_dispatch"}:
        return
    source_refs = [str(item).strip() for item in candidate.get("source_refs") or [] if str(item).strip()]
    if not source_refs or any(
        str((source_catalog.get(ref) or {}).get("mail_direction") or "") != "outgoing_self"
        for ref in source_refs
    ):
        return
    if record_type == "return_dispatch":
        facts = candidate.get("facts") or {}
        if fact_text(facts, "tracking_no") or fact_text(facts, "dispatch_status") == "confirmed":
            return

    original_purpose = str(candidate.get("business_purpose") or "").strip()
    summary_by_type = {
        "po_order": "我方发送或回复的 PO 资料只作接单和沟通凭证，不形成新的客户 PO。",
        "customer_statement": "我方发送或回复的对账资料只作沟通凭证，不形成新的客户对账口径。",
        "quality_reject": "我方回复当前邮件线程；引用的客户质量拒收内容只作为上下文，不形成新的质量拒收。",
        "return_dispatch": "我方回复当前邮件线程；引用的待退货内容只作为上下文，没有实际寄出证据时不形成新的退货寄出。",
    }
    _keep_as_context(candidate, purpose="我方邮件回复上下文", summary=summary_by_type[record_type], requires_reply=False)
    if original_purpose:
        _append_root_note(candidate, f"线程引用内容（仅上下文）：{original_purpose}")
    _append_root_note(
        candidate,
        "当前来源为我方发件；引用的拒收或待退货事实不得再次入账；除正式发票或已确认退货寄出外，"
        "随附历史材料也不得登记为新的 PO 或客户对账事实。",
    )


def normalize_mail_schedule_review_context(
    candidate: dict[str, Any],
    *,
    source_catalog: dict[str, dict[str, Any]],
) -> None:
    """Keep a delivery-review request labelled 评审单号 out of formal PO writes."""
    if str(candidate.get("record_type") or "") != "po_order":
        return
    source_refs = [str(val).strip() for val in candidate.get("source_refs") or [] if str(val).strip()]
    if not source_refs:
        return
    texts = [
        str((source_catalog.get(ref) or {}).get("current_content") or "")
        or str((source_catalog.get(ref) or {}).get("content") or "")
        for ref in source_refs
    ]
    if not texts or any(not text.strip() for text in texts):
        return
    joined = "\n".join(texts)
    if (
        _SCHEDULE_REVIEW_NUMBER_RE.search(joined) is None
        or _SCHEDULE_REVIEW_REQUEST_RE.search(joined) is None
        or _EXPLICIT_PO_LITERAL_RE.search(joined) is not None
    ):
        return
    _keep_as_context(candidate, purpose="客户交期评审上下文", requires_reply=True,
                     summary="客户提交交期评审需求；来源标识为评审单号，不是正式 PO。")
    _append_root_note(
        candidate,
        "来源表头明确写明“评审单号”，当前来件仅请求评审交期；未出现正式 PO 标识，因此只保留为沟通上下文。",
    )


def _enrich_mail_po_candidates_from_source_documents(
    semantic_payload: dict[str, Any],
    *,
    parse_po,
    unit_code,
    completion_note: str,
    source_catalog: dict[str, dict[str, Any]],
) -> None:
    """Fill fixed-format PO lines after the model has selected PO semantics."""
    for candidate in semantic_payload.get("candidates") or []:
        if (
            not isinstance(candidate, dict)
            or candidate.get("record_type") != "po_order"
            or _mail_po_items_are_complete(candidate)
        ):
            continue
        rows: list[dict[str, Any]] = []
        for source_ref in candidate.get("source_refs") or []:
            content = str((source_catalog.get(str(source_ref)) or {}).get("content") or "")
            if content:
                rows.extend(
                    parse_po(
                        content,
                        source_file=str(source_ref),
                        order_received_at="",
                        order_from_email="",
                        order_subject="",
                        evidence_id=str(source_ref),
                    )
                )
        po_numbers = sorted({str(row.get("po_number") or "").strip() for row in rows if str(row.get("po_number") or "").strip()})
        if len(po_numbers) != 1 or not rows:
            continue
        facts = candidate.setdefault("facts", {})
        existing_po = semantic_text_value(facts, "po_number")
        found_pos = find_customer_po_numbers(existing_po)
        canonical_existing = found_pos[0] if len(found_pos) == 1 else existing_po
        if existing_po and canonical_existing != po_numbers[0]:
            candidate.setdefault("uncertainties", []).append({
                "field": "po_number",
                "item_ref": None,
                "kind": "source_conflict",
                "detail": f"模型订单号 {existing_po} 与固定格式 PDF 订单号 {po_numbers[0]} 不一致。",
                "source_refs": [str(val) for val in candidate.get("source_refs") or [] if str(val)],
            })
            continue
        facts["po_number"] = po_numbers[0]
        req_dates = sorted({
            str(row.get("requested_delivery_date") or "").strip()
            for row in rows
            if str(row.get("requested_delivery_date") or "").strip()
        })
        if len(req_dates) == 1:
            facts["requested_delivery_date"] = req_dates[0]
        facts["items"] = [
            {"item_ref": f"po-pdf-line-{index}",
             **{field: text for field, value in (
                 ("line_no", row.get("line_no")), ("shipment_num", row.get("shipment_num")),
                 ("part_number", row.get("part_number")), ("item_name", row.get("product")), ("spec", row.get("description")),
                 ("unit", row.get("unit") or unit_code("g")), ("requested_delivery_date", row.get("requested_delivery_date")),
                 ("notes", row.get("fulfillment_note"))) if (text := str(value or "").strip())},
             **{field: float(value) for field, value in (
                 ("quantity", row.get("scheduled_qty_g")), ("weight_g", row.get("scheduled_qty_g")),
                 ("unit_price", row.get("unit_price")), ("line_amount", row.get("line_amount"))) if value not in (None, "")}}
            for index, row in enumerate(rows, start=1)
        ]
        candidate["evidence"] = [
            ev for ev in candidate.get("evidence") or []
            if isinstance(ev, dict) and not str(ev.get("item_ref") or "").strip()
        ]
        supplied = {
            "po_number", "items", "line_no", "shipment_num", "part_number", "item_name",
            "spec", "quantity", "weight_g", "unit", "requested_delivery_date", "unit_price", "line_amount",
        }
        candidate["uncertainties"] = [
            u for u in candidate.get("uncertainties") or []
            if isinstance(u, dict)
            and not (u.get("kind") == "missing_source" and str(u.get("field") or "").rsplit(".", 1)[-1] in supplied)
            and not str(u.get("item_ref") or "").strip()
        ]
        _append_root_note(candidate, completion_note)


def normalize_materialized_mail_context_uncertainties(candidate):
    """Keep materialization-only context gaps out of business Review and derive return_disposition."""
    if candidate.record_type == "quality_reject":
        facts = deepcopy(candidate.facts)
        physical_flags = {
            item.get("physical_return_required")
            for item in facts.get("items") or []
            if isinstance(item, dict) and isinstance(item.get("physical_return_required"), bool)
        }
        facts["return_disposition"] = resolve_mail_return_disposition(
            facts.get("return_disposition"),
            physical_flags,
        )
        uncertainties = tuple(
            u for u in candidate.uncertainties
            if not (
                physical_flags == {False}
                and str(facts.get("po_number") or "").strip()
                and isinstance(u, dict)
                and u.get("kind") == "relation_ambiguous"
                and u.get("field") == "po_number"
            )
        )
        return replace(candidate, facts=facts, uncertainties=uncertainties)
    if candidate.record_type not in MAIL_CONTEXT_RECORD_TYPES or not candidate.uncertainties:
        return candidate
    additions: list[str] = []
    for u in candidate.uncertainties:
        if not isinstance(u, dict):
            continue
        field = str(u.get("field") or "").strip()
        detail = str(u.get("detail") or "").strip()
        if field or detail:
            additions.append("上下文未闭合" + (f"（{field}）" if field else "") + (f"：{detail}" if detail else "。"))
    facts = deepcopy(candidate.facts)
    notes = [str(facts.get("notes") or "").strip(), *dict.fromkeys(additions)]
    facts["notes"] = "；".join(item for item in notes if item) or None
    return replace(candidate, facts=facts, uncertainties=())


def normalize_mail_candidate_uncertainties_after_context(
    semantic_payload: dict[str, Any],
    *,
    tool_bundle: dict[str, Any] | None,
    source_catalog: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Clear a PO uncertainty only after deterministic Mail context uniquely closes it."""
    output = deepcopy(semantic_payload)
    context_results = [
        item for item in (tool_bundle or {}).get("results") or []
        if isinstance(item, dict) and item.get("binding_origin") == SERVER_CONTEXT_BINDING_ORIGIN
    ]
    for candidate in output.get("candidates") or []:
        if not isinstance(candidate, dict) or str(candidate.get("record_type") or "") != "quality_reject":
            continue
        candidate_ref = str(candidate.get("candidate_ref") or "").strip()
        source_refs = {str(item).strip() for item in candidate.get("source_refs") or [] if str(item).strip()}
        matching_rows = [
            row
            for result in context_results
            if candidate_ref
            and candidate_ref in {str(item).strip() for item in result.get("candidate_refs") or []}
            and str(result.get("record_type") or "") == "quality_reject"
            and str(result.get("source_ref") or "").strip() in source_refs
            for row in result.get("rows") or []
            if isinstance(row, dict)
        ]
        po_values = {str(row.get("po_number") or "").strip() for row in matching_rows if str(row.get("po_number") or "").strip()}
        if len(po_values) != 1:
            continue
        retained = [
            u for u in candidate.get("uncertainties") or []
            if not (
                isinstance(u, dict)
                and str(u.get("field") or "") == "po_number"
                and str(u.get("kind") or "") in {"missing_source", "relation_ambiguous"}
            )
        ]
        if len(retained) == len(candidate.get("uncertainties") or []):
            continue
        candidate["uncertainties"] = retained

        shipment_values = {
            str(row.get("shipment_num") or "").strip()
            for row in matching_rows
            if str(row.get("shipment_num") or "").strip()
        }
        facts = candidate.setdefault("facts", {})
        observed_shipment = semantic_text_value(facts, "shipment_num")
        current_text = "\n".join(
            str(((source_catalog or {}).get(ref) or {}).get("current_content") or "")
            for ref in source_refs
        )
        batch_values = {m.group(1).strip() for m in _BATCH_LABEL_RE.finditer(current_text) if m.group(1).strip()}
        if (
            len(matching_rows) == 1
            and len(shipment_values) == 1
            and observed_shipment
            and batch_values == {observed_shipment}
            and observed_shipment not in shipment_values
        ):
            facts["shipment_num"] = next(iter(shipment_values))
            _append_root_note(candidate, f"来源批次：{observed_shipment}")
    return output


def resolve_mail_return_disposition(
    stated: Any,
    physical_return_flags: set[bool],
) -> Any:
    """Let explicit line-level physical-return facts decide the disposition."""

    if physical_return_flags == {False, True}:
        return "mixed"
    if physical_return_flags == {True}:
        return "physical_return"
    if physical_return_flags == {False}:
        return "financial_only"
    return stated


def mail_evidence_missing_fields(
    record_type: str,
    payload: dict[str, Any],
) -> list[str]:
    """Return facts that must be reviewed before the Mail Owner can write."""

    missing: list[str] = []
    if record_type in {"po_order", "quality_reject", "return_dispatch"}:
        selected_return = record_type in {"quality_reject", "return_dispatch"} and (any(
            isinstance(item, dict) and item.get("return_origin") for item in payload.get("items") or ()
        ) or (record_type == "return_dispatch" and re.fullmatch(
            r"(sales_return_case:\d+|ToDo:[A-Za-z0-9_.-]+)", str(payload.get("linked_formal_record") or "").strip()) is not None))
        # 退货补运单挂已有退货案时，采购单号由退货案负责方从那张案上取。
        if not selected_return and not str(payload.get("po_number") or "").strip():
            missing.append("po_number")
    if record_type == "po_order":
        items = [
            item
            for item in payload.get("items") or []
            if isinstance(item, dict)
        ]
        if not items:
            missing.append("items")
        for index, item in enumerate(items):
            if not any(
                str(item.get(key) or "").strip()
                for key in ("item_name", "spec", "part_number")
            ):
                missing.append(f"items[{index}].item_name")
            if all(
                item.get(key) in (None, "")
                for key in ("quantity", "weight_g")
            ):
                missing.append(f"items[{index}].quantity")
            if not str(
                item.get("requested_delivery_date")
                or payload.get("requested_delivery_date")
                or ""
            ).strip():
                missing.append(
                    f"items[{index}].requested_delivery_date"
                )
    if record_type == "quality_reject":
        if not str(payload.get("reason") or "").strip():
            missing.append("reason")
        items = [
            item
            for item in payload.get("items") or []
            if isinstance(item, dict)
        ]
        if not any(
            payload.get(key) not in (None, "")
            for key in (
                "rejected_quantity",
                "rejected_weight_g",
                "deduction_percentage",
            )
        ) and not any(
            any(
                item.get(key) not in (None, "")
                for key in (
                    "quantity",
                    "weight_g",
                    "deduction_percentage",
                )
            )
            for item in items
        ):
            missing.append("rejected_measure")
        elif payload.get("rejected_weight_g") in (None, ""):
            missing.append("rejected_weight_g")
    if (
        record_type == "return_dispatch"
        and payload.get("dispatch_status") == "confirmed"
        and not str(payload.get("tracking_no") or "").strip()
    ):
        missing.append("tracking_no")
    return list(dict.fromkeys(missing))


async def preview_mail_evidence_command(
    *,
    message,
    record_type: str,
    command: dict[str, Any],
    business_types, resolve_thread_facts, native_preview,
) -> dict[str, Any]:
    business_type = business_types.get(record_type)
    if business_type is None:
        return {
            "status": "blocked",
            "risk_code": "owner_lifecycle_conflict",
            "detail": f"unsupported_mail_evidence_type:{record_type}",
        }
    payload = (
        command.get("payload")
        if isinstance(command.get("payload"), dict)
        else {}
    )
    owner_facts = dict(payload)
    formal_relation = None
    if record_type == "return_dispatch":
        owner_facts, formal_relation = (
            await resolve_thread_facts(
                message=message,
                payload=payload,
            )
        )
    missing_fields = mail_evidence_missing_fields(record_type, owner_facts)
    if missing_fields:
        return {
            "status": "blocked",
            "risk_code": "source_required_field_missing",
            "risk_fields": missing_fields,
            "detail": (
                "mail_owner_required_facts_missing:"
                + ",".join(missing_fields)
            ),
            "owner_facts": owner_facts,
            "formal_relation": formal_relation,
        }
    business_key = (
        "business_agent_semantic_v1:"
        + record_type
        + ":"
        + hashlib.sha256(
            json.dumps(
                {
                    "external_message_id": message.external_message_id,
                    "record_type": record_type,
                    "observation_key": command.get("observation_key"),
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()[:32]
    )
    return await native_preview(owner_facts, business_key, formal_relation)
