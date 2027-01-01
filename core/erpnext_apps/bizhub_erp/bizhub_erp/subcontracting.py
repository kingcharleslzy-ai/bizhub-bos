"""Submit native subcontracting documents together in the ledger request transaction."""

from collections import Counter, defaultdict

import frappe
from frappe.utils import flt, get_datetime, get_time, getdate, nowtime

from bizhub_erp.ledger_apply import WRITER_ROLE, _active_by_key, _attach, _decoded_files, _fresh_key, _refs, write_gate
from bizhub_erp.money_common import _company, _request
from bizhub_erp.procurement_money import _number
from bizhub_erp.same_one import CHANGED, lock_rows, look, recheck

ORDER = "Subcontracting Order"
RECEIPT = "Subcontracting Receipt"
PURCHASE = "Purchase Order"
STOCK = "Stock Entry"
RECORDED_QTY = "bizhub_recorded_received_qty"
DIRECT_SHIP_OFFSET = "bizhub_direct_ship_offset_qty"
# 甲做完直接转给乙接着做：乙的委外单据挂在这次回货的来源键下，加这个尾巴。
HANDOVER = ":handover"


def came_from_last_shop(order):
    """这张委外订单的货是不是上一家做完直接转来的：我们没给它发过料，货却收齐了。"""
    return bool(frappe.db.exists(ORDER, {"name": order, "per_received": [">=", 100]})
                and not frappe.db.exists(f"{ORDER} Supplied Item", {"parent": order, "supplied_qty": [">", 0]}))


def _submit(doc, key, *, draft=False):
    doc.bizhub_source_key = _fresh_key(doc.doctype, key)
    if not draft:
        doc.insert()
    doc.submit()
    return doc


def _active(doctype, key):
    name = _active_by_key(doctype, key)
    return frappe.get_doc(doctype, name, check_permission="read") if name else None


def _draft(doctype, values):
    return frappe.get_doc(dict(values, doctype=doctype))


def _ensure_masters(actions, new_doc):
    for action in actions:
        if action["doctype"] not in {"Item Group", "UOM", "Item"}:
            frappe.throw("委外只能准备库存货品及其分组和单位")
        if not frappe.db.exists(action["doctype"], action["name"]):
            new_doc(action["doctype"], action["doc"]).insert()


def _bom(code, company, new_doc):
    item = frappe.get_doc("Item", code, for_update=True, check_permission="read")
    if not item.is_stock_item:
        frappe.throw(f"{code} 不是库存货品")
    if not item.is_sub_contracted_item:
        item.is_sub_contracted_item = 1
        item.save()
    if not item.default_bom:
        bom = new_doc("BOM", {
            "item": code, "company": company, "quantity": 1,
            "is_default": 1, "is_active": 1, "with_operations": 0,
            "items": [{"item_code": code, "qty": 1, "uom": item.stock_uom, "conversion_factor": 1}],
        })
        bom.insert()
        bom.submit()
        return bom.name
    bom = frappe.get_doc("BOM", item.default_bom, check_permission="read")
    if (bom.docstatus != 1 or not bom.is_active or bom.company != company or len(bom.items) != 1
            or bom.items[0].item_code != code or bom.items[0].bom_no
            or flt(bom.items[0].stock_qty) != flt(bom.quantity)):
        frappe.throw(f"{code} 的默认物料清单不是这道委外需要的一进一出")
    return bom.name


def _dispatch_documents(group, company, *, order_key=None):
    key = group["source_key"]
    docs = {
        "purchase_order": _active(PURCHASE, key + ":purchase"),
        "subcontracting_order": _active(ORDER, order_key or key + ":order"),
        "stock_entry": _active(STOCK, key + ":send"),
    }
    if not any(docs.values()):
        return {}
    po, order, stock = (docs[field] for field in ("purchase_order", "subcontracting_order", "stock_entry"))
    if (not all(docs.values()) or po.company != company or po.supplier != group["supplier"]
            or str(po.transaction_date) != group["transaction_date"] or order.purchase_order != po.name
            or order.supplier_warehouse != group["supplier_warehouse"] or stock.subcontracting_order != order.name
            or Counter((row.item_code, row.warehouse, flt(row.qty)) for row in order.items)
            != Counter((row["item_code"], row["warehouse"], flt(row["qty"])) for row in group["items"])):
        frappe.throw("coating_source_conflict：该来源已经有内容不同或不完整的委外单据")
    return {field: doc.name for field, doc in docs.items()}


