"""后到明细并进已有待审单时，合并两边来源证据。"""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .business_agent_semantic_compiler import SemanticCandidateFailure
from .business_agent_typed_command_compiler import CompiledCandidateV1


@dataclass(frozen=True)
class SemanticCorrectionCompileResult:
    candidates: tuple[CompiledCandidateV1, ...]
    failures: tuple[SemanticCandidateFailure, ...]
    absorbed_candidate_refs: tuple[str, ...] = ()


def _stable_value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _merge_correction_source_evidence(
    original_command: dict[str, Any],
    current_candidate: CompiledCandidateV1,
) -> dict[str, Any]:
    merged = deepcopy(original_command)
    merged_evidence = merged.setdefault("evidence", {})
    current_evidence = current_candidate.command.get("evidence")
    if not isinstance(merged_evidence, dict) or not isinstance(
        current_evidence, dict
    ):
        return merged
    merged_catalog = merged_evidence.setdefault("source_catalog", {})
    if isinstance(merged_catalog, dict):
        for source_ref, item in (
            current_evidence.get("source_catalog") or {}
        ).items():
            if isinstance(item, dict):
                merged_catalog[str(source_ref)] = deepcopy(item)
    field_evidence = [
        deepcopy(item)
        for item in merged_evidence.get("field_evidence") or []
        if isinstance(item, dict)
    ]
    existing = {_stable_value(item) for item in field_evidence}
    for item in current_evidence.get("field_evidence") or []:
        if not isinstance(item, dict) or _stable_value(item) in existing:
            continue
        field_evidence.append(deepcopy(item))
        existing.add(_stable_value(item))
    merged_evidence["field_evidence"] = field_evidence
    current_visual = current_evidence.get("visual_verification")
    if isinstance(current_visual, dict):
        merged_visual = merged_evidence.setdefault(
            "visual_verification", {}
        )
        if isinstance(merged_visual, dict):
            merged_reads = [
                deepcopy(item)
                for item in merged_visual.get("blind_reads") or []
                if isinstance(item, dict)
            ]
            existing_reads = {_stable_value(item) for item in merged_reads}
            for item in current_visual.get("blind_reads") or []:
                if (
                    not isinstance(item, dict)
                    or _stable_value(item) in existing_reads
                ):
                    continue
                merged_reads.append(deepcopy(item))
                existing_reads.add(_stable_value(item))
            merged_visual["blind_reads"] = merged_reads
            merged_visual["schema_version"] = current_visual.get(
                "schema_version"
            ) or merged_visual.get("schema_version")
    return merged
