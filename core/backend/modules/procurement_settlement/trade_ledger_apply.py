"""把采购读单命令交给原生采购、收货入口。"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import finite_decimal
from backend.modules.platform.agent_runtime.public import read_together
from backend.modules.platform.operations.public import message_write_date, recorded_question
from backend.modules.platform.source_ingress.public import SourceMessage

from . import procurement_money
from .erpnext_ledger import Ledger, LedgerError, LedgerUnavailable
from .ledger_documents import purchase_lines
from .policy import procurement_settlement_policy


def _procurement_batch_command(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    business_date,
    source_kind: str,
    confirmed_correction: bool = False,
):
    """用同一来源消息标识采购批次和明细。"""

    from backend.kernel.runtime.public import DocumentCommand, SourceKey

    registration = {
        "source_message_id": message.source_message_id,
        "source_group_name": message.group_name,
        "sender": message.sender,
        "batch_kind": str(payload.get("batch_kind") or "").strip(),
        "reported_date_text": str(payload.get("reported_date_text") or "").strip(),
        "summary": str(payload.get("summary") or "").strip(),
        "notes": str(payload.get("notes") or "").strip(),
        "source_kind": str(source_kind or "").strip(),
    }
    return DocumentCommand(
        doc_type="procurement_batch",
        source=SourceKey("msg", str(int(message.id))),
        payload={
            **dict(payload),
            "business_date": business_date.isoformat(),
            "batch_registration": registration,
        },
        idempotency_key=f"procurement_batch:msg:{int(message.id)}",
        actor=str(source_kind or "trade_ledger-agent"),
        reason=str(payload.get("notes") or "").strip(),
        confirmed_correction=bool(confirmed_correction),
    )


async def preview_procurement_batch_payload(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
    confirmed_correction: bool = False,
) -> dict[str, Any]:
    """用 ERPNext 采购入口预览，试写后撤回。"""

    from backend.kernel.runtime.public import preview_only

    with preview_only():
        return await _put_procurement_batch_direct(
            payload=payload, message=message, db=db, source_kind="trade_ledger_agent",
            confirmed_correction=confirmed_correction,
        )


async def apply_procurement_batch_payload(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    confirmed_correction: bool = False,
) -> dict:
    """通过 ERPNext 原生采购单据记账和收货。"""

    return await _put_procurement_batch_direct(
        payload=payload, message=message, db=db, source_kind=source_kind,
        confirmed_correction=confirmed_correction,
    )


async def _put_procurement_batch_direct(*, payload, message, db, source_kind, confirmed_correction=False):
    """群里报的采购：把读出来的行翻成共用收货入口认的样子，按家交给它。查重、写账、挂图都在那边，这里不另做。"""
    from backend.kernel.runtime.public import DocumentKernelError, document_catalog, is_preview_only
    from backend.modules.trade_core.public import ROUNDING_TAIL

    preview = is_preview_only()
    result_base = {"type": "procurement_batch", "created": 0, **({"dry_run": True} if preview else {})}
    policy = procurement_settlement_policy()
    business_date = await message_write_date(db, payload, message, "procurement_batch", field="business_date", aliases=())
    if business_date is None:
        return {**result_base, "error": "no_message_business_date"}
    command = _procurement_batch_command(
        payload=payload, message=message, business_date=business_date, source_kind=source_kind,
        confirmed_correction=confirmed_correction,
    )
    owner = document_catalog().spec(command.doc_type).owner
    try:
        doc = await owner.normalize(db, command.payload, command)
        if not doc.lines:
            return {**result_base, "error": "procurement_entries_missing"}
        if review := sorted({item.code for item in await owner.validate(db, doc, None) if item.mode == "review"}):
            return {**result_base, "error": "procurement_batch_review_required", "violations": review}
        stock_lines = await policy.purchase_stock_weights(db, doc.lines)
        lines = await purchase_lines(db, doc.lines, expense_only=stock_lines)
        if agreements := await _settle_fees(db, policy, doc.lines, lines, stock_lines, business_date=business_date, source=command.source.text(),
                                            agreement_only=payload.get("procurement_stage") == "contract_only"):
            # 价目表和委外单上已有这一价，只核对、不写账：报“已办过”，不报“可以写”，否则写后回读永远核不上（#4791）。
            return {**result_base, "status": "already_fulfilled", "decision": "fee_agreement", "fee_agreements": agreements}
        if stock_lines:
            await policy.prepare_purchase_stock(db, business_date, doc.lines, lines, stock_lines)
        await _late_receipts(lines)
        if (off := [
                f"{line['item_name']} {line['qty']} × {line['stated_rate']} 是 {Decimal(str(line['stated_rate'])) * Decimal(line['qty']):,.2f} 元，写的金额是 {line['amount']:,.2f} 元"
                for line in lines if line["amount"] is not None and line.get("stated_rate") and line["qty"]
                and abs(Decimal(str(line["stated_rate"])) * Decimal(line["qty"]) - line["amount"]) > ROUNDING_TAIL]) and not confirmed_correction:
            # 单价乘数量不等于金额，多半是读错了一个数：对着原图核好再记，不照错的记（总管 12-29，和 #5274 同一条）。
            said = "；".join(off) + "。对着原图看：读错的改过来；原件自己就这么写的，点“按原样入账”，照金额记"
            return {**result_base, "error": said, "risk_code": "numeric_closure_failed", "error_field": "entries", "observed_value": {"say": said}}
        basis = "；".join(dict.fromkeys(str(value).strip() for value in (
            *(f"{one}，按写的金额记" for one in off),  # 人看过原件、认了照金额记的，单上留一句按什么记的
            payload.get("summary"), payload.get("notes"), *(line.get("notes") for line in doc.lines)
        ) if str(value or "").strip()))
        booked = await _as_receipts(lines, doc.lines, payload=payload, message=message, db=db, basis=basis, preview=preview)
        return {**result_base, **booked, **({} if booked.get("error") else policy.purchase_stock_result(
            doc.lines, stock_lines, booked["purchase_documents"], preview=preview, stale=False))}
    except (DocumentKernelError, LedgerError, LedgerUnavailable, ValueError) as exc:
        return {**result_base, "error": str(exc), "risk_code": getattr(exc, "risk_code", None)}


async def _settle_fees(db, policy, rows, lines, stock_lines, *, business_date, source: str, agreement_only: bool) -> list[dict[str, Any]]:
    """外协加工费认到是哪张委外单的哪一行，写回 ``lines``；认不出的标上，由账本逐行摆给看原文的人。
    只是合同或费用约定（还没回货、没开账）的不计费，只核对约定单价已在委外价目表上，回核对结果；回货后由结算按实收计费。"""
    from backend.kernel.runtime.public import DocumentKernelError

    from .subcontract_fees import subcontract_fee_policy

    agreements = []
    for row, line in zip(rows, lines, strict=True):
        if row.get("purchase_receipt_item") and row["line_key"] not in stock_lines:
            raise DocumentKernelError(policy.receipt_item_mismatch_message, risk_code="reference_ambiguous")
        order, fee = row.get("subcontracting_order"), subcontract_fee_policy([row["item_name"]])
        if order and fee is None:
            raise DocumentKernelError("subcontract_outbound_mismatch", order, risk_code="reference_ambiguous")
        if fee is None:
            continue
        choices, spec = await policy.fee_outbounds(db, vendor=line["supplier"], subcontracting_order=order), fee.spec_key(row.get("spec") or "")
        matches = [item for item in choices if item["sent_date"] <= business_date and (not spec or fee.spec_key(item["spec"]) == spec)
                   and (order or item["source"] == f"{fee.subcontract_doc_type}:{source}")]
        if len(matches) == 1:
            line.update(fee=True, subcontracting_order=matches[0]["subcontracting_order"], purchase_order_item=matches[0]["purchase_order_item"])
            if agreement_only:
                agreements.append(await policy.fee_agreement(
                    db, vendor=line["supplier"], fee_name=row["item_name"], outbound=matches[0],
                    agreed_rate=finite_decimal(row.get("unit_price")), agreed_spec=row.get("spec"), quantity=row.get("quantity")))
        elif order or agreement_only:
            raise DocumentKernelError("subcontract_outbound_mismatch", "请核对加工费对应的委外订单和规格", risk_code="reference_ambiguous")
        else:
            line["fee"] = True
    if agreements and len(agreements) != len(lines):
        raise DocumentKernelError("加工费约定和要记账的采购在同一份来源里，请分开核对", risk_code="reference_ambiguous")
    return agreements


async def _late_receipts(lines) -> None:
    """货早收了、价后来才定的，先认准是哪张收货单；票上没写数量的，就是那一行收的数（单价乘数量要拿它核）。"""
    if not (chosen := [line for line in lines if line.get("purchase_receipt_item")]):
        return
    ledger = Ledger.open()
    try:
        for line in chosen:
            found = await ledger.erp.list("Purchase Receipt", fields=["name", "`tabPurchase Receipt Item`.qty as qty"], live=True, filters=[
                ["docstatus", "=", 1], ["is_return", "=", 0], ["company", "=", ledger.config.company], ["supplier", "=", line["supplier"]],
                ["Purchase Receipt Item", "name", "=", line["purchase_receipt_item"]], ["Purchase Receipt Item", "item_code", "=", line["item_code"]]])
            if len(found) != 1:
                raise LedgerError(f"选的那行收货不是{line['supplier']}的{line['item_name']}，或者已经作废、退了，请核对是哪张收货单")
            line["receipt"], line["qty"] = found[0]["name"], line["qty"] or str(found[0]["qty"])
    finally:
        await ledger.close()


async def _houses(lines, rows, *, payload, message, basis: str) -> list[dict[str, Any]]:
    """一条消息报的几行采购，分成几张单：一家一张；货到没到、挂哪张原单不一样的再分开。"""
    houses: dict[tuple, dict[str, Any]] = {}
    ledger = Ledger.open()
    try:
        for at, (line, row) in enumerate(zip(lines, rows, strict=True)):
            receipt, only, original = line.get("received") or {}, None, ""
            if line.get("receipt"):  # 从那张收货单补开应付
                only, original = "late_bill", line["receipt"]
            elif order := line.get("subcontracting_order"):
                only, original = "bill", (await ledger.erp.get("Subcontracting Order", order, live=True))["purchase_order"]
            elif line.get("receipt_only_rate") is not None:
                only = "goods"
            elif line["arrived"] is False and not receipt:
                only = "bill"
            rate = line.get("receipt_only_rate") if only == "goods" else line.get("stated_rate") if line["amount"] is None else None
            if line["amount"] is not None:
                rate = (line["amount"] / Decimal(line["qty"])).quantize(Decimal("1e-9"))
                if (rate * Decimal(line["qty"])).quantize(Decimal("0.01")) != line["amount"]:
                    raise LedgerError(f"{line['item_name']} 金额 {line['amount']:,.2f} 按数量 {line['qty']} 除出的单价乘不回原金额，请改用合适的单位或数量")
            day = line["posting_date"] if only in ("bill", "late_bill") else receipt.get("date") or line["posting_date"]
            house = houses.setdefault((line["supplier"], only, original, day, line["bill_date"], bool(line.get("fee"))), {
                "supplier_name": line["supplier"], "supplier_code": line["supplier"], "supplier_party_id": line.get("supplier_party_id") or row.get("supplier_party_id"),
                "business_date": day, "bill_date": line["bill_date"], "only": only, "original": original or None, "billed": payload.get("billed"), "fee": bool(line.get("fee")), "at": [],
                "remarks": "；".join(filter(None, (basis, line.get("receipt_only_note") if only == "goods" else ""))),
                "source_message_ids": _procurement_evidence_ids(payload, message), "lines": []})
            house["at"].append(at)
            house["lines"].append({
                "line": line.get("purchase_receipt_item") or line.get("purchase_order_item"), "item_code": line["item_code"], "item_name": line["item_name"],
                "qty": line["qty"], "uom": line["uom"] or None, "rate": None if rate is None else str(rate),
                "warehouse": receipt.get("warehouse"), "batch_no": receipt.get("batch_no"), "description": line.get("description")})
    finally:
        await ledger.close()
    return list(houses.values())


async def _as_receipts(lines, rows, *, payload, message, db, basis: str, preview: bool) -> dict[str, Any]:
    """按家交共用的收货入口记。先全部预演，都能记才真记；几家的动作攒成一次交给账本，要么都记、要么都不记。"""
    from backend.modules.trade_core.public import asked_goods, at_party, carry_out, goods_of, record_movement

    for line in lines:
        if line["qty"] is None and not line.get("purchase_receipt_item"):  # 票上没写克数：是哪次收的货，摆出来选
            return await _unbilled_receipts([line], db=db) or {"error": f"{line['item_name']} 没写数量，请核对是哪次收的货", "risk_code": "source_required_field_missing", "error_field": "entries"}
    houses = await _houses(lines, rows, payload=payload, message=message, basis=basis)
    documents, asked, results = {}, {}, []

    def mine():
        return [{"at": house["at"], "party": house["supplier_name"], "goods": goods_of(house, "purchase_receipt"), "day": house["business_date"]} for house in houses]

    own = mine()

    def others(said):  # 同一条消息另一份读数里报的几家
        found: dict[str, list] = {}
        for entry in said.get("entries") or ():
            found.setdefault(entry.get("supplier_canonical_name") or entry.get("supplier") or "", []).append({
                "item_code": entry.get("item_code") or entry.get("material_canonical_name") or entry.get("item_name"), "qty": str(entry.get("quantity") or 1), "rejected_qty": "0",
                **({"amount": str(entry["total_amount"])} if entry.get("total_amount") is not None else {})})
        return [{"party": party, "goods": goods, "day": str(said.get("business_date") or own[0]["day"])[:10]} for party, goods in found.items()]

    async def look(index: int, **more: Any) -> dict[str, Any]:
        """外协加工费收货时就自己算过了，对账单又列一遍的，问账本那一处。"""
        house, ledger = houses[index], Ledger.open()
        goods = [{**line, "po_detail": line["line"], "said": lines[at]["description"], "amount": str(lines[at]["amount"])} for line, at in zip(house["lines"], house["at"], strict=True)]
        try:
            known = await read_together(message, record_type="procurement_batch", own=own, index=index, shape=others, goods=asked_goods(own[index]["goods"]))
            seen = await ledger.erp.read_method("bizhub_erp.same_one.look", payload=json.dumps({
                "company": ledger.config.company, "supplier": house["supplier_name"], "rows": goods, "distinct_from": known["distinct_from"], **more}, ensure_ascii=False))
        finally:
            await ledger.close()
        if seen["status"] != "ask":
            return seen
        question = recorded_question(seen, goods=asked_goods(own[index]["goods"]), orders=seen["orders"], rows=[known["rows"][known["index"]]])
        return {"error": question["say"], "risk_code": "formal_relation_ambiguous", "observed_value": question}

    for index, house in enumerate(houses):
        if house["fee"] and house["original"]:
            if (seen := await look(index)).get("error"):
                return {**at_party(seen, house["supplier_name"], len({one["supplier_name"] for one in houses})), "error_field": "entries"}
            documents.update({house["at"][int(place)]: name for place, name in seen["booked"].items()})
            house["at"], house["lines"] = ([one for place, one in enumerate(house[field]) if str(place) not in seen["booked"]] for field in ("at", "lines"))
    houses = [house for house in houses if house["lines"]]
    own = mine()
    created, held = 0, []

    async def each(dry_run: bool, **more: Any) -> dict[str, Any]:
        """几家挨个过一遍，有一家停了就回它停下的话。"""
        nonlocal asked
        results.clear()
        for index, house in enumerate(houses):
            result = await record_movement(record_type="purchase_receipt", payload=house, message=message, db=db, dry_run=dry_run, batch={
                "record_type": "procurement_batch", "own": own, "index": index, "shape": others, **more})
            if dry_run and not result.get("error") and not result.get("deduplicated"):
                if house["fee"] and not house["original"]:
                    asked = await look(index, loose=True)
                elif house["only"] is None:
                    asked = await _unbilled_receipts([lines[at] for at in house["at"]], db=db)
            if (stopped := next((one for one in (result, asked) if one.get("error")), None)):
                return {**at_party(stopped, house["supplier_name"], len({one["supplier_name"] for one in houses})), "error_field": "entries" if stopped.get("error_field") in (None, "lines") else stopped["error_field"]}
            results.append(result)
            documents.update(dict.fromkeys(house["at"], result.get("erp_docname")))
        return {}

    if stopped := await each(True):
        return stopped
    if not preview:
        if stopped := await each(False, **({"held": held} if len(houses) > 1 else {})):
            return stopped
        if held:
            created, ledger = sum(row["created"] for row in results), Ledger.open()
            try:
                await carry_out(ledger.erp, [message.id, "houses", held], held, preview=False)
            finally:
                await ledger.close()
            if stopped := await each(False):  # 账已记成，再过一遍只补挂原图
                return stopped
    created = created or sum(row["created"] for row in results)
    return {"created": created, "applied": True, "decision": "new" if created else "same_source",
            "purchase_documents": {f"line{at}": name for at, name in sorted(documents.items())},
            **({key: results[0][key] for key in ("erp_doctype", "erp_docname")} if results else {}),
            "no_write_right": any(row["no_write_right"] for row in results), "look_first": [text for row in results for text in row["look_first"] or ()],
            **({"observed_value": said} if (said := next((row["observed_value"] for row in results if row.get("observed_value")), None)) else {}),
            **({"evidence": "pending_evidence"} if any(row.get("evidence") == "pending_evidence" for row in results) else {})}


async def _unbilled_receipts(lines, *, db) -> dict[str, Any]:
    """这家同样的货早收过、还没开票的：多半就是那批货的票，照新到的记会把同一批货入两次库。停下来列出来，选上是哪一行再记。"""
    found = [row for line in lines if line.get("stock_receipt") for row in (await procurement_money.purchase_receipt_candidates({
        key: line[key] for key in ("supplier", "item_code", "receipt_match_window")}, db=db))["candidates"]]
    if not found:
        return {}
    return {"error": "请确认这笔发票对应的未开票收货行", "risk_code": "formal_relation_ambiguous", "error_field": "entries", "observed_value": {
        "source_original": procurement_settlement_policy().receipt_match_description, "formal_candidates": [
            f'{row["purchase_receipt"]} 第 {row["idx"]} 行（{row["purchase_receipt_item"]}，{row["posting_date"]}，{row["qty"]:g} {row["uom"]}，估价 {row["estimated_rate"]:g}）' for row in found]}}


def _procurement_evidence_ids(payload, message):
    values = (message.id, *(payload.get("source_message_ids") or ()), *(payload.get("linked_context_message_ids") or ()))
    return list(dict.fromkeys(int(value) for value in values if str(value).strip().isdigit()))
