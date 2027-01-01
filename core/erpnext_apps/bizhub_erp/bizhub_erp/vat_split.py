"""增值税单独记。只认本公司原生税务规则。收货按净价入库，收票只转税，不回改库存、付款或欠款。"""
from collections import defaultdict
from functools import partial

import frappe
from erpnext.accounts.party import set_taxes
from erpnext.controllers.accounts_controller import _get_taxes_and_charges
from erpnext.utilities.regional import temporary_flag
from frappe.permissions import has_user_permission
from frappe.utils import getdate, today

from bizhub_erp.attention_board import OWNER_ROLE
from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import cents

CHOICES = (13, 9, 6, 3, 1, 0)
SIDES = {"进项": frappe._dict(kind="Purchase", bill="Purchase Invoice", wait="待取得专票的进项税", real="进项税额", line="expense_account", other="default_expense_account", sign=1),
	"销项": frappe._dict(kind="Sales", bill="Sales Invoice", wait="待转销项税额", real="销项税额", line="income_account", other="default_income_account", sign=-1)}


def _wait(company, side):
	return frappe.db.get_value("Account", {"company": company, "account_name": side.wait}, "name")


def _real(company, side):
	rows = frappe.get_all("Account", {"company": company, "is_group": 0, "disabled": 0, "root_type": ["in", ["Asset", "Liability"]]}, ["name", "account_name", "parent_account"], order_by="name")
	found = next((row for row in rows if row.account_name.endswith(side.real) and "待" not in row.account_name), None)
	if not found:
		found = next((row for row in rows if row.account_name == "应交增值税"), None)
	if not found:
		frappe.throw(f"请先在本公司设好{side.real}或增值税科目")
	above = frappe.db.get_value("Account", found.parent_account, ["account_name", "parent_account"])
	return frappe._dict(found, parent_account=above[1] if above[0].endswith("增值税") else found.parent_account)   # 过渡科目和“应交增值税”平级，照规定的二级科目


def _rule(company):
	return frappe.db.get_value("Tax Rule", {"company": company, "tax_type": "Sales", "customer": ["is", "not set"], "tax_category": ["is", "not set"],
		"sales_tax_template": ["like", "增值税 %"]}, ["name", "sales_tax_template", "from_date", "to_date", "modified"], as_dict=True)


def _on(rule):
	return bool(rule and (not rule.from_date or rule.from_date <= getdate()) and (not rule.to_date or rule.to_date >= getdate()))


def guard(doc=None, method=None, old=None, new=None, merge=False):
	from bizhub_erp.api import api_token_call
	from bizhub_erp.ledger_apply import _in_write_gate

	if doc:
		if frappe.flags.vat_setup or not doc.get("company") or not _rule(doc.company):
			return
		fields = ("account_name", "title", "sales_tax_template", "purchase_tax_template")
		values = [old, new, *(row.get(k) for row in (doc, doc.get_doc_before_save()) if row for k in fields)]
		if not any(str(v or "").startswith("增值税 ") or v in (side.wait for side in SIDES.values()) for v in values):
			return
	# 值班台也可能有系统管理员角色，税务规则只许本人操作。
	if api_token_call() or _in_write_gate.get():
		raise frappe.PermissionError
	frappe.only_for(["System Manager", OWNER_ROLE])


def _template(company, side, rate):
	doctype, title = side.kind + " Taxes and Charges Template", f"增值税 {rate}%"
	return frappe.db.get_value(doctype, {"title": title, "company": company}) or frappe.get_doc({"doctype": doctype, "title": title, "company": company,
		"taxes": [{"charge_type": "On Net Total", "account_head": _wait(company, side), "rate": rate, "included_in_print_rate": 1, "description": side.wait,
			**({"category": "Total", "add_deduct_tax": "Add"} if side.kind == "Purchase" else {})}]}).insert(ignore_permissions=True).name


