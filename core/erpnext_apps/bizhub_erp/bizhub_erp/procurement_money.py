"""采购应付直写：计划由本模块翻成动作，现有执行器在同一事务执行。"""

from decimal import Decimal, InvalidOperation
from html import escape
from math import isfinite

import frappe
from frappe.utils import flt

from bizhub_erp.attention_keys import OPENING_DEBT_BOOKED, PROCUREMENT_WATCH, todo_key
from bizhub_erp.document_change import cancel_payment
from bizhub_erp.ledger_apply import EXPENSE, _fresh_key, _submit_revision, _sync_todos
from bizhub_erp.master_apply import full_history_site
from bizhub_erp.money_common import (
	_allocations, _company, _note,
	_put_vat_invoice, _request, _run, _set_payment_allocations, _set_vat_allocations, _set_vat_face_lines,
	_source_key, held, other_debts, put_payment,
)

PREFIX = "bizhub:procurement_money"
INVOICE, RECEIPT, PAYMENT, JOURNAL = "Purchase Invoice", "Purchase Receipt", "Payment Entry", "Journal Entry"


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


def _ensure(doctype, name, values):
	return {"op": "ensure", "doctype": doctype, "name": name, "doc": values}


def _leaf(doctype):
	return frappe.db.get_value(doctype, {"is_group": 0}, "name", order_by="name asc")


def _masters(supplier, entity):
	actions = []
	if supplier and not frappe.db.exists("Supplier", supplier):
		# 新供应商放采购设置里的默认供应商组（原生）；供应商组也表示加工方等身份，不按排序落进别的组。
		group = frappe.db.get_single_value("Buying Settings", "supplier_group") or _leaf("Supplier Group")
		actions.append(_ensure("Supplier", supplier, {"supplier_name": supplier, "supplier_group": group}))
	if entity and not frappe.db.exists("Payer Entity", entity):
		actions.append(_ensure("Payer Entity", entity, {"entity_name": entity}))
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


def _same_house(supplier):
	"""两家供应商的名称都包含账上已有的同一个名称或别名，且这个名字至少四个字。"""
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


def owed_before(payment, distinct=()):
	"""写明付的是开账前的欠款，先冲这家没付清的期初单（金额正好的先冲，再从早到晚），剩下的由 ``expense_bill`` 补记；勾了“付款先挂着”的不冲不补。
	没有期初单、今年却有同样多没付清的，停下问付的是哪张：每月固定的房租、加工费常常一样多，自己冲掉今年那张没人看得出（#5342）。``distinct``：答过不是的。"""
	from erpnext.accounts.utils import get_outstanding_invoices

	if held("Supplier", payment["party"]):
		return {"status": "held"}
	left, owed = _unhung(payment), get_outstanding_invoices("Supplier", payment["party"], [payment["paid_to"]])
	other = other_debts(payment, [row.voucher_no for row in owed], [payment["paid_to"]])
	other.update((row["reference_doctype"], row["reference_name"]) for row in payment["references"])
	owed = sorted((row for row in owed if (row.voucher_type, row.voucher_no) not in other), key=lambda row: (flt(row.outstanding_amount, 2) != left, str(row.posting_date), row.voucher_no))
	opening = [row for row in owed if frappe.db.get_value(row.voucher_type, row.voucher_no, "is_opening") == "Yes"]
	names = [row.voucher_no for row in owed if row.voucher_type == INVOICE and flt(row.outstanding_amount, 2) == left]
	if left > 0 and not opening and {*names} - {*distinct}:
		return {"status": "ask", "kind": "alike", "doctype": INVOICE, "names": names, "other": True, "numbered": False, "owner_answers": {
			**{f"付的是今年的 {name}：冲这张": {"field_updates": {"/original": name}, "confirm_as_is": True} for name in names}, "是开账以前欠的：补记上年欠款": {"occurrence_decision": "distinct"}},
			"fact": f"这笔写的是付开账以前欠的钱，可是账上{payment['party']}今年正好有同样多没付清的 {'、'.join(names)}，{left:,.2f} 元。",
			"then": "付的是今年这张，把单号填到“原单号”再入账；是开账以前欠的，点“按原样入账”，补记一笔上年欠款。"}
	for row in opening:
		if (left := _unhung(payment)) > 0:
			payment["references"].append({"reference_doctype": row.voucher_type, "reference_name": row.voucher_no, "allocated_amount": min(left, flt(row.outstanding_amount))})
	return {"status": "new"}


