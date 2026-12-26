"""委外加工费认哪张委外单：企业登记加工费名、委外单据类型和规格怎么比（经采购结算策略注入）。

加工费有没有漏记、多记由 ERPNext 巡检（``bizhub_erp.attention_patrol.subcontracting``）直接按委外单、收货单和
采购发票核对，后端不另算一份。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable


@dataclass(frozen=True)
class SubcontractFeePolicy:
    subcontract_doc_type: str
    fee_item_name: str
    spec_key: Callable[[str], str] = str


def subcontract_fee_policy(item_names: Iterable[Any]) -> SubcontractFeePolicy | None:
    from .policy import procurement_settlement_policy

    names = {str(name or "").strip() for name in item_names}
    return next((policy for policy in procurement_settlement_policy().subcontract_fees if policy.fee_item_name in names), None)


def same_batch_fee_dependencies(records: Iterable[dict[str, Any]]) -> dict[str, tuple[str, ...]]:
    """同一张装箱单上又外发、又写了加工费：费用是那次外发的附属，要等外发写完才有委外单可挂。返回 {费用记录: 外发记录}。

    为什么：交单试核对时外发还没写，拿费用去找委外单必然找不到，读单被退后改成问人，
    答案却是几秒后自己建的那张（待审 8565，#4791）。收回的单据早有委外单，照常试核对。"""
    records = tuple(records)
    waits = {}
    for fee in records:
        lines = [line for line in fee["facts"].get("entries") or () if isinstance(line, dict)]
        policy = subcontract_fee_policy(line.get("item_name") for line in lines) if fee["record_type"] == "procurement_batch" else None
        if policy is None or any(line.get("subcontracting_order") for line in lines):
            continue
        sent = tuple(item["candidate_ref"] for item in records
                     if item["record_type"] == policy.subcontract_doc_type and item["facts"].get("direction") == "outbound"
                     and set(item["source_refs"]) & set(fee["source_refs"]))
        if sent:
            waits[fee["candidate_ref"]] = sent
    return waits