def _submit_order(group, company, *, order_key=None, new_doc=_draft):
    """委外采购单和委外订单：我们发出去的、上一家直接转来的，都从这里开。"""
    from erpnext.buying.doctype.purchase_order.purchase_order import make_subcontracting_order

    key, source, outside = group["source_key"], group["source_warehouse"], group["supplier_warehouse"]
    day = group["transaction_date"]
    rows = sorted(group["items"], key=lambda row: (row["item_code"], row["warehouse"]))
    fee_item = frappe.get_doc("Item", group["fee_item"], check_permission="read")
    if fee_item.is_stock_item or not rows or len({row["item_code"] for row in rows}) != len(rows):
        frappe.throw("委外采购要使用服务货品，每个规格只填一行")
    _ensure_masters(group.get("masters") or (), new_doc)
    bom_by_item = {code: _bom(code, company, new_doc) for code in sorted({row["item_code"] for row in rows})}
    rate = _number(group["rate"])
    billed_qty = _number(group["billed_qty"]) if group.get("billed_qty") is not None else None
    if billed_qty is not None and (billed_qty <= 0 or len(rows) != 1):
        frappe.throw("分别登记送片和计费数量的委外采购只允许一条正数服务行")
    po_rows = []
    for row in rows:
        qty = _number(row["qty"])
        if qty <= 0:
            frappe.throw("委外外发数量必须大于零")
        po_rows.append({
            "item_code": fee_item.name, "uom": fee_item.stock_uom, "stock_uom": fee_item.stock_uom,
            "conversion_factor": 1, "fg_item": row["item_code"], "fg_item_qty": qty,
            "bom": bom_by_item[row["item_code"]], "qty": billed_qty if billed_qty is not None else qty,
            # 每个规格一行，单价可以各给（同规格按片同价）；没给的沿用整单的。
            "rate": _number(row["rate"]) if row.get("rate") is not None else rate,
            "price_list_rate": _number(row["rate"]) if row.get("rate") is not None else rate,
            "warehouse": row["warehouse"], "schedule_date": day,
            **({"cost_center": group["cost_center"]} if group.get("cost_center") else {}),
        })
    po = _submit(new_doc(PURCHASE, {
        "company": company, "supplier": group["supplier"], "is_subcontracted": 1,
        "supplier_warehouse": outside, "transaction_date": day, "schedule_date": day,
        "ignore_pricing_rule": 1, "items": po_rows,
    }), key + ":purchase")
    # Buying Settings can already have called the same native mapper on PO submit.
    drafts = frappe.get_list(ORDER, filters={"purchase_order": po.name, "docstatus": 0},
                             pluck="name", limit_page_length=2)
    if len(drafts) > 1:
        frappe.throw("委外采购单生成了多张草稿，须核对原单")
    order = frappe.get_doc(ORDER, drafts[0]) if drafts else make_subcontracting_order(po.name)
    order.update({"transaction_date": day, "supplier_warehouse": outside, "bizhub_source": group["bizhub_source"],
                  "set_reserve_warehouse": source, "reserve_stock": 0})
    for row in order.items:
        row.bom = bom_by_item[row.item_code]
    return po, _submit(order, order_key or key + ":order", draft=bool(drafts))


def _dispatch(group, company, request, files, *, order_key=None, new_doc=_draft):
    from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

    if docs := _dispatch_documents(group, company, order_key=order_key):
        return docs, 0
    key, day = group["source_key"], group["transaction_date"]
    posting = {"posting_date": group.get("posting_date") or day, "set_posting_time": 1}
    if group.get("posting_time"):
        posting["posting_time"] = group["posting_time"]
    po, order = _submit_order(group, company, order_key=order_key, new_doc=new_doc)
    docs = {"purchase_order": po.name, "subcontracting_order": order.name}
    stock = make_rm_stock_entry(order.name, target_doc=frappe.new_doc(STOCK))
    stock.update({
        **posting, "supplier": group["supplier"], "bizhub_stock_waybill": group.get("waybill_no"),
        "remarks": request.get("remarks"), "bizhub_source": group["bizhub_source"],
    })
    for row in stock.items:
        row.s_warehouse = group["source_warehouse"]
        row.allow_zero_valuation_rate = 1
    docs["stock_entry"] = _submit(stock, key + ":send").name
    if not request.get("preview"):
        _attach(STOCK, stock.name, _refs(request, files), files)
    return docs, len(docs)


def _receipt_totals(items):
    totals = Counter()
    for row in items:
        totals["loss"] += flt(row.get("process_loss_qty"))
        if row.qty:
            totals[row.warehouse] += flt(row.qty)
        if row.rejected_qty:
            totals[row.rejected_warehouse] += flt(row.rejected_qty)
    return totals


def _posting_key(row):
    return getdate(row.posting_date), get_time(row.posting_time), get_datetime(row.creation)


def _read_rows(doctype, child, header_fields, line_fields, filters, order_by=None):
    return frappe.get_list(
        doctype,
        fields=["name", *header_fields, *(f"`tab{child}`.`{field}` as `line_{field}`" for field in line_fields)],
        filters=filters,
        limit_page_length=0,
        order_by=order_by or f"`tab{doctype}`.name asc, `tab{child}`.idx asc",
    )


