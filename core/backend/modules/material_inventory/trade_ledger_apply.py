"""读单发货和物料事件的库存写口。企业的发货校验与报数规则由销售结算策略提供。"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import SourceKey
from backend.modules.platform.agent_runtime.public import require_trade_record_module_enabled, sales_batch_mixed_document_guardrail_hits
from backend.modules.platform.source_ingress.public import SourceMessage, message_store
from backend.modules.sales_settlement.public import settlement_policy
from .material_inventory_event_service import MaterialInventoryEventError, submit_material_move
from .policy import material_policy


async def _apply_native_shipment(db, *, payload, message, business_date, source_kind, dry_run,
                                 confirmed_correction, semantic_observations):
    """按批号、按克重认出每家发的是哪几块、哪几片，拼好发货单，一家一张交共用收发货入口去记（查重、应收、现结、写账都在那里，#5281）。"""
    from backend.kernel.runtime.public import DocumentCommand, DocumentKernelError, SourceKey, document_catalog, document_intake, is_preview_only
    from backend.modules.inventory.public.erpnext import posting_instant, sync_inventory_review_todos
    from backend.modules.material_inventory.public import InventoryLedger, stock_posting_clock
    from backend.modules.platform.operations.public import LedgerError, LedgerStockShortage, LedgerUnavailable
    from backend.modules.sales_settlement.public import sales_money, shipment_prices
    from backend.modules.trade_core.public import Prepared, at_party, carry_out, record_movement

    policy = settlement_policy()
    dry_run = dry_run or is_preview_only()
    missing = policy.shipment_identity_error(payload.get("entries") or [])
    if missing:
        missing.pop("mixed", None)
        return missing
    source = SourceKey("msg", str(message.id))
    payload = deepcopy(payload)
    try:
        ledger = InventoryLedger(settings=material_policy().shadow_settings())
        try:
            prior = await ledger.source_documents(f"sales_batch:{source.text()}")
        finally:
            await ledger.close()
    except (LedgerError, LedgerUnavailable) as exc:
        return {"type": "sales_batch", "created": 0, "error": str(exc)}
    policy.restore_shipment_batches(payload, prior)
    # 同源更正沿用原单时刻，首发用当地消息时刻，逐件预览和过账读同一个值。
    when = min((posting_instant(doc).time().isoformat() for _, doc in prior if doc.get("posting_time")),
               default=stock_posting_clock(getattr(message, "wechat_timestamp", None)))
    command = DocumentCommand(
        doc_type="sales_batch", source=source, idempotency_key=f"sales-batch:{source.text()}",
        owner_context={"stock_posting_time": when},
        payload={**payload, "business_date": str(business_date), "source_scope": str(message.group_name or ""),
                 "source_kind": source_kind, "semantic_observations": semantic_observations,
                 "source_message_id": message.source_message_id, "source_group_name": message.group_name,
                 "sender": message.sender},
        actor=source_kind, confirmed_correction=policy.confirmed_correction_of(source_kind, confirmed_correction),
    )
    try:
        preview = await document_intake(db, command, native_ledger=True)
        broken = policy.document_violation_error("sales_batch", preview.violations)
        if broken and not prior:  # 这条消息记过的先认出“记过”，没记过才说为什么记不了
            return broken
        if not preview.planned_moves:
            raise DocumentKernelError("sales_shipment_rows_unresolved", "没有闭合到库存出货的明细",
                                      risk_code="reference_ambiguous")
        # 读单挑中的下单群计划（linked_formal_record=sales_plan:<计划消息号>）带到每行，发货单行挂那张计划的订单行。
        plan = re.fullmatch(r"sales_plan:(\d+)", str(payload.get("linked_formal_record") or "").strip())
        lines = [{**line, "plan_source": f"msg:{plan.group(1)}"} for line in preview.document.lines] if plan \
            else preview.document.lines
        async with shipment_prices(db, f"sales_batch:{source.text()}", lines):
            documents = await document_catalog().adapter(preview.planned_moves[0].item_kind).shipment_documents(
                db, preview, basis=str(payload.get("notes") or ""), posting_time=when)
    except (DocumentKernelError, LedgerError, LedgerUnavailable, ValueError) as exc:
        return {"type": "sales_batch", "created": 0, "error": str(exc), "risk_code": getattr(exc, "risk_code", None)}

    async def nothing(*_):
        return {}

    def prepare(doc, before, after):
        async def settle():
            if broken:
                return broken
            # 补记、期初下限都可能改变过账时刻，直接核对最终发货单上的每一块。
            if conflicts := await policy.shipment_outbound_conflicts(db, {"goods": {"doctype": "Delivery Note", "doc": doc}}, business_date, message):
                return {"error": ";".join(conflicts), "risk_code": "owner_lifecycle_conflict"}
            await sales_money.price_no_vat_rows(doc)
            reported = await policy.shipment_reported_attention(nothing, preview)([{"ref": "goods", "doc": doc}], [])
            prepared.after = [*after, *(reported.get("after") or ())]

        doc["ignore_pricing_rule"] = 1
        prepared = Prepared(doc, settle, before, after, {"bizhub_estimated": int(_shipment_has_estimated_price(payload))})
        return prepared

    def said_goods(said):  # 同一条消息另一份读数里报的几家
        # 同一来源分交几张时，旁边那张也要按发货行的货号和数量核。只传品名和旧数量栏会把已发的一张算到另一张上（#5281）。
        found = {}
        for entry in said.get("entries") or ():
            party = entry.get("customer_canonical_name") or entry.get("customer_name") or ""
            found.setdefault(party, []).append({"item_code": entry.get("item_code") or entry.get("product_name"),
                "qty": str(entry.get("weight_g") or entry.get("quantity_num") or entry.get("quantity") or 0)})
        return [{"party": party, "goods": goods, "day": str(said.get("business_date") or business_date)[:10],
                 "waybill": said.get("tracking_no")} for party, goods in found.items()]

    houses = [(prepare(*document), {
        "customer_name": document[0]["customer"], "tracking_no": document[0].get("lr_no"), "business_date": document[0]["posting_date"],
        "remarks": "\n".join(dict.fromkeys(filter(None, (row.get("bizhub_no_vat_invoice_basis") for row in document[0]["items"])))) or None,
        "source_message_ids": sorted({int(value) for value in (message.id, payload.get("source_image_id"), payload.get("context_message_id"), *(payload.get("source_message_ids") or ()))
                                      if str(value or "").isdigit()}),
        "lines": [{"item_code": row["item_code"], "qty": str(row["qty"]), "uom": row["uom"], "rate": row.get("rate")} for row in document[0]["items"]],
    }) for document in documents]
    own = [{"party": house["customer_name"], "goods": [{"item_code": row["item_code"], "qty": row["qty"], "rejected_qty": "0"} for row in house["lines"]],
            "day": house["business_date"], "waybill": house["tracking_no"],
            "at": [i for i, entry in enumerate(payload["entries"]) if house["customer_name"] in (
                entry.get("customer_canonical_name"), entry.get("customer_name"), entry.get("customer_party_id"))]} for _, house in houses]
    held, first = [], 0

    async def each(trial: bool, **more) -> dict[str, Any]:
        """几家挨个过一遍，有一家停了就回它停下的话。"""
        results.clear()
        for index, (prepared, house) in enumerate(houses):
            result = await record_movement(record_type="delivery", payload=house, message=message, db=db, source_kind=source_kind, dry_run=trial, prepared=prepared, batch={
                "record_type": "sales_batch", "own": own, "index": index, "shape": said_goods, "days": 0, **more})
            if result.get("error"):
                return {**at_party(result, house["customer_name"], len(houses)), "type": "sales_batch", "created": 0, "error_field": "entries"}
            results.append(result)
        return {}

    results: list[dict[str, Any]] = []
    try:  # 几家的攒着一起试算，都能记才一次记完：发货单已经开了一半再停，剩下那家补起来要人记得哪家还没开
        if dry_run and (stopped := await each(True)):
            return stopped
        if not dry_run:
            if stopped := await each(False, **({"held": held} if len(houses) > 1 else {})):
                return stopped
            if held:
                first, books = sum(row["created"] for row in results), InventoryLedger(settings=material_policy().shadow_settings())
                try:
                    await carry_out(books.erp, [message.id, "houses", held], held, preview=False)
                finally:
                    await books.close()
                if stopped := await each(False):  # 账已记成，再过一遍只补挂原图
                    return stopped
    except LedgerStockShortage as exc:  # 同一根毛坯再入一次库批号后缀会变，按不带后缀的也叫得醒
        keys = [json.loads(key) for key in exc.detail["inventory_keys"]]
        exc.detail["inventory_keys"] = sorted({json.dumps([code, name]) for code, batch in keys for name in (batch, batch.rpartition("@")[0] or batch)})
        raise
    except LedgerError as exc:
        return {"type": "sales_batch", "created": 0, "error": str(exc), "error_field": "entries", "risk_code": getattr(exc, "risk_code", None) or "owner_lifecycle_conflict"}
    if keys := [] if dry_run else [item["key"] for prepared, _ in houses for action in prepared.after if action.get("op") == "sync_todos"
                                   for item in action.get("items", ()) if ":delivery_order_line_review:" in item.get("key", "")]:
        await sync_inventory_review_todos(None, keys=keys)  # 正式单号提交后才有，待办这时才挂得上原单
    created, names = first or sum(bool(row["created"]) for row in results), [row["erp_docname"] for row in results if row.get("erp_docname")]
    return {**results[0], "type": "sales_batch", "applied": True, "created": len(preview.document.lines) if created else 0, "deduplicated": not created,
            "duplicate": not created, "delivery_notes": names, "dry_run": dry_run,
            "inventory_stock": {"created": created, "cancelled": 0, "unchanged": len(results) - created, "requests": created, "documents": names},
            **({"evidence": "pending_evidence"} if any(row.get("evidence") == "pending_evidence" for row in results) else {})}


