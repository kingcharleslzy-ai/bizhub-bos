"""待审答复重认来源与已记单据的原件绑定。"""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .business_agent_decision_v2_service import decision_row_payload
from .business_agent_owner import preview_owner_command
from .business_agent_registry import get_runtime_record_spec
from .business_agent_typed_command_compiler import CompiledCandidateV1, compile_human_review_edit
from .read_decision_store import get_decision, list_decisions
from .review_todo_store import list_wechat_reviews


class BusinessAgentSourceCorrectionError(RuntimeError):
    pass


async def pending_review_source_correction(
    db: AsyncSession, *, review_payload: dict[str, Any], reviewer: str,
    human_field_updates: dict[str, Any],
) -> tuple[CompiledCandidateV1, dict[str, Any]]:
    """Select the unique persisted re-identification; callers supply no command.

    The existing source manifest loader proves the whole immutable source and
    its Decision linkage. The domain Owner proves the business object, in both
    directions, before its new source facts can become an editable baseline.
    """
    from .business_agent_review_experience_event_service import load_source_cluster_experience_manifest
    from .source_contract import SOURCE_IDENTITY_HASH_VERSION

    original = await get_decision(str(review_payload.get("decision_id") or ""))
    if original is None:
        raise BusinessAgentSourceCorrectionError("source_correction_original_decision_missing")
    original_payload = decision_row_payload(original)
    old_command = original_payload.get("owner_command") or {}
    def formal_identity_command(payload):
        command = payload.get("owner_command") or {}
        preview = payload.get("owner_preview") or {}
        normalized = preview.get("normalized_command") or {}
        command_hash = payload.get("owner_command_hash")
        if (not command_hash or command_hash != command.get("command_hash")
                or command_hash != preview.get("command_hash")
                or command_hash != normalized.get("command_hash")
                or any(normalized.get(key) != command.get(key) for key in (
                    "record_type", "source_key", "source_refs",
                ))):
            raise BusinessAgentSourceCorrectionError("source_correction_formal_preview_unbound")
        return normalized
    refs = tuple(old_command.get("source_refs") or ())
    spec = get_runtime_record_spec(original.record_type, agent_name=original.agent_name)
    compare = spec.owner_review_identity_matches if spec else None
    if not refs or spec is None:
        raise BusinessAgentSourceCorrectionError("source_correction_owner_identity_unavailable")
    hashes, version, manifest = await load_source_cluster_experience_manifest(
        db, agent_name=original.agent_name, decision_id=original.decision_id, source_refs=refs)
    def complete_parts(value):
        if not isinstance(value, dict):
            return None
        parts, sources = value.get("parts") or [], value.get("sources") or []
        actual = [part.get("part_ref") for part in parts]
        expected = [ref for source in sources for ref in source.get("part_refs") or []]
        if (not parts or not sources or len(actual) != len(set(actual))
                or len(expected) != len(set(expected)) or set(actual) != set(expected)
                or any(not source.get("part_refs") for source in sources)
                or any(part.get("status") != "available" or part.get("kind") not in {"text", "image", "attachment"}
                       for part in parts)):
            return None
        return [(part.get("source_ref"), part.get("part_ref"), part.get("sha256"), part.get("kind"),
                 part.get("ordinal"), part.get("size_bytes"), part.get("mime_type"), part.get("role")) for part in parts]
    original_parts = complete_parts(manifest)
    if version != SOURCE_IDENTITY_HASH_VERSION or not original_parts:
        raise BusinessAgentSourceCorrectionError("source_correction_original_manifest_missing")
    async def identity_payload(command):
        # The original receipt's fields are equal on both sides; formal Owner
        # normalization still decides dates, quantities, and object relations.
        from .answered_review_execution_service import _apply_answered_field_updates

        edited = deepcopy(command.get("payload") or {})
        # The normalized date is the Owner's source date, not a new edit.
        edited["business_date"] = command["business_date"]
        _apply_answered_field_updates(edited, original.record_type, human_field_updates)
        candidate = compile_human_review_edit(
            agent_name=original.agent_name, record_type=original.record_type,
            business_date=str(edited.get("business_date") or command.get("business_date") or ""),
            source_key=command["source_key"], source_refs=refs, original_command=command,
            edited_payload=edited, reviewer=reviewer, answered_review_field_updates=human_field_updates,
        )
        preview = await preview_owner_command(db, candidate=candidate)
        return preview.normalized_command["payload"]
    old_identity = await identity_payload(formal_identity_command(original_payload))
    async def same_object(command, target_identity):
        identity = await identity_payload(command)
        same_identity = await compare(db, identity, target_identity) if compare else identity == target_identity
        if same_identity:
            return True
        # Object selection does not inherit the previous answer's authority.
        # The domain's existing source-change contract may admit the same
        # ordered object while retaining changed facts for a fresh Review.
        source_change = spec.owner_source_change_review
        return source_change is not None and await source_change(db, identity, target_identity) is not None
    # 作废时刻为空这一条 ERPNext 这边不筛，取回来在程序里筛，再截前 101 张。
    rows = [row for row in await list_decisions(
        agent_name=original.agent_name, record_type=original.record_type, source_kind="wechat",
        source_ids=[ref.split(":", 1)[1] for ref in refs], states=("current", "review_pending"),
    ) if row.invalidated_at is None][:101]
    if len(rows) > 100:
        raise BusinessAgentSourceCorrectionError("source_correction_candidate_scope_too_large")
    matches = []
    for row in rows:
        payload = decision_row_payload(row)
        command = payload.get("owner_command") or {}
        evidence = command.get("evidence") or {}
        # A previous answer/correction is not another source inference.
        if any(evidence.get(key) for key in (
            "human_override", "answered_review_resolution", "agent_correction", "source_correction",
        )) or tuple(command.get("source_refs") or ()) != refs:
            continue
        new_hashes, new_version, new_manifest = await load_source_cluster_experience_manifest(
            db, agent_name=row.agent_name, decision_id=row.decision_id, source_refs=refs)
        if (new_version != version or new_hashes != hashes or not new_manifest
                or complete_parts(new_manifest) != original_parts):
            continue
        normalized = formal_identity_command(payload)
        if await same_object(normalized, old_identity):
            matches.append((row, normalized, payload))
    if len(matches) != 1:
        raise BusinessAgentSourceCorrectionError("source_correction_candidate_not_unique")
    selected, source_command, source_payload = matches[0]
    selected_identity = await identity_payload(formal_identity_command(source_payload))
    old_rows = await list_wechat_reviews(
        source_ids=[int(ref.split(":", 1)[1]) for ref in refs],
        types=(original.record_type,), statuses=("pending",),
    )
    reverse_matches = []
    for row in old_rows:
        try:
            projection = json.loads(row.suggested_data_json or "{}")
        except (TypeError, ValueError):
            continue
        decision = await get_decision(str(projection.get("decision_id") or ""))
        # A replay may already have replaced the Review's Decision. Its own
        # current inference is still a source candidate and the same Review
        # must participate in the reverse uniqueness proof.
        if decision is None or (decision.decision_id == selected.decision_id
                                and selected.decision_id != original.decision_id):
            continue
        command = decision_row_payload(decision).get("owner_command") or {}
        old_hashes, old_version, old_manifest = await load_source_cluster_experience_manifest(
            db, agent_name=decision.agent_name, decision_id=decision.decision_id,
            source_refs=tuple(command.get("source_refs") or ()))
        if (old_version == version and old_hashes == hashes and complete_parts(old_manifest) == original_parts
                and await same_object(formal_identity_command(decision_row_payload(decision)), selected_identity)):
            reverse_matches.append(decision.decision_id)
    if reverse_matches != [original.decision_id]:
        raise BusinessAgentSourceCorrectionError("source_correction_original_object_not_unique")
    baseline = deepcopy(formal_identity_command(original_payload))
    baseline["evidence"] = deepcopy(source_command.get("evidence") or {})
    baseline["formal_context"] = deepcopy(source_command.get("formal_context") or [])
    baseline["evidence"]["correction_original_authority"] = {
        "authority": "same_source_persisted_decision",
        "original_decision_id": original.decision_id,
        "source_decision_id": selected.decision_id,
        "source_command_hash": source_command.get("command_hash"),
        "source_identity_hash_version": version,
        "source_hashes": hashes,
        "manifest_hash": manifest.get("manifest_hash"),
    }
    source_facts = deepcopy(source_command["payload"])
    source_facts["business_date"] = source_command["business_date"]
    candidate = compile_human_review_edit(
        agent_name=original.agent_name, record_type=original.record_type,
        business_date=source_command["business_date"], source_key=original.source_key,
        source_refs=refs, original_command=baseline,
        edited_payload=source_facts, reviewer=reviewer,
        override_kind="source_correction",
    )
    from .record_contract import SOURCE_RISKS
    # Owner risks are recomputed against the combined command below. Source
    # uncertainties remain independent of the old answer and cannot be lost.
    candidate = replace(candidate, business_risks=tuple(
        risk for risk in source_payload.get("business_risks") or () if risk.get("code") in SOURCE_RISKS))
    return candidate, source_payload