def coating_transit(company, warehouse, *, item_codes=(), as_of=None, posting_time=None):
    """Allocate the warehouse balance and trace sales to the only batch in transit at shipment."""
    orders = _read_rows(
        ORDER, "Subcontracting Order Item",
        ["supplier", "supplier_name", "transaction_date", "status", "modified", "purchase_order", "bizhub_source_key", "bizhub_source"],
        ["name", "item_code", "item_name", "qty", "received_qty", "stock_uom", "warehouse", "purchase_order_item"],
        [["company", "=", company], ["supplier_warehouse", "=", warehouse], ["docstatus", "=", 1],
         *([["transaction_date", "<=", as_of]] if as_of else []),
         *([[f"{ORDER} Item", "item_code", "in", list(item_codes)]] if item_codes else [])],
        order_by="transaction_date desc, name desc, `tabSubcontracting Order Item`.idx asc",
    )
    if not orders:
        return {}

    profile = frappe.conf.get("bizhub_profile_pack") or {}
    direct_ship_from = profile.get("directShipFrom")
    direct_ship_from = getdate(direct_ship_from) if direct_ship_from else None

    order_names = sorted({row.name for row in orders})
    by_item, entries, related = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in orders:
        by_item[row.line_item_code].append(row)
    vouchers = [["company", "=", company], ["docstatus", "=", 1]]
    offsets_available = frappe.get_meta(RECEIPT).has_field(DIRECT_SHIP_OFFSET)
    stocks = _read_rows(
        STOCK, "Stock Entry Detail",
        ["posting_date", "posting_time", "creation", "purpose", "subcontracting_order", "is_return", "stock_entry_type", "bizhub_stock_waybill", "remarks"],
        ["name", "item_code", "item_name", "batch_no", "serial_and_batch_bundle", "transfer_qty",
         "stock_uom", "s_warehouse", "t_warehouse", "sco_rm_detail"],
        [*vouchers, ["subcontracting_order", "in", order_names]],
    )
    receipts = _read_rows(
        RECEIPT, "Subcontracting Receipt Item", ["posting_date", "posting_time", "creation", "remarks", *([DIRECT_SHIP_OFFSET] if offsets_available else [])],
        ["name", "item_code", "item_name", "batch_no", "serial_and_batch_bundle", "qty", "rejected_qty",
         "received_qty", "process_loss_qty", "stock_uom", "subcontracting_order", "subcontracting_order_item",
         # 收货进哪个仓、报废进哪个仓：页面逐张单列“进出”要用（12-08 真人验收 #3880 交回单进出栏是空的）。
         "warehouse", "rejected_warehouse"],
        [*vouchers, ["Subcontracting Receipt Item", "subcontracting_order", "in", order_names]],
    )

    limit = (getdate(as_of), get_time(posting_time or "23:59:59.999999")) if as_of else None
    # 有发料链的单在首发日前供应量为零。接力、期初没有发料单，仍按委外单分配。
    dispatches = {row.name: row.subcontracting_order for row in stocks}
    sent_orders = {(row.subcontracting_order, row.line_item_code) for row in stocks if row.purpose == "Send to Subcontractor"}
    for row in stocks:
        if not limit or _posting_key(row)[:2] <= limit:
            entries[row.subcontracting_order].append(row)
    movements = frappe.get_list(
        "Stock Ledger Entry",
        filters={"company": company, "warehouse": warehouse, "is_cancelled": 0, "item_code": ["in", sorted(by_item)],
                 **({"posting_date": ["<=", as_of]} if as_of else {})},
        fields=["item_code", "voucher_type", "voucher_no", "actual_qty", "qty_after_transaction",
                "posting_date", "posting_time", "creation"],
        limit_page_length=0,
    )
    sales_returns = [row.voucher_no for row in movements if row.voucher_type == "Delivery Note" and row.actual_qty > 0]
    return_against = {}
    if sales_returns:
        return_against = {row.name: row.return_against for row in frappe.get_list(
            "Delivery Note", filters={"company": company, "name": ["in", sorted(set(sales_returns))], "is_return": 1},
            fields=["name", "return_against"], limit_page_length=0,
        )}

    by_receipt, last_receipt = defaultdict(list), {}
    for row in receipts:
        by_receipt[row.name].append(row)
        last_receipt[row.line_subcontracting_order_item] = max(last_receipt.get(row.line_subcontracting_order_item, ()), _posting_key(row))

    balance, supplied, received, offsets = Counter(), Counter(), Counter(), Counter()
    shipments = defaultdict(Counter)
    # 原件写明的直发，收货时已抵、发货单还没记的片数。后到的发货单先冲这里，不当成又直发了一次。
    prepaid, stale = Counter(), {}
    ambiguous = set()
    events = [(row, None) for row in movements]
    events.extend((rows[0], rows) for rows in by_receipt.values())

    def issued(line):
        quantity = flt(line.line_qty)
        if (line.name, line.line_item_code) in sent_orders:
            return min(quantity, max(0, supplied[line.name, line.line_item_code]))
        return quantity

    for row, receipt in sorted(events, key=lambda event: _posting_key(event[0])):
        if limit and _posting_key(row)[:2] > limit:
            break
        if receipt is not None:
            for detail in receipt:
                related[detail.line_subcontracting_order_item].append(detail)
                received[detail.line_subcontracting_order_item] += flt(detail.line_received_qty)
            offset = flt(row.get(DIRECT_SHIP_OFFSET))
            lines = {detail.line_subcontracting_order_item for detail in receipt}
            if offset and len(lines) == 1:
                line, = lines
                offsets[line] += offset
                for voucher in list(shipments[line]):
                    taken = min(offset, shipments[line][voucher])
                    shipments[line][voucher] -= taken
                    offset -= taken
                    if not offset:
                        break
                prepaid[line] += offset
            elif offset:
                ambiguous.update(lines)
            stale.update({line: sum(shipments[line].values()) for line in lines})
            continue
        code, qty, voucher = row.item_code, flt(row.actual_qty), row.voucher_no
        # 期初盘点的流水增量可以是零，结存以 ERPNext 当时的记账值为准。
        balance[code] = flt(row.qty_after_transaction)
        if row.voucher_type == STOCK and voucher in dispatches:
            supplied[dispatches[voucher], code] += qty
        if row.voucher_type != "Delivery Note" or (direct_ship_from and getdate(row.posting_date) < direct_ship_from):
            continue
        if qty > 0 and (original := return_against.get(voucher)):
            remaining = qty
            for line in by_item[code]:
                direct = shipments[line.line_name]
                restored = min(remaining, direct[original])
                direct[original] -= restored
                remaining -= restored
        for line in by_item[code] if qty < 0 else ():
            taken = min(prepaid[line.line_name], -qty)
            prepaid[line.line_name] -= taken
            qty += taken
        if qty >= 0:
            continue
        eligible, active = [], []
        for line in by_item[code]:
            available = (issued(line) - received[line.line_name]
                         - offsets[line.line_name] - sum(shipments[line.line_name].values()))
            if available > 0:
                eligible.append((line.line_name, available))
                if line.status != "Closed" or _posting_key(row) < last_receipt.get(line.line_name, ()):
                    active.append((line.line_name, available))   # 开着的，和后来还收过货才关的
        # 直发以后仓里比这些单该在外的少，少的就是它们的货，没收满就关掉的旧单不算候选（#4914）。
        # 一张这样的单都没有，算给最近发出去的那张：余下全直发、手工关掉的单，已记的加工费不会变成多记。
        if not active or balance[code] < sum(available for _, available in active):
            eligible = active or eligible[:1]
        if len(eligible) == 1 and eligible[0][1] >= -qty:
            shipments[eligible[0][0]][voucher] += -qty
        else:
            ambiguous.update(line for line, _ in eligible)

    result = {}
    for line in orders:  # The query orders new batches first, before any supplier or order filtering.
        physical_received = received[line.line_name] if as_of else flt(line.line_received_qty)
        pending = max(0, issued(line) - physical_received - offsets[line.line_name])
        # 订单状态是今天的。历史截止时还没关的单，按当时的发料和实收还原。
        if limit and (line.status == "Completed" or (line.status == "Closed" and getdate(line.modified) > limit[0])):
            line.status = "Completed" if physical_received >= flt(line.line_qty) else "Open"
        if line.status in ("Closed", "Completed"):
            pending = 0
        direct = dict(+shipments[line.line_name])
        receivable = min(max(0, pending - sum(direct.values())), max(0, balance[line.line_item_code]))
        balance[line.line_item_code] -= receivable + prepaid[line.line_name]
        offset_evidenced = pending - receivable == sum(direct.values()) and line.line_name not in ambiguous
        result[line.line_name] = {
            "order": line, "stock": entries[line.name], "receipts": related[line.line_name],
            "sent_quantity": issued(line), "received_quantity": physical_received,
            "order_quantity": pending, "remaining_quantity": receivable,
            "receivable_quantity": receivable,
            "reported_quantity_limit": pending if offset_evidenced else receivable,
            "offset_evidenced": offset_evidenced,
            "direct_ship_offset": offsets[line.line_name], "direct_shipments": direct,
            "direct_since_receipt": max(0, sum(direct.values()) - stale.get(line.line_name, 0)),  # 上次收货前发走的不算进下一趟（#4914）
            "ambiguous_direct_shipments": line.line_name in ambiguous,
        }
    return result


