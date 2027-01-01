"""销售的钱直写口子（T9，总管 11-18 定）：页面、读单、值班台、统一更正写销售的钱都调这里，在 ERPNext 里一次办完。

每个方法收 ``payload``（JSON 文本），都带 ``"preview": true|false``：
- 一句业务话翻成扩展包现成执行器（``ledger_apply.execute``）的一串动作：一次办完、全成或全不成；
  ``preview`` 照常做完再整体回滚；同一来源键已有有效单＝已办过，零写入、返回原单号。
- ``source_key``：咱们的来源身份。读单、值班台由后端给（消息／单据身份）；页面不给，按“页面：经办人＋内容指纹”算，
  同一份内容重交判已办。来源键写成 ``<身份>:<内容摘要>``，和后端 ``identity_of`` 同一认法。
- ``basis``：来源依据（原话、消息号、看原图结论）：销售单、收款单都只写原生 ``remarks``（收款单勾“手写备注”）；依据只留一处（总管 11-18），不写 ``bizhub_basis``；
  改挂、改分配、作废的理由写时间线。``files``：原图附件，写法同 ``ledger_apply``。
- 被拦一律 ``frappe.throw``，只给大白话（不带内部码，页面原样显示）。超额、客户不符、单据状态这类 ERPNext 原生会拦的不重写。
- 返回 ``{"status": "preview"|"applied"|"already_done", "docs": {...}, "summary": "一句大白话"}``。
- 账号：“BizHub 页面写账”（页面）或“BizHub Ledger Writer”（读单、值班台接口）角色；经办人就是调用的 ERPNext 用户。

规矩挂 doc_events（hooks.py），ERPNext 后台原生页面手改也管住：收款查重、增值税发票改分配不超票面。
"""

import frappe
from frappe.utils import flt

from bizhub_erp.document_change import cancel_payment
from bizhub_erp.money_common import (
	_allocations as _money_allocations,
	_company, _note, _put_vat_invoice, _request, _run,
	_set_payment_allocations, _set_vat_allocations, _set_vat_face_lines, _source_key as _money_source_key, put_payment, source_message,
)
from bizhub_erp.native_attention import settings_for


def _source_key(request: dict, kind: str, content: dict) -> str:
	return _money_source_key(request, f"bizhub:sales_money:{kind}", content)


# ---------------------------------------------------------------- 收款

@frappe.whitelist(methods=["POST"])
def receive_payment(payload=None) -> dict:
	"""收款（补收款、读单收款）：一张收款单，冲几张销售单一次交；没冲满的留作预收。
	``{customer, posting_date, amount, mode_of_payment?, reference_no?, entity?, allocations:[{sales_invoice, amount}],
	original?（客户说付的是哪张，见 _named_bills）, auto_allocate?, source_key?, source_message?（群消息号）, rows?（同一次读出的几笔）, payment_entry?（更正哪一笔）, basis?, files?, attachments?, preview}``
	``auto_allocate``：调用方看不出挂哪张（读单）且没给挂接时，建好后按销售单记账日期从早到晚挂满（ERPNext 自带付款对账），
	备注写明；页面“先不挂、留作预收”不带它。"""
	request = _request(payload, payment_party="Customer")
	# 程序账号自动记和人在待办上点了记是同一条路（所有者定：收付款由老板和财务入账，手录和自动读单共用同一负责方），认 _request 的两种写账角色。
	if source_message(request.get("source_message")) and not request.get("source_key"):
		frappe.throw("群消息收款须经读单负责方核对", frappe.PermissionError)
	return put_payment(request, "Customer", str(request.get("customer") or "").strip(), _money_allocations(request.get("allocations"), "sales_invoice", "销售单"))


@frappe.whitelist(methods=["POST"])
def set_payment_allocations(payload=None) -> dict:
	"""整份改挂、撤挂：这笔收款改后的整份挂接，没列的撤下留作预收，``[]`` 全撤。和现状算差，撤销挂接＋付款对账一次办完。
	``{payment_entry, allocations:[{sales_invoice, amount}], basis?, preview}``"""
	request = _request(payload)
	name = str(request.get("payment_entry") or "").strip()
	if not name or frappe.db.get_value("Payment Entry", name, "docstatus") != 1:
		frappe.throw("这笔收款不是有效的收款单 " + name)
	return _set_payment_allocations(request, frappe.get_doc("Payment Entry", name), _money_allocations(request.get("allocations"), "sales_invoice", "销售单"), "Sales Invoice", "收款")


