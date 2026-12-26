"""Formal customer receipts, evidence ownership, and per-order allocations."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.kernel.runtime.public import SourceKey, canonical_bank_reference, ref_source
from backend.modules.master_data.public import chosen_party, resolve_reference
from backend.modules.platform.operations.public import document_write_date, resolve_write_time

from .sales_allocation_amendment_service import (
    parse_sales_money,
)


class SalesPaymentError(ValueError):
    """A payment or allocation failed a formal ownership gate."""


def normalize_sales_payment_reference(value: Any) -> str:
    """Normalize a bank transaction or acceptance-draft identity.

    G7 余项：银行流水号的折叠口径统一进 identifier_grammar（NFKC、大写、去空白，
    上限按客户声明的 160，与 ``reference_no`` 列宽一致）。
    """

    return canonical_bank_reference(value)


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


async def structure_sales_payment_payload(
    db: AsyncSession,
    *,
    payload: dict[str, Any],
    source_scope: str,
) -> dict[str, Any]:
    """Close a customer receipt to one active formal customer.

    The receipt owner deliberately does not infer allocations here.  A
    confirmed payment may remain unallocated until every sales receivable is
    priced and separately linked.
    """

    customer = await resolve_reference(
        db,
        payload=payload,
        domain="party",
        raw_text=_text(payload.get("customer_name") or payload.get("payer_name")),
        explicit_id=payload.get("customer_party_id") or None,
        selected=None if payload.get("customer_party_id") else await chosen_party(db, payload.get("customer_code")),
        role="customer",
        source_scope=source_scope,
        risk_field="customer_name",
    )
    payload["customer_party_id"] = customer.entity_id
    payload["customer_canonical_name"] = customer.label
    raw_method = _text(payload.get("payment_method")).casefold()
    if not settings.generic_runtime and raw_method not in {"bank_transfer", "bank_acceptance", "cash", "other", "unknown"}:
        if any(token in raw_method for token in ("承兑", "汇票", "draft", "acceptance")):
            payload["payment_method"] = "bank_acceptance"
        elif any(token in raw_method for token in ("转账", "回单", "bank transfer", "wire")):
            payload["payment_method"] = "bank_transfer"
        elif any(token in raw_method for token in ("现金", "cash")):
            payload["payment_method"] = "cash"
        else:
            payload["payment_method"] = "other"
    method = _text(payload.get("payment_method")).casefold()
    if not _text(payload.get("reference_no")):
        reference_keys = (
            ("bill_no", "draft_no", "instrument_no")
            if method == "bank_acceptance"
            else (
                "transaction_no",
                "bank_transaction_no",
                "bank_reference_no",
                "bank_serial_no",
            )
            if method == "bank_transfer"
            else ()
        )
        for key in reference_keys:
            reference = _text(payload.get(key))
            if reference:
                payload["reference_no"] = reference
                break
    payload["master_data_status"] = "resolved"
    return payload


def _money(value: Any, *, field: str, allow_zero: bool = False) -> Decimal:
    return parse_sales_money(
        value,
        field=field,
        error_type=SalesPaymentError,
        allow_zero=allow_zero,
    )




def _payment_document_source(
    *,
    source_wechat_message_id: int | None,
    source_ref: str,
    customer_party_id: int,
    business_date: date,
    reference: str,
) -> SourceKey:
    """收款单据来源：消息 → ``msg``（一条消息承兑/收到多张票据时带票号 ``msg:<消息>:<票号>``，
    不同票号是不同收款；无号收款保持消息级来源，同消息歧义与窗口补号口径不变），可解析的
    来源引用（如 ``bank_transaction:<id>``）按引用，其余页面/管理端录入用确定性文本
    （同参数重放判 same_source）。"""

    if source_wechat_message_id is not None:
        if reference:
            return SourceKey("msg", f"{int(source_wechat_message_id)}:{reference}")
        return SourceKey("msg", str(int(source_wechat_message_id)))
    parsed = ref_source(source_ref)
    if parsed is not None:
        return parsed
    if str(source_ref or "").startswith("bank-business:"):
        return SourceKey("bank",str(source_ref))
    # 页面手工录入没有可判重的外部身份（无消息号、无来源引用、无流水号）：每次提交都是
    # 独立收款，与旧口径一致（同日两笔相同现金收款是两笔）；重试判重由调用方带
    # source_ref 或消息号承担。
    return SourceKey(
        "page",
        str(source_ref or "").strip()
        or f"management-payment:{int(customer_party_id)}:{business_date.isoformat()}:{uuid4().hex}",
    )


async def _archived_payment_day(erp, db, source, *, reference, customer_party_id, amount, method):
    from backend.modules.platform.evidence.public import attached_originals
    from backend.modules.platform.operations.public import payment_mode_name
    from .ledger_documents import party_name

    msg = source.ref.partition(":")[0]
    if source.kind != "msg" or not msg.isdecimal():
        return None
    targets = await erp.lookup_legacy_reference(source_kind="wechat", source_id=msg)
    parents = {(r["doctype"], r["name"]) for r in targets if r["doctype"] == "Payment Entry"}
    heads = [h for h in await attached_originals(erp, "business_documents", parents)
             if h["doc_type"] == "sales_payment" and h["source_kind"] == "msg" and
             (str(h["source_ref"]) == msg or str(h["source_ref"]).startswith(msg + ":"))]
    if not heads:
        return None
    exact = [h for h in heads if h["docstatus"] == 1 and h["source_ref"] == source.ref]
    versions = await attached_originals(erp, "business_document_versions", parents)
    renamed = False
    if not exact and reference:
        old_ids = set()
        for h in heads:
            history = [v for v in versions if v["document_id"] == h["id"]]
            if {v["version"] for v in history} != set(range(1, h["current_version"] + 1)):
                raise SalesPaymentError("payment_reference_conflict")
            for v in history:
                lines = json.loads(v["body_snapshot_json"])["document"]["lines"]
                if len(lines) == 1 and normalize_sales_payment_reference(lines[0].get("reference_no")) == reference:
                    old_ids.add(h["id"])
        if len(old_ids) > 1:
            raise SalesPaymentError("payment_reference_conflict")
        exact = [h for h in heads if h["id"] in old_ids and reference not in
                 {normalize_sales_payment_reference(v) for v in json.loads(h["external_ids_json"])}]
        renamed = bool(exact)
        if not exact:
            exact = [h for h in heads if h["docstatus"] == 1 and h["source_ref"] == msg and reference in
                     {normalize_sales_payment_reference(v) for v in json.loads(h["external_ids_json"])}]
    if not exact:
        return None
    if len(exact) != 1:
        raise SalesPaymentError("payment_reference_conflict")
    head = exact[0]
    if head["docstatus"] != 1:
        return None
    links = await erp.lookup_legacy_reference(table="business_documents", legacy_id=head["id"])
    names = {r["name"] for r in links if r["doctype"] == "Payment Entry" and r["docstatus"] == 1}
    if len(names) != 1 or ("Payment Entry", next(iter(names))) not in parents:
        raise SalesPaymentError("payment_reference_conflict")
    current = [v for v in versions if v["document_id"] == head["id"] and v["version"] == head["current_version"]]
    if len(current) != 1 or current[0]["docstatus"] != 1:
        raise SalesPaymentError("payment_reference_conflict")
    body = json.loads(current[0]["body_snapshot_json"])
    lines = body["document"]["lines"]
    if (len(lines) != 1 or (body["source"]["kind"], body["source"]["ref"]) != (head["source_kind"], head["source_ref"])
            or body["document"]["doc_type"] != "sales_payment"):
        raise SalesPaymentError("payment_reference_conflict")
    from backend.kernel.runtime.public import row_refs
    refs = {i for t, i in row_refs(body) if t == "sales_payments"}
    if refs:
        line = lines[0]
        if len(refs) != 1 or tuple(line.get("source_row") or (line.get("table"), line.get("id"))) != ("sales_payments", next(iter(refs))):
            raise SalesPaymentError("payment_reference_conflict")
        referenced = await erp.lookup_legacy_reference(table="sales_payments", legacy_id=next(iter(refs)))
        if not names.issubset({r["name"] for r in referenced if r["doctype"] == "Payment Entry" and r["docstatus"] == 1}):
            raise SalesPaymentError("payment_reference_conflict")
    payment = await erp.get("Payment Entry", names.pop())
    if (payment["docstatus"] != 1 or payment.get("payment_type") != "Receive" or payment.get("party_type") != "Customer"
            or payment["party"] != await party_name(db, customer_party_id)
            or _money(payment["paid_amount"], field="payment_amount") != _money(amount, field="payment_amount")
            or payment.get("mode_of_payment") != payment_mode_name(method)
            or reference and not renamed and normalize_sales_payment_reference(payment.get("reference_no")) != reference
            or renamed and normalize_sales_payment_reference(payment.get("reference_no")) not in
            {normalize_sales_payment_reference(v) for v in json.loads(head["external_ids_json"])}
            or str(head["business_date"]) != str(payment["posting_date"])):
        raise SalesPaymentError("payment_reference_conflict")
    return date.fromisoformat(str(payment["posting_date"]))


async def sales_payment_write_date(db, value, *, customer_party_id, amount, method, reference,
                                   source=None, source_message_id=None, operation_at=None):
    """Recover the original posting date for an exact payment source."""

    if value not in (None, ""):
        return resolve_write_time(value)[0]
    if source is None:
        source = _payment_document_source(source_wechat_message_id=source_message_id,
            source_ref="", customer_party_id=customer_party_id, business_date=None, reference=reference)
    if source.kind == "msg":
        from .erpnext_ledger import Ledger, payment_identity
        from .ledger_documents import party_name
        from backend.modules.platform.operations.public import payment_mode_name

        ledger = Ledger.open()
        try:
            match = await ledger.current("Payment Entry", payment_identity(source.kind, source.ref))
            if match:
                payment = await ledger.erp.get("Payment Entry", match["name"])
                if (payment["party"] != await party_name(db, customer_party_id)
                        or _money(payment["paid_amount"], field="payment_amount") != _money(amount, field="payment_amount")
                        or payment.get("mode_of_payment") != payment_mode_name(method)
                        or (reference and normalize_sales_payment_reference(payment.get("reference_no")) != reference)):
                    raise SalesPaymentError("payment_reference_conflict")
                return date.fromisoformat(str(payment["posting_date"])[:10])
            day = await _archived_payment_day(ledger.erp, db, source, reference=reference,
                customer_party_id=customer_party_id, amount=amount, method=method)
            if day is not None:
                return day
        finally:
            await ledger.close()
    return await document_write_date(db, None, doc_type="sales_payment", source=source,
                                     operation_at=operation_at)
