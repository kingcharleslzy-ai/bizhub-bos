"""采购应付直写：计划由本模块翻成动作，现有执行器在同一事务执行。"""

from decimal import Decimal, InvalidOperation
from math import isfinite

import frappe
from frappe.utils import flt

from bizhub_erp.api import active_role_recipients
from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import cents
from bizhub_erp.ledger_apply import EXPENSE, PURCHASE_RECEIPT_LINKS, carry_receipt_row, receipt_batch, _active_by_key, _fresh_key, _linked, _purchase_receipts, _submit_revision
from bizhub_erp.master_apply import full_history_site
from bizhub_erp.money_common import (
	_allocations, _company, _identity_of, _note,
	_put_vat_invoice, _request, _run, _set_payment_allocations, _set_vat_allocations, _set_vat_face_lines,
	_source_key, held, put_payment, source_message,
)
from bizhub_erp.native_attention import settings_for
from bizhub_erp.same_one import by_others

PREFIX = "bizhub:procurement_money"
AUTO_BILL = "bizhub:subcontract_bill"   # 委外收货时自动开的应付
INVOICE, ORDER, RECEIPT, PAYMENT, VAT = (
	"Purchase Invoice", "Purchase Order", "Purchase Receipt", "Payment Entry", "VAT Invoice",
)


def _text(value):
	return str(value or "").strip()


def _number(value):
	try:
		number = float(Decimal(str(value)))
	except (InvalidOperation, ValueError, OverflowError):
		frappe.throw("请填写有效的数量、单价或金额")
	if not isfinite(number):
		frappe.throw("请填写有效的数量、单价或金额")
	return number


def _date(value):
	return _text(value)[:10]


def _entity(value):
	return "" if value == "未指明主体" else _text(value)


def _done(ref, name, summary):
	return {"status": "already_done", "docs": {ref: name}, "cancelled": [], "name": name, "summary": summary}


def _source_doc(doctype, identity, *, docstatus=1, **filters):
	# 加锁读（读当前已提交的值）：采购行办理先锁了本账再来查，前一笔刚提交的同来源单要看得见（C210a），
	# 普通读会沿用事务开头的快照。来源键有唯一索引，按前缀查只锁这一个来源的范围。
	names = frappe.db.get_values(doctype, {**filters, "docstatus": docstatus,
		"bizhub_source_key": ["like", f"{identity}:%"]}, ["name", "bizhub_source_key"], as_dict=True, for_update=True)
	for row in names:
		if _identity_of(row.bizhub_source_key) == identity:
			doc = frappe.get_doc(doctype, row.name, for_update=True, check_permission="read")
			if doc.docstatus == docstatus:
				return doc
	return None


def _ensure(doctype, name, values):
	return {"op": "ensure", "doctype": doctype, "name": name, "doc": values}


def _leaf(doctype):
	return frappe.db.get_value(doctype, {"is_group": 0}, "name", order_by="name asc")


def _masters(supplier, entity, *, item="", item_name="", uom="", stock_uom="", preview=False):
	actions = []
	if supplier and not frappe.db.exists("Supplier", supplier):
		# 新供应商放采购设置里的默认供应商组（原生）；供应商组也表示加工方等身份，不按排序落进别的组。
		group = frappe.db.get_single_value("Buying Settings", "supplier_group") or _leaf("Supplier Group")
		actions.append(_ensure("Supplier", supplier, {"supplier_name": supplier, "supplier_group": group}))
	if entity and not frappe.db.exists("Payer Entity", entity):
		actions.append(_ensure("Payer Entity", entity, {"entity_name": entity}))
	if uom and not frappe.db.exists("UOM", uom):
		actions.append(_ensure("UOM", uom, {"uom_name": uom, "must_be_whole_number": 0}))
	if item and not stock_uom:
		actions.append(_ensure("Item", item, {"item_code": item, "item_name": item_name[:140],
			"item_group": _leaf("Item Group"), "stock_uom": uom, "is_stock_item": 0,
			"include_item_in_manufacturing": 0}))
	elif not preview and uom and uom != "Nos" and stock_uom == "Nos" and item.startswith(("BH-M-", "BH-N-")):
		# 照抄留下的占位单位只在正式办理时更换，预览沿用原货品。
		actions.append({"op": "set", "doctype": "Item", "name": item, "values": {"stock_uom": uom}})
	return actions


def _archive_masters(supplier, entity):
	"""发票上第一次打交道的店：按票面全称当场建；编号照主档规矩取，不然整张票存不进去。"""
	actions = _masters(supplier, entity)
	if full_history_site() and actions and actions[0]["doctype"] == "Supplier":
		number = frappe.db.get_value("Customer", {"customer_name": supplier}, "bizhub_party_id")   # 同一家已是客户的沿用它的号
		if not number:
			number = int(frappe.db.get_value("Series", "bizhub_party_id", "current", order_by="name") or 0) + 1
			actions.insert(0, {"op": "master_allocate", "series": "bizhub_party_id", "expect": number,
				"holders": [{"doctype": "Customer"}, {"doctype": "Supplier"}]})
		next(row for row in actions if row.get("doctype") == "Supplier")["doc"]["bizhub_party_id"] = number
	return actions


def _supplier_payment(name, *, cancelled=False):
	if not name or not frappe.db.exists(PAYMENT, name):
		frappe.throw("找不到这笔供应方付款 " + name)
	doc = frappe.get_doc(PAYMENT, name, for_update=True, check_permission="read")
	if doc.payment_type != "Pay" or doc.party_type != "Supplier" or doc.docstatus not in ((1, 2) if cancelled else (1,)):
		frappe.throw("这笔单不是有效的供应方付款 " + name)
	return doc


def _purchase_allocations(rows):
	return _allocations(rows, "purchase_invoice", "应付单", number=_number)


def _references(allocations, *, include_amount=True):
	return [{"reference_doctype": INVOICE, "reference_name": name,
		**({"allocated_amount": amount} if include_amount else {})} for name, amount in sorted(allocations.items())]


def _same_house(supplier):
	"""账上看得出和这家是同一家的别的供应商：一家的名字（别名也算）整个含在另一家里，总公司和分公司就是这么起名的；
	或者账上另有个短名字，两家都含着它（顺丰速运）。三个字以下的不算，太容易撞上不相干的。"""
	names = {}
	for name, said in [*((row.name, row.supplier_name) for row in frappe.get_all("Supplier", fields=["name", "supplier_name"])), *((row.parent, row.alias)
			for row in frappe.get_all("BizHub Alias", {"parenttype": "Supplier", "parentfield": "bizhub_aliases"}, ["parent", "alias"]))]:
		names.setdefault(name, {name}).add(_text(said))
	mine = names.pop(supplier, {supplier})
	shared = {said for every in (mine, *names.values()) for said in every if len(said) > 3 and any(said in one for one in mine)}
	return [name for name, every in names.items() if any(said in one for said in shared for one in every)]


def _expense_now(supplier, company, account, posting):
	"""写明是费用（房租、水电、快递、维修）的付款，要不要当时就记成费用（所有者 12-26，#5047：发票很晚或不来的，利润一直多报）。回 (要不要, 不记时备注里要说的)。
	还有应付可挂的照旧去挂；勾了“这家付款先挂着”的不动；近三个月里有两个月以上另外记过账单的（电费、话费），账单还会来，照旧先挂预付等它冲，
	不然一笔钱记两遍。只看收款这一家：别家名下有没有同一笔，由看过回单的认（所有者 12-27），真是同一家的在供应商档案里合并。"""
	from erpnext.accounts.utils import get_outstanding_invoices

	if held("Supplier", supplier) or get_outstanding_invoices("Supplier", supplier, [account]):
		return False, ""
	bills = frappe.get_all(INVOICE, {"supplier": supplier, "company": company, "docstatus": 1, "is_return": 0,
		"posting_date": [">=", frappe.utils.add_months(posting, -3)]}, ["posting_date", "bizhub_source_key"])
	if len({str(row.posting_date)[:7] for row in bills if EXPENSE not in str(row.bizhub_source_key or "")}) > 1:
		return False, f"{supplier} 每月另有账单，先挂预付等账单来冲，没另记费用"
	return True, ""


