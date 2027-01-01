"""税局表格、自动取票共用归档写口，按取回月合成待核清单。"""

import base64
import re
import zipfile
from decimal import Decimal
from collections import Counter

import frappe
from frappe.utils import flt

from bizhub_erp.attention_keys import PROCUREMENT_WATCH, VAT_LIST_REMAINDER, VAT_SOURCE_CONFLICT, invoice_answers, todo_key
from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import original_claim, room
from bizhub_erp.einvoice_carriers import active_payers, original_key, read_carrier
from bizhub_erp.money_common import DIRECTIONS, _digest, FROM_LIST, _keep_recorded_vat, _request, _tail, cents, has_original, held

# 税局导出表的栏名，柠檬云取回的就是这份表。换一家来源只在这里补叫法，不另写入口。
FIELD_OF = {
	"数电发票号码": "number", "发票号码": "old_number", "开票日期": "date",
	"销方识别号": "seller_tax_id", "销方名称": "seller_name", "购方识别号": "buyer_tax_id", "购买方名称": "buyer_name",
	"金额": "net", "税额": "tax", "价税合计": "total", "发票票种": "type", "发票状态": "status", "发票风险等级": "risk", "备注": "notes",
	"货物或应税劳务名称": "name", "规格型号": "spec", "单位": "unit", "数量": "quantity",
}
NEEDED = {"date", "seller_tax_id", "buyer_tax_id", "name", "net", "tax", "total"}
STORE = "bizhub_tax_fetch"
MONTH = todo_key(PROCUREMENT_WATCH, VAT_LIST_REMAINDER, "month:")
BLUE_NO = re.compile(r"被红冲蓝字(?:数电)?发票号码[：:]\s*(\d{8,20})(?!\d)")


@frappe.whitelist(methods=["POST"])
def intake(payload=None):
	request = _request(payload)
	files = [(str(one["name"]), base64.b64decode(one["content"])) for one in request["files"]]
	return book(files, confirm=request.get("confirm") or "")