# ---------------------------------------------------------------- 销售单

def _customer_of_lines(lines: list) -> str:
	for line in lines:
		for field, child, parent_type in (("dn_detail", "Delivery Note Item", "Delivery Note"),
				("so_detail", "Sales Order Item", "Sales Order")):
			value = line.get(field)
			if value and not str(value).startswith("$"):
				parent = frappe.db.get_value(child, value, "parent")
				if parent:
					return frappe.db.get_value(parent_type, parent, "customer")
	return ""


def _from_lines(request: dict, head: dict) -> tuple[str, dict]:
	"""从来源行开销售单的那一条动作（开票确认方式由销售单规矩核）：返回（客户, 动作）。"""
	lines = list(request["lines"])
	customer = _customer_of_lines(lines) or str(request.get("customer") or "")
	content = {"lines": lines, "posting_date": head["posting_date"]}
	return customer, {"ref": "invoice", "op": "invoice_from", "lines": lines,
		"doc": dict(head, bizhub_source_key=_source_key(request, "invoice", content)),
		"attachments": request.get("attachments")}


def _sold_from_stock(request: dict, head: dict, customer: str) -> dict:
	"""直接卖货：一张销售单自己减库存（账本自带 ``update_stock``），不另建发货单。账本不会替人管对的几样在这里定死（#5251 实测）：
	手填的价不再套打折规则；单价 0 的写成全额折扣，不然按价目价收钱；分批次的货要选批次，不然账本自己挑一批、成本就错。"""
	frappe.has_permission("Delivery Note", "submit", throw=True)  # 出库照发货单的权：只管账的不能借这里动库存
	if settings_for("sales"):  # 企业参数配了发货核对（重复发货、编号）的，那些核对只认发货单，货只从发货单出（#5251）
		frappe.throw("请先记发货单，再从发货单开销售单")
	if not customer:
		frappe.throw("请选择客户")
	rows = []
	for number, item in enumerate(request["stock_items"], 1):
		code, batch, warehouse = (str(item.get(key) or "").strip() for key in ("item_code", "batch_no", "warehouse"))
		about = frappe.db.get_value("Item", code, ["item_name", "is_stock_item", "is_sales_item", "disabled", "has_batch_no", "has_serial_no"], as_dict=True)
		if not about or not about.is_stock_item or not about.is_sales_item or about.disabled:
			frappe.throw(f"第 {number} 行“{(about or {}).get('item_name') or code}”不是能卖的库存货品")
		qty, rate = flt(item.get("qty")), flt(item.get("rate"))
		if qty <= 0 or rate < 0 or item.get("rate") in (None, ""):
			frappe.throw(f"第 {number} 行“{about.item_name}”数量要大于 0，单价要填，白送的填 0")
		if not warehouse:
			frappe.throw(f"第 {number} 行“{about.item_name}”没选从哪个仓库出")
		if about.has_serial_no:
			frappe.throw(f"“{about.item_name}”一件一个序列号，请先记发货，再从发货单开")
		if about.has_batch_no and not batch:
			frappe.throw(f"第 {number} 行“{about.item_name}”分批次，请选发的是哪一批")
		rows.append({"item_code": code, "qty": qty, "rate": rate, "uom": item.get("uom") or None, "warehouse": warehouse,
			**({"batch_no": batch, "use_serial_batch_fields": 1} if batch else {}), **({} if rate else {"discount_percentage": 100})})
	po_no = str(request.get("po_no") or "").strip()
	content = {"customer": customer, "posting_date": head["posting_date"], "stock_items": rows, "po_no": po_no}
	return {"ref": "invoice", "op": "submit", "doctype": "Sales Invoice", "attachments": request.get("attachments"),
		"doc": dict(head, customer=customer, company=_company(), update_stock=1, ignore_pricing_rule=1, disable_rounded_total=1, po_no=po_no, items=rows,
			bizhub_source_key=_source_key({"source_key": request.get("source_key") or f"bizhub:sales_money:direct:{frappe.generate_hash(length=24)}"}, "", content))}


