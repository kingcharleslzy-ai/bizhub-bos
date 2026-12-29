"""销售的钱直写口子（T9，总管 11-18 定）：页面、读单、值班台、统一更正写销售的钱都调这里，在 ERPNext 里一次办完。

每个方法收 ``payload``（JSON 文本），都带 ``"preview": true|false``：
- 一句业务话翻成扩展包现成执行器（``ledger_apply.execute``）的一串动作：一次办完、全成或全不成；
  ``preview`` 照常做完再整体回滚；同一来源键已有有效单＝已办过，零写入、返回原单号。
- ``source_key``：咱们的来源身份。读单、值班台由后端给（消息／单据身份）；页面不给，按“页面：经办人＋内容指纹”算，
  同一份内容重交判已办。来源键写成 ``<身份>:<内容摘要>``，和后端 ``identity_of`` 同一认法。
- ``basis``：来源依据（原话、消息号、看原图结论）：销售单、收款单都只写原生 ``remarks``（收款单勾“手写备注”）；依据只留一处（总管 11-18），不写 ``bizhub_basis``；
  改单、改挂、改分配、作废的理由写时间线。``files``：原图附件，写法同 ``ledger_apply``。
- 被拦一律 ``frappe.throw``，只给大白话（不带内部码，页面原样显示）。超额、客户不符、单据状态这类 ERPNext 原生会拦的不重写。
- 返回 ``{"status": "preview"|"applied"|"already_done", "docs": {...}, "summary": "一句大白话"}``。
- 账号：“BizHub 页面写账”（页面）或“BizHub Ledger Writer”（读单、值班台接口）角色；经办人就是调用的 ERPNext 用户。

规矩挂 doc_events（hooks.py），ERPNext 后台原生页面手改也管住：收款查重、增值税发票改分配不超票面。
"""

import frappe
from frappe.utils import flt

from bizhub_erp.ledger_apply import invoice_delivery_rates
from bizhub_erp.money_common import (
	_allocations as _money_allocations,
	_company, _digest, _note, _put_vat_invoice, _request, _run,
	_set_payment_allocations, _set_vat_allocations, _set_vat_face_lines, _source_key as _money_source_key, payment_doc, put_payment, source_message,
)


def _source_key(request: dict, kind: str, content: dict) -> str:
	return _money_source_key(request, f"bizhub:sales_money:{kind}", content)


def _allocations(rows) -> dict:
	return _money_allocations(rows, "sales_invoice", "销售单")


# ---------------------------------------------------------------- 收款

@frappe.whitelist(methods=["POST"])
def receive_payment(payload=None) -> dict:
	"""收款（补收款、读单收款）：一张收款单，冲几张销售单一次交；没冲满的留作预收。
	``{customer, posting_date, amount, mode_of_payment?, reference_no?, entity?, allocations:[{sales_invoice, amount}],
	original?（客户说付的是哪张，见 _named_bills）, auto_allocate?, source_key?, source_message?（群消息号）, rows?（同一次读出的几笔）, payment_entry?（更正哪一笔）, basis?, files?, attachments?, preview}``
	``auto_allocate``：调用方看不出挂哪张（读单）且没给挂接时，建好后按销售单记账日期从早到晚挂满（ERPNext 自带付款对账），
	备注写明；页面“先不挂、留作预收”不带它。"""
	request = _request(payload)
	# 程序账号自动记和人在待办上点了记是同一条路（所有者定：收付款由老板和财务入账，手录和自动读单共用同一负责方），认 _request 的两种写账角色。
	if source_message(request.get("source_message")) and not request.get("source_key"):
		frappe.throw("群消息收款须经读单负责方核对", frappe.PermissionError)
	return put_payment(request, "Customer", str(request.get("customer") or "").strip(), _allocations(request.get("allocations")))


@frappe.whitelist(methods=["POST"])
def set_payment_allocations(payload=None) -> dict:
	"""整份改挂、撤挂：这笔收款改后的整份挂接，没列的撤下留作预收，``[]`` 全撤。和现状算差，撤销挂接＋付款对账一次办完。
	``{payment_entry, allocations:[{sales_invoice, amount}], basis?, preview}``"""
	request = _request(payload)
	name = str(request.get("payment_entry") or "").strip()
	if not name or frappe.db.get_value("Payment Entry", name, "docstatus") != 1:
		frappe.throw("这笔收款不是有效的收款单 " + name)
	wanted = _allocations(request.get("allocations"))
	return _set_payment_allocations(request, name, wanted, "Sales Invoice", "收款")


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