async def exact_source_owner_commands(
    db: AsyncSession,
    *,
    message_id: int,
    agent_name: str,
    record_type: str | None = None,
    require_verified_readback: bool = False,
) -> list[dict[str, Any]]:
    # A consumed multi-source command owns every explicitly listed source,
    # including attachments whose ID differs from the canonical source_id.
    # 决定内容里带这个来源（ERPNext 按文字包含先缩小；是不是真在 owner_command.source_refs 里，下面逐张核）。
    expected_ref = f"wechat:{message_id}"
    rows = await list_decisions(
        source_kind="wechat", agent_name=agent_name, action="write", state="consumed",
        record_type=record_type or None, json_contains=json.dumps(expected_ref), newest_first=True,
    )
    commands: list[dict[str, Any]] = []
    for row in rows:
        decision = decision_row_payload(row)
        if require_verified_readback:
            from .business_agent_terminal_state_service import verified_consumed_owner_decision

            if not verified_consumed_owner_decision({**decision, "state": row.state}):
                continue
        command = decision.get("owner_command")
        if not isinstance(command, dict):
            continue
        if expected_ref not in {
            str(item) for item in command.get("source_refs") or []
        }:
            continue
        if not isinstance(command.get("payload"), dict):
            continue
        result = deepcopy(command)
        evidence = result.setdefault("evidence", {})
        if isinstance(evidence, dict):
            evidence["correction_original_authority"] = {
                "authority": "exact_prior_consumed_decision",
                "decision_id": str(row.decision_id),
            }
            if require_verified_readback:
                evidence["correction_original_authority"]["documents"] = (
                    (decision["readback"].get("owner_result") or {}).get("documents") or []
                )
        commands.append(result)
    return commands
