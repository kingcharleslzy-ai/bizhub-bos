"""In-transaction stock & delivery hard guards and shared batch helpers."""

from contextvars import ContextVar
from decimal import Decimal
from html import escape
import json
import re

import frappe

from bizhub_erp.ledger_apply import BusinessRuleRejected
from bizhub_erp.native_attention import day, settings_for
from bizhub_erp.production_config import msg, term
from bizhub_erp.stock_batch_rules import batch_label as display_batch_label


def quantity(value):
    return Decimal(str(value or 0))


def keep_opening_warehouse(doc, method=None):
    """期初库存提交时，把货品自带的“默认仓库”填成期初所在的那个仓。只填空的；同一样货分在几个仓的不替人选。

    为什么（#4795 走查）：默认仓没人填，账本就把到货放进公司默认仓，期初货却在另一个仓，发货时两边都说不够，要先调拨。
    填在货品上，收货、发货、订单和账本后台认的是同一个仓。安装包升级时照已有的期初单再走一遍这里。"""
    if doc.purpose != "Opening Stock":
        return
    places = {}
    for row in doc.items:
        places.setdefault(row.item_code, set()).add(row.warehouse)
    held = {row.parent: row for row in frappe.get_all("Item Default", filters={
        "parenttype": "Item", "company": doc.company, "parent": ["in", list(places)]}, fields=["name", "parent", "default_warehouse"])}
    for item, warehouses in places.items():
        row = held.get(item)
        if len(warehouses) != 1 or row and row.default_warehouse:
            continue
        warehouse, = warehouses
        if row:
            frappe.db.set_value("Item Default", row.name, "default_warehouse", warehouse)
        else:
            frappe.get_doc({"doctype": "Item Default", "parent": item, "parenttype": "Item", "parentfield": "item_defaults",
                            "company": doc.company, "default_warehouse": warehouse}).insert(ignore_permissions=True)
        frappe.clear_document_cache("Item", item)


def settle_unit_factor(doc, method=None):
    """单子写的单位和货品自己的不同，又没给折算（或给的是 1）：账本登记过的照着折；查不到的，管库存的停下问。

    为什么（#5087）：账本自带的查法查不到就给 1，库存单不出声，单子自带 1 的也放过，200 千克就记成了 200 吨。
    人工、运费这类不管库存的查不到照纸上记，折算没有后果。实称的（一块 249.7 克）照带的记；
    按块下的销售订单当时不知道多重，先记 1，发货时按实发改。"""
    from erpnext.stock.get_item_details import get_conversion_factor

    for row in doc.items:
        if not row.item_code or not row.uom or quantity(row.conversion_factor) not in (0, 1):
            continue
        try:
            row.conversion_factor = get_conversion_factor(row.item_code, row.uom, throw_if_missing=True)["conversion_factor"]
        except frappe.ValidationError:
            frappe.clear_last_message()
            if doc.doctype != "Sales Order" or row.uom != "块":
                unit = frappe.get_cached_value("Item", row.item_code, "stock_uom")
                frappe.throw(f"第 {row.idx} 行“{row.item_name or row.item_code}”写的是“{row.uom}”，账上按“{unit}”管，不知道 1 {row.uom}等于多少{unit}。"
                             f"请把数量改成按“{unit}”算，或在这件货品的单位表里填上", BusinessRuleRejected)


# 账本自带、底下是英文名的单位，中文该叫什么。Nos、Meter 账本程序里写死了，留着不改，另补“个”“米”。
CHINESE_UNITS = {"Box": "箱", "Set": "套", "Kg": "公斤", "Gram": "克", "Tonne": "吨", "Litre": "升",
                 "Square Meter": "平方米", "Cubic Meter": "立方米"}


