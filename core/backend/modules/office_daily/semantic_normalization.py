"""Office report page preparation, privacy and exclusivity rules."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from backend.modules.platform.agent_runtime.public import (
    append_semantic_root_note as _append_semantic_root_note,
    fact_text,
)


OFFICE_DAILY_ALLOWED_MODEL_FIELDS = {"business_date", "page_title"}

OFFICE_DAILY_ARCHIVE_PURPOSE = "归档办公室日报原图；正文不读取。"

def _sanitize_office_daily_candidates(
    semantic_payload: dict[str, Any],
    *,
    preserve_server_notes: bool = False,
) -> None:
    """Remove report-body model output before compiler, Owner, or persistence.

    The archive contract permits only page identity and date observations from
    the image.  This sanitizer is intentionally deterministic so an unexpected
    model field cannot become a technical retry loop or leak into a Decision.
    """

    office_sources: set[str] = set()
    page_titles: dict[str, str] = {}
    for candidate in semantic_payload.get("candidates") or []:
        if (
            not isinstance(candidate, dict)
            or candidate.get("record_type") != "office_daily_report"
        ):
            continue
        source_refs = [
            str(item)
            for item in candidate.get("source_refs") or []
            if str(item)
        ]
        office_sources.update(source_refs)
        candidate["business_purpose"] = OFFICE_DAILY_ARCHIVE_PURPOSE
        facts = candidate.get("facts") or {}
        candidate["facts"] = {
            "notes": None,
            **{field: value for field, value in facts.items() if field in OFFICE_DAILY_ALLOWED_MODEL_FIELDS
               or (preserve_server_notes and field == "notes" and fact_text(facts, "notes").startswith("页面角色排他："))},
        }
        candidate["evidence"] = [
            deepcopy(evidence)
            for evidence in candidate.get("evidence") or []
            if isinstance(evidence, dict)
            and str(evidence.get("field") or "").rsplit(".", 1)[-1]
            in OFFICE_DAILY_ALLOWED_MODEL_FIELDS
        ]
        candidate["uncertainties"] = [
            deepcopy(uncertainty)
            for uncertainty in candidate.get("uncertainties") or []
            if isinstance(uncertainty, dict)
            and str(uncertainty.get("field") or "").rsplit(".", 1)[-1]
            in OFFICE_DAILY_ALLOWED_MODEL_FIELDS
        ]
        title = fact_text(candidate["facts"], "page_title")
        for source_ref in source_refs:
            if title:
                page_titles[source_ref] = title

    if not office_sources:
        return
    for coverage in semantic_payload.get("source_coverage") or []:
        if not isinstance(coverage, dict):
            continue
        source_ref = str(coverage.get("source_ref") or "")
        if source_ref not in office_sources:
            continue
        title = page_titles.get(source_ref) or "办公室日报"
        coverage["reason"] = f"已确认{title}页面；正文不读取，仅归档日期和原图。"

def _enforce_page_role_exclusivity(
    semantic_payload: dict[str, Any],
) -> None:
    """Keep an archival office daily page from becoming duplicate events.

    The established office contract treats a recurring daily-report image as
    one page-level archival fact.  Rows inside that image are not independent
    inventory, shipment, or return sources.  When Terra nevertheless emits
    both shapes, retain the page candidate, record exactly what was suppressed
    in its notes, and leave candidates that cite any independent source alone.
    """

    candidates = [
        candidate
        for candidate in semantic_payload.get("candidates") or []
        if isinstance(candidate, dict)
    ]
    office_candidates = [
        candidate
        for candidate in candidates
        if candidate.get("record_type") == "office_daily_report"
    ]
    office_sources = {
        str(source_ref)
        for candidate in office_candidates
        for source_ref in candidate.get("source_refs") or []
        if str(source_ref)
    }
    if not office_sources:
        return
    retained: list[dict[str, Any]] = []
    for candidate in candidates:
        if candidate.get("record_type") == "office_daily_report":
            retained.append(candidate)
            continue
        source_refs = {
            str(source_ref)
            for source_ref in candidate.get("source_refs") or []
            if str(source_ref)
        }
        if not source_refs or not source_refs.issubset(office_sources):
            retained.append(candidate)
            continue
        candidate_ref = str(candidate.get("candidate_ref") or "candidate")
        record_type = str(candidate.get("record_type") or "unknown")
        for office_candidate in office_candidates:
            page_sources = {
                str(source_ref)
                for source_ref in office_candidate.get("source_refs") or []
                if str(source_ref)
            }
            if source_refs.issubset(page_sources):
                _append_semantic_root_note(
                    office_candidate,
                    "页面角色排他：仅归档办公室日报，未重复生成正文候选 "
                    f"{candidate_ref} ({record_type})。",
                )
    semantic_payload["candidates"] = retained

def prepare_office_daily_semantic_payload(
    semantic_payload: dict[str, Any],
    *,
    agent_name: str,
    source_catalog: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Return a safe Trade-only payload for sales-group office daily pages."""

    prepared = deepcopy(semantic_payload)
    if agent_name != "trade-ledger-agent":
        return prepared
    source_groups = {
        str(source.get("group_name") or "").strip()
        for source in source_catalog.values()
        if str(source.get("group_name") or "").strip()
    }
    from .office_daily_report_service import office_daily_report_group_name

    if source_groups and source_groups != {office_daily_report_group_name()}:
        return prepared
    _sanitize_office_daily_candidates(prepared)
    _enforce_page_role_exclusivity(prepared)
    _sanitize_office_daily_candidates(
        prepared,
        preserve_server_notes=True,
    )
    return prepared

def _normalize_office_daily_semantics(
    candidate: dict[str, Any],
    *,
    business_date: str,
) -> None:
    if str(candidate.get("record_type") or "") != "office_daily_report":
        return
    date_value = fact_text(candidate.get("facts") or {}, "business_date")
    retained: list[dict[str, Any]] = []
    for uncertainty in candidate.get("uncertainties") or []:
        if (
            not date_value
            and isinstance(uncertainty, dict)
            and uncertainty.get("kind") == "missing_source"
            and uncertainty.get("field") == "business_date"
        ):
            detail = str(uncertainty.get("detail") or "").strip()
            if detail:
                _append_semantic_root_note(candidate, detail)
            continue
        if isinstance(uncertainty, dict):
            retained.append(deepcopy(uncertainty))
    candidate["uncertainties"] = retained