def _sold_before(request: dict, action: dict) -> dict | None:
	"""这批货记过没有，和发货、收款问全系统同一处（``same_one``），不看是谁记的。同一张表再交一次的，按来源键认，不问。"""
	from bizhub_erp.same_one import same_one

	doc = action["doc"]
	if frappe.db.exists("Sales Invoice", {"bizhub_source_key": doc["bizhub_source_key"], "docstatus": 1}):
		return None
	customer, company, posting = doc["customer"], doc["company"], doc["posting_date"]
	# 同一家的排着记：先结束登录核对时的旧快照再锁，两个人同时点，后一个才看得到前一张（同 ``ledger_apply.page_apply``）。
	frappe.db.rollback()
	frappe.db.get_value("Customer", customer, "name", for_update=True)
	denied = [str(name) for name in request.get("distinct_from") or ()]
	seen = [same_one({"doctype": "Delivery Note", "where": {"company": company, "is_return": 0}, "days": 3, "distinct_from": denied,
		"rows": [{"party": customer, "goods": doc["items"], "day": posting, "order": doc["po_no"]}]})]
	if amount := flt((request.get("cash_payment") or {}).get("amount")):
		taken = {"payment_type": "Receive", "party_type": "Customer", "company": company}
		# 有流水号时仍须比对同号旧款，不能因它已全挂就排除。
		if not request["cash_payment"].get("reference_no"):
			denied += frappe.get_all("Payment Entry", filters={**taken, "party": customer, "docstatus": 1, "paid_amount": amount, "unallocated_amount": 0}, pluck="name")
		seen.append(same_one({"doctype": "Payment Entry", "where": taken, "days": 1, "distinct_from": denied,
			"rows": [{"party": customer, "amount": amount, "day": posting, "number": request["cash_payment"].get("reference_no")}]}))
	request["distinct_from"] = denied
	asked = [one for one in seen if one["status"] == "ask"]
	return {"status": "needs_review", "names": [name for one in asked for name in one["names"]], "summary": "".join(one["fact"] for one in asked)} if asked else None


