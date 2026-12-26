"""Formal procurement invoices, supplier payments, and invoice-line reconciliation."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_HALF_EVEN
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import DecimalSpec, canonical_invoice_number, quantize_decimal
from backend.modules.master_data.public import entity_record
from backend.modules.master_data.public import normalize_identity as normalize_master_text
from .policy import procurement_settlement_policy as _policy

_NUMERIC_SCALE_2_EVEN = DecimalSpec("scale_2", 2, rounding=ROUND_HALF_EVEN, signed_zero=True)
_NUMERIC_SCALE_2_UP = DecimalSpec("scale_2", 2, rounding=ROUND_HALF_UP, signed_zero=True)


TAX_CLASSIFICATION_PREFIX_RE = re.compile(r"^(?:\*[^*]+\*)+")


def _procurement_unit_word_lists() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Inner/package word lists for the three regexes below.

    Always the reviewed constants in ``master_data_extensions``
    (``_REVIEWED_INNER_UNITS``/``_REVIEWED_PACKAGE_UNITS``, byte-for-byte in
    their declared order). These are a *parsing* vocabulary -- which strings a
    workshop note may use as an inner/package unit -- not the unit table's
    dimension classification. Deriving them from the published
    ``measurement_units`` snapshot (W4b-B, retired 2026-09-19) broke live
    procurement amount checks once PR-b0 warmed the snapshot up: the table's
    pre-existing rows are authoritative, and there "卷"/"桶" resolve to
    ``material-*`` codes under ``dimension="material_package"``, so they fell
    out of the package group and "100米一卷" stopped matching. The snapshot
    keeps serving canonicalization/factors elsewhere; it never feeds these
    regexes again.
    """

    return _policy().unit_word_lists()


_PROCUREMENT_PACKAGE_REGEX_CACHE: dict[str, tuple[re.Pattern, re.Pattern, re.Pattern]] = {}


def _procurement_package_regexes() -> tuple[re.Pattern, re.Pattern, re.Pattern]:
    """Compile the forward/reverse/price-basis regexes, cached by exact word lists.

    Template bytes and ``re.IGNORECASE`` are byte-for-byte the same as the
    retired module-level constants; only which words populate
    ``inner``/``outer`` is now call-time (see ``_procurement_unit_word_lists``).
    """

    inner, package = _procurement_unit_word_lists()
    cache_key = "|".join(inner) + "##" + "|".join(package)
    cached = _PROCUREMENT_PACKAGE_REGEX_CACHE.get(cache_key)
    if cached is not None:
        return cached
    forward_re = re.compile(
        rf"(?P<factor>[0-9]+(?:\.[0-9]+)?)\s*"
        rf"(?P<inner>{'|'.join(inner)})\s*"
        rf"(?:[/／]|每|一)\s*(?P<outer>{'|'.join(package)})",
        re.IGNORECASE,
    )
    reverse_re = re.compile(
        rf"(?:每|一)\s*(?P<outer>{'|'.join(package)})\s*"
        rf"(?:含|装)?\s*(?P<factor>[0-9]+(?:\.[0-9]+)?)\s*"
        rf"(?P<inner>{'|'.join(inner)})",
        re.IGNORECASE,
    )
    price_basis_re = re.compile(
        rf"(?:[/／]|每)\s*(?P<unit>{'|'.join(inner)})",
        re.IGNORECASE,
    )
    compiled = (forward_re, reverse_re, price_basis_re)
    # A single-entry cache: the snapshot changes at most once per apply, so
    # there is never a reason to keep more than the current word lists' regex.
    _PROCUREMENT_PACKAGE_REGEX_CACHE.clear()
    _PROCUREMENT_PACKAGE_REGEX_CACHE[cache_key] = compiled
    return compiled


class ProcurementSettlementError(ValueError):
    """A procurement settlement operation failed a formal owner gate."""


def _signed_money(value: Any, *, field: str, allow_zero: bool = False) -> Decimal:
    try:
        parsed = quantize_decimal(Decimal(str(value)), _NUMERIC_SCALE_2_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ProcurementSettlementError(f"{field}_invalid") from exc
    if parsed is None or (parsed == 0 and not allow_zero):
        raise ProcurementSettlementError(f"{field}_must_be_nonzero")
    return parsed


parse_procurement_signed_money = _signed_money


def _normalized_procurement_unit(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or "")).strip().casefold()
    # Master Data owns confirmed unit equivalence. Unknown spellings remain
    # distinct; this does not add package syntax or infer conversions.
    return _policy().unit_code(normalized) or normalized