def _expense_bill(payment, expense, basis=""):
	"""付款时还没有发票的费用：照这笔付款记一张应付，同一家、同一天、同样多。"""
	return {"doctype": INVOICE, "supplier": payment["party"], "update_stock": 0, "ignore_pricing_rule": 1, "set_posting_time": 1,
		**{key: payment.get(key) for key in ("company", "payer_entity", "posting_date", "bizhub_source_message")},
		"remarks": f"没有别的应付可挂，按付款记的费用；发票挂到这张上{'。' + basis if basis else ''}",
		"items": [{"item_name": _text(expense.get("item_name"))[:140], "qty": 1, "uom": "Nos", "conversion_factor": 1,
			"rate": payment["paid_amount"], "expense_account": expense["account"]}]}


def spent_on(bill):
	return {"account": bill.items[0].expense_account, "item_name": bill.items[0].item_name}


def expense_bill(payment, expense, content, keep=False):
	"""付的是没有发票的费用，要不要当场记成应付给这笔付款挂；不记的，为什么写进付款备注。``keep``：更正时已经记过的一定重开，理由同 ``redo_expense``。
	票先到、同额的只有一张，费用一记就挂上去：不挂，值班台照“没有应付可分”去补应付，费用就记两遍（#5134）。"""
	now, why = (True, "") if keep else _expense_now(payment["party"], payment["company"], payment["paid_to"], payment["posting_date"])
	if why:
		payment.update(custom_remarks=1, remarks="。".join(filter(None, (payment.get("remarks"), why))))
	papers = now and frappe.get_all("VAT Invoice", {"direction": "进项", "party": payment["party"], "docstatus": 1, "invoice_status": ["in", ["正常", ""]], "unallocated_amount": payment["paid_amount"]}, pluck="name", limit=2)
	return now and [{"ref": "expense", "op": "submit", "doctype": INVOICE, "doc": {**_expense_bill(payment, expense, payment.get("remarks") or ""),
		"bizhub_source_key": _source_key({"source_key": payment["bizhub_source_key"] + EXPENSE[:-1]}, "", content)}},
		*({"op": "vat_allocations", "doctype": "VAT Invoice", "name": name, "merge": True, "allocations": [{"reference_doctype": INVOICE,
			"reference_name": "$expense", "allocated_amount": payment["paid_amount"]}]} for name in papers if len(papers) == 1)]


def redo_expense(old, doc):
	"""付款在原单上改了日期、金额、收款人（网页、值班台）：跟着作废的那张费用照改后的重开，挂接换成新的。
	收款人没换的一定重开：再问一遍“要不要记费用”，这家后来又有了账单，改个日期费用就没了。"""
	for bill in old.flags.expenses:
		doc["references"] = [row for row in doc.get("references") or () if row.get("reference_name") != bill.name]
		if doc["party"] == old.party or _expense_now(doc["party"], doc["company"], doc["paid_to"], _date(doc["posting_date"]))[0]:
			new = frappe.get_doc({**_expense_bill(doc, spent_on(bill)), "remarks": bill.remarks, "amended_from": bill.name,
				"bizhub_source_key": _fresh_key(INVOICE, bill.bizhub_source_key)})
			_submit_revision(new)
			doc["references"] += _references({new.name: doc["paid_amount"]})


@frappe.whitelist(methods=["POST"])
def pay_supplier(payload=None):
	request = _request(payload)
	supplier, request["entity"] = _text(request.get("supplier")), _entity(request.get("entity"))
	return put_payment(request, "Supplier", supplier, _purchase_allocations(request.get("allocations")), _masters(supplier, request["entity"]))


@frappe.whitelist(methods=["POST"])
def set_payment_allocations(payload=None):
	request = _request(payload)
	name = _text(request.get("payment_entry"))
	_supplier_payment(name)
	return _set_payment_allocations(request, name, _purchase_allocations(request.get("allocations")), INVOICE, "付款")


def _purchase_doc(request, *, cancelled=False):
	targets = [(doctype, _text(request.get(field))) for doctype, field in
		((INVOICE, "purchase_invoice"), (ORDER, "purchase_order")) if _text(request.get(field))]
	if len(targets) != 1:
		frappe.throw("请填写一张应付单或采购订单")
	doctype, name = targets[0]
	if not frappe.db.exists(doctype, name):
		frappe.throw("找不到这张采购单 " + name)
	doc = frappe.get_doc(doctype, name, for_update=True, check_permission="read")
	if doc.docstatus not in ((1, 2) if cancelled else (1,)):
		frappe.throw("这张采购单还未提交或已经作废 " + name)
	return doc


def _purchase_line(line, request):
	supplier, item = _text(line.get("supplier")), _text(line.get("item_code"))
	qty, amount = _number(line.get("qty")), line.get("amount")
	if not supplier or not item or qty <= 0:
		frappe.throw("采购行要写供应方、货品和大于 0 的数量")
	if "amount" not in line or (amount is not None and _number(amount) < 0):
		frappe.throw("请填写采购金额，金额未定时填空值")
	amount = _number(amount) if amount is not None else None
	doctype = ORDER if amount is None else INVOICE
	stock_uom = frappe.db.get_value("Item", item, "stock_uom")
	if line.get("stock_receipt"):
		receipt = line.get("received") or {}
		if not amount or not receipt.get("warehouse") or not receipt.get("batch_no") or not stock_uom:
			frappe.throw("按采购价入库要有库存货品、正金额、仓库和批号")
		if not frappe.db.get_value("Item", item, "is_stock_item") or stock_uom != line.get("uom"):
			frappe.throw("采购入库要用库存货品的计量单位")
	uom = _text(line.get("uom")) or stock_uom or "Nos"
	entity = _entity(line.get("entity"))
	posting = _date(line.get("posting_date"))
	if not posting:
		frappe.throw("采购行要写业务日期")
	received = line.get("received")
	if doctype == ORDER and received and received.get("date"):
		posting = min(posting, _date(received["date"]))
	rate = _rate(amount, qty) if amount is not None else 0
	row = {"item_code": item, "qty": qty, "uom": uom, "rate": rate, "price_list_rate": rate}
	order_name = _text(line.get("subcontracting_order"))
	if order_name:
		order = frappe.get_doc("Subcontracting Order", order_name, for_update=True, check_permission="read")
		if (amount is None or order.docstatus != 1 or order.company != _company() or order.supplier != supplier
				or _date(order.transaction_date) > posting):
			frappe.throw("委外订单、加工方、应付日期或金额对不上")
		po = frappe.get_doc(ORDER, order.purchase_order, check_permission="read")
		service_rows = {item.purchase_order_item for item in order.items}
		po_detail = line.get("purchase_order_item")
		matches = [detail for detail in po.items if detail.name in service_rows and detail.item_code == item
			and (not po_detail or detail.name == po_detail)]
		if po.docstatus != 1 or not po.is_subcontracted or len(matches) != 1:
			frappe.throw("这张委外订单的加工费采购行不唯一，须核对具体规格")
		uom = matches[0].uom
		row.update(purchase_order=po.name, po_detail=matches[0].name, uom=uom)
	bill_date = _date(line.get("bill_date"))
	doc = {"supplier": supplier, "company": _company(), "payer_entity": entity, "ignore_pricing_rule": 1}
	if doctype == ORDER:
		doc.update(transaction_date=posting, schedule_date=posting)
		row["schedule_date"] = posting
	else:
		doc.update(posting_date=posting, set_posting_time=1, bill_date=bill_date or None, update_stock=0)
		if not line.get("pay_from") and not held("Supplier", supplier):
			# 先付后开单的：开应付单时用 ERPNext 自带“自动分配预付”把这家还没挂的付款按先后挂上。为什么：付款记账时按先后挂满（所有者 11-19），
			# 多出的留作预付；之后没人再挂，单子一直显示没付（12-08 电费），下一单又付一遍（12-28 定金）。点名了拿哪笔付的、勾了“这家付款先挂着”的不挂。
			doc["allocate_advances_automatically"] = 1
	content = {"supplier": supplier, "item_code": item, "qty": qty, "uom": uom, "amount": amount,
		"posting_date": posting, "bill_date": bill_date if doctype == INVOICE else "", "entity": entity}
	if order_name:
		content.update(subcontracting_order=order_name, po_detail=row["po_detail"])
	doc["bizhub_source_key"] = _source_key(line, f"{PREFIX}:line", content)
	row["description"] = line.get("description") or line.get("item_name") or item
	basis = _text(request.get("basis"))
	note = ""
	if amount is not None and line.get("stated_rate") is not None:
		stated_rate = _number(line["stated_rate"])
		stated = qty * stated_rate
		if cents(stated) != cents(amount):
			note = (f"原话数量 {qty} × 原话单价 {stated_rate} ＝ {stated:,.2f}，和原话金额 {amount:,.2f} 对不上。"
				"按原话金额记（金额是原话直接说的总数，单价可能是约数或口误）")
	doc["remarks"] = "；".join(part for part in (note, basis) if part)
	masters = _masters(supplier, entity, item=item, item_name=_text(line.get("item_name")) or item,
		uom=uom, stock_uom=stock_uom, preview=bool(request.get("preview")))
	return doctype, doc, row, masters, note and doc["remarks"]


