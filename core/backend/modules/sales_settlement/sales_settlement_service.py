"""Formal sales invoice owner and unified sales settlement projection."""

from __future__ import annotations

from .policy import settlement_policy as _policy

from backend.kernel.runtime.public import DecimalSpec, canonical_invoice_number, quantize_decimal
from decimal import ROUND_HALF_EVEN
from inspect import isawaitable


from decimal import Decimal, InvalidOperation
from typing import Any

from .sales_allocation_amendment_service import parse_sales_money


RATE_SPEC_EVEN = DecimalSpec("sales_settlement_service_rate_spec_even", 6, rounding=ROUND_HALF_EVEN, signed_zero=True)
class SalesSettlementError(ValueError):
    def __init__(self, message: str = "", *, risk_code: str | None = None) -> None:
        super().__init__(message)
        # 写入程序自报的审核原因，接住异常转成结果的地方原样带出（不再按错误字眼归类）。
        self.risk_code = risk_code


def _money(value: Any, *, field: str, allow_zero: bool = False) -> Decimal:
    return parse_sales_money(
        value,
        field=field,
        error_type=SalesSettlementError,
        allow_zero=allow_zero,
    )




def _rate(value: Any) -> Decimal:
    try:
        parsed = quantize_decimal(Decimal(str(value)), RATE_SPEC_EVEN)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise SalesSettlementError("invoice_tax_rate_invalid") from exc
    if parsed is None or not parsed.is_finite() or parsed < 0 or parsed > 1:
        raise SalesSettlementError("invoice_tax_rate_invalid")
    return parsed


def normalize_invoice_number(value: Any) -> str:
    normalized = canonical_invoice_number(value)
    if normalized is None:
        raise SalesSettlementError("invoice_number_invalid")
    return normalized


async def resolve_own_company_identity(value: Any, tax_id: Any = "") -> tuple[str, str]:
    company = _policy().match_own_company(tax_id, value)
    if isawaitable(company):
        company = await company
    if company is None:
        raise SalesSettlementError("invoice_issuer_is_not_own_company", risk_code="business_direction_conflict")
    return company.canonical_name, company.tax_id
