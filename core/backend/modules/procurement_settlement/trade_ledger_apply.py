"""把采购读单命令交给原生采购、收货、进项票和付款入口。"""

from __future__ import annotations

import re
from decimal import Decimal, ROUND_HALF_EVEN
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.kernel.runtime.public import DecimalSpec, canonical_decimal_text, finite_decimal, quantize_decimal
from backend.modules.platform.agent_runtime.public import (
    _to_int, read_together, require_trade_record_module_enabled, resolve_message_business_date,
)
from backend.modules.platform.operations.public import message_write_date, recorded_question, resolve_write_time
from backend.modules.platform.source_ingress.public import SourceMessage, message_store
from backend.modules.sales_settlement.public import SalesSettlementError, resolve_own_company_identity, sales_money

from . import procurement_money
from .erpnext_ledger import LedgerError, LedgerUnavailable
from .native_invoices import _expense_account
from .payment_evidence import payment_evidence_requirements, structure_payment_evidence
from .policy import procurement_settlement_policy
from .procurement_settlement_service import (
    ProcurementSettlementError,
    normalize_procurement_invoice_number,
    normalize_procurement_payment_reference,
    parse_procurement_signed_money,
)

_NUMERIC_SCALE_2_EVEN = DecimalSpec("scale_2", 2, rounding=ROUND_HALF_EVEN, signed_zero=True)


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
    from backend.kernel.runtime.public import DocumentKernelError, document_intake, is_preview_only
    from backend.modules.procurement_settlement.public import (
        Ledger, match_direct_purchase, plan_direct_purchase, purchase_source_rows, purchase_source_snapshot, source_revised,
        supplement_ledger_purchase,
    )

    from backend.kernel.runtime.public import document_catalog

    preview = is_preview_only()
    result_base = {"type": "procurement_batch", "created": 0}
    policy = procurement_settlement_policy()
    business_date = await message_write_date(db, payload, message, "procurement_batch", field="business_date", aliases=())
    if business_date is None:
        return {**result_base, "error": "no_message_business_date"}
    command = _procurement_batch_command(
        payload=payload, message=message, business_date=business_date, source_kind=source_kind,
        confirmed_correction=confirmed_correction,
    )
    batch_spec = document_catalog().spec(command.doc_type)
    owner = batch_spec.owner
    try:
        snapshot = await purchase_source_snapshot(db, command)
        doc = await owner.normalize(db, command.payload, command, purchase_snapshot=snapshot)
        if not doc.lines and ("entries" not in payload or payload["entries"] != []):
            return {**result_base, "error": "procurement_entries_missing"}
        prior, legacy = await purchase_source_rows(db, command, owner, snapshot=snapshot)
        stale = False
        if prior and getattr(db, "bind", None) is None:
            # 原版本来自 ERPNext 私有原件。改过内容的历史来源须核对，不覆盖已结采购。
            body = snapshot[0]
            digest = (await owner.legacy_digest(db, body, doc) if body.get("legacy_backfill")
                      else (body.get("document") or {}).get("digest"))
            if digest != doc.digest:
                return {**result_base, "error": "procurement_batch_review_required",
                        "violations": ["manual_correction_conflict"]}
            stale = not confirmed_correction
        elif prior:
            # 切换前记过本地单据版本的来源：本地版本只说明这是不是来源说过的旧话（内核判过期输入）、人改没改过（转人工）；
            # 账本里被后来的决定改过才零写入（见下），没记过的照常补记。切换后的来源由扩展包 put_purchase_lines 认。
            original = await document_intake(db, command)
            if any(item.code == "manual_correction_conflict" for item in original.violations):
                return {**result_base, "error": "procurement_batch_review_required",
                        "violations": ["manual_correction_conflict"]}
            stale = original.decision == "same_source" and not confirmed_correction
        violations = await owner.validate(db, doc, None)
        review = sorted({item.code for item in violations if item.mode == "review"} -
                        ({"procurement_batch_has_no_line"} if not doc.lines else set()))
        if review:
            return {**result_base, "error": "procurement_batch_review_required", "violations": review}
        stock_lines = await policy.purchase_stock_weights(db, doc.lines)
        basis = "；".join(dict.fromkeys(str(value).strip() for value in (
            payload.get("summary"), payload.get("notes"), *(line.get("notes") for line in doc.lines)
        ) if str(value or "").strip()))
        request, current = await plan_direct_purchase(
            db, command, doc.lines, prior, legacy, basis=basis, expense_only=stock_lines,
        )
        from backend.modules.procurement_settlement.public import subcontract_fee_policy

        # 读单认定只是合同或费用约定（还没回货、没开账）：加工费不计费，只核对约定单价已在委外价目表上，
        # 回货后由结算按实收计费。
        agreement_only = payload.get("procurement_stage") == "contract_only"
        fee_agreements = []
        for row, line in zip(doc.lines, request["lines"]):
            if row.get("purchase_receipt_item") and row["line_key"] not in stock_lines:
                raise DocumentKernelError(policy.receipt_item_mismatch_message, risk_code="reference_ambiguous")
            order = row.get("subcontracting_order")
            fee = subcontract_fee_policy([row["item_name"]])
            if order and fee is None:
                raise DocumentKernelError("subcontract_outbound_mismatch", order, risk_code="reference_ambiguous")
            if fee is None:
                continue
            choices = await policy.fee_outbounds(db, vendor=line["supplier"], subcontracting_order=order)
            spec = fee.spec_key(row.get("spec") or "")
            matches = [item for item in choices if item["sent_date"] <= business_date
                       and (not spec or fee.spec_key(item["spec"]) == spec)
                       and (order or item["source"] == f"{fee.subcontract_doc_type}:{command.source.text()}")]
            if len(matches) != 1:
                if not order and not agreement_only:
                    line["without_order"] = True   # 记没记过由账本逐行认（扩展包 _without_order）
                    continue
                raise DocumentKernelError("subcontract_outbound_mismatch",
                                          "请核对加工费对应的委外订单和规格", risk_code="reference_ambiguous")
            line.update(subcontracting_order=matches[0]["subcontracting_order"],
                        purchase_order_item=matches[0]["purchase_order_item"])
            if agreement_only:
                fee_agreements.append(await policy.fee_agreement(
                    db, vendor=line["supplier"], fee_name=row["item_name"], outbound=matches[0],
                    agreed_rate=finite_decimal(row.get("unit_price")), agreed_spec=row.get("spec"),
                    quantity=row.get("quantity"),
                ))
        if fee_agreements:
            if len(fee_agreements) != len(request["lines"]) or request["retire"]:
                raise DocumentKernelError("加工费约定和要记账的采购在同一份来源里，请分开核对",
                                          risk_code="reference_ambiguous")
            # 价目表和委外单上已有这一价，只核对、不写账：报“已办过”，不报“可以写”，否则写后回读永远核不上（#4791）。
            return {**result_base, "status": "already_fulfilled", "decision": "fee_agreement",
                    "fee_agreements": fee_agreements, **({"dry_run": True} if preview else {})}
        if stock_lines:
            await policy.prepare_purchase_stock(db, business_date, doc.lines, request["lines"], stock_lines)
        if stale:
            ledger = Ledger.open()
            try:
                stale = await source_revised(ledger, [*(line["source_key"] for line in request["lines"]), *request["retire"]])
            finally:
                await ledger.close()
        if confirmed_correction:
            request["reissue"] = True   # 人确认过的更正照这次内容记，不按“原样再交”挡
        if not current and not prior and not any(line.get("purchase_receipt_item") or line.get("without_order") for line in request["lines"]):
            supplement_note = f"采购补充凭据：来源消息 {message.id}"
            match, duplicates = await match_direct_purchase(
                batch_spec.match(), business_date, request["lines"],
                evidence_note=supplement_note, hint_text=str(payload.get("hint_text") or ""),
            )
            amend = match is not None and match.outcome == "amend"
            if amend or duplicates:
                for line in request["lines"]:
                    if not line.get("stock_receipt"):
                        continue
                    existing = await procurement_money.purchase_receipt_candidates({
                        key: line[key] for key in ("supplier", "item_code", "receipt_match_window")
                    }, db=db)
                    if existing["candidates"]:
                        break   # 有收货行，先交正式写入入口核对模型选择。
                else:
                    if amend:
                        return {**result_base, "error": "procurement_batch_review_required",
                                "violations": ["duplicate_identity_conflict"]}
                    linked = not preview and await supplement_ledger_purchase(
                        db, [("Purchase Invoice", name) for name in duplicates],
                        message_id=message.id, note=supplement_note,
                    )
                    return {**result_base, "applied": True, "decision": "supplement",
                            "linked": int(linked),
                            "purchase_documents": {f"line{i}": name for i, name in enumerate(duplicates)},
                            **({"dry_run": True} if preview else {})}
        purchase_needed = not stale and bool(request["lines"] or request["retire"])
        request["evidence_message_ids"] = _procurement_evidence_ids(payload, message)
        request["source_message"] = str(message.id)
        amount = canonical_decimal_text(sum((finite_decimal(line["amount"] or 0) for line in request["lines"]), Decimal(0)))
        together = await read_together(message, record_type="procurement_batch", own={}, shape=lambda said: {}, amount=amount)
        request.update(distinct_from=together["distinct_from"], unsure=len(together["rows"]) > 1)   # 一条消息拆成几份读的，一样也说不准是哪份
        result = await procurement_money.put_purchase_lines(request, db=db) if purchase_needed else {"status": "already_done"}
        if result.get("status") == "needs_review":
            candidates = [f'{row["purchase_receipt"]} 第 {row["idx"]} 行（{row["purchase_receipt_item"]}，'
                          f'{row["posting_date"]}，{row["qty"]:g} {row["uom"]}，估价 {row["estimated_rate"]:g}）'
                          for rows in result["purchase_receipt_candidates"].values() for row in rows]
            return {**result_base, **result, "error_field": "entries",
                    "observed_value": {"source_original": policy.receipt_match_description, "formal_candidates": candidates},
                    **({"dry_run": True} if preview else {})}
        if result.get("status") == "ask":
            question = recorded_question(result, amount=amount, orders=result.get("orders"))
            return {**result_base, "error": question["say"], "risk_code": "formal_relation_ambiguous", "observed_value": question, **({"dry_run": True} if preview else {})}
        accepted = {"preview", "applied", "already_done"} if preview else {"applied", "already_done"}
        if result.get("status") not in accepted:
            raise LedgerError("ERPNext 没有确认这批采购已记账，请核对后重交")
        documents = result.get("docs") or {}
        stale = stale or bool(result.get("superseded"))
        stock_result = policy.purchase_stock_result(doc.lines, stock_lines, documents, preview=preview, stale=stale)
    except (DocumentKernelError, LedgerError, LedgerUnavailable, ValueError) as exc:
        return {**result_base, "error": str(exc), "risk_code": getattr(exc, "risk_code", None)}

    done = result.get("status") == "already_done"
    inserted = sum(line["source_key"] not in current for line in request["lines"])
    return {
        "type": "procurement_batch", "created": 0 if done else len(request["lines"]), "applied": True,
        "inserted": 0 if done else inserted,
        "updated": 0 if done else len(request["lines"]) - inserted + len(request["retire"]),
        "decision": "same_source" if done else "amend" if current else "new",
        "purchase_line_refs": [line["source_key"] for line in request["lines"]],
        "purchase_documents": documents,
        **({"purchase_receipt_candidates": result["purchase_receipt_candidates"]}
           if "purchase_receipt_candidates" in result else {}),
        **stock_result,
        **({"dry_run": True, "would_create_batch": not current}
           if preview else {}),
    }


