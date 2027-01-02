"""Build, submit and read the existing ERPNext subcontracting documents."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from backend.kernel.runtime.public import SourceKey, is_preview_only
from backend.modules.inventory.public.erpnext import waybill_numbers
from backend.modules.platform.operations.public import LedgerError, base_key, call_ledger_method

from .erpnext_stock_adapter import _business_clock, recorded_on_message

ORDER = "Subcontracting Order"
RECEIPT = "Subcontracting Receipt"
METHOD = "bizhub_erp.subcontracting.apply"


@dataclass(frozen=True)
class DispatchLine:
    supplier: str
    day: str
    item_code: str
    warehouse: str
    quantity: int
    spec: str
    waybills: tuple[str, ...]
    masters: list[dict]


def source_key(source, *, receipt=False):
    return f"subcontracting:{'receive' if receipt else 'send'}:{source.text()}"


async def dispatch_request(command, lines, *, source_warehouse, supplier_warehouse, default_rate, fee_item, price_rows):
    groups = defaultdict(lambda: {"rows": defaultdict(int), "waybills": [], "masters": {}, "specs": {}})
    for line in lines:
        group = groups[line.supplier, line.day]
        group["rows"][line.item_code, line.warehouse] += line.quantity
        group["specs"][line.item_code] = line.spec
        group["waybills"].extend(line.waybills)
        for action in line.masters:
            group["masters"][action["doctype"], action["name"]] = action

    prefix = source_key(command.source)
    results = []
    for index, ((vendor, day), group) in enumerate(sorted(groups.items()), start=1):
        rows = await price_rows(vendor, day, [{"item_code": code, "warehouse": target, "qty": qty}
                                               for (code, target), qty in sorted(group["rows"].items())],
                                group["specs"])
        results.append({
            "source_key": f"{prefix}:{index}", "bizhub_source": f"{command.doc_type}:{command.source.text()}",
            "supplier": vendor, "transaction_date": day, "rate": default_rate,
            "fee_item": await fee_item(vendor), "items": rows,
            "source_warehouse": source_warehouse, "supplier_warehouse": supplier_warehouse,
            "waybill_no": ", ".join(dict.fromkeys(group["waybills"])) or None,
            "masters": list(group["masters"].values()),
        })
    return {"operation": "dispatch", "source_prefix": prefix, "groups": results}


async def handover_terms(ledger, *, order, supplier, item_code, spec, day, unprocessed, fee_item, price_rows, direct=None):
    """送回来的不是委外单上那一家：可能是上一家做完直接转给它接着做的，给出它那道的费用货品和单价。

    是不是真的转交、是哪一批、数够不够，由账本核（``bizhub_erp.subcontracting``）；这里只从价目表取价。
    同一家送回的、查不到它做哪道加工的，返回 None，照原来的规矩办。"""
    if not order or (await ledger.erp.get(ORDER, order))["supplier"] == supplier:
        return None
    try:
        fee = await fee_item(supplier)
    except LedgerError:
        return None
    priced, = await price_rows(supplier, day, [{"item_code": item_code}], {item_code: spec})
    return {"fee_item": fee, "rate": priced["rate"], "rate_basis": priced.get("rate_basis"),
            "unprocessed_quantity": unprocessed, "direct_quantity": direct}


async def write_subcontracting(db, open_ledger, prepare, *, dry_run, submitted_at, remarks):
    dry_run = dry_run or is_preview_only()
    posting_time = _business_clock(submitted_at)
    ledger = open_ledger()
    try:
        await ledger.read_warehouse_settings()
        action, message_id = await prepare(ledger)
        groups = action["groups"] if action["operation"] == "dispatch" else (action,)
        if action["operation"] == "dispatch" and groups:  # 发外协不走库存写账口，这一问照样要问；送回的由扩展包认
            sent = await recorded_on_message(ledger, groups[0]["bizhub_source"], {group["source_key"]: {"doctype": "Stock Entry", "doc": {
                "supplier": group["supplier"], "items": [{**row, "warehouse": None, "s_warehouse": group["source_warehouse"],
                                                          "t_warehouse": group["supplier_warehouse"]} for row in group["items"]]}} for group in groups}) or {}
            groups = action["groups"] = [group for group in groups if group["source_key"] not in sent]
            if not groups:
                return {"created": 0, "cancelled": 0, "unchanged": len(sent), "requests": 0, "documents": sorted(sent.values())}
        for group in groups:
            group["posting_time"] = posting_time
        request = {**action, "company": ledger.config.company, "remarks": remarks,
                   "evidence_message_ids": [message_id] if message_id else []}
    finally:
        await ledger.close()
    from backend.kernel.runtime.public import document_choices
    choices = document_choices.get()
    if not dry_run and choices:
        request["document_choices"] = [c for c in choices.values() if c.get("result", {}).get("scope")]
        if "receipt" in choices:
            request["receipt_choice"] = choices["receipt"]
    result = await call_ledger_method(open_ledger, METHOD, request, preview=dry_run, db=db)
    if isinstance(choices, dict) and result.get("receipt_choice"):
        choices["receipt"] = result["receipt_choice"]
    if result.get("status") == "needs_review":
        return result
    docs = result["docs"]
    groups = [docs] if action["operation"] == "receive" else list(docs.values())
    unchanged = result["status"] == "already_done"
    output = {
        "created": result["created"], "cancelled": 0, "unchanged": len(groups) if unchanged else 0,
        "requests": 0 if unchanged else 1, "documents": [name for group in groups for name in group.values()],
        "subcontracting_order": docs.get("subcontracting_order"), "native_documents": docs,
    }
    if not dry_run:
        kinds = {"purchase_order": "Purchase Order", "subcontracting_order": ORDER, "stock_entry": "Stock Entry",
                 "subcontracting_receipt": RECEIPT}
        output["erp_documents"] = [(kinds[field.removeprefix("next_")], name) for group in groups for field, name in group.items()]
    if "receipt_plan" in result:
        output["receipt_plan"] = result["receipt_plan"]
    return output


async def read_sources(open_ledger, *, sources, receipt, receipt_suffix):
    ledger = open_ledger()
    try:
        refs = []
        for source in sources:
            if receipt:
                if ":" not in source.ref and not receipt_suffix:
                    continue
                receipt_source = source if ":" in source.ref else SourceKey(source.kind, f"{source.ref}:{receipt_suffix}")
                key = source_key(receipt_source, receipt=True)
            else:
                key = source_key(source)
            doctype, day = (RECEIPT, "posting_date") if receipt else (ORDER, "transaction_date")
            rows = await ledger.erp.list(doctype, fields=["name", "docstatus", "bizhub_source_key", day], filters=[
                ["company", "=", ledger.config.company], ["bizhub_source_key", "like", key + ("%" if receipt else ":%")],
            ])
            for row in rows:
                recorded_key = base_key(row["bizhub_source_key"])
                same_source = recorded_key == key if receipt else recorded_key.startswith(key + ":")
                if not same_source or row["docstatus"] not in {1, 2}:
                    continue
                refs.append({**row, "doctype": doctype, "posting_date": row[day]})
        return refs
    finally:
        await ledger.close()


async def read_order_lines(ledger, *, supplier_warehouse, outcomes_by_warehouse, outstanding_method,
                           vendor=None, order=None, waybills=None, business_date=None):
    """One native projection for candidates, cards, fees, logistics and the dashboard."""
    lines = await ledger.erp.call(outstanding_method, warehouse=supplier_warehouse, company=ledger.config.company,
                                  as_of=str(business_date) if business_date else None)
    wanted = {str(value).strip().upper() for value in waybills} if waybills is not None else None
    result = []
    for row in lines.values():
        if (vendor and row["supplier"] != vendor) or (order and row["name"] != order):
            continue
        sent = row["sent"]
        numbers = defaultdict(list)
        for name, (tracking, _) in sent.items():
            for number in waybill_numbers(tracking):
                numbers[number].append(name)
        if wanted is not None and not wanted.intersection(numbers):
            continue
        outcomes = defaultdict(Decimal)
        for target, qty in row["outcomes"].items():
            if outcome := outcomes_by_warehouse.get(target, target if target == "loss" else None):
                outcomes[outcome] += Decimal(str(qty))
        result.append({
            **row, "subcontracting_order": row["name"], "outcomes": outcomes,
            **{key: Decimal(str(row[key])) for key in ("sent_quantity", "remaining_quantity", "reported_quantity_limit", "direct_ship_offset")},
            "waybills": list(numbers), "waybill_stock_entries": dict(numbers),
            "notes": "；".join(dict.fromkeys(note for _, note in sent.values() if note)) or None,
            "source": row.get("bizhub_source"), "stock_entry": next(iter(sent)) if len(sent) == 1 else None,
            "output_treatment_state": outcomes_by_warehouse.get(row["warehouse"]),
        })
    return result
