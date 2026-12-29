"""收款、开票、分摊的对外接口；客户规则经 :mod:`.policy` 注入。"""

from __future__ import annotations

from . import settlement_document_owners
from .erpnext_orders import delivery_rows
from .policy import SalesSettlementPolicy, settlement_policy
from .erpnext_ledger import Ledger, payment_identity
from .erpnext_ledger import item_code as sales_item_code  # 销售货品编码（品名＋单位），全系统同一种写法
from . import sales_money  # 销售的钱直写口子（读单、值班台、统一更正调它）
from .erpnext_ledger import identity_of as sales_identity_of  # 来源键 → 销售单身份（新旧两种写法同一认法）
from .price_candidates import sales_price_candidates  # 消息没写价时摆给读单模型的价格候选
from .buyer_prices import (
    customer_item_prices,
    item_price_is_valid,
    selling_price_list,
)
from .ledger_documents import (
    SALES_MONEY_FIELDS,
    party_name,
    read_erpnext_sales_month,
    shipment_prices,
    read_sales_shipment_candidates,
)
from .sales_allocation_amendment_service import (
    parse_money,
    parse_sales_money,
)
from .sales_payment_service import (
    SalesPaymentError,
    normalize_sales_payment_reference,
    sales_payment_write_date,
)
from .delivery_note_correction import delivery_logistics_requirement, delivery_note_needs_no_waybill, requirement_labels  # 发货单说明栏里记的物流要求；不该有运单号的发货单
from .delivery_note_correction import fill_missing_waybill, late_waybill_actions  # 后到的快递单号、自提补回原单
from .sales_waybills import (
    SalesWaybillUnavailable,
    delivery_note_logistics_rows,
    delivery_note_shipped_at,
)
from .plan_orders import (
    order_identity as plan_order_identity,
    read_order_fulfilment,
    read_short_delivery_tolerances,
)
from .sales_plan_source import (
    apply_sales_plan,
    load_sales_plan_lines,
)
from .sales_settlement_service import (
    SalesSettlementError,
    normalize_invoice_number,
    resolve_own_company_identity,
)
from .settlement_document_owners import (
    ALLOCATION_SOURCE_KIND,
    SALES_INVOICE_ALLOCATION,
    SALES_PAYMENT_ALLOCATION,
    sales_batch_match_rule,
)

from .statement_reconciliation import read_statement_sheet
from .source_contracts import customer_statement_spec
from .edit_datasets import edit_datasets
from .agent_contracts import CUSTOMER_CODE_FIELD, INVOICE_ORIGINAL_FIELD, agent_contracts
# 读单收款、读单开票：读单落账总口按清单登记的写口取（预览就是写口带“只预览”）。
from .trade_ledger_apply import apply_customer_order_payload, apply_sales_invoice_payload, apply_sales_payment_command



def document_catalog_contribution():
    """本模块登记的单据类型（``document.catalog.sales_settlement``）。"""
    from .document_catalog import document_catalog_contribution as provide

    return provide()


__all__ = [name for name in dir() if not name.startswith("_") and name != "annotations"]
