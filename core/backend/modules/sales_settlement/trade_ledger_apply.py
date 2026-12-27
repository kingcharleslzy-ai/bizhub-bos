"""读单客户下单、收款和开票，分别交给销售计划和销售结算的原生单据写口。"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date as date_type
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from backend.kernel.runtime.public import DocumentKernelError, PAGE_LINES_KEY, SourceKey, canonical_decimal_text, finite_decimal

from backend.modules.platform.agent_runtime.public import (
    require_trade_record_module_enabled,
)

from backend.modules.platform.source_ingress.public import SourceMessage
from .policy import settlement_policy
from .sales_payment_service import SalesPaymentError, normalize_sales_payment_reference, sales_payment_write_date
from .sales_settlement_service import SalesSettlementError, resolve_own_company_identity
from backend.modules.platform.operations.public import LedgerError, resolve_write_time, write_date_input
from backend.modules.platform.agent_runtime.public import (
    _to_int,
    resolve_message_business_date,
)


async def apply_sales_invoice_payload(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "review",
    confirmed_correction: bool = False,
    dry_run: bool = False,
) -> dict:
    """Delegate one generic invoice to its owner and allocate only exact anchors.

    ``dry_run``：预览，同一套编译和核对，只查不写（不开写事务、不建单、不挂接、不向账本发请求）。"""

    require_trade_record_module_enabled("sales_invoice")

    policy = settlement_policy()
    invoice_date = resolve_write_time(
        payload.get("invoice_date") if payload.get("invoice_date") not in (None, "")
        else payload.get("business_date"), semantic="history"
    )[0] or resolve_message_business_date(message)
    if invoice_date is None:
        return {"type": "sales_invoice", "created": 0, "error": "invoice_date_missing"}
    try:
        # 按买方名认出唯一正式客户（企业主数据的认人做法，经策略口交进来）。
        await policy.close_invoice_customer(
            db,
            payload=payload,
            source_scope=str(message.group_name or ""),
        )
        customer_party_id = _to_int(payload.get("customer_party_id"))
        if customer_party_id is None:
            raise SalesSettlementError("customer_party_id_missing")
        evidence_ids: list[int] = []
        for raw_id in [
            int(message.id),
            *(payload.get("source_message_ids") or []),
            *(payload.get("linked_context_message_ids") or []),
        ]:
            value = _to_int(raw_id)
            if value is not None and value not in evidence_ids:
                evidence_ids.append(value)
        return await _apply_sales_invoice_direct(
            db, payload=payload, customer_party_id=customer_party_id, invoice_date=invoice_date,
            evidence_ids=evidence_ids, confirmed_correction=confirmed_correction, dry_run=dry_run)
    except (SalesSettlementError, TypeError, ValueError, LedgerError) as exc:
        # 口子拦下（大白话原因）交模型或值班台；ERPNext 暂时连不上不在这里接，照读单现成的等待重试走，整件不记。
        return {"type": "sales_invoice", "created": 0, "error": str(exc), "risk_code": getattr(exc, "risk_code", None)}


async def _apply_sales_invoice_direct(
    db, *, payload, customer_party_id, invoice_date, evidence_ids, confirmed_correction, dry_run,
) -> dict:
    """按票号、方向和我方主体归档销项税票及电子原件。"""

    from contextlib import nullcontext
    from decimal import Decimal

    from backend.kernel.runtime.public import preview_only
    from . import sales_money
    from .ledger_documents import party_name

    raw_number = str(payload.get("invoice_number") or payload.get("invoice_no") or "").strip()
    if not raw_number:
        raise SalesSettlementError("invoice_number_missing")
    raw_total = next(
        (payload[key] for key in ("total_amount", "tax_inclusive_amount", "amount") if payload.get(key) not in (None, "")),
        0,
    )
    total = Decimal(str(raw_total))
    raw_rate = payload.get("tax_rate")
    # 免税票显式 tax_rate=0 不能被 or 误判成缺失回退默认税率（#4136）。
    rate = raw_rate if raw_rate not in (None, "") else settlement_policy().threshold("default_vat_rate")
    tax = payload.get("tax_amount")
    tax = Decimal(str(tax)) if tax not in (None, "") else (total * Decimal(str(rate)) / (1 + Decimal(str(rate)))).quantize(Decimal("0.01"))
    customer = await party_name(db, customer_party_id)
    original = None
    if total < 0:
        original = sales_money.vat_original_number(payload.get("notes"))
        if not original:
            raise SalesSettlementError("red_invoice_original_unresolved:红字票的原票号没写或不止一张，交值班台认原票")
    with preview_only() if dry_run else nullcontext():
        result = await sales_money.put_vat_invoice(
            invoice_number=raw_number, invoice_date=invoice_date, party=customer,
            issuer_name=payload.get("issuer_legal_name") or payload.get("seller_name") or payload.get("issuer_name") or "",
            issuer_tax_id=payload.get("issuer_tax_id") or payload.get("seller_tax_id") or "",
            buyer_name=str(payload.get("customer_legal_name") or payload.get("buyer_name") or customer),
            buyer_tax_id=str(payload.get("customer_tax_id") or payload.get("buyer_tax_id") or ""),
            net_total=total - tax, tax_amount=tax, grand_total=total, invoice_type=payload.get("invoice_type"),
            basis=payload.get("notes"), return_against=original, face_lines=payload.get("entries"),
            evidence_message_ids=evidence_ids, correction=bool(confirmed_correction), db=db,
        )
    done = result.get("status") == "already_done" or bool(result.get("kept_recorded"))
    return {"type": "sales_invoice", "created": 0 if done else 1, "updated": 0, "invoice_id": None,
            "invoice_ref": result.get("name"), "deduplicated": done,
            "allocation_count": 0, "linked": 0,
            "allocation_status": "unallocated",
            **({"dry_run": True} if dry_run else {}), "summary": result.get("summary")}


@dataclass(frozen=True)
class SalesPaymentInput:
    """Receipt facts after the trade master-data Owner has closed identity."""

    customer_party_id: int
    business_date: date_type
    amount: Any
    payment_method: str
    evidence_message_ids: tuple[int, ...]
    notes: str
    entity: str = ""
    paid_earlier: bool = False
    original: str = ""


async def apply_sales_payment_command(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "review",
    dry_run: bool = False,
    confirmed_correction: bool = False,
) -> dict:
    """Execute a closed receipt through the existing payment Owner, or preview it."""
    require_trade_record_module_enabled("sales_payment")
    try:
        customer_party_id = _to_int(payload.get("customer_party_id"))
        if customer_party_id is None:
            raise SalesPaymentError("customer_party_id_missing")
        value, frozen = write_date_input(payload, "payment_date", ("business_date",))
        reference = normalize_sales_payment_reference(payload.get("reference_no"))
        business_date = await sales_payment_write_date(db, value,
            source_message_id=message.id,
            customer_party_id=customer_party_id, amount=payload.get("amount"),
            method=str(payload.get("payment_method") or "unknown").strip(), reference=reference, operation_at=frozen)
        payload["payment_date"] = payload["business_date"] = business_date.isoformat()
        evidence_ids = dict.fromkeys(
            value for raw in (
                message.id,
                *(payload.get("source_message_ids") or []),
                *(payload.get("linked_context_message_ids") or []),
            ) if (value := _to_int(raw)) is not None
        )
        raw_entity = str(payload.get("payee_name") or payload.get("entity") or payload.get("payer_entity") or "").strip()
        entity = ""
        if raw_entity:
            try:
                entity, _ = await resolve_own_company_identity(raw_entity)
            except SalesSettlementError as exc:
                exc.field = "payee_name"
                raise
        command = SalesPaymentInput(
            customer_party_id=customer_party_id,
            business_date=business_date,
            amount=payload.get("amount"),
            payment_method=str(payload.get("payment_method") or "unknown").strip(),
            evidence_message_ids=tuple(evidence_ids),
            notes=str(payload.get("notes") or ""),
            entity=entity,
            paid_earlier=payload.get("paid_earlier") is True,
            original=str(payload.get("original") or "").strip(),
        )
        result = await _receive_payment_direct(db, command=command, reference=reference, message=message, dry_run=dry_run,
                                               confirmed_correction=confirmed_correction)
    except (SalesPaymentError, TypeError, ValueError, DocumentKernelError, LedgerError) as exc:
        # 口子拦下（大白话原因）交模型或值班台；ERPNext 暂时连不上不在这里接，照读单现成的等待重试走，整件不记。
        identity = getattr(exc, "occurrence_identity", None)   # 没流水号、像是已记过的同一笔：交值班台判断
        return {"type": "sales_payment", "created": 0, "error": str(exc), "risk_code": getattr(exc, "risk_code", None),
            "no_write_right": getattr(exc, "status_code", None) == 403, "refused": getattr(exc, "status_code", None) == 417,
            "error_field":getattr(exc,"field",None),"observed_value":getattr(exc,"observed_value",None),
            **({"error_code": "sales_payment_existing_relation_requires_confirmation"} if identity else {})}
    allocated = Decimal(str(result["allocated_amount"]))
    response = {
        "type": "sales_payment",
        "created": int(result.get("created", 1)),
        "updated": int(result.get("updated") or 0),
        "payment_id": int(result["payment_id"]) if result.get("payment_id") is not None else None,
        "payment_ref": result.get("payment_ref"),
        "allocated_amount": f"{allocated:.2f}",
        "allocation_status": "unallocated" if not allocated else
                             "partial" if allocated < Decimal(str(command.amount)) else "allocated",
        "dry_run": dry_run,
    }
    if not response["created"]:
        response.update(deduplicated=bool(result.get("deduplicated")), reason=str(result.get("reason") or "payment_duplicate"))
        if not response["updated"]:
            response["skipped"] = 1
    return response


async def _earlier_receipt(ledger, *, customer: str, day: date_type, amount: Decimal, answered: set[str] | None) -> str | dict[str, Any]:
    """单据写“已预付”、没写哪天到账：说的是以前的钱，账上早该有，新单由账本自带的预收自动抵，这里不新记也不另挂。
    没挂完的预收加上这天起新开的单已抵掉的预收，够这个数就回那笔收款；不够就停下，把这家已有的收款、退货、对账表摆给值班台。
    自动抵是账本自带的开关，有的公司有意留着预收不抵、没打开：够数同样不新记，挂哪张由人定。
    ``answered``：人点过入账的，答过不是哪几笔收款；看过这几笔、说都不是的才回空，照新收的记。只认“人点过”会多记：他点的可能是
    “建客户”“用微信付的”，早先那笔定金没给他看过（完工单写“已收定金 1000”，1000 记了两遍，#5072）。
    为什么：有张装箱单的“已预付”其实是退货抵的，被按消息日又记成一笔收款，这家全年收款多出一截（12-24，#4869）。"""
    mine = [["docstatus", "=", 1], ["company", "=", ledger.config.company]]
    paid = await ledger.erp.list("Payment Entry", live=True, order_by="posting_date desc", filters=[
        *mine, ["payment_type", "=", "Receive"], ["party_type", "=", "Customer"], ["party", "=", customer]],
        fields=["name", "posting_date", "paid_amount", "unallocated_amount"])
    bills = await ledger.erp.list("Sales Invoice", live=True, order_by="posting_date desc", filters=[*mine, ["customer", "=", customer]],
                                  fields=["name", "posting_date", "grand_total", "is_return", "total_advance"])
    free = [row for row in paid if row["unallocated_amount"]]
    used = [row for row in bills if row["total_advance"] and str(row["posting_date"])[:10] >= day.isoformat()]
    there = sum((Decimal(str(value)) for value in (*(row["unallocated_amount"] for row in free), *(row["total_advance"] for row in used))), Decimal(0))
    if there >= amount:
        return free[0]["name"] if free else (await ledger.erp.get("Sales Invoice", used[0]["name"], live=True))["advances"][0]["reference_name"]
    sheets = await ledger.erp.list("File", live=True, order_by="creation desc", limit_page_length=1, fields=["file_name"], filters=[
        ["attached_to_doctype", "=", "Customer"], ["attached_to_name", "=", customer], ["file_name", "like", "%对账%"]])
    told = lambda rows, field: "、".join(f"{str(row['posting_date'])[:10]} {abs(row[field]):,.2f} 元" for row in rows[:8]) or "没有"  # noqa: E731
    names = [row["name"] for row in paid[:8]]
    if answered is not None and {*names} <= answered:
        return ""
    return {"status": "ask", "kind": "alike", "names": names, "other": True, "numbered": False, "fact": (
        f"单据写以前已付 {amount:,.2f} 元，没写哪天到账。账上{customer}没用掉的预收只有 {there:,.2f} 元，对不上，先不新记收款。"
        f"已有收款：{told(paid, 'paid_amount')}；退货：{told([row for row in bills if row['is_return']], 'grand_total')}；"
        f"最近一份对账表：{sheets[0]['file_name'] if sheets else '客户档案里没存'}。"),
        "then": "请核这笔是哪次付的，还是退货抵的：是就点“不入账”；确实是一笔还没记过的收款，再点“按原样入账”。"}