def tell_opening_debt(doc, method=None):
	"""补记了上年欠款，告诉老板一声（所有者 12-31：“直接补记上年欠款，记完告诉老板”，#5342）；以前补记过的不挡，笔数、合计写上，付重了由 TA 一眼看出。"""
	from bizhub_erp.api import active_role_recipients
	from bizhub_erp.attention_board import OWNER_ROLE

	if EXPENSE not in str(doc.get("bizhub_source_key") or "") or not active_role_recipients([OWNER_ROLE], required=False):
		return
	supplier, key = doc.accounts[1].party, todo_key(PROCUREMENT_WATCH, OPENING_DEBT_BOOKED, doc.name)
	before = frappe.get_all(JOURNAL, [["Journal Entry Account", "party_type", "=", "Supplier"], ["Journal Entry Account", "party", "=", supplier], ["company", "=", doc.company],
		["docstatus", "=", 1], ["name", "!=", doc.name], ["bizhub_source_key", "like", f"%{EXPENSE}%"]], pluck="total_debit")
	_sync_todos({"scope": PROCUREMENT_WATCH, "roles": [OWNER_ROLE], "keys": [key], "items": [{"key": key, "reference_doctype": JOURNAL, "reference_name": doc.name, "description":
		escape(f"补记上年欠款：{supplier} {doc.total_debit:,.2f} 元（{doc.user_remark}），凭 {doc.posting_date} 的付款回单{f'（流水号 {doc.cheque_no}）' if doc.cheque_no else ''}。"
			+ (f"这家之前已补记过 {len(before)} 笔、共 {sum(before):,.2f} 元。" if before else "") + "不算今年的费用。不对就作废这张凭证，付款会留作预付。")}]}, execute=True)


def _unhung(payment):
	return flt(payment["paid_amount"] - sum(flt(row.get("allocated_amount")) for row in payment.get("references") or ()), 2)


def _expense_bill(payment, expense, basis=""):
	"""付款时还没有发票的费用：照这笔付款记一张应付，同一家、同一天、同样多。
	付的是开账前的欠款（``opening``）记官方记账凭证，借未分配利润、贷这家应付：做过年末结转，期初单就不许再建、再作废；应付单会算进今年的采购（#5342）。"""
	left, own, number = _unhung(payment), {"payer_entity": payment.get("payer_entity")}, payment.get("reference_no")
	if expense.get("opening"):
		return {"doctype": JOURNAL, "voucher_type": JOURNAL, "company": payment["company"], "posting_date": payment["posting_date"], "user_remark": _text(expense["item_name"]),
			**({"cheque_no": number, "cheque_date": payment["posting_date"]} if number else {}), "accounts": [{**own, "account": expense["account"], "debit_in_account_currency": left},   # 现金没有号，光有日期账本不收
				{**own, "account": payment["paid_to"], "party_type": "Supplier", "party": payment["party"], "credit_in_account_currency": left}]}
	return {"doctype": INVOICE, "supplier": payment["party"], "update_stock": 0, "ignore_pricing_rule": 1, "set_posting_time": 1, **own,
		**{key: payment.get(key) for key in ("company", "posting_date", "bizhub_source_message")},
		"remarks": f"没有别的应付可挂，按付款记的费用；发票挂到这张上{'。' + basis if basis else ''}",
		"items": [{"item_name": _text(expense.get("item_name"))[:140], "qty": 1, "uom": "Nos", "conversion_factor": 1,
			"rate": left, "expense_account": expense["account"]}]}


def spent_on(bill):
	if bill.doctype == JOURNAL:
		return {"account": bill.accounts[0].account, "item_name": bill.user_remark, "opening": True}
	return {"account": bill.items[0].expense_account, "item_name": bill.items[0].item_name}


def expense_bill(payment, expense, content, keep=False):
	"""付的是没有发票的费用，要不要当场记成应付给这笔付款挂；不记的，为什么写进付款备注。``keep``：更正时已经记过的一定重开，理由同 ``redo_expense``。"""
	now, why = (True, "") if keep else _expense_now(payment["party"], payment["company"], payment["paid_to"], payment["posting_date"])
	if now and not expense["account"]:
		frappe.throw("没认出是哪种费用，选好费用科目再入账")
	if why:
		payment.update(custom_remarks=1, remarks="。".join(filter(None, (payment.get("remarks"), why))))
	bill = now and _unhung(payment) > 0 and _expense_bill(payment, expense, payment.get("remarks") or "")
	if not bill:
		return None
	payment["references"].append({"reference_doctype": bill["doctype"], "reference_name": "$expense", "allocated_amount": _unhung(payment)})
	return [{"ref": "expense", "op": "submit", "doctype": bill["doctype"], "doc": {**bill,
		"bizhub_source_key": _source_key({"source_key": payment["bizhub_source_key"] + EXPENSE[:-1]}, "", content)}}]