def book(files, *, confirm=None):
	"""网页先预览整批，凭原预览确认；定时取回也交同一写口验算。"""
	tickets, originals, pdfs = {}, {}, []
	out = {"new": [], "updated": [], "identities": [], "existing": 0, "differs": [], "others": []}
	for name, content in files:
		if name.lower().endswith(".pdf"):
			pdfs.append((name, content))
			continue
		for key, row in _read(name, content).items():
			old = tickets.setdefault(key, row)
			if old is not row and (any(old.get(k) != row.get(k) for k in (
				"date", "status", "type", "seller_name", "buyer_name", "risk", "blue_no", "net", "tax", "total", "zero_tax"))
				or Counter(frozenset(line.items()) for line in old.lines) != Counter(frozenset(line.items()) for line in row.lines)):
				frappe.throw(f"票号 {row.number} 在几份清单的票面不一致，请核清后重送整批")
	listed = {original_key(t): t.zero_tax for t in tickets.values()}
	for name, content in pdfs:
		pdf = read_carrier(name, content, listed=listed)
		if pdf.face and pdf.source != "pdf_text" and (key := original_key(pdf.face)) in listed:
			originals.setdefault(key, content)
		elif confirm is not None:  # 自动取的不报：清单上的票都会记上，缺原件的下面有数，不为一份读不出的文件叫老板来看
			out["differs"].append({"number": "", "date": "", "party": name, "total": 0,
				"why": "这份原件和清单上的票对不上，没有挂" if pdf.face else pdf.reason})
	ours, since = _ours(), frappe.db.get_default("since", STORE)  # 从哪天的票开始要，在连接器“柠檬云”里定；没定就不限
	views = Counter((key[0], side, key[side]) for key in tickets for side in (1, 2))
	reds = {(t.blue_no, t.seller_tax_id, t.buyer_tax_id) for t in tickets.values() if t.blue_no and t.status != "已作废"}
	reserved, pending = {}, []
	# 蓝票先记，同一天的红票才找得到它冲的是哪张。
	for identity, ticket in sorted(tickets.items(), key=lambda pair: (pair[1].total < 0, pair[1].date, pair[0])):
		ticket.live = ticket.live and identity not in reds
		sides = [(ours[ticket[f"{own}_tax_id"]], direction, own, other) for direction, own, other in (
			("进项", "buyer", "seller"), ("销项", "seller", "buyer")) if ticket[f"{own}_tax_id"] in ours]
		base = {"number": ticket.number, "date": ticket.date, "total": ticket.total}
		early = f"早于 {since}，按设置不记" if since and ticket.date < since else ""
		if early or not sides:
			out["others"].append({**base, "party": ticket.buyer_name, "why": early or "不是我方的票"})
			continue
		for entity, direction, own, other in sides:
			line = dict(base, direction=direction, party=ticket[f"{other}_name"], entity=entity.name)
			out["identities"].append([ticket.number, direction, entity.name])
			if views[ticket.number, 1 if own == "seller" else 2, ticket[f"{own}_tax_id"]] > 1:
				frappe.throw(f"{entity.name} {direction}票 {ticket.number} 的对方税号不一致，请核清后重送整批")
			try:
				pdf = originals.get(original_key(ticket))
				result = _plan(ticket, entity.name, direction, other, pdf, reserved, pending, line)
			except frappe.ValidationError as exc:
				frappe.db.rollback()
				out["differs"].append({**line, "why": frappe.utils.strip_html_tags(str(exc)) or "没记成"})
				continue
			if not result["existing"]:
				left = result["unallocated_amount"] if ticket.live else 0
				loose = bool(left and _unmatched(DIRECTIONS[direction][0], result["resolved_party"], line["party"], left))
				out["new"].append({**line, "loose": loose, "why": f"还有 {left:,.2f} 没找到能挂的{'应付' if direction == '进项' else '应收'}单，没有另开"
					if loose else "按设置不列入待核清单" if left else ""})
			else:
				out["existing"] += 1
				if result["status"] != "already_done" and not result.get("diff"):
					out["updated"].append({**line, "why": ticket.status if ticket.status != "正常" else "补齐原件或标签"})
			if result.get("diff"):
				out["differs"].append({**line, "why": result["diff"], "asked": True})  # 每张已单独开了一条待审
	frappe.clear_messages()
	out["preview_hash"] = _digest([out, [body for _, body, _, _ in pending]])
	if confirm == "":
		return out
	if confirm is not None and confirm != out["preview_hash"]:
		frappe.throw("票面、主体或待挂单已变化，请重新预览")
	# 先落完同批的红蓝票，再看有无缺件，避免报出本批已经到齐的红字。
	saved = []
	for put, body, line, risk in pending:
		result = put(body)
		if not result.get("diff") and result.get("name"):
			saved.append((body, line, result["name"], risk, result.get("restated")))
	for body, line, name, risk, restated in saved:
		_review(body, line, name, risk, restated, out)
	out["bare"] = sum(not has_original(name) for _, _, name, _, _ in saved)
	list_loose()
	return out


def _unmatched(kind, party, name, left):
	# 写口不自动分配的票也可能要核对（例如新客户还没建档）。预览、自动取票的计数和月清单用同一口径。
	return not held(kind, party) and left > _tail(kind, party) and not frappe.db.exists("Payer Entity", name)