# ------------------------------------------------------------------ 通用结算写入（迁移第 3 步）
# 分摊、冲销经通用采购的写入原语在本会话事务里落到标准表；企业模块只提供采购行事实
# （采购行金额、供应方是否已确认）和企业专属的拦截（税票作废、来源供应方匹配）。


def procurement_amount_candidates(
    *,
    unit_price: Any,
    quantity: Any,
    quantity_unit: Any,
    notes: Any = "",
    price_expression: Any = "",
) -> tuple[Decimal, ...]:
    """Return only unit-compatible amount candidates for one procurement row.

    The direct candidate covers price and quantity expressed in the same unit:
    a price expression whose basis is another unit (``11元/米`` against 卷)
    never yields price × quantity.  A package candidate is added only when the
    source notes declare an exact inner-unit/package conversion such as
    ``100米一卷`` or ``每箱装20瓶``, and its inner unit must match that basis.
    No compatible candidate means the source does not close the amount.
    """

    try:
        price = Decimal(str(unit_price))
        purchase_quantity = Decimal(str(quantity))
    except (InvalidOperation, TypeError, ValueError):
        return ()
    if not price.is_finite() or not purchase_quantity.is_finite():
        return ()

    quantity_unit_normalized = _normalized_procurement_unit(quantity_unit)
    evidence_text = unicodedata.normalize(
        "NFKC",
        f"{notes or ''} {price_expression or ''}",
    )
    forward_re, reverse_re, price_basis_re = _procurement_package_regexes()
    basis_match = price_basis_re.search(
        unicodedata.normalize("NFKC", str(price_expression or ""))
    )
    price_basis = (
        _normalized_procurement_unit(basis_match.group("unit"))
        if basis_match
        else ""
    )
    candidates = [price * purchase_quantity] if not price_basis or price_basis == quantity_unit_normalized else []
    for pattern in (forward_re, reverse_re):
        for match in pattern.finditer(evidence_text):
            outer_unit = _normalized_procurement_unit(match.group("outer"))
            inner_unit = _normalized_procurement_unit(match.group("inner"))
            if outer_unit != quantity_unit_normalized:
                continue
            if price_basis and price_basis != inner_unit:
                continue
            factor = Decimal(match.group("factor"))
            if factor <= 0:
                continue
            candidate = price * purchase_quantity * factor
            if candidate not in candidates:
                candidates.append(candidate)
    return tuple(candidates)


def normalize_procurement_invoice_number(value: Any, *, allow_empty: bool = False) -> str:
    normalized = canonical_invoice_number(value)
    if normalized is not None:
        return normalized
    # Nothing invoice-like survives the grammar: with ``allow_empty`` that is an
    # unnumbered invoice, without it an invalid number.
    if allow_empty and not re.search(r"[0-9A-Z]", str(value or "").strip().upper()):
        return f"UNNUMBERED-{uuid4().hex.upper()}"
    raise ProcurementSettlementError("invoice_number_invalid")


def normalize_procurement_payment_reference(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().upper()
    return re.sub(r"\s+", "", text)


def _normalized_item_name(value: Any) -> str:
    raw = TAX_CLASSIFICATION_PREFIX_RE.sub("", str(value or "").strip())
    return normalize_master_text(raw)


def _line_key(invoice_id: int, index: int, item: dict[str, Any]) -> str:
    stable = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(stable.encode("utf-8")).hexdigest()[:16]
    return f"{index}:{digest}"


async def _resolve_material_exact(
    db: AsyncSession, raw_name: Any
) -> tuple[Any | None, str]:
    """发票行品名 → 唯一物料（统一查找：只认完全一致的正式名或已确认写法）。"""

    text = TAX_CLASSIFICATION_PREFIX_RE.sub("", str(raw_name or "").strip())
    found = await _policy().resolve_master_data(db, "material", text)
    if not found.resolved or found.entity_id is None:
        return None, ""
    return await entity_record(db, "material", int(found.entity_id)), found.method


async def _resolve_unit_exact(
    db: AsyncSession, raw_unit: Any
) -> tuple[Any | None, str]:
    """发票行单位 → 唯一计量单位（统一查找：代码、名称或已确认写法完全一致）。"""

    found = await _policy().resolve_master_data(db, "unit", str(raw_unit or "").strip())
    if not found.resolved or found.entity_id is None:
        return None, ""
    return await entity_record(db, "unit", int(found.entity_id)), found.method