def _rate(amount, qty):
	"""单价＝金额÷数量（9 位）；乘回去差一分就不记（ERPNext 按数量×单价算金额，不能让应付差钱）。"""
	rate = round(Decimal(str(amount)) / Decimal(str(qty)), 9)
	if cents(float(rate * Decimal(str(qty)))) != cents(amount):
		frappe.throw(f"金额 {flt(amount):,.2f} 按数量 {flt(qty, 9)} 除出的单价乘不回原金额，请改用合适的单位或数量")
	return float(rate)


def _same_line(old, doc, row, *, compare_price=True):
	if str(old.get("bizhub_source_key") or "").split("~", 1)[0] == doc["bizhub_source_key"]:
		return True
	if old.doctype == INVOICE and old.get("is_opening") == "Yes":
		# 照抄期老单（期初、占位单位 Nos 数量 1，起算日前老单不动）：老消息重交只按钱这一面认——供应方、日期、金额一样就是已记过
		return (old.supplier == doc["supplier"] and old.company == doc["company"]
			and doc.get("posting_date") in (_date(old.get("bill_date")), _date(old.posting_date))
			and cents(old.grand_total) == cents(row["qty"] * row["rate"]))
	if len(old.items) != 1:
		return False
	before = old.items[0]
	posting = "transaction_date" if old.doctype == ORDER else "posting_date"
	return (old.supplier == doc["supplier"] and old.company == doc["company"]
		and _entity(old.get("payer_entity")) == doc["payer_entity"]
		and _date(old.get(posting)) == doc[posting]
		and (old.doctype == ORDER or _date(old.bill_date) == _date(doc.get("bill_date")))
		and before.item_code == row["item_code"] and before.uom == row["uom"]
		and all(before.get(field) == row[field] for field in ("purchase_order", "po_detail") if field in row)
		and flt(before.qty, 9) == flt(row["qty"], 9)
		and (not compare_price or (flt(before.rate, 9) == flt(row["rate"], 9)
			and cents(before.amount) == cents(row["qty"] * row["rate"]))))


def _receipt_action(doctype, name, items, doc, received, identity, *, previous_rows=()):
	link = PURCHASE_RECEIPT_LINKS.get(doctype)
	posting = _date(received.get("date"))
	if not posting:
		frappe.throw("到货要写日期")
	rows = []
	for row_name, item in items:
		row = {key: item.get(key) for key in ("item_code", "description", "qty", "uom", "rate", "conversion_factor") if item.get(key) is not None}
		if link:
			field, row_field = link
			row.update({field: name, row_field: row_name})
		if frappe.db.get_value("Item", item.get("item_code"), "is_stock_item"):
			if received.get("warehouse"):
				row["warehouse"] = received["warehouse"]
			batch = received.get("batch_no")
			if not batch and previous_rows and frappe.db.get_value("Item", item.get("item_code"), "has_batch_no"):
				batches = {receipt_batch(prior) for prior in previous_rows
					if prior.item_code == item.get("item_code")}
				if len(batches) > 1 or None in batches:
					frappe.throw("原收货行没有唯一批号，请填写本次收货批号")
				batch = next(iter(batches), None)
			if batch:
				row.update(batch_no=batch, use_serial_batch_fields=1)
			if not flt(row.get("rate")):
				row["allow_zero_valuation_rate"] = 1
		rows.append(row)
	content = {"name": name, "received": received} if link else {
		"supplier": doc["supplier"], "company": doc["company"], "received": received,
		"rows": [{field: row[field] for field in ("item_code", "qty", "uom")} for row in rows],
	}
	key = _source_key({"source_key": identity}, f"{PREFIX}:receipt", content)
	return {"op": "submit", "doctype": RECEIPT, "doc": {
		"supplier": doc.get("supplier"), "company": doc.get("company"), "posting_date": posting,
		"set_posting_time": 1, "bizhub_source_key": key, "items": rows}}


def _receipt_only(line, request, ref):
	receipt = line.get("received")
	estimate = _number(line["receipt_only_rate"])
	if line.get("amount") is not None or not receipt or estimate <= 0:
		frappe.throw("只收货要用正的估价并填写到货资料，采购金额须留空")
	# Reuse the stock purchase validation and item fields, with no payable action.
	_, doc, row, masters, _ = _purchase_line(
		{**line, "amount": estimate * _number(line["qty"]), "stock_receipt": True}, request)
	row["rate"] = row["price_list_rate"] = estimate
	identity = _identity_of(doc["bizhub_source_key"])
	action = _receipt_action(None, None, [(None, row)], doc, receipt, identity)
	action.update(ref=ref, attachments=request.get("attachments"))
	action["doc"].update(remarks="；".join(filter(None, (doc["remarks"], _text(line.get("receipt_only_note"))))),
		bizhub_source_message=source_message(request.get("source_message")), ignore_pricing_rule=1)
	key = action["doc"]["bizhub_source_key"]
	current = _source_doc(RECEIPT, identity)
	if current and _text(current.bizhub_source_key).split("~", 1)[0] == key:
		return RECEIPT, current.name, identity, [], False
	if request.get("reissue") is not True and (earlier := _superseded(RECEIPT, key)):
		return RECEIPT, current.name if current else earlier, identity, [], True
	if current or _source_doc(INVOICE, identity) or _source_doc(ORDER, identity):
		frappe.throw("同一来源已记采购或收货，内容不同请先核对原单")
	return RECEIPT, f"${ref}", identity, [*masters, action], False