def _procurement_evidence_ids(payload, message):
    values = (message.id, *(payload.get("source_message_ids") or ()), *(payload.get("linked_context_message_ids") or ()))
    return list(dict.fromkeys(int(value) for value in values if str(value).strip().isdigit()))


async def _procurement_payment_core_preflight(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
) -> dict[str, Any]:
    require_trade_record_module_enabled("procurement_payment_evidence")
    policy = procurement_settlement_policy()
    currency = str(payload.get("currency") or "").strip().upper()
    if currency and currency not in policy.payment_currencies:
        invalid = ValueError("procurement_payment_currency_invalid")
        invalid.risk_code = "numeric_closure_failed"
        raise invalid
    receipt_payer = str(payload.get("payer_name") or payload.get("payer") or "").strip()
    on_behalf_of = str(payload.get("paid_on_behalf_of") or "").strip()
    if on_behalf_of and not receipt_payer:
        raise ValueError("procurement_payment_on_behalf_payer_missing")
    try:
        # 个人代付：法律付款方是人工认定的本方公司，回单上的个人付款人原名另行留存。
        # 微信、支付宝的付款页不印付款方：没印就按账本这家公司认，以前停在“付款方看不清”，点入账也过不去（#4795）。
        payer_name, _ = await resolve_own_company_identity(
            on_behalf_of or receipt_payer or settings.erpnext_company, "" if on_behalf_of else payload.get("payer_tax_id"))
    except SalesSettlementError as exc:
        if not on_behalf_of and not receipt_payer:  # 一本账里有好几家主体、公司名不是其中哪一家：没写是谁付的，照“没写”问。
            exc.risk_code = "source_required_field_missing"
        raise
    amount = finite_decimal(payload.get("amount"))
    if amount is None or amount <= 0:
        invalid = ValueError("procurement_payment_amount_invalid")
        invalid.risk_code = "numeric_closure_failed"  # 写入程序自报的审核原因：金额写错
        raise invalid
    reference_no = normalize_procurement_payment_reference(
        payload.get("transaction_no")
        or payload.get("voucher_no")
        or payload.get("bank_reference_no")
        or payload.get("reference_no")
        or ""
    )
    payment_method, bank_transfer = payment_evidence_requirements(
        payload.get("payment_method"),
    )
    if bank_transfer and reference_no and len(re.sub(r"[^0-9A-Z]", "", reference_no)) < 6:
        raise ValueError("流水号太短，认不出是哪一笔；凭证上没有流水号就空着")
    message_ids = list(
        dict.fromkeys(
            [
                int(message.id),
                *[
                    int(value)
                    for value in (payload.get("source_message_ids") or [])
                    if str(value).strip().isdigit()
                ],
            ]
        )
    )
    existing_message_ids = set(await message_store.get_messages(message_ids))
    if existing_message_ids != set(message_ids):
        raise ValueError("procurement_payment_evidence_message_not_found")
    payment_business_date = await message_write_date(db, payload, message, 'procurement_payment', field='payment_date', aliases=('business_date',))
    if payment_business_date is None:
        raise ValueError("procurement_payment_date_missing")
    return {
        "payer_name": payer_name,
        "on_behalf_payer_name": receipt_payer if on_behalf_of else "",
        "amount": amount,
        "reference_no": reference_no,
        "payment_method": payment_method,
        "payment_business_date": payment_business_date,
    }


