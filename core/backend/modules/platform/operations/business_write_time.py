"""写入日期：原文写了哪天就记哪天；没写时沿用同一来源已记的单据日期，都没有才用写入那天。

各企业共用。哪些单据用哪一栏记发生日期由调用方给（单据登记在各自模块）；到期、排期和票面日期不走这里。
"""

from __future__ import annotations

from collections.abc import MutableMapping
from datetime import date, datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo


def _business_tz() -> ZoneInfo:
    from backend.config import settings

    return ZoneInfo(settings.business_timezone)


def business_write_now() -> datetime:
    from backend.timeutils import utc_now

    return utc_now().replace(tzinfo=timezone.utc).astimezone(_business_tz())


def resolve_write_time(value: Any, *, operation_at: datetime | None = None,
                       existing: Any = None, semantic: str = "ordinary",
                       precision: str = "date") -> tuple[date | datetime | None, str]:
    """只认负责方声明的发生时间；到期日、票面日期不走这里。"""
    if semantic not in {"ordinary", "history", "plan"} or precision not in {"date", "datetime"}:
        raise ValueError("invalid_business_time_semantic")
    if value not in (None, ""):
        if isinstance(value, bool):
            raise ValueError("invalid_business_time")
        if precision == "date":
            if isinstance(value, datetime):
                parsed = value.astimezone(_business_tz()).date() if value.tzinfo else value.date()
            elif isinstance(value, date):
                parsed = value
            else:
                text = str(value).strip()
                try:
                    parsed = date.fromisoformat(text)
                except ValueError:
                    instant = datetime.fromisoformat(text)
                    parsed = instant.astimezone(_business_tz()).date() if instant.tzinfo else instant.date()
        else:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip())
        return parsed, "explicit"
    if existing not in (None, ""):
        parsed, _ = resolve_write_time(existing, precision=precision)
        return parsed, "existing"
    if semantic != "ordinary":
        return None, "missing"
    instant = operation_at or business_write_now()
    if instant.tzinfo is None:
        raise ValueError("operation_time_requires_timezone")
    instant = instant.astimezone(_business_tz())
    return (instant.date() if precision == "date" else instant), "write_time"


def _defaulted_time(payload, field):
    value = payload.get(field)
    return value not in (None, "") and any(
        isinstance(item, dict)
        and isinstance(item.get("business_time_defaults"), dict)
        and field in item["business_time_defaults"]
        and item["business_time_defaults"][field] == value
        for item in payload.get("formal_context") or [])


def write_date_input(payload, field, aliases=()):
    """Validate every supplied alias; explicit dates precede frozen defaults."""
    explicit, frozen = [], []
    for name in dict.fromkeys((field, *aliases)):
        value = payload.get(name)
        if value in (None, ""):
            continue
        day = resolve_write_time(value)[0]
        (frozen if _defaulted_time(payload, name) else explicit).append(day)
    if len(set(explicit)) > 1 or (not explicit and len(set(frozen)) > 1):
        raise ValueError("business_time_alias_conflict")
    return (explicit[0] if explicit else None,
            datetime.combine(frozen[0], time(), _business_tz()) if frozen else None)


def materialize_write_date(payload, *, fields, operation_at=None):
    """把发生日期写进 ``fields`` 各栏（同一天）；没写日期而用了写入那天的，在正式依据里留一条标记。"""
    if not fields:
        return
    semantic = "plan" if payload.get("worksheet_kind") == "tomorrow_plan" else "ordinary"
    value, frozen = write_date_input(payload, fields[0], fields[1:])
    day, origin = resolve_write_time(value, operation_at=frozen or operation_at, semantic=semantic)
    if day is not None:
        for field in fields:
            payload[field] = day.isoformat()
        contexts = payload.get("formal_context")
        # Replace only this occurrence's marker, preserving other formal context.
        if contexts is not None:
            contexts[:] = [item for item in contexts if not (isinstance(item, dict)
                and isinstance(item.get("business_time_defaults"), dict)
                and set(item["business_time_defaults"]) & set(fields))]
        if origin == "write_time":
            if contexts is None:
                contexts = payload["formal_context"] = []
            contexts.append({"business_time_defaults": {field: day.isoformat() for field in fields}})


