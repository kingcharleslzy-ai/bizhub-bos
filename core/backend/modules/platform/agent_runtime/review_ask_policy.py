"""Which compiled doubts still ask a human (the three ask classes).

A Review is created only for (1) a key value that is unreadable, missing or
read inconsistently, (2) a contradiction with or duplicate of an existing
formal record, or (3) something the system does not know yet.  Each Review
risk code belongs to exactly one of those classes (``REVIEW_ASK_CLASSES``).
"""

from __future__ import annotations

from typing import Any

from .business_agent_registry import REVIEW_ASK_CLASSES, review_ask_class

# The ask-class order shown to humans: what to read, then what disagrees with
# the books, then what is new.
ASK_CLASS_ORDER = tuple(REVIEW_ASK_CLASSES)

def ask_class_zh(code: Any) -> str | None:
    ask_class = review_ask_class(str(code or ""))
    return REVIEW_ASK_CLASSES.get(ask_class) if ask_class else None


def ask_class_rank(ask_class: Any) -> int:
    return (
        ASK_CLASS_ORDER.index(ask_class)
        if ask_class in ASK_CLASS_ORDER
        else len(ASK_CLASS_ORDER)
    )


def order_by_ask_class(risks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stable order: unclear values first, then record conflicts, then new."""

    return sorted(
        risks,
        key=lambda risk: ask_class_rank(review_ask_class(str(risk.get("code") or ""))),
    )