def _require_confirmed_on_behalf(payload: dict[str, Any], human_confirmed: bool) -> None:
    """个人代付只能来自人工答复（Review 人工确认），模型读图不能自行认定。"""

    if str(payload.get("paid_on_behalf_of") or "").strip() and not human_confirmed:
        raise ValueError("procurement_payment_on_behalf_requires_human_confirmation")


async def preview_procurement_payment_evidence_payload(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
    human_confirmed: bool = False,
    source_correction: bool = False,
) -> dict[str, Any]:
    """Query-only payment relation, identity, and allocation preflight."""

    from backend.kernel.runtime.public import preview_only

    with preview_only():
        return await _procurement_payment_direct(
            payload=payload, message=message, db=db, source_kind="trade_ledger_agent",
            human_confirmed=human_confirmed, source_correction=source_correction,
        )


async def apply_procurement_payment_evidence_payload(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    human_confirmed: bool = False,
    source_correction: bool = False,
    confirmed_correction: bool = False,
) -> dict[str, Any]:
    require_trade_record_module_enabled("procurement_payment_evidence")
    """Book one supplier payment through the procurement settlement owner."""

    return await _procurement_payment_direct(
        payload=payload, message=message, db=db, source_kind=source_kind,
        human_confirmed=human_confirmed, source_correction=source_correction,
        confirmed_correction=confirmed_correction,
    )


