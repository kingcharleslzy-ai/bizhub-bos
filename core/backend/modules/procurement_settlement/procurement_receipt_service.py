"""旧收货认领随老库封存，认领恒为空。物料库存撤单还按这三个名字来问；那边删掉调用后本文件整份删。"""

from __future__ import annotations


async def procurement_receipt_reversal_blockers(db, *, receipt_event_id):
    return []


async def receipt_allocations_for_events(db, event_ids):
    return []


async def reverse_procurement_receipt_allocation(db, **_claim):
    raise ValueError("procurement_receipt_allocation_not_found")
