"""Read services for the formal raw-material module."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .policy import material_policy


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


async def get_material_overview(db: AsyncSession) -> dict[str, Any]:
    """旧 SQLite 原材料总览表已封存停用；返回空摘要并保留模块契约。"""
    _ = db
    return {
        "summary": {
            "item_count": 0,
            "active_item_count": 0,
            "stocktake_count": 0,
            "receipt_count": 0,
            "event_count": 0,
            "issue_count": 0,
            "latest_month": None,
            "latest_receipt_date": None,
        },
        "locations": [],
        "recent_stocktakes": [],
        "recent_receipts": [],
        "issues": [],
        "contract": material_policy().materials_contract(),
    }
