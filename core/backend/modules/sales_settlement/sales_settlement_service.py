"""销售结算共用的几样：收付两头认往来方、认本公司、发票号的写法。"""

from __future__ import annotations

from inspect import isawaitable
from typing import Any

from backend.kernel.runtime.public import canonical_invoice_number

from .policy import settlement_policy as _policy


class SalesSettlementError(ValueError):
    def __init__(self, message: str = "", *, risk_code: str | None = None) -> None:
        super().__init__(message)
        # 写入程序自报的审核原因，接住异常转成结果的地方原样带出（不再按错误字眼归类）。
        self.risk_code = risk_code


async def structure_payment_party(db, *, payload: dict[str, Any], source_scope: str) -> dict[str, Any]:
    """认准这笔钱是哪家客户付来的、付给哪家供应方；认不准停下问，不自己建。"""
    from backend.modules.master_data.public import chosen_party, resolve_reference

    role, names = ("customer", ("customer_name", "payer_name")) if "customer_name" in payload else ("supplier", ("supplier_name", "payee_name"))
    known = payload.get(f"{role}_party_id") or None
    party = await resolve_reference(
        db, payload=payload, domain="party", raw_text=" ".join(next((str(payload[name]) for name in names if payload.get(name)), "").split()),
        explicit_id=known, role=role, source_scope=source_scope, risk_field=f"{role}_name",
        selected=None if known else await chosen_party(db, payload.get(f"{role}_code"), doctype=role.title(), field=f"{role}_code"))
    payload.update({f"{role}_party_id": party.entity_id, f"{role}_canonical_name": party.label, "master_data_status": "resolved"})
    return payload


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
