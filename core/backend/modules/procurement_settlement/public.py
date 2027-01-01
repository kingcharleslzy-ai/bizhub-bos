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
    procurement_amount_candidates,
)
from .ledger_documents import (
    ledger_identities,
    ledger_purchase_names,
    native_uom,
    party_name,
    purchase_material,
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
    Ledger, LedgerError, LedgerUnavailable, migrated_purchase_record,
    payment_identity,
)

from .native_invoices import PAYABLE_CHOICE, record_invoice, ticket_gaps
from .native_payments import payment_source_day, record_payment
from .trade_ledger_apply import (
    apply_procurement_batch_payload,
    preview_procurement_batch_payload,
)


from .agent_contracts import SUPPLIER_CODE_FIELD, agent_contracts, compiler_policy_contribution


def OWNER_THRESHOLD_DEFAULTS() -> dict[str, dict]:
    """收票、收付款要不要停下来问：没在规则页改过的，照各家企业差异清单。"""
    policy = procurement_settlement_policy()
    return {
        "ask_unmatched_invoice": {
            "value": int(policy.ask_unmatched_invoice), "unit": "（1 先问，0 先归档）",
            "note": "收到的发票对不上应付：先问怎么记，还是先归档、按先后挂并写明"},
        "ask_unstated_payment_method": {
            "value": int(policy.ask_unstated_payment_method), "unit": "（1 先问，0 留空照记）",
            "note": "收款、付款没写用什么付的：先问，还是留空照记、备注写明没核实"}}


__read_api__: tuple[str, ...] = ("OWNER_THRESHOLD_DEFAULTS",)


def document_catalog_contribution(registry=None):
    """本模块登记的单据类型（``document.catalog.procurement_settlement``）。"""
    from .document_catalog import document_catalog_contribution as provide

    return provide(registry)


__all__ = [name for name in dir() if not name.startswith("__") and name != "annotations"]