def _receipt_candidates(supplier, item_code, window):
	receipts = frappe.get_all(RECEIPT, filters={
		"supplier": supplier, "company": _company(), "docstatus": 1, "is_return": 0,
	}, fields=["name", "posting_date"], order_by="posting_date asc, name asc")
	if not receipts:
		return []
	by_name = {receipt.name: receipt for receipt in receipts}
	items = frappe.get_all("Purchase Receipt Item", filters={
		"parent": ["in", list(by_name)], "item_code": item_code, "docstatus": 1, "billed_amt": 0,
	}, fields=["name", "parent", "idx", "qty", "uom", "rate", "purchase_invoice"], order_by="parent asc, idx asc, name asc")
	if not items:
		return []
	billed = set(frappe.get_all("Purchase Invoice Item", filters={
		"pr_detail": ["in", [item.name for item in items]], "docstatus": 1,
	}, pluck="pr_detail"))
	choices = [{
		"purchase_receipt": item.parent, "purchase_receipt_item": item.name, "idx": item.idx,
		"qty": item.qty, "uom": item.uom, "estimated_rate": item.rate,
		"posting_date": _date(by_name[item.parent].posting_date),
	} for item in items if not item.purchase_invoice and item.name not in billed]
	if window:
		choices.sort(key=lambda choice: not window[0] <= choice["posting_date"] <= window[1])
	return choices


def one_receipt(doc, method=None):
	"""货先到、收货单还没开完票，采购单再勾“更新库存”就是同一批货进两次库（12-01 收货、12-04 补票，多记了一批）。
	按行只看数量：收的减退的、再减开过票的还有剩就停。金额和整单的已开比例都靠不住：票价比收货时高，没开完就到 100；没定价的是 0 元，和赠品分不出，也停。"""
	from types import SimpleNamespace
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import get_receipt_invoiced_qty, get_returned_qty_of_rows

	items = doc.update_stock and not doc.is_return and doc.get_stock_items()
	if not items or doc.amended_from and frappe.db.get_value(doc.doctype, doc.amended_from, "update_stock"):
		return
	rows = frappe.get_all(RECEIPT, {"supplier": doc.supplier, "company": doc.company, "docstatus": 1, "is_return": 0, "status": ["!=", "Closed"], "items.item_code": ["in", items]},
		["name as receipt", *(f"items.{field}" for field in ("name", "item_name", "qty", "purchase_order_item", "purchase_invoice_item"))], order_by="posting_date, creation")
	back, billed = get_returned_qty_of_rows([row.name for row in rows]), get_receipt_invoiced_qty(SimpleNamespace(items=rows), 0)   # 自带的两个算法只看行，几张收货单一次算完
	if row := next((row for row in rows if flt(row.qty - back.get(row.name, 0) - billed.get(row.name, 0), 9) > 0), None):
		receipt = frappe.utils.get_link_to_form(RECEIPT, row.receipt)
		frappe.throw(f"{row.item_name}已经收过货：采购入库 {receipt} 还没开完票，这里再勾“更新库存”会入两次库。<br>"
			f"是这批货的票：打开 {receipt}，点“创建 → 采购发票”，改成票上的数量和单价再提交。"
			"单价改不动，先到“采购设置”取消“在整个采购周期中保持相同单价”，勾上“到岸成本(采购入库)以采购发票价为准”。<br>"
			"是另一批货：先新建一张采购入库记这批货，再从它点“创建 → 采购发票”。<br>"
			f"{receipt} 收的是赠品、不会来票：把它“关闭”，再回来提交。", title="这批货可能已经入过库")


@frappe.whitelist(methods=["POST"])
def purchase_receipt_candidates(payload=None):
	request = _request(payload)
	supplier, item_code = _text(request.get("supplier")), _text(request.get("item_code"))
	if not supplier or not item_code:
		frappe.throw("查未开票收货行要指定供应方和货品")
	return {"candidates": _receipt_candidates(supplier, item_code, request.get("receipt_match_window"))[:10]}


def _selected_receipt_line(choice, doc, row):
	# Take current locking reads before planning any actions so a concurrent
	# submit or cancellation sends the whole batch back for review.
	selected = choice["purchase_receipt_item"]
	receipt = frappe.db.get_value(RECEIPT, choice["purchase_receipt"],
		["supplier", "company", "docstatus", "is_return", "status"], as_dict=True, for_update=True)
	if (not receipt or receipt.docstatus != 1 or receipt.is_return or receipt.status == "Closed"
			or receipt.supplier != doc["supplier"] or receipt.company != doc["company"]):
		return None
	item = frappe.db.get_value("Purchase Receipt Item", selected,
		["parent", "docstatus", "item_code", "qty", "uom", "billed_amt", "purchase_invoice"],
		as_dict=True, for_update=True)
	if (not item or item.parent != choice["purchase_receipt"] or item.docstatus != 1
			or item.item_code != row["item_code"] or item.purchase_invoice or flt(item.billed_amt)
			or frappe.db.get_value("Purchase Invoice Item",
				{"pr_detail": selected, "docstatus": 1}, "name", for_update=True)):
		return None
	return item


def _receipt_matches(receipts, received):
	if not received:
		return not receipts
	return bool(receipts) and all(_date(receipt.posting_date) == _date(received.get("date")) and
		all((not received.get("warehouse") or received["warehouse"] == row.warehouse)
			and (not received.get("batch_no") or received["batch_no"] == row.batch_no or (
				row.serial_and_batch_bundle and frappe.db.exists("Serial and Batch Entry",
					{"parent": row.serial_and_batch_bundle, "batch_no": received["batch_no"]})))
			for row in receipt.items if frappe.db.get_value("Item", row.item_code, "is_stock_item")) for receipt in receipts)


def _receipt_cancels(doc, receipts):
	field, _ = PURCHASE_RECEIPT_LINKS[doc.doctype]
	if any(any(row.get(field) != doc.name for row in receipt.items) for receipt in receipts):
		frappe.throw("收货单还挂着其它采购单，请先在 ERPNext 核对并处理收货单")
	return [{"op": "cancel", "doctype": RECEIPT, "name": receipt.name} for receipt in receipts]


def _pricing_action(order, lines, posting, bill_date, basis, ref, *, key=None, named=False):
	values = {"posting_date": posting, "set_posting_time": 1, "bill_date": bill_date or None, "payer_entity": _entity(order.get("payer_entity")),
		"allocate_advances_automatically": int(not (named or held("Supplier", order.supplier)))}
	if basis:
		values["remarks"] = basis
	identity = _identity_of(order.get("bizhub_source_key")) or f"{PREFIX}:order:{order.name}"
	values["bizhub_source_key"] = key or _source_key({"source_key": identity}, f"{PREFIX}:price",
		{"order": order.name, "lines": lines, "posting_date": posting, "bill_date": bill_date})
	return {"ref": ref, "op": "invoice_from", "lines": lines, "doc": values}


def _line_reminders(doctype, target, note):
	if not note:
		return []
	return [{"op": "remind", "doctype": doctype, "name": target, "description": note,
		"key_prefix": "procurement:line_amount_mismatch",
		"user": user, "per_recipient": True} for user in active_role_recipients(["Purchase Manager"])]


def _superseded(doctype, key):
	"""同一来源原样再交：这次交来的内容，这个来源以前交过一模一样的一版（来源键尾是内容摘要，键相同就是内容相同），
	那一版已经作废——被后来的更正、重搬、值班台修订或作废取代了。按 ERPNext 原生修订链（作废的旧版保留原来源键）认，
	不看是谁改的：照抄期、重搬的版本来源键另有摘要或带 ``~n``，更正入口的版本摘要算的是“改了什么”，都对不上这次的键。"""
	return frappe.db.get_value(doctype, {"docstatus": 2, "bizhub_source_key": key}, "name")


def _receipt_superseded(identity, received):
	"""到货这句以前说过、后来被更正或撤掉：这一行（各版应付单／订单）有作废的收货单，日期、仓库、批号和这次一样。"""
	names = {doctype: frappe.get_all(doctype, filters={"bizhub_source_key": ["like", f"{identity}:%"]},
		fields=["name", "bizhub_source_key"]) for doctype in (INVOICE, ORDER)}
	for doctype, rows in names.items():
		field, _row_field = PURCHASE_RECEIPT_LINKS[doctype]
		for row in rows:
			if _identity_of(row.bizhub_source_key) != identity:
				continue
			cancelled = frappe.get_all("Purchase Receipt Item", filters={field: row.name, "docstatus": 2},
				pluck="parent", distinct=True)
			if any(_receipt_matches([frappe.get_doc(RECEIPT, name)], received) for name in sorted(set(cancelled))):
				return True
	return False