def _answered(*, pending=True, basis=None):
	# 未办结的免记立即拦住补记和自动挂票。月清单仍等办结回读才移出，防止先办余票把这件关掉。
	from bizhub_erp.attention_board import _duty_users, owner_users, parse_comment

	keys = basis[0] if basis else ["like", MONTH + "%"]
	todos = {r.name: r for r in frappe.get_all("ToDo", {"bizhub_todo_key": keys},
		["name", "bizhub_todo_key", "status", "creation", "bizhub_attention_since"])}
	if not todos:
		return set()
	desk, owners = _duty_users(), owner_users(fallback=False) if pending else set()
	filters = {"reference_doctype": "ToDo", "comment_type": "Comment", "reference_name": ["in", list(todos)],
		"owner": ["in", list(desk | owners)]}
	if not pending:
		filters["content"] = ["like", '%data-bizhub-duty-tag="result"%']
	answered, timelines = set(), {}
	for row in frappe.get_all("Comment", filters, ["name", "reference_name", "owner", "content", "creation"], order_by="creation asc, name asc"):
		todo = todos[row.reference_name]
		key, item = todo.bizhub_todo_key, parse_comment(row, owners - desk)
		if not item or item["tag"] != "owner" and row.owner not in desk:
			continue
		meta = item["meta"]
		if item["tag"] == "result" and meta.get("outcome") == "done" and isinstance(reply := meta.get("readback"), dict) and reply.get("no_entry"):
			answered.update((key, name) for name in reply.get("invoices", ()))
		if pending and todo.status == "Open" and row.creation >= (todo.bizhub_attention_since or todo.creation):
			timelines.setdefault(key, []).append({**item, "id": row.name})
	current = {key: invoice_answers(items) for key, items in timelines.items()}
	if basis:
		key, _, claim, name = basis
		pair = current.get(key, {}).get(name)
		expected = [pair[0]["id"], pair[1]["id"]] if pair else []
		if (claim[1:] if isinstance(claim, list) else []) != expected:
			frappe.throw("所选税票的答复已变化，请重新核对")
	for key, replies in current.items():
		answered.update((key, name) for name, (_, _, excluded) in replies.items() if name in excluded)
	return answered


def _month(row):
	return f"{MONTH}{row.payer_entity}-{str(row.creation)[:7]}"


def available(row):
	if row.bizhub_business_classification == "expense" or row.invoice_status not in (None, "", "正常", "已红冲-部分") or frappe.db.exists(
			"ToDo", {"status": "Open", "reference_type": "VAT Invoice", "reference_name": row.name, "bizhub_todo_key": ["like", f"%:{VAT_SOURCE_CONFLICT}:%"]}):
		return 0
	return max(0, room(row) or 0)

def _pending(row, answered, left):
	return (_month(row), row.name) not in answered and _unmatched(row.party_type, row.party, row.party_name, left)


def verify_invoice(basis, steps):
	key, todo, claim, name = basis
	doc = frappe.get_doc("VAT Invoice", name, for_update=True, check_permission="read")
	task = frappe.get_doc("ToDo", todo, for_update=True, check_permission="read")
	monthly, left = key.startswith(MONTH), available(doc)
	if (task.status != "Open" or task.bizhub_todo_key != key or task.reference_type != "VAT Invoice" or doc.docstatus != 1
			or doc.direction != "进项" or not left or (not monthly and task.reference_name != name)
			or monthly and (not str(doc.bizhub_source_key).startswith(FROM_LIST) or key != _month(doc) or not _pending(doc, _answered(basis=basis), left))):
		frappe.throw("所选进项票不在这件待办里了，请核对余票")
	# 补记只接受同一笔应付及它的付款；已有单的分配和日常费用只改所选原票。
	kinds = [(step.get("patch") or {}).get("doctype") for step in steps]
	if kinds not in (["Purchase Invoice"], ["Purchase Invoice", "Payment Entry"]) and not (
			kinds == [None] and str(steps[0].get("row_key")).removeprefix("erpnext.document:") == f"VAT Invoice:{name}" and not steps[0].get("void")):
		frappe.throw("请只办所选税票，补记应付及其付款请一起提交")
	frappe.flags.updater_reference.update(doctype="VAT Invoice", docname=name)
	return [basis, task.reference_name, task.modified, doc.modified, left]