@frappe.whitelist(methods=["POST"])
def create_sales_invoice(payload=None) -> dict:
	"""开销售单。两种：
	- 从来源行开（已确认的发货或销售订单行）：``{lines:[{dn_detail|so_detail, qty, rate?}], posting_date?, entity?, estimated?,
	  before?:[ledger_apply 动作…], cash_payment?:{mode_of_payment, reference_no?}, source_key, basis, preview}``
	  发货单行走自带“从发货单生成”、订单行走“从订单生成”，货品、单位就是来源行上的库存货品；``before`` 里放同一请求要先建的
	  发货单（T2），来源行写 ``"$dn1.items.0"``：发货单、销售单、现结收款一起成、一起不成。
	- 不出货收费项：``{customer, posting_date, items:[{item_code, qty, rate}], entity?, source_key?, basis?, preview}``
	  只收不进库存、能卖的货品；库存货品拦“这是实物出货，请从发货单开”。"""
	request = _request(payload)
	basis = str(request.get("basis") or "").strip()
	posting = str(request.get("posting_date") or frappe.utils.today())[:10]
	head = {"posting_date": posting, "set_posting_time": 1, "payer_entity": str(request.get("entity") or "").strip(),
		"bizhub_estimated": 1 if request.get("estimated") else 0, **({"remarks": basis} if basis else {})}
	before = list(request.get("before") or [])
	if request.get("lines"):
		customer, action = _from_lines(request, head)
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
	actions = before + [action]
	if request.get("cash_payment"):
		cash = dict(request["cash_payment"])
		if not customer:
			frappe.throw("现结要认得出客户")
		actions.append(_cash_action(cash, customer, posting, basis, action))
	return _run(request, actions, "开一张销售单" + ("，现结同时记收款" if request.get("cash_payment") else ""), "invoice")


def _cash_action(cash: dict, customer: str, posting: str, basis: str, invoice_action: dict) -> dict:
	"""现结：同一请求再建一张收款，金额等于这张销售单，挂上它（金额在请求里给，和销售单合计不符 ERPNext 原生拦超额）。"""
	amount = flt(cash.get("amount"))
	if amount <= 0:
		frappe.throw("现结要写收了多少")
	identity = invoice_action["doc"]["bizhub_source_key"].rsplit(":", 1)[0]
	said = {key: str(cash.get(key) or "").strip() for key in ("mode_of_payment", "reference_no", "entity")}
	key = _source_key({"source_key": f"{identity}:cash"}, "", {"customer": customer, "amount": amount, "posting_date": posting, **said})
	return {"ref": "cash", "op": "submit", "doctype": "Payment Entry", "doc": payment_doc("Customer", customer, amount, posting, said, key,
		[{"reference_doctype": "Sales Invoice", "reference_name": "$invoice", "allocated_amount": amount}], basis)}


