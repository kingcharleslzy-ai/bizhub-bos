"""Two-phase single-owner boundary for semantic Business Agents."""

from __future__ import annotations

from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import wraps
import hashlib
from inspect import isawaitable
import json
from types import MappingProxyType
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.config import settings
from backend.kernel.runtime.public import document_choices
from backend.kernel.runtime.public import DocumentKernelError, TradeMasterDataError, acting_agent, ledger_read_round
from backend.modules.platform.agent_attention.public import attention_policy
from backend.modules.platform.operations.public import LedgerQuestion
from .original_source_read import SourceMessage, load_source_message
from .public import compiler_policy
from .compiler_policy import warehouse_event_record_types
from .business_text_catalog import is_semantic_agent_of_kind
from .business_agent_typed_command_compiler import (
    OWNER_COMMAND_VERSION,
    CompiledCandidateV1,
)
from .business_agent_owner_command_v1 import (
    OwnerCommandV1,
    OwnerCommandValidationError,
)
from .business_agent_registry import (
    DECISION_VERSION,
    OWNER_PREVIEW_VERSION,
    REVIEW_RISK_DEFINITIONS,
    runtime_fingerprint,
    get_runtime_record_spec,
    review_partition_scope,
    is_owner_answerable_review_field,
    read_materialized_field_value,
    record_names,
    stable_json,
)
from .agent_host import get_business_write_owner, installed_agent_host
from .trade_ledger_apply_service import apply_trade_ledger_result
from .business_agent_existing_document_match import (
    CONFLICT_RISK_CODE,
    ZERO_WRITE_OUTCOMES,
    evidence_identity,
    read_document_evidence,
)
from .owner_threshold_defaults import NO_WRITE_RIGHT, confirms_first
from .read_decision_store import DecisionRecord, get_decision, list_decisions

# 两种税票：同一批里排最后记，更正时改原来那张。
INVOICE_RECORDS = ("issued_invoice", "received_invoice")

RETIRED_MODEL_COMMAND_KEYS = {
    "business_outcome",
    "apply_recommendation",
    "needs_human_review",
    "review_reasons",
    "hard_blocker",
    "gate_result",
    "_evidence_validation",
    "critical_reads",
    "_critical_reads",
    "context_requests",
    "candidate_records",
    "records",
    "_master_data_resolution_gate",
    "_business_agent_decision",
}


class BusinessAgentOwnerError(RuntimeError):
    pass


class BusinessAgentOwnerTechnicalError(BusinessAgentOwnerError):
    """Deterministic implementation/shape failure; never a model retry.

    Transient database contention is represented by ``OperationalError`` and
    retried around the already-compiled Owner transaction.  Recalling the
    model cannot repair an Owner contract or integration bug, so the durable
    SourceCluster must quarantine only the affected candidate until its source
    or code version changes.
    """

    category = "owner_contract_or_integration"
    retryable = False


from .prepared_owner_execution import OwnerStateChanged
from .review_reason_presentation import FORMAL_MISMATCHES_KEY


class BusinessAgentOwnerStateChanged(BusinessAgentOwnerError, OwnerStateChanged):
    def __init__(
        self,
        message: str,
        *,
        risks: tuple[dict[str, Any], ...] = (),
        rejected_preview: OwnerPreviewV1 | None = None,
    ) -> None:
        super().__init__(message)
        self.risks = risks
        self.rejected_preview = rejected_preview


@dataclass(frozen=True)
class OwnerPreviewV1:
    schema_version: str
    status: str
    normalized_command: dict[str, Any]
    formal_state_version: str
    idempotency_key: str
    risks: tuple[dict[str, Any], ...]
    expected_tables: tuple[str, ...]
    readback_plan: dict[str, Any]
    command_hash: str
    contract_fingerprint: str
    preview_token: str
    preview_result: dict[str, Any] | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "status": self.status,
            "normalized_command": self.normalized_command,
            "formal_state_version": self.formal_state_version,
            "idempotency_key": self.idempotency_key,
            "risks": list(self.risks),
            "expected_tables": list(self.expected_tables),
            "readback_plan": self.readback_plan,
            "command_hash": self.command_hash,
            "contract_fingerprint": self.contract_fingerprint,
            "preview_token": self.preview_token,
            "preview_result": self.preview_result,
        }


@dataclass(frozen=True)
class OwnerApplyResultV1:
    schema_version: str
    status: str
    command_hash: str
    preview_token: str
    owner_result: dict[str, Any]
    risks: tuple[dict[str, Any], ...] = ()

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "status": self.status,
            "command_hash": self.command_hash,
            "preview_token": self.preview_token,
            "owner_result": self.owner_result,
            "risks": list(self.risks),
        }


@dataclass(frozen=True)
class OwnerReadbackV1:
    schema_version: str
    status: str
    verified: bool
    command_hash: str
    expected_tables: tuple[str, ...]
    source_state: dict[str, Any]
    owner_result: dict[str, Any]
    formal_probe: dict[str, Any] | None = None
    # Failed checks as {"check", "expected", "actual"}; empty when verified.
    mismatches: tuple[dict[str, Any], ...] = ()

    def to_payload(self) -> dict[str, Any]:
        payload = {
            "schema_version": self.schema_version,
            "status": self.status,
            "verified": self.verified,
            "command_hash": self.command_hash,
            "expected_tables": list(self.expected_tables),
            "source_state": self.source_state,
            "owner_result": self.owner_result,
            "formal_probe": self.formal_probe,
        }
        if self.mismatches:
            payload["mismatches"] = list(self.mismatches)
        return payload


def _hash(value: Any) -> str:
    return hashlib.sha256(stable_json(value).encode("utf-8")).hexdigest()