async def _procurement_payment_direct(
    *, payload, message, db, source_kind, human_confirmed, source_correction,
    confirmed_correction=False,
):
    from backend.kernel.runtime.public import is_preview_only
    from backend.modules.platform.operations.public import book_payment, chosen_payment_mode, payment_together, unverified_mode_note
    from backend.modules.procurement_settlement.public import Ledger, party_name, payment_identity

    preview = is_preview_only()
    base = {"type": "procurement_payment_evidence", "created": 0}
    errors = (SalesSettlementError, ProcurementSettlementError, TypeError, ValueError)
    try:
        _require_confirmed_on_behalf(payload, human_confirmed)
        preflight = await _procurement_payment_core_preflight(payload=payload, message=message, db=db)
        evidence = _procurement_evidence_ids(payload, message)
        await structure_payment_evidence(db, payload=payload, source_scope=str(message.group_name or ""))
        expense = None
        if payload.get("business_classification") == "expense":  # 写明是费用的：没有应付可挂时账本当场记成费用，科目在这里先定好（#5047）
            ledger = Ledger.open()
            try:
                account, _said = await _expense_account(ledger.erp, ledger.config.company, payload.get("expense_account"))
                expense = {"account": account, "item_name": str(payload.get("item_name") or "").strip() or "经营费用"}
            finally:
                await ledger.close()
        amount = preflight["amount"]
        supplier, reference = await party_name(db, int(payload["supplier_party_id"])), preflight["reference_no"]
        policy, notes = procurement_settlement_policy(), str(payload.get("notes") or "").strip()
        look_first = payload.get("paid_earlier") is True and not reference
        mode = await chosen_payment_mode(preflight["payment_method"], ask_unstated=policy.ask_unstated_payment_method and not look_first)
        together = await payment_together(message, record_type="procurement_payment_evidence", role="supplier", original=payload.get("original"), own={
            "party": supplier, "amount": str(amount), "day": preflight["payment_business_date"].isoformat(), "number": reference})
        basis = "；".join(part for part in (
            f"{preflight['on_behalf_payer_name']}个人代付" if preflight["on_behalf_payer_name"] else "",
            notes, policy.cash_payment_note if preflight["payment_method"] == "cash" else "", unverified_mode_note(mode, notes, together),
        ) if part)
        result = await book_payment(procurement_money.pay_supplier, {
            "supplier": supplier,
            "posting_date": preflight["payment_business_date"].isoformat(), "amount": amount,
            "mode_of_payment": mode,
            "reference_no": reference, "entity": preflight["payer_name"],
            "source_key": payment_identity("msg", f"{int(message.id)}:{reference}" if reference else str(int(message.id))), "source_message": str(int(message.id)),
            "days": policy.payment_duplicate_window_days,
            **together,
            # 没说付的是哪张应付单：按应付单记账日期从早到晚自动挂、备注写明，挂不下的留作预付（所有者 11-19）。
            "auto_allocate": True, "expense": expense,
            "basis": basis, "evidence_message_ids": evidence,
        }, db=db, ledger=Ledger, party=supplier, look_first=look_first, dry_run=preview, paying=True)
        if result.get("status") == "ask":
            question = recorded_question(result, amount=canonical_decimal_text(amount))
            return {**base, "error": question["say"], "error_code": "procurement_payment_existing_relation_requires_confirmation", "observed_value": question}
    except (*errors, LedgerError, LedgerUnavailable) as exc:
        return {**base, "error": str(exc), "risk_code": getattr(exc, "risk_code", None),
                "no_write_right": getattr(exc, "status_code", None) == 403, "refused": getattr(exc, "status_code", None) == 417,
                **({"error_field": "payer_name"} if str(exc) == "invoice_issuer_is_not_own_company" else
                   {"error_field": "payment_method", "observed_value": exc.observed_value} if getattr(exc, "field", None) == "payment_method" else {})}
    done = result.get("status") == "already_done"
    if not preview:
        payload.update(payment_ref=result.get("name"), payer_canonical_name=preflight["payer_name"], payment_reference_no=preflight["reference_no"],
                       financial_ledger_effect="procurement_payment_recorded", source_kind=source_kind)
    return {**base, "payment_ref": result.get("name"), "created": 0 if done else 1, "updated": 0, "applied": True,
            "deduplicated": done, "evidence_message_ids": evidence, **({"dry_run": True} if preview else {})}


