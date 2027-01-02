"""Read a carrier shipment and its current business documents.

对外只经报表 Shipment Business 读（页面和总管同一个来源），这里不另开白名单方法。
"""

from collections import defaultdict
from functools import lru_cache
import json
import re
from unicodedata import normalize
from urllib.parse import unquote

from bs4 import BeautifulSoup

import frappe

WAYBILL_FIELDS = {
    "Delivery Note": "lr_no", "Purchase Receipt": "lr_no", "Stock Entry": "bizhub_stock_waybill",
    "ToDo": None, "Subcontracting Order": None,
}
PREFIX = "bizhub_logistics_"


def waybills(value):
    # Carrier fields can contain several parcel numbers. Older SF entries include grouped digits.
    text = normalize("NFKC", str(value or "")).upper()
    text = re.sub(r"\bSF[ -]*((?:\d[ -]*){11,12}\d)(?!\d)", lambda m: "SF" + re.sub(r"\D", "", m[1]), text)
    return {number.replace("-", "") for number in re.findall(r"[A-Z0-9]+(?:-[A-Z0-9]+)*", text)}


def shipment_numbers(shipment):
    numbers = waybills(shipment.get("awb_number"))
    if (shipment.get("carrier") or "").lower() == "sf":
        numbers.update(n[2:] for n in tuple(numbers) if re.fullmatch(r"SF[0-9]{12,13}", n))
    return numbers


def linked_shipments(description):
    """Only explicit same-site document links establish a case-to-parcel association."""
    return {unquote(a["href"].removeprefix("/app/shipment/"))
            for a in BeautifulSoup(description or "", "html.parser").find_all("a", href=True)
            if re.fullmatch(r"/app/shipment/[^/?#]+", a["href"])}


def return_task_links(shipments):
    result = defaultdict(set)
    if frappe.has_permission("ToDo", "read"):
        by_number = defaultdict(set)
        for name, shipment in shipments.items():
            for number in shipment_numbers(shipment):
                by_number[number].add(name)
        rows = frappe.get_list("ToDo", filters={"bizhub_todo_key": ["like", "sales-return-case:%"],
                               "status": ["!=", "Cancelled"]}, fields=["name", "description"], limit_page_length=0)
        for row in rows:
            links = linked_shipments(row.description)
            if not links:
                # A carrier may create the shipment after receipt of the original notice.
                for line in BeautifulSoup(row.description or "", "html.parser").stripped_strings:
                    if line.startswith("来件运单号："):
                        for number in waybills(line.removeprefix("来件运单号：")):
                            links.update(by_number[number])
            for name in links & shipments.keys():
                result[name].add(("ToDo", row.name))
    return result


def explicit_links(shipment):
    return {("Delivery Note", row.get("delivery_note")) for row in shipment.get("shipment_delivery_note") or () if row.get("delivery_note")} | {
        (row.get("link_doctype"), row.get("link_name")) for row in shipment.get(PREFIX + "business_links") or ()
        if row.get("link_doctype") in WAYBILL_FIELDS and row.get("link_name")
    }


def reverse_index(numbers):
    index = defaultdict(set)
    for dt, field in WAYBILL_FIELDS.items():
        if not field or not frappe.has_permission(dt, "read"):
            continue
        filters = {field: ["is", "set"], "docstatus": 1}
        for row in frappe.get_list(dt, filters=filters, fields=["name", field], limit_page_length=0):
            for number in waybills(row.get(field)) & numbers:
                index[number].add((dt, row.name))
    # 企业凭证把运单号记在别处（如读单入账写进说明）时，由企业扩展按同号补挂。
    for path in frappe.get_hooks("bizhub_shipment_waybill_documents"):
        for number, dt, name in frappe.get_attr(path)(numbers):
            index[number].add((dt, name))
    return index


def document_refs(shipment, index, tasks):
    refs = explicit_links(shipment) | tasks.get(shipment.get("name"), set())
    for number in shipment_numbers(shipment):
        refs.update(index.get(number, ()))
    return refs