def _shipment_has_estimated_price(payload):
    return any(str(entry.get("price_source") or "") == "price_candidate"  # 没写价、照价目表补的由 ``open_prices`` 打勾
               for entry in payload.get("entries") or () if isinstance(entry, dict))


async def apply_sales_batch_payload(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    dry_run: bool = False,
    confirmed_correction: bool | None = None,
    semantic_observations: bool = False,
) -> dict:
    """校验销售发货读单，按来源交给原生发货单和库存过账。"""

    policy = settlement_policy()
    policy.prepare_shipment(payload)

    require_trade_record_module_enabled("sales_batch")
    business_date = await material_policy().message_write_date(db, payload, message, 'sales_batch', field='business_date', aliases=())
    if business_date is None:
        return {"type": "sales_batch", "created": 0, "error": "no_message_business_date"}
    error = await policy.close_shipment_master_data(
        db, payload=payload, source_scope=str(message.group_name or ""), semantic_observations=semantic_observations,
    )
    if error:
        return error
    conflict = await policy.shipment_invoice_conflict(db, payload)
    if conflict:
        return conflict
    mixed_document_hits = sales_batch_mixed_document_guardrail_hits(payload)
    if mixed_document_hits:
        raise ValueError(mixed_document_hits[0]["detail"])
    return await _apply_native_shipment(
        db, payload=payload, message=message, business_date=business_date, source_kind=source_kind,
        dry_run=dry_run, confirmed_correction=confirmed_correction, semantic_observations=semantic_observations,
    )