@frappe.whitelist(methods=["POST"])
def amend_sales_invoice(payload=None) -> dict:
	"""改价、改单（作废＋修订）：逐行改数量（按合格数量记）、单价，估价／正式价；不收接受率（总管 11-18）。
	原单挂着的收款、增值税发票分配同一请求里改指新单。挂着的发货单行单价和销售单（改后）不一样的，结果里两边的价都列出来
	（``delivery_rates``）；带 ``align_delivery_rates`` 才把发货单一起作废＋修订成销售单的价，不带不动发货单。
	新单沿用原单的来源身份（后端按身份认单），换内容摘要。开不开票（``no_vat_invoice``）提交后可改：在原单和它挂的
	发货单行上直接改，不作废；只改它时不修订。
	``{sales_invoice, items:[{sales_invoice_item, qty?, rate?}], estimated?, posting_date?, no_vat_invoice?,
	align_delivery_rates?, basis?, preview}``"""
	request = _request(payload)
	name = str(request.get("sales_invoice") or "").strip()
	old = frappe.db.get_value("Sales Invoice", name, ["docstatus", "bizhub_source_key"], as_dict=True)
	if not old or old.docstatus not in (1, 2):
		frappe.throw("这张销售单不是有效单 " + name)
	items = [dict(row) for row in request.get("items") or []]
	for row in items:
		if row.get("qty") is not None and flt(row["qty"]) <= 0 or row.get("rate") is not None and flt(row["rate"]) < 0:
			frappe.throw("数量要大于 0，单价不能为负")
	doc = {}
	if request.get("estimated") is not None:
		doc["bizhub_estimated"] = 1 if request["estimated"] else 0
	if request.get("posting_date"):
		doc.update(posting_date=str(request["posting_date"])[:10], set_posting_time=1)
	identity = str(old.bizhub_source_key or "").split("~", 1)[0].rsplit(":", 1)[0] or f"bizhub:sales_money:amend:{name}"
	content = {"from": name, "items": items, "doc": doc, **({"align": True} if request.get("align_delivery_rates") else {})}
	doc["bizhub_source_key"] = f"{identity}:{_digest(content)[:12]}"
	if old.docstatus == 2:
		# 原单已作废：这次修订已经办过（同一来源键已有有效单）就认作已办；没有就是原单早被别处作废了，不能再修订
		done = frappe.db.get_value("Sales Invoice", {"bizhub_source_key": doc["bizhub_source_key"], "docstatus": 1}, "name")
		if not done:
			frappe.throw("这张销售单已经作废了，不能再改 " + name)
		return {"status": "already_done", "docs": {"invoice": done}, "cancelled": [], "summary": f"销售单 {name} 已经改过了",
			"name": done}
	vat_mode = [] if request.get("no_vat_invoice") is None else [{"op": "vat_mode", "doctype": "Sales Invoice", "name": name,
		"no_vat_invoice": bool(request["no_vat_invoice"]), "basis": request.get("basis")}]
	mode_text = "改成" + ("不开票" if request.get("no_vat_invoice") else "要开票") if vat_mode else ""
	align = bool(request.get("align_delivery_rates"))
	invoice = frappe.get_doc("Sales Invoice", name)
	delivery_rates = invoice_delivery_rates(invoice,
		{row["sales_invoice_item"]: row for row in items if row.get("sales_invoice_item")})
	listed = {"delivery_rates": delivery_rates} if delivery_rates else {}
	if vat_mode:
		# 开不开票连着改的发货单（预览里列给改的人看）
		listed["delivery_notes"] = sorted({row.delivery_note for row in invoice.items if row.get("delivery_note")})
	change = {"actor": request.get("actor"), "old": invoice, "rows": {row.get("sales_invoice_item"): row for row in items},
		"header": {**doc, **({"bizhub_no_vat_invoice": int(bool(request["no_vat_invoice"]))} if vat_mode else {})}}
	if vat_mode and not items and len(doc) == 1 and not (align and delivery_rates):
		# 只改开不开票：原单和它挂的发货单行上改，不作废、不修订
		actions = vat_mode + _note("Sales Invoice", name, request.get("basis"), "改开不开票", **change)
		return {**_run(request, actions, f"销售单 {name} {mode_text}"), "name": name, **listed}
	actions = vat_mode + [{"ref": "invoice", "op": "amend", "doctype": "Sales Invoice", "name": name, "items": items, "doc": doc,
		**({"align_delivery_rates": True} if align else {})}]
	actions += _note("Sales Invoice", "$invoice", request.get("basis"), "改单", **change)
	return {**_run(request, actions, f"销售单 {name} 作废＋修订：改 {len(items)} 行" + (f"，{mode_text}" if mode_text else "")
		+ ("，发货单单价跟着改" if align and delivery_rates else ""), "invoice"), **listed}


@frappe.whitelist(methods=["POST"])
def cancel(payload=None) -> dict:
	"""作废收款单或销售单（少用，多半在后台办）。销售单作废时挂着的收款 ERPNext 自己摘下留作预收。
	``{doctype: "Payment Entry"|"Sales Invoice", name, basis?, preview}``"""
	request = _request(payload)
	doctype, name = request.get("doctype"), str(request.get("name") or "").strip()
	if doctype not in ("Payment Entry", "Sales Invoice"):
		frappe.throw("只能作废收款单或销售单")
	actions = _note(doctype, name, request.get("basis"), "作废") + [{"op": "cancel", "doctype": doctype, "name": name}]
	return _run(request, actions, f"作废 {name}")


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