async def _receive_payment_direct(
    db, *, command, reference, message, dry_run, confirmed_correction: bool = False,
) -> dict:
    """销售的钱只认 ERPNext（第 6 步）：读单收款直接调销售钱直写口子，本地不存收款决定。记过没有、像不像由账本里那一处认（#4985），
    这里只把同一次读出的几笔、答过的话交过去；它说像是记过就停下来问。
    没号的转账、承兑和付款一个做法：没有像是同一笔的就先记（待核银行流水），有像的才停下问。为什么：所有者 12-07、12-10
    “没凭据的收付款照记”；原来这里另有一道“没号就拦”，和付款两样，答过“是另一笔”也记不进。
    ERPNext 暂时连不上照读单现成的等待重试走、整件不记；口子拦下的大白话原因交模型或值班台。"""

    from contextlib import nullcontext

    from backend.kernel.runtime.public import preview_only
    from backend.modules.platform.operations.public import (
        chosen_payment_mode, payment_mode_name, payment_together, recorded_question, unverified_mode_note)
    from . import sales_money
    from .erpnext_ledger import Ledger, payment_identity
    from .ledger_documents import party_name

    customer, policy = await party_name(db, command.customer_party_id), settlement_policy()
    together = await payment_together(message, record_type="sales_payment", role="customer", own={
        "party": customer, "amount": str(command.amount), "day": command.business_date.isoformat(), "number": reference})
    # 没写付款方式的先看客户档：勾了“现结”的就是现金，不留空、不问。为什么：现结客户的一笔现金记进了银行户，挂了八天（12-18，#5041）。
    # 更正已记的那笔不套：这次没写，照旧用原来那笔的方式，不把核实过的转账改成现金。
    in_cash = False
    if not payment_mode_name(command.payment_method) and "payment_entry" not in together:
        ledger = Ledger.open()
        try:
            in_cash = await ledger.settles_in_cash(customer)
        finally:
            await ledger.close()
    look_first = command.paid_earlier and not reference
    mode = await chosen_payment_mode("cash" if in_cash else command.payment_method, ask_unstated=policy.ask_unstated_payment_method and not look_first)
    request = {
        "customer": customer, "posting_date": command.business_date.isoformat(), "amount": str(command.amount),
        "mode_of_payment": mode, "reference_no": reference,
        **({"entity": command.entity} if command.entity else {}),
        "original": command.original, "auto_allocate": True, "source_key": payment_identity("msg", f"{int(message.id)}:{reference}" if reference else str(int(message.id))),
        "source_message": str(int(message.id)), "evidence_message_ids": list(command.evidence_message_ids),
        "days": int(policy.threshold("payment_duplicate_window_days")),
        **together,
    }
    request["basis"] = "；".join(filter(None, (command.notes, "现结客户，按现金记" if in_cash else "", unverified_mode_note(mode, command.notes, request))))
    with preview_only() if dry_run or look_first else nullcontext():
        result = await sales_money.receive_payment(request, db=db)
    if look_first and result.get("status") != "already_done":
        ledger = Ledger.open()
        try:  # 同一张单上另一笔（这次新付的）已记过，不等于“以前付的”那笔也记过：没记过就先对账上早先的，不新记。
            found = await _earlier_receipt(ledger, customer=customer, day=command.business_date, amount=Decimal(str(command.amount)),
                                           answered={*together["distinct_from"]} if confirmed_correction else None)
        finally:
            await ledger.close()
        if not found:
            return await _receive_payment_direct(db, command=replace(command, paid_earlier=False), reference=reference, message=message, dry_run=dry_run,
                                                 confirmed_correction=confirmed_correction)
        if isinstance(found, str):
            return {"created": 0, "updated": 0, "payment_ref": found, "deduplicated": True,
                    "reason": "payment_already_in_ledger", "allocated_amount": Decimal(0)}
        result = found
    if result.get("status") == "ask":
        question = recorded_question(result, amount=canonical_decimal_text(Decimal(str(command.amount))))
        error = SalesPaymentError(question["say"])
        error.occurrence_identity, error.observed_value = question["occurrence_identity"], question
        raise error
    done = result.get("status") == "already_done"
    allocated = result.get("allocated_amount")
    if done and (allocated is None or command.entity):
        # 旧版已办回执不带分配结果，读原单；同时核对收款主体，避免仅改收款主体时被扩展包静默判已记过而仍挂在旧银行户。
        ledger = Ledger.open()
        try:
            old = await ledger.erp.get("Payment Entry", result["name"], live=True)
            if allocated is None:
                allocated = old["total_allocated_amount"]
            old_entity = str(old.get("payer_entity") or "").strip()
            if command.entity and old_entity != command.entity:
                err = SalesPaymentError(
                    f"原收款单 {result['name']} 的收款主体为“{old_entity or '空'}”，与本次指定的“{command.entity}”不同，"
                    "请经通用更正 erpnext.document 同步更正收款主体、银行账户与收款科目"
                )
                err.field = "payee_name"
                err.risk_code = "source_conflict"
                raise err
        finally:
            await ledger.close()
    if allocated is None:
        allocated = sum(Decimal(str(row[2])) for row in result.get("auto_allocated") or ())
    return {"created": 0 if done else 1, "updated": 0, "payment_ref": result.get("name"),
            "deduplicated": done, "reason": "payment_duplicate" if done else "", "allocated_amount": allocated}



