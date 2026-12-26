"""销售订单（客户订单，如客户邮件订单）写进 ERPNext 原生 ``Sales Order``；和销售行、收款共用同一个账本连接和一次请求口子。

来源：11-14 销售切换包 #2223 拆出另存的订单段（codex-scratch/erpnext-cut2-sales/orders-segment.patch），T2 接回主线。
一张客户订单一张销售订单，每行带客户订单行号、交货批次（扩展包自定义栏位），整单客户订单号写原生 ``po_no``。
改行数量、单价走原生改行；关单、重开走原生关单；结构变了才作废重开。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping

from .erpnext_ledger import Ledger, LedgerError, LedgerRef, digest

_SAME_FIELDS = ("item_code", "description", "uom", "delivery_date", "bizhub_customer_order_line", "bizhub_customer_delivery_batch")


def _description(product: Any, spec_hint: Any) -> str:
    return " · ".join(str(value) for value in (product, spec_hint) if value)


async def put_order(ledger: Ledger, identity: str, customer: str, lines: list[Mapping[str, Any]], *,
                    closed: bool = False, prior_lines=()) -> LedgerRef:
    """记一张多行订单；内容没变零写入。"""

    found = await ledger.current("Sales Order", identity)
    old = await ledger.erp.get("Sales Order", found["name"]) if found else None
    items: list[dict[str, Any]] = []
    actions = await ledger.customer_actions(customer)
    company = await ledger.erp.get("Company", ledger.config.company)
    for line in lines:
        if existing := line.get("_existing"):
            # 订单上原有、这次不动的行照原样带上（货品、说明、数量、单价、交期、来源明细键都不改）。
            items.append({key: existing.get(key) for key in (
                "item_code", "description", "uom", "qty", "rate", "price_list_rate", "conversion_factor", "delivery_date",
                "warehouse", "bizhub_customer_order_line", "bizhub_customer_delivery_batch", "bizhub_line_key")})
            continue
        quantity = Decimal(str(line["planned_quantity"]))
        if quantity <= 0:
            raise LedgerError("计划数量必须大于零；整单取消或关单须走对应动作")
        item = line.get("_item")
        if item:
            # 企业给的货品（和发货单行同一个库存货品、单位、换算，发货单行才挂得上这一行），货品主数据归库存那边建。
            code, product, unit = item["item_code"], item["item_name"], item["uom"]
        else:
            # 没对上库存货品不另造货品（按品名建的笼统货品挂不上发货单行，明细就丢了）：拦下交值班台补货品对照。
            raise LedgerError("订单行没对上库存货品，不能按品名另建货品："
                              + _description(line.get("product_name") or "未标货品", line.get("spec_hint")))
        price = float(Decimal(str(line.get("unit_price") or 0)))
        items.append({"item_code": code, "description": line.get("description") or _description(product, line.get("spec_hint")),
                      "uom": unit, "qty": float(quantity), "rate": price, "price_list_rate": price,
                      **({"conversion_factor": float(item["conversion_factor"])} if item and item.get("conversion_factor") else {}),
                      "delivery_date": str(line["business_date"]), "warehouse": company.get("default_warehouse"),
                      "bizhub_customer_order_line": str(line.get("order_line") or ""),
                      "bizhub_customer_delivery_batch": str(line.get("batch_no") or ""),
                      **({"bizhub_line_key": str(line["line_source"])} if line.get("line_source") else {})})
    comparable = [dict(item) for item in old["items"]] if old else []
    # 原生改行会清空描述；按上一份决定里的品名规格比，不因显示字段被清空就作废重开整单。
    for item, prior in zip(comparable, prior_lines):
        if not item.get("description"):
            item["description"] = _description(prior.get("product_name") or "未标货品", prior.get("spec_hint"))
    same_shape = old is not None and old["customer"] == customer and len(old["items"]) == len(items) and all(
        all(str(a.get(key) or "") == str(b.get(key) or "") for key in _SAME_FIELDS) for a, b in zip(comparable, items))
    changed = same_shape and any(Decimal(str(a[key])) != Decimal(str(b[key]))
                                 for a, b in zip(old["items"], items) for key in ("qty", "rate"))
    reopening = old is not None and old.get("status") == "Closed" and (not closed or not same_shape or changed)
    if reopening:
        actions.append({"op": "reopen_order", "doctype": "Sales Order", "name": old["name"]})
    if same_shape:
        po_no = str(lines[0].get("order_no") or "")
        if str(old.get("po_no") or "") != po_no:
            # 客户订单号是订单头的栏，原生销售订单提交后可改：只改它就在原单上改，不作废重开、不当没变。
            actions.append({"op": "set", "doctype": "Sales Order", "name": old["name"], "values": {"po_no": po_no}})
        if changed:
            actions.append({"op": "order_items", "doctype": "Sales Order", "name": old["name"],
                            "items": [{"docname": a["name"], "qty": b["qty"], "rate": b["rate"]}
                                      for a, b in zip(old["items"], items)]})
        if closed and (old.get("status") != "Closed" or reopening):
            actions.append({"op": "close_order", "doctype": "Sales Order", "name": old["name"]})
        await ledger._run(actions)
        return LedgerRef("Sales Order", old["name"], old["bizhub_source_key"], identity)
    if old:
        actions.append({"op": "cancel", "doctype": "Sales Order", "name": old["name"]})
    key = await ledger._fresh_key("Sales Order", f"{identity}:{digest({'customer': customer, 'items': items})}")
    ref = "order"
    # 计划行上的说明（如交期是补的）写进订单说明，注明是哪一行；原生订单行没有另外的说明栏，品名描述又是认行用的。
    notes = [f"订单行 {line.get('order_line') or '-'} 批次 {line.get('batch_no') or '-'}：{line['delivery_date_note']}"
             for line in lines if line.get("delivery_date_note")]
    doc = {"customer": customer, "company": ledger.config.company, **({"terms": "\n".join(notes)} if notes else {}),
           "transaction_date": str(old["transaction_date"]) if old else min(
               str(row.get("order_date") or row["business_date"]) for row in lines),
           "delivery_date": max(str(item["delivery_date"]) for item in items), "po_no": str(lines[0].get("order_no") or ""),
           "bizhub_source_key": key, "items": items, "ignore_pricing_rule": 1, "taxes": [], "taxes_and_charges": ""}
    if old:
        doc["amended_from"] = old["name"]
    actions.append({"op": "submit", "doctype": "Sales Order", "ref": ref, "doc": doc})
    if closed:
        actions.append({"op": "close_order", "doctype": "Sales Order", "name": f"${ref}"})
    created = await ledger._run(actions)
    return LedgerRef("Sales Order", created.get(ref, f"${ref}"), key, identity)


def order_needs_closing(doc: Mapping[str, Any] | None) -> bool:
    """计划一行都不剩时这张订单要不要关：只有还有没发的货（计划取消、明说剩下的不要了）才关。

    全发完的不关：交给 ERPNext 自带的状态走“待开票”→“已完成”，关了以后开票会被原生挡住。
    """
    return (doc is not None and doc.get("status") not in ("Closed", "Completed")
            and float(doc.get("per_delivered") or 0) < 100)


async def close_order_if_open(ledger: Ledger, identity: str) -> None:
    """计划一行都不剩：这张订单还有没发的货就关单（原生关单，不作废，已有的发货、开票照留）；全发完的照原样留着。"""
    found = await ledger.current("Sales Order", identity)
    if found and order_needs_closing(await ledger.erp.get("Sales Order", found["name"])):
        await ledger._run([{"op": "close_order", "doctype": "Sales Order", "name": found["name"]}])


# ------------------------------------------------------------------ 期初未开票（T2：切换前已发、还没开票的货）

# ------------------------------------------------------------------ 发货单（T2：出货记原生发货单，发票从发货单开）


async def delivery_rows(ledger: Ledger, label: str, customer: str) -> list[dict[str, Any]]:
    """这张销售单据出给这个客户、已提交的发货单行（库存写入记的，来源键按库存那套：``bos:inventory:move:<来源>:``）。"""

    from backend.modules.inventory.public.erpnext import LINE_FIELD, NAMESPACE, source_identity

    child = "`tabDelivery Note Item`"
    fields = ["name", "customer", "bizhub_source_key"] + [f"{child}.{key} as {key}" for key in (
        "item_code", "item_name", "qty", "uom", "conversion_factor", "rate", "batch_no", "warehouse",
        "bizhub_no_vat_invoice", LINE_FIELD)] + [f"{child}.name as dn_detail"]
    rows = await ledger.erp.list("Delivery Note", fields=fields, filters=[
        ["company", "=", ledger.config.company], ["docstatus", "=", 1], ["is_return", "=", 0], ["customer", "=", customer],
        ["bizhub_source_key", "like", f"{NAMESPACE}:move:{source_identity(label)}:%"]])
    return [row for row in rows if row.get("dn_detail")]
