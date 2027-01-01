"""统一更正入口按 ERPNext 原生凭证号改库存凭证、盘点单（委外订单、收货单提示到原生页修订）。"""

import json
from decimal import Decimal, InvalidOperation

from backend.kernel.runtime.public import is_preview_only
from backend.modules.inventory.public.erpnext import InventoryLedger, NAMESPACE
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec
from backend.modules.platform.operations.public import (
    ErpClient, LedgerError, prior_line_target, prior_name_target, with_amendments,
)

_SUBCONTRACTING_TYPES = ("Subcontracting Order", "Subcontracting Receipt")
_AMENDABLE_TYPES = ("Stock Entry", "Stock Reconciliation")
_EDITABLE = {"Stock Entry": frozenset({"qty", "batch_no", "s_warehouse", "t_warehouse"}), "Stock Reconciliation": frozenset({"qty", "batch_no", "warehouse"})}
_ROW_FIELDS = sorted(frozenset().union(*_EDITABLE.values()))
_REMARKS_SOURCE = "统一更正入口"


async def _stock_document(erp, ref, *, doctype=None):
    """这张有效的库存凭证（作废＋修订过的原单号由统一入口先顺修订链认成现单号，这里只认有效单）。"""
    ledger = InventoryLedger(erp=erp)
    for doctype in (doctype,) if doctype else (*_AMENDABLE_TYPES, *_SUBCONTRACTING_TYPES):
        name = str(ref)
        if name:
            rows = await ledger.erp.list(doctype, fields=["name", "docstatus"], live=True, filters=[
                ["company", "=", ledger.config.company], ["name", "=", name]])
            if not rows:
                continue
            if int(rows[0]["docstatus"]) == 1:
                doc = await ledger.erp.get(doctype, name, live=True)
                if doc.get("company") != ledger.config.company or doc.get("docstatus") != 1:
                    return None
                if doctype in _SUBCONTRACTING_TYPES:
                    return doc
                if doctype == "Stock Entry" and doc.get("subcontracting_order"):
                    order = await ledger.erp.get("Subcontracting Order", doc["subcontracting_order"], live=True)
                    if order.get("company") == ledger.config.company and order.get("docstatus") == 1:
                        return order
                    return None
                key = str(doc.get("bizhub_source_key") or "")
                if doctype == "Stock Reconciliation":
                    comments = await ledger.reconciliation_comments_latest_first(name)
                    return {**doc, "_bizhub_remarks": InventoryLedger.latest_reconciliation_remarks(comments, source=_REMARKS_SOURCE)}
                # 库存写口记的单（…:move:）和整库搬迁带来的单（opening:…）都能在这里更正：写入那一步原生作废＋修订，
                # 沿用原单的来源身份（搬迁单照搬迁的身份）。发货、退货连应收一起改，走 ``erpnext.document``。
                if key.startswith((NAMESPACE + ":move:", "opening:")):
                    return doc
                return None
            return None


def _values(doc):
    doctype = doc["doctype"]
    day = doc.get("posting_date") or doc.get("transaction_date")
    remarks = (
        {"remarks": InventoryLedger.latest_stock_remarks(doc.get("bizhub_correction_remarks"))}
        if doctype == "Stock Entry"
        else {"remarks": doc.get("_bizhub_remarks", "")}
        if doctype == "Stock Reconciliation"
        else {}
    )
    return {"posting_date": str(day)[:10],
        **remarks,
        "stock_items": [
        {"row": row["name"], **{key: row[key] for key in _ROW_FIELDS if key in row}}
        for row in doc["items"]]}


def _row_updates(value, doctype, original_items):
    if not isinstance(value, list) or not value:
        raise BusinessEditError("请填写要改的明细行")
    found = {row["name"]: row for row in original_items}
    allowed = _EDITABLE[doctype]
    updates = {}
    for row in value:
        name = row.get("row") if isinstance(row, dict) else None
        if not name or name in updates or name not in found or set(row) - {"row", *allowed}:
            raise BusinessEditError("请用原凭证的明细行号，每行只列一次，并填写可改字段")
        patch = {key: row[key] for key in allowed if key in row}
        if "qty" in patch:
            try:
                qty = Decimal(str(patch["qty"]))
                minimum = qty >= 0 if doctype == "Stock Reconciliation" else qty > 0
                if not qty.is_finite() or not minimum:
                    raise InvalidOperation
            except (ValueError, InvalidOperation):
                raise BusinessEditError("数量无效，请按原凭证的方向填写，盘点可填零") from None
            patch["qty"] = float(qty)
        updates[name] = patch
    return updates


