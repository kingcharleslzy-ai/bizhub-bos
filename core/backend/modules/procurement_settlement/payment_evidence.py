"""付款凭证：认供应方、凭据要求、疑问整理。各企业同一套，写账在 :mod:`.trade_ledger_apply`。"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.modules.master_data.public import TradeMasterDataError, chosen_party, resolve_reference


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def payment_evidence_requirements(payment_method: object) -> tuple[str, bool]:
    """Return the Agent payment method and whether it is a bank transfer."""
    if payment_method == "cash" or settings.generic_runtime and payment_method == "现金":
        return "cash", False
    if payment_method in (None, "", "unknown"):
        # A supplier's receipt confirmation proves payment without asserting
        # a bank transfer or inventing a bank transaction reference.
        return "unknown", False
    # 通用版写的是账本“付款方式”的名字，原样记；以前除了现金一律当转账，微信付的也从银行户出（#4795）。
    return str(payment_method) if settings.generic_runtime else "bank_transfer", True


def payment_evidence_fields(
    payment_method: object, required_fields: tuple[str, ...],
) -> tuple[str, ...]:
    """Resolve method-dependent evidence without duplicating the record schema."""
    # 凭证号从不必填：微信、支付宝的转账截图多半没有流水号，没有就由账本按凭证自动填一个，
    # 防重靠“同供应方、同金额、日子挨着”那道核对（#4795；没回单号也照记是所有者 12-10 定的）。
    # A stated cash method must be evidenced; an unstated method stays unknown.
    return tuple(
        "payment_method" if field == "reference_no" and payment_method == "cash" else field
        for field in required_fields if (field != "reference_no" or payment_method == "cash") and not (field == "payer_name" and settings.generic_runtime)
    )




async def payment_source_day(message_id):
    """恢复同一来源已入账付款的日期，供读单重放沿用。"""
    from .erpnext_ledger import Ledger, payment_identity

    ledger = Ledger.open()
    try:
        payment = await ledger.current("Payment Entry", payment_identity("msg", str(message_id)))
        if payment is None:
            return None
        doc = await ledger.erp.get("Payment Entry", payment["name"])
        return date.fromisoformat(str(doc["posting_date"])[:10])
    finally:
        await ledger.close()


async def structure_payment_evidence(
    db: AsyncSession,
    *,
    payload: dict[str, Any],
    source_scope: str,
) -> dict[str, Any]:
    """Resolve an outbound supplier-payment voucher without booking payment."""

    supplier = await resolve_reference(
        db,
        payload=payload,
        domain="party",
        raw_text=_text(
            payload.get("supplier_name")
            or payload.get("payee_name")
            or payload.get("supplier")
        ),
        explicit_id=payload.get("supplier_party_id") or None,
        selected=None if payload.get("supplier_party_id") else await chosen_party(
            db, payload.get("supplier_code"), doctype="Supplier", field="supplier_code"),
        role="supplier",
        source_scope=source_scope,
        risk_field="supplier_name",
    )
    material = None
    if _text(payload.get("item_name")) or payload.get(
        "material_item_id"
    ) not in (None, ""):
        try:
            material = await resolve_reference(
                db,
                payload=payload,
                domain="material",
                raw_text=_text(payload.get("item_name")),
                explicit_id=payload.get("material_item_id"),
                source_scope=source_scope,
            )
        except TradeMasterDataError:
            # A bank receipt proves the supplier payment independently of its
            # later allocation to a purchase.  Preserve the visible material
            # wording, but do not turn an absent/ambiguous material master into
            # a blocker for recording the payment itself.
            pass
    unit = None
    if _text(payload.get("unit")) or payload.get("quantity_unit_id") not in (
        None,
        "",
    ):
        unit = await resolve_reference(
            db,
            payload=payload,
            domain="unit",
            raw_text=_text(payload.get("unit")),
            explicit_id=payload.get("quantity_unit_id"),
            source_scope=source_scope,
        )
    payload.update(
        {
            "supplier_party_id": supplier.entity_id,
            "supplier_canonical_name": supplier.label,
            "material_item_id": material.entity_id if material else None,
            "material_canonical_name": material.label if material else None,
            "quantity_unit_id": unit.entity_id if unit else None,
            "quantity_unit_code": unit.label if unit else None,
            "master_data_status": "resolved",
        }
    )
    return payload


def payment_uncertainties_without_purchase_questions(
    *,
    candidate: Any,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], ...]:
    """Drop purchase-relation questions inapplicable to non-writing evidence.

    Expense payees are source literals, not supplier master identities, so
    their relation_ambiguous supplier/item questions are dropped; for every
    payment evidence, item_name/material_item_id/related_procurement
    uncertainties are dropped outright because this evidence never writes
    those fields.  Unique formal supplier/procurement closure of ``notes``
    lives in the generic relation-resolution registry.
    """

    if candidate.record_type != "procurement_payment_evidence":
        return candidate.uncertainties
    _, bank_transfer = payment_evidence_requirements(payload.get("payment_method"))
    # 转账凭证上本来就没号的不问；有号但看不清的照问，问来的号能和银行流水对上。
    uncertainties = tuple(u for u in candidate.uncertainties if not (
        not payload.get("reference_no")
        and u.get("field") == "reference_no"
        and u.get("kind") in ({"missing_source"} if bank_transfer else {"unreadable", "missing_source"})
    ))
    if payload.get("business_classification") == "expense":
        # Expense payees are source literals, not supplier master identities.
        # Keep unreadable/conflicting receipt fields; only purchase-relation
        # questions are inapplicable to this non-writing evidence.
        return tuple(
            uncertainty
            for uncertainty in uncertainties
            if not (
                str(uncertainty.get("field") or "")
                in {"supplier_name", "supplier_party_id", "item_name",
                    "material_item_id", "related_procurement"}
                and str(uncertainty.get("kind") or "")
                == "relation_ambiguous"
            )
        )
    return tuple(
        uncertainty
        for uncertainty in uncertainties
        if str(uncertainty.get("field") or "")
        not in {"item_name", "material_item_id", "related_procurement"}
    )