def _booked_fees(doc, row):
	"""收货时按好片记过的加工费（#4914），后到的对账单拿来比。认出委外单的，碰到这行的应付整张算，人补记的也算；
	没认出的只比自动记的，不然会记两遍。"""
	mine = {"items.po_detail": row["po_detail"]} if row.get("po_detail") else {}
	if not mine or not settings_for("procurement").get("billOnReceipt", True):
		mine["bizhub_source_key"] = ["like", f"{AUTO_BILL}:%"]
	bills = frappe.get_all(INVOICE, {"docstatus": 1, "company": doc["company"], "supplier": doc["supplier"], **mine}, pluck="name")
	return frappe.get_all("Purchase Invoice Item", {"parent": ["in", bills], "item_code": row["item_code"]}, ["parent as name", "qty", "rate"])


def _by_hand(lines, request, review):
	"""这条消息自己名下有别的口记的应付时（``same_one.by_others``），回（要问的话, {第几行: (记在哪张应付上, 还要做的动作)}）；一起带来看的别的消息不看。
	应付由人记了，原文说到的货照样收，挂在那一行上；那张已经入过库、连着收货单的不再收。"""
	message, hand = source_message(request.get("source_message")), {}
	if not message or not frappe.db.exists(INVOICE, {"bizhub_source_message": message, "docstatus": 1}):
		return None, hand
	own = [next(filter(None, (_source_doc(doctype, line["source_key"]) for doctype in (INVOICE, ORDER, RECEIPT))), None) for line in lines]
	seen = by_others({"doctypes": [INVOICE], "company": _company(), "message": message, "whole": True, "own": [*filter(None, own)],
		"rows": {"": [{**line, "mine": doc and doc.name} for line, doc in zip(lines, own)]},
		"ours": ["bos:", "bizhub:"], "distinct_from": request.get("distinct_from"), "unsure": request.get("unsure")}, lock=True)
	for index, row in ((index, row) for index, row in enumerate(seen.get("lines", {}).get("", ())) if not own[index]):
		doc, received, hand[index] = frappe.get_doc(INVOICE, row.parent), lines[index].get("received"), (row.parent, [])
		if received and not doc.update_stock and not row.pr_detail and not frappe.db.exists("Purchase Receipt Item", {"purchase_invoice_item": row.name, "docstatus": 1}):
			hand[index][1].append(_receipt_action(INVOICE, doc.name, [(row.name, row)], doc, received, lines[index]["source_key"] + "/receipt"))
			if loose := _receipt_candidates(doc.supplier, row.item_code, None):
				review[f"line{index}"] = ("formal_relation_ambiguous", f"{doc.name} 没连收货单，同样的货另有 {loose[0]['purchase_receipt']} 没开票：就是这次到的，点“不入账”；不是，从那张应付生成收货单，再点“不入账”")
	return seen if seen["status"] == "ask" else None, hand


def _without_order(fresh, denied):
	"""登记过的加工费没写哪张委外单（``without_order``），又要新开应付的：不看哪天、多少钱，一律先停下来，一条消息只问一次，逐行列出账上这家同样货、同样数的应付。
	为什么：对账单把记过的加工费又列一遍，消息和日期都对不上，照开就记两遍（拿真账试，两份多开 39 张，#5224）；同样的片数每个月都有，程序认不定，看原文的人定。
	``orders`` 记着问的是哪家：账上一张像的都没有时，答过“照记”也要认得出。"""
	books, said, names, parties = {}, [], [], []
	for index, line in fresh:
		key = (line["supplier"], line["item_code"])
		if key not in books:
			books[key] = frappe.get_all(INVOICE, {"docstatus": 1, "is_return": 0, "company": _company(), "supplier": key[0], "items.item_code": key[1]},
				["name", "posting_date", "items.qty as qty", "items.uom as uom", "items.amount as amount"], order_by="posting_date desc")
		like = min((row for row in books[key] if row.uom == line["uom"] and flt(row.qty) == flt(line["qty"])), key=lambda row: cents(row.amount) != cents(line["amount"] or 0), default=None)
		if like:
			books[key].remove(like)
			names.append(like.name)
		parties.append(key[0])
		said.append(f"{index + 1}. {line.get('description') or line['item_name']} {flt(line['qty']):g} {line['uom']} {flt(line['amount']):,.2f} 元，"
			+ (f"像 {like.name}（{like.posting_date}，{like.amount:,.2f} 元）" if like else "账上没有同样数的"))
	return None if {*names, *parties} <= {*denied} else {
		"status": "ask", "kind": "alike", "doctype": INVOICE, "names": [*dict.fromkeys(names)], "orders": [*dict.fromkeys(parties)], "other": True, "numbered": False,
		"fact": "加工费没写是哪张委外单，先没记。和账上这家已有的应付逐行比：\n" + "\n".join(said) + "\n",
		"then": "看原文和这几张单：是对账单、是已经记过的那几趟，点“不入账”；只漏了几行，说清是哪几行，只补那几行；有委外单的，说清是哪张；都没记过、也没有委外单可挂，点“按原样入账”。"}


