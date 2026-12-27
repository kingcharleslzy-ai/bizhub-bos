"""Customer-neutral candidate matching rules.

Pure functions only: no service or customer imports, no SQL, no customer
constants. Callers inject their own text normalizer.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable


def normalize_identity(value: object) -> str:
    """Name identity key: NFKC, every whitespace removed, case folded."""

    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).casefold()


def match_score(
    query: str,
    candidate: str,
    *,
    exact_score: float,
    contains_score: float,
    normalize: Callable[[str | None], str],
) -> float:
    normalized = normalize(candidate)
    if not query or not normalized:
        return 0
    if normalized == query:
        return exact_score
    if query in normalized or normalized in query:
        return contains_score
    return 0


def candidate_payload(
    *,
    domain: str,
    entity_id: int | str,
    label: str,
    status: str,
    method: str,
    matched: str,
    score: float,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "canonical_ref": f"{domain}:{entity_id}",
        "domain": domain,
        "entity_id": entity_id,
        "canonical_label": label,
        "status": status,
        "match_method": method,
        "matched_text": matched,
        "score": score,
        "attributes": attributes or {},
    }
