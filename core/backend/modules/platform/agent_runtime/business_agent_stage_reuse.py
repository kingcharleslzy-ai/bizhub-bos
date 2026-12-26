"""Safe hydration of persisted Terra and Sol stages for precise retries."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from .business_agent_semantic_contract import SEMANTIC_RUNTIME_VERSION
from .business_agent_semantic_inference import SemanticClusterInferenceResult
from .business_agent_source_cluster_service import SourceClusterClaim
from .simple_reader import records_to_semantic_payload


def reused_inference_result(
    claim: SourceClusterClaim,
    *,
    model: str,
    expected_part_refs: tuple[str, ...],
) -> SemanticClusterInferenceResult | None:
    payload = getattr(claim, "reused_result", None)
    if getattr(claim, "reuse_mode", "full_inference") not in {"visual_only", "deterministic_only"} or not isinstance(
        payload, dict
    ):
        return None
    return inference_from_checkpoint(payload, model=model, expected_part_refs=expected_part_refs)


def inference_from_checkpoint(
    payload: dict[str, Any], *, model: str, expected_part_refs: tuple[str, ...],
) -> SemanticClusterInferenceResult | None:
    semantic_candidates = payload.get("semantic_candidates")
    processed_part_refs = tuple(
        str(item) for item in payload.get("processed_part_refs") or ()
    )
    if not isinstance(semantic_candidates, dict) or set(processed_part_refs) != set(
        expected_part_refs
    ):
        return None
    # Older completed batches recorded the reader version in their inference trace.
    stored_tools = payload.get("tool_bundle")
    trace = payload.get("inference_tool_trace")
    trace = trace if isinstance(trace, dict) else {}
    if not isinstance(stored_tools, dict):
        stored_tools = {}
    simple_trace = trace.get("simple_reader") or stored_tools.get("simple_reader")
    simple_trace = simple_trace if isinstance(simple_trace, dict) else {}
    runtime_version = str(payload.get("inference_runtime_version") or simple_trace.get("version") or SEMANTIC_RUNTIME_VERSION)
    records = simple_trace.get("records")
    if isinstance(records, list):
        # 断点只认模型的原始交单，候选每次从它重算：存下的候选是当时版本整理的，格式一改就接不上（#4721）。
        coverage = semantic_candidates["source_coverage"]
        semantic_candidates = records_to_semantic_payload(
            agent_name=semantic_candidates["agent_name"], records=records,
            not_recorded=simple_trace.get("not_recorded") or [],
            manifest=SimpleNamespace(
                business_date=semantic_candidates["business_date"],
                source_refs=[item["source_ref"] for item in coverage],
                parts=[SimpleNamespace(source_ref=item["source_ref"], is_image=item.get("source_form") == "physical_photo")
                       for item in coverage]))
    elif semantic_candidates.get("candidates"):
        return None  # 没存原始交单的旧读数：重读，不硬整。
    return SemanticClusterInferenceResult(
        semantic_candidates=semantic_candidates,
        tool_bundle=trace if trace.get("simple_reader") else stored_tools or None,
        model=str(payload.get("inference_model") or model),
        usage={"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0},
        call_usages=(),
        model_call_count=0,
        context_call_count=0,
        window_results=tuple(
            dict(item)
            for item in payload.get("window_results") or ()
            if isinstance(item, dict)
        ),
        technical_failures=tuple(dict(item) for item in payload.get("inference_failures") or () if isinstance(item, dict)),
        stage_results=tuple(dict(item) for item in payload.get("stage_results") or () if isinstance(item, dict)),
        runtime_version=runtime_version,
        processed_part_refs=processed_part_refs,
        historical_context_groups=tuple(
            dict(item)
            for item in payload.get("historical_context_groups") or ()
            if isinstance(item, dict)
        ),
    )