def _line_actions(line, request, ref, candidates, claimed, review):
	"""一行采购的动作。最后一项为真＝这行是原样再交的旧话（见 ``_superseded``），零写入，以后来的决定为准。"""
	received = line.get("received")
	if received is not None and (not isinstance(received, dict) or not _date(received.get("date"))):
		frappe.throw("到货要填写日期；撤到货请明确传空")
	if line.get("receipt_only_rate") is not None:
		return _receipt_only(line, request, ref)
	selected = _text(line.get("purchase_receipt_item"))
	if line.get("stock_receipt") and line.get("qty") in (None, ""):
		# 只用明确选中的收货行补克数；下面沿用正式关系核对和加锁读回。
		qty = frappe.db.get_value("Purchase Receipt Item", selected, "qty") if selected else None
		if not qty:
			candidates[ref] = _receipt_candidates(_text(line.get("supplier")), _text(line.get("item_code")),
				line.get("receipt_match_window"))
			review[ref] = ("formal_relation_ambiguous", "请确认这笔发票对应的未开票收货行")
			return INVOICE, f"${ref}", _identity_of(_source_key(line, f"{PREFIX}:line", line)), [], False
		line = {**line, "qty": qty}
	doctype, doc, row, masters, note = _purchase_line(line, request)
	identity = _identity_of(doc["bizhub_source_key"])
	invoice = _source_doc(INVOICE, identity)
	order = _source_doc(ORDER, identity)
	old = (order or invoice) if doctype == ORDER else (invoice or order)
	replay = request.get("reissue") is not True   # 人确认要照这次内容重记的传 reissue，同付款
	if replay and not (old and _same_line(old, doc, row)):
		earlier = _superseded(doctype, doc["bizhub_source_key"])
		if earlier:
			return doctype, old.name if old else earlier, identity, [], True
	if old and old.doctype == INVOICE and doctype == ORDER:
		frappe.throw("这行已有应付单，要撤掉金额请先核对并作废应付单")
	actions, target = [], f"${ref}"
	old_items = (old.get("items") or []) if old else []
	receipt_given = "received" in line
	if selected and (not line.get("stock_receipt") or (old and
			(len(old_items) != 1 or old_items[0].get("pr_detail") != selected
				or not _same_line(old, doc, row, compare_price=False)))):
		review[ref] = ("formal_relation_ambiguous", "所选收货行与这笔采购的原单对不上")
		return doctype, target, identity, [], False
	if any(item.get("pr_detail") for item in old_items):
		if (len(old_items) != 1 or old.supplier != doc["supplier"] or old.company != doc["company"]
				or any(old_items[0].get(field) != row[field] for field in ("item_code", "uom"))
				or Decimal(str(old_items[0].qty)) != Decimal(str(line["qty"]))):
			frappe.throw("这张应付单已从收货单开出，供应方、货品和数量请先核对原收货单")
		row.update(qty=old_items[0].qty, rate=_rate(line["amount"], old_items[0].qty))
		receipt_given = False
	receipts = _purchase_receipts(old.doctype, old.name) if old and receipt_given else []
	receipt_same = _receipt_matches(receipts, received) if receipt_given else True
	receipt_basis = old
	if doctype == INVOICE and order and invoice and any(item.get("purchase_order") == order.name for item in invoice.items):
		receipt_basis = order
		if receipt_given:
			receipts = _purchase_receipts(ORDER, order.name)
			receipt_same = _receipt_matches(receipts, received)
	if replay and receipt_given and not receipt_same and _receipt_superseded(identity, received):
		receipt_same = True   # 到货是旧话：现在的收货单（更正后的）不动
	if old is None and line.get("stock_receipt"):
		choices = _receipt_candidates(doc["supplier"], row["item_code"], line.get("receipt_match_window"))
		candidates[ref] = choices
		if choices or selected:
			choice = next((item for item in choices if item["purchase_receipt_item"] == selected), None)
			item = _selected_receipt_line(choice, doc, row) if choice and selected not in claimed else None
			if not item:
				review[ref] = ("formal_relation_ambiguous", "请确认这笔发票对应的未开票收货行")
				return doctype, target, identity, [], False
			qty = Decimal(str(line["qty"]))
			rate = Decimal(str(line["stated_rate"] if line.get("stated_rate") is not None else row["rate"]))
			if (item.uom != row["uom"] or Decimal(str(item.qty)) != qty
					or cents(qty * rate) != cents(line["amount"])):
				review[ref] = ("numeric_closure_failed", "所选收货行的克数或发票数量、单价、金额对不上")
				return doctype, target, identity, [], False
			claimed.add(selected)
			actions.extend(masters)
			actions.append({"ref": ref, "op": "invoice_from", "doc": doc,
				"lines": [{"pr_detail": selected, "qty": item.qty, "rate": float(rate)}],
				"attachments": request.get("attachments")})
			return doctype, target, identity, actions, False
	if (received and receipts and not received.get("batch_no") and len(old_items) == 1
			and frappe.db.get_value("Item", row["item_code"], "has_batch_no")
			and old_items[0].item_code != row["item_code"]):
		frappe.throw("换了收货货品，请填写本次收货批号")
	if old and old.doctype == ORDER and doctype == INVOICE:
		if (len(old.items) != 1 or old.supplier != doc["supplier"] or old.company != doc["company"]
				or old.items[0].item_code != row["item_code"] or old.items[0].uom != row["uom"]
				or flt(old.items[0].qty, 9) != flt(row["qty"], 9)
				or _entity(old.get("payer_entity")) != doc["payer_entity"]):
			frappe.throw("定价用原采购订单的供应方、货品、数量、单位和主体；请先更正订单")
		actions.append(_pricing_action(old, [{"po_detail": old.items[0].name, "rate": row["rate"]}],
			doc["posting_date"], doc["bill_date"], doc["remarks"], ref, key=doc["bizhub_source_key"], named=bool(line.get("pay_from"))))
		actions[-1]["attachments"] = request.get("attachments")
	elif old and _same_line(old, doc, row):
		target = old.name
	elif not old and doctype == INVOICE and not line.get("without_order") and (booked := _booked_fees(doc, row)):
		# 单价一样、片数等于其中任意几趟加起来的就认作已记；对不上交人核对，都不再开一张
		sums, target = {0.0}, max(booked, key=lambda item: flt(item.qty) == flt(row["qty"])).name
		for item in booked:
			sums |= {flt(some + item.qty, 9) for some in sums if flt(item.rate, 9) == flt(row["rate"], 9)}
		if flt(row["qty"], 9) not in sums:
			review[ref] = ("numeric_closure_failed", f"这家的加工费收货时已经记过 {sum(item.qty for item in booked):g} 片，和这次的 {row['qty']:g} 片或单价对不上，请核对")
	elif row.get("po_detail") and not old:
		actions.extend(masters)
		actions.append({"ref": ref, "op": "invoice_from", "lines": [{
			"po_detail": row["po_detail"], "qty": row["qty"], "rate": row["rate"],
		}], "doc": doc, "attachments": request.get("attachments")})
	elif old:
		if len(old.items) != 1:
			frappe.throw("同一来源的采购单有多行，请按原单行号更正")
		if row.get("po_detail") and old.items[0].get("po_detail") != row["po_detail"]:
			frappe.throw("原应付单与本次选择的委外采购行不同，请先核对原单及付款关联")
		actions.extend(masters)
		if not doc["remarks"]:
			doc.pop("remarks")
		actions.append({"ref": ref, "op": "amend", "doctype": doctype, "name": old.name,
			"items": [{"row": old.items[0].name, **row}], "doc": doc, "replace_receipts": not receipt_same and receipt_basis is old,
			"attachments": request.get("attachments")})
		actions += _note(doctype, target, request.get("basis"), "更正采购")
	else:
		actions.extend(masters)
		actions.append({"ref": ref, "op": "submit", "doctype": doctype, "doc": {**doc, "items": [row]},
			"attachments": request.get("attachments")})
	if receipt_given and not receipt_same:
		if receipt_basis and (target == receipt_basis.name or (receipt_basis.doctype == ORDER and doctype == INVOICE)):
			actions.extend(_received_actions(receipt_basis, received, receipts))
		else:
			if receipt_basis and receipts:
				_receipt_cancels(receipt_basis, receipts)  # 核对是否还挂着其它采购单
			if received:
				actions.append(_receipt_action(doctype, target, [(f"${ref}.items.0", row)], doc, received,
					identity + "/receipt", previous_rows=[item for receipt in receipts for item in receipt.items]))
	if target.startswith("$"):
		actions.extend(_line_reminders(doctype, target, note))
	return doctype, target, identity, actions, False


def _line_links(line, doctype, target, vat_actions):
	if (line.get("pay_from") or line.get("vat")) and doctype != INVOICE:
		frappe.throw("金额未定，请先定价开应付单再挂付款或发票")
	actions = []
	payments = _allocations(line.get("pay_from"), "payment_entry", "付款单", number=_number)
	for payment, amount in payments.items():
		old = _supplier_payment(payment)
		linked = _linked(old).get((INVOICE, target), 0) if not target.startswith("$") else 0
		if cents(linked) == cents(amount):
			continue
		if linked or target.startswith("$"):
			actions.append({"op": "unreconcile", "doctype": PAYMENT, "name": payment,
				"references": _references({target: 0}, include_amount=False)})
		actions.append({"op": "reconcile", "doctype": PAYMENT, "name": payment,
			"allocations": _references({target: amount})})
	for vat, amount in _allocations(line.get("vat"), "vat_invoice", "增值税发票", number=_number).items():
		doc = frappe.get_doc(VAT, vat, for_update=True, check_permission="read")
		if doc.direction != "进项" or doc.docstatus != 1:
			frappe.throw("请填写有效的进项增值税发票 " + vat)
		rows = vat_actions.setdefault(vat, {})
		rows[target] = amount if flt(doc.grand_total) > 0 else -amount
	return actions


