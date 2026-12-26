"""采购直写与读单候选接口。"""

from __future__ import annotations

from . import procurement_money
from .document_owners import BATCH_SHAPE, PROCUREMENT_BATCH, ProcurementBatchOwner, procurement_batch_match_rule
from .edit_datasets import edit_datasets
from .policy import ProcurementSettlementPolicy, procurement_settlement_policy
from .procurement_settlement_service import (
    ProcurementSettlementError,
    _normalized_item_name,
    _normalized_procurement_unit,
    _procurement_package_regexes,
    normalize_procurement_invoice_number,
    normalize_procurement_payment_reference,
    parse_procurement_signed_money,
    procurement_amount_candidates,
)
from .ledger_documents import (
    direct_purchase_invoice,
    ledger_identities,
    ledger_purchase_names,
    match_direct_purchase,
    native_uom,
    party_name,
    plan_direct_purchase,
    purchase_material,
    purchase_source_rows,
    purchase_source_snapshot,
    read_ledger_line_candidates,
    read_migrated_purchase_version,
    resolve_ledger_purchase,
    supplement_ledger_purchase,
)
from .procurement_receipt_service import (
    procurement_receipt_reversal_blockers,
    receipt_allocations_for_events,
    reverse_procurement_receipt_allocation,
)
from .subcontract_fees import (
    SubcontractFeePolicy,
    same_batch_fee_dependencies,
    subcontract_fee_policy,
)
from .erpnext_ledger import (
    Ledger, LedgerError, LedgerUnavailable, legacy_line_identity, migrated_purchase_record,
    payment_identity, require_distinct_supplier_payment, source_revised,
)

from .native_invoices import record_invoice, ticket_gaps
from .payment_evidence import payment_source_day
from .trade_ledger_apply import (
    apply_procurement_batch_payload,
    apply_procurement_invoice_payload,
    apply_procurement_payment_evidence_payload,
    preview_procurement_batch_payload,
    preview_procurement_invoice_payload,
    preview_procurement_payment_evidence_payload,
)


from .agent_contracts import SUPPLIER_CODE_FIELD, agent_contracts, compiler_policy_contribution


def document_catalog_contribution(registry=None):
    """本模块登记的单据类型（``document.catalog.procurement_settlement``）。"""
    from .document_catalog import document_catalog_contribution as provide

    return provide(registry)


__all__ = [name for name in dir() if not name.startswith("__") and name != "annotations"]