def link_metric_units(doc=None, method=None):
    """常用单位用中文名，重量、长度、容积的接上账本自带的换算表（#5087）。

    自带的只认 Box、Kg 这些英文名，写“2 箱”“3 斤”就说没有这个单位。自带有的改名，旧单跟着改，不另建，免得同一种单位两份；
    没有的补上。新公司开张由安装那头叫一次，已经开张的升级时走一遍，是同一段；还没开张的不动。
    中英文两个都有单在用的不替人合并，升级结果里说一声；有一个没人用的，并成中文那个。
    已经是别的单位别名的（“公斤”记在“千克”名下）不建也不改，不然会冒出两个。
    单位要经主档入口带编号建的站（master_apply.numbered_here），这里只接换算。"""
    from erpnext.stock.doctype.item.item import get_uom_conv_factor
    from frappe.model.delete_doc import get_linked_docs

    from bizhub_erp.master_apply import numbered_here

    def add(unit, category=None):
        if not frappe.db.exists("UOM", unit) and not frappe.db.exists("BizHub Alias", {"parenttype": "UOM", "alias": unit}):
            frappe.get_doc({"doctype": "UOM", "uom_name": unit, "category": category}).insert(ignore_permissions=True)

    def used(unit):
        return any(row["reference_doctype"] != "UOM Conversion Factor" for row in get_linked_docs(frappe.get_doc("UOM", unit)))

    opened = doc is None and not numbered_here("UOM") and frappe.db.count("Company")
    if opened:
        for old, new in CHINESE_UNITS.items():
            both = frappe.db.exists("UOM", new)
            if not frappe.db.exists("UOM", old) or not both and frappe.db.exists("BizHub Alias", {"parenttype": "UOM", "alias": new}):
                continue
            if both and used(old) and used(new):
                print(f"升级说明：单位“{new}”和“{old}”是同一种，两个都有单在用，没有合并，都留着")
                continue
            frappe.rename_doc("UOM", old, new, force=1, merge=bool(both), show_alert=False, rebuild_search=False)
        for unit in "个 件 包 桶 袋 瓶 盒 卷 张 条 支 台 双 方".split():
            add(unit)
    for category, base, units in (
            ("Mass", "Kg", {"千克": 1, "公斤": 1, "斤": 2, "两": 20, "吨": 0.001, "克": 1000, "毫克": 1000000}),
            ("Length", "Meter", {"米": 1, "分米": 10, "厘米": 100, "毫米": 1000, "微米": 1000000, "千米": 0.001, "公里": 0.001}),
            ("Volume", "Litre", {"升": 1, "毫升": 1000})):
        base = frappe.db.exists("UOM", base) or frappe.db.exists("UOM", CHINESE_UNITS.get(base))
        if not base:
            continue
        for unit, value in units.items():
            if opened:
                add(unit, category)
            if (doc is None or doc.name == unit) and frappe.db.exists("UOM", unit) and not get_uom_conv_factor(base, unit):
                frappe.get_doc({"doctype": "UOM Conversion Factor", "category": category, "from_uom": base, "to_uom": unit,
                                "value": value}).insert(ignore_permissions=True)


def batches(row):
    if row.get("batch_no"):
        return [row.get("batch_no")]
    if bundle := row.get("serial_and_batch_bundle"):
        return frappe.get_all("Serial and Batch Entry", filters={"parent": bundle, "batch_no": ["is", "set"]},
                              pluck="batch_no", distinct=True)
    return []


def batch_rows(doctype, batch, *, for_update=False):
    """Include both the legacy row field and ERPNext's native batch bundles."""
    bundles = frappe.db.get_values("Serial and Batch Entry", filters={"batch_no": batch},
                                   fieldname="parent", pluck=True, distinct=True, for_update=for_update)
    rows = frappe.db.get_values(doctype, filters={"batch_no": batch}, fieldname=["*"], as_dict=True, for_update=for_update)
    if bundles:
        by_name = {row.name: row for row in rows}
        for row in frappe.db.get_values(doctype, filters={"serial_and_batch_bundle": ["in", bundles]}, fieldname=["*"], as_dict=True, for_update=for_update):
            by_name.setdefault(row.name, row)
        return list(by_name.values())
    return rows