async def apply_customer_order_payload(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    confirmed_correction: bool = False,
    dry_run: bool = False,
) -> dict:
    """客户订单（T1 销售计划）正式入口：直接记成原生销售订单（读单写入、人工审核共用）。

    payload 即客户订单消息的解析结果；同源重放零写入，模型判成已有计划的补充证据时只核对不写。``dry_run`` 是读单预览，
    预览、拦下的原因都由通用的计划负责方给（``sales_settlement.apply_sales_plan``）。
    """

    from backend.modules.sales_settlement.public import apply_sales_plan

    require_trade_record_module_enabled("customer_order")
    # 读单模型看过同订单号下已有的计划、判定这条消息就是那张的补充证据时写 sales_plan_document:<ERPNext 销售订单号>。
    linked = re.fullmatch(r"sales_plan_document:(\S+)", str((payload or {}).get("linked_formal_record") or "").strip())
    plan = dict(payload or {})
    entries = plan.get("entries") or []
    lines = []
    for index, entry in enumerate(entries):
        quantity = finite_decimal(entry.get("quantity"))
        unit = entry.get("unit") or entry.get("quantity_unit")
        weight = finite_decimal(entry.get("weight_g"))
        if quantity is None and weight is not None and unit in (None, "g", "克"):
            quantity, unit = weight, "克"
        rate = finite_decimal(entry.get("unit_price"))
        missing = None
        if quantity is None or quantity <= 0:
            missing = ("quantity", "订单行缺少有效的订货数量")
        else:
            rate, missing = settlement_policy().plan_entry_rate(entry, quantity, unit, rate, bool(linked))
        if not missing and not linked and entry.get("commercial_purpose") != "free_sample" and (rate is None or rate <= 0):
            missing = ("unit_price", "订单行缺可用成交单价")
        if missing:
            field, reason = missing
            return {"type": "customer_order", "status": "blocked", "created": 0, "skipped": 1,
                    "document_id": None, "risk_code": "source_required_field_missing",
                    "error_field": f"entries[{index}].{field}", "error": reason}
        lines.append({
            "ordered_quantity_num": quantity, "quantity_unit": unit, "unit_price": rate,
            "product_name": entry.get("product_name") or entry.get("item_name") or plan.get("product_name"),
            "spec_hint": entry.get("spec") or plan.get("spec_hint"),
            "requested_delivery_date": entry.get("requested_delivery_date") or plan.get("requested_delivery_date"),
            "order_line": entry.get("order_line") or (index + 1 if len(entries) > 1 else plan.get("order_line")),
            "batch_no": entry.get("batch_no") or plan.get("batch_no"),
            # 读单选定的 ERPNext 货品编码（#4070）：企业按它核货品，不再按品名、规格文字另认。
            "item_code": entry.get("item_code"),
        })
    if len(lines) == 1:
        plan.update(lines[0])
    elif lines:
        plan[PAGE_LINES_KEY] = lines
    result = await apply_sales_plan(
        db,
        source=SourceKey("msg", str(int(message.id))),
        payload=plan,
        actor=str(source_kind or "trade_ledger_agent"),
        confirmed_correction=bool(confirmed_correction),
        supplement_of=linked.group(1) if linked else None,
        dry_run=dry_run,
    )
    return {
        "type": "customer_order",
        "created": result["created"],
        "updated": result.get("updated", 0),
        "skipped": result["skipped"],
        "status": result["status"],
        **({"duplicate": True} if result.get("decision") in {"same_source", "supplement"} else {}),
        **{key: result[key] for key in ("error", "risk_code", "error_field") if result.get(key)},
        "document_id": result["document_id"],
    }