@frappe.whitelist()
def coating_order_outstanding(warehouse, as_of=None, company=None):
    """Read the same stock allocation used when submitting a coating receipt."""
    target_company = company or frappe.db.get_value("Warehouse", warehouse, "company") or _company()
    if target_company and not frappe.has_permission("Company", "read", doc=target_company):
        frappe.throw("无权查看该公司委外在途结余。", frappe.PermissionError)
    result = {}
    for key, values in coating_transit(target_company, warehouse, as_of=as_of).items():
        row = values["order"]
        sent = {item.name: (item.bizhub_stock_waybill, item.remarks) for item in values["stock"]
                if item.purpose == "Send to Subcontractor" and not item.is_return}
        receipts = values["receipts"]
        returned = sum(flt(item.line_transfer_qty) for item in values["stock"]
                       if item.is_return and item.line_item_code == row.line_item_code)
        outcomes = _receipt_totals(frappe._dict({k[5:]: v for k, v in item.items() if k.startswith("line_")})
                                   for item in receipts)
        result[key] = {
            **{k.removeprefix("line_") if k != "line_name" else "order_item": v for k, v in row.items()},
            **{k: values[k] for k in ("sent_quantity", "remaining_quantity", "reported_quantity_limit",
                                      "direct_ship_offset", "direct_shipments", "ambiguous_direct_shipments")},
            "settled_quantity": values["received_quantity"] + values["direct_ship_offset"] + returned,
            "received_qty": values["received_quantity"], "sent": sent, "outcomes": outcomes,
            "receipt_ids": sorted({item.name for item in receipts}),
            "received_date": max((item.posting_date for item in receipts), default=None),
            "first_receipt": min((item.posting_date for item in receipts), default=None),
        }
    return result