def stock_for_batch(batch, company, entry_types=None, exclude=None, *, for_update=False):
    rows = batch_rows("Stock Entry Detail", batch, for_update=for_update)
    names = sorted({row.parent for row in rows if row.parent != exclude})
    if not names:
        return []
    filters = {"name": ["in", names], "company": company, "docstatus": 1}
    if entry_types:
        filters["stock_entry_type"] = ["in", entry_types]
    documents = {row.name: row for row in frappe.db.get_values("Stock Entry", filters=filters,
                 as_dict=True, for_update=for_update, fieldname=["name", "company", "docstatus", "posting_date", "posting_time", "creation", "stock_entry_type",
                         "purpose", "bizhub_source", "bizhub_source_key",
                         "bizhub_input_stock_entry"])}
    return [(documents[row.parent], row) for row in rows if row.parent in documents]


def _key(doc):
    clock = str(doc.get("posting_time") or "").zfill(8)
    return str(doc.posting_date), clock, str(doc.get("creation") or ""), doc.name


def batch_label(batch):
    return display_batch_label(frappe.db.get_value("Batch", batch, "batch_id") or batch)


def _crystal_identity(value, config):
    label = str(value or "").partition("@")[0]
    match = re.fullmatch(config["crystalIdPattern"], label, re.IGNORECASE)
    if match and match["prefix"].upper() in config["numberedPrefixes"]:
        return match["prefix"].upper(), int(match["batch"]), int(match["number"])
    return None


def _batch_balance(doc, row, batch, *, before=False):
    from erpnext.stock.doctype.batch.batch import get_batch_qty

    return quantity(get_batch_qty(batch, row.t_warehouse, row.item_code, posting_date=doc.posting_date,
                                  posting_time=doc.posting_time, for_stock_levels=True,
                                  ignore_reserved_stock=True, ignore_voucher_nos=[doc.name] if before else None))


def validate_receipt(doc, method=None):
    """批次入库提交时核对：批次编号要有有效前缀或工位号，同一批次不能已在库或在本单重复。"""
    from bizhub_erp.ledger_apply import _is_frozen_migration

    # 仅已封存的历史整库搬迁单跳过防重，日常 Frappe Data Import 照常触发硬防线（所有者 2026-12-10 拍板，#4134）。
    if _is_frozen_migration(doc) or doc.docstatus != 1:
        return
    config = settings_for("inventory")
    if not config:
        if doc.get("purpose") != "Material Receipt":
            return
        seen = set()
        for row in (doc.get("items") or []):
            if not row.get("t_warehouse"):
                continue
            for batch in batches(row):
                label = batch_label(batch)
                if batch in seen:
                    frappe.throw(msg("receipt_duplicate", item=label), BusinessRuleRejected)
                seen.add(batch)
                frappe.db.get_value("Batch", batch, "name", for_update=True)
                has_run = frappe.db.exists("Production Run", {"crystal_batch": batch, "docstatus": ["<", 2]})
                is_prod_receipt = str(doc.get("bizhub_source") or "").startswith(("production_receipt:", "growth_receipt:"))
                if (has_run or is_prod_receipt) and _batch_balance(doc, row, batch, before=True) > 0:
                    frappe.throw(msg("receipt_duplicate", item=label), BusinessRuleRejected)
        return
    if (doc.get("stock_entry_type") not in config["receiptTypes"]
            or day(doc.posting_date) < day(config["from"])):
        return
    numbered = [(row, batch) for row in (doc.get("items") or []) if row.get("t_warehouse")
                and frappe.db.get_value("Item", row.item_code, "item_name") in config["numberedItemNames"]
                for batch in batches(row)]
    seen = set()
    for row, batch in sorted(numbered, key=lambda pair: pair[1]):
        label = batch_label(batch)
        if not _crystal_identity(label, config):
            frappe.throw(msg("stock_id_invalid", label=label), BusinessRuleRejected)
        frappe.db.get_value("Batch", batch, "name", for_update=True)
        if batch in seen or _batch_balance(doc, row, batch, before=True) > 0:
            frappe.throw(msg("stock_duplicate", label=label), BusinessRuleRejected)
        seen.add(batch)