def _retired_keys(value: Any, *, path: str = "$") -> list[str]:
    hits: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            if key_text in RETIRED_MODEL_COMMAND_KEYS:
                hits.append(f"{path}.{key_text}")
            hits.extend(_retired_keys(item, path=f"{path}.{key_text}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            hits.extend(_retired_keys(item, path=f"{path}[{index}]"))
    return hits


def _risk(
    *,
    code: str,
    field: str | None,
    detail: str,
    source_refs: list[str],
    observed_value: Any = None,
) -> dict[str, Any]:
    definition = REVIEW_RISK_DEFINITIONS[code]
    return {
        "code": code,
        "field": field,
        "source_refs": source_refs,
        "observed_value": observed_value,
        "formal_context_summary": detail,
        "message_zh": definition["title_zh"],
        "human_action_zh": definition["human_action_zh"],
    }


def _owner_error_risk(
    detail: Any,
    *,
    source_refs: list[str],
    allowed_codes: tuple[str, ...] | None = None,
    error_field: str | None = None,
    error_code: str | None = None,
    observed_value: Any = None,
    risk_code: str | None = None,
) -> dict[str, Any] | None:
    """写入程序拒绝的原因 → 审核风险：只认写入程序自己声明的 ``risk_code``（及 ``error_field``）。

    没声明原因的拒绝不按错误文字猜，交给调用方（内核转人工规则或技术隔离）。
    """
    detail_text = str(detail or "")
    typed_code = risk_code or (
        detail.risk_code
        if isinstance(detail, TradeMasterDataError)
        else None
    )
    shape_error = installed_agent_host().contracts.owner_shape_errors.get(error_code)
    if shape_error is not None:
        typed_code, error_field, _ = shape_error
    if typed_code == "reference_ambiguous":
        typed_code = "formal_relation_ambiguous"
    if (
        typed_code is None
        or typed_code not in REVIEW_RISK_DEFINITIONS
        or (allowed_codes is not None and typed_code not in allowed_codes)
    ):
        return None
    return _risk(
        code=typed_code,
        field=error_field or getattr(detail, "field", None),
        detail=detail_text,
        source_refs=source_refs,
        observed_value=observed_value,
    )


KERNEL_REVIEW_ERROR_PREFIXES = ("document_kernel_invariant:", "review_required:")


def _kernel_review_risk(
    error: Any,
    *,
    source_refs: list[str],
    allowed_codes: tuple[str, ...],
    payload: Any = None,
    record_type: str | None = None,
) -> dict[str, Any] | None:
    """单据内核拦下的写入（不变量阻断或转人工）是业务事实冲突，进复核台，不是技术故障。

    内核按单据明细行判定，复核问题落在命令的明细字段上（``entries``/``items``）。
    """

    text = str(error or "")
    prefix = next((item for item in KERNEL_REVIEW_ERROR_PREFIXES if text.startswith(item)), None)
    if prefix is None:
        return None
    codes = [code for code in text[len(prefix):].split(";") if code]
    if any(code.startswith("duplicate_") for code in codes):
        preferred = "duplicate_identity_conflict"
    elif any(code == "manual_correction_conflict" for code in codes):
        preferred = "formal_state_conflict"
    else:
        preferred = "owner_lifecycle_conflict"
    code = next(
        (
            item
            for item in (preferred, "owner_lifecycle_conflict", "formal_state_conflict")
            if item in allowed_codes and item in REVIEW_RISK_DEFINITIONS
        ),
        None,
    )
    if code is None:
        return None
    # A warehouse-event payload carries both the facts
    # collection ``items`` and its Owner-envelope mirror ``entries``; picking
    # the envelope name first made the whole semantic window fail
    # ``review_risk_field_not_owner_answerable``. The risk field must stay on
    # the record's registered facts collection; unregistered record types
    # keep the historical payload-shape fallback.
    spec = get_runtime_record_spec(str(record_type or "")) if record_type else None
    facts_root = (spec.facts_schema.get("properties") or {}) if spec is not None else None
    field = next(
        (
            key
            for key in ("entries", "items")
            if isinstance(payload, dict)
            and isinstance(payload.get(key), list)
            and (facts_root is None or key in facts_root)
        ),
        None,
    )
    return _risk(code=code, field=field, detail=text, source_refs=source_refs)


def _owner_answerable_risks(
    *,
    candidate: CompiledCandidateV1,
    command: OwnerCommandV1,
    risks: tuple[dict[str, Any], ...],
) -> tuple[dict[str, Any], ...]:
    """Every Owner preview risk lands on a field the Owner can formally answer.

    Host relation projection and
    Owner error mapping produced ``linked_formal_record`` / missing fields that
    the record type cannot answer, so the whole window was quarantined and the
    shipment never recorded. Such a risk moves to the record's registered facts
    collection (same rule as ``_kernel_review_risk``) or ``notes``; the
    original field stays on the risk as ``original_field`` for audit and for the
    SDK window to tell a model-written field (coached) from a host one.
    """

    payload = command.get("payload")

    def answerable(field: Any) -> bool:
        return is_owner_answerable_review_field(
            record_type=candidate.record_type,
            owner_payload=payload,
            field_path=field,
            agent_name=candidate.agent_name,
        )

    # 上面几个栏名都没有的种类，挂到它自己登记的头一栏，新加种类不用再回来补名单。为什么：“不是单据”这一类只有
    # 理由栏，看不清、认不出的照片模型照说明转人工，却因挂不上栏整条成了“读坏了”，人看不到问话（#4795、#3787）。
    spec = get_runtime_record_spec(candidate.record_type, agent_name=candidate.agent_name)
    own_fields = list((spec.facts_schema.get("properties") or {}) if spec is not None else {})
    output: list[dict[str, Any]] = []
    for risk in risks:
        # A proposal missing its own required source facts is the model's
        # contract defect, isolated technically; it never becomes a question.
        if answerable(risk.get("field")) or risk.get("code") == "source_required_field_missing":
            output.append(risk)
            continue
        fallback = next(
            (
                key
                for key in ("entries", "items", "notes", "lines", "tracking_no")
                if (key in ("notes", "tracking_no") or isinstance((payload or {}).get(key), list))
                and answerable(key)
            ),
            None,
        ) or next(filter(answerable, own_fields), None)
        if fallback is None:
            output.append(risk)
            continue
        output.append(
            {
                **risk,
                "field": fallback,
                "original_field": str(risk.get("field") or "").strip() or "<missing>",
            }
        )
    return tuple(output)


def _owner_error_risks(
    detail: Any,
    *,
    source_refs: list[str],
    allowed_codes: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    if (
        isinstance(detail, TradeMasterDataError)
        and detail.typed_risks
    ):
        output: list[dict[str, Any]] = []
        seen: set[tuple[str, str | None, str]] = set()
        for code, field, risk_detail in detail.typed_risks:
            key = (code, field, risk_detail)
            if key in seen:
                continue
            if (
                code not in REVIEW_RISK_DEFINITIONS
                or (
                    allowed_codes is not None
                    and code not in allowed_codes
                )
            ):
                return []
            seen.add(key)
            output.append(
                _risk(
                    code=code,
                    field=field,
                    detail=risk_detail,
                    source_refs=source_refs,
                )
            )
        return output
    mapped = _owner_error_risk(
        detail,
        source_refs=source_refs,
        allowed_codes=allowed_codes,
    )
    return [mapped] if mapped is not None else []


def _overridden(command: dict[str, Any], *kinds: str) -> bool:
    evidence = command.get("evidence")
    return isinstance(evidence, dict) and any(isinstance(evidence.get(kind), dict) for kind in kinds)


def _by_duty_desk(command: dict[str, Any], basis: str = "") -> bool:
    """值班台续办、又没让它自己定价的（``desk_settles_price``）；``basis`` 是凭什么：source-evidence: 它自己核的，owner-words: 老板的原话。"""
    actor = str(((command.get("evidence") or {}).get("human_override") or {}).get("actor") or "")
    return actor.startswith(f"ai-duty-desk:{basis}") and not attention_policy().desk_settles_price


def _human_confirmed(command: dict[str, Any]) -> bool:
    """命令带人工确认（复核回答覆盖或来源更正）。没让值班台定价的公司，它自己核的不算，凭老板原话办的算：要人看过、要人答的几道（没写单价、先给我看、
    以前已付、个人代付），它补完别的照样停给老板。为什么：客户认不出的单它补上客户，没写的价没人看过就记了（#4945）。"""

    return not _by_duty_desk(command, "source-evidence:") and _overridden(command, "human_override", "source_correction")


async def _saw_price(candidate: CompiledCandidateV1, command: dict[str, Any], unpriced: list[str]) -> bool:
    """老板答的那张卡上，有没有摆过账上现在这个价；工作台自己录的没有卡，照旧。值班台凭老板的话办到这里还空着价，就是老板没说价，照样停。
    为什么：12-23 起只看“有没有人答过”，老板只答了是哪家客户，没写的价没给他看就记了（#4795）。"""
    from .business_agent_decision_v2_service import decision_row_payload
    answered = (command["evidence"].get("human_override") or {}).get("original_command_hash")
    cards = await list_decisions(source_key=candidate.source_key, observed_facts_hash=answered, newest_first=True, limit=1) if answered else []
    shown = stable_json([decision_row_payload(card).get("business_risks") for card in cards])
    return not _by_duty_desk(command) and (not answered or all(stable_json(text)[1:-1] in shown for text in unpriced))


def _warehouse_event_types(_owner_policy: Any) -> frozenset[str]:
    return warehouse_event_record_types()


def _processing_chain_record_types(owner_policy: Any) -> frozenset[str]:
    if not owner_policy.provided("processing_chain_record_types"):
        return frozenset()
    return frozenset(owner_policy.processing_chain_record_types or ())


def _verified_answer_owner_confirmation(command: dict[str, Any]) -> dict[str, Any] | None:
    """Forward existing verified answer masks, never a generic human flag."""
    if not _human_confirmed(command):
        return None
    evidence = command.get("evidence") or {}
    resolution = evidence.get("answered_review_resolution") or {}
    if resolution.get("authority") != "verified_queued_human_answer" or not isinstance(resolution.get("field_updates"), dict):
        return None
    override = evidence.get("human_override") or evidence.get("source_correction") or {}
    original_hash = override.get("original_command_hash")
    if not isinstance(original_hash, str) or len(original_hash) != 64:
        return None
    return {
        "authority": resolution["authority"],
        "original_command_hash": original_hash,
        "source_refs": list(evidence.get("source_refs") or []),
        "field_updates": deepcopy(resolution["field_updates"]),
    }


async def _fresh_human_confirmation(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    command: dict[str, Any],
    confirmed: bool,
) -> bool:
    """只有本次新的人工答复才算人工确认的更正。

    同一命令已作为决策执行过（重放、恢复已消费的决策）时不算：旧命令里的人工覆盖
    标记不能越过后来的人工更正，由单据内核按人工值版本规则判过期或转人工。
    """

    command_hash = str(command.get("command_hash") or "")
    if not confirmed or not command_hash:
        return False
    prior = await _prior_consumed_decision(db, candidate=candidate, command_hash=command_hash)
    return prior is None


async def _wechat_message(
    db: AsyncSession,
    command: dict[str, Any],
) -> SourceMessage:
    ids = command.get("source_message_ids") or []
    if not ids:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_source_message_missing"
        )
    message = await load_source_message(db, int(ids[0]))
    if message is None:
        raise BusinessAgentOwnerTechnicalError(
            f"owner_command_source_message_not_found:{ids[0]}"
        )
    return message


def _mail_store() -> Any:
    """邮件口：来源接入依赖本模块，不能反过来直接引用，经来源接入登记的组合能力取（和消息口同一种借法）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.source_ingress.composition", "mail_store")


async def _mail_message(
    db: AsyncSession,
    command: dict[str, Any],
) -> Any:
    ids = command.get("source_message_ids") or []
    if not ids:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_mail_message_missing"
        )
    message = await _mail_store().get_mail(int(ids[0]))
    if message is None:
        raise BusinessAgentOwnerTechnicalError(
            f"owner_command_mail_message_not_found:{ids[0]}"
        )
    return message


async def _normalize_owner_command(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
) -> OwnerCommandV1:
    policy = compiler_policy().owner
    retired = _retired_keys(candidate.command)
    if retired:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_contains_retired_fields:"
            + ",".join(retired)
        )
    try:
        command = OwnerCommandV1.from_mapping(
            candidate.command,
            agent_name=candidate.agent_name,
        )
    except OwnerCommandValidationError as exc:
        raise BusinessAgentOwnerTechnicalError(str(exc)) from exc
    if command.get("schema_version") != OWNER_COMMAND_VERSION:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_schema_version_mismatch"
        )
    if command.get("record_type") != candidate.record_type:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_record_type_mismatch"
        )
    if command.get("runtime_fingerprint") != runtime_fingerprint():
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_runtime_fingerprint_mismatch"
        )
    retired = _retired_keys(command)
    if retired:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_contains_retired_fields:"
            + ",".join(retired)
        )
    spec = get_runtime_record_spec(
        candidate.record_type,
        agent_name=candidate.agent_name,
    )
    if spec is None:
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_runtime_record_missing"
        )
    if spec.effect == "write":
        registered = get_business_write_owner(
            spec.owner_record_type or ""
        )
        if registered is None or registered.canonical_writer != spec.owner:
            raise BusinessAgentOwnerTechnicalError(
                "owner_command_single_writer_mismatch"
            )
    payload = command.get("payload")
    if not isinstance(payload, dict):
        raise BusinessAgentOwnerTechnicalError(
            "owner_command_payload_shape_invalid"
        )
    command["evidence"].pop("reused_owner_confirmation", None)
    normalization_risks: list[dict[str, Any]] = []
    if candidate.record_type == "growth_daily_log":
        stage_conflicts = policy.find_growth_stage_conflicts(
            payload.get("entries")
        )
        if stage_conflicts:
            risk = _risk(
                code="owner_lifecycle_conflict",
                field="entries",
                detail=stage_conflicts[0],
                source_refs=list(candidate.source_refs),
            )
            # 结构化事实（哪一炉、哪两道工序）随 risk 带出，供人话句子填参数。
            duplicate_conflicts = policy.growth_stage_duplicate_conflicts(
                payload.get("entries")
            )
            if duplicate_conflicts:
                risk["observed_value"] = {
                    "same_furnace_stage_conflict": duplicate_conflicts,
                }
            normalization_risks.append(risk)
    if (
        candidate.record_type == "processing_tasks"
        and not candidate.business_risks
    ):
        await policy.normalize_low_risk_processing_tasks(
            db,
            command=command,
        )
    if (
        (spec.owner_master_data is not None or candidate.agent_name == "trade-ledger-agent")
        and spec.owner_record_type is not None
        and (not candidate.business_risks or (
            candidate.record_type == "sales_batch"
            and all(risk.get("field") == "customer_name" for risk in candidate.business_risks)
            and payload.get("entries")
            and all(entry.get("order_kind") in {"rough_crystal_sales", "finished_sales"}
                    for entry in payload["entries"])
        ))
        and not (
            candidate.record_type == "procurement_payment_evidence"
            and candidate.effect == "context"
            and payload.get("business_classification") == "expense"
        )
    ):
        message = await _wechat_message(db, command)
        source_scope = str(message.group_name or "")
        if candidate.record_type != "procurement_payment_evidence" or not _human_confirmed(command):
            try:
                draft_payload = deepcopy(payload)
                if candidate.record_type == "sales_batch":
                    # Independent product facts survive an unresolved customer;
                    # the same Owner still blocks every business write.
                    command["payload"] = draft_payload
                command["payload"] = await (
                    spec.owner_master_data(db, payload=draft_payload, source_scope=source_scope)
                    if spec.owner_master_data is not None
                    else policy.structure_trade_record_payload(
                        db,
                        record_type=candidate.record_type,
                        payload=draft_payload,
                        source_scope=source_scope,
                        semantic_observations=True,
                    )
                )
            except TradeMasterDataError as exc:
                risks = _owner_error_risks(
                    exc,
                    source_refs=list(candidate.source_refs),
                    allowed_codes=spec.review_risks,
                )
                if not risks:
                    raise BusinessAgentOwnerTechnicalError(str(exc)) from exc
                normalization_risks.extend(risks)
        if candidate.record_type == "material_inventory_event":
            normalization_risks.extend(
                await policy.normalize_material_command(
                    db,
                    command=command,
                    source_refs=list(candidate.source_refs),
                    source_scope=source_scope,
                )
            )
        if candidate.record_type in _warehouse_event_types(policy):
            normalization_risks.extend(
                await policy.normalize_warehouse_event_command(
                    db,
                    command=command,
                    record_type=candidate.record_type,
                    source_refs=list(candidate.source_refs),
                )
            )
    if policy.provided("normalize_owner_command_write_time"):
        try:
            await policy.normalize_owner_command_write_time(db, command=command)
        except policy.MaterialInventoryEventError as exc:
            if candidate.record_type != "material_inventory_event" or exc.risk_code != "formal_relation_ambiguous":
                raise
            normalization_risks.append(_risk(code=exc.risk_code, field="source_record_key", detail=str(exc),
                                             source_refs=list(candidate.source_refs)))
    # 只做核对的记录经人工答复时，答复针对的就是已核对过的上下文：仅在原上下文已完整保留时沿用，
    # 否则（如改了日期/附件或旧命令缺快照）仍重读核对（#2008）。
    if (
        spec.effect == "context"
        and spec.owner_case_context_reader is not None
        and not (_human_confirmed(command) and isinstance(payload.get("owner_context"), dict)
                 and not payload["owner_context"].get("recheck"))  # 没核成的（如没认出是哪一家），答了再核一遍
    ):
        from .original_source_read import statement_choice, statement_originals, statement_parts

        recheck = _overridden(command, "human_override", "agent_correction", "source_correction")
        if recheck:
            from backend.modules.platform.operations.public import ErpClient, LedgerUnavailable

            # 选页与整件选择只在这里投影为部件。即使只改了别的来源，也须按现有身份重取。
            choices = payload.get(statement_choice(spec.facts_schema["properties"]))
            selected = None if choices is None else {s["part_ref"] if isinstance(s, dict) else s for s in choices}
            source_files = []
            if selected is None or selected:
                try:
                    erp = ErpClient.from_settings()
                    try:
                        source_files = [{**f, "content": raw} async for f, raw in statement_originals(erp, command, selected=selected)]
                    finally:
                        await erp.close()
                except LedgerUnavailable:
                    pass  # 下游按未取得的所选部件留待核
        else:
            source_files = [file for _, _, file in statement_parts(command)]
        catalog = command.get("evidence", {}).get("source_catalog") or {}
        context = await spec.owner_case_context_reader(db, payload=payload, source_files=source_files,
                                                       source_catalog=catalog, recheck=recheck)
        payload["owner_context"] = context
        normalization_risks.extend(_risk(code=risk["code"], field=risk.get("field"),
            detail=risk["detail"], source_refs=list(candidate.source_refs),
            observed_value=risk.get("observed_value")) for risk in context.get("risks", []))
    if (spec.owner_answer_basis_required is not None and spec.owner_case_context_reader is not None
            and not any(command.get("evidence", {}).get(key)
                        for key in ("human_override", "agent_correction", "source_correction"))):
        context = await spec.owner_case_context_reader(db, payload=payload)
        basis = context.get("review_basis") if isinstance(context, dict) else None
        if basis is not None:
            command["formal_context"] = [
                *[row for row in command.get("formal_context", []) if "owner_review_basis" not in row],
                {"owner_review_basis": basis},
            ]
            payload["formal_context"] = deepcopy(command["formal_context"])
    command_hash = _hash(command)
    command["command_hash"] = command_hash
    if normalization_risks:
        command["_normalization_risks"] = normalization_risks
    try:
        return OwnerCommandV1.from_mapping(
            command,
            agent_name=candidate.agent_name,
        )
    except OwnerCommandValidationError as exc:
        raise BusinessAgentOwnerTechnicalError(str(exc)) from exc


def _result_error(result: dict[str, Any]) -> str | None:
    value = result.get("error")
    return str(value) if value not in (None, "") else None


def _raise_migrated_permission_denial(result: dict[str, Any], error: str) -> None:
    code = result.get("error_code")
    if code == "migrated_document_permission_denied":
        raise DocumentKernelError(code, error.removeprefix(f"{code}:"), risk_code=result.get("risk_code"))


EXPLICIT_DUPLICATE_STATUSES = {
    "already_fulfilled",
    "duplicate",
    "exact_duplicate_linked_context",
}
EXPLICIT_DUPLICATE_REASONS = {"payment_duplicate"}


def _result_is_duplicate(
    record_type: str,
    result: dict[str, Any],
) -> bool:
    if (
        result.get("duplicate")
        or result.get("deduplicated")
        or result.get("duplicate_skips")
    ):
        return True
    import_result = result.get("import_result")
    if isinstance(import_result, dict) and import_result.get(
        "duplicate_skips"
    ):
        return True
    status = str(result.get("status") or "").strip()
    reason = str(
        result.get("skip_reason") or result.get("reason") or ""
    ).strip()
    if status in EXPLICIT_DUPLICATE_STATUSES:
        return True
    if reason in EXPLICIT_DUPLICATE_REASONS:
        return True
    if str(result.get("decision") or "").strip() == "same_source":
        return True
    # 库存写口回“新记 0、没变 N、什么都没发”就是账上已有。为什么不分类型：退货入库不写 duplicate，记过的一直被当成“还能写”。
    stock = result.get("inventory_stock") or {}
    return bool(not result.get("created") and stock.get("unchanged", 0) > 0
                and (record_type == "material_inventory_event" or not stock.get("requests")))


def _result_has_effect(
    result: dict[str, Any],
    *,
    record_type: str = "",
) -> bool:
    import_result = result.get("import_result")
    if isinstance(import_result, dict) and _result_has_effect(
        import_result,
        record_type=record_type,
    ):
        return True
    for key in (
        "created",
        "inserted",
        "updated",
        "linked",
        "source_cleanup",
        "stale_deleted",
    ):
        value = result.get(key)
        if isinstance(value, bool):
            if value:
                return True
            continue
        try:
            if int(value or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    if _result_is_duplicate(record_type, result):
        return False
    return result.get("applied") is True


def _result_blocking_detail(result: dict[str, Any]) -> str | None:
    if _result_has_effect(result):
        return None
    for key in ("skip_reason", "reason", "status"):
        value = str(result.get(key) or "").strip()
        if value:
            return value
    # Row-level Owner rejections (e.g. a sales return whose weight disagrees
    # with the prior sale, or a crystal already returned) are business
    # reasons. Dropping them turns a business rejection into a technical
    # ``owner_preview_no_effect`` failure instead of a Review.  Rows the Owner
    # skipped with a stated reason are the same kind of business result
    # even when every row was skipped.
    reasons = [
        str(row.get("reason") if isinstance(row, dict) else row or "").strip()
        for row in _owner_row_outcomes(result)
    ]
    if any(reasons):
        return ";".join(dict.fromkeys(reason for reason in reasons if reason))
    if int(result.get("skipped") or 0) > 0:
        return "owner_rows_skipped_without_reason"
    return "owner_preview_no_effect"


def _owner_row_outcomes(result: dict[str, Any]) -> list[Any]:
    """写入程序逐行没写的原样明细：拒绝的（``errors``）和带原因跳过的（``skipped_details``/``skipped_entries``）。"""

    return [row for key in ("errors", "skipped_details", "skipped_entries") for row in result.get(key) or []]


def _result_blocking_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    """写入程序逐行拒绝或跳过的原样明细（哪一项、单据值、正式记录值、原单），进审核风险。"""

    if _result_has_effect(result):
        return []
    return [deepcopy(row) for row in _owner_row_outcomes(result) if isinstance(row, dict)]


# 走贸易台账写入分派、写入入口接受 ``confirmed_correction`` 的类型（批次 2B 切内核）。


# 同一次读出来的几笔、正在办的那一笔、这一轮刚写成的（{来源键: 回执}）。写入口只拿到自己那一笔，“账上记过没有”要几笔一起对（#4985）。
READ_TOGETHER: ContextVar[tuple[CompiledCandidateV1, ...]] = ContextVar("read_together", default=())
_BOOKING: ContextVar[tuple[Any, CompiledCandidateV1, dict[str, Any]] | None] = ContextVar("booking", default=None)
_REVIEWED: ContextVar[set[tuple[str, str]] | None] = ContextVar("reviewed_documents", default=None)
_JUST_BOOKED: ContextVar[dict[str, Any]] = ContextVar("just_booked", default={})


def _originals(command, lines, index, doctype):
    """一条读数能拆成几张，原单只随它指到的明细走。整条只成一张时也接旧的无行号引用。"""
    from .business_agent_registry import MATERIALIZED_FIELD_SEGMENT_RE

    found = {}
    for entry in command.get("formal_context") or ():
        refs = entry.get("formal_refs") or {}
        paths = refs.items() if isinstance(refs, dict) else (("", value) for value in refs)
        for path, ref in paths:
            if not ref.startswith(doctype + ":"):
                continue
            head = MATERIALIZED_FIELD_SEGMENT_RE.fullmatch(path.partition(".")[0])
            at = head["index"] if head and head["name"] in ("entries", "lines") else None
            matches = [0] if len(lines) == 1 else [i for i, line in enumerate(lines) if at is not None and int(at) in line.get("at", ())]
            if len(matches) != 1 or ref in found and found[ref] != matches[0]:
                raise LedgerQuestion({"kind": "changed", "names": [], "other": False, "numbered": False,
                    "fact": "这次报了几张单，分不清提到的原单是哪几行的。", "then": "请核对原件，按各行指明原单再办。"}, rows=lines)
            found[ref] = matches[0]
    return sorted(ref for ref, owner in found.items() if owner == index)


def _payment_row(row, command):
    from .source_time_policy import payment_facts

    details = payment_facts(command["payload"], (command.get("evidence") or {}).get("deterministic_normalizations") or ())
    return {**row, **details}


def _payment_slots(batch, key, command, previous, booked, lines):
    """旧卡编号仍指向原问题。改答后用原编译的业务事实重认各笔，不能按 #2 这样的次序分配回执（#5281）。"""
    from .business_agent_typed_command_compiler import _identity_payload

    group = {k: command if k == key else item for k, item in batch if item.get("record_type") == command["record_type"]
             and set(item["source_refs"]) == set(command["source_refs"])}
    if len(group) < 2 or key not in group:
        return
    spec = get_runtime_record_spec(command["record_type"])
    if not spec or "paid_earlier" not in spec.facts_schema.get("properties", {}):
        return

    def facts(item):
        identity = _identity_payload(spec, facts=item["payload"], source_refs=tuple(item["source_refs"]), canonical_numbers=True)
        identity["formal_refs"] = _originals(item, [{}], 0, "Payment Entry")
        return _payment_row(identity, item)

    def unclear():
        raise LedgerQuestion({"kind": "changed", "names": [], "other": False, "numbered": False,
            "fact": "同一来源有几笔收付款，分不清各自的原单和回执。", "then": "请核对每笔的原单、款日或流水号再办。"}, rows=lines)

    # 只有业务事实本来就唯一的键能直接用刚办好的回执。老的序号键须回到已核实的原命令。
    repeated = {k.partition("#")[0] for k in group if "#" in k}
    receipts = {}
    for k, decision in previous:
        receipt = decision.get("readback") or {}
        if k not in group or not receipt.get("verified") or not (name := (receipt.get("owner_result") or {}).get("payment_ref")):
            continue
        original = decision.get("owner_command")
        if not original:
            unclear()
        booked.pop(k, None)
        receipts[name] = facts(original)
        # 旧卡的同批快照在答复之前。另一张卡已核准办结的补充事实也要带回，不能只刷新眼前一笔。
        if k != key and _human_confirmed(original) and original.get("source_key") == k:
            group[k] = original
    identities = {k: facts(item) for k, item in group.items()}
    if list(identities.values()).count(identities[key]) != 1:
        unclear()
    for k in group:
        if k.partition("#")[0] in repeated:
            booked.pop(k, None)
    for name, was in receipts.items():
        matches = [slot for slot, now in identities.items() if now == was]
        if len(matches) != 1 or booked.get(matches[0], name) != name:
            unclear()
        booked[matches[0]] = name
    batch[:] = [(k, group.get(k, item)) for k, item in batch]


async def read_together(message: Any, *, record_type: str, doctype: str = "", own: dict[str, Any] | list[dict[str, Any]], shape: Any, index: int = 0, beside: str = "", asker: str = "", **content: Any) -> dict[str, Any]:
    """问账本“这笔记过没有”（扩展包 ``same_one``）时要带的：``rows`` 同一次读出来的同类几笔、``index`` 是哪一笔；``distinct_from`` 有人答过不是哪几张
    （答的时候数不一样的不算，``content``）；``redo`` 有人叫它重记；``correct`` 人要更正的那张。``own`` 是这一笔，别的几笔用 ``shape`` 从读数里取，回 None 的不算；一条读数里报了几家采购的，``own`` 和 ``shape`` 都给一串，``index`` 是正在记的第几家。``beside`` 一起摆的另一种：钱有单独一条收款的、有写在货单上当场收的。两张货单各收各的，都记；一条收款、一张当场收钱的单，多半是拍了单子又跟一句“收现金 200”，标出来由账本去问（#5072）。
    ``asker`` 是谁读出来的那种单子（群里报的发货是一整批的那种），人答过的话记在它名下。"""
    from erpnext_apps.bizhub_erp.bizhub_erp.same_one import resolved_answers
    from .answered_review_execution_service import distinct_answers
    from .business_agent_decision_v2_service import decision_row_payload
    from .source_cluster_store import source_history

    booking = _BOOKING.get()
    lines = [own] if isinstance(own, dict) else list(own)
    current = lines[index] = dict(lines[index])
    # 行定位只在一张读数实际拆成多组时才要带给答复。一组多行也仍是一张（#5281）。
    if len(lines) == 1:
        current.pop("at", None)
    if booking:
        current["source_key"] = booking[1].source_key
    if doctype and booking:
        if doctype == "Payment Entry":
            from .trade_ledger_apply_shared import resolve_message_business_date
            current = lines[index] = _payment_row(current, booking[2])
            if message_day := resolve_message_business_date(message):
                current["message_date"] = message_day.isoformat()
        if refs := _originals(booking[2], lines, index, doctype):
            current["formal_refs"] = refs

    def applies(answer):
        if answer.get("doctype") and "distinct_from" in answer:
            return False  # 旧卡冲突号曾直接当排除号保存，无法证明当时允许另记，重新核（#5281）。
        if not all(answer.get(key) in (None, value) for key, value in content.items()):
            return False
        # 同源、同金额或同货量不是同一问。答复要能还原到原来的那笔和候选，不能拿甲的“另一笔”排掉乙的原单。
        if asked := answer.get("rows"):
            return len(asked) == 1 and all(asked[0].get(k) == current.get(k) for k in (
                "source_key", "at", "party", "day", "number", "waybill", "shipment_markers", "against", "amount", "goods", "formal_refs", "paid_earlier", "original", "payment_date"))
        return not (doctype and booking and any(answer.get(k) for k in ("same_as", "recorded", "candidate_ids", "distinct_from", "voided")))

    # 同一来源同一行按新到旧认每个候选。重问后改答“另一张”，不能还要求命中那张；反过来也一样（#5281）。
    answers = await distinct_answers(asker or record_type, int(message.id))
    same, denied = resolved_answers(answer for answer in answers if not answer.get("evidence_only") and applies(answer))
    if booking and doctype and any(answer.get("evidence_only") for answer in answers):
        identity = evidence_identity(booking[1].record_type, booking[2])
        _, excluded = resolved_answers(answer for answer in answers if answer.get("evidence_only") and answer.get("goods") == identity)
        denied.update(ref.partition(":")[2] for ref in excluded if ref.startswith(doctype + ":"))
    same_as = same.get("same_as", "")
    if booking is None:
        return {"rows": [{**line, "messages": [str(message.id)]} for line in lines], "index": index, "distinct_from": sorted(denied), "same_as": same_as, "redo": False, "correct": None}
    db, candidate, command = booking
    own = lines
    # 同批快照、旧回执和答复必须认同一组类型名。原来的来源键照用，不能按序号重配。
    kinds = record_names(record_type)
    adjacent = record_names(beside) if beside else []
    batch = [(candidate.source_key if item.candidate_ref == candidate.candidate_ref else item.source_key, item.command) for item in READ_TOGETHER.get()
             if item.effect == "write" and (item.record_type in adjacent or item.record_type in kinds and {*item.source_refs} & {*candidate.source_refs})]
    for _member, cluster in [] if candidate.source_key in dict(batch) else await source_history(
            source_refs=[f"wechat:{message.id}"], blobs=("result_json",)):  # 人在卡上点的只有这一笔：同批的几笔从读完存下的那份里取
        batch = [(item["source_key"], item["command"]) for item in json.loads(cluster.result_json or "{}").get("compiled") or ()
                 if item["record_type"] in (*kinds, *adjacent) and item["effect"] == "write"]
        if candidate.source_key in dict(batch):
            break
    booked, earlier = {}, await list_decisions(source_keys={candidate.source_key, *dict(batch)}, record_types=[*kinds, *adjacent], state="consumed")
    previous = [(row.source_key, decision_row_payload(row)) for row in earlier]
    for key, written in [*((k, (decision.get("readback") or {}).get("owner_result") or {}) for k, decision in previous), *_JUST_BOOKED.get().items()]:
        booked[key] = written.get("payment_ref") or written.get("cash_ref" if beside else "erp_docname") or written.get("document_id") or booked.get(key)  # 订单早先回的是 document_id
    if doctype == "Payment Entry" and not current.get("number") and candidate.source_key in dict(batch):
        _payment_slots(batch, candidate.source_key, command, previous, booked, lines)
    rows, mine = [], {*map(str, command["source_message_ids"])}
    for key, said in batch if candidate.source_key in dict(batch) else [(candidate.source_key, command)]:
        other = bool(beside) and ("lines" in said["payload"]) != ("lines" in command["payload"])
        if (other or mine & {*map(str, said["source_message_ids"])}) and (line := own if key == candidate.source_key else shape(said["payload"])) is not None:
            line = await line if isawaitable(line) else line
            lines = [line] if isinstance(line, dict) else line
            if doctype == "Payment Entry" and key != candidate.source_key and not other:
                lines = [_payment_row(line, said) for line in lines]
            if key == candidate.source_key:
                at = len(rows) + index
            elif not other and beside and booked.get(key) and "lines" in command["payload"]:
                denied.add(booked[key])
            rows += [{"doc": booked.get(key) if len(lines) == 1 else None, "beside": other, **line, "messages": [*map(str, said["source_message_ids"])]} for line in lines]
    clicked = await _fresh_human_confirmation(db, candidate=candidate, command=command, confirmed=_overridden(command, "human_override", "source_correction"))
    try:
        hinted = (json.loads(message.parsed_data_json or "{}").get("reprocess_audit") or {}).get("owner_hint")
    except (AttributeError, ValueError):
        hinted = None
    # 已确认是另一笔、或这张原件按行拆了几笔，不把整条消息认作一张改单。
    if (reviewed := _REVIEWED.get()) and (denied or len(own) > 1):
        reviewed.difference_update({pair for pair in reviewed if (not doctype or pair[0] == doctype)
                                    and (pair[1] in denied or len(own) > 1)})
    return {"rows": rows, "index": at, "distinct_from": sorted(denied), "same_as": same_as, "fills": same.get("fills"), "redo": bool(clicked or hinted),
            "correct": await _corrected_ledger_document(db, candidate=candidate, command=command, exclude=denied) if clicked and len(own) == 1 else None}


async def paid_in_batch() -> bool:
    """正在记的这张货单，一起读的另有一条收款写明付的就是它。那条等货单写好才记，发货时账上还看不到：不先知道，现结客户会自动记一笔现金，随后那条就重了（#5142）。
    整批写的认手上这批，人在卡上点的认读完存着的那批；那条收款自己要停下问的也算，宁可先欠着，不多记一笔。"""
    from .source_cluster_store import source_history

    if (booking := _BOOKING.get()) is None:
        return False
    refs = booking[1].source_refs
    read = [(item.record_type, item.command) for item in READ_TOGETHER.get()] + [
        (item["record_type"], item["command"]) for _member, cluster in await source_history(source_refs=refs, blobs=("result_json",))
        for item in json.loads(cluster.result_json or "{}").get("compiled") or ()]
    return any(kind == "sales_payment" and f"wechat:{str(command['payload'].get('original') or '').strip().removeprefix('wechat:')}" in refs for kind, command in read)


async def read_in_one_batch(message: Any, source_ref: str, record_type: str) -> str:
    """``source_ref`` 和这条消息是同一批读的，回同批别种单记账用的消息号（几个用逗号隔开）；不是同一批回空。人在卡上点一笔、读单整批写，都从账本存着的批次认。
    为什么不只用 ``source_ref``：装箱单占两条消息、头一条上还写着这笔钱，头一条就归了这笔钱，货单记在它独占的那条上，照头一条找不到（#5142）。"""
    from .source_cluster_store import source_history

    batches: dict[str, dict[int, Any]] = {f"wechat:{message.id}": {}, source_ref: {}}
    for member, cluster in await source_history(source_refs=batches, blobs=("result_json",)):
        batches[member.source_ref][cluster.id] = cluster.result_json
    if not (both := set.intersection(*map(set, batches.values()))):
        return ""
    read = [(item.record_type, item.effect, item.source_refs, item.command) for item in READ_TOGETHER.get()] + [
        (item["record_type"], item["effect"], item["source_refs"], item["command"]) for key in both for item in json.loads(batches[source_ref][key] or "{}").get("compiled") or ()]
    return ",".join(sorted({source_ref.removeprefix("wechat:"), *(
        str(number) for kind, effect, refs, command in read if kind != record_type and effect == "write" and source_ref in refs for number in command["source_message_ids"][:1])}))


def _asks(writer):
    """账本停下来问的那一句（``LedgerQuestion``）接在写入口这一处，各写入程序不用各接一遍。"""
    @wraps(writer)
    async def ask(db, *, candidate, command):
        try:
            return await writer(db, candidate=candidate, command=command)
        except LedgerQuestion as exc:
            return {"type": candidate.record_type, "created": 0, "error": str(exc), "error_code": exc.code,
                    "risk_code": exc.risk_code, "observed_value": exc.observed_value}
    return ask


@ledger_read_round()
@_asks
async def _invoke_writer(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    command: dict[str, Any],
) -> dict[str, Any]:
    policy = compiler_policy().owner
    _BOOKING.set((db, candidate, command))
    record_type = candidate.record_type
    payload = deepcopy(command["payload"])
    if is_semantic_agent_of_kind(candidate.agent_name, "mail"):
        if record_type == "business_note":
            preview = await policy.preview_mail_business_note_source_link(
                db,
                candidate=candidate,
                command=command,
            )
            if preview is None:
                return {
                    "type": record_type,
                    "applied": False,
                    "error": "mail_business_note_formal_case_missing",
                }
            try:
                result = await policy.apply_sales_return_case_source_link(
                    db,
                    command=preview["command"],
                    command_hash=preview["command_hash"],
                )
            except policy.SalesReturnCaseError as exc:
                return {
                    "type": record_type,
                    "applied": False,
                    "error": str(exc),
                    "risk_code": exc.risk_code,
                }
            return {
                "type": record_type,
                "applied": result["status"] == "applied",
                "status": result["status"],
                "return_case_id": result["return_case_id"],
                "source_ref": result["source_ref"],
                "source_link_command_hash": result["command_hash"],
                "readback": result["readback"],
            }
        message = await _mail_message(db, command)
        return await policy.apply_mail_evidence_link(
            db,
            message=message,
            record_type=record_type,
            command=command,
            # 邮件证据已切单据内核：只有本次新的人工答复算人工确认的更正。
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    message = await _wechat_message(db, command)
    human_override, source_correction = _overridden(command, "human_override"), _overridden(command, "source_correction")
    fresh_confirmation = await _fresh_human_confirmation(
        db, candidate=candidate, command=command, confirmed=human_override or source_correction
    )
    if record_type in INVOICE_RECORDS and fresh_confirmation:
        amends = await _corrected_ledger_document(db, candidate=candidate, command=command)
        if amends:
            payload = {**payload, "amends_ledger_document": amends}
    if record_type == "return_dispatch":
        try:
            return await policy.apply_return_case_evidence(
                db,
                source_channel="wechat",
                source_id=str(message.id),
                source_item_key=str(
                    command.get("idempotency_key")
                    or command.get("observation_key")
                    or candidate.source_key
                ),
                source_event_at=message.wechat_timestamp,
                record_type=record_type,
                facts=payload,
                source_payload_extra={
                    "source_refs": list(candidate.source_refs),
                },
                confirmed_correction=fresh_confirmation,
            )
        except policy.SalesReturnCaseError as exc:
            return {
                "type": record_type,
                "created": 0,
                "error": str(exc),
                "risk_code": exc.risk_code,
            }
    if record_type == "material_inventory_event":
        return await _submit_material_move(db, policy, command, payload, message)
    if record_type == "growth_daily_log":
        previous = (
            message.parsed_type,
            message.parsed_data_json,
            message.parse_status,
        )
        # 写入中只是交给生长负责方的入参（它只收“写入中”的这一条），写完原样还原；
        # 一进一出落到消息口上本来就是原值，所以只改手上这条，不写消息口。
        message.parsed_type = record_type
        message.parsed_data_json = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        message.parse_status = "applying"
        try:
            return await policy.apply_growth_message_to_business_tables(
                message=message,
                db=db,
                source_prefix="growth_image_agent",
                allow_review_timeline_violations=(
                    human_override or source_correction
                ),
                confirmed_correction=fresh_confirmation,
                review_partition=review_partition_scope(record_type, command),
                answered_review_action=(command.get("evidence") or {}).get("answered_review_action"),
            )
        finally:
            message.parsed_type, message.parsed_data_json, message.parse_status = previous
    if record_type == "growth_crystal_prep":
        return await policy.apply_growth_crystal_prep_message_to_inventory(
            msg=message,
            parsed=payload,
            db=db,
            confirmed_correction=fresh_confirmation,
        )
    if candidate.owner_record_type in _processing_chain_record_types(policy):
        processing_source_kind = (
            "review"
            if policy.processing_correction_override(command)
            else "business_agent_semantic_v1"
        )
        if record_type == "processing_pickup":
            payload = {**payload, "confirmed_crystal_ids": policy.processing_pickup_confirmed_crystal_ids(command)}
        stock_source_scope = (command.get("evidence") or {}).get("processing_crystal_scope")
        scope_options = ({"stock_source_scope": stock_source_scope}
                         if record_type == "processing_slice_count" and stock_source_scope else {})
        # 加工各类已切单据内核：只有本次新的人工答复算人工确认的更正（重放/恢复不算）。
        return await policy.apply_processing_chain_result(
            semantic_observations=True,
            record_type=record_type,
            payload=payload,
            message=message,
            db=db,
            source_kind=processing_source_kind,
            confirmed_correction=await _processing_fresh_confirmation(
                db, candidate=candidate, command=command
            ),
            **scope_options,
        )
    if record_type in policy.TRADE_ADAPTER_RECORD_TYPES:
        return await policy.apply_trade_record(
            record_type=record_type,
            payload=payload,
            message=message,
            db=db,
            source_kind="business_agent_semantic_v1",
            confirmed_correction=fresh_confirmation,
            semantic_observations=True,
        )
    trade_source_kind = (
        "review"
        if (record_type == "coating_outbound_processing" and human_override)
        # 贵金属器具单据：人工复核/人工来源更正确认的写入（外发件不在库、回库配不上批次）照写。
        or (
            record_type in _warehouse_event_types(policy)
            and (human_override or source_correction)
        )
        else "business_agent_semantic_v1"
    )
    return await apply_trade_ledger_result(
        record_type=record_type,
        payload=payload,
        message=message,
        db=db,
        source_kind=trade_source_kind,
        **({"owner_semantic_version": command["owner_semantic_version"]}
               if "owner_semantic_version" in command else {}),
        semantic_observations=True,
        confirmed_correction=fresh_confirmation,
        human_confirmed=_human_confirmed(command),
        owner_confirmation=_verified_answer_owner_confirmation(command) if record_type in _warehouse_event_types(policy) else None,
    )


async def _processing_fresh_confirmation(
    db: AsyncSession, *, candidate: CompiledCandidateV1, command: dict[str, Any]
) -> bool:
    """加工类命令的人工确认（含智能体更正覆盖），同样只认本次新的人工答复。"""

    return await _fresh_human_confirmation(
        db,
        candidate=candidate,
        command=command,
        confirmed=compiler_policy().owner.processing_correction_override(command),
    )


@_asks
async def _simulate_writer(db, *, candidate, command):
    from backend.modules.platform.operations.public import document_changes

    reviewed = await _reviewed_documents(db, candidate, command) if _overridden(command, "human_override", "source_correction") else set()
    token = _REVIEWED.set(reviewed)
    try:
        with document_changes() as plans:
            result = await _preview_writer(db, candidate=candidate, command=command)
    finally:
        _REVIEWED.reset(token)
    if plans:
        result = {**result, "document_changes": plans}
    if reviewed:
        result = {**result, "reviewed_documents": sorted(f"{kind}:{name}" for kind, name in reviewed)}
    return result


async def _preview_writer(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    command: dict[str, Any],
) -> dict[str, Any]:
    policy = compiler_policy().owner
    _BOOKING.set((db, candidate, command))
    if candidate.record_type == "growth_daily_log":
        return await policy.validate_growth_owner_command_readonly(
            db,
            candidate=candidate,
            command=command,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "growth_crystal_prep":
        return await policy.preview_growth_crystal_prep_message_to_inventory(
            msg=await _wechat_message(db, command),
            parsed=deepcopy(command["payload"]),
            db=db,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "return_dispatch":
        message = await _wechat_message(db, command)
        try:
            result = await policy.preview_return_case_evidence(
                db,
                source_channel="wechat",
                source_id=str(message.id),
                source_item_key=str(
                    command.get("idempotency_key")
                    or command.get("observation_key")
                    or candidate.source_key
                ),
                source_event_at=message.wechat_timestamp,
                record_type=candidate.record_type,
                facts=deepcopy(command["payload"]),
                source_payload_extra={
                    "source_refs": list(candidate.source_refs),
                },
            )
        except policy.SalesReturnCaseError as exc:
            return {
                "type": candidate.record_type,
                "created": 0,
                "error": str(exc),
                "risk_code": exc.risk_code,
            }
        if result.get("status") == "review_required":
            return {
                "type": candidate.record_type,
                "created": 0,
                "error": str(result.get("reason") or "formal_relation_missing"),
                "risk_code": result.get("risk_code"),
                "candidate_sales_order_ids": result.get(
                    "candidate_sales_order_ids", []
                ),
            }
        return {
            "type": candidate.record_type,
            "applied": True,
            "return_case_preview": result,
        }
    if candidate.record_type in _processing_chain_record_types(policy):
        return await policy.preview_processing_chain_result(
            record_type=candidate.record_type,
            command=command,
            message=await _wechat_message(db, command),
            db=db,
            confirmed_correction=await _processing_fresh_confirmation(
                db, candidate=candidate, command=command
            ),
        )
    shape_error_codes = {
        code for code, (_, _, record_types) in installed_agent_host().contracts.owner_shape_errors.items()
        if candidate.record_type in record_types
    }
    if shape_error_codes:
        try:
            # 业务形状异常转换为 Review 前先回滚该预览，保留同簇其他候选的效果。
            async with db.begin_nested():
                return await policy.preview_trade_record(
                    semantic_observations=True,
                    record_type=candidate.record_type,
                    payload=deepcopy(command["payload"]),
                    message=await _wechat_message(db, command),
                    db=db,
                    confirmed_correction=await _fresh_human_confirmation(
                        db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
                    ),
                )
        except DocumentKernelError as exc:
            if exc.code not in shape_error_codes:
                raise
            return {"type": candidate.record_type, "created": 0, "error": str(exc), "error_code": exc.code,
                    "risk_code": exc.risk_code}
    if candidate.record_type == "sales_return_inbound":
        return await policy.preview_trade_record(
            record_type="sales_return_inbound",
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "slice_sales_return":
        return await policy.preview_trade_record(
            record_type="slice_sales_return",
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "procurement_batch":
        return await policy.preview_trade_record(
            record_type="procurement_batch",
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type in _warehouse_event_types(policy):
        return await policy.preview_warehouse_event_payload(
            record_type=candidate.record_type,
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
            source_kind="review" if _human_confirmed(command) else "business_agent_semantic_v1",
            owner_confirmation=_verified_answer_owner_confirmation(command),
            **({"owner_semantic_version": command["owner_semantic_version"]}
               if "owner_semantic_version" in command else {}),
        )
    if candidate.record_type == "office_daily_report":
        return await policy.preview_office_daily_report_payload(
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
        )
    if candidate.record_type == "coating_outbound_processing":
        return await policy.apply_coating_outbound_payload(
            semantic_observations=True,
            payload=deepcopy(command["payload"]),
            message=await _wechat_message(db, command),
            db=db,
            source_kind="review" if _overridden(command, "human_override") else "business_agent_semantic_v1",
            dry_run=True,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
    if candidate.record_type == "material_inventory_event":
        return await _submit_material_move(
            db, policy, command, command["payload"], await _wechat_message(db, command), dry_run=True,
        )
    # 其余类型：预览就是登记的写入口本身带“只预览”（写入口没声明只预览的照旧报技术错误）。
    payload = deepcopy(command["payload"])
    confirmed = await _fresh_human_confirmation(db, candidate=candidate, command=command, confirmed=_human_confirmed(command))
    # 预览和写入指同一张原票（见 _corrected_ledger_document）。
    if candidate.record_type in INVOICE_RECORDS and confirmed and (
            amends := await _corrected_ledger_document(db, candidate=candidate, command=command)):
        payload["amends_ledger_document"] = amends
    try:
        return await apply_trade_ledger_result(
            record_type=candidate.record_type,
            payload=payload,
            message=await _wechat_message(db, command),
            db=db,
            source_kind="business_agent_semantic_v1",
            dry_run=True,
            semantic_observations=True,
            confirmed_correction=confirmed,
            human_confirmed=_human_confirmed(command),
        )
    except ValueError as exc:
        if str(exc).startswith("trade_handler_query_only_unsupported:"):
            raise BusinessAgentOwnerTechnicalError(
                f"owner_query_only_preview_missing:{candidate.record_type}"
            ) from exc
        raise


async def _submit_material_move(db, policy, command, payload, message, *, dry_run=False):
    record_type = "material_inventory_event"
    try:
        result = await policy.submit_material_move(
            db, **_material_move_args(policy, command, payload, message), dry_run=dry_run,
        )
    except (policy.MaterialInventoryEventError, TypeError, ValueError) as exc:
        return {
            "type": record_type,
            "created": False,
            "error": str(exc),
            "risk_code": getattr(exc, "risk_code", None),
        }
    return {"type": record_type, **result}


def _material_move_args(policy: Any, command: dict[str, Any], payload: dict[str, Any], message: SourceMessage) -> dict[str, Any]:
    """语义命令 → 物料单据登记：一条消息里的每次登记各一张单据（来源键带命令的来源记录键）。"""

    return {
        "legacy_record_key": command["idempotency_key"],
        "source": policy.material_message_source(int(message.id), str(payload["source_record_key"])),
        "event_date": date.fromisoformat(str(command["business_date"])),
        "event_type": str(payload["event_type"]),
        "item_id": int(payload["material_item_id"]),
        "quantity": payload["quantity"],
        "quantity_unit_id": int(payload["quantity_unit_id"]),
        "from_location_id": int(payload["from_location_id"]) if payload.get("from_location_id") is not None else None,
        "to_location_id": int(payload["to_location_id"]) if payload.get("to_location_id") is not None else None,
        "actor": "trade-ledger-agent-semantic",
        "source_kind": "business_agent_semantic_v1",
        "notes": str(payload.get("notes") or ""),
    }


async def _reviewed_documents(db, candidate, command):
    """只认核实过的同一笔写账回执。提到的订单、退货原单和同消息里的别笔都不当成要改的单。"""
    from backend.modules.platform.operations.public import ErpClient, current_amendment
    from .business_agent_decision_v2_service import decision_row_payload
    from .business_agent_owner_execution import _filter_submitted_source_reference_documents

    evidence = command.get("evidence") or {}
    override = evidence.get("source_correction") or evidence.get("human_override") or {}
    authority = override.get("original_authority") or {}
    decision_id = authority.get("decision_id") or authority.get("original_decision_id")
    original_hash = override.get("original_command_hash")
    original = (await get_decision(str(decision_id)) if decision_id else
                await _prior_consumed_decision(db, candidate=candidate, command_hash=original_hash) if original_hash else None)
    kinds = record_names(candidate.record_type)
    # 工作台补审核单的键含审核单号，与最初读单不同。只取完全同一组原件、同一类的已核实写账回执。
    workbench = candidate.source_key.startswith("manual-workbench:")
    if original and original.state == "consumed" and original.action == "write":
        decisions = [original]
    else:
        where = (dict(source_kind="wechat", source_ids=command["source_message_ids"]) if workbench
                 else dict(source_key=candidate.source_key))
        decisions = await list_decisions(**where, record_types=list(kinds), state="consumed", action="write")
    pairs = set()
    for decision in decisions:
        if decision.record_type not in kinds:
            continue
        saved = decision_row_payload(decision)
        if workbench and set((saved.get("owner_command") or {}).get("source_refs", ())) != set(candidate.source_refs):
            continue
        readback = saved.get("readback") or {}
        if readback.get("verified") is not True:
            continue
        written = readback.get("owner_result") or {}
        kind = written.get("erp_doctype") or ("VAT Invoice" if candidate.record_type in INVOICE_RECORDS else None)
        if written.get("payment_ref") and not written.get("erp_docname"):
            pairs.add(("Payment Entry", written["payment_ref"]))
        elif kind and (name := written.get("erp_docname") or written.get("ledger_document")):
            pairs.add((kind, name))
        pairs.update(("Delivery Note", name) for name in written.get("delivery_notes") or ())
        pairs.update((dt, name) for dt, name in written.get("erp_documents") or ())
    active = set(await _filter_submitted_source_reference_documents(sorted(pairs)))
    # 回执可能仍写的是修订前的号。纯作废可重记，修订过的必须锁当前单，多条后继由翻号入口拒绝。
    if pairs - active:
        erp = ErpClient.from_settings()
        try:
            for kind, name in sorted(pairs - active):
                if latest := await current_amendment(erp, (kind,), name, allow_void=True):
                    active.add(latest)
        finally:
            await erp.close()
    return active


async def _corrected_ledger_document(db, *, candidate, command, exclude=()):
    reviewed = _REVIEWED.get()
    if reviewed is None:
        reviewed = await _reviewed_documents(db, candidate, command)
    names = {name for _, name in reviewed if name not in exclude}
    return next(iter(names)) if len(names) == 1 else None


async def _prior_consumed_decision(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    command_hash: str,
) -> DecisionRecord | None:
    # 最早那张（老写法按号从小到大取第一张）：Stable exact receipt; a duplicate context must not become its own next anchor.
    found = await list_decisions(
        source_key=candidate.source_key, record_type=candidate.record_type, state="consumed",
        policy_version=DECISION_VERSION, observed_facts_hash=command_hash, limit=1,
    )
    return found[0] if found else None


async def _prior_duplicate_result(prior: DecisionRecord, *, policy) -> dict[str, Any]:
    """Show the formal stock references from the verified receipt in current site names."""
    from .business_agent_decision_v2_service import decision_row_payload

    result = {"deduplicated": True, "status": "exact_duplicate_linked_context",
              "prior_decision_id": prior.decision_id}
    readback = decision_row_payload(prior).get("readback") or {}
    stock = (readback.get("owner_result") or {}).get("inventory_stock") or {}
    if (readback.get("verified") is True and stock.get("documents")
            and policy.provided("read_prior_stock_documents")):
        result["documents"] = await policy.read_prior_stock_documents(stock["documents"])
    return result


def _material_retry_facts(command, stored):
    """Compare only server-defaulted dates at the original posting day; preserve all explicit facts."""
    facts = deepcopy({k: v for k, v in command.items() if k not in {"command_hash", "_normalization_risks"}})
    current_day = facts.get("business_date")
    posted_day = stored.get("business_date")
    def has_default(facts, day):
        payload = facts["payload"]
        return bool(day and day == payload.get("business_date") and any(
            entry.get("business_time_defaults") == {"business_date": day}
            for entry in payload.get("formal_context") or [] if isinstance(entry, dict)
        ))
    if current_day != posted_day and has_default(facts, current_day) and has_default(stored, posted_day):
        facts["business_date"] = facts["payload"]["business_date"] = posted_day
        for section in (facts, facts["payload"]):
            for entry in section.get("formal_context") or []:
                if isinstance(entry, dict) and entry.get("business_time_defaults") == {"business_date": current_day}:
                    entry["business_time_defaults"] = {"business_date": posted_day}
    return facts


async def _verified_material_retry(db, candidate, command, risks, *, decision=None):
    """An ambiguous raw message can only acknowledge an exact consumed command and its still-matching voucher."""
    if (candidate.record_type != "material_inventory_event" or not risks
            or not all(risk.get("field") == "source_record_key" and risk.get("code") == "formal_relation_ambiguous"
                       for risk in risks)):
        return None
    from .business_agent_decision_v2_service import decision_row_payload

    priors = [decision] if decision else await list_decisions(
        source_key=candidate.source_key, record_type=candidate.record_type, state="consumed",
        policy_version=DECISION_VERSION, action="write",
    )
    matches = []
    for prior in priors:
        facts = decision_row_payload(prior)
        stored = facts.get("owner_command") or {}
        key = (stored.get("payload") or {}).get("source_record_key")
        if not key or command["payload"].get("source_record_key") not in (None, key):
            continue
        stored_facts = {k: v for k, v in stored.items() if k not in {"command_hash", "_normalization_risks"}}
        if not (_hash(stored_facts) == stored.get("command_hash") == facts.get("owner_command_hash")
                == prior.observed_facts_hash):
            continue
        current = _material_retry_facts(command, stored_facts)
        current["payload"] = {**current["payload"], "source_record_key": key}
        if current != {**stored_facts, "runtime_fingerprint": runtime_fingerprint()}:
            continue
        matches.append((prior, current))
    if len(matches) != 1:
        return None
    prior, current = matches[0]
    command = OwnerCommandV1.from_mapping({**current, "command_hash": _hash(current)}, agent_name=candidate.agent_name)
    receipt = await _prior_duplicate_result(prior, policy=compiler_policy().owner)
    if len(receipt.get("documents") or []) != 1:
        return None
    result = await _simulate_writer(db, candidate=candidate, command=command)
    stock = result.get("inventory_stock") or {}
    if (not result.get("error") and not result.get("created") and stock.get("requests") == 0
            and stock.get("unchanged") == 1 and stock.get("documents") == receipt["documents"]):
        return result
    return None


def _formal_state_version(
    *,
    command: dict[str, Any],
    status: str,
    risks: tuple[dict[str, Any], ...],
    preview_result: dict[str, Any] | None,
) -> str:
    stable_result = {key: value for key, value in (preview_result or {}).items() if not key.endswith(("_id", "_ids"))}
    return _hash({"command_hash": command["command_hash"], "status": status, "risks": risks, "preview_result": stable_result})


def _preview_token(*, command_hash: str, formal_state_version: str, status: str) -> str:
    return _hash({"command_hash": command_hash, "formal_state_version": formal_state_version,
                  "status": status, "runtime_fingerprint": runtime_fingerprint()})


def _normalized_owner_risks(
    *, candidate: CompiledCandidateV1, command: OwnerCommandV1,
) -> tuple[dict[str, Any], ...]:
    risks = tuple(candidate.business_risks) + tuple(
        command.pop("_normalization_risks", [])
    )
    # “不用记”带着要人确认的疑点也照样进待审，不按字段筛掉（曾按字段筛掉外发加工疑点，导致模型提出
    # 物料扣减疑问被吞掉并按“无新业务”静默结案；所有者批撤掉）。
    return risks


async def _choice_scope(candidate, command):
    from .answered_review_execution_service import distinct_answers, refused_answers
    from .review_todo_store import list_reviews
    from backend.modules.platform.agent_attention.public import read_resident_case

    ids = frozenset(int(n) for n in command.get("source_message_ids") or () if str(n).isdigit())
    answers = await distinct_answers(candidate.record_type, ids) if ids else []
    previous = {item.source_key: _JUST_BOOKED.get()[item.source_key] for item in READ_TOGETHER.get()
                if item.source_key in _JUST_BOOKED.get() and set(item.source_refs).intersection(candidate.source_refs)}
    ignored = [answer for n in sorted(ids) for answer in await refused_answers(candidate.record_type, n)]
    pending = await list_reviews("wechat", source_ids=sorted(ids), types=record_names(candidate.record_type),
                                 statuses=["pending"], newest_first=True) if ids else ()
    # 改答与只核过几个栏的答复也要作废旧分配，不取会随界面刷新的展示字段。
    partial = []
    for row in pending:
        data = json.loads(row.suggested_data_json or "{}")
        case = await read_resident_case(f"REV-{row.id}", scope="codex_patrol") or {}
        partial.append((row.id, data.get("editable_owner_command"), data.get("minimum_edit_fields"),
                        case.get("latest_answer"), case.get("answer_status")))
    return _hash([command["command_hash"], candidate.command_hash, candidate.business_risks, answers, ignored, partial, previous])


@ledger_read_round()
async def preview_owner_command(db: AsyncSession, *, candidate: CompiledCandidateV1) -> OwnerPreviewV1:
    choices = {}
    token = document_choices.set(choices)
    try:
        return await _preview(db, candidate=candidate, choices=choices)
    finally:
        document_choices.reset(token)


async def _preview(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1, choices,
) -> OwnerPreviewV1:
    policy = compiler_policy().owner
    command = await _normalize_owner_command(db, candidate=candidate)
    source_scope = await _choice_scope(candidate, command)
    spec = get_runtime_record_spec(
        candidate.record_type,
        agent_name=candidate.agent_name,
    )
    if spec is None:
        raise BusinessAgentOwnerTechnicalError(
            "owner_preview_runtime_record_missing"
        )
    owner = (
        get_business_write_owner(spec.owner_record_type or "")
        if spec.owner_record_type
        else None
    )
    expected_tables = tuple(owner.business_fact_tables) if owner else ()
    risks = _normalized_owner_risks(candidate=candidate, command=command)
    preview_result: dict[str, Any] | None = None
    material_source_unresolved = candidate.record_type == "material_inventory_event" and any(
        risk["code"] == "formal_relation_ambiguous" and risk.get("field") == "source_record_key" for risk in risks)
    before_match = stable_json({key: value for key, value in command.items() if key != "command_hash"})
    # 收发货和订单连同缺开的票、当场收款一起核。已有货单或旧回执都不能替代本次履约预演。
    existing = (
        await read_document_evidence(
            db, candidate=candidate, command=command, risks=risks
        )
        if candidate.effect == "write" and not spec.is_movement and not material_source_unresolved
        and not review_partition_scope(
            candidate.record_type, command, agent_name=candidate.agent_name
        )
        else None
    )
    confirmation = (command.get("evidence") or {}).get("reused_owner_confirmation")
    if confirmation:
        unresolved = []
        for risk in risks:
            field = str(risk.get("field") or "")
            present, value = read_materialized_field_value(command["payload"], field)
            if not (risk.get("code") in {"visual_value_unreadable", "visual_value_conflict", "source_text_conflict",
                    "source_required_field_missing", "master_data_ambiguous"}
                    and field.split(".", 1)[0].split("[", 1)[0] in confirmation["fields"]
                    and present and value not in (None, "", [])):
                unresolved.append(risk)
        risks = tuple(unresolved)
    if confirmation or before_match != stable_json({key: value for key, value in command.items() if key != "command_hash"}):
        command["command_hash"] = _hash({key: value for key, value in command.items()
            if key not in {"command_hash", "_normalization_risks"}})
        try:
            command = OwnerCommandV1.from_mapping(command, agent_name=candidate.agent_name)
        except OwnerCommandValidationError as exc:
            raise BusinessAgentOwnerTechnicalError(str(exc)) from exc
    if material_source_unresolved and (retry := await _verified_material_retry(db, candidate, command, risks)):
        risks, preview_result, status = (), retry, "duplicate"
    elif existing is not None and existing.outcome in ZERO_WRITE_OUTCOMES:
        risks = ()
        preview_result = existing.duplicate_result()
        status = "duplicate"
    elif (
        existing is not None
        and existing.outcome == "amend"
        and CONFLICT_RISK_CODE in spec.review_risks
    ):
        risks = (
            *risks,
            existing.conflict_risk(list(candidate.source_refs)),
        )
        status = "blocked"
    elif (
        risks
        and existing is not None
        and existing.outcome == "recorded"
        and all(str(risk.get("code") or "").startswith("formal_relation_") for risk in risks)
        and _result_is_duplicate(
            candidate.record_type,
            recorded_replay := await _simulate_writer(db, candidate=candidate, command=command),
        )
        and not _result_has_effect(recorded_replay, record_type=candidate.record_type)
    ):
        # 同一来源已有正式单据，读单只是挂不上关联单：照写一遍没有任何改动，就是那张原单，认回原单、零写入，
        # 不再出待审。照写有改动的、或还有别的疑问的，照旧拦下。
        risks = ()
        preview_result = replace(existing, outcome="same_source").duplicate_result()
        status = "duplicate"
    elif risks:
        status = "blocked"
        if candidate.effect == "write" and len(risks) == 1 and risks[0]["code"] == "source_text_conflict" and risks[0].get("field") == "paper_total":
            # 读单说了是问合计的（没说问哪栏的，可能是日期、仓库、货品，得单独答），也当没标的走一遍（标了的不认往来方，直接试写会缺供应商）：写账程序问得出每行多少钱的，就问它那句，带上格子；读单说的接在后面（#5273）。
            asked = next((risk for risk in (await preview_owner_command(db, candidate=replace(candidate, business_risks=()))).risks if isinstance(risk.get("observed_value"), dict) and risk["observed_value"].get("asks")), None)
            risks = ({**asked, "observed_value": {**asked["observed_value"], "say": f"{asked['observed_value']['say']}。读单另外说：{str(risks[0].get('formal_context_summary') or '').partition('（核到 ')[0]}"}},) if asked else risks
    elif (
        is_semantic_agent_of_kind(candidate.agent_name, "mail")
        and candidate.record_type == "business_note"
    ):
        preview_result = await policy.preview_mail_business_note_source_link(
            db,
            candidate=candidate,
            command=command,
        )
        if preview_result is None:
            status = "context_only"
        else:
            status = (
                "context_reconcile_ready"
                if preview_result["status"] == "ready"
                else "duplicate"
            )
    elif candidate.effect in {"context", "ignore"}:
        if (
            candidate.record_type == "growth_daily_log"
            and command["payload"].get("worksheet_kind")
            != "today_work"
        ):
            preview_result = await _simulate_writer(
                db,
                candidate=candidate,
                command=command,
            )
            error = _result_error(preview_result)
            if error:
                raise BusinessAgentOwnerTechnicalError(
                    "owner_context_reconciliation_error:"
                    f"{error}"
                )
            status = (
                "context_reconcile_ready"
                if _result_has_effect(
                    preview_result,
                    record_type=candidate.record_type,
                )
                else "context_only"
            )
        else:
            status = "context_only"
    elif is_semantic_agent_of_kind(candidate.agent_name, "mail"):
        mail_preview = await policy.preview_mail_evidence_link(
            db,
            message=await _mail_message(db, command),
            record_type=candidate.record_type,
            command=command,
            confirmed_correction=await _fresh_human_confirmation(
                db, candidate=candidate, command=command, confirmed=_human_confirmed(command)
            ),
        )
        preview_result = mail_preview
        status = str(mail_preview["status"])
        if mail_preview.get("native_mail"):
            expected_tables = tuple(table for table in expected_tables if table != "mail_business_links")
            expected_tables += ("ERPNext Communication",)
        if status == "blocked":
            risk_fields = [
                str(field).strip()
                for field in mail_preview.get("risk_fields") or []
                if str(field).strip()
            ]
            if not risk_fields and str(
                mail_preview.get("risk_field") or ""
            ).strip():
                risk_fields = [str(mail_preview["risk_field"]).strip()]
            risks = tuple(
                _risk(
                    code=str(mail_preview["risk_code"]),
                    field=field,
                    detail=str(mail_preview["detail"]),
                    source_refs=list(candidate.source_refs),
                ) | {"observed_value": mail_preview.get("observed_value")}
                for field in risk_fields
            )
            if not risks:
                raise BusinessAgentOwnerTechnicalError(
                    "mail_owner_blocked_without_answerable_risk_field:"
                    f"{candidate.record_type}:{mail_preview['detail']}"
                )
    elif not spec.is_movement and not review_partition_scope(
        candidate.record_type, command, agent_name=candidate.agent_name
    ) and (prior := await _prior_consumed_decision(
        db,
        candidate=candidate,
        command_hash=command["command_hash"],
    )):
        preview_result = await _prior_duplicate_result(prior, policy=policy)
        status = "duplicate"
    else:
        preview_result = await _simulate_writer(
            db,
            candidate=candidate,
            command=command,
        )
        growth_risk = (
            policy.growth_import_owner_risk(
                preview_result,
                source_refs=list(candidate.source_refs),
                allowed_codes=spec.review_risks,
                allow_review_timeline_violations=(
                    policy.growth_review_timeline_override(command)
                ),
            )
            if candidate.record_type == "growth_daily_log"
            else None
        )
        error = _result_error(preview_result)
        if growth_risk is not None:
            risks = (growth_risk,)
            status = "blocked"
        elif settings.generic_runtime and preview_result.get("no_write_right") and not _human_confirmed(command):
            # 读单账号在账本里没有记账权限：不是没读成，停下来等人点，点的人用本人账号把防重、挂单整套核一遍再记。
            # 这种单本来就先给人点的，照平常的卡出；该直接记却记不了的，卡上写明是账号缺权限、到哪里补。
            said = [] if error else [(preview_result.get("observed_value") or {}).get("say")]
            if not confirms_first(candidate.record_type):
                said.insert(0, NO_WRITE_RIGHT + "这张先由你看过，对就点“按原样入账”。")
            said = " ".join(filter(None, said))
            risks = (_risk(code="confirm_before_write", field="notes", detail="", source_refs=list(candidate.source_refs),
                           observed_value={"say": said} if said else None),)
            status = "blocked"
        elif unposted := [row for row in _owner_row_outcomes(preview_result)
                          if isinstance(row, dict) and row.get("unposted_quantity")]:
            # 为什么：写入程序说有数量没写进去，就不能算办完；只带说明、没带数量的跳过行照旧放行，
            # 在消息详情里写明。规矩只在这一处判，各写入程序只管把没写进去的行交出来。
            risks = tuple(
                _risk(
                    code=str(row["risk_code"]),
                    field=row["field"],
                    detail=str(row["detail"]),
                    source_refs=list(candidate.source_refs),
                    observed_value={"reported": f"原报 {row['unposted_quantity']}"},
                )
                for row in unposted
            )
            status = "blocked"
        elif error:
            _raise_migrated_permission_denial(preview_result, error)
            mapped_risks: list[dict[str, Any]] = []
            if not mapped_risks:
                coating_risk = policy.coating_return_relation_risk(
                    candidate=candidate,
                    command=command,
                    result=preview_result,
                    allowed_codes=spec.review_risks,
                )
                if coating_risk is not None:
                    mapped_risks = [coating_risk]
            if not mapped_risks:
                # 回库配不上外发批次：内核只说"配不上"，这里按目录口径补最接近
                # 正式单据的逐件差额，供审核问题列出候选（W52）。
                pairing_risk = await policy.warehouse_event_apply_error_risk(
                    db,
                    candidate=candidate,
                    command=command,
                    error=error,
                    allowed_codes=spec.review_risks,
                )
                if pairing_risk is not None:
                    mapped_risks = [pairing_risk]
            if not mapped_risks:
                mapped = await policy.processing_event_package_spec_conflict(
                    db,
                    candidate=candidate,
                    command=command,
                    error=error,
                    allowed_codes=spec.review_risks,
                )
                if mapped is None:
                    mapped = policy.processing_pickup_requirement_risk(
                        candidate=candidate,
                        command=command,
                        error=error,
                        allowed_codes=spec.review_risks,
                    )
                if mapped is None:
                    mapped = policy.processing_slice_count_error_risk(
                        candidate=candidate,
                        command=command,
                        error=error,
                        error_field=preview_result.get("error_field"),
                        allowed_codes=spec.review_risks,
                    )
                if mapped is None:
                    mapped = _owner_error_risk(
                        preview_result.get("error_detail") or error,
                        error_code=preview_result.get("error_code"),
                        observed_value=preview_result.get("observed_value"),
                        risk_code=preview_result.get("risk_code"),
                        source_refs=list(candidate.source_refs),
                        allowed_codes=spec.review_risks,
                        error_field=str(
                            preview_result.get("error_field") or ""
                        ).strip()
                        or None,
                    )
                if (
                    mapped is not None
                    and not mapped.get("field")
                    and str(
                        preview_result.get("error_field") or ""
                    ).strip()
                ):
                    mapped = {
                        **mapped,
                        "field": str(
                            preview_result.get("error_field")
                        ).strip(),
                    }
                if mapped is not None:
                    mapped_risks = [mapped]
            if not mapped_risks:
                kernel_risk = _kernel_review_risk(
                    error,
                    source_refs=list(candidate.source_refs),
                    allowed_codes=spec.review_risks,
                    payload=command.get("payload"),
                    record_type=candidate.record_type,
                )
                if kernel_risk is not None:
                    mapped_risks = [kernel_risk]
            if not mapped_risks:
                raise BusinessAgentOwnerTechnicalError(
                    f"owner_preview_unclassified_error:{error}"
                )
            risks = tuple(mapped_risks)
            status = "blocked"
        elif preview_result.get("context_only"):
            status = "context_only"
        elif preview_result.get("context_reconcile_required"):
            status = "context_reconcile_ready"
        elif _result_has_effect(
            preview_result,
            record_type=candidate.record_type,
        ):
            if existing is not None and existing.outcome == "recorded":
                risks = (existing.conflict_risk(list(candidate.source_refs)),)
                status = "blocked"
            else:
                status = "ready"
        elif _result_is_duplicate(
            candidate.record_type,
            preview_result,
        ):
            status = "duplicate"
            if existing is not None and existing.outcome == "recorded":
                preview_result = replace(existing, outcome="same_source").duplicate_result()
        else:
            detail = _result_blocking_detail(preview_result)
            rows = _result_blocking_rows(preview_result)
            mapped = _owner_error_risk(
                detail or "",
                source_refs=list(candidate.source_refs),
                allowed_codes=spec.review_risks,
                risk_code=preview_result.get("risk_code") or next(
                    (str(row["risk_code"]) for row in rows if row.get("risk_code")),
                    None,
                ),
                error_field=str(preview_result.get("error_field") or "").strip() or None,
                observed_value={FORMAL_MISMATCHES_KEY: rows} if rows else None,
            )
            if mapped is None:
                raise BusinessAgentOwnerTechnicalError(
                    f"owner_preview_no_effect:{detail}"
                )
            risks = (mapped,)
            status = "blocked"
    if status == "ready" and (anchors := (preview_result or {}).get("reviewed_documents")):
        targets = {name for plan in preview_result.get("document_changes", ()) for name in plan["targets"]}
        if len(anchors) != 1 or anchors[0] not in targets:
            say = f"已入账的原单是{'、'.join(anchors)}。这次不能唯一对应到原单，请从单据更正入口核对办理，未另建单。"
            risks = (_risk(code="formal_relation_ambiguous", field="notes", detail=say,
                           source_refs=list(candidate.source_refs), observed_value={"say": say}),)
            status = "blocked"
    if status == "ready" and ((unpriced := preview_result.get("look_first")) or confirms_first(candidate.record_type)) and (
            not _human_confirmed(command) or unpriced and not await _saw_price(candidate, command, unpriced)):
        # 单读好了、账也记得进，只是这种单拨成了先给人点一下，或者写入程序说有一处是账上补的、要人看过（look_first，如没写单价）：
        # 停成待审，人点了（带人工确认）再走到这里就直接记。
        # 写入程序有话要给点的人看（合计多少、哪个价是账上取的），一起带到卡上。
        risks = (_risk(code="confirm_before_write", field="notes", detail="", source_refs=list(candidate.source_refs),
                       observed_value=preview_result.get("observed_value")),)
        status = "blocked"
    risks = _owner_answerable_risks(candidate=candidate, command=command, risks=risks)
    if status in {"ready", "context_reconcile_ready"} and source_scope:
        preview_result = {**(preview_result or {}), "document_choices": {"scope": source_scope, "found": choices}}
    state_version = _formal_state_version(
        command=command,
        status=status,
        risks=risks,
        preview_result=preview_result,
    )
    token = _preview_token(
        command_hash=command["command_hash"],
        formal_state_version=state_version,
        status=status,
    )
    return OwnerPreviewV1(
        schema_version=OWNER_PREVIEW_VERSION,
        status=status,
        normalized_command=command,
        formal_state_version=state_version,
        idempotency_key=candidate.idempotency_key,
        risks=risks,
        expected_tables=expected_tables,
        readback_plan={
            "source_refs": list(candidate.source_refs),
            "expected_tables": list(expected_tables),
            "owner_record_type": candidate.owner_record_type,
        },
        command_hash=command["command_hash"],
        contract_fingerprint=runtime_fingerprint(),
        preview_token=token,
        preview_result=preview_result,
    )


async def preview_owner_candidates(db: AsyncSession, *, candidate: CompiledCandidateV1, preview_command):
    """Preview a proposal's independent Owner commands before publishing decisions."""
    policy = compiler_policy().owner
    partition = (policy.partition_growth_owner_preview if candidate.record_type == "growth_daily_log"
                 else policy.partition_processing_owner_preview)
    if partition is None:
        return [(candidate, await preview_command(db, candidate=candidate))]
    return await partition(db, candidate=candidate, preview_command=preview_command)


async def preview_consumed_decision_recovery(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    decision_id: str,
) -> OwnerPreviewV1:
    """Re-preview one exact consumed Decision against current formal state.

    Normal Owner preview intentionally short-circuits a consumed Decision as a
    duplicate.  That protects ordinary idempotent delivery, but it cannot
    detect a later sibling command that accidentally removed an earlier
    command's rows.  Recovery is therefore a separate, fail-closed Owner path:
    the caller must name the exact consumed Decision and its persisted command
    hash must still match the normalized command before any writer can run.
    """

    decision = await get_decision(decision_id)
    if decision is not None and (decision.state != "consumed" or decision.action != "write"):
        decision = None
    if decision is None:
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_consumed_decision_missing"
        )
    if (
        decision.source_key != candidate.source_key
        or decision.record_type != candidate.record_type
    ):
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_decision_identity_mismatch"
        )

    try:
        decision_payload = json.loads(decision.decision_json or "{}")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_decision_payload_invalid"
        ) from exc
    raw_authorized_command = decision_payload.get("owner_command")
    if not isinstance(raw_authorized_command, dict):
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_authorized_command_missing"
        )
    if (
        decision_payload.get("owner_command_hash")
        != decision.observed_facts_hash
        or raw_authorized_command.get("command_hash")
        != decision.observed_facts_hash
    ):
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_persisted_command_hash_mismatch"
        )
    authorized_command_payload = {
        key: value
        for key, value in raw_authorized_command.items()
        if key not in {"command_hash", "_normalization_risks"}
    }
    authorized_command_payload["runtime_fingerprint"] = (
        runtime_fingerprint()
    )
    try:
        authorized_command = OwnerCommandV1.from_mapping(
            authorized_command_payload,
            agent_name=candidate.agent_name,
        )
    except OwnerCommandValidationError as exc:
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_authorized_command_invalid"
        ) from exc
    if dict(candidate.command) != dict(authorized_command):
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_candidate_command_mismatch"
        )

    command = await _normalize_owner_command(db, candidate=candidate)
    spec = get_runtime_record_spec(
        candidate.record_type,
        agent_name=candidate.agent_name,
    )
    if spec is None:
        raise BusinessAgentOwnerTechnicalError(
            "owner_recovery_runtime_record_missing"
        )
    owner = (
        get_business_write_owner(spec.owner_record_type or "")
        if spec.owner_record_type
        else None
    )
    expected_tables = tuple(owner.business_fact_tables) if owner else ()
    risks = _normalized_owner_risks(candidate=candidate, command=command)
    preview_result: dict[str, Any] | None = None
    if retry := await _verified_material_retry(db, candidate, command, risks, decision=decision):
        risks, preview_result, status = (), retry, "duplicate"
    elif risks:
        status = "blocked"
    else:
        preview_result = await _simulate_writer(
            db,
            candidate=candidate,
            command=command,
        )
        error = _result_error(preview_result)
        if error:
            raise BusinessAgentOwnerTechnicalError(
                f"owner_recovery_preview_error:{error}"
            )
        if _result_has_effect(
            preview_result,
            record_type=candidate.record_type,
        ):
            status = "ready"
        elif _result_is_duplicate(
            candidate.record_type,
            preview_result,
        ):
            status = "duplicate"
        else:
            raise BusinessAgentOwnerTechnicalError(
                "owner_recovery_preview_no_effect:"
                f"{_result_blocking_detail(preview_result)}"
            )
    risks = _owner_answerable_risks(candidate=candidate, command=command, risks=risks)
    state_version = _formal_state_version(
        command=command,
        status=status,
        risks=risks,
        preview_result=preview_result,
    )
    return OwnerPreviewV1(
        schema_version=OWNER_PREVIEW_VERSION,
        status=status,
        normalized_command=command,
        formal_state_version=state_version,
        idempotency_key=candidate.idempotency_key,
        risks=risks,
        expected_tables=expected_tables,
        readback_plan={
            "source_refs": list(candidate.source_refs),
            "expected_tables": list(expected_tables),
            "owner_record_type": candidate.owner_record_type,
            "authorized_consumed_decision_id": decision_id,
        },
        command_hash=command["command_hash"],
        contract_fingerprint=runtime_fingerprint(),
        preview_token=_preview_token(
            command_hash=command["command_hash"],
            formal_state_version=state_version,
            status=status,
        ),
        preview_result=preview_result,
    )


async def apply_owner_command(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
) -> OwnerApplyResultV1:
    current = preview
    saved = (current.preview_result or {}).get("document_choices") or {}
    found = MappingProxyType(saved["found"]) if saved else None
    if current.status in {"ready", "context_reconcile_ready"} and not current.readback_plan.get("authorized_consumed_decision_id"):
        command = await _normalize_owner_command(db, candidate=candidate)
        if (current.contract_fingerprint != runtime_fingerprint() or
                current.preview_token != _preview_token(command_hash=current.command_hash, status=current.status,
                                                        formal_state_version=current.formal_state_version) or
                current.formal_state_version != _formal_state_version(command=current.normalized_command,
                    status=current.status, risks=current.risks, preview_result=current.preview_result) or
                saved.get("scope") != await _choice_scope(candidate, command)):
            raise BusinessAgentOwnerStateChanged("owner_state_changed_after_preview:source_or_answers")
        token = document_choices.set(found)
        try:
            if not any(c.get("result", {}).get("scope") for c in found.values()):
                # 原生独立写口的版本仍由负责方预演验证。目录、退货案只验留存范围，不再认单。
                probe = await _preview(db, candidate=candidate, choices=dict(found))
                if probe.preview_token != current.preview_token:
                    raise BusinessAgentOwnerStateChanged("owner_state_changed_after_preview:writer")
            elif "catalog" in found:
                await read_document_evidence(db, candidate=candidate, command=command,
                                             risks=_normalized_owner_risks(candidate=candidate, command=command))
        finally:
            document_choices.reset(token)
    if current.status == "blocked":
        return OwnerApplyResultV1(
            schema_version="owner_apply_result.v1",
            status="blocked",
            command_hash=current.command_hash,
            preview_token=current.preview_token,
            owner_result={},
            risks=current.risks,
        )
    if current.status in {"duplicate", "context_only"}:
        return OwnerApplyResultV1(
            schema_version="owner_apply_result.v1",
            status=current.status,
            command_hash=current.command_hash,
            preview_token=current.preview_token,
            owner_result=current.preview_result or {},
        )

    nested = await db.begin_nested()
    try:
        from backend.modules.platform.operations.public import document_changes

        token = document_choices.set(found)
        try:
            with document_changes((current.preview_result or {}).get("document_changes", [])):
                result = await _invoke_writer(db, candidate=candidate, command=current.normalized_command)
        finally:
            document_choices.reset(token)
        await db.flush()
        error = _result_error(result)
        if error:
            _raise_migrated_permission_denial(result, error)
            spec = get_runtime_record_spec(
                candidate.record_type,
                agent_name=candidate.agent_name,
            )
            mapped = _owner_error_risk(
                error,
                error_code=result.get("error_code"),
                observed_value=result.get("observed_value"),
                risk_code=result.get("risk_code"),
                error_field=str(result.get("error_field") or "").strip() or None,
                source_refs=list(candidate.source_refs),
                allowed_codes=(
                    spec.review_risks if spec is not None else ()
                ),
            )
            await nested.rollback()
            partition = spec.review_partition if spec is not None else None
            rejected = partition is not None and result.get(partition.rejection_result_key)
            if rejected or result.get("error_code") == LedgerQuestion.code:  # 问话不是写坏了，执行时才碰上的也转成待审卡
                if rejected:
                    mapped = partition.apply_rejection_risk(
                        result, source_refs=list(candidate.source_refs), allowed_codes=spec.review_risks,
                    ) or mapped
                if mapped is not None:
                    result["rejected_from_preview_token"] = current.preview_token
                    risks = _owner_answerable_risks(candidate=candidate, command=current.normalized_command,
                                                    risks=(mapped,))
                    version = _formal_state_version(command=current.normalized_command, status="blocked",
                                                    risks=risks, preview_result=result)
                    rejected_preview = replace(
                        current, status="blocked", risks=risks, preview_result=result, formal_state_version=version,
                        preview_token=_preview_token(command_hash=current.command_hash,
                                                     formal_state_version=version, status="blocked"),
                    )
                    raise BusinessAgentOwnerStateChanged("owner_state_changed_during_apply", risks=risks,
                                                         rejected_preview=rejected_preview)
            if mapped is None:
                raise BusinessAgentOwnerTechnicalError(
                    f"owner_apply_unclassified_error:{error}"
                )
            raise BusinessAgentOwnerStateChanged(
                "owner_state_changed_during_apply",
                risks=(mapped,),
            )
        if not _result_has_effect(
            result,
            record_type=candidate.record_type,
        ):
            await nested.rollback()
            if _result_is_duplicate(candidate.record_type, result):
                raise BusinessAgentOwnerStateChanged(
                    "owner_became_duplicate_during_apply"
                )
            raise BusinessAgentOwnerTechnicalError(
                "owner_apply_no_effect:"
                f"{_result_blocking_detail(result)}"
            )
        await nested.commit()
    except Exception:
        if nested.is_active:
            await nested.rollback()
        raise
    return OwnerApplyResultV1(
        schema_version="owner_apply_result.v1",
        status="applied",
        command_hash=current.command_hash,
        preview_token=current.preview_token,
        owner_result=deepcopy(result),
    )


# Residual module literals kept in this platform file on purpose (D2 B.4
# inventory; all are dispatch keys or Owner state semantics, not business
# rules): the record_type branch keys below ("growth_daily_log",
# "material_inventory_event", ...) select which owner slot runs and mirror registry
# owner_record_type; the mail agent's branches resolve its name through the
# registry business-text catalog instead of a literal; the growth_daily_log
# context-reconcile call site in preview_owner_command is Owner state-machine
# semantics whose implementation is already slotted; the
# material_inventory_event special case in _result_is_duplicate stays here
# because a hook per site would cost more than the literal it replaces.
async def readback_owner_apply(
    db: AsyncSession,
    *,
    candidate: CompiledCandidateV1,
    preview: OwnerPreviewV1,
    apply_result: OwnerApplyResultV1,
) -> OwnerReadbackV1:
    policy = compiler_policy()
    owner_policy = policy.owner
    await db.flush()
    source_state: dict[str, Any]
    formal_probe: dict[str, Any]
    formal_verified: bool | None = None
    formal_mismatches: list[dict[str, Any]] = []
    if is_semantic_agent_of_kind(candidate.agent_name, "mail"):
        message = await _mail_message(db, preview.normalized_command)
        result = apply_result.owner_result
        source_state = {"source_kind": "mail", "message_id": message.id, "status": message.status,
                        "review_status": message.review_status}
        if candidate.record_type == "business_note":
            link = await owner_policy.preview_mail_business_note_source_link(
                db, candidate=candidate, command=preview.normalized_command) or {}
            receipt = result.get("readback")
            formal_probe = {"strategy": "sales_return_case_source_link", "status": link.get("status"),
                            "return_case_id": result.get("return_case_id"), "source_id": link.get("existing_source_id"),
                            "source_link_command_hash": result.get("source_link_command_hash"),
                            "expected_tables": list(preview.expected_tables)}
            formal_verified = bool(isinstance(receipt, dict) and receipt.get("verified") is True
                                   and link.get("status") == "duplicate"
                                   and link.get("command_hash") == result.get("source_link_command_hash"))
        elif result.get("native_mail"):
            evidence = await owner_policy.preview_mail_evidence_link(
                db, message=message, record_type=candidate.record_type, command=preview.normalized_command)
            targets = set(map(tuple, evidence.get("communication_targets") or ()))
            expected = set(map(tuple, result.get("communication_targets") or ()))
            name = evidence.get("communication")
            # 退货类邮件的预览总报就绪，必须核对实际挂接的往来记录和所有目标。
            formal_verified = bool(evidence.get("native_mail") and evidence["status"] in {"duplicate", "ready"}
                                   and name == result.get("communication") and expected and expected.issubset(targets))
            formal_probe = {"strategy": "erpnext_communication", "name": name, "references": sorted(targets),
                            "status": "Linked" if formal_verified else evidence["status"]}
        else:
            formal_probe = {"strategy": "erpnext_communication", "name": None, "references": [],
                            "status": "not_native_mail"}
            formal_verified = False
    else:
        message = await _wechat_message(db, preview.normalized_command)
        source_state = {
            "source_kind": "wechat",
            "message_id": message.id,
            "parsed_type": message.parsed_type,
            "parse_status": message.parse_status,
        }
        warehouse_event_id = apply_result.owner_result.get("event_id")
        if (
            candidate.record_type == "coating_outbound_processing"
            and apply_result.owner_result.get("type")
            == "coating_return_inbound"
        ):
            formal_probe, formal_verified = (
                await owner_policy.readback_coating_return_outcome_totals(
                    db,
                    preview=preview,
                    apply_result=apply_result,
                    message=message,
                    canonicalize_spec_text=policy.typed.canonicalize_spec_text,
                    finished_product_quality_totals=(
                        policy.services.finished_product_quality_totals
                    ),
                    owner_policy=owner_policy,
                )
            )
        elif candidate.record_type == "finished_product":
            formal_probe, formal_verified = (
                await owner_policy.readback_finished_product_quality_totals(
                    db,
                    preview=preview,
                    message=message,
                    canonicalize_spec_text=policy.typed.canonicalize_spec_text,
                    finished_product_quality_totals=(
                        policy.services.finished_product_quality_totals
                    ),
                )
            )
        elif (
            candidate.record_type
            in _warehouse_event_types(owner_policy)
            and apply_result.status == "applied"
            and str(warehouse_event_id or "").isdigit()
        ):
            formal_probe = await owner_policy.readback_warehouse_event_payload(
                record_type=candidate.record_type,
                payload=deepcopy(preview.normalized_command["payload"]),
                message=message,
                db=db,
                event_id=int(warehouse_event_id),
            )
            formal_probe["command_hash"] = preview.command_hash
            formal_probe["expected_tables"] = list(
                preview.expected_tables
            )
            formal_verified = bool(formal_probe.get("verified"))
        elif apply_result.status == "applied":
            documents = await _submitted_documents(apply_result.owner_result, message.id, candidate.source_refs)
            formal_verified = bool(documents)
            formal_probe = {"strategy": "ledger_receipt", "status": "duplicate" if documents else "missing",
                            "documents": documents, "command_hash": preview.command_hash}
        else:
            formal_verified = apply_result.status in {"duplicate", "context_only"} and preview.status == apply_result.status
            formal_probe = {"strategy": "non_write", "status": apply_result.status}
    if formal_verified is False:
        formal_mismatches.append(
            {
                "check": f"formal_probe:{formal_probe.get('strategy')}",
                "expected": "verified",
                "actual": formal_probe,
            }
        )
    mismatches = _apply_readback_mismatches(preview, apply_result) + formal_mismatches
    verified = not mismatches
    return OwnerReadbackV1(
        schema_version="owner_readback.v1",
        status="verified" if verified else "failed",
        verified=verified,
        command_hash=preview.command_hash,
        expected_tables=preview.expected_tables,
        source_state=source_state,
        owner_result=apply_result.owner_result,
        formal_probe=formal_probe,
        mismatches=tuple(mismatches),
    )


async def _submitted_documents(result: dict[str, Any], message_id, source_refs) -> list[str]:
    """按回执核完整集合。库存写口已回读，任务、生产和便笺不走提交态。缺一张都不能报成功。"""
    from backend.modules.platform.operations.public import ErpClient
    from .business_agent_owner_execution import _filter_submitted_source_reference_documents

    if case := result.get("return_case_id"):
        receipt = result.get("readback") or {}
        return [str(case)] if receipt.get("id") == case and any(
            f"{row['source_channel']}:{row['source_id']}" in source_refs and str(row["source_id"]) == str(message_id)
            for row in receipt.get("sources") or ()) else []
    stock = result.get("inventory_stock") or {}
    pairs = [tuple(pair) for pair in result.get("erp_documents") or stock.get("erp_documents") or ()]
    if not pairs and (name := result.get("erp_docname") or result.get("payment_ref")):
        pairs.append((result.get("erp_doctype") or "Payment Entry", name))
    if not pairs:
        return list(stock.get("documents") or ())
    special = {"Processing Task", "Production Run", "Note", "ToDo"}
    submitted = [pair for pair in pairs if pair[0] not in special]
    if submitted != await _filter_submitted_source_reference_documents(submitted):
        return []
    if len(submitted) < len(pairs):
        erp = ErpClient.from_settings()
        try:
            for kind, name in pairs:
                if kind not in special:
                    continue
                doc = await erp.get(kind, name, live=True)
                # 撤回计划必须读到已作废；仅补证据的日报仍保留前次工序的来源消息。
                cancelled = kind == "Production Run" and name in result.get("cancelled_plans", ())
                if not doc or (doc.get("docstatus") == 2) != cancelled or doc.get("voided") or doc.get("bizhub_office_voided"):
                    return []
                if kind == "Note" and (str(doc.get("bizhub_office_message")) != str(message_id)
                        or str(doc.get("bizhub_office_date")) != result.get("business_date")):
                    return []
                if kind == "Production Run" and not result.get("plan_write") and name not in result.get("linked_runs", ()) and not any(
                        not row.get("voided") and str(row.get("source_message")) == str(message_id) for row in doc.get("stages") or ()):
                    return []
                if (kind == "Processing Task" and doc.get("bizhub_source_key") not in result.get("task_keys", ())
                        and doc.get("source_detail") != f"message:{message_id}"):
                    return []
        finally:
            await erp.close()
    return [name for _, name in pairs]


def _apply_readback_mismatches(
    preview: OwnerPreviewV1,
    apply_result: OwnerApplyResultV1,
) -> list[dict[str, Any]]:
    statuses = ["applied", "duplicate", "context_only"]
    checks = (
        ("apply_command_hash", preview.command_hash, apply_result.command_hash, preview.command_hash != apply_result.command_hash),
        ("apply_status", statuses, apply_result.status, apply_result.status not in statuses),
        ("owner_result_error", None, apply_result.owner_result.get("error"), bool(apply_result.owner_result.get("error"))),
    )
    return [{"check": key, "expected": expected, "actual": actual} for key, expected, actual, failed in checks if failed]