def _retire_targets(identities, wanted):
	if not isinstance(identities, list) or any(not isinstance(key, str) or not key.strip() for key in identities):
		frappe.throw("请按来源列出要撤掉的采购行")
	if wanted.intersection(identities):
		frappe.throw("同一采购行不能同时保留和撤掉")
	targets = []
	for doctype in (INVOICE, ORDER, RECEIPT):
		for identity in sorted(set(identities)):
			doc = _source_doc(doctype, identity)
			if doc is not None:
				targets.append(doc)
	return targets


def _earlier_version(kept, targets):
	"""这次交来的行集合是不是这条来源更早的一版（C213，#3760）：留着的行都和账上一样（没有要改的），要撤的行全是在留着的
	行之后才记上的——也就是这次交来的正是后来多出那几行之前的样子。为什么：原消息后来改成多了一行，再交更早那一版时，
	逐行看每行都“没变”，按差集会把后来多的那行撤掉；要按整版比，认出是旧版就整次零写（同 ``_superseded`` 原样再交的旧话
	不盖回后来的决定）。真要按这版删掉后来那行的，由人确认后带 reissue 重交。"""
	if not kept or not targets:
		return False
	latest = max(frappe.db.get_value(doctype, name, "creation") for doctype, name in kept)
	return all(doc.creation > latest for doc in targets)


def _retire_purchase_lines(targets):
	for doc in targets:
		if doc.doctype == INVOICE and any(frappe.db.exists(table, {
			"reference_doctype": INVOICE, "reference_name": doc.name, "docstatus": 1,
		}) for table in ("Payment Entry Reference", "VAT Invoice Allocation")):
			frappe.throw(f"应付单 {doc.name} 还挂着付款或进项发票，请先撤挂，再重交整张采购单")
	receipts = {}
	for doc in targets:
		if doc.doctype in PURCHASE_RECEIPT_LINKS:
			for action in _receipt_cancels(doc, _purchase_receipts(doc.doctype, doc.name)):
				receipts[action["name"]] = action
	return [*receipts.values(), *({"op": "cancel", "doctype": doc.doctype, "name": doc.name} for doc in targets)]


@frappe.whitelist(methods=["POST"])
def put_purchase_lines(payload=None):
	request = _request(payload)
	if version := request.get("electricity_record"):
		# Keep the source row locked through posting so an older in-flight bill cannot amend a newer one.
		modified = frappe.db.get_value("Electricity Record", version["name"], "modified", for_update=True)
		if not modified or str(modified) != version["modified"]:
			return {"status": "superseded", "docs": {}}
	lines = request.get("lines") or []
	retire = request.get("retire", [])
	if not lines and not retire:
		frappe.throw("请填写要记的采购行")
	# 同一本账的采购行办理串行，查同来源现单在拿到锁以后读（C210a，#3760）。为什么：已有现单时后面按单加行锁，
	# 第一次记时还没有单可锁，同一来源两次并发提交（内容不同）都查成“没有”，各开一张有效应付单，钱记两遍。
	# 来源身份在账上没有自己的行，两次提交的供应方也可能读得不一样，所以锁本账公司这一行（同收付款锁账户、交单锁客户的做法）。
	frappe.db.get_value("Company", _company(), "name", for_update=True)
	actions, links, known, vat_actions, seen, superseded = [], [], {}, {}, set(), []
	candidates, claimed, review, kept, fresh = {}, set(), {}, [], []
	asked, hand = _by_hand(lines, request, review)
	if asked:
		return {**asked, "docs": {}}
	for index, line in enumerate(lines):
		ref = f"line{index}"
		doctype, target, identity, planned, stale = (INVOICE, hand[index][0], line["source_key"], hand[index][1], False) if index in hand else (
			_line_actions(line, request, ref, candidates, claimed, review))
		if identity in seen:
			frappe.throw("同一来源的采购行不能列两次")
		seen.add(identity)
		if ref in review:
			continue
		known.update({ref: target} if not target.startswith("$") else {})
		if stale:
			superseded.append(ref)
			continue
		kept.append((doctype if not target.startswith("$") else None, target))
		if line.get("without_order") and any(action.get("ref") == ref and action["op"] == "submit" for action in planned):
			fresh.append((index, line))
		linked = _line_links(line, doctype, target, vat_actions)
		(links if line.get("pay_from") else actions).extend(planned + linked)
	if asked := fresh and _without_order(fresh, request.get("distinct_from") or ()):
		return {**asked, "docs": {}}
	if review:
		risk_code, error = next(iter(review.values()))
		return {"status": "needs_review", "docs": {}, "created": 0, "risk_code": risk_code, "error": error,
			"purchase_receipt_candidates": {ref: candidates.get(ref, []) for ref in review}}
	targets = _retire_targets(retire, seen)
	if (request.get("reissue") is not True and not actions and not links and not vat_actions
			and all(doctype for doctype, _ in kept) and _earlier_version(kept, targets)):
		summary = f"办理 {len(lines)} 行采购"
		return {"status": "already_done", "docs": known, "cancelled": [], "summary": summary,
			"name": known.get("line0"), "superseded": [f"line{index}" for index in range(len(lines))]}
	actions = _retire_purchase_lines(targets) + links + actions   # 点名了付款的先办，不然同一批里没点名的会把那笔先抵走
	if superseded and actions:
		# 同内核：内容不在本来源说过的版本里、又有行已被后来的决定改过，不静默盖回也不丢，交人核对。
		frappe.throw("这条来源有的采购行已被后来的更正取代，有的行内容变了，请人核对后再办")
	actions += [{"op": "vat_allocations", "doctype": VAT, "name": name, "merge": True, "allocations": _references(rows)}
		for name, rows in vat_actions.items()]
	summary = f"办理 {len(lines)} 行采购"
	# 写了收进哪个仓、货品却不是库存货品的：单子照记，库存不会加，得当场说出来（建货品没建成时会这样，单子一样能入账）。
	unstocked = dict.fromkeys(_text(line.get("item_name")) or _text(line.get("item_code")) for line in lines
		if (line.get("received") or {}).get("warehouse") and not frappe.db.get_value("Item", _text(line.get("item_code")), "is_stock_item"))
	if unstocked:
		summary += f"。{'、'.join(unstocked)}没有设成库存货品：这张单只记钱和到货，库存数不会变。要算库存，请先建好库存货品再记这张单"
	result = _run(request, actions, summary) if actions else {"status": "already_done", "docs": {}, "cancelled": [], "summary": summary}
	result["docs"].update(known)
	result["name"] = result["docs"].get("line0")
	if candidates:
		result["purchase_receipt_candidates"] = candidates
	if superseded:
		result["superseded"] = superseded
	return result


