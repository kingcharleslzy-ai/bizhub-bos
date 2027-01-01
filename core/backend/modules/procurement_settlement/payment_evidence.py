"""付款凭证：凭据要求、疑问整理。各企业同一套，写账在 :mod:`.native_payments`。"""

from __future__ import annotations

from typing import Any


def payment_evidence_requirements(payment_method: object) -> tuple[str, bool]:
    """付款方式，和这笔钱是不是走账户付的（走账户的才核流水号）。"""
    if payment_method in ("cash", "现金"):
        return "cash", False
    if payment_method in (None, "", "unknown"):
        # A supplier's receipt confirmation proves payment without asserting
        # a bank transfer or inventing a bank transaction reference.
        return "unknown", False
    # 写的是哪种就记哪种；以前除了现金一律当转账，微信付的也从银行户出（#4795），开承兑付的也写成转账。
    return str(payment_method), True


def payment_evidence_fields(
    _payment_method: object, required_fields: tuple[str, ...],
) -> tuple[str, ...]:
    # 凭证号从不必填：微信、支付宝的转账截图多半没有流水号，没有就由账本按凭证自动填一个，
    # 防重靠“同供应方、同金额、日子挨着”那道核对（#4795；没回单号也照记是所有者 12-10 定的）。
    # 没印付款方的到写账时再认：一家公司一本账就是本公司付的，认不出是哪家的那里停下问。
    return tuple(field for field in required_fields if field not in ("payer_name", "reference_no"))


def payment_uncertainties_without_purchase_questions(
    *,
    candidate: Any,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], ...]:
    """Drop purchase-relation questions inapplicable to non-writing evidence.

    Expense payees are source literals, not supplier master identities, so
    their relation_ambiguous supplier/item questions are dropped; for every
    payment evidence, item_name/material_item_id/related_procurement/original
    uncertainties are dropped outright: an unknown bill is hung by date, not asked.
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
                    "material_item_id", "related_procurement", "original"}
                and str(uncertainty.get("kind") or "")
                == "relation_ambiguous"
            )
        )
    return tuple(
        uncertainty
        for uncertainty in uncertainties
        if str(uncertainty.get("field") or "")
        not in {"item_name", "material_item_id", "related_procurement", "original"}
    )