async def preview_sales_batch_payload(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    confirmed_correction: bool | None = None,
    semantic_observations: bool = False,
) -> dict[str, Any]:
    """Query-only Owner preflight for an already structured sales batch.

    Semantic Owner normalization has already closed customer, product, unit,
    and price master data before this function runs.  The preview keeps the
    read-only writer guards (mixed document, ledger conflicts, evidence
    existence) and delegates the write rehearsal to
    ``apply_sales_batch_payload(dry_run=True)``; formal apply remains the
    only writer.
    """

    policy = settlement_policy()

    conflict = await policy.shipment_invoice_conflict(db, payload)
    if conflict:
        return conflict
    business_date = await material_policy().message_write_date(db, payload, message, 'sales_batch', field='business_date', aliases=())
    if business_date is None:
        return {
            "type": "sales_batch",
            "created": 0,
            "error": "no_message_business_date",
        }
    mixed_document_hits = sales_batch_mixed_document_guardrail_hits(payload)
    if mixed_document_hits:
        return {
            "type": "sales_batch",
            "created": 0,
            "error": str(mixed_document_hits[0]["detail"]),
        }

    effective_entries = [
        entry
        for entry in payload.get("entries") or []
        if isinstance(entry, dict)
        and (
            str(entry.get("product_name") or "").strip()
            or str(entry.get("customer_name") or "").strip()
        )
    ]
    if not effective_entries:
        return {
            "type": "sales_batch",
            "created": 0,
            "error": "sales_batch_has_no_effective_entries",
            "error_code": "sales_batch_has_no_effective_entries",
        }

    evidence_message_ids: set[int] = set()
    for raw_message_id in payload.get("source_message_ids") or []:
        try:
            evidence_message_ids.add(int(raw_message_id))
        except (TypeError, ValueError):
            continue
    for entry in effective_entries:
        for raw_message_id in entry.get("evidence_message_ids") or []:
            try:
                evidence_message_ids.add(int(raw_message_id))
            except (TypeError, ValueError):
                continue
    if evidence_message_ids:
        existing_message_ids = set(await message_store.get_messages(sorted(evidence_message_ids)))
        missing_message_ids = evidence_message_ids - existing_message_ids
        if missing_message_ids:
            return {
                "type": "sales_batch",
                "created": 0,
                "error": "销售证据引用了不存在的正式消息: "
                + "、".join(
                    str(value) for value in sorted(missing_message_ids)
                ),
            }

    return await apply_sales_batch_payload(
        payload=payload,
        message=message,
        db=db,
        dry_run=True,
        confirmed_correction=confirmed_correction,
        semantic_observations=semantic_observations,
    )


