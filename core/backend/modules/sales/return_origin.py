"""原生销售退货找原单，以及冻结旧退货的来源证据读取。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any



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
    named_invoice = reference and reference["doctype"] == "Sales Invoice"
    names = [reference["name"]] if reference and not named_invoice else sorted(delivery_names)
    rows = await ledger.erp.read_method("bizhub_erp.return_credits.origins", company=ledger.config.company,
        customer=customer, codes=sorted(item_codes or ()), names=names, before=str(before), excluded=sorted(excluded))
    result = []
    for row in rows:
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
        if named_invoice:
            row["invoice_lines"] = [b for b in row["invoice_lines"] if b["name"] == reference["name"]
                                    and (not reference.get("line") or b["line"] == reference["line"])]
            if not row["invoice_lines"]:
                continue
        elif reference and reference.get("line") and detail != reference["line"]:
            continue
        if evidence and not row.get("batch_no") and row.get("serial_and_batch_bundle"):
            row["batch_no"] = await ledger.origin_batch_number(row)
        match = _origin_evidence(row, crystal_id=crystal_id, customer_shipment_no=customer_shipment_no,
                                 original_weight=original_weight, po_number=po_number,
                                 shipment_number=shipment_number)
        if match is None:
            continue
        for field in ("returned_quantity_before", "remaining_quantity_before", "credited_quantity", "credited_ahead"):
            if row.get(field) is not None:
                row[field] = Decimal(str(row[field]))
        returned, remaining = row["returned_quantity_before"], row["remaining_quantity_before"]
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
        reference_notes = list(match.get("reference_notes") or ())
        if tolerance_note:
            reference_notes.append(tolerance_note)
        result.append({**row, **match, "reference_notes": reference_notes, "return_origin": native_reference(row),
                       "recorded_deductions": recorded_deductions(row),
                       "sold_quantity": Decimal(str(row["stock_qty"])),
                       **({"booked_weight_g": booked_weight, "measured_weight_g": measured_weight}
                          if tolerance_note and booked_weight is not None else {})})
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
        ["company", "=", ledger.config.company], ["docstatus", "=", 1], ["is_return", "=", 1], ["bizhub_source_message", "=", str(message_id)]])} if message_id else set()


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


__all__ = ["available_origins", "own_returns", "read_origins"]
