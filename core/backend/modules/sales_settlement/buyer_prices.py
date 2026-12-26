"""客户价目读法：销售默认价目表里的 Item Price，带 ``customer`` 栏的是这家客户的价，不带的是通用价。

价目表直接存最终成交价（与销售单收入不拆税一致），读单与发货兜底直读原价；货品用库存货品，单位用库存单位。
"""

from __future__ import annotations

from typing import Any, Collection, Mapping



async def selling_price_list(ledger: Any) -> str:
    return str(await ledger.erp.read_method(
        "frappe.client.get_single_value", doctype="Selling Settings", field="selling_price_list",
    ) or "")


def item_price_is_valid(row: Mapping[str, Any], on: str) -> bool:
    return (not row.get("valid_from") or str(row["valid_from"]) <= on) and (
        not row.get("valid_upto") or str(row["valid_upto"]) >= on)


async def customer_item_prices(ledger: Any, price_list: str, customer: str, item_codes: Collection[str]) -> list[dict]:
    """定价前查当前价目，限定客户和货品，只认不限批次、装数的默认价。"""
    return await ledger.erp.list("Item Price", fields=[
        "name", "item_code", "uom", "price_list_rate", "valid_from", "valid_upto", "bizhub_source_key", "modified",
    ], filters=[
        ["price_list", "=", price_list], ["selling", "=", 1], ["customer", "=", customer],
        ["item_code", "in", sorted(item_codes)], ["batch_no", "is", "not set"],
        ["packing_unit", "=", 0],
    ], live=True)


def _key(row: Mapping[str, Any]) -> tuple[str, str]:
    return str(row.get("customer") or ""), str(row["item_code"])


__all__ = ["customer_item_prices", "item_price_is_valid", "selling_price_list"]
