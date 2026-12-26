"""Deterministic Trade policy for customer-order context evidence."""

from __future__ import annotations

import re
from typing import Any

from .business_agent_registry import evidence_field_path


_DOCUMENT_EVIDENCE_RE = re.compile(
    r"(?:\bPURCHASE\s+ORDER\b|客户订单|销售合同)",
    re.IGNORECASE,
)
_PENDING_EVIDENCE_RE = re.compile(
    r"(?:\bCONFIRMED\s+AND\s+ACCEPTED\b|已回传|已确认|已接受|待履约|未发货|未履约)",
    re.IGNORECASE,
)


def _evidence_text(evidence: dict[str, Any]) -> str:
    return " ".join(
        str(evidence.get(key) or "")
        for key in ("raw_value", "raw_text", "visible_text", "region")
    )


def apply_customer_order_context_evidence(
    payload: dict[str, Any],
    field_evidence: list[dict[str, Any]],
) -> None:
    """Project only labelled, readable purchase-order evidence."""

    if any(
        isinstance(evidence, dict)
        and evidence.get("readability") == "readable"
        and evidence_field_path(evidence) == "document_role"
        and _DOCUMENT_EVIDENCE_RE.search(_evidence_text(evidence))
        for evidence in field_evidence
    ):
        payload["document_role"] = "customer_order"


def customer_order_context_closed_fields(
    payload: dict[str, Any],
    field_evidence: list[dict[str, Any]],
) -> set[str]:
    """Return context enums proved by labelled order-source evidence."""

    patterns = {
        "document_role": _DOCUMENT_EVIDENCE_RE,
        "fulfillment_status": _PENDING_EVIDENCE_RE,
    }
    closed: set[str] = set()
    for evidence in field_evidence:
        if not isinstance(evidence, dict) or evidence.get("readability") != "readable":
            continue
        field = evidence_field_path(evidence)
        pattern = patterns.get(field)
        if pattern is not None and pattern.search(_evidence_text(evidence)):
            closed.add(field)
    if payload.get("document_role") != "customer_order":
        closed.discard("document_role")
    if payload.get("fulfillment_status") != "pending_fulfillment":
        closed.discard("fulfillment_status")
    return closed