async def document_write_date(db, value, *, doc_type: str, source,
                              target_document_id=None, semantic="ordinary", operation_at=None, payload=None):
    """复用指定原单或同来源有效凭据的业务日期。"""
    from backend.kernel.runtime.public import document_catalog
    from backend.modules.platform.evidence.public import attached_originals, read_archived_source
    from .erpnext_client import ErpClient

    existing = None
    if value in (None, ""):
        types = doc_type if isinstance(doc_type, tuple) else (doc_type,)
        dates = set()
        erp = ErpClient.from_settings()
        try:
            if target_document_id is not None:
                _, head = await read_archived_source(erp, "business_documents", int(target_document_id))
                if head["doc_type"] not in types or head["docstatus"] != 1 or head["id"] != int(target_document_id):
                    raise ValueError("business_time_target_mismatch")
                dates.add(head.get("business_date"))
            else:
                parents = set()
                message = str(source.ref).partition(":")[0]
                if source.kind == "msg" and message.isdecimal():
                    targets = await erp.lookup_legacy_reference(source_kind="wechat", source_id=message)
                elif source.kind == "bank" and str(source.ref).isdecimal():
                    targets = await erp.lookup_legacy_reference(table="bank_transactions", legacy_id=source.ref)
                elif source.kind == "legacy" and str(source.ref).rpartition(":")[2].isdecimal():
                    table, _, ident = str(source.ref).rpartition(":")
                    targets = await erp.lookup_legacy_reference(table=table, legacy_id=ident)
                else:
                    targets = []
                parents.update((r["doctype"], r["name"]) for r in targets if r["docstatus"] < 2)
                for target in targets:
                    if target["doctype"] == "Bank Transaction" and target["docstatus"] == 1:
                        bank = await erp.get("Bank Transaction", target["name"])
                        parents.update((p["payment_document"], p["payment_entry"]) for p in bank.get("payment_entries") or ()
                                       if p.get("payment_document") and p.get("payment_entry"))
                split = source.kind == "msg" and doc_type != "sales_payment"
                for kind in types:
                    spec = document_catalog().spec_for(kind)
                    if spec and spec.source_business_dates:
                        dates.update(await spec.source_business_dates(db, source))
                    elif spec and spec.native_source_reader:
                        rows = await spec.native_source_reader(db, doc_type=kind, sources=[source], payload=payload or {})
                        dates.update(r.get("posting_date") for r in rows if r["docstatus"] == 1)
                    label = f"{kind}:{source.text()}"
                    stock = await erp.list("Stock Entry", fields=["name", "bizhub_source", "posting_date"],
                        filters=[["docstatus", "=", 1]], or_filters=[["bizhub_source", "=", label],
                            *([["bizhub_source", "like", label + ":%"]] if split else [])], live=True)
                    for row in stock:
                        ref = row["bizhub_source"]
                        if ref == label or (split and ref.startswith(label + ":")):
                            parents.add(("Stock Entry", row["name"]))
                            dates.add(row["posting_date"])
                for head in await attached_originals(erp, "business_documents", parents):
                    ref = str(head.get("source_ref"))
                    if (head["docstatus"] == 1 and head["doc_type"] in types and head["source_kind"] == source.kind
                            and (ref == source.ref or (split and ref.startswith(source.ref + ":")))):
                        dates.add(head.get("business_date"))
        finally:
            await erp.close()
        dates = {resolve_write_time(day)[0] for day in dates if day}
        if len(dates) > 1:
            raise ValueError("business_time_existing_source_conflict")
        existing = next(iter(dates), None)
    day, _origin = resolve_write_time(value, operation_at=operation_at, existing=existing, semantic=semantic)
    return day


async def owner_write_date(db, payload, ctx, field: str, *, value: Any = None,
                           semantic: str = "ordinary", operation_at: datetime | None = None):
    """Freeze one declared command date before preview and digest calculation."""
    if ctx.confirmed_correction or ctx.action_hint == "amend":
        semantic = "history"
    resolved_value, frozen = write_date_input(payload, field)
    if value is not None and (not _defaulted_time(payload, field) or value != payload.get(field)):
        resolved_value = resolve_write_time(value)[0]
    operation_at = frozen or operation_at
    day = await document_write_date(db, resolved_value,
                                    doc_type=ctx.doc_type, source=ctx.source,
                                    target_document_id=ctx.target_document_id,
                                    semantic=semantic, operation_at=operation_at, payload=payload)
    if day is not None and isinstance(payload, MutableMapping):
        payload[field] = day.isoformat()
    return day


async def message_write_date(db, payload, message, doc_type: str, *, field="business_date", aliases=()):
    from backend.kernel.runtime.public import SourceKey

    value, operation_at = write_date_input(payload, field, aliases)
    day = await document_write_date(db, value, doc_type=doc_type,
        source=SourceKey("msg", str(message.id)), operation_at=operation_at, payload=payload)
    if day is not None:
        payload[field] = day.isoformat()
    return day


async def restore_owner_command_write_date(db, *, command, fields, doc_type, existing_date=None):
    """Restore only server-defaulted dates before the Agent hashes a replay."""
    from backend.kernel.runtime.public import SourceKey

    payload = command["payload"]
    source_ids = command.get("source_message_ids") or []
    if not fields or not source_ids:
        return
    value, frozen = write_date_input(payload, fields[0], fields[1:])
    if value is not None:
        # An explicit alias wins even when another alias was server-defaulted.
        materialize_write_date(payload, fields=fields)
        command["business_date"] = value.isoformat()
        return
    if frozen is None:
        return
    if existing_date is not None:
        day = resolve_write_time(None, existing=existing_date, operation_at=frozen)[0]
    else:
        day = await document_write_date(db, None, doc_type=doc_type,
            source=SourceKey("msg", str(source_ids[0])), operation_at=frozen, payload=payload)
    for field in fields:
        payload[field] = day.isoformat()
    command["business_date"] = day.isoformat()
    for context in payload.get("formal_context") or []:
        if isinstance(context, dict) and isinstance(context.get("business_time_defaults"), dict):
            context["business_time_defaults"] = {field: day.isoformat() for field in fields}


__all__ = [
    "business_write_now", "document_write_date", "materialize_write_date", "message_write_date",
    "owner_write_date", "resolve_write_time", "restore_owner_command_write_date", "write_date_input",
]