def redo_expense(old, doc):
	"""付款在原单上改了日期、金额、收款人（网页、值班台）：跟着作废的那张费用照改后的重开，挂接换成新的。
	收款人没换的一定重开：再问一遍“要不要记费用”，这家后来又有了账单，改个日期费用就没了。换了的，按新的这家重新认一遍。"""
	for bill in old.flags.expenses:
		spent, moved = spent_on(bill), doc["party"] != old.party
		doc["references"] = [row for row in doc.get("references") or () if row.get("reference_name") != bill.name]
		seen = owed_before(doc) if moved and spent.get("opening") else {}
		if seen.get("status") == "ask":
			frappe.throw(seen["fact"] + "在这里分不清付的是哪张：作废这笔付款，照新的收款人重记。")
		if _unhung(doc) > 0 and (not moved or seen.get("status") == "new" or not seen and _expense_now(doc["party"], doc["company"], doc["paid_to"], _date(doc["posting_date"]))[0]):
			new = frappe.get_doc({**_expense_bill(doc, spent), "remarks": bill.get("remarks"), "amended_from": bill.name,
				"bizhub_source_key": _fresh_key(bill.doctype, bill.bizhub_source_key)})
			_submit_revision(new)
			doc["references"].append({"reference_doctype": new.doctype, "reference_name": new.name, "allocated_amount": _unhung(doc)})


@frappe.whitelist(methods=["POST"])
def pay_supplier(payload=None):
	request = _request(payload, payment_party="Supplier")
	supplier, request["entity"] = _text(request.get("supplier")), _entity(request.get("entity"))
	return put_payment(request, "Supplier", supplier, _allocations(request.get("allocations"), "purchase_invoice", "应付单", number=_number), _masters(supplier, request["entity"]))


@frappe.whitelist(methods=["POST"])
def set_payment_allocations(payload=None):
	request = _request(payload)
	name = _text(request.get("payment_entry"))
	return _set_payment_allocations(request, _supplier_payment(name), _allocations(request.get("allocations"), "purchase_invoice", "应付单", number=_number), INVOICE, "付款")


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


def take_bill(name):
	"""先记了应付、货后到：把那张应付的费用科目改成“货到票未到”，和自带“先开应付、再从应付收货”一个样子，收货单贷的那笔正好对平。总账由账本自己重过。

	为什么（#5278）：付款和专票都挂在那张应付上，撤掉重开要全跟着搬；另补凭证，退货、作废又要各补一张。锁着这张再看有没有收货单挂着，两张货单抢不到同一张。
	总账当场重过，不等账本的后台：锁了账、科目停用这类，后台做不成只在重过单上记一笔、没人知道，应付上写着新科目、总账还是老的。做不成就整笔退回。"""
	from erpnext.accounts.doctype.repost_accounting_ledger.repost_accounting_ledger import repost

	bill = frappe.get_doc(INVOICE, name, for_update=True)
	if bill.docstatus != 1 or frappe.db.exists("Purchase Receipt Item", {"purchase_invoice": name, "docstatus": 1}):
		frappe.throw(f"应付 {name} 已经有收货单挂着，或者刚被作废，请重新核对是哪一笔")
	company = frappe.db.get_value("Company", bill.company, ["enable_perpetual_inventory", "stock_received_but_not_billed as account"], as_dict=True)
	moving = [row for row in bill.items if row.expense_account != company.account] if company.enable_perpetual_inventory else []
	if not moving:
		return
	for row in moving:
		row.expense_account = company.account
	try:
		bill.save()
		voucher = frappe.get_last_doc("Repost Accounting Ledger Items", {"voucher_no": name})
		repost(voucher.parent, commit=False)
		said = (voucher.reload().traceback or "").strip().rpartition("\n")[2]   # 最后一行“错误类型: 话”
		why = "" if voucher.status == "Reposted" else said.partition(": ")[2] or said or voucher.status
	except frappe.ValidationError as error:
		why = str(error)
	if why:
		frappe.clear_messages()
		frappe.throw(f"应付 {name}（{bill.posting_date}）的费用科目改不成“货到票未到”，这批货挂不上去，整笔没有记。账本说：{frappe.utils.strip_html(why)}")


@frappe.whitelist(methods=["POST"])
def purchase_receipt_candidates(payload=None):
	request = _request(payload)
	supplier, item_code = _text(request.get("supplier")), _text(request.get("item_code"))
	if not supplier or not item_code:
		frappe.throw("查未开票收货行要指定供应方和货品")
	return {"candidates": _receipt_candidates(supplier, item_code, request.get("receipt_match_window"))[:10]}


@frappe.whitelist(methods=["POST"])
def cancel(payload=None):
	request = _request(payload)
	doctype, name = request.get("doctype"), _text(request.get("name"))
	if doctype != PAYMENT:
		frappe.throw("这里只作废供应方付款；采购单从单据上作废")
	if _supplier_payment(name, cancelled=True).docstatus == 2:
		return {"status": "already_done", "docs": {"cancelled": name}, "cancelled": [], "name": name, "summary": f"单据 {name} 已作废"}
	return _run(request, _note(doctype, name, request.get("basis"), "作废") + cancel_payment(name), f"作废 {name}")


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