def allocate_invoice(name, made):
	from bizhub_erp.ledger_apply import _vat_allocations

	vat = frappe.get_doc("VAT Invoice", name, for_update=True)
	bill, pay = made.get("s1"), made.get("s2")
	if not bill:
		return
	amount = cents(available(vat))
	if (bill.doctype != "Purchase Invoice" or bill.docstatus != 1 or bill.supplier != vat.party or bill.company != vat.company
			or bill.payer_entity != vat.payer_entity or bill.get("bizhub_no_vat_invoice") or not amount or cents(bill.grand_total) != amount):
		frappe.throw("应付须按所选进项票的主体、供方和实际可分余额提交")
	if pay and (pay.docstatus != 1 or pay.payment_type != "Pay" or pay.party_type != "Supplier" or pay.party != bill.supplier
			or pay.company != bill.company or pay.payer_entity != bill.payer_entity or cents(pay.paid_amount) != amount
			or [(r.reference_doctype, r.reference_name, cents(r.allocated_amount)) for r in pay.references] != [(bill.doctype, bill.name, amount)]):
		frappe.throw("付款须按同一主体和供方核销本笔应付")
	_vat_allocations({"doctype": vat.doctype, "name": name, "merge": True, "allocations": [
		{"reference_doctype": bill.doctype, "reference_name": bill.name, "allocated_amount": amount / 100}]}, execute=True)

def recipients(roles=()):
	from bizhub_erp.api import active_role_recipients
	from bizhub_erp.attention_board import _DUTY_ROLES, OWNER_ROLE
	return list(roles if roles and active_role_recipients(roles, required=False) else _DUTY_ROLES if active_role_recipients(_DUTY_ROLES, required=False) else (OWNER_ROLE, "System Manager"))


def list_loose(doc=None, method=None, *, answered_key=None):
	from bizhub_erp.ledger_apply import _sync_todos

	if doc and not doc.return_against and not str(doc.bizhub_source_key).startswith(FROM_LIST):
		return
	if doc:
		before = doc.get_doc_before_save()
		released = before and doc.unallocated_amount > before.unallocated_amount
		if doc.return_against and (method == "on_submit" or released or doc.docstatus == 2
				or before and doc.invoice_status == "已作废" != before.invoice_status):
			blue = frappe.get_doc("VAT Invoice", doc.return_against)
			answered_key = _month(blue)
			if method == "on_submit" and blue.invoice_status in ("已红冲-部分", "已红冲-全额"):
				scope = "procurement" if blue.direction == "进项" else "sales"
				key = todo_key(scope, VAT_SOURCE_CONFLICT, f"{blue.name}:{original_claim(blue, blue.invoice_no)}")
				_sync_todos({"scope": scope, "roles": recipients(), "keys": [key], "items": []}, execute=True)
		elif released:
			answered_key = _month(doc)
	groups, answered = {}, _answered(pending=False)
	for row in frappe.get_all("VAT Invoice", {"bizhub_source_key": ["like", FROM_LIST + "%"], "docstatus": 1, "invoice_status": ["in", ["正常", "已红冲-部分"]], "unallocated_amount": [">", 0]},
			["name", "invoice_status", "payer_entity", "direction", "party_tax_id", "party_type", "party", "party_name", "invoice_no", "posting_date", "unallocated_amount", "creation", "bizhub_business_classification"], order_by="creation asc, name asc"):
		if (not answered_key or answered_key == _month(row)) and _pending(row, answered, left := available(row)):
			row.unallocated_amount = left
			groups.setdefault(_month(row), []).append(row)
	items = [{"key": key, "reference_doctype": "VAT Invoice", "reference_name": rows[0].name, "description": "<br>".join([
		f"对象：{rows[0].payer_entity} {key[-7:]} 取回的票", f"原因：有 {len(rows)} 张账上没找到对应的费用或销售单",
		*(f"{row.posting_date} {row.direction} {row.party_name} {row.unallocated_amount:,.2f}（票号 {row.invoice_no}）" for row in rows)])} for key, rows in groups.items()]
	if keys := [answered_key] if answered_key else sorted({*groups, *frappe.get_all("ToDo", {"status": "Open", "bizhub_todo_key": ["like", MONTH + "%"]}, pluck="bizhub_todo_key")}):
		reopen = bool(answered_key) and (not doc or any(r.name == (doc.return_against or doc.name) for r in groups.get(answered_key, ())))
		_sync_todos({"scope": PROCUREMENT_WATCH, "roles": recipients(),
			"keys": keys, "items": items, "reopen_closed": reopen, "reopen_after": {key: str(rows[-1].creation) for key, rows in groups.items()}}, execute=True)


