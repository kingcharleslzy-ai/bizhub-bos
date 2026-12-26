"""销售发货的跨来源同单判定（业务日期＋客户＋规格＋数量四字段查重），供单据目录的 ``match`` 使用。"""

from __future__ import annotations

from .policy import settlement_policy as _policy


from typing import Any, Mapping


from backend.kernel.runtime.public import ExistingDocumentRule

SALES_BATCH = "sales_batch"
SALES_PAYMENT_ALLOCATION = "sales_payment_allocation"
SALES_INVOICE_ALLOCATION = "sales_invoice_allocation"
# Source of an allocation document: the allocation's own identity (one active
# allocation per payment/invoice and sales order).
ALLOCATION_SOURCE_KIND = "alloc"


def _positive(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _sales_line_key(row: Mapping[str, Any]) -> str | None:
    """客户 + 规格（与旧口径同序：规格 id → 规格族 → 规范文本）+ 非销售的业务用途。

    同一来源里同规格的"销售 500 片 + 补货 2 片"是两笔不同业务：补货/赠样/测试行按业务用途
    分开身份；销售与未写用途的行仍是同一口径，不改变既有单据的比对。
    """

    party = _positive(row.get("customer_party_id"))
    if party is None:
        return None
    if spec_id := _positive(row.get("product_spec_id")):
        key = f"{party}|id:{spec_id}"
    elif family := str(row.get("product_spec_family_key") or "").strip():
        key = f"{party}|family:{family}"
    elif spec := _policy().canonicalize_spec_text(row.get("spec")):
        key = f"{party}|text:{spec}"
    else:
        return None
    purpose = str(row.get("commercial_purpose") or "").strip()
    return key if purpose in {"", "sale", "unknown"} else f"{key}|{purpose}"


# 补充证据只挂原单、价格以原单为准：来源明写了与原单不同的成交条件才走更正。
SALES_BATCH_FACT_FIELDS = (
    "unit_price", "receivable", "pricing_input_unit_price", "pricing_unit_price_basis",
    "pricing_invoice_mode", "pricing_invoice_status", "pricing_tax_rate",
)


def sales_batch_match_rule() -> ExistingDocumentRule:
    """旧 ``_sales_business_duplicate_context``：同业务日期 + 同客户 + 同规格 + 同数量是同一笔销售；
    整单都对上是补充证据，只部分对上或本单内重复转人工。外部单号默认不登记，
    由企业在自己的目录里登记哪些能当唯一匹配键（``identifier_fields`` + ``formal_identifiers``）。"""

    return ExistingDocumentRule(
        record_type=SALES_BATCH,
        relation_type="sales_order",
        document_types=(SALES_BATCH,),
        line_key=_sales_line_key,
        line_collection="entries",
        line_measure_fields=("quantity_num", "quantity"),
        formal_measure_field="quantity_num",
        window_days=0,
        near_days=-1,  # 不启用"邻日总量"补充：四字段逐行都相同才是同一笔
        identifier_fields=(),
        partial_overlap_review=True,
        fact_fields=SALES_BATCH_FACT_FIELDS,
    )


__all__ = [
    "ALLOCATION_SOURCE_KIND",
    "SALES_INVOICE_ALLOCATION",
    "SALES_PAYMENT_ALLOCATION",
    "sales_batch_match_rule",
]