def _plan_coating_receipt(request, order, line, amounts, day):
    posting_time = request.get("posting_time") or nowtime()
    projection = coating_transit(order.company, order.supplier_warehouse,
                                 item_codes=sorted({row.item_code for row in order.items}),
                                 as_of=day, posting_time=posting_time)
    transit = projection[line.name]
    pending, available = transit["order_quantity"], transit["receivable_quantity"]
    initial = sum(amounts.values())
    shortage = max(0, initial - available)
    shipments = transit["direct_shipments"]
    uncredited = sum(shipments.values())
    gap = pending - available
    enough_evidence = transit["offset_evidenced"]
    if initial > pending or (shortage and (not enough_evidence or shortage > amounts["good"] + amounts["uncoated"])):
        return {"status": "needs_review", "created": 0, "risk_code": "numeric_closure_failed",
                "error": f"coating_return_exceeds_outbound：委外订单 {order.name} 在外 {available:g} 片，"
                         f"本次报回及损耗 {initial:g} 片，缺口无法由同一外发单未抵扣的直发核清",
                "subcontracting_order": order.name, "remaining_quantity": available}
    # 转给下一家做完送回的，直发客户的那几片也做了下一道，这次就抵掉，加工费只算一次，不等整批收完。
    settling = initial >= available or bool(request.get("handover"))
    if settling and gap and (uncredited or transit["ambiguous_direct_shipments"]) and not (
            enough_evidence or request.get("order_confirmed")):   # 人已经指定是哪张委外单的放行
        return {"status": "needs_review", "created": 0, "risk_code": "reference_ambiguous",
                "error": f"委外订单 {order.name} 的在途直发与缺口无法唯一核对，请确认原外发及发货单",
                "subcontracting_order": order.name, "remaining_quantity": available}
    covered = gap if enough_evidence and settling else 0
    # 原件写明直发客户几片的照抵：发货单可能比回库晚记，不抵的话剩下的再送回时，那几片会再算一次加工费。
    offset = max(min(covered, transit["direct_since_receipt"]), shortage, _number((request.get("handover") or {}).get("direct_quantity") or 0))
    covered = max(covered, offset)
    recorded = initial - amounts["loss"]
    if shortage:
        _deduct_reported_direct_shipments(amounts, shortage)
    if not sum(amounts[kind] for kind in ("good", "uncoated", "defective", "scrap")) and offset:
        return {"status": "needs_review", "created": 0, "risk_code": "numeric_closure_failed",
                "error": f"委外订单 {order.name} 扣除直发后没有实际回片，请核对原单",
                "subcontracting_order": order.name, "remaining_quantity": available}
    remarks = request.get("remarks")
    if offset:
        sales = "、".join([*(f"{name}（{qty:g} 片）" for name, qty in shipments.items()),
                          *([f"原件写明共 {offset:g} 片"] if offset > uncredited else [])])
        note = f"加工方原报收回 {recorded:g} 片。同批在途直发 {sales}，本次实记收回 {recorded - shortage:g} 片，抵扣直发 {offset:g} 片。"
        if shortage:
            note += "按原数过账时同批在途不足，推定原报已含其中的在途直发，实际回货片数待核原单。"
        remarks = "\n".join(filter(None, (remarks, note)))
    settled = sum(amounts.values())
    if settled + covered > pending:
        frappe.throw(f"coating_return_exceeds_outbound：送回的加上直接发给客户的 {offset:g} 片，比 {order.name} 还在外的多，请核对原单")
    close_order = (
        any(projection[row.name]["direct_ship_offset"] for row in order.items) or bool(covered)
    ) and all(
        flt(row.received_qty) + projection[row.name]["direct_ship_offset"]
        + (settled + covered if row.name == line.name else 0) >= flt(row.qty) for row in order.items
    )
    return {"amounts": amounts, "recorded_received_qty": recorded, "direct_ship_offset_qty": offset,
            "remaining_quantity": pending - settled - covered, "remarks": remarks,
            "close_order": close_order, "posting_time": posting_time}