@frappe.whitelist(methods=["GET", "POST"])
def configure(company: str | None = None, enabled: bool | None = None, rate: int | None = None, preview: dict | None = None):
	guard()
	company = company or frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
	if not has_user_permission(frappe.get_doc("Company", company, for_update=enabled is not None)):
		raise frappe.PermissionError
	current = _rule(company)
	state = {"company": company, "enabled": _on(current), "modified": str(current.modified) if current else "",
		"rate": frappe.get_doc("Sales Taxes and Charges Template", current.sales_tax_template).taxes[0].rate if current else None}
	if enabled is None:
		return state
	if frappe.request and frappe.request.method != "POST" or state != preview:
		frappe.throw("请重新预览税务规则再确认")
	doc = frappe.get_doc("Tax Rule", current.name) if current else frappe.new_doc("Tax Rule", company=company, tax_type="Sales")
	if enabled:
		if rate is None or not 0 <= rate <= 100:
			frappe.throw("请核对销售税率")
		for side in SIDES.values():
			real = _real(company, side)
			if not _wait(company, side):
				frappe.get_doc({"doctype": "Account", "account_name": side.wait, "parent_account": real.parent_account, "company": company, "account_type": "Tax"}).insert(ignore_permissions=True)
		for points in CHOICES:
			_template(company, SIDES["进项"], points)
		_template(company, SIDES["销项"], 0)
		doc.sales_tax_template = _template(company, SIDES["销项"], rate)
	if enabled != state["enabled"]:
		doc.from_date, doc.to_date = (today(), None) if enabled else (None, "1900-01-01")
	doc.save(ignore_permissions=True)
	return configure(company)


@frappe.whitelist()
def supplier_choices(company: str, supplier: str):
	if not _on(_rule(company)) or set_taxes(supplier, "Supplier", today(), company):
		return {}
	rates = frappe.get_all("Purchase Taxes and Charges Template", {"company": company, "disabled": 0, "title": ["in", [f"增值税 {r}%" for r in CHOICES]]}, ["title", "name"])
	return {r.title.replace("增值税 ", "专票 ") if r.title != "增值税 0%" else "不开专票": r.name for r in rates}


@frappe.whitelist(methods=["GET"])
def order_taxes(doctype: str, name: str):
	"""主管只读自己能看的订单。关停后采购规则还在，不能靠它把旧草稿放过去。"""
	if doctype not in ("Sales Order", "Purchase Order"):
		raise frappe.PermissionError
	doc = frappe.get_doc(doctype, name, check_permission="read")
	rule = _rule(doc.company)
	if _on(rule):
		return True
	template = doc.taxes_and_charges
	if not template or (rule and template.startswith("增值税 ")):
		return False
	# 原生站也能自行设税表，只认本单的模板，不拿别的客户或公司的规则放行。
	side = doctype.split()[0]
	active = frappe.db.get_value(side + " Taxes and Charges Template",
		{"name": template, "company": doc.company, "disabled": 0}, "is_default")
	return active is not None and bool(active or any(_on(row) for row in frappe.get_all("Tax Rule",
		{"company": doc.company, "tax_type": side, side.lower() + "_tax_template": template}, ["from_date", "to_date"])))


@frappe.whitelist()
def amounts(movement: dict):
	"""订单只收发一部分时，原映射仍是整行税额。让账本按实际数量重算，不另写含税、混税率算法。"""
	if movement.get("doctype") not in ("Purchase Receipt", "Delivery Note"):
		raise frappe.PermissionError
	doc = frappe.get_doc({**movement, "docstatus": 0})
	doc.check_permission("create")
	carry(doc)
	doc.calculate_taxes_and_totals()
	return {field: doc.get(field) for field in ("items", "taxes", "total", "net_total", "total_taxes_and_charges", "grand_total", "taxes_and_charges")}


def _sources(doc):
	if original := doc.get("amended_from") or doc.get("return_against"):
		return {(doc.doctype, original)}
	if doc.doctype not in ("Purchase Receipt", "Purchase Invoice"):
		return set()
	# 同一订单行，收货和应付谁先记就听谁的，避免暂估一边含税一边不含税。
	other, link, here, there = ("Purchase Receipt", "purchase_receipt", "po_detail", "purchase_order_item") if doc.doctype == "Purchase Invoice" else (
		"Purchase Invoice", "purchase_invoice", "purchase_order_item", "po_detail")
	found = set()
	for row in doc.items:
		if row.get(link):
			found.add((other, row.get(link)))
		elif row.get(here):
			fields = ("billed_amt", "amount") if other == "Purchase Receipt" else ("received_qty", "qty")
			for part in frappe.get_all(other + " Item", {there: row.get(here), "docstatus": 1}, ["parent", *fields]):
				if abs(part[fields[0]] or 0) < abs(part[fields[1]]):
					found.add((other, part.parent))
		if row.get("purchase_order") and frappe.db.get_value("Purchase Order", row.purchase_order, "is_subcontracted"):
			found.add(("Purchase Order", row.purchase_order))
	return found