async def _stock_plan(ledger, doc, patch, *, reason, actor):
    doctype = doc["doctype"]
    if doctype in _SUBCONTRACTING_TYPES:
        label = "委外订单" if doctype == "Subcontracting Order" else "委外收货单"
        raise BusinessEditError(f"请在 ERPNext 原生{label} {doc['name']} 上修订")
    edits = (patch or {}).get("stock_items")
    updates = _row_updates(edits, doctype, doc["items"]) if edits is not None else {}
    stock_changed = patch is None or str(patch.get("posting_date", doc["posting_date"])) != str(doc["posting_date"]) or any(
        any(value != row.get(field) for field, value in updates.get(row["name"], {}).items())
        for row in doc["items"])
    if patch and "remarks" in patch and doctype not in ("Stock Entry", "Stock Reconciliation"):
        raise BusinessEditError("只有库存凭证和盘点单可在这里改说明", code="field_not_allowed")
    if patch and "remarks" in patch and doctype == "Stock Reconciliation" and stock_changed:
        raise BusinessEditError("盘点单在这里请单独补说明；改数量或日期时更正理由会自动记入新单评论", code="field_not_allowed")
    if not stock_changed:
        if doctype == "Stock Reconciliation" and "remarks" in patch and not str(patch["remarks"] or "").strip():
            raise BusinessEditError("请填写盘点单的说明")
        if "remarks" not in patch or (patch["remarks"] or "") == _values(doc).get("remarks", ""):
            return []
        return await ledger.stock_remarks_plan([doc], patch["remarks"], source=_REMARKS_SOURCE, actor=actor, reason=reason)

    if doctype == "Stock Reconciliation":
        key = str(doc.get("bizhub_source_key") or "")
        if key and not key.startswith((NAMESPACE + ":move:", "opening:")):
            raise BusinessEditError("这张盘点单只支持在这里补说明；改数量或作废请回原录入入口办理")

    original = [(doctype, doc)]
    if patch is None:
        return [{"op": "change", "doctype": doctype, "name": doc["name"], "expected_modified": doc["modified"],
                 "void": True, "note": reason}]

    # 只算跨盘点、估值和来源所需的行。修订底稿和旧行映射由账本按原单版本生成。
    missing = {row["serial_and_batch_bundle"] for row in doc["items"] if row.get("serial_and_batch_bundle") and not row.get("batch_no")}
    batches = await ledger.stock_batch_entries(missing) if missing and doctype == "Stock Entry" else {}
    replacement = {"posting_date": patch.get("posting_date", doc["posting_date"]), "posting_time": doc.get("posting_time"), "items": []}
    for old in doc["items"]:
        row = {key: old[key] for key in (*_ROW_FIELDS, "name", "item_code", "uom", "conversion_factor", "allow_zero_valuation_rate", "valuation_rate") if key in old}
        if (bundle := old.get("serial_and_batch_bundle")) and not row.get("batch_no"):
            if len(batches.get(bundle, ())) != 1:
                raise BusinessEditError("凭证用了批次包，请在 ERPNext 原生页面修订")
            row["batch_no"] = next(iter(batches[bundle]))
        row.update(updates.get(old["name"], {}))
        replacement["items"].append(row)
    correction = None
    if doctype == "Stock Entry":
        await ledger.check_stock_correction_after_reconciliation([doc], [replacement])
        correction = dict(remarks=patch.get("remarks", reason), source=_REMARKS_SOURCE, actor=actor)
    actions, _ = await ledger.stock_revision_plan(original, replacements=[(doctype, replacement)], reason=reason, stock_correction=correction)
    return actions


class StockRows:
    table = "erp_inventory_stock"

    async def __call__(self, db, ref, *, fresh=False):
        erp = ErpClient.from_settings()
        try:
            doc = await _stock_document(erp, _own_name(ref))
        finally:
            await erp.close()
        return _values(doc) if doc else None


