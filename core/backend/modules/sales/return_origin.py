"""原生销售退货找原单，以及冻结旧退货的来源证据读取。"""

from __future__ import annotations

from collections.abc import Mapping
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    pass


def native_reference(row: Mapping[str, Any]) -> dict[str, str]:
    return {"doctype": row["doctype"], "name": row["name"], "line": row["detail_name"]}


def recorded_deductions(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """这一行原发货上已经记过的扣重（每个来源一条）；来源是退货案的带上案号，读单和负责方都看得见。"""
    import json
    import re

    raw = row.get("bizhub_billing_deductions")
    recorded = (json.loads(raw) if isinstance(raw, str) and raw else raw) or {}
    result = []
    for source, value in sorted(recorded.items()):
        case = re.fullmatch(r"(?:sales_return_cases|return_case):(\d+)", source)
        result.append({"source": source, "qty": (value or {}).get("qty"), "date": (value or {}).get("date"),
                       **({"return_case_id": int(case.group(1))} if case else {})})
    return result


def reference_key(reference: Mapping[str, str]) -> str:
    return ":".join(reference[key] for key in ("doctype", "name", "line"))


def returned_quantity(originals, returns, *, link, measure, excluded=(), delivery_origins=None):
    """Compute per-line returns and the remaining document/item cap ERPNext checks on submit."""
    groups = defaultdict(list)
    for row in originals:
        groups[row["name"], row["item_code"]].append(row)
    by_line, by_item = defaultdict(Decimal), defaultdict(Decimal)
    uncertain = set()
    for row in returns:
        if row["name"] in excluded:
            continue
        group = row["return_against"], row["item_code"]
        lines = groups.get(group, ())
        if not lines:
            continue
        amount = abs(Decimal(str(row[measure])))
        detail = row.get(link)
        if not detail and delivery_origins is not None:
            original_delivery = delivery_origins.get(row.get("dn_detail"))
            matched = [line["detail_name"] for line in lines if original_delivery and
                       line.get("dn_detail") == original_delivery]
            if len(matched) == 1:
                detail = matched[0]
        if not detail and len(lines) == 1:
            detail = lines[0]["detail_name"]
        if detail not in {line["detail_name"] for line in lines}:
            uncertain.add(group)
        else:
            by_line[detail] += amount
        by_item[group] += amount

    result = {}
    for group, lines in groups.items():
        if group in uncertain:
            continue
        group_remaining = sum(Decimal(str(row[measure])) for row in lines) - by_item[group]
        for row in lines:
            sold = Decimal(str(row[measure]))
            returned = by_line[row["detail_name"]]
            result[row["detail_name"]] = (returned, max(Decimal(0), min(sold - returned, group_remaining)))
    return result


def _number(value):
    return str(value or "").strip().upper()


def _origin_evidence(row, *, crystal_id, customer_shipment_no, original_weight, po_number, shipment_number):
    # 所有者 2026-11-27 原话：“只看编号，不看重量”。重量只记数、对账，不参与认原发货。
    # 来件写的原发重量和这一行不一样，只摆出 weight_matches 和一句备注，不因此不认。
    if not (crystal_id or customer_shipment_no):
        return {}
    # ERPNext names a batch item-code:internal-number@receipt. Keep the full
    # batch for stock posting and show the internal number to the model.
    batch = str(row.get("batch_no") or "")
    internal = batch.removeprefix(f'{row["item_code"]}:').partition("@")[0]
    external = str(row.get("bizhub_customer_shipment_no") or "")
    numbers = {_number(value) for value in (crystal_id, customer_shipment_no) if value}
    aliases = {_number(internal), _number(external), _number(batch),
               _number(batch.removeprefix(f'{row["item_code"]}:'))} - {""}
    number_matches = bool(numbers) and numbers <= aliases
    weight_matches = original_weight is not None and Decimal(str(row["stock_qty"])) == original_weight
    if not number_matches:
        return None
    notes = []
    if original_weight is not None and not weight_matches:
        notes.append(f'来件原发重量 {original_weight:f} 克与原发货 {row["stock_qty"]} 克不一样')
    if po_number and _number(po_number) != _number(row.get("po_no")):
        notes.append(f'来件采购单号 {po_number} 与原发货 {row.get("po_no") or "未填写"} 对不上')
    if shipment_number and _number(shipment_number) != _number(row["name"]):
        notes.append(f'来件单号 {shipment_number} 与原发货 {row["name"]} 对不上')
    return {"crystal_id": internal, "customer_shipment_no": external, "number_matches": number_matches,
            "weight_matches": weight_matches, "reference_notes": notes}


async def read_origins(ledger, *, customer, item_codes, stock_unit, before, needed=0, batch_no=None,
                       reference=None, delivery_names=(), date_hint=None, excluded=(), crystal_id=None,
                       customer_shipment_no=None, original_weight=None, po_number=None, shipment_number=None,
                       physical=True, posted_before=None, weight_tolerance_g=None):
    """Return every viable physical source and its exact native links, with the latest displayed first."""
    evidence = bool(crystal_id or customer_shipment_no)  # 所有者 2026-11-27 原话：“只看编号，不看重量”
    if not customer or not before or (not item_codes and not evidence):
        return []
    if reference is not None and (not isinstance(reference, Mapping)
                      or reference.get("doctype") not in ("Delivery Note", "Sales Invoice")
                      or not reference.get("name") or (evidence and not reference.get("line"))):
        return []
    original_weight = Decimal(str(original_weight)) if original_weight is not None else None
    if original_weight is not None and (not original_weight.is_finite() or original_weight <= 0):
        raise ValueError("原发重量须大于零")
    # Verify competing lines too, even when the model has supplied its choice.
    selected = reference if evidence else None
    if selected:
        reference = None
    named_delivery = reference and reference["doctype"] == "Delivery Note"
    named_invoice = reference and reference["doctype"] == "Sales Invoice"
    if named_invoice:
        invoices = await ledger.return_invoice_lines(
            customer=customer, item_codes=item_codes, names=[reference["name"]], before=before)
        delivery_names = {row["delivery_note"] for row in invoices if row.get("delivery_note")}
    else:
        invoices = []
    deliveries = [] if named_invoice and not delivery_names else await ledger.shipment_lines(
        end=before, customer=customer, item_codes=item_codes,
        names=[reference["name"]] if named_delivery else delivery_names, origin_fields=True)
    # Keep siblings on a matched document for ERPNext's document/item cap.
    # Query linked invoices only for the rows that can match this evidence.
    delivery_ids = {row["detail_name"] for row in deliveries}
    if evidence:
        relevant = []
        for row in deliveries:
            if row.get("stock_uom") != stock_unit:
                continue
            if not row.get("batch_no") and row.get("serial_and_batch_bundle"):
                row["batch_no"] = await ledger.origin_batch_number(row)
            if _origin_evidence(row, crystal_id=crystal_id, customer_shipment_no=customer_shipment_no,
                                original_weight=original_weight, po_number=po_number,
                                shipment_number=shipment_number) is not None:
                relevant.append(row)
        delivery_ids = {row["detail_name"] for row in relevant}
        documents = {row["name"] for row in relevant}
        deliveries = [row for row in deliveries if row["name"] in documents]
    if not named_invoice and delivery_ids:
        invoices = await ledger.return_invoice_lines(
            customer=customer, item_codes=item_codes, delivery_details=delivery_ids, before=before)
    direct = []
    if named_invoice:
        direct = [row for row in invoices if row.get("update_stock") and
                  not row.get("delivery_note") and not row.get("dn_detail")]
    elif not named_delivery and not delivery_names and (item_codes or evidence):
        direct = await ledger.return_invoice_lines(
            customer=customer, item_codes=item_codes, stock_only=True, before=before)
    delivery_returns = []
    if deliveries:
        delivery_returns = await ledger.shipment_lines(
            end=None, customer=customer, item_codes=item_codes,
            return_against={row["name"] for row in deliveries}, origin_fields=True)
    delivery_qty = returned_quantity(deliveries, delivery_returns, link="dn_detail", measure="stock_qty", excluded=excluded)
    invoice_qty, invoice_stock_qty = {}, {}
    invoice_names = {row["name"] for row in [*invoices, *direct]}
    if invoice_names:
        invoice_returns = await ledger.return_invoice_lines(
            customer=customer, item_codes=item_codes, return_against=invoice_names)
        invoice_originals = await ledger.return_invoice_lines(
            customer=customer, item_codes=item_codes, names=invoice_names, before=before)
        delivery_links = {row["detail_name"]: row.get("dn_detail") for row in delivery_returns}
        other_returns = {row["delivery_note"] for row in invoice_returns
                         if row.get("delivery_note") and row.get("dn_detail") not in delivery_links
                         and not row.get("sales_invoice_item")}
        if other_returns:
            other_rows = await ledger.shipment_lines(end=None, customer=customer, item_codes=item_codes,
                names=other_returns, include_returns=True, origin_fields=True)
            delivery_links.update({row["detail_name"]: row.get("dn_detail") for row in other_rows if row.get("is_return")})
        invoice_qty = returned_quantity(
            invoice_originals, invoice_returns, link="sales_invoice_item", measure="qty", excluded=excluded,
            delivery_origins=delivery_links,
        )
        invoice_stock_qty = returned_quantity(
            direct, [row for row in invoice_returns if row.get("update_stock")],
            link="sales_invoice_item", measure="stock_qty", excluded=excluded,
        )
    by_delivery = defaultdict(list)
    for row in invoices:
        if row.get("dn_detail") in delivery_ids:
            by_delivery[row["dn_detail"]].append(row)
    selected_deliveries = {
        row["dn_detail"] for row in invoices
        if named_invoice and row.get("dn_detail") and (not reference.get("line") or
                                                       row["detail_name"] == reference["line"])
    }
    result = []
    for row in [*deliveries, *direct]:
        detail = row["detail_name"]
        if ((item_codes and row["item_code"] not in item_codes) or row.get("stock_uom") != stock_unit
                or row.get("customer") != customer or str(row["posting_date"]) > str(before)):
            continue
        if (posted_before and str(row["posting_date"]) == str(before)
                and str(row.get("posting_time") or "")[:8] > posted_before):
            continue
        if not evidence and date_hint and str(row["posting_date"]) != str(date_hint):
            continue
        if batch_no and not await ledger.origin_batch(row, batch_no):
            continue
        if named_invoice and row["doctype"] == "Delivery Note":
            if detail not in selected_deliveries:
                continue
        elif reference and reference.get("line") and detail != reference["line"]:
            continue
        from_delivery = row["doctype"] == "Delivery Note"
        if evidence and not from_delivery and not row.get("batch_no") and row.get("serial_and_batch_bundle"):
            row["batch_no"] = await ledger.origin_batch_number(row)
        match = _origin_evidence(row, crystal_id=crystal_id, customer_shipment_no=customer_shipment_no,
                                 original_weight=original_weight, po_number=po_number,
                                 shipment_number=shipment_number)
        if match is None:
            continue
        stock_capacity = delivery_qty if from_delivery else invoice_stock_qty
        returned, remaining = stock_capacity.get(detail, (None, None))
        if not from_delivery:
            financial_capacity = invoice_qty.get(detail)
            remaining = (min(remaining, financial_capacity[1] * Decimal(str(row["conversion_factor"])))
                         if remaining is not None and financial_capacity else None)
        booked_weight = None
        measured_weight = None
        tolerance_note = None
        whole_piece_weight_check = bool(physical and evidence and stock_unit == "克" and Decimal(str(needed or 0)) > 0)
        if whole_piece_weight_check:
            from .return_writes import resolve_whole_piece_return_weight

            if remaining is None or returned > 0 or remaining <= 0:
                return []
            ledger_settings = getattr(ledger, "settings", None)
            booked_weight, tolerance_note = resolve_whole_piece_return_weight(
                remaining,
                needed,
                tolerance_g=weight_tolerance_g,
                settings=ledger_settings if isinstance(ledger_settings, Mapping) else None,
            )
            if booked_weight is None:
                # 实测克重与原发货克重差值超过容差（默认 1.0g，偏轻或偏重均停下）：不静默入账，交上层转值班台问人（#4130）。
                return []
            measured_weight = Decimal(str(needed))
        elif remaining is None or (physical and (remaining <= 0 or remaining < needed or
                                                 (crystal_id or customer_shipment_no) and returned > 0)):
            # An unavailable identity match cannot disambiguate an otherwise
            # identical line. A slice query without crystal evidence can skip it.
            if evidence:
                return []
            continue
        linked = by_delivery[detail] if from_delivery else [row]
        # 退货一经确认就先对原销售行开红字冲减应收，实物到仓只入库（所有者 12-16「退货立刻就冲红 应收就减掉」，
        # 按月对账的客户同样适用）。整块按编号认的退货才算：这一行唯一那张原销售行上已冲的量（提前冲的、到仓冲的、
        # 扣重的都算），减去已退回的量，就是还没被实物用掉的提前冲红量。按件按规格退的行几块共用一行，分不清是哪次冲的，不算。
        credited = credited_ahead = None
        if evidence and len(linked) == 1:
            factor = Decimal(str(linked[0]["conversion_factor"] or 1))
            credit = invoice_qty.get(linked[0]["detail_name"])
            if credit is not None and returned is not None:
                credited = credit[0] * factor
                credited_ahead = max(Decimal(0), credited - returned)
        reference_notes = list(match.get("reference_notes") or ())
        if tolerance_note:
            reference_notes.append(tolerance_note)
        result.append({**row, **match, "reference_notes": reference_notes, "return_origin": native_reference(row),
                       "recorded_deductions": recorded_deductions(row),
                       "sold_quantity": Decimal(str(row["stock_qty"])), "returned_quantity_before": returned,
                       "remaining_quantity_before": remaining,
                       "credited_quantity": credited, "credited_ahead": credited_ahead or Decimal(0),
                       **({"booked_weight_g": booked_weight, "measured_weight_g": measured_weight}
                          if tolerance_note and booked_weight is not None else {}),
                       "invoice_lines": [
                           {**native_reference(invoice), "rate": invoice["rate"],
                            "conversion_factor": invoice["conversion_factor"], "uom": invoice["uom"],
                            "remaining_quantity": invoice_qty.get(invoice["detail_name"], (None, None))[1],
                            "credited_ahead": (credited_ahead or Decimal(0)) / Decimal(str(invoice["conversion_factor"] or 1))}
                           for invoice in linked
                       ]})
    if selected:
        if len(result) != 1:
            return []
        origin = result[0]
        proofs = [origin["return_origin"], *origin["invoice_lines"]]
        if not any(all(proof[field] == selected[field] for field in ("doctype", "name", "line"))
                   for proof in proofs):
            return []
    return sorted(result, key=lambda row: (str(row["posting_date"]), str(row.get("posting_time") or ""),
                                          row["name"], row["detail_name"]), reverse=True)


def case_claim_conflict(candidates, *, switching_to_physical):
    """An item may claim one outgoing line; switching an existing deduction is an explicit case action."""
    if len(candidates) != 1:
        return {"reason": "formal_relation_ambiguous" if candidates else "formal_relation_missing",
                "candidate_return_origins": [candidate["return_origin"] for candidate in candidates]}
    origin, = candidates
    deductions = origin.get("recorded_deductions") or []
    if deductions and not switching_to_physical:
        return {"reason": "return_item_line_already_deducted", "candidate_return_origins": [origin["return_origin"]],
                "recorded_deductions": deductions, "candidate_return_case_ids": sorted(
                    {row["return_case_id"] for row in deductions if "return_case_id" in row})}
    return None


async def own_returns(ledger, message_id) -> set[str]:
    """这条消息自己记过的退货单和红字。同一条消息再读一遍时先把它们放开：退完了的那行没有余量，不放开就认不回原来那张。"""
    return {row["name"] for doctype in ("Delivery Note", "Sales Invoice") for row in await ledger.erp.list(doctype, fields=["name"], live=True, filters=[
        ["docstatus", "=", 1], ["is_return", "=", 1], ["bizhub_source_message", "=", str(message_id)]])} if message_id else set()


async def available_origins(ledger, *, customer, customer_known, codes, unit, reference, return_date, needed,
                            tracking, date_hint, batch_no, invoice_name, message_id=None):
    """按件退的货：这家、这些规格还接得住这么多的原发货行。"""
    delivery_names = ()
    if tracking:
        delivery_names = {row["name"] for row in await ledger.delivery_waybills([tracking])
                          if row.get("customer") == customer and not row.get("is_return")}
        if not delivery_names:
            return [], "return_origin_missing"
        if reference and reference["doctype"] == "Delivery Note" and reference["name"] not in delivery_names:
            return [], "return_origin_missing"
    if not codes or not customer_known:
        return [], "return_origin_missing"
    rows = await read_origins(ledger, customer=customer, item_codes=codes, stock_unit=unit, before=return_date, delivery_names=delivery_names,
                              date_hint=date_hint, batch_no=batch_no, needed=needed, reference=reference, excluded=await own_returns(ledger, message_id))
    if tracking:
        rows = [row for row in rows if row["doctype"] == "Delivery Note" and row["name"] in delivery_names]
    if invoice_name:
        rows = [row for row in rows if any(invoice["name"] == invoice_name for invoice in row["invoice_lines"])]
        for row in rows:
            row["invoice_lines"] = [invoice for invoice in row["invoice_lines"] if invoice["name"] == invoice_name]
    return rows, None if len(rows) == 1 else ("return_origin_ambiguous" if rows else "return_origin_missing")


__all__ = ["available_origins", "own_returns", "read_origins", "returned_quantity"]
