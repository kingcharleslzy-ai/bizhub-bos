"""ERPNext 销售钱和销售订单的直接更正入口；退货销售单修订、期初结清凭证作废走通用更正 erpnext.document。"""

from __future__ import annotations

from backend.modules.platform.evidence.public import EditDatasetContribution


def edit_datasets() -> EditDatasetContribution:
    from .direct_datasets import FIELD_VALIDATORS, direct_datasets

    return EditDatasetContribution(module_id="sales_settlement", field_validators=FIELD_VALIDATORS, specs=tuple(direct_datasets()))
