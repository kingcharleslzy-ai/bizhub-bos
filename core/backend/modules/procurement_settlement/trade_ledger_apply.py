"""把采购读单命令交给原生采购、收货、进项票和付款入口。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from decimal import Decimal, ROUND_HALF_EVEN
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.kernel.runtime.public import DecimalSpec, finite_decimal, quantize_decimal
from backend.modules.platform.agent_runtime.public import (
    _to_date, _to_int, require_trade_record_module_enabled, resolve_message_business_date,
)
from backend.modules.platform.operations.public import message_write_date, resolve_write_time
from backend.modules.platform.source_ingress.public import SourceMessage, message_store
from backend.modules.sales_settlement.public import SalesSettlementError, resolve_own_company_identity

from . import procurement_money
from .erpnext_ledger import LedgerError, LedgerUnavailable
from .payment_evidence import payment_evidence_requirements, structure_payment_evidence
from .policy import procurement_settlement_policy
from .procurement_settlement_service import (
    ProcurementSettlementError,
    normalize_procurement_invoice_number,
    normalize_procurement_payment_reference,
    parse_procurement_signed_money,
)

_NUMERIC_SCALE_2_EVEN = DecimalSpec("scale_2", 2, rounding=ROUND_HALF_EVEN, signed_zero=True)


def _procurement_payment_source(
    message_id: int,
    reference_no: str | None,
    payload: Mapping[str, Any],
    *,
    supplier_party_id: int | None,
    amount: Any,
) -> str:
    """构造采购付款来源身份（#4126）：
    - 带银行/承兑流水号：``<消息号>:<流水号>``（与销售收款对齐）；
    - 同一条消息拆出多笔（>=2 笔）无流水号付款时，拼入稳定候选槽位或供应方＋金额摘要，防止后一笔按同源键作废覆盖前一笔；
    - 单笔无流水号消息保持原 ``<消息号>``，确保历史重放 100% 幂等且值班台单笔更正（同源作废重开）正常工作。"""
    reference = str(reference_no or "").strip()
    if reference:
        return f"{int(message_id)}:{reference}"
    explicit_slot = str(payload.get("payment_source_slot") or payload.get("source_slot") or "").strip()
    if explicit_slot:
        return f"{int(message_id)}:{explicit_slot}"
    sibling_count = _to_int(payload.get("same_message_payment_count") or payload.get("sibling_payment_count")) or 0
    if sibling_count >= 2 or bool(payload.get("multi_payment_in_message")):
        slot_payload = {
            "supplier_party_id": int(supplier_party_id) if supplier_party_id is not None else 0,
            "amount": f"{Decimal(str(amount)):.2f}",
            **({"index": int(idx)} if (idx := _to_int(payload.get("payment_candidate_index"))) is not None else {}),
        }
        digest = hashlib.sha256(
            json.dumps(slot_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]
        return f"{int(message_id)}:item:{digest}"
    return str(int(message_id))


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
            if fee is None or not order and business_date < policy.subcontract_fee_link_start_date:
                continue
            choices = await policy.fee_outbounds(db, vendor=line["supplier"], subcontracting_order=order)
            spec = fee.spec_key(row.get("spec") or "")
            matches = [item for item in choices if item["sent_date"] <= business_date
                       and (not spec or fee.spec_key(item["spec"]) == spec)
                       and (order or item["source"] == f"{fee.subcontract_doc_type}:{command.source.text()}")]
            if len(matches) != 1:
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
        if not current and not prior and not any(line.get("purchase_receipt_item") for line in request["lines"]):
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
        result = await procurement_money.put_purchase_lines(request, db=db) if purchase_needed else {"status": "already_done"}
        if result.get("status") == "needs_review":
            candidates = [f'{row["purchase_receipt"]} 第 {row["idx"]} 行（{row["purchase_receipt_item"]}，'
                          f'{row["posting_date"]}，{row["qty"]:g} {row["uom"]}，估价 {row["estimated_rate"]:g}）'
                          for rows in result["purchase_receipt_candidates"].values() for row in rows]
            return {**result_base, **result, "error_field": "entries",
                    "observed_value": {"source_original": policy.receipt_match_description, "formal_candidates": candidates},
                    **({"dry_run": True} if preview else {})}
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
    # 个人代付：法律付款方是人工认定的本方公司，回单上的个人付款人原名另行留存。
    payer_name, _ = await resolve_own_company_identity(
        # 通用站一家公司一本账：微信、支付宝的付款页不印付款方，没印就是本公司付的；以前停在“付款方看不清”，点入账也过不去（#4795）。
        on_behalf_of or receipt_payer or (settings.erpnext_company if settings.generic_runtime else ""),
        "" if on_behalf_of else payload.get("payer_tax_id"),
    )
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
        "message_ids": message_ids,
        "payment_business_date": payment_business_date,
    }


async def _procurement_payment_evidence_preflight(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
) -> dict[str, Any]:
    core = await _procurement_payment_core_preflight(
        payload=payload,
        message=message,
        db=db,
    )
    await structure_payment_evidence(
        db,
        payload=payload,
        source_scope=str(message.group_name or ""),
    )
    explicit_procurement_id = _to_int(payload.get("procurement_id"))
    explicit_line_ref = str(payload.get("purchase_line_ref") or "").strip()
    material_item_id = _to_int(payload.get("material_item_id"))
    contract_message_id = _to_int(payload.get("contract_message_id") or payload.get("source_contract_message_id"))
    core["message_ids"] = _procurement_evidence_ids(payload, message)
    specified = _payment_names_purchase(payload)
    if explicit_procurement_id is None and not explicit_line_ref and material_item_id is None and not specified:
        return {
            **core,
            "procurement": None,
        }
    # 采购的钱记在账本（ERPNext）里：从账本有效应付单里认这一条（通用单据行引用；老行整数号照旧可用）。
    from backend.modules.procurement_settlement.public import read_ledger_line_candidates

    filters: dict[str, Any] = {"supplier_party_id": int(payload["supplier_party_id"])}
    filters["payable_only"] = True
    if explicit_line_ref:
        filters["line_ref"] = explicit_line_ref
    elif explicit_procurement_id is not None:
        filters["procurement_id"] = explicit_procurement_id
    if material_item_id is not None:
        filters["material_item_id"] = material_item_id
    if contract_message_id is not None:
        filters["source_message_id"] = contract_message_id
    elif specified and explicit_procurement_id is None and not explicit_line_ref:
        raise ValueError("请核对这笔付款指明的原采购消息")
    # 数量、单位、合同日期交候选读法在截条数之前核（对的那张排第 4 也认得到；单位不同的不当候选）。
    filters.update(quantity=finite_decimal(payload.get("quantity")), business_date=_to_date(payload.get("contract_date")),
                   unit=str(payload.get("unit") or "").strip(), unit_id=_to_int(payload.get("quantity_unit_id")))
    candidates = (await read_ledger_line_candidates(db, filters=filters, limit=3))["candidates"]
    if specified and len(candidates) != 1:
        raise ValueError("这笔付款指明的采购，在 ERPNext 里找不到唯一有效的应付单，请先核对原采购")
    if (explicit_procurement_id is not None or explicit_line_ref) and len(candidates) != 1:
        raise ValueError("procurement_payment_requires_one_exact_procurement")
    procurement = candidates[0] if len(candidates) == 1 else None
    return {
        **core,
        "procurement": procurement,
    }


def _payment_names_purchase(payload):
    return any(str(payload.get(key) or "").strip() for key in (
        "procurement_id", "purchase_line_ref", "contract_message_id", "source_contract_message_id",
    ))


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
    from backend.modules.platform.operations.public import chosen_payment_mode
    from backend.modules.procurement_settlement.public import (
        Ledger, direct_purchase_invoice, party_name, payment_identity, require_distinct_supplier_payment)

    preview = is_preview_only()
    base = {"type": "procurement_payment_evidence", "created": 0}
    errors = (SalesSettlementError, ProcurementSettlementError, TypeError, ValueError)
    try:
        _require_confirmed_on_behalf(payload, human_confirmed)
        preflight = await _procurement_payment_evidence_preflight(payload=payload, message=message, db=db)
        procurement = preflight.get("procurement")
        purchase_invoice = None
        line_ref = (procurement or {}).get("line_ref")
        if line_ref:
            ledger = Ledger.open()
            try:
                purchase_invoice = await direct_purchase_invoice(ledger, line_ref)
            finally:
                await ledger.close()
        amount = preflight["amount"]
        source_message = _procurement_payment_source(
            int(message.id),
            preflight["reference_no"],
            payload,
            supplier_party_id=int(payload["supplier_party_id"]),
            amount=amount,
        )
        supplier = await party_name(db, int(payload["supplier_party_id"]))
        source_key = payment_identity("msg", source_message)
        if (
            not preflight["reference_no"]
            and preflight["payment_method"] != "cash"
            and not source_correction
            and not confirmed_correction
        ):
            # 暂记付款已按后期银行回单或银行流水补实（写入真实银行流水号或清账日期）后，重放原暂记消息不得回滚银行事实（所有者 12-10 选 A）。
            ledger = Ledger.open()
            try:
                existing_ref = await ledger.current("Payment Entry", source_key)
                existing = await ledger.erp.get("Payment Entry", existing_ref["name"], live=True) if existing_ref else None
            finally:
                await ledger.close()
            old_ref = str((existing or {}).get("reference_no") or "").strip()
            has_real_ref = bool(old_ref) and not old_ref.startswith(("bizhub:", "bos:", "opening:", "bank_transactions:"))
            if (
                existing
                and str(existing.get("party") or "").strip() == supplier
                and finite_decimal(existing.get("paid_amount")) == finite_decimal(amount)
                and (has_real_ref or bool(existing.get("clearance_date")))
            ):
                fields = {
                    "procurement_id": (procurement or {}).get("procurement_id"),
                    "purchase_line_ref": line_ref,
                    "payment_id": None,
                    "payment_ref": existing["name"],
                    "payment_allocation_id": None,
                    "allocation_status": "allocated" if finite_decimal(existing.get("total_allocated_amount")) else "unallocated",
                    "payment_evidence_only": False,
                }
                return {
                    **base, **fields, "created": 0, "updated": 0, "applied": True,
                    "linked": 0, "deduplicated": True,
                    "evidence_message_ids": preflight["message_ids"],
                    **({"dry_run": True, "would_create_payment": False, "would_create_allocation": False} if preview else {}),
                }
        distinct_from = [] if preflight["reference_no"] else await require_distinct_supplier_payment(
            db, supplier=supplier, party_id=int(payload["supplier_party_id"]), amount=amount,
            day=preflight["payment_business_date"], source_message_ids={int(message.id), *preflight["message_ids"]},
            source_message_id=preflight["message_ids"][0], own_source_key=source_key if ":slot:" in source_message else "")
        basis = "；".join(part for part in (
            f"{preflight['on_behalf_payer_name']}个人代付" if preflight["on_behalf_payer_name"] else "",
            str(payload.get("notes") or "").strip(),
            procurement_settlement_policy().cash_payment_note if preflight["payment_method"] == "cash" else "",
        ) if part)
        correction_target = None
        if (source_correction or confirmed_correction) and preflight["reference_no"]:
            # 更正采购付款流水号（A -> B）时，若同消息已有唯一一张同供应方同金额的旧流水号付款，
            # 显式传入 payment_entry 走原生作废＋修订，防止按新流水号重复建单（#4126）。
            ledger = Ledger.open()
            try:
                rows = await ledger.erp.list(
                    "Payment Entry",
                    fields=["name", "reference_no", "paid_amount"],
                    filters=[
                        ["docstatus", "=", 1],
                        ["payment_type", "=", "Pay"],
                        ["party_type", "=", "Supplier"],
                        ["party", "=", supplier],
                        ["bizhub_source_message", "=", str(int(message.id))],
                    ],
                )
            finally:
                await ledger.close()
            same_amount = [
                row for row in rows
                if finite_decimal(row.get("paid_amount")) == finite_decimal(amount)
            ]
            already_has_new = any(
                str(row.get("reference_no") or "").strip() == str(preflight["reference_no"]).strip()
                for row in same_amount
            )
            if not already_has_new and len(same_amount) == 1:
                correction_target = same_amount[0]["name"]
        result = await procurement_money.pay_supplier({
            "supplier": supplier,
            "posting_date": preflight["payment_business_date"].isoformat(), "amount": amount,
            "mode_of_payment": await chosen_payment_mode(preflight["payment_method"]),
            "reference_no": preflight["reference_no"], "entity": preflight["payer_name"],
            "source_key": source_key, "source_message": source_message,
            "source_message_ids": preflight["message_ids"],
            **({"payment_entry": correction_target} if correction_target else {}),
            "allocations": [{"purchase_invoice": purchase_invoice, "amount": amount}] if purchase_invoice else [],
            # 认不出这笔付的是哪张应付单：按应付单记账日期从早到晚自动挂、备注写明，挂不下的留作预付由 ERPNext 提醒（所有者 11-19）。
            "auto_allocate": not purchase_invoice,
            "merge_allocations": True, "distinct_from": distinct_from,
            "basis": basis, "evidence_message_ids": preflight["message_ids"],
        }, db=db)
    except (*errors, LedgerError, LedgerUnavailable) as exc:
        return {**base, "error": str(exc), "risk_code": getattr(exc, "risk_code", None),
                "no_write_right": getattr(exc, "status_code", None) == 403, "refused": getattr(exc, "status_code", None) == 417,
                **({"error_field": "payer_name"} if str(exc) == "invoice_issuer_is_not_own_company" else
                   {"error_field": "payment_method", "observed_value": exc.observed_value} if getattr(exc, "field", None) == "payment_method" else {}),
                **({"error_code": "procurement_payment_existing_relation_requires_confirmation",
                    "observed_value": exc.observed_value}
                   if getattr(exc, "occurrence_identity", None) else {})}
    done = result.get("status") == "already_done"
    fields = {
        "procurement_id": (procurement or {}).get("procurement_id"), "purchase_line_ref": line_ref,
        "payment_id": None, "payment_ref": result.get("name"), "payment_allocation_id": None,
        "allocation_status": "allocated" if purchase_invoice else "unallocated", "payment_evidence_only": False,
    }
    if not preview:
        payload.update(fields, payer_canonical_name=preflight["payer_name"], payment_reference_no=preflight["reference_no"],
                       financial_ledger_effect="procurement_payment_recorded", source_kind=source_kind)
    return {**base, **fields, "created": 0 if done else 1, "updated": 0, "applied": True,
            "linked": int(bool(purchase_invoice) and not done), "deduplicated": done,
            "evidence_message_ids": preflight["message_ids"],
            **({"dry_run": True, "would_create_payment": not done,
                "would_create_allocation": bool(purchase_invoice) and not done} if preview else {})}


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
        if plan.get("route") != "ordinary_procurement":
            return {**base, "skipped": 1, "route": str(plan.get("route") or "review"), "allocation_count": 0,
                    "allocation_status": "not_applicable", "match_mode": "formal_route"}
        supplier_id = _to_int(payload.get("supplier_party_id"))
        if supplier_id is None:
            raise ValueError("进项发票需要确认供应方")
        supplier = await party_name(db, supplier_id)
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
            "party_name": payload.get("supplier_legal_name") or payload.get("seller_name") or supplier,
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