def _item_in_group(item_code, root):
    group = frappe.db.get_value("Item", item_code, "item_group")
    if group == root:
        return True
    if not group:
        return False
    from frappe.utils.nestedset import get_ancestors_of
    return root in get_ancestors_of("Item Group", group)


def _delivery_link_gap(doc, config, in_group=_item_in_group):
    is_return = doc.get("is_return")
    relevant = [row for row in (doc.get("items") or []) if is_return
                and any(in_group(row.item_code, config[group]) for group in ("roughGroup", "sliceGroup"))]
    if relevant and not doc.get("return_against"):
        return "库存退货须关联原发货单。请先核对原发货单和发货行。"
    for row in (doc.get("items") or []):
        if bool(row.get("against_sales_order")) != bool(row.get("so_detail")):
            return f"发货明细 {row.idx} 须同时关联销售订单和原明细行。"
        if row in relevant and not row.get("dn_detail"):
            return f"退货明细 {row.idx} 须关联原发货行。"
    return None


# Only the correction executor can bind the actual in-memory draft to one reviewed original.
# Request fields, document flags, remarks and old receipts never grant submission.
_separate_delivery = ContextVar("separate_delivery", default=None)


def _delivery_source_identity(doc):
    key = re.sub(r"~[1-9]\d*$", "", str(doc.get("bizhub_source_key") or ""))
    identity, _, fingerprint = key.rpartition(":")
    # The inventory writer appends a 16-hex content hash. Keep its complete
    # movement group (including day and customer), or the complete migrated row key.
    if re.fullmatch(r"[0-9a-f]{16}", fingerprint) and (
            identity.startswith("bos:inventory:move:") or re.fullmatch(r"opening:[^:]+:[^:]+", identity)):
        return identity
    return key


def submit_separate_delivery(action):
    proof = action.get("confirmation")
    if action.get("doctype") != "Delivery Note" or not isinstance(proof, dict):
        frappe.throw("缺少原生发货单或独立发货依据", BusinessRuleRejected)
    common = {"original", "original_modified", "draft_modified"}
    evidence = proof.keys() - common
    if (not common <= proof.keys() or evidence not in ({"po_no"}, {"lr_no"})
            or not all(isinstance(v, str) and v.strip() for v in proof.values())
            or not str(action.get("actor") or "").strip() or not str(action.get("reason") or "").strip()):
        frappe.throw("须明确原发货单、两单版本、第二笔独立凭据、确认人及原因", BusinessRuleRejected)
    draft = frappe.get_doc("Delivery Note", action["name"], for_update=True)
    draft.check_permission("submit")
    if draft.company != action.get("company") or draft.is_return or draft.get("amended_from"):
        frappe.throw("须使用本公司的第二笔独立发货草稿", BusinessRuleRejected)
    subject = "独立发货确认 " + json.dumps(proof, sort_keys=True, ensure_ascii=False)
    receipt = {"reference_doctype": "Delivery Note", "reference_name": draft.name,
               "comment_type": "Comment", "subject": subject}
    if draft.docstatus == 1 and frappe.db.get_value(
            "Comment", {**receipt, "owner": frappe.session.user}, "name", for_update=True):
        return False
    if draft.docstatus != 0 or str(draft.modified) != proof["draft_modified"]:
        frappe.throw("第二笔发货草稿已变化，请重新核对", BusinessRuleRejected)
    frappe.db.get_value("Customer", draft.customer, "name", for_update=True)
    original = frappe.get_doc("Delivery Note", proof["original"], for_update=True)
    original.check_permission("read")
    if (original.docstatus != 1 or original.is_return or original.company != draft.company
            or original.customer != draft.customer or original.posting_date != draft.posting_date
            or str(original.modified) != proof["original_modified"]):
        frappe.throw("原发货单已变化，或公司、客户和发货日期对不上", BusinessRuleRejected)
    source = _delivery_source_identity(draft)
    if source and source == _delivery_source_identity(original):
        frappe.throw("两张单据来自同一笔发货", BusinessRuleRejected)
    field = next(iter(evidence))
    before, after = (str(note.get(field) or "").strip() for note in (original, draft))
    if field == "lr_no":
        first, second = (set(re.split(r"[,，;；、\s/]+", value.casefold())) - {""} for value in (before, after))
        different = bool(first and second and first.isdisjoint(second))
    else:
        order_refs = [{row.against_sales_order for row in note.get("items") if row.get("against_sales_order")}
                      for note in (original, draft)]
        different = bool(before and after and before.casefold() != after.casefold()
                         and order_refs[0].isdisjoint(order_refs[1]))
    if not different or after != proof[field]:
        frappe.throw("两张单据没有和确认内容一致的独立订单号或运单号", BusinessRuleRejected)

    matched = set()
    token = _separate_delivery.set((draft, original.name, matched))
    try:
        draft.submit()
    finally:
        _separate_delivery.reset(token)
    if not matched:
        frappe.throw("这张草稿没有命中所选原发货单的重复检查，请核对后走正常提交", BusinessRuleRejected)
    label = "运单号" if field == "lr_no" else "客户订单号"
    message = (f"{action['actor']} 确认与 {original.name} 分别发货。原单{label} {before}，"
               f"本单{label} {after}。原因：{action['reason']}")
    frappe.get_doc({"doctype": "Comment", **receipt, "content": escape(message)}).insert()
    return True