def _resolved_material_gate_ref(payload: dict[str, Any], domain: str) -> tuple[int, int]:
    rows = [
        row
        for row in (payload.get("_master_data_resolution_gate") or [])
        if isinstance(row, dict)
        and row.get("domain") == domain
        and isinstance(row.get("gate"), dict)
        and row["gate"].get("allowed") is True
        and str(row.get("selectedCanonicalRef") or "").startswith(f"{domain}:")
    ]
    refs = {
        (
            int(str(row["selectedCanonicalRef"]).split(":", 1)[1]),
            int(row["resolutionEventId"]),
        )
        for row in rows
        if str(row.get("selectedCanonicalRef") or "").split(":", 1)[1].isdigit()
        and str(row.get("resolutionEventId") or "").isdigit()
    }
    if len(refs) != 1:
        raise MaterialInventoryEventError(f"{domain}_master_data_resolution_not_unique", risk_code="master_data_ambiguous")
    return next(iter(refs))


async def apply_material_inventory_event_payload(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    confirmed_correction: bool = False,
) -> dict[str, Any]:
    """物料收/领/退/转/废经单据内核判定并直写 ERPNext 库存凭证（同消息重放零写入）。"""
    try:
        item_id, material_resolution_event_id = _resolved_material_gate_ref(payload, "material")
        quantity_unit_id, _unit_resolution_event_id = _resolved_material_gate_ref(payload, "unit")
        event_type = str(payload.get("event_type") or "").strip()
        from_key = str(payload.get("from_location_key") or "").strip()
        to_key = str(payload.get("to_location_key") or "").strip()
        location_keys = {value for value in (from_key, to_key) if value}
        from .stock_move_ledger import MaterialLedgerAdapter
        location_ids = {
            str(row["key"]): int(row["id"])
            for _, row in (await MaterialLedgerAdapter.active_material_locations() if location_keys else ())
            if str(row["key"]) in location_keys
        }
        if len(location_ids) != len(location_keys):
            raise MaterialInventoryEventError("material_location_not_formal", risk_code="master_data_ambiguous")
        decision = payload.get("_business_agent_decision") if isinstance(payload.get("_business_agent_decision"), dict) else {}
        decision_source_key = str(decision.get("source_key") or "").strip()
        if not decision_source_key:
            raise MaterialInventoryEventError("business_agent_decision_source_missing")
        business_date = await material_policy().message_write_date(db, payload, message, 'material_inventory_event', field='event_date', aliases=('business_date',))
        if business_date is None:
            raise MaterialInventoryEventError("wechat_business_date_missing")
        result = await submit_material_move(
            db,
            source=SourceKey("msg", str(int(message.id))),
            event_date=business_date,
            event_type=event_type,
            item_id=int(item_id),
            quantity=payload.get("quantity"),
            quantity_unit_id=int(quantity_unit_id),
            from_location_id=location_ids.get(from_key),
            to_location_id=location_ids.get(to_key),
            actor="trade-ledger-agent",
            source_kind=str(source_kind or "trade_ledger_agent"),
            notes=str(payload.get("notes") or ""),
            master_data_resolution_event_id=int(material_resolution_event_id),
            confirmed_correction=bool(confirmed_correction),
        )
    except (MaterialInventoryEventError, TypeError, ValueError) as exc:
        return {"type": "material_inventory_event", "created": 0, "error": str(exc),
                "risk_code": getattr(exc, "risk_code", None)}
    return {"type": "material_inventory_event", **result}
