"""客户价目读法：销售默认价目表里的 Item Price，带 ``customer`` 栏的是这家客户的价，不带的是通用价。

价目表直接存最终成交价（与销售单收入不拆税一致），读单与发货兜底直读原价；货品用库存货品，单位用库存单位。
"""

from __future__ import annotations

from typing import Any, Mapping


async def selling_price_list(ledger: Any) -> str:
    return str(await ledger.erp.read_method(
        "frappe.client.get_single_value", doctype="Selling Settings", field="selling_price_list",
    ) or "")


def item_price_is_valid(row: Mapping[str, Any], on: str) -> bool:
    return (not row.get("valid_from") or str(row["valid_from"]) <= on) and (
        not row.get("valid_upto") or str(row["valid_upto"]) >= on)


__all__ = ["item_price_is_valid", "selling_price_list"]