async def apply_procurement_invoice_payload(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "review",
    confirmed_correction: bool = False,
) -> dict[str, Any]:
    require_trade_record_module_enabled("procurement_invoice")
    """Create or route one invoice through the formal procurement owner."""
    return await _put_procurement_invoice_direct(
        payload=payload, message=message, db=db, confirmed_correction=confirmed_correction,
    )


async def _put_procurement_invoice_direct(*, payload, message, db, confirmed_correction):
    from backend.kernel.runtime.public import is_preview_only
    from backend.modules.platform.operations.public import invoice_status_text, invoice_type_option
    from backend.modules.procurement_settlement.public import Ledger, direct_purchase_invoice, legacy_line_identity, party_name

    preview = is_preview_only()
    base = {"type": "procurement_invoice", "created": 0, **({"dry_run": True} if preview else {})}
    policy = procurement_settlement_policy()
    invoice_date = resolve_write_time(
        payload.get("invoice_date") or payload.get("business_date"), semantic="history",
    )[0] or resolve_message_business_date(message)
    if invoice_date is None:
        return {**base, "error": "invoice_date_missing"}
    try:
        await policy.structure_invoice(db, payload=payload, source_scope=str(message.group_name or ""))
        plan = payload.get("invoice_match_plan") or {}
        supplier_id = _to_int(payload.get("supplier_party_id"))
        if supplier_id is None and plan.get("route") == "ordinary_procurement":
            raise ValueError("进项发票需要确认供应方")
        # 不是普通采购的票（费用、加工、红字等）不先认往来方：空着交账本，按票面税号、全称认，没有的按全称建档，和好会计票包同一处。
        supplier = await party_name(db, supplier_id) if supplier_id is not None else ""
        number = normalize_procurement_invoice_number(payload.get("invoice_number") or payload.get("invoice_no"))
        entity, _tax_id = await resolve_own_company_identity(
            payload.get("buyer_legal_name") or payload.get("buyer_name"), payload.get("buyer_tax_id"),
        )
        total = finite_decimal(payload.get("total_amount") or payload.get("tax_inclusive_amount") or payload.get("amount"))
        net = finite_decimal(payload.get("amount_without_tax", payload.get("net_total")))
        tax = finite_decimal(payload.get("tax_amount"))
        if total is None or not total or (net is None and tax is None):
            raise ValueError("请核对发票的不含税金额、税额和价税合计")
        net = total - tax if net is None else net
        tax = total - net if tax is None else tax
        if quantize_decimal(net + tax, _NUMERIC_SCALE_2_EVEN) != quantize_decimal(total, _NUMERIC_SCALE_2_EVEN):
            raise ValueError("发票的不含税金额加税额与价税合计不一致，请核对原票")
        original = sales_money.vat_original_number(payload.get("notes")) if total < 0 else None
        if total < 0 and not original:
            raise ValueError("红字票的原票号没写或不止一张，请认清是冲哪张再记")
        allocations = {}
        if proposed := plan.get("proposed_allocations"):
            ledger = Ledger.open()
            try:
                for allocation in proposed:
                    target = allocation.get("target_id")
                    ref = allocation.get("target_line_ref") or (
                        legacy_line_identity(int(target)) if str(target).isdigit() else target)
                    if not ref:
                        raise ValueError("进项发票的挂接缺少采购行，请核对")
                    name = await direct_purchase_invoice(ledger, str(ref))
                    amount = parse_procurement_signed_money(allocation.get("allocated_amount"), field="invoice_allocated_amount")
                    if (total > 0) != (amount > 0):
                        raise ValueError("进项发票的挂接金额正负要与票面一致")
                    allocations[name] = allocations.get(name, Decimal(0)) + amount
            finally:
                await ledger.close()
        result = await procurement_money.put_vat_invoice({
            "invoice_no": number, "payer_entity": entity, "party": supplier,
            "party_name": payload.get("supplier_legal_name") or payload.get("seller_name") or supplier, "return_against": original,
            "party_tax_id": payload.get("supplier_tax_id") or payload.get("seller_tax_id"),
            "posting_date": invoice_date.isoformat(), "net_total": net, "tax_amount": tax, "grand_total": total,
            "invoice_type": invoice_type_option(payload.get("invoice_type")),
            "invoice_status": invoice_status_text(payload.get("invoice_face_status") or payload.get("invoice_status")),
            # 没有分配建议时省略清单，更正票面时由税票写口继承原分配。
            **({"allocations": [{"purchase_invoice": name, "amount": amount} for name, amount in allocations.items()]}
               if allocations else {}),
            # 看不出分到哪几张应付单：按记账日期从早到晚自动分、备注写明（所有者 11-19）。
            "auto_allocate": not allocations and total > 0,
            "merge_allocations": not confirmed_correction, "correction": bool(confirmed_correction),
            # 人工确认的更正由更正链指明原票（C211a，#3760）：票号改了也修订这张原票、带上原分配，不另开一张。
            **({"amends": str(payload["amends_ledger_document"])}
               if confirmed_correction and payload.get("amends_ledger_document") else {}),
            "basis": str(payload.get("notes") or "").strip(), "face_lines": payload.get("entries"),
            "evidence_message_ids": _procurement_evidence_ids(payload, message),
        }, db=db)
    except (LedgerError, LedgerUnavailable, ProcurementSettlementError, SalesSettlementError,
            TypeError, ValueError) as exc:
        return {**base, "error": str(exc), "risk_code": getattr(exc, "risk_code", None)}
    done = result.get("status") == "already_done" or bool(result.get("kept_recorded"))
    # 回执的分没分完读票上实际的已分配、未分配（C229b，#3760）：自动分配、沿用原票分配时请求里没有分配行，
    # 按请求说“未分配”会和票对不上。
    allocated = Decimal(str(result.get("allocated_total") or 0)).quantize(Decimal("0.01"))
    left = Decimal(str(result.get("unallocated_amount") or 0)).quantize(Decimal("0.01"))
    return {**base, "applied": True, "created": 0 if done else 1, "updated": 0, "invoice_number": number,
            "invoice_id": None, "invoice_document_id": None, "ledger_document": result.get("name"),
            "allocation_count": len(allocations), "linked": 0 if done else len(allocations), "deduplicated": done,
            "allocated_amount": f"{allocated:.2f}", "unallocated_amount": f"{left:.2f}",
            "allocation_status": "unallocated" if not allocated else "partial" if left else "allocated",
            "match_mode": "formal_owner"}


async def preview_procurement_invoice_payload(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "business_agent_semantic_v1",
    confirmed_correction: bool = False,
) -> dict[str, Any]:
    """Validate a procurement invoice route and allocations without writes."""

    from backend.kernel.runtime.public import preview_only

    with preview_only():
        return await _put_procurement_invoice_direct(
            payload=payload, message=message, db=db, confirmed_correction=confirmed_correction,
        )