def _deduct_reported_direct_shipments(amounts, quantity):
    good = min(quantity, amounts["good"])
    amounts["good"] -= good
    amounts["uncoated"] -= quantity - good


def _handover_problem(request, order, line, amounts, day):
    """乙送回甲的货，能不能自动认成“甲做完直接转给乙”。只核账本上写着的，说不准就停下来问。"""
    handover = request["handover"]
    maker, sender = order.supplier, request["supplier"]
    review = {"status": "needs_review", "created": 0, "subcontracting_order": order.name}
    # 人已经指定是哪一批的，照他说的办，不再拦（不然答完还是过不去）。
    if not request.get("order_confirmed"):
        projection = coating_transit(order.company, order.supplier_warehouse, item_codes=[line.item_code],
                                     as_of=day, posting_time=request.get("posting_time"))
        # 别的批次装得下这次的片数才算分不清；以前剩的几片零头装不下，不拿来拦。
        others = [name for name, row in projection.items()
                  if name != line.name and row["receivable_quantity"] >= sum(amounts.values())]
        if others:
            batches = frappe.get_list(ORDER, filters=[[f"{ORDER} Item", "name", "in", others]],
                                      fields=["name", "supplier", "transaction_date"], limit_page_length=0)
            listed = "、".join(f"{row.transaction_date} 发{row.supplier}" for row in batches)
            return {**review, "risk_code": "reference_ambiguous",
                    "error": f"{sender}送回的货可能是{maker} {order.transaction_date} 那批，也可能是另外还没收回的：{listed}。请确认是哪一批"}
    if not flt(handover.get("rate")):
        return {**review, "risk_code": "source_required_field_missing",
                "error": f"{maker}做完转给{sender}接着做，账上查不到{sender}做这个规格的加工费单价。请问每片多少钱？补进价目表后再办，就照这个价记"}
    return None


def _receipt_allocations(line, destinations, amounts):
    allocations = Counter()
    targets = {"good": line.warehouse, **destinations}
    for kind in ("good", "uncoated", "defective", "scrap"):
        if amounts[kind]:
            allocations[targets[kind]] += amounts[kind]
    return allocations