def _plan(ticket, entity, direction, other, original, reserved, pending, line):
	from bizhub_erp import procurement_money, sales_money

	put = (procurement_money if direction == "进项" else sales_money).put_vat_invoice
	body = {
		"archive_import": True, "invoice_no": ticket.number, "payer_entity": entity, "posting_date": ticket.date,
		"party_name": ticket[f"{other}_name"], "party_tax_id": ticket[f"{other}_tax_id"],
		"net_total": ticket.net, "tax_amount": ticket.tax, "grand_total": ticket.total,
		"invoice_type": ticket.type, "invoice_status": ticket.status, "face_lines": ticket.lines, "basis": "税局发票清单",
		"archive_blue_invoice_no": ticket.blue_no, "source_key": f"{FROM_LIST}{direction}-{entity}-{ticket.number}",
		"auto_allocate": ticket.live,
	}
	if original:
		body.update(attachments=["pdf"], files={"pdf": {"file_name": f"{ticket.number}.pdf", "content": base64.b64encode(original).decode()}})
	trial = put({**body, "preview": True, "preview_reserved": reserved})
	body["expect"] = trial.get("expect", "")
	body["original_for"] = trial.get("original")
	body["expected_allocations"] = [[kind, doc, cents(n)] for kind, doc, n in trial.get("auto_allocated", [])]
	for _, name, amount in body["expected_allocations"]:
		reserved[name] = flt(reserved.get(name)) + amount / 100
	pending.append((put, body, line, ticket.risk))
	return trial | ({"diff": ticket.risk} if ticket.risk else {})


def _offset(blue):
	"""账上的红字票是不是已把这张票挂的单逐张冲平：平了就没有要人定的。红字挂在退货单上的，照账本自带的“退的是哪张”算回原单。"""
	net = Counter()
	for name in [blue.name, *frappe.get_all("VAT Invoice", {"return_against": blue.name, "docstatus": 1, "invoice_status": ["!=", "已作废"]}, pluck="name")]:
		vat = frappe.get_doc("VAT Invoice", name)
		net[""] += cents(vat.allocated_before_cutover)
		for row in vat.allocations:
			net[frappe.db.get_value(row.reference_doctype, row.reference_name, "return_against") or row.reference_name] += cents(row.allocated_amount)
	return not any(net.values())


def _review(body, line, name, risk, restated, out):
	doc = frappe.get_doc("VAT Invoice", name)
	claim, facts, since = None, {}, str(doc.modified if restated else doc.creation)  # 补原件、补标签也动修改时间，不算新变化
	if risk:
		_keep_recorded_vat(body, doc.direction, doc, {"risk": risk}, ["risk"])
	if doc.is_return and not doc.return_against and doc.invoice_status != "已作废":
		if number := body["archive_blue_invoice_no"]:
			claim, facts["return_against"] = original_claim(doc, number), number
		else:
			facts["risk"] = "红字未核到原票"
	else:
		if doc.return_against:
			doc = frappe.get_doc("VAT Invoice", doc.return_against)
		if not doc.allocated_total and doc.invoice_status != "已红冲-部分":
			return
		left = room(doc)
		if left is None:
			claim, facts["risk"] = original_claim(doc, doc.invoice_no), "部分红冲还没有核到红字票"
		elif doc.allocated_total and not doc.is_return and (left < 0 or doc.invoice_status in ("已作废", "已红冲-全额") and not _offset(doc)):
			facts["risk"] = "作废或红冲后，挂的原单还没冲平，请核原单及付款"  # 不写是哪张触发的：蓝票红票是一件事，写了就开成两条
	if facts:
		diff = _keep_recorded_vat(body, doc.direction, doc, facts, list(facts), claim=claim, since=since)
		out["differs"].append({**line, "why": diff["diff"], "asked": True})