@frappe.whitelist(methods=["POST"])
def amend_purchase(payload=None):
	request = _request(payload)
	old = _purchase_doc(request, cancelled=True)
	items = [dict(row) for row in request.get("items") or []]
	seen = set()
	for row in items:
		name = row.get("row")
		if not name or name in seen:
			frappe.throw("请填写不重复的采购原单行号")
		seen.add(name)
		if (row.get("qty") is not None and _number(row["qty"]) <= 0
				or row.get("rate") is not None and _number(row["rate"]) < 0):
			frappe.throw("数量要大于 0，单价不能为负")
	items = [{key: row[key] for key in ("row", "qty", "rate") if key in row} for row in items]
	doc = {}
	if request.get("posting_date"):
		posting = _date(request["posting_date"])
		if old.doctype == ORDER:
			doc["transaction_date"] = posting
		else:
			doc.update(posting_date=posting, set_posting_time=1)
	if old.doctype == INVOICE and "bill_date" in request:
		doc["bill_date"] = _date(request["bill_date"]) or None
	if "remarks" in request:
		doc["remarks"] = _text(request["remarks"])
	have = {row.name: row for row in old.items}
	if seen - set(have):
		frappe.throw("有些行不在这张采购单上")
	identity = _identity_of(old.get("bizhub_source_key")) or f"{PREFIX}:amend:{old.name}"
	doc["bizhub_source_key"] = _source_key({"source_key": identity}, f"{PREFIX}:amend",
		{"from": old.name, "items": items, "doc": doc})
	if old.docstatus == 2:
		done = _active_by_key(old.doctype, doc["bizhub_source_key"])
		if not done:
			frappe.throw("这张采购单已经作废，找不到这次修订 " + old.name)
		return _done("purchase", done, f"采购单 {old.name} 已经改过")
	if all(row.get(key) is None or flt(have[row["row"]].get(key), 9) == flt(row[key], 9)
			for row in items for key in ("qty", "rate")) and all(
			str(old.get(key) or "") == str(value or "") for key, value in doc.items()
			if key not in ("bizhub_source_key", "set_posting_time")):
		return _done("purchase", old.name, f"采购单 {old.name} 已经是这样")
	actions = [{"ref": "purchase", "op": "amend", "doctype": old.doctype, "name": old.name, "items": items, "doc": doc}]
	actions += _note(old.doctype, "$purchase", request.get("basis"), "更正采购", actor=request.get("actor"), old=old,
		header=doc, rows={row["row"]: row for row in items})
	return _run(request, actions, f"修订采购单 {old.name}", "purchase")


@frappe.whitelist(methods=["POST"])
def price_order(payload=None):
	"""给采购订单定价开应付单；``purchase_receipt`` 是从收货单开：货先到、账后记，挂着收货行开就不会把同一批货记两遍。"""
	request = _request(payload)
	if name := _text(request.get("purchase_receipt")):
		order, field, words = frappe.get_doc(RECEIPT, name, for_update=True, check_permission="read"), "pr_detail", "收货单"
		if order.docstatus != 1 or order.is_return:
			frappe.throw("这张收货单还没提交、已经作废或是退货，不能开应付单")
	else:
		order, field, words = _purchase_doc({"purchase_order": request.get("purchase_order")}), "po_detail", "订单"
	posting = _date(request.get("posting_date"))
	have = {row.name: row for row in order.items}
	lines = []
	for item in request.get("items") or []:
		row = have.get(item.get("row"))
		price = item.get("rate") if item.get("rate") is not None else item.get("amount")
		if not row or price is None or _number(price) < 0:
			frappe.throw(f"开应付单要写原{words}行号和有效的单价或金额")
		qty = row.qty if field == "pr_detail" else item.get("qty")   # 订单不写数量就把没开的全开
		rate = flt(_number(price), 9) if item.get("rate") is not None else _rate(_number(price), qty or row.qty)
		lines.append({field: row.name, "rate": rate, **({"qty": qty} if qty is not None else {})})
	if not posting or not lines or len({row[field] for row in lines}) != len(lines):
		frappe.throw(f"开应付单要写日期和不重复的{words}行")
	action = _pricing_action(order, lines, posting, _date(request.get("bill_date")), _text(request.get("basis")), "invoice")
	if field == "pr_detail":
		action["doc"].update(supplier=order.supplier, company=order.company)
	return _run(request, [action], f"从收货单 {order.name} 开应付单" if field == "pr_detail" else f"给订单 {order.name} 定价开应付单", "invoice")


def _received_actions(doc, received, receipts):
	actions = _receipt_cancels(doc, receipts)
	if not received:
		return actions
	identity = _identity_of(doc.get("bizhub_source_key")) or f"{PREFIX}:receipt:{doc.name}"
	if not receipts:
		return [_receipt_action(doc.doctype, doc.name, [(row.name, row) for row in doc.items], doc, received, identity + "/receipt")]
	for receipt in receipts:
		copy = frappe.copy_doc(receipt).as_dict(no_default_fields=True)
		copy.update(amended_from=receipt.name, set_posting_time=1, posting_date=_date(received.get("date")),
			bizhub_source_key=_source_key({"source_key": identity + "/receipt"}, f"{PREFIX}:receipt",
				{"from": receipt.name, "received": received}))
		for before, after in zip(receipt.items, copy["items"]):
			carry_receipt_row(before, after)   # 批号照原行、单价照连着的原单行（定价后收货单价要和订单一致）
			if received.get("warehouse") and frappe.db.get_value("Item", before.item_code, "is_stock_item"):
				after["warehouse"] = received["warehouse"]
			if received.get("batch_no") and frappe.db.get_value("Item", before.item_code, "has_batch_no"):
				after.update(batch_no=received["batch_no"], use_serial_batch_fields=1, serial_and_batch_bundle=None)
		actions.append({"op": "submit", "doctype": RECEIPT, "doc": copy, "copy_receipt_bundles": True})
	return actions


@frappe.whitelist(methods=["POST"])
def set_received(payload=None):
	request = _request(payload)
	doc = _purchase_doc(request)
	if "received" not in request or (request["received"] is not None and not _date(request["received"].get("date"))):
		frappe.throw("请填写到货日期，撤销到货时填空值")
	receipts = _purchase_receipts(doc.doctype, doc.name)
	orders = {row.get("purchase_order") for row in doc.items} if doc.doctype == INVOICE else set()
	if not receipts and any(orders):
		if len(orders) != 1:
			frappe.throw("这张应付单来自多张采购单，请按原采购订单分别改到货")
		doc = _purchase_doc({"purchase_order": orders.pop()})
		receipts = _purchase_receipts(doc.doctype, doc.name)
	if _receipt_matches(receipts, request["received"]):
		return _done("purchase", doc.name, f"采购单 {doc.name} 的到货已经是这样")
	actions = _received_actions(doc, request["received"], receipts)
	actions += _note(doc.doctype, doc.name, request.get("basis"), "更正到货")
	return _run(request, actions, f"更正采购单 {doc.name} 的到货") | {"name": doc.name}


@frappe.whitelist(methods=["POST"])
def cancel(payload=None):
	request = _request(payload)
	doctype, name = request.get("doctype"), _text(request.get("name"))
	if doctype == PAYMENT:
		doc = _supplier_payment(name, cancelled=True)
	elif doctype in PURCHASE_RECEIPT_LINKS:
		doc = _purchase_doc({"purchase_invoice" if doctype == INVOICE else "purchase_order": name}, cancelled=True)
	else:
		frappe.throw("只能作废供应方付款、应付单或采购订单")
	if doc.docstatus == 2:
		return _done("cancelled", name, f"单据 {name} 已作废")
	actions = _receipt_cancels(doc, _purchase_receipts(doctype, name)) if doctype in PURCHASE_RECEIPT_LINKS else []
	if doctype == INVOICE:
		vats = frappe.get_all("VAT Invoice Allocation", filters={"reference_doctype": INVOICE, "reference_name": name,
			"docstatus": 1}, pluck="parent", distinct=True)
		for vat in vats:
			tax_doc = frappe.get_doc(VAT, vat, for_update=True, check_permission="read")
			actions.append({"op": "vat_allocations", "doctype": VAT, "name": vat, "allocations": [
				row.as_dict(no_default_fields=True) for row in tax_doc.allocations
				if row.reference_doctype != INVOICE or row.reference_name != name]})
	actions += _note(doctype, name, request.get("basis"), "作废")
	actions.append({"op": "cancel", "doctype": doctype, "name": name})
	return _run(request, actions, f"作废 {name}")


@frappe.whitelist(methods=["POST"])
def put_vat_invoice(payload=None):
	request = _request(payload)
	return _put_vat_invoice(request, "进项", PREFIX, prepare_party=_archive_masters)


@frappe.whitelist(methods=["POST"])
def set_vat_allocations(payload=None):
	return _set_vat_allocations(_request(payload), "进项")


@frappe.whitelist(methods=["POST"])
def set_vat_face_lines(payload=None):
	return _set_vat_face_lines(_request(payload), "进项")