def _receive(request, company, files):
    from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import set_subcontracting_order_status

    key = request["source_key"]
    selected = request.get("subcontracting_order")
    destinations = request["destinations"]
    amounts = {kind: _number(value) for kind, value in request["amounts"].items()}
    loss = amounts["loss"]
    day = getdate(request["posting_date"])
    if min(amounts.values()) < 0 or not sum(amounts.values()):
        frappe.throw("回收须有正数量")
    prior = _active(RECEIPT, key)
    if not prior:
        # 来源键照读数算，再读一遍数变了键就变；值班台手工记的也没有这个键。认它挂在哪条消息上。
        item = request["item_code"]
        query = {"doctype": RECEIPT, "where": {"company": company}, "redo": request.get("redo"), "distinct_from": request.get("distinct_from"), "rows": [{
            "party": selected and frappe.db.get_value(ORDER, selected, "supplier") or request["supplier"], "day": str(day), "messages": request.get("messages"),
            "goods": [{"item_code": item, "qty": amounts["good"] + amounts["uncoated"], "rejected_qty": amounts["defective"] + amounts["scrap"]}]}]}
        if chosen := request.get("receipt_choice"):
            if chosen["request"] != query or chosen not in request.get("document_choices", ()):
                frappe.throw(CHANGED)
            seen = chosen["result"]
        else:
            seen = look(query)
            request["receipt_choice"] = {"request": query, "result": seen}
        if seen["status"] == "recorded":
            name = seen["names"][0]
            return {"docs": {"subcontracting_order": frappe.db.get_value(f"{RECEIPT} Item", {"parent": name}, "subcontracting_order"), "subcontracting_receipt": name}, "created": 0}
        # 一条消息送回几种规格，各是各的；同一种货、数不一样才停下来问。
        if seen["status"] == "ask" and frappe.db.exists(f"{RECEIPT} Item", {"parent": ["in", seen["names"]], "item_code": item}):
            return {"status": "needs_review", "created": 0, "risk_code": "formal_relation_ambiguous", "error": seen["fact"] + seen["then"], "asked": seen}
    if not selected:
        if not prior:
            frappe.throw("coating_outbound_required：请选择委外订单")
        selected = prior.items[0].subcontracting_order
    order = frappe.get_doc(ORDER, selected, for_update=True, check_permission="read")
    handover = request.get("handover")
    if (order.docstatus != 1 or order.company != company or getdate(order.transaction_date) > day
            or bool(handover) != (order.supplier != request["supplier"])):
        frappe.throw("coating_outbound_mismatch：委外订单、加工方或日期对不上")
    matches = [row for row in order.items if row.item_code == request["item_code"]]
    if len(matches) != 1:
        frappe.throw("coating_outbound_mismatch：委外订单的规格对不上或有多行")
    line, = matches
    if handover and (line.warehouse == destinations["uncoated"] or handover["fee_item"] == frappe.db.get_value(
            "Purchase Order Item", line.purchase_order_item, "item_code")):
        # 甲那张单本来就只做到半成品，或两家做的是同一道：不是接着做下一道，别套这条。
        frappe.throw("coating_outbound_mismatch：这张委外订单没有要转给别家接着做的工序")
    sent = request.get("source_sent_quantity")
    if sent is not None and _number(sent) != flt(line.qty):
        frappe.throw("coating_sent_quantity_mismatch：原话已发数和委外订单对不上")
    if prior:
        final = _active(RECEIPT, key + HANDOVER) if handover else prior
        actual = _receipt_totals(final.items) if final else Counter()
        recorded, offset = flt(prior.get(RECORDED_QTY)), flt(prior.get(DIRECT_SHIP_OFFSET))
        if offset:
            reduction = recorded - (sum(actual.values()) - actual["loss"])
            if sum(amounts.values()) - loss != recorded or not 0 <= reduction <= min(
                offset, amounts["good"] + amounts["uncoated"]
            ):
                frappe.throw("coating_source_conflict：该来源已有内容不同的委外收货")
            _deduct_reported_direct_shipments(amounts, reduction)
        allocations = _receipt_allocations(line, destinations, amounts)
        if (not final or final.supplier != request["supplier"] or prior.company != company
                or prior.supplier != order.supplier or getdate(prior.posting_date) != day
                or {row.subcontracting_order_item for row in prior.items} != {line.name}
                or actual != allocations + Counter({"loss": loss})):
            frappe.throw("coating_source_conflict：该来源已有内容不同的委外收货")
        return {"docs": {"subcontracting_order": order.name, "subcontracting_receipt": prior.name}, "created": 0}
    if handover and (problem := _handover_problem(request, order, line, amounts, day)):
        return problem
    left = request.get("remaining_quantity")
    plan = _plan_coating_receipt(request, order, line, amounts, day)
    if plan.get("status") == "needs_review":
        return plan
    if left is not None and _number(left) != plan["remaining_quantity"]:
        frappe.throw("coating_remaining_quantity_mismatch：原话剩余数和委外订单对不上")
    allocations = _receipt_allocations(line, destinations, plan["amounts"])
    if not allocations:
        frappe.throw("coating_loss_only_requires_review：原生委外收货须有实际回片，整批损耗请复核")
    if handover:
        result = _receive_handover(request, company, order, line, allocations, plan)
    else:
        receipt = _submit_receipt(request, order, line, key, allocations, loss, plan["posting_time"], plan["remarks"], plan)
        result = {"docs": {"subcontracting_order": order.name, "subcontracting_receipt": receipt.name}, "created": 1}
    if plan["close_order"]:
        # 提交收货已经更新了委外单的实收数，原生关单须读取更新后的状态。
        set_subcontracting_order_status(order.name, "Closed")
    if not request.get("preview"):
        for field in ("subcontracting_receipt", "next_subcontracting_receipt"):
            if name := result["docs"].get(field):
                _attach(RECEIPT, name, _refs(request, files), files)
    return {**result, "receipt_plan": plan}


def _submit_receipt(request, order, line, key, allocations, loss, posting_time, remarks, plan=None):
    from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import make_subcontracting_receipt

    rejected = {request["destinations"]["defective"], request["destinations"]["scrap"]}
    previous = frappe.flags.args
    try:
        frappe.flags.args = {"items": [{"name": line.name, "qty": sum(allocations.values()) + loss}]}
        receipt = make_subcontracting_receipt(order.name)
    finally:
        frappe.flags.args = previous
    original, = receipt.items
    values = original.as_dict(no_default_fields=True, no_child_table_fields=True, no_private_properties=True)
    receipt.set("items", [])
    receipt.update({"posting_date": getdate(request["posting_date"]), "set_posting_time": 1, "remarks": remarks,
                    "bizhub_source": request["bizhub_source"],
                    "set_warehouse": None, "rejected_warehouse": None})
    receipt.posting_time = posting_time
    if plan and plan["direct_ship_offset_qty"]:
        receipt.set(RECORDED_QTY, plan["recorded_received_qty"])
        receipt.set(DIRECT_SHIP_OFFSET, plan["direct_ship_offset_qty"])
    for index, (target, amount) in enumerate(allocations.items()):
        is_rejected = target in rejected
        process_loss = loss if index == 0 else 0
        receipt.append("items", {
            **values, "warehouse": line.warehouse if is_rejected else target,
            "qty": 0 if is_rejected else amount, "rejected_qty": amount if is_rejected else 0,
            "rejected_warehouse": target if is_rejected else None, "process_loss_qty": process_loss,
            "received_qty": amount + process_loss,
        })
    return _submit(receipt, key)