def _own_name(ref):
    return str(ref or "").strip().removeprefix("Stock Entry:").strip()


def normalize_stock_rows(value):
    """只列要改的行，每行写原单行号 ``row`` 和要改的栏；可以是清单或它的 JSON 文本。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, list) or not value or not all(
            isinstance(row, dict) and isinstance(row.get("row"), str) and row["row"].strip() for row in value):
        raise BusinessEditError("明细要写成清单：每行原单行号 row 和要改的栏")
    return [{**row, "row": row["row"].strip()} for row in value]


async def _edit(db, ref, patch=None, *, reason, actor, plan_only=False):
    """改（或不带补丁＝作废）一张库存凭证；``plan_only`` 只看还有没有要办的，用来认重送。"""
    from .policy import material_policy

    erp = ErpClient.from_settings()
    try:
        doc = await _stock_document(erp, _own_name(ref))
        if doc is None:
            raise BusinessEditError("这里找不到这张有效的库存凭证；连应收应付一起记的发货、收货、退货，用 erpnext.document 改或作废")
        ledger = InventoryLedger(erp=erp, settings=material_policy().shadow_settings())
        actions = await _stock_plan(ledger, doc, patch, reason=reason, actor=actor)
        if plan_only:
            return not actions
        if actions:
            await ledger.apply_stock_correction(actions, preview=is_preview_only())
    except LedgerError as exc:
        raise BusinessEditError(str(exc)) from exc
    finally:
        await erp.close()


async def _replayed(db, ref, patch, *, reason, actor):
    try:
        return await _edit(db, ref, patch, reason=reason, actor=actor, plan_only=True)
    except BusinessEditError:
        return False


async def _resolve(db, ref, values):
    """换站前的原单号、原明细行号认到现在的单和行。"""
    name = _own_name(ref)
    if not name:
        return name, values
    erp = ErpClient.from_settings()
    try:
        target = await prior_name_target(erp, _AMENDABLE_TYPES, name)
        name = target[1] if target else name
        if "stock_items" in values and (doc := await _stock_document(erp, name, doctype=target[0] if target else None)):
            rows = [{**row, "row": await prior_line_target(erp, doc["doctype"], doc["name"], row["row"], doc=doc) or row["row"]}
                    for row in normalize_stock_rows(values["stock_items"])]
            values = {**values, "stock_items": rows}
        return name, values
    except LedgerError as exc:
        raise ValueError(str(exc)) from exc
    finally:
        await erp.close()


def stock_dataset():
    return DatasetSpec(
        key="inventory_stock.entry", rows=StockRows(), row_prefix="erp_inventory_stock", ref_rows=True,
        label_zh="库存凭证（ERPNext）", write_permissions=("inventory.write",),
        allowed_fields=frozenset({"posting_date", "remarks", "stock_items"}),
        field_kinds={"posting_date": "date", "remarks": "text", "stock_items": "text"},
        row_field_kinds={"stock_items": {key: "number" if key == "qty" else "text" for key in _ROW_FIELDS}},
        patch_row_fields={"stock_items": "row"},
        field_labels_zh={"posting_date": "过账日期", "stock_items": "明细（数量、批号、仓库）", "remarks": "更正说明"},
        owner_edit=_edit, owner_void=_edit, owner_replay=_replayed,
        resolve_refs=with_amendments(_resolve, _AMENDABLE_TYPES, {"stock_items": ("row", ("bizhub_line_key",))}),
        risk_label="只改说明在原库存凭证保存、在原盘点单补自带评论；数量等过账字段更正仍需核对并修订原凭证。",
        agent_hint="填写 ERPNext 库存凭证号或盘点单号。库存凭证和盘点单都可单独改说明（盘点单写自带评论，不作废原单）。明细按原单行号 row 填数量、批号和仓库。委外请在原生订单或收货单上修订。"
                   "改产出数量时，按业务来源和货品核对有效的 Stock Entry。读整单 items，核实有 t_warehouse 且无 s_warehouse 的产出行 name。"
                   '用 dataset_key="inventory_stock.entry"、row_key="erp_inventory_stock:<Stock Entry 单号>"、'
                   'patch={"stock_items":[{"row":"<产出行 name>","qty":<改后片数>}]}。',
    )