def carry(doc, method=None):
	side = SIDES["进项" if doc.doctype.startswith("Purchase") else "销项"]
	wait = _wait(doc.company, side)
	if not wait or not (rule := _rule(doc.company)):
		return
	master = side.kind + " Taxes and Charges Template"
	template = None
	if doc.get("is_opening") != "Yes" and doc.currency in (None, "", frappe.get_cached_value("Company", doc.company, "default_currency")):
		if sources := _sources(doc):
			saved = {frappe.db.get_value(kind, name, "taxes_and_charges") for kind, name in sources}
			if len(saved) > 1:
				frappe.throw("这些单据分税口径不同，请分开开单")
			template = saved.pop()
		elif _on(rule):
			kind, party = ("Supplier", doc.supplier) if side.kind == "Purchase" else ("Customer", doc.customer)
			template = set_taxes(party, kind, today(), doc.company)
			if not template and kind == "Supplier":
				# 首问只存本公司规则，不改跨公司共用的主档。预演不落库。
				if doc.taxes_and_charges and doc.taxes_and_charges in supplier_choices(doc.company, party).values():
					template = doc.taxes_and_charges
					if doc.docstatus == 1:
						with temporary_flag("vat_setup", True):
							frappe.get_doc({"doctype": "Tax Rule", "tax_type": "Purchase", "company": doc.company, "supplier": party,
								"from_date": today(), "purchase_tax_template": template}).insert(ignore_permissions=True)
				else:
					template = frappe.db.get_value(master, {"company": doc.company, "title": "增值税 0%"})
	if template and not template.startswith("增值税 "):
		return
	# 旧单不能在原生补齐往来资料时被填回当前模板。
	doc.dont_update_if_missing.append("taxes_and_charges")
	if doc.docstatus == 1 and doc.doctype in ("Purchase Receipt", "Delivery Note") and (old := doc.get_doc_before_save()) and old.taxes_and_charges != template:
		frappe.throw("计价已变，请重新预览收发货单")
	doc.flags.dont_auto_add_taxes = True
	if (doc.taxes_and_charges or "").startswith("增值税 ") or template:
		doc.taxes_and_charges = template
	tax = next((r for r in doc.taxes if r.account_head == wait), None)
	row = template and next((r for r in _get_taxes_and_charges(master, template) if r.account_head == wait and r.rate), None)
	if template:
		doc.disable_rounded_total = 1
	# 不开专票/免税不能留 0% 行，否则货品模板会覆盖。运费等原位保留。
	if row:
		(tax or doc.append("taxes", {})).update(row)
	elif tax:
		doc.remove(tax)


def plain_service(doc, method=None):
	# 只有委外订单确实分过税才折算。单价和净价不同也可能只是打折。
	wait = _wait(doc.company, SIDES["进项"])
	if wait and not doc.is_return and _rule(doc.company):
		for row in doc.items:
			order = row.purchase_order_item and frappe.db.get_value("Purchase Order Item", row.purchase_order_item, "parent")
			if order and (rate := frappe.db.get_value("Purchase Taxes and Charges", {"parent": order, "parenttype": "Purchase Order", "account_head": wait}, "rate")):
				row.service_cost_per_qty = frappe.db.get_value("Subcontracting Order Item", row.subcontracting_order_item, "service_cost_per_qty") * 100 / (100 + rate)


def _locked(company, day):
	# 财务主管的豁免不能让自动凭证改回已结月份。
	end = frappe.db.get_value("Period Closing Voucher", {"company": company.name, "docstatus": 1}, [{"MAX": "period_end_date"}])
	return any(d and day <= d for d in (company.accounts_frozen_till_date, end)) or frappe.db.sql("""
		select 1 from `tabAccounting Period` p join `tabClosed Document` d on d.parent=p.name
		where p.company=%s and p.disabled=0 and d.closed=1 and d.document_type='Journal Entry'
		and %s between p.start_date and p.end_date limit 1""", (company.name, day))


def _post(root, vat, want, day):
	company = frappe.get_cached_doc("Company", vat.company)
	prior = frappe.db.get_values("Journal Entry", {"company": vat.company, "name": ["like", f"{root} 税额 %"]}, ["name", "posting_date", "docstatus"], as_dict=True, for_update=True)
	active = {r.name: r.posting_date for r in prior if r.docstatus == 1 and r.name.startswith(root + " 税额 ")}
	if active:
		day = max(day, *active.values())
		for account, center, net in frappe.db.sql("select account, cost_center, sum(debit-credit) from `tabJournal Entry Account` where parent in %s group by 1,2", (tuple(active),)):
			want[account, center] -= cents(net)
	rows = [{"account": account, "cost_center": center, "debit_in_account_currency": max(net, 0) / 100,
		"credit_in_account_currency": max(-net, 0) / 100} for (account, center), net in want.items() if net]
	if not rows:
		return
	if _locked(company, day):
		day = getdate()
		if _locked(company, day):
			frappe.throw("原账期和今天都已结账，不能记税额")
	doc = frappe.get_doc({"doctype": "Journal Entry", "voucher_type": "Journal Entry", "is_system_generated": 1, "company": vat.company,
		"posting_date": day, "user_remark": f"{vat.party_name} 票号 {vat.invoice_no}", "accounts": rows})
	doc.flags.ignore_permissions = True
	doc.insert(set_name=f"{root} 税额 {len(prior) + 1}")
	doc.submit()