def _ours():
	"""我方有哪几个主体、各是什么税号：读账上的开票主体，没写税号的按同名公司档案。"""
	tax_ids = dict(frappe.get_all("Company", fields=["name", "tax_id"], as_list=True))
	try:
		return active_payers(frappe.get_all("Payer Entity", filters={"disabled": 0}, fields=["name", "tax_id"]), tax_ids)
	except ValueError as exc:
		frappe.throw(str(exc))


def _read(name, content):
	"""按票号、双方税号分票：只认打开就看到的那一页（一行一样货），按票号加起来。为什么不用一票一行那页：机票在那页的合计少了民航发展基金，和票面、实付对不上。"""
	from frappe.utils.xlsxutils import read_xlsx_file_from_attached_file

	try:
		sheet = read_xlsx_file_from_attached_file(fcontent=content)
	except (zipfile.BadZipFile, KeyError):
		frappe.throw(f"{name} 打不开，请用税局导出的原文件")
	rows = [["" if cell is None else str(cell).strip() for cell in row] for row in sheet]
	fields, found = [FIELD_OF.get(cell) for cell in rows[0]] if rows else [], {}
	for cells in rows[1:] if NEEDED <= set(fields) else ():
		row = frappe._dict((field, cell) for field, cell in zip(fields, cells) if field)
		if row.date and cells != rows[0]:  # 跳过合计和重复的列名
			row.amounts_listed = all(row[key].strip(", ") for key in ("net", "tax", "total"))
			for key in ("net", "tax", "total"):
				row[key] = Decimal(row[key].replace(",", "") or "0")
			row.seller_tax_id, row.buyer_tax_id = row.seller_tax_id.upper(), row.buyer_tax_id.upper()
			found.setdefault(("".join((row.number or row.old_number or "").split()), row.seller_tax_id, row.buyer_tax_id), []).append(row)
	if not found:
		frappe.throw(f"{name} 里没找到税局的发票清单，请在电子税务局“全量发票查询”里导出")
	return {key: _ticket(key[0], rows) for key, rows in found.items()}


def _ticket(number, rows):
	blue = {n for row in rows for n in BLUE_NO.findall(row.notes or "")}
	if len(blue) > 1 or len({(r.date, r.status, r.type, r.seller_name, r.buyer_name) for r in rows}) > 1:
		frappe.throw(f"票号 {number} 同一表内票面不一致，请核清后重送整批")
	rows[0].risk = next((r.risk for r in rows if r.risk and r.risk != "正常"), "")
	money = {key: sum(row[key] for row in rows) for key in ("net", "tax", "total")}
	return frappe._dict(rows[0], **money, number=number, date=rows[0].date[:10], blue_no=next(iter(blue), "") if money["total"] < 0 else "",
		zero_tax=all(r.amounts_listed and r.tax == 0 and r.net == r.total for r in rows),
		live=money["total"] > 0 and rows[0].status == "正常" and rows[0].risk in ("", "正常"),  # 红字、红冲、作废和税局标了疑点的只归档，不去占应收应付
		lines=[{"name": row.name, "spec": row.spec, "unit": row.unit, "quantity": row.quantity, "amount": row.net,
			"tax_amount": row.tax} for row in rows])