@frappe.whitelist(methods=["POST"])
def create_sales_invoice(payload=None) -> dict:
	"""开销售单。两种：
	- 从来源行开（已确认的发货或销售订单行）：``{lines:[{dn_detail|so_detail, qty, rate?}], posting_date?, entity?, estimated?,
	  cash_payment?:{mode_of_payment, reference_no?}, source_key, basis, preview}``
	  发货单行走自带“从发货单生成”、订单行走“从订单生成”，货品、单位就是来源行上的库存货品；销售单、现结收款一起成、一起不成。
	- 直接卖货：``{customer, posting_date, stock_items:[{item_code, qty, rate, uom, warehouse, batch_no?}], po_no?, cash_payment?, source_key, distinct_from?, preview}``
	  货和应收只记这一张会出库的销售单（账本自带），见 ``_sold_from_stock``；像是记过的回 ``needs_review``，由人选。
	- 不出货收费项：``{customer, posting_date, items:[{item_code, qty, rate}], entity?, source_key?, basis?, preview}``
	  只收不进库存、能卖的货品；库存货品拦“这是实物出货，请从发货单开”。"""
	request = _request(payload)
	basis = str(request.get("basis") or "").strip()
	posting = str(request.get("posting_date") or frappe.utils.today())[:10]
	head = {"posting_date": posting, "set_posting_time": 1, "payer_entity": str(request.get("entity") or "").strip(),
		"bizhub_estimated": 1 if request.get("estimated") else 0, **({"remarks": basis} if basis else {}),
		**({} if request.get("cash_payment") else {"allocate_advances_automatically": 1, "only_include_allocated_payments": 1})}   # 这张订单收过的定金自带抵上
	if request.get("lines"):
		customer, action = _from_lines(request, head)
	elif request.get("stock_items"):
		customer = str(request.get("customer") or "").strip()
		action = _sold_from_stock(request, head, customer)
		if asked := _sold_before(request, action):
			return asked
	else:
		customer = str(request.get("customer") or "").strip()
		items = list(request.get("items") or [])
		if not customer or not items:
			frappe.throw("补销售单要写客户和收什么钱")
		rows = []
		for item in items:
			code = str(item.get("item_code") or "").strip()
			flags = frappe.db.get_value("Item", code, ["is_stock_item", "is_sales_item", "disabled"], as_dict=True)
			if not flags:
				frappe.throw(f"货品“{code}”在 ERPNext 里没有")
			if flags.is_stock_item:
				frappe.throw(f"“{code}”是库存货品，这是实物出货，请从发货单开（库存跟着扣）")
			if not flags.is_sales_item or flags.disabled:
				frappe.throw(f"“{code}”不是能卖的收费项")
			qty, rate = flt(item.get("qty") or 1), flt(item.get("rate"))
			if qty <= 0 or rate <= 0:
				frappe.throw("数量、单价都要大于 0")
			rows.append({"item_code": code, "qty": qty, "rate": rate, "price_list_rate": rate})
		content = {"customer": customer, "posting_date": posting, "items": rows}
		action = {"ref": "invoice", "op": "submit", "doctype": "Sales Invoice", "attachments": request.get("attachments"),
			"doc": dict(head, customer=customer, company=_company(), update_stock=0, ignore_pricing_rule=1, items=rows,
				bizhub_source_key=_source_key(request, "service", content))}
	actions = [action]
	if cash := request.get("cash_payment"):
		if not customer:
			frappe.throw("现结要认得出客户")
		# 只冲本次开的单。沿用销售单的来源身份和已排除的旧款，重送与随货收款走同一个入口。
		identity = action["doc"]["bizhub_source_key"].rsplit(":", 1)[0]
		actions.append({"ref": "cash", "op": "receive_payment", "payload": {
			"customer": customer, "posting_date": posting, "source_key": f"{identity}:cash", "basis": basis,
			**{key: cash.get(key) for key in ("amount", "mode_of_payment", "reference_no", "entity", "bank_account", "payee_account_no")},
			"allocations": [{"sales_invoice": "$invoice", "amount": cash.get("amount")}],
			"distinct_from": request.get("distinct_from"), "auto_allocate": False}})
	return _run(request, actions, "开一张销售单" + ("，现结同时记收款" if cash else ""), "invoice")


@frappe.whitelist(methods=["POST"])
def cancel(payload=None) -> dict:
	"""作废收款单（少用，多半在后台办）。销售单的改和作废走 ``ledger_apply.page_apply``，和发货单一起动。
	``{doctype: "Payment Entry", name, basis?, preview}``"""
	request = _request(payload)
	doctype, name = request.get("doctype"), str(request.get("name") or "").strip()
	if doctype != "Payment Entry":
		frappe.throw("这里只作废收款单")
	return _run(request, _note(doctype, name, request.get("basis"), "作废") + cancel_payment(name), f"作废 {name}")


# ---------------------------------------------------------------- 增值税发票分配

@frappe.whitelist(methods=["POST"])
def set_vat_allocations(payload=None) -> dict:
	"""一张增值税发票的整份分配（分到哪几张销售单、各多少），直接改分配行（提交后可改，不再作废重提整张票）；
	不超票面、同客户同公司由单据自己核（``VAT Invoice.before_update_after_submit``）。“起算日前已分”是定值，不动。
	``{vat_invoice, allocations:[{sales_invoice, amount}], basis?, preview}``"""
	request = _request(payload)
	return _set_vat_allocations(request, "销项")


@frappe.whitelist(methods=["POST"])
def set_vat_face_lines(payload=None) -> dict:
	"""一张销项增值税发票的整份票面货品行（提交后可改，同分配行，不作废重开）。
	``{vat_invoice, face_lines:[{name, quantity, unit, amount, tax_amount, item_code?}], basis?, preview}``"""
	return _set_vat_face_lines(_request(payload), "销项")


# ---------------------------------------------------------------- 规矩（doc_events）


@frappe.whitelist(methods=["POST"])
def put_vat_invoice(payload=None) -> dict:
	"""按票号归档销项税票票面、明细和原件；``original``（开的是哪几张销售单，见 _vat_rows_by_date）和 ``auto_allocate`` 一起给，只挂那几张。"""
	return _put_vat_invoice(_request(payload), "销项", "bizhub:sales_money")
