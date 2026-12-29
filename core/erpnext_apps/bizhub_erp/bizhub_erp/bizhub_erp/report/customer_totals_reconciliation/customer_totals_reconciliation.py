"""客户应收取付款台账，欠税票取有开票约定的销售额与销项税票。"""

import json
from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _

from bizhub_erp.return_claims import customer_cases

OPENING_KEY_PREFIX = "bos:sales_opening:unbilled:"
NOTE = "未开税票金额按期初未开票余额、应开票销售和销项税票的价税合计计算。客户欠款取应收台账。"


def execute(filters=None):
    filters = frappe._dict(filters or {})
    company = filters.get("company") or frappe.defaults.get_user_default("Company") or frappe.defaults.get_global_default("company")
    return columns(), balances(company, filters.get("customer"), filters.get("as_of_date")), NOTE


def columns():
    return [
        {"fieldname": "customer", "label": _("Customer"), "fieldtype": "Link", "options": "Customer", "width": 180},
        {"fieldname": "item_code", "label": _("Item"), "fieldtype": "Link", "options": "Item", "width": 160},
        {"fieldname": "item_name", "label": _("Item Name"), "fieldtype": "Data", "width": 140},
        {"fieldname": "stock_uom", "label": _("UOM"), "fieldtype": "Link", "options": "UOM", "width": 70},
        {"fieldname": "opening_date", "label": "期初日", "fieldtype": "Date", "width": 100},
        {"fieldname": "opening_qty", "label": "期初未开票", "fieldtype": "Float", "precision": 3, "width": 110},
        {"fieldname": "shipped_qty", "label": "出货", "fieldtype": "Float", "precision": 3, "width": 110},
        {"fieldname": "returned_qty", "label": "退回", "fieldtype": "Float", "precision": 3, "width": 100},
        {"fieldname": "invoiced_qty", "label": "已开票", "fieldtype": "Float", "precision": 3, "width": 110},
        {"fieldname": "deducted_qty", "label": "商业扣重", "fieldtype": "Float", "precision": 3, "width": 115},
        {"fieldname": "remaining_qty", "label": "剩余未开票", "fieldtype": "Float", "precision": 3, "width": 120},
        {"fieldname": "rate", "label": "含税单价", "fieldtype": "Float", "precision": 6, "width": 100},
        {"fieldname": "remaining_amount", "label": "剩余未开票金额", "fieldtype": "Currency", "width": 140},
        {"fieldname": "detail_note", "label": "票面明细", "fieldtype": "Data", "width": 180},
        {"fieldname": "receivable", "label": "应收余额", "fieldtype": "Currency", "width": 140},
    ]


def opening_order_lines(company, customer=None, as_of_date=None):
    """读取截至日已生效的期初未开票订单行。"""
    params = {"company": company, "customer": customer, "opening": OPENING_KEY_PREFIX + "%", "as_of_date": as_of_date}
    only = " and so.customer = %(customer)s" if customer else ""
    through = (lambda field: f" and {field} <= %(as_of_date)s") if as_of_date else (lambda field: "")
    return frappe.db.sql(f"""
        select so.customer, soi.item_code, so.transaction_date as date, soi.stock_qty as qty,
               so.status as order_status,
               soi.base_net_amount as amount, so.base_grand_total as grand, so.base_net_total as net,
               soi.idx as line_no, so.name as price_document, soi.name as price_line
        from `tabSales Order` so
        join `tabSales Order Item` soi on soi.parent = so.name and soi.parenttype = 'Sales Order'
        where so.docstatus = 1 and so.company = %(company)s and so.bizhub_source_key like %(opening)s{only}
              {through('so.transaction_date')}
    """, params, as_dict=True)


def physical_case_lines(cases):
    """要退实物的退货案对应的原发货行。12-16 起退货确认即开红字、挂原发货行不动库存，靠它认“实物退回”，
    不再误记“商业扣重”；明说不退实物的退货案（如按比例扣重）照旧是商业扣重。"""
    return {(item.get("original_delivery"), item.get("original_delivery_item"))
            for case in cases if case.get("physical_return_mode") != "not_required"
            for item in case.get("items") or () if item.get("original_delivery")}


def opening_qty(row):
    return float(row["qty"] or 0)