def _faces(vat):
	faces = defaultdict(lambda: [0, 0])
	for line in vat.face_lines:
		# 票面每行只留到分，小额行不能除回一个并不存在的税率。
		net, tax = line.line_net_amount, line.line_tax_amount
		rate = min(CHOICES, key=lambda r: abs(net * r - tax * 100))
		if not net or abs(cents(net * rate / 100) - cents(tax)) > 1:
			rate = None
		faces[rate][0] += cents(line.line_net_amount + line.line_tax_amount)
		faces[rate][1] += cents(line.line_tax_amount)
	return faces or {None: [cents(vat.grand_total), cents(vat.tax_amount)]}


def _parts(vat, bills):
	"""混票按票面逐行归档；同档按累计挂接额取到分。红票只消耗一次蓝票实际转出的份额。"""
	faces, parts, used = _faces(vat), {}, defaultdict(int)
	for row in sorted(vat.allocations, key=lambda r: r.reference_name):
		key, value = row.reference_name, cents(row.allocated_amount)
		rates = bills[key]
		if len(faces) > 1 and len(rates) > 1 and value == cents(vat.grand_total) and faces.keys() == rates.keys():
			parts[key] = faces
			continue
		match = set(rates) & faces.keys() if len(faces) > 1 else set(faces)
		if len(match) != 1:
			match = {r for r, (gross, _) in faces.items() if gross == value}
		if len(match) != 1 or len(rates) > 1 and not match <= rates.keys():
			return
		rate = match.pop()
		gross, tax = faces[rate]
		start = used[rate]
		used[rate] += value
		if not gross or abs(used[rate]) > abs(gross):
			return
		end = gross if len(bills) == 1 and abs(cents(vat.unallocated_amount)) <= 10 else used[rate]
		parts[key] = {next(iter(rates)) if len(rates) == 1 else rate: [value, round(tax * end / gross) - round(tax * start / gross)]}
	for name in frappe.get_all("VAT Invoice", {"return_against": vat.name, "docstatus": 1}, pluck="name"):
		red = frappe.get_doc("VAT Invoice", name)
		if not _live(red) or red.allocations and abs(cents(red.unallocated_amount)) <= 10:
			continue
		red_faces = _faces(red)
		for rate, (gross, tax) in red_faces.items():
			if red.allocations:
				if len(red_faces) != 1 or not gross:
					return
				gross, tax = cents(red.unallocated_amount), tax - round(tax * cents(red.allocated_total) / gross)
			targets = [rates[rate] for rates in parts.values() if rate in rates]
			if not targets and len(parts) == len(faces) == 1:
				targets = list(next(iter(parts.values())).values())
			if (len(targets) > 1 or cents(vat.unallocated_amount) > 10) and -gross < faces.get(rate, [cents(vat.grand_total)])[0]:
				return
			for pair in targets:
				pair[:] = [max(0, pair[0] + gross), max(0, pair[1] + tax)]
	return parts


def _lines(bill, wait):
	rows = {r.name for r in bill.taxes if r.account_head == wait}
	lines = {r.name: r for r in bill.items}
	groups = defaultdict(list)
	for tax in bill.item_wise_tax_details:
		if tax.tax_row in rows:
			groups[tax.rate].append((lines[tax.item_row], cents(tax.taxable_amount + tax.amount), cents(tax.amount)))
	return groups or {0: [(r, cents(r.amount), 0) for r in bill.items]}


def _live(vat):
	return vat.docstatus == 1 and vat.invoice_status != "已作废"


def _allocate(vat, side, wait):
	from bizhub_erp.ledger_apply import _sync_todos
	from bizhub_erp.tax_list import recipients

	bills = {r.reference_name: _lines(frappe.get_doc(side.bill, r.reference_name), wait) for r in vat.allocations}
	parts = _parts(vat, bills) if _live(vat) and (not vat.return_against or _live(frappe.get_doc("VAT Invoice", vat.return_against))) else {}
	key = "vat:split:" + vat.name
	if parts is None or frappe.db.exists("ToDo", {"bizhub_todo_key": key}):
		note = f"核对税额 {vat.tax_amount}，票号 {vat.invoice_no}，涉及 {', '.join(bills)}。请核对票面明细和挂接，先核对已有手工凭证。"
		_sync_todos({"scope": "vat", "roles": recipients(["Accounts Manager"]), "keys": [key], "items": [] if parts is not None else [
			{"key": key, "reference_doctype": "VAT Invoice", "reference_name": vat.name, "description": note}]}, execute=True)
	return parts