def _check_duplicate_delivery(doc, config):
    # 所有者 2026-08-26 原话：“同一天 同一规格 同一数量 同一客户， 就凭这4条就必须拦截才对”。
    rows = [row for row in (doc.get("items") or []) if not _item_in_group(row.item_code, config["roughGroup"])]
    if not rows:
        return
    # 同客户交单串行，查已提交单据时读当前值，避免两张同时交单都查成没有。
    frappe.db.get_value("Customer", doc.customer, "name", for_update=True)
    delivery = frappe.qb.DocType("Delivery Note")
    item = frappe.qb.DocType("Delivery Note Item")
    excluded = [name for name in (doc.name, doc.get("amended_from")) if name]
    query = (
        frappe.qb.from_(delivery).join(item).on(item.parent == delivery.name)
        .select(delivery.name)
        .where((delivery.customer == doc.customer) & (delivery.posting_date == doc.posting_date)
               & (delivery.docstatus == 1) & (delivery.is_return == 0) & delivery.name.notin(excluded))
    )
    for row in rows:
        by_line = query.where((item.item_code == row.item_code) & (item.qty == quantity(row.qty))).orderby(delivery.name)
        approved = _separate_delivery.get()
        if approved is None or approved[0] is not doc:
            by_line = by_line.limit(1)
        for (name,) in by_line.for_update().run():
            if approved and approved[0] is doc and name == approved[1]:
                approved[2].add(name)
                continue
            frappe.throw(f"同一天同一客户同一规格同一数量已经记在 {name}，像是重复发货。"
                         "如已核实为两笔，请保存第二张发货草稿后走统一更正确认。", BusinessRuleRejected)