def linked_documents(shipment, index, get_document, tasks, refs=None, cases=None):
    documents = []
    for dt, name in sorted(document_refs(shipment, index, tasks) if refs is None else refs):
        try:
            doc = get_document(dt, name)
        except (frappe.DoesNotExistError, frappe.PermissionError):
            continue
        if dt == "ToDo":
            active = str(doc.get("bizhub_todo_key") or "").startswith("sales-return-case:") and doc.get("status") != "Cancelled"
            if active and doc.get("reference_type") in ("Delivery Note", "Sales Order") and doc.get("reference_name"):
                try:
                    origin = get_document(doc.get("reference_type"), doc.get("reference_name"))
                except (frappe.DoesNotExistError, frappe.PermissionError):
                    origin = None
                doc = frappe._dict(doc if isinstance(doc, dict) else doc.as_dict())
                doc.customer = origin.get("customer") if origin else None
                doc.customer_name = origin.get("customer_name") if origin else None
                if origin and cases is not None:
                    cases[name].append(doc)
        else:
            active = doc.get("docstatus") == 1
        if active:
            documents.append(doc)
    return documents


def batch_documents(refs):
    """一次按单据类型批量读出要认的原单（表头全栏＋货品明细），代替逐张 get_doc。

    为什么：运单报表原来每张运单认到的原单逐张 get_doc（连子表、逐张查权限），四百来张运单一次 4.3 秒
    （12-19 体检 P1-15，12-03“禁全表硬扫”）。表头用 frappe.get_list 读（照样按当前用户权限过滤，没权限的读不到、
    当作没认到，和原来逐张查权限跳过一致），明细只读这些单自己的行。企业扩展认原单要的栏（如来源、说明）都在表头全栏里。"""
    by_type = defaultdict(set)
    for dt, name in refs:
        by_type[dt].add(name)
    loaded = {}
    for dt, names in by_type.items():
        if not frappe.has_permission(dt, "read"):
            continue
        rows = frappe.get_list(dt, filters={"name": ["in", sorted(names)]}, fields=["*"], limit_page_length=len(names))
        items_field = frappe.get_meta(dt).get_field("items")
        children = defaultdict(list)
        if items_field and items_field.options and rows:
            for child in frappe.get_all(items_field.options, fields=["*"], order_by="idx asc",
                                        filters={"parenttype": dt, "parentfield": "items",
                                                 "parent": ["in", [row.name for row in rows]]}):
                children[child.parent].append(child)
        for row in rows:
            row.doctype = dt
            row["items"] = children.get(row.name, [])
            loaded[(dt, row.name)] = row
    return loaded


def voucher_fact(doc, shipment, enterprise_fact):
    dt = doc.get("doctype")
    returned = bool(doc.get("is_return"))
    if dt == "ToDo":
        return 0, "customer_return", "receiving", "Customer", doc.get("customer")
    if dt == "Delivery Note":
        return (0, "customer_return", "receiving", "Customer", doc.get("customer")) if returned else (
            2, "sale", "sending", "Customer", doc.get("customer"))
    fact = enterprise_fact(doc, shipment)
    if fact:
        return fact
    if dt == "Purchase Receipt":
        return 5, "purchase", "sending" if returned else "receiving", "Supplier", doc.get("supplier")
    if dt == "Subcontracting Order" or doc.get("subcontracting_order"):
        return 4, "subcontract", "receiving" if returned else "sending", "Supplier", doc.get("supplier")
    inbound = doc.get("purpose") == "Material Receipt"
    return 6, "stock", "receiving" if inbound else "sending", "Supplier", doc.get("supplier")


def product_summary(docs):
    labels = []
    for doc in docs:
        items = doc.get("items")
        for row in items or ():
            label = row.get("item_name") or row.get("item_code") or row.get("spec")
            if label and label not in labels:
                labels.append(label)
    return "、".join(labels)


def _enterprise_fact(doc, shipment):
    for path in frappe.get_hooks("bizhub_shipment_voucher_fact"):
        fact = frappe.get_attr(path)(doc, shipment)
        if fact:
            return fact
    return None