def _settle(name, touched, enabled):
	vat = frappe.get_doc("VAT Invoice", name, for_update=True)
	side, company = SIDES[vat.direction], frappe.get_cached_doc("Company", vat.company)
	wait, real = _wait(vat.company, side), _real(vat.company, side).name
	center, sale = company.cost_center, side.kind == "Sales"
	blue = frappe.get_doc("VAT Invoice", vat.return_against) if vat.return_against else vat
	touched.update(a.reference_name for source in (vat, blue) for a in source.allocations)
	bills = {key: frappe.get_doc(side.bill, key, for_update=True) for key in sorted(touched)}
	# 票先到才允许关停后发货冲收入。已存在的老单对应税额从票组扣除。
	prior = sale and frappe.db.exists("Journal Entry", {"name": name + " 税额 1"})
	eligible = {k for k, b in bills.items() if (b.taxes_and_charges or "").startswith("增值税 ")
		or prior and b.creation > vat.creation and not b.amended_from and b.is_opening != "Yes" and b.currency == company.default_currency}
	# 同一票可能跨几张单。锁定后只分配一次，存在未决歧义就保留已有凭证，不能当摘票。
	groups = {k: set(frappe.db.get_values("VAT Invoice Allocation", {"reference_doctype": side.bill, "reference_name": k,
		"docstatus": 1}, "parent", pluck=True, for_update=True)) for k in sorted(eligible)}
	tickets = {n: vat if n == name else frappe.get_doc("VAT Invoice", n) for n in {name}.union(*groups.values())}
	parts = {n: _allocate(ticket, side, wait) for n, ticket in tickets.items()}
	if None in parts.values():
		return
	if sale:
		due = cents(vat.tax_amount) if _live(vat) and _live(blue) and (prior or eligible or enabled and not bills) else 0
		if due:
			due -= sum(tax for k in parts[name].keys() - eligible for _, tax in parts[name][k].values())
		_post(name, vat, defaultdict(int, {(real, center): -due, (wait, center): due}), getdate(vat.posting_date))
	for key, names in groups.items():
		bill = bills[key]
		want, day = defaultdict(int), max(getdate(vat.posting_date), bill.posting_date)
		amounts, taxes = defaultdict(int), defaultdict(int)
		closed = False
		for number in names:
			ticket, shares = tickets[number], parts[number]
			day = max(day, ticket.posting_date)
			closed |= key in shares and not cents(ticket.unallocated_amount)
			for rate, (gross, tax) in shares.get(key, {}).items():
				amounts[rate] += gross
				if sale or "专用发票" in (ticket.invoice_type or ""):
					taxes[rate] += tax
		full = closed and abs(cents(bill.grand_total) - sum(amounts.values())) <= 10
		for rate, lines in _lines(bill, wait).items():
			whole, held = sum(a for _, a, _ in lines), sum(t for _, _, t in lines)
			freed = held if amounts[rate] and (full or abs(amounts[rate]) >= abs(whole)) else round(held * amounts[rate] / whole) if whole else 0
			diff = (freed - taxes[rate]) * side.sign
			if not sale:
				want[real, center] += taxes[rate]
			want[wait, center] -= diff if sale else freed
			if not diff:
				continue
			base = 0
			for item, amount, _ in lines:
				account = item.get(side.line)
				if not sale and frappe.get_cached_value("Account", account, "root_type") != "Expense":
					account = company.get(side.other)
				want[account, item.cost_center or center] += round(diff * (base + amount) / whole) - round(diff * base / whole) if whole else 0
				base += amount
		_post(key, vat, want, day)


def follow(vat, method=None):
	if rule := _rule(vat.company):
		touched = {a.reference_name for v in (vat, vat.get_doc_before_save()) if v for a in v.allocations}
		frappe.db.before_commit.add(partial(_settle, vat.name, touched, method == "on_submit" and _on(rule)))
		if not _live(vat):
			for red in frappe.get_all("VAT Invoice", {"return_against": vat.name, "docstatus": 1}, pluck="name"):
				frappe.db.before_commit.add(partial(_settle, red, set(), False))