def balances(company, customer=None, as_of_date=None):
    pack = frappe.conf.get("bizhub_profile_pack") or {}
    opening_config = pack.get("salesMonthlyReconciliation") or {}
    book_start = (opening_config.get("unbilled_opening") or {}).get("date") or "1000-01-01"
    params = {"company": company, "start": book_start, "end": as_of_date or "9999-12-31", "customer": customer}
    # 现金核销本身不代表免票，只有企业明确约定现结免票时才抵减客户总额。
    params["cash_offset"] = int((pack.get("finance") or {}).get("cashOffsetsUnbilled") is True)
    customer_filter = " and s.customer = %(customer)s" if customer else ""
    party_filter = " and v.party = %(customer)s" if customer else ""
    sale_scope = f"""s.docstatus=1 and s.company=%(company)s and s.is_opening='No'
        and s.posting_date between %(start)s and %(end)s and not coalesce(s.bizhub_no_vat_invoice,0)
        and not exists (select 1 from `tabSales Invoice` original where original.name=s.return_against
                        and original.bizhub_no_vat_invoice=1){customer_filter}"""
    vat_scope = f"""v.docstatus=1 and v.company=%(company)s and v.direction='销项'
        and coalesce(v.invoice_status,'')!='已作废' and coalesce(v.party,'')!=''
        and v.posting_date between %(start)s and %(end)s{party_filter}"""
    totals = defaultdict(Decimal)
    details = defaultdict(lambda: defaultdict(Decimal))
    opened = defaultdict(Decimal)
    for row in opening_order_lines(company, customer, as_of_date):
        qty = Decimal(str(opening_qty(row)))
        raw_qty = Decimal(str(row.qty or 0))
        amount = (Decimal(str(row.amount)) * Decimal(str(row.grand)) / Decimal(str(row.net))
                  * qty / raw_qty) if row.net and raw_qty else 0
        opened[row.customer] += Decimal(str(amount))
        detail = details[row.customer, row.item_code]
        detail["opening_qty"] += qty
        detail["remaining_amount"] += Decimal(str(amount))
    # 现金收款核销（同一单部分开税票、部分现结时，现结金额不计入待开票）及跨起算日税票分配口径对齐：
    # 1) 企业启用现结免票时，期内应开票销售单上的已提交现金收款核销额不需再开税票；
    # 2) 销项税票的 allocated_before_cutover（起算日前无销售单的老出货）和分给起算日前/期初销售单的分配额，
    #    因对应销售单未纳入 sale_scope，不应从期内应开票销售额里倒扣（无逐单分配的月结税票仍全额抵扣期初与期内销售）。
    #    老货没开票的底数（opened）已经单独加进来，分给期初单的只加回超出它的部分：全加回，票一挂上去，没开票就多出一份底数（12-28，#5178）。
    totals.update(opened)
    for party, amount, opening in frappe.db.sql(f"""
        select s.customer, sum(s.base_grand_total), 0 from `tabSales Invoice` s where {sale_scope} group by s.customer
        union all
        select s.customer, -sum(r.allocated_amount * coalesce(nullif(r.exchange_rate, 0), 1)), 0
        from `tabPayment Entry Reference` r
        join `tabPayment Entry` pe on pe.name = r.parent and r.parenttype = 'Payment Entry' and r.parentfield = 'references'
        join `tabSales Invoice` s on s.name = r.reference_name
        where %(cash_offset)s=1 and r.reference_doctype = 'Sales Invoice' and pe.docstatus = 1 and pe.company = %(company)s
          and pe.payment_type = 'Receive' and pe.posting_date <= %(end)s
          and (lower(trim(coalesce(pe.mode_of_payment, ''))) in ('现金', 'cash')
               or (coalesce(trim(pe.mode_of_payment), '') = '' and pe.paid_to_account_type = 'Cash'))
          and {sale_scope}
        group by s.customer
        union all
        select v.party, -sum(v.grand_total - coalesce(v.allocated_before_cutover, 0)), 0
        from `tabVAT Invoice` v where {vat_scope} group by v.party
        union all
        select v.party, sum(a.allocated_amount), s.is_opening = 'Yes'
        from `tabVAT Invoice` v
        join `tabVAT Invoice Allocation` a on a.parent = v.name and a.parenttype = 'VAT Invoice' and a.parentfield = 'allocations'
        join `tabSales Invoice` s on s.name = a.reference_name
        where {vat_scope} and a.reference_doctype = 'Sales Invoice' and s.docstatus = 1
          and (s.is_opening = 'Yes' or s.posting_date < %(start)s)
        group by v.party, s.is_opening
    """, params):
        totals[party] += max(Decimal(str(amount)) - opened[party], Decimal(0)) if opening else Decimal(str(amount))
    # 票面没有明细，或有一行没认到货品（按个、箱开的票只存印的品名），就逐样减不准：只报总额，不列货。
    # 为什么：漏减那一行，开过票的货会照样列成没开票，和上面按总额算的对不上（12-25 样板公司：未开 0.00，还列着两样）。
    missing = set(frappe.db.sql(f"""
        select distinct v.party from `tabVAT Invoice` v left join `tabVAT Invoice Face Line` f on f.parent=v.name
        where {vat_scope} and coalesce(f.item_code, '') = ''
    """, params, pluck=True))
    items = {}
    # 不动库存、挂原发货行的红字单逐行留原发货行，好按退货案认实物退回还是商业扣重。
    origin = "case when s.is_return=1 and s.update_stock=0 and coalesce(d.is_return,0)=0 then coalesce(nullif(i.{0}, ''), o.{0}) end"
    sales = frappe.db.sql(f"""
        select s.customer,i.item_code,it.item_name,it.stock_uom,sum(i.stock_qty),
               sum(case when s.base_net_total!=0 then i.base_net_amount*s.base_grand_total/s.base_net_total else 0 end),
               s.is_return, coalesce(d.is_return,0) or s.update_stock,
               {origin.format("delivery_note")} as origin_delivery, {origin.format("dn_detail")} as origin_line,
               count(*) as line_count
        from `tabSales Invoice` s join `tabSales Invoice Item` i on i.parent=s.name
        join tabItem it on it.name=i.item_code left join `tabDelivery Note` d on d.name=i.delivery_note
        left join `tabSales Invoice Item` o on o.name=i.sales_invoice_item
        where {sale_scope} group by s.customer,i.item_code,it.item_name,it.stock_uom,s.is_return,
          coalesce(d.is_return,0) or s.update_stock, origin_delivery, origin_line
    """, params)
    credit_customers = sorted({row[0] for row in sales if row[8]})
    cases = customer_cases(company, json.dumps(credit_customers)) if credit_customers else []
    case_lines = physical_case_lines(cases)
    reviewed = {(item.get("original_delivery"), item.get("original_delivery_item"))
                for case in cases for item in case.get("items") or ()}
    # 原生退库和红字可以各自指回同一张原发货单。已直接挂红字的退库不能再匹配第二次。
    returns = defaultdict(list)
    origins = {row[8] for row in sales if row[8] and (row[8], row[9]) not in reviewed}
    if origins:
        for party, delivery, code, line, qty in frappe.db.sql("""
            select d.customer, d.return_against, i.item_code, i.dn_detail, i.stock_qty
            from `tabDelivery Note` d join `tabDelivery Note Item` i on i.parent=d.name
            where d.docstatus=1 and d.is_return=1 and d.company=%(company)s
              and d.return_against in %(origins)s and d.posting_date<=%(end)s and i.stock_qty<0
              and not exists (select 1 from `tabSales Invoice Item` ri join `tabSales Invoice` r on r.name=ri.parent
                              where r.docstatus=1 and r.is_return=1 and r.posting_date<=%(end)s
                              and ri.delivery_note=d.name and ri.item_code=i.item_code
                              and (ri.dn_detail=i.name or coalesce(ri.dn_detail,'')=''))
        """, {**params, "origins": tuple(origins)}):
            returns[party, delivery, code].append((line, qty))
    pending = set()
    for party, code, name, unit, qty, amount, returned, physical, origin_delivery, origin_line, count in sales:
        key = origin_delivery, origin_line
        physical = physical or key in case_lines
        if origin_delivery and key not in reviewed:
            candidates = returns[party, origin_delivery, code]
            matches = [(line, q) for line, q in candidates if not line or not origin_line or line == origin_line]
            if matches:
                # 不按金额猜。只有原行、数量和双方行数都能核实时才归实物退回。
                physical = bool(origin_line and count == len(matches) == 1 and matches[0] == (origin_line, qty))
                if not physical:
                    pending.add(party)
        items[code] = name, unit
        detail = details[party, code]
        field = "shipped_qty" if not returned else ("returned_qty" if physical else "deducted_qty")
        detail[field] += Decimal(str(-qty if returned else qty))
        detail["remaining_amount"] += Decimal(str(amount))
    for party, code, name, unit, qty, amount in frappe.db.sql(f"""
        select v.party,f.item_code,it.item_name,it.stock_uom,sum(f.weight_g),
               sum(coalesce(f.line_net_amount,0)+coalesce(f.line_tax_amount,0))
        from `tabVAT Invoice` v join `tabVAT Invoice Face Line` f on f.parent=v.name
        join tabItem it on it.name=f.item_code where {vat_scope} group by v.party,f.item_code,it.item_name,it.stock_uom
    """, params):
        items[code] = name, unit
        details[party, code]["invoiced_qty"] += Decimal(str(qty))
        details[party, code]["remaining_amount"] -= Decimal(str(amount))
    ar = dict(frappe.db.sql(f"""
        select v.party,sum(v.amount) from `tabPayment Ledger Entry` v where v.delinked=0
          and v.company=%(company)s and v.party_type='Customer' and v.account_type='Receivable'
          and v.posting_date<=%(end)s{party_filter} group by v.party
    """, params))
    by_customer = defaultdict(list)
    for (party, code), d in sorted(details.items()):
        if party in missing:
            continue
        name, unit = items.get(code) or frappe.db.get_value("Item", code, ["item_name","stock_uom"])
        remaining = d["opening_qty"] + d["shipped_qty"] - d["returned_qty"] - d["deducted_qty"] - d["invoiced_qty"]
        amount = round(d["remaining_amount"], 2)
        if remaining or amount:
            by_customer[party].append({"customer": party, "item_code": code, "item_name": name, "stock_uom": unit,
                                       **d, "remaining_qty": remaining, "remaining_amount": amount, "indent": 1})
    rows = []
    for party in sorted(set(ar) | set(totals) | set(by_customer)):
        note = "有发票没逐样对到货品，这里只算总额" if party in missing and round(totals[party], 2) else ""
        if party in pending:
            note = "；".join(filter(None, (note, "退库与红字无法唯一配对，暂列扣减待核")))
        rows.append({"customer": party, "receivable": ar.get(party, 0), "remaining_amount": round(totals[party], 2),
                     "detail_note": note, "indent": 0})
        rows.extend(by_customer[party])
    return rows