def _receive_handover(request, company, order, line, allocations, plan):
    """甲做完直接转给乙，乙送回：两道各记各的，加工费分别计。

    照 ERPNext 自带单据串：甲的委外收货收进外协仓（货没回我们这里），乙另开委外采购单和委外订单，
    再从外协仓收回到成品、次品仓。乙的委外单不发料，货就在外协仓里。
    为什么：以前送货方必须是委外单上那一家，乙送回来的一律拦下，乙那道加工费一直没记（#4791）。
    """
    handover, key = request["handover"], request["source_key"] + HANDOVER
    outside, day, loss = order.supplier_warehouse, str(getdate(request["posting_date"])), plan["amounts"]["loss"]
    total = sum(allocations.values()) + loss
    unprocessed, shipped = _number(handover.get("unprocessed_quantity") or 0), plan["direct_ship_offset_qty"]
    # 原件写明直发客户几片就按几片，没写的看账上已记的发货单。
    direct = shipped if handover.get("direct_quantity") is None else _number(handover["direct_quantity"])
    # 做了才计费：原样退回的不算；直接发给客户的、做完才成次品的都算。
    billed = total - unprocessed + direct
    if billed <= 0:
        frappe.throw("coating_outbound_mismatch：送回的都写着没加工，不能记成下一道的加工费")
    purchase, following = _submit_order({
        "source_key": key, "bizhub_source": request["bizhub_source"], "supplier": request["supplier"],
        "transaction_date": day, "fee_item": handover["fee_item"], "rate": handover["rate"], "billed_qty": billed,
        "source_warehouse": order.supplied_items[0].reserve_warehouse, "supplier_warehouse": outside,
        "items": [{"item_code": line.item_code, "warehouse": line.warehouse, "qty": total}],
    }, company)
    passed = _submit_receipt(
        request, order, line, request["source_key"], {outside: total}, 0, plan["posting_time"],
        "\n".join(filter(None, (f"{order.supplier}做完没有送回，直接转给{request['supplier']}接着做，见 {following.name}。",
                                plan["remarks"]))), plan)
    pieces = "，".join(filter(None, (
        f"送回和损耗 {total:g} 片", f"没加工退回 {unprocessed:g} 片不计" if unprocessed else "",
        f"直接发给客户 {direct:g} 片计入" if direct else "")))
    returned = _submit_receipt(
        request, following, following.items[0], key, allocations, loss, plan["posting_time"],
        "\n".join(filter(None, (f"货由{order.supplier}直接转来，见 {order.name}。加工费按 {billed:g} 片计：{pieces}。"
                                f"单价依据：{handover.get('rate_basis') or '委外价目表'}。", request.get("remarks")))))
    return {"docs": {"subcontracting_order": order.name, "subcontracting_receipt": passed.name,
                     "next_purchase_order": purchase.name, "next_subcontracting_order": following.name,
                     "next_subcontracting_receipt": returned.name}, "created": 1}


@frappe.whitelist(methods=["POST"])
def apply(payload=None):
    if WRITER_ROLE not in frappe.get_roles():
        frappe.throw("这个口子只给写账接口账号用", frappe.PermissionError)
    with write_gate():
        return _apply(payload)


def _apply(payload):
    request = _request(payload)
    company = _company()
    if request.get("company") != company:
        frappe.throw("委外单据的公司对不上")
    files = _decoded_files(request.get("files") or {})
    preview = bool(request.get("preview"))
    if request.get("document_choices") and not preview:
        recheck(request)
    elif not preview and not frappe.db.transaction_writes:
        suppliers = sorted({group["supplier"] for group in request.get("groups") or [request]})
        lock_rows([("Supplier", supplier) for supplier in suppliers])
    extra = {}
    try:
        if request["operation"] == "dispatch":
            groups = request["groups"]
            if prefix := request.get("source_prefix"):
                active_keys = set(frappe.get_list(ORDER, filters={
                    "company": company, "docstatus": 1, "bizhub_source_key": ["like", prefix + ":%"],
                }, pluck="bizhub_source_key", limit_page_length=0))
                submitted_keys = {group["source_key"] + ":order" for group in groups}
                if active_keys and {key.split("~", 1)[0] for key in active_keys} != submitted_keys:
                    frappe.throw("coating_source_conflict：该来源已办的加工方或日期发生变化")
            docs, created = {}, 0
            for group in groups:
                saved, count = _dispatch(group, company, request, files)
                docs[group["source_key"]] = saved
                created += count
        elif request["operation"] == "receive":
            result = _receive(request, company, files)
            if result.get("status") == "needs_review":
                return result
            docs, created = result["docs"], result["created"]
            if preview and request.get("receipt_choice"):
                extra["receipt_choice"] = request["receipt_choice"]
            if "receipt_plan" in result:
                extra["receipt_plan"] = result["receipt_plan"]
        else:
            frappe.throw("未知的委外操作")
        return {"status": ("preview" if preview else "applied") if created else "already_done",
                "created": created, "docs": docs, **extra}
    finally:
        if preview:
            frappe.db.rollback()