def validate_delivery(doc, method=None):
    """发货单提交前核对：发货行要挂销售订单，退货要挂原发货行；同天同客户同规格同数量拦为重复发货。"""
    from bizhub_erp.ledger_apply import _is_frozen_migration

    # 仅已封存的历史整库搬迁单跳过防重，日常 Frappe Data Import 照常触发硬防线（所有者 2026-12-10 拍板，#4134）。
    if _is_frozen_migration(doc):
        return
    config = settings_for("sales")
    if not config or not doc.get("posting_date") or day(doc.posting_date) < day(config["from"]):
        return
    if reason := _delivery_link_gap(doc, config):
        frappe.throw(reason, BusinessRuleRejected)
    if not doc.get("is_return"):
        _check_duplicate_delivery(doc, config)
    for row in (doc.get("items") or []):
        if not doc.get("is_return") and _item_in_group(row.item_code, config["sliceGroup"]):
            name = frappe.db.get_value("Item", row.item_code, "item_name")
            if name in config["knownSliceItemNames"]:
                continue
            positive = frappe.db.exists("Stock Ledger Entry", {
                "item_code": row.item_code, "company": doc.company, "is_cancelled": 0,
                "actual_qty": [">", 0], "voucher_type": ["!=", "Delivery Note"],
                "posting_date": ["<=", doc.posting_date],
            })
            if not positive:
                frappe.throw(f"货品 {name or row.item_code} 没有已登记的规格库存口径，请核对实物和货品。", BusinessRuleRejected)


def _pickup_valid(doc, config):
    pickup = doc.get("pickup_stock_entry")
    if not pickup or not doc.get("batch"):
        return False
    if not frappe.db.exists("Stock Entry", pickup):
        return False
    source = frappe.get_doc("Stock Entry", pickup)
    abbr = frappe.db.get_value("Company", source.company, "abbr")
    suffix = f" - {abbr}" if abbr else ""
    warehouses = {name + suffix for name in config["processingWarehouses"]}
    return source.docstatus == 1 and source.get("stock_entry_type") in config["pickupTypes"] and any(
        row.get("s_warehouse") and row.get("t_warehouse") in warehouses
        and doc.batch in batches(row) for row in (source.get("items") or [])
    )


def _pickup_valid_generic(doc):
    pickup = doc.get("pickup_stock_entry")
    if not pickup or not doc.get("batch"):
        return False
    if not frappe.db.exists("Stock Entry", pickup):
        return False
    source = frappe.get_doc("Stock Entry", pickup)
    return source.docstatus == 1 and any(
        row.get("s_warehouse") and doc.batch in batches(row) for row in (source.get("items") or [])
    )


def validate_processing(doc, method=None):
    """保存加工任务时核对：填了副产出数量必须同时填确认日；填了领料凭证的，批次要和领料单对得上。"""
    from bizhub_erp.ledger_apply import _is_frozen_migration

    if not doc.get("voided") and not _is_frozen_migration(doc):
        if frappe.utils.cint(doc.get("seed_quantity") or 0) > 0 and not doc.get("seed_quantity_confirmed_date"):
            frappe.throw(f"确认{term('seed_quantity_col')}要同时填确认日", BusinessRuleRejected)
    if _is_frozen_migration(doc):
        return
    config = settings_for("inventory")
    if not config:
        if not doc.get("voided") and doc.get("pickup_stock_entry") and not _pickup_valid_generic(doc):
            frappe.throw(f"加工任务的批次 {doc.get('batch') or '未填写'} 与领料凭证 {doc.pickup_stock_entry} 不符。", BusinessRuleRejected)
        return
    if not doc.get("business_date") or day(doc.business_date) < day(config["from"]):
        return
    if (not doc.get("voided") and doc.get("pickup_stock_entry")
            and not _pickup_valid(doc, config)):
        frappe.throw(f"加工任务的批次 {doc.get('batch') or '未填写'} 与领料凭证 {doc.pickup_stock_entry} 不符。", BusinessRuleRejected)


def _crystal_size(batch):
    identity = frappe.db.get_value("Batch", batch, [
        "reference_doctype", "reference_name", "bizhub_crystal_size",
    ], as_dict=True)
    for path in frappe.get_hooks("bizhub_stock_crystal_size"):
        if size := frappe.get_attr(path)(batch, identity):
            return size.run_size
    suffix = term("size_suffix") or ""
    raw = identity.bizhub_crystal_size or "" if identity else None
    return raw.removesuffix(suffix) if raw and suffix else raw