def project(shipment, docs):
    if docs:
        facts = [voucher_fact(doc, shipment, _enterprise_fact) for doc in docs]
        _, kind, direction, _, _ = min(facts, key=lambda fact: fact[0])
        parties = {doc.get(role.lower() + "_name") or party
                   for doc, (_, _, _, role, party) in zip(docs, facts) if party}
        return dict(business_kind=kind, direction=direction, counterparty_name="、".join(sorted(parties)),
                    product_summary=product_summary(docs))
    detail = json.loads(shipment.get(PREFIX + "detail") or "{}")
    values = {key: detail.get(key) for key in ("business_kind", "direction", "counterparty_name", "product_summary")}
    values["product_summary"] = (values["product_summary"] or (detail.get("return_attribution") or {}).get("product_summary")
                                 or shipment.get("description_of_content"))
    if "non_business_shipment=true" in (shipment.get(PREFIX + "remark") or "").lower().replace(" ", ""):
        values["business_kind"] = "private"
    return values


def _visible_document(dt, name):
    doc = frappe.get_doc(dt, name)
    doc.check_permission("read")
    doc.apply_fieldlevel_read_permissions()
    return doc


def shipment_documents(name: str):
    shipment = _visible_document("Shipment", name)
    docs = linked_documents(shipment, reverse_index(shipment_numbers(shipment)), _visible_document, return_task_links({name: shipment}))
    return [{"doctype": doc.doctype, "name": doc.name,
             "date": doc.get("posting_date") or doc.get("transaction_date") or doc.get("date"),
             "party": doc.get("stock_entry_type") or doc.get("customer_name")
                     or doc.get("supplier_name") or doc.get("customer") or ""} for doc in docs]


def shipment_rows():
    fields = ["name", "awb_number", "carrier", "creation", "docstatus", "description_of_content", "tracking_status_info",
              "shipment_amount", "pickup_from_type", "pickup_supplier", "pickup_customer", PREFIX + "detail",
              PREFIX + "remark", *(PREFIX + field for field in ("sender", "receiver", "order_time", "pickup_time",
                                                                 "signed_time", "latest_event", "manual_received_on"))]
    rows = frappe.get_list("Shipment", fields=fields, filters={PREFIX + "source": ["is", "set"], "docstatus": ["!=", 2]},
                           limit_page_length=0, order_by=PREFIX + "order_time desc, name desc")
    parents = {row.name: row for row in rows}
    if not parents:
        return []
    for child, field, columns in (("Shipment Delivery Note", "shipment_delivery_note", ["delivery_note"]),
                                  ("Dynamic Link", PREFIX + "business_links", ["link_doctype", "link_name"])):
        for link in frappe.get_all(child, filters={"parenttype": "Shipment", "parentfield": field,
                                                   "parent": ["in", list(parents)]}, fields=["parent", *columns]):
            parents[link.parent].setdefault(field, []).append(link)
    index = reverse_index(set().union(*(shipment_numbers(row) for row in rows)))
    tasks = return_task_links(parents)
    refs = {row.name: document_refs(row, index, tasks) for row in rows}
    refs_all = set().union(*refs.values())
    loaded = batch_documents(refs_all)
    single = lru_cache(maxsize=None)(_visible_document)

    def get_document(dt, name):
        doc = loaded.get((dt, name))
        if doc is not None:
            return doc
        if (dt, name) in refs_all:
            # 批量里没读到＝没有这张单或当前用户没权限，和原来逐张读时跳过一样。
            raise frappe.DoesNotExistError
        # 退货案的原发货单、销售订单不在批量里，照旧逐张读（只有挂了退货案的那几张）。
        return single(dt, name)

    # 详情只显示单据和往来方。列表要品名，同案多票也只读一次案卷。
    cases = defaultdict(list)
    documents = [linked_documents(row, index, get_document, tasks, refs[row.name], cases) for row in rows]
    if cases:
        from .return_claims import case_details

        for case in case_details(list(cases), receipts=False):
            for doc in cases[case["name"]]:
                doc["items"] = case["items"]
    for row, docs in zip(rows, documents):
        row.update(project(row, docs))
        for field in (PREFIX + "detail", PREFIX + "remark", PREFIX + "business_links", "shipment_delivery_note",
                      "pickup_from_type", "pickup_customer", "pickup_supplier"):
            row.pop(field, None)
    return rows
