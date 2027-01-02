"""改单规划：调用方只交“哪张单、改哪几栏”，怎么办由这里照现单定，交 ``ledger_apply`` 的执行器同一事务办完。

值班台改单和总管确认卡共用（``ledger_apply.page_apply`` 收到 ``{"op": "change", "row_key", "patch" | "void"}`` 时走这里）。
为什么在站内（#4768）：原来外部后台先把单和栏位定义读出去，自己判能不能改、怎么改，再交回来写，同一套判断两边各一份。
类型、必填、链接、状态、权限、版本冲突、提交后可改栏都由 Frappe 保存单据时自己核，这里只留它不管的几条：
哪些单不在这里改（系统设置、权限、底层流水）、栏名写错要说出来（原生保存不认识的栏会悄悄丢掉）、只读栏不许填、
已提交的单走哪条原生路最省事（提交后可改栏原地存；订单只改明细用“更新明细”；收付款只改核销用付款对账；其余作废＋修订）。
"""

import hashlib
import json
import re
from collections import defaultdict
from contextlib import contextmanager
from functools import partial
from html import escape

import frappe
from frappe.model import no_value_fields, table_fields
from frappe.utils import cast, cint, flt, now_datetime

from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import cents
from bizhub_erp.ledger_apply import (
	_CLOSABLE_CLOSED_STATUS, _PAIR, CARD_PAIR, EXPENSE, PAYMENT_ORDER_DOCTYPES, PAYMENT_REFERENCE_DOCTYPES,
	_attached_urls, _deposit_room, _fresh_key, _invoice_allocations, _same_field_value, bills_to_redo, booked_together, fixed_price, guard_document_rename, payment_balances,
)
from bizhub_erp.production_config import is_planned_status, production_profile
from bizhub_erp.same_one import MESSAGE
from bizhub_erp.stock_batch_rules import batch_label

_ = partial(frappe._, lang="zh")  # 栏名和单据名都是写给老板看的；接口账号的语言是英文，不点名就写成“Remarks”“Job Worker”（#4863）
DISCARDED = "已弃用"
SOURCE = "bizhub_source_message"  # 来源消息：页面上只读，挂错了从这里改，改了谁改的自带修改记录里有
MAX_STEPS = 6  # 防一次请求失控批量改账
_ALLOCATIONS = {"payment_allocations": ("Receive", "Customer", "Sales Invoice", "销售单"),
	"purchase_payment_allocations": ("Pay", "Supplier", "Purchase Invoice", "应付单")}
_EDIT_KEYS = frozenset({*_ALLOCATIONS, "mode_of_payment", "order_lines", "separate_delivery_confirmation", "fields", "rows", "status", "docstatus", "rename_to", "merge_into", "files"})
_CREATE_KEYS = frozenset({"doctype", "fields", "tables", "submit", "from", "only", "offset", "split_batch"})
_SHAPES = {**dict.fromkeys(_ALLOCATIONS, list), "order_lines": dict, "separate_delivery_confirmation": dict, "fields": dict, "tables": dict, "from": dict, "offset": dict, "split_batch": dict, "rows": list, "files": list}
# 账号、权限、脚本、工作流、邮件、网站、人事、工资，以及公司、科目、底层流水、值班待办：要改由所有者在运维会话亲口说，不在改单口里办。
_DENIED_MODULES = frozenset({"Core", "Custom", "Integrations", "Desk", "Workflow", "Email", "Website", "HR", "Payroll"})
_DENIED_DOCTYPES = frozenset({
	"Company", "Employee", "ToDo", "Email Account", "Email Domain", "GL Entry", "Stock Ledger Entry", "Payment Ledger Entry",
	"Account", "Fiscal Year", "Accounting Period", "Currency Exchange", "Version", "Access Log", "Activity Log",
	"Repost Item Valuation",
})
_NOTIFICATION_FIELDS = frozenset({"enabled", "days_in_advance"})  # 提醒规则只许启停和改提前天数
_SYSTEM_FIELDS = frozenset({
	"name", "owner", "creation", "modified", "modified_by", "docstatus", "idx", "amended_from", "parent",
	"parentfield", "parenttype", "doctype", "naming_series", "bizhub_source_key",
})
_COPY_SKIP = _SYSTEM_FIELDS - {"doctype", "naming_series", "bizhub_source_key"}
_ORDER_DATE = {"Sales Order": "delivery_date", "Purchase Order": "schedule_date"}
_ORDER_FIELDS = frozenset({"fg_item_qty", "qty", "rate", "uom", "conversion_factor", "description"})


@contextmanager
def step_errors(number=None):
	"""几步一次办时报错说清是第几步；执行阶段不给步号，取执行器正在办的那一步。"""
	try:
		yield
	except frappe.ValidationError as exc:
		if not (number := number or frappe.flags.bizhub_change_step):
			raise
		messages = [item for item in frappe.get_message_log() if item.get("raise_exception")]
		message = (messages[-1].get("message") if messages else "") or str(exc)
		frappe.clear_messages()
		frappe.throw(f"第 {number} 步：{message}", type(exc))


def digest(value) -> str:
	return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def plan(steps: list, *, actor="", reason="", caller=None, tax_invoice=None, bill_terms: dict | None = None) -> dict:
	"""返回 ``actions``（交执行器）、``changes``（改前改后，给人看）、``expect``（预览指纹：内容或单据版本变了就对不上）、
	``documents``（每步办完是哪张单，修订和新建的写 ``$sN``，执行完换成单号）。已经是要的样子的步不出动作。

	时间线那句只写给人看的：为什么、改了哪几栏；谁说的、凭哪几条来源记在账本自带的修改记录里（``said_by``）。
	为什么：以前全写在正文里，老板点开一张回库单看到的是“建完即提交 是；重放键 8435771d…”（#4863）。"""
	if not caller and len(steps) > MAX_STEPS:
		frappe.throw(f"一次最多 {MAX_STEPS} 步，多了分几次办")
	why, many = f"{reason.strip().rstrip('。；')}。" if reason.strip() else "", len(steps) > 1
	actions, changes, versions, documents, bills = [], [], {}, [], []
	if tax_invoice:
		from bizhub_erp.tax_list import verify_invoice
		versions["VAT Invoice"] = verify_invoice(tax_invoice, steps)
		changes.append(_shown("凭增值税发票", None, tax_invoice[-1]))
	for number, step in enumerate(steps, 1):
		if caller and step.get("op") != "change":  # 读单夹带的建档、收款等原位保留，不拆事务。
			if caller == "money" and step.get("op") == "replace_payment":
				actions.append(_backup(frappe.get_doc("Payment Entry", step["name"], for_update=True)))
				step["doc"]["amended_from"] = step["name"]
				for kind, name in (("Payment Entry", step["name"]), *step["spent"]):
					actions.append({"op": "cancel", "doctype": kind, "name": name})
			else:
				actions.append(step)
			continue
		with step_errors(number if many else None):
			if caller:
				if not step.get("doctype") or not step.get("name") or "row_key" in step:
					frappe.throw("请指明要改的单据类型和单号")
				patch, row_key, ref, why = {}, f"{step['doctype']}:{step['name']}", step.get("ref"), step.get("note", "来源消息已撤回")
			else:
				ref = f"s{number}"
				patch, row_key = step.get("patch") or {}, str(step.get("row_key") or "").strip()
				allowed = _EDIT_KEYS if row_key else _CREATE_KEYS
				if not isinstance(patch, dict) or bool(patch) == bool(step.get("void")) or not row_key and not patch:
					frappe.throw("改单写 row_key 和 patch，作废写 row_key 和 void: true，新建只写 patch")
				if unknown := set(patch) - allowed:
					frappe.throw(f"patch 里不认识 {'、'.join(sorted(unknown))}，只能写 {'、'.join(sorted(allowed))}")
				for name in _SHAPES.keys() & patch.keys():
					if not isinstance(patch[name], _SHAPES[name]) or not all(isinstance(row, dict) for row in patch[name] if _SHAPES[name] is list):
						frappe.throw(f"{name} 要写成" + ("清单，每行 {row: 明细行号, 栏名: 新值}" if _SHAPES[name] is list else " {栏名: 值}"))
				patch = {**patch, **({"rows": [{**row, "reference_name": _made(documents, row.get("reference_doctype"), row["reference_name"])} if str(row.get("reference_name")).startswith("$") else row
					for row in patch["rows"]]} if patch.get("rows") else {})}   # 收付款挂到前面那步刚开的单上
				if not row_key:
					_keep_linked(patch, [one.get("patch") or {} for one in steps[:number - 1]])
				key = digest([tax_invoice[-1], steps, number] if tax_invoice else [steps, number] if many else patch)[:24]
				if _paid_expense(patch, [one.get("patch") or {} for one in steps[number:]], number):
					key = EXPENSE[1:] + key
				goods = _goods_step(row_key, patch)
				billed = patch.get("only") == "goods" or any((one.get("patch") or {}).get("doctype") in ("Sales Invoice", "Purchase Invoice")
					and (one["patch"].get("from") or {}).get("name") == f"${number}" for one in steps[number:])
				opens = goods and not billed
				if opens and not row_key:
					key = CARD_PAIR.rpartition("erpnext_document:")[2] + key
			target, part, shown = (_change(row_key, patch, ref, why, versions, by_evidence=actor.startswith("agent_by_evidence:"),
				selected=step if caller else None, personal=caller == "page", actor=actor) if row_key else _create(patch, ref, why, key, documents))
			if caller:
				changes += shown
				actions += part
				continue
			if part and step.get("versions") is not None:
				# 从打开面板到首次预览也不能静默换单。付款的同记费用由钩子撤，仍须和看到的范围一致。
				if not row_key or many or frappe.db.get_value(target[0], row_key.partition(":")[2], "docstatus") != 1:
					frappe.throw("原单已变化，请重新打开并预览")
				if step.get("void") and target[0] == "Payment Entry":
					versions.update({f"{x.doctype}:{x.name}": str(x.modified) for x in booked_together(frappe.get_doc(*target))})
				if step["versions"] != ({k: v for k, v in versions.items() if not k.startswith("@")} if step.get("void") else {row_key: versions.get(row_key)}):
					frappe.throw("原单或一起记的单已变化，请重新打开并预览")
			documents.append(target)
			if opens and part:
				able = frappe.has_permission(_PAIR[goods][0], "submit")
				bills += [(number, target)] if able else []
				do, how = ("减", "减在原来那张上；没开过的、早减过的不减") if _goods_back(row_key, patch) else ("开", "照这张货单当场开；白送的、早开过的不开")
				shown.append(_shown(f"跟着{do}{_(_PAIR[goods][0])}", None, how if able else f"你的账号{do}不了，这次只记货，请会计补{do}"))
			actions += [dict(action, step=number) for action in part]
			about = _about(frappe.get_doc(*map(str.strip, row_key.removeprefix("erpnext.document:").split(":", 1)))) if row_key else ""
			about = "" if any(row["label"] == about for row in shown) else about   # 作废的那行自己写着是哪张
			changes += [*([_shown(f"第 {number} 步", None, about) | {"ref": None}] if many and about and shown else []), *(dict(
				row, label=(f"第 {number} 步 " if many else "") + row["label"], **({} if row_key else {"ref": f"s{number}"})) for row in shown)]
	if caller:
		return _batch_plan(actions, versions, changes, caller)
	# 应收应付放在最后开：同一张卡里后面几步收的钱、开的票，这时都在账上了，能抵的抵、不重开。
	actions += [{"op": "bill_goods", "ref": f"s{number}b", "doctype": doctype, "name": name, "step": number, "spot": True, **({"doc": bill_terms} if bill_terms and doctype == "Delivery Note" else {}),
		"note": escape(f"{why}照{_(doctype)}当场开", quote=False)} for number, (doctype, name) in bills]
	gone = {step.get("row_key") for step in steps if step.get("void")}
	changes = [{key: row[key] for key in ("field", "label", "before", "after", "ref", "bill", "said") if key in row} for row in changes if not row.get("kept") or not gone.issuperset(row["kept"])]
	return {"actions": actions, "changes": changes, "expect": digest([steps, versions, changes])[:32],
		"documents": [*({"doctype": doctype, "name": str(name)} for doctype, name in documents),
			*({"doctype": _PAIR[doctype][0], "name": f"$s{number}b", "bills": number} for number, (doctype, _name) in bills)], "about": "" if many else about}


def _batch_plan(actions, versions, changes, caller):
	"""混合建单里的原单同样在这一事务锁住。原生收发货、税票和按行结清仍各按自己的业务规则执行。"""
	from bizhub_erp.ledger_apply import LINK_OPS, ORDER_OPS

	touched, edits = {}, []
	for action in actions:
		op, kind, name = (action.get(k) for k in ("op", "doctype", "name"))
		if not kind or not isinstance(name, str) or not name or name.startswith("$") or op not in (
			"set", "edit", "revise", "cancel", "vat_allocations", "vat_face_lines", "production_cancel_plan",
			"production_upsert", *LINK_OPS, *ORDER_OPS):
			continue
		if op == "production_upsert" and action.get("mode") != "set":
			continue
		key = f"{kind}:{name}"
		if key not in touched:
			if op == "set" and not action.get("expected_modified") and not frappe.db.exists(kind, name):
				continue  # 同批先建的档案，按动作顺序由保存处核对。
			doc = touched[key] = frappe.get_doc(kind, name, for_update=True)
			versions[key] = str(doc.modified)
		doc = touched[key]
		expected = action.get("expected_modified") or action.get("modified")
		if expected and str(expected) != str(doc.modified) and doc.docstatus != 2:
			frappe.throw(f"{name} 已变化，请重新预览")
		if op in LINK_OPS:
			frappe.has_permission("Payment Reconciliation", "write", throw=True)
		if caller == "money":
			doc.check_permission("cancel" if op in ("cancel", "revise") else "write")
			if op in ("cancel", "revise") and doc.docstatus == 1:
				changes.extend(_undone(doc))
		if kind == "Payment Entry":
			_payment_versions(doc, action.get("allocations") or (), versions)
		if op in ("cancel", "revise", *LINK_OPS):
			versions[f"@files:{key}"] = sorted(filter(None, _attached_urls(kind, name)))
		if kind == "VAT Invoice":
			rows = action.get("allocations")
			if rows is not None:
				changes.extend(_booked(doc.allocations, rows))
			for row in (*doc.allocations, *(rows or ())):
				dt, number = row.get("reference_doctype"), row.get("reference_name")
				if number and not number.startswith("$"):
					versions[f"@{dt}:{number}"] = str(frappe.db.get_value(dt, number, "modified", for_update=True))
		edits.append({k: v for k, v in action.items() if k not in ("note", "attachments", "sources", "step")})
	if not versions:
		return {"actions": actions}
	for action in actions:
		if action.get("op") == "verify" and action.get("payment_references") is not None and (doc := touched.get(f"Payment Entry:{action['name']}")):
			changes += _booked(doc.references, action["payment_references"])
		if action.get("op") == "submit" and (body := action.get("doc")) and body.get("amended_from"):
			old = touched.get(f"{action.get('doctype')}:{body['amended_from']}")
			if old and old.doctype == "Payment Entry":
				_payment_versions(old, body.get("references") or (), versions)
				fields = {k: body[k] for k in ("party", "paid_amount", "posting_date", "mode_of_payment", "reference_no", "payer_entity") if k in body}
				changes += _cells(old, _changed(old, fields, creating=True), [])
				actions.append({"op": "verify", "doctype": old.doctype, "name": "$" + action["ref"], "fields": {**fields, "docstatus": 1}})
				changes += _booked(old.references, body.get("references") or ())
			edits.append(body)
	return {"actions": actions, "changes": changes, "targets": list(touched), "expect": digest([versions, edits, changes])[:32]}


def execute_batch(request, *, caller):
	from bizhub_erp.ledger_apply import _in_write_gate, _snapshot_file, execute

	planned = plan(request.get("actions") or [], caller=caller)
	actions = planned.pop("actions")
	if not request.get("preview") and (request.get("expect") is not None or caller == "money" and planned and not _in_write_gate.get()):
		if (request.get("expect") or "") != planned.get("expect", ""):
			frappe.throw("原单或连带单据已变化，请重新预览")
	if caller == "money":
		for action in actions:
			if action.get("op") == "attach" and action.get("file_name") and not action.get("attachments"):
				_snapshot_file(action, frappe.get_doc(action["doctype"], action["name"]), request["files"])
	return {**execute({**request, "actions": actions}), **planned}


def _goods_step(row_key, patch) -> str:
	"""这一步记成一张要开应收应付的发货单、收货单，或照原货单退的货（减应收应付）：新建并提交、提交草稿，回单据类型。从发票生成的不算。"""
	if row_key:
		doctype, _sep, name = row_key.removeprefix("erpnext.document:").partition(":")
		return doctype if doctype in _PAIR and cint(patch.get("docstatus")) == 1 and frappe.db.get_value(doctype, name.strip(), "docstatus") == 0 else ""
	doctype, source = patch.get("doctype"), (patch.get("from") or {}).get("doctype")
	return doctype if doctype in _PAIR and patch.get("submit") is not False and source != _PAIR[doctype][0] and (source == doctype or not cint((patch.get("fields") or {}).get("is_return"))) else ""


def _goods_back(row_key, patch) -> bool:
	"""上面那一步是不是退货。"""
	if row_key:
		return bool(frappe.db.get_value(*map(str.strip, row_key.removeprefix("erpnext.document:").split(":", 1)), "is_return"))
	return patch["doctype"] == (patch.get("from") or {}).get("doctype")


def like_booked(doc) -> list:
	"""新建的单，账上像是记过的，在卡上说一声；看清了由点的人定，不拦（同录入页核对草稿）。认单只问 ``same_one``。
	为什么：总管的卡直接建单，不经过共用入口那道查重；群里先记过一笔，他再说一遍就记两遍（#5281）。"""
	from bizhub_erp.same_one import BOOKS, _written, same_one
	from bizhub_erp.shipment_business import WAYBILL_FIELDS

	if doc.doctype not in ("Payment Entry", "Delivery Note", "Purchase Receipt", "Sales Order", "Purchase Order") or doc.docstatus != 1 or doc.get("payment_type") == "Internal Transfer":
		return []
	party, day, number = BOOKS[doc.doctype]
	where = {field: doc.get(field) for field in ("company", "is_return", "payment_type", "party_type") if doc.meta.has_field(field)}
	seen = same_one({"doctype": doc.doctype, "name": doc.name, "days": 3, "redo": True, "where": where, "rows": [{
		"party": doc.get(party), "day": str(doc.get(day)), "number": _written(number, doc.get(number)) if number and not doc.get("return_against") else None,   # 退货单上的号是账本从原单抄来的
		 "waybill": doc.get(WAYBILL_FIELDS.get(doc.doctype) or ""), "against": doc.get("return_against"),
		**({"amount": doc.base_paid_amount} if doc.doctype == "Payment Entry" else {"goods": [row.as_dict() for row in doc.items]})}]})
	return [_shown("账上像是有了", None, f"{'、'.join(dict.fromkeys(_about(frappe.get_doc(seen.get('doctype') or doc.doctype, name)) for name in seen['names']))}，先看是不是同一笔，是就别点")] if seen["names"] else []


def _made(documents, doctype, name) -> str:
	"""``$序号`` 指前面第几步办出来的那张单，换成执行时认的 ``$s序号``。"""
	number = cint(name[1:])
	if not 1 <= number <= len(documents) or documents[number - 1][0] != doctype:
		frappe.throw(f"{name} 要指前面办出{_(doctype)}的那一步")
	return documents[number - 1][1]


def _paid_expense(patch, after, number) -> bool:
	"""这一步记的是一行没有货品、没有票号的费用，后面有一步就是付它：来源键写明是付款带出来的，付款作废时跟着作废（#5047）。"""
	tables = patch.get("tables") or {}
	return (patch.get("doctype") == "Purchase Invoice" and not patch.get("from") and not (patch.get("fields") or {}).get("bill_no")
		and [bool(row.get("item_code")) for row in tables.get("items") or ()] == [False] and not tables.get("taxes")
		and any(one.get("doctype") == "Payment Entry" and (one.get("from") or {}).get("name") == f"${number}" for one in after))


def _keep_linked(patch, before) -> None:
	"""同一张卡里的货单和应收应付是同一家、同一样货，就要用账本自带的“从货单生成”，两张自己挂好；各抄各的退回去重写。

	为什么：各建各的，账本认不出这批货开过单，首页一直写“货已发，还没开销售单”，老板会以为还有一笔没收（#5068）。
	不替人断定是哪一批：发 100 只开 60、新发一批又补以前那批的票都是常事，几种写法都给出来。"""
	def goods_of(one):
		if source := one.get("from"):   # 从订单生成的那步没写客户和明细，看它来源那张
			doc = None if source["name"].startswith("$") else frappe.get_doc(source["doctype"], source["name"])
			return {(doc.get("customer") or doc.get("supplier"), row.item_code) for row in doc.items} if doc else goods_of(before[cint(source["name"][1:]) - 1])
		party = one.get("fields") or {}
		return {(party.get("customer") or party.get("supplier"), row.get("item_code")) for row in (one.get("tables") or {}).get("items") or ()}
	for goods, (bill, *_links) in _PAIR.items():
		if not patch.get("from") and any({patch.get("doctype"), one.get("doctype")} == {goods, bill} and goods_of(patch) & goods_of(one) for one in before):
			frappe.throw(f"这张卡里有同一家、同一样货的{_(goods)}，{_(bill)}要从{_(goods)}生成，不各抄各的。先写{_(goods)}那步，再看开的是哪一批：就是这一批、数量也一样，写 "
				f'"from": {{"doctype": "{goods}", "name": "$货单是第几步"}}，日期写进 fields；只开一部分，再加 "tables": {{"items": [{{"row": "货品编码，同一样货有几行的写批号", "qty": 开几个}}]}}，'
				f'不开的行写 "_delete": true；以前那批，name 写以前那张{_(goods)}的单号，以前没记过货的另出一张卡；认不准是哪一批，先问一句，不替他定')


def _shown(label, before, after) -> dict:
	return {"field": label, "label": label, "before": before, "after": after}


def _label(row) -> str:
	return re.sub(r"（[\w.]+）$", "", re.sub(r"^明细 \w+ (?=补?第)", "", row["label"]), flags=re.ASCII)


def _text(changes) -> str:
	"""时间线里“改了什么”：栏名后面括号里的英文栏名、明细表名和行号编码是给调用方核对用的，不写给人看。"""
	return "；".join(_label(row) + " "
		+ ("" if row["before"] is None else f"{row['before'] if row['before'] != '' else '空'}→")
		+ str("空" if row["after"] in (None, "") else row["after"]) for row in changes)


def _about(doc) -> str:
	"""这张单怎么跟人说：哪天、谁家、什么单；生产轮次照车间的叫法写“A01-01 这一炉”，排了还没开的写“901 炉的计划”。不写单号和英文单据名，老板认不出。"""
	if doc.get("run_no") and doc.get("workstation"):
		words = production_profile()
		station, planned = words["terms"]["station"], doc.run_no.startswith(words["keys"]["plan_run_no_prefix"])
		return f"{doc.workstation} {station}的计划" if planned else f"{doc.run_no}-{doc.workstation} 这一{station}"
	who = doc.get("customer_name") or doc.get("supplier_name") or doc.get("party_name") or _(batch_label(doc.get_title()).partition("@")[0], context="Stock Entry Type")
	who = "" if who == doc.name and doc.meta.is_submittable else re.sub(" - [A-Z]+$", "", who)
	return " ".join(filter(None, (str(doc.get("posting_date") or doc.get("transaction_date") or ""), who, "货品" if doc.doctype == "Item" else _(doc.doctype))))


def moved(before=None):
	"""库存和欠款各变多少，写给点确认的人看。试办前不带参数看一遍，试办后带着那份再看一遍，差多少写多少，连带改到的单也算在里面。
	不写变完剩多少：别人同时在开单，剩多少会变。只有一个仓有过货的不写仓库。欠款过了零就是预收、预付，分开说：退定金不能写成“他多欠我们”。"""
	now = {**{(item, *place): flt(qty) for item, *place, qty in frappe.get_all("Bin", fields=["item_code", "warehouse", "stock_uom", "actual_qty"], as_list=True)},
		**{(party, kind, side, sign): max(flt(owed) * sign, 0) for sign in (1, -1) for party, kind, side, owed in frappe.get_all("Payment Ledger Entry", filters={"delinked": 0},
			group_by="party, party_type, account_type", fields=["party", "party_type", "account_type", {"SUM": "amount"}], as_list=True)}}
	rows, alone = [], len({key[1] for key in now if len(key) == 3}) < 2
	for key in dict.fromkeys((*before, *now)) if before is not None else ():
		if change := flt(now.get(key, 0) - before.get(key, 0), 6):
			way, number, stock = "多" if change > 0 else "少", f"{abs(change):,.12g}", len(key) == 3
			name = frappe.db.get_value(*(("Item", key[0], "item_name") if stock else (key[1], key[0], f"{frappe.scrub(key[1])}_name"))) or key[0]
			where = f"（{frappe.db.get_value('Warehouse', key[1], 'warehouse_name')}）" if stock and not alone else ""
			rows.append(_shown(f"库存 {name}{where}", None, f"{way} {number} {_(key[2], context='UOM')}") if stock else
				_shown((f"{name}欠我们的" if key[3] > 0 else f"预收{name}的") if key[2] == "Receivable" else f"我们欠{name}的" if key[3] > 0 else f"预付{name}的",
					None, f"{way}{'欠' if key[3] > 0 else ''} {number} 元"))
	return now if before is None else rows


def brief(doc) -> list:
	"""新建的单先给老板看：给谁、什么货几个乘多少钱，照试办出来的真单取；库存和欠款各变多少见 ``moved``。手工凭证照借贷各写一行；说不成的回空，照旧列各栏。"""
	number, back, unit = "{:,.10g}".format, -1 if doc.get("is_return") else 1, lambda code: "元" if code in (None, "", "CNY") else code
	if not doc.meta.is_submittable:   # 价目表要紧的是给谁、多少钱，不能只写个名字
		return [_shown(f"新建{_(doc.doctype)}".replace("物料", "货品"), None, doc.get_title()),
			*(_shown(_(kind), None, _(frappe.get_doc(kind, name).get_title())) for kind in ("Price List", "Customer", "Supplier") if (name := doc.get(frappe.scrub(kind)))),
			*(_shown(_(field.label), None, f"{number(doc.get(field.fieldname))} {unit(doc.get('currency'))}" + (f"/{_(doc.uom, context='UOM')}" if doc.get("uom") else ""))
				for field in doc.meta.fields if field.in_list_view and field.fieldtype == "Currency")]
	who, stock = doc.get("customer_name") or doc.get("supplier_name") or doc.get("party_name"), {"Stock Entry": "货品", "Stock Reconciliation": "实有"}.get(doc.doctype)
	goods = [_shown(stock or "货品", None, ("退回 " if back < 0 else "") + f"{row.item_name} {batch_label(row.get('batch_no'), row.item_code).partition('@')[0]}".strip()
		+ f" {number(flt(row.qty) * back)} {_(row.get('uom') or row.get('stock_uom'), context='UOM')}"
		+ (f" × {number(row.rate)} = {number(row.amount * back)} {unit(doc.get('currency'))}" if flt(row.get("rate")) else "")) for row in doc.get("items") or () if row.get("item_name")]
	if goods and flt(doc.get("grand_total"), 2) not in (0, flt(doc.items[0].get("amount"), 2)):
		goods.append(_shown("合计", None, f"{number(doc.grand_total * back)} {unit(doc.get('currency'))}"))
	booked = [_shown("借" if flt(row.debit) else "贷", None, row.account + (f"（{frappe.get_doc(row.party_type, row.party).get_title()}）" if row.party else "") + f" {number(flt(row.debit) or flt(row.credit))} 元")
		for row in (doc.accounts if doc.doctype == "Journal Entry" else ())]
	way = doc.get("payment_type") or doc.get("is_pos") and ("Receive", "Pay")[back < 0] or doc.get("is_paid") and ("Pay", "Receive")[back < 0]   # 退货退的钱反过来
	if not way and not booked and not (goods and (who or stock)):
		return []
	places = " → ".join(filter(None, (*map(doc.get, {"Receive": ("paid_to",), "Pay": ("paid_from",)}.get(way, ("paid_from", "paid_to"))), doc.get("cash_bank_account"), *(row.account for row in doc.get("payments") or ()))))
	side, coin = ("received_amount", "paid_to_account_currency") if doc.get("payment_type") == "Receive" else ("paid_amount", "paid_from_account_currency")
	return [{**row, "doc": (_(doc.doctype), who)} for row in (
		*([_shown(_(doc.get("party_type") or doc.get("quotation_to") or ("Customer" if doc.get("customer") else "Supplier")), None, who)] if who else []),
		*([_shown("移动类型", None, _(doc.stock_entry_type, context="Stock Entry Type"))] if doc.get("stock_entry_type") else []),
		*(_shown(_(doc.meta.get_label(key)), None, str(doc.get(key))) for key in ("posting_date", "transaction_date", "delivery_date", "schedule_date")
			if doc.get(key) and str(doc.get(key)) != frappe.utils.today()), *goods, *booked,
		*([_shown({"Receive": "收到", "Pay": "付出"}.get(way, "转账"), None, f"{number(flt(doc.get(side)) * back)} {unit(doc.get(coin) or doc.get('currency'))}，{places}")] if way else []),
		*([] if doc.docstatus else [_shown("先存草稿", None, "还没入账，库存和欠款没动")]))]


def for_people(changes, made) -> list:
	"""确认卡给老板看的样子：先列 ``brief`` 那几样，几步说同一件只说一遍，其余带 ``more`` 收进“看明细”；去掉英文栏名和公司代号。原样那份留给指纹、时间线和值班台。"""
	split = len({tuple(row["after"] for row in rows if row["label"] == "货品") for rows in made.values()} - {()}) > 1   # 发的和开的不一样多，写明哪个是哪个
	told, nth = {}, defaultdict(int)   # 货单和照它开的票说的是同一件；同一种单里又出现一样的是另一笔，照列
	for row in (row for rows in made.values() for row in rows):
		kind, who = row.pop("doc", ("", ""))
		one = (kind if split and row["label"] == "货品" else row["label"], who, row["after"])
		nth[kind, one] += 1
		told[*one, nth[kind, one]] = _shown(one[0], None, row["after"]) | {"ref": None}
	changes = [*told.values(), *(dict(row, more=bool(
		made.get(row.get("ref")) or row["after"] != "否" and re.search("(单据类型|（company）|建完即提交)$", row["label"]))) for row in changes)]
	same = {(row["before"], row["after"]) for row in changes if row["label"].endswith("（paid_amount）")}   # 同一个数账本分几栏记的，只说一遍
	changes = [row for row in changes if not (row["label"].endswith("（received_amount）") and (row["before"], row["after"]) in same
		or row["label"].endswith("（allocated_amount）") and any("bill" in one for one in changes))]
	for row in [row for row in changes if "ref" not in row]:   # 改旧单的。备注这类长话只在后面接了一句的，只写接的那句，旧话不重放
		row["label"], before = re.sub(r"^第 \d+ 步 ", "", row["label"]).replace("付款金额（paid_amount）", "收付金额"), "" if row["before"] is None else row["before"]
		if bill := row.pop("bill", None):
			row["label"] = f"挂在 {_about(frappe.get_doc(*bill))}"
		added = str(row["after"])[len(str(before)):] if before and str(row["after"]).startswith(str(before)) else ""
		row.update({"before": None, "after": f"原来的不动，后面加上：{added.strip()}"} if added.startswith("\n") or added and len(str(before)) > 20 else {"before": before})
	code = re.compile(f" - (?:{'|'.join(map(re.escape, frappe.get_all('Company', pluck='abbr')))})(?![A-Za-z0-9-])")
	changes = [{**row, "after": row.pop("said", row["after"])} for row in changes]
	return [{**row, "label": re.sub(r"\$s(\d+)", r"在第 \1 步那张上", re.sub(r"（[\w.]+）$", "", re.sub(r"明细 \w+ (?=补?第)", "明细", row["label"]), flags=re.ASCII)),
		**{side: code.sub("", row[side]) if isinstance(row[side], str) else row[side] for side in ("before", "after")}} for row in changes]


def _cells(doc, header, edits) -> list:
	return [{**_shown(f"{_(doc.meta.get_label(key))}（{key}）", doc.get(key), value), "cell": (key, None)} for key, value in header.items()] + [
		{**_shown(f"明细 {row.parentfield} 第 {row.idx} 行 {_(row.meta.get_label(key))}（{key}）", row.get(key), value), "cell": (key, row)}
		for row, values in edits for key, value in values.items()]


def _first(doctype, name):
	while up := name and frappe.db.get_value(doctype, name, "amended_from"):
		name = up
	return name


def _booked(before, after) -> list:
	"""收付款、税票挂在哪几张单、各多少，按最早那张原单说：行号一改挂就变，单号一修订就变，都认不回老板定过的那一笔。"""
	sums, kinds = ({}, {}), {}
	for side, rows in zip(sums, (before, after)):
		for row in rows:
			name = _first(row.get("reference_doctype"), row.get("reference_name"))
			side[name], kinds[name] = flt(side.get(name, 0) + flt(row.get("allocated_amount")), 2), row.get("reference_doctype")
	return [_shown(f"挂 {name}", sums[0].get(name) or "", sums[1].get(name) or "") | ({"bill": [kinds[name], name]} if name and not name.startswith("$") else {})
		for name in dict.fromkeys((*sums[0], *sums[1])) if sums[0].get(name, 0) != sums[1].get(name, 0)]


def dedicated_change(doc, actor, header=None, booked=None) -> str:
	"""收付款、税票几个专用入口改单：和通用改单同一处核“老板定的不许凭原件改回”，返回同一句“改了什么”写进时间线。

	为什么：原来专用入口不核，时间线也只有理由、看不出改了哪个数，从一个口改定的，换个口就能改回去（#5043）。"""
	header = {key: value for key, value in (header or {}).items() if doc.meta.has_field(key) and key not in ("bizhub_source_key", "set_posting_time")}
	shown = _cells(doc, _changed(doc, header, creating=True), [])
	if booked is not None:
		shown += _booked(doc.get("references") or doc.get("allocations") or (), booked)
	if actor.startswith("agent_by_evidence:"):
		_keep_owner_said(doc, shown)
	return _text(shown)


# 修改记录“因哪张单而改”那一格指到这几样的，是老板定的：他说这句话的留言；以前写的指老板这个角色，更早的指他说话的那条待办。
# 只有 ``said_by`` 照他的话写时才指过去，凭原件、别人提的一律不指；认的只有 ``_keep_owner_said``、``_last_change``。写和认都用这一份。
_OWNER_SAID = ("Comment", "Role", "ToDo")


def said_by(actor, why, *, note="", matter="") -> dict:
	"""这次改单是谁说的、因哪件事，写进账本自带修改记录的“因哪张单而改”（``tell_why``）。老板的话指到他那条留言：在待办下回的就是那条，
	不在待办下说的用 ``note``，这次头一句时间线留言落成这个名字，没有留言的指老板这个角色；凭原件、别人提的只写依据。页面上本人改的不用写，记录上就是他。
	``matter``：分几次办的同一件事，写头一次办完的那张（单据类型:单号），后面几次指到同一处。它只管公司动态合不合成一条，不拦正事：
	找不到、是别家公司的、不是业务单据的当没写；头一张不是照他那句话办的，就只记这一次自己的。
	为什么：原来另在留言里藏记号、靠认字找谁改的，账本后台改的认不出（所有者 12-27“一件事只有一份数据”，#5043）。"""
	from erpnext import get_default_company

	from bizhub_erp.attention_board import OWNER_ROLE

	who, _sep, trace = (actor or "").partition("；")
	doctype, _sep, name = (part.strip() for part in matter.removeprefix("erpnext.document:").partition(":"))
	doctype = name and frappe.db.get_value("DocType", {"name": doctype, "issingle": 0, "istable": 0, "is_virtual": 0, "module": ["not in", list(_DENIED_MODULES)]})
	name, ours = doctype and frappe.db.exists(doctype, name), get_default_company()
	at = (doctype, name) if name and (frappe.get_doc(doctype, name).get("company") or ours) == ours else ()
	if who.startswith("owner_via_agent:"):
		told = [json.loads(data).get("updater_reference") or {} for data in frappe.get_all("Version", order_by="creation desc", pluck="data",
			filters={"ref_doctype": at[0], "docname": at[1]})] if at else ()
		said = frappe.db.get_value("Comment", {"name": who.rpartition(":")[2], "reference_doctype": "ToDo"})
		at = ("Comment", said) if said else next(((one["doctype"], one["docname"]) for one in told if one.get("doctype") in _OWNER_SAID and one["doctype"] != "Role"),
			("Comment", note) if note else ("Role", OWNER_ROLE))
	return {"label": trace or why or "同一件事", **dict(zip(("doctype", "docname"), at))} if who or at else {}


def tell_why(version, method=None) -> None:
	"""自带修改记录“因哪张单而改”那一格，已经指到单的不动，没指到的在这里补：``said_by`` 说了指哪儿就指哪儿；接口在办哪条消息
	（请求头 ``X-BizHub-Source``）就指那条消息；一次办几张的，后面几张指头一张。公司动态照这一格合成一条（``company_activity.one_matter``）。"""
	from bizhub_erp.api import api_token_call
	from bizhub_erp.company_activity import message_source

	data, why, me = json.loads(version.data), frappe.flags.updater_reference, (version.ref_doctype, version.docname)
	told, at = data.get("updater_reference") or {}, None
	if told.get("docname"):
		return
	told = {**(why or {}), **told}
	if not told.get("docname"):
		meta, source = frappe.get_meta(me[0]), api_token_call() and message_source({"bizhub_source": frappe.get_request_header("X-BizHub-Source")})
		if source and (letter := frappe.db.get_value("Communication", {"bizhub_source_key": source})):
			at, also = ("Communication", letter), "原消息"
		elif why is not None:
			if not (frappe.flags.bizhub_first_changed or meta.istable or meta.module in _DENIED_MODULES
					or any(cell[0] == "docstatus" and cell[2] == 2 for cell in data.get("changed") or ())):
				frappe.flags.bizhub_first_changed = me
			at, also = frappe.flags.bizhub_first_changed, "同一次办的"
		if at and at != me:
			told.update(doctype=at[0], docname=at[1], label=told.get("label") or also)
	if told:
		version.data = frappe.as_json({**data, "updater_reference": told}, indent=None)


def note_unlinked(doc, method=None) -> None:
	"""自带的“撤销核销”直接改库、不写修改记录：撤了哪几笔，照自带的样子补一条，不然“老板撤下的”查不到；经谁的手、在哪撤都走这里。"""
	frappe.get_doc({"doctype": "Version", "ref_doctype": doc.voucher_type, "docname": doc.voucher_no, "data": frappe.as_json({
		"changed": [], "added": [], "row_changed": [], "removed": [["references", row.as_dict()] for row in doc.allocations]}, indent=None)}).insert(ignore_permissions=True)


def _last_change(doc, key, row):
	"""这一栏现在的数是哪条自带修改记录改成的：这张单自己的没有，就看它修订前的那张。订单行的记在那一行名下（自带“更新明细”逐行存）。"""
	mine, data = row or doc, {}
	booked = {line.name: line for line in doc.get("references") or doc.get("allocations") or ()} if key.startswith("挂 ") else {}
	for note in frappe.get_all("Version", filters={"ref_doctype": ["in", [doc.doctype, mine.doctype]], "docname": ["in", [doc.name, mine.name]]},
			fields=["owner", "creation", "docname", "data"], order_by="creation desc"):
		data = json.loads(note.data)
		note.why = data.get("updater_reference") or {}
		rows = data.get("row_changed") or ()
		if not key.startswith("挂 "):
			cells = data.get("changed") or () if note.docname == mine.name else [
				cell for _table, _idx, name, changed in rows if name == mine.name for cell in changed]
		elif note.why.get("label") or note.why.get("doctype") in (None, *_OWNER_SAID):  # 挂的那张单修订、跟着改指过去的（只指着那张单，没写话）不算
			cells = [[item["label"]] for item in _booked(*([line for _table, line in data.get(side) or ()] for side in ("removed", "added")))] + [
				[f"挂 {_first(line.reference_doctype, name)}"] for _table, _idx, at, changed in rows if (line := booked.get(at)) for cell in changed
				if cell[0] in ("reference_name", "allocated_amount") for name in (line.reference_name, *(cell[1:] if cell[0] == "reference_name" else ()))]
		else:
			cells = ()
		if any(cell[0] == key for cell in cells):
			return note
	older = doc.get("amended_from") and frappe.get_doc(doc.doctype, doc.amended_from)
	if older and row:  # 行的次序会变：去掉修订时删的、加的和后来补的，剩下的前后两张一一对上（``data`` 是最早那条，修订那一下的）
		gone, new = ({line["name"] for _table, line in data.get(side) or ()} for side in ("removed", "added"))
		before = [line for line in older.get(row.parentfield) if line.name not in gone]
		after = [line.name for line in doc.get(row.parentfield) if line.name not in new and line.creation <= doc.creation]
		row = dict(zip(after, before)).get(row.name) if len(before) == len(after) else None
		older = row and older
	return _last_change(older, key, row) if older else None


def _keep_owner_said(doc, shown) -> None:
	"""现在的数是老板定的，不能凭原件改回去：最近一次改这一栏的，是照他的话改的，或他自己在页面、账本后台改的，就退回。

	为什么：他复点说实收 11 个、改好了，另一趟核对看原送货单写着 12，又改回 12，应付跟着多记，也没告诉他（12-27，#5043）。
	减收、复点本来就和原件对不上。他自己再开口改的不走这里。"""
	from bizhub_erp.attention_board import owner_users

	owners = owner_users() - {frappe.session.user}  # 没分配老板角色的站点，那边退回当前登录人，这里正在改账的不算老板
	for item in shown:
		last = _last_change(doc, *item.get("cell", (item["label"], None)))
		if last and (last.owner in owners or last.why.get("doctype") in _OWNER_SAID):
			now, why = "空" if item["before"] in (None, "") else item["before"], f"（{last.why['label'][:120]}）" if last.why.get("label") else ""
			frappe.throw(f"{_label(item)}现在的 {now} 是老板 {str(last.creation)[:16]} 定的{why}，不能凭原件改回。"
				"原件和他说的不一样，以他的为准；真有新疑点就问他一句，把两边的数都写上。")


def _allowed(meta, doc=None):
	if meta.issingle or meta.istable:
		frappe.throw(f"{_(meta.name)}是系统设置或明细表，不在改单口里直接改；明细写在它那张单的 rows 里")
	if (meta.name in _DENIED_DOCTYPES or meta.module in _DENIED_MODULES and meta.name not in ("Notification", "Note")
			or meta.name == "Notification" and doc is None
			or doc and meta.name == "Note" and not doc.public and str(doc.get("bizhub_source_key") or "").startswith("bizhub:")):
		frappe.throw(f"{_(meta.name)}属账号权限、系统配置、人事工资、底层流水或值班待办，不在改单口里办")


def _value(meta, key, value, *, creating=False):
	"""栏名、只读和数字日期写法先核一遍：原生保存遇到不认识的栏会丢掉、文字当数字会存成 0，都不报错。"""
	field = None if key in _SYSTEM_FIELDS else meta.get_field(key)
	if not field:
		frappe.throw(f"{_(meta.name)}没有能填的“{key}”栏" + ("（系统自己维护，请去掉）" if key in _SYSTEM_FIELDS else ""))
	label = f"{_(field.label or key)}（{key}）"
	if field.fieldtype in no_value_fields:
		frappe.throw(f"{label}不是能填值的栏；改明细写 rows，新建的明细写 tables")
	# 新建时只读栏也能填：有些是网页脚本代填的（如会计维度过滤明细的“会计维度”），后台新建得自己给。
	if field.is_virtual or field.read_only and not creating and key != SOURCE:
		frappe.throw(f"{label}是系统算出来或带出来的，请改它的来源栏")
	if value in (None, ""):
		return None
	if key == SOURCE and not frappe.db.exists("Communication", {"bizhub_source_key": f"{MESSAGE}{value}"}):
		frappe.throw(f"没有 {value} 这条群消息")
	if isinstance(value, (dict, list)):
		return json.dumps(value, ensure_ascii=False)
	try:
		if field.fieldtype in ("Int", "Check", "Float", "Currency", "Percent"):
			number = float(value)
			if field.fieldtype not in ("Int", "Check"):
				return number
			if number != int(number):
				raise ValueError
			return int(number)
		return str(cast(field.fieldtype, value)) if field.fieldtype in ("Date", "Datetime") else str(value)
	except (ValueError, TypeError, OverflowError):
		frappe.throw(f"{label}的值“{value}”写得不对，要写成{_(field.fieldtype)}")


def _changed(row, values, **mode) -> dict:
	new = {key: _value(row.meta, key, value, **mode) for key, value in values.items()}
	return {key: value for key, value in new.items() if not _same_field_value(row.meta.get_field(key), row.get(key), value)}


def _untouched_since(doc) -> None:
	"""凭原件往收货单、发货单里补行，只许补在后面什么都没发生的单上；付过款、挂了税票、货又动过的停下问老板。

	为什么：补行要撤了重开，付款、税票会跟着挂到新的合计上，用掉的货也要重算，这些都该他先点头（#5267）。他点了头的不走这里。"""
	bills, since = bills_to_redo(doc), []
	names = [doc.name, *(bill.name for bill in bills)]
	for bill in bills:
		if settled := flt(flt(bill.rounded_total or bill.grand_total) - flt(bill.outstanding_amount), 2):
			since.append(f"{bill.name} 已经结过 {settled:,.2f}")
	since += [f"挂了发票 {name}" for name in dict.fromkeys(frappe.get_all("VAT Invoice Allocation", filters={"reference_name": ["in", names], "docstatus": 1}, pluck="parent"))]
	since += [f"退过货 {name}" for name in frappe.get_all(doc.doctype, filters={"return_against": doc.name, "docstatus": 1}, pluck="name")]
	if doc.doctype == "Purchase Receipt":
		for item, warehouse in dict.fromkeys((row.item_code, row.warehouse) for row in doc.items):
			if out := frappe.get_all("Stock Ledger Entry", filters={"item_code": item, "warehouse": warehouse, "actual_qty": ["<", 0], "is_cancelled": 0,
					"creation": [">", doc.creation], "voucher_no": ["!=", doc.name]}, pluck="voucher_no", order_by="creation asc", limit=1):
				since.append(f"{item} 后来又出过库（{out[0]}）")
	if since:
		frappe.throw(f"{doc.name} 记完以后{'；'.join(since)}，不能凭原件自己往里补。ask 问老板一句：是哪张、后来付了多少或动了什么、还要补哪几行、补完是多少；他说补，再照他的话补。")


def _backup(owner, attach_to=None):
	file_name = f"更正前快照-{owner.name.replace('/', '-').replace(':', '-')}-{now_datetime():%Y%m%d%H%M%S}.json"
	return {"op": "attach", "doctype": owner.doctype, "name": attach_to or owner.name, "file_name": file_name}


def _change(row_key, patch, ref, why, versions, *, alone=False, by_evidence=False, selected=None, personal=False, actor=""):
	doctype, _sep, name = (part.strip() for part in row_key.removeprefix("erpnext.document:").partition(":"))
	if not name or not frappe.db.exists("DocType", doctype):
		frappe.throw("row_key 写成“单据类型:单号”，如 Payment Entry:ACC-PAY-YYYY-NNNNN")
	_allowed(frappe.get_meta(doctype))
	if not frappe.db.exists(doctype, name):
		moved = frappe.get_meta(doctype).has_field("bizhub_prior_name") and frappe.db.get_value(doctype, {"bizhub_prior_name": name})
		frappe.throw(f"找不到{_(doctype)} {name}" + (f"；它是换站前的原单号，现在是 {moved}" if moved else ""))
	doc = frappe.get_doc(doctype, name, for_update=True)
	_allowed(doc.meta, doc)
	stock = None
	if selected:
		if doc.docstatus != (0 if doctype == "Item" else 1) or str(doc.modified) != str(selected.get("expected_modified") or ""):
			frappe.throw("原单已变化，请重新预览")
		if doctype in _ORDER_DATE and isinstance(selected.get("items"), list) and all(isinstance(row, dict) for row in selected["items"]):
			patch = {"items": selected["items"]} if selected["items"] else {"status": "Closed"}
		elif values := selected.get("values"):
			allowed = {"Delivery Note": {"lr_no", "instructions"}, "Purchase Receipt": {"lr_no", "supplier_delivery_note"},
				"Stock Entry": {"bizhub_stock_waybill"}, "Item": {"is_stock_item", "disabled"}}
			if not isinstance(values, dict) or set(values) - allowed.get(doctype, set()):
				frappe.throw("请核对要补的单据栏位")
			patch = {"fields": values}
		elif personal:
			frappe.throw("本人确认不能办理这项改动")
		elif doctype in ("Stock Entry", "Stock Reconciliation") and isinstance(stock := selected.get("doc"), dict) and stock:
			patch = {"items": stock.get("items") or []}
		elif doctype == "Delivery Note" and selected.get("patch"):
			patch = selected["patch"]
			if not isinstance(patch, dict) or set(patch) - {"fields", "rows"}:
				frappe.throw("只可补单据栏位")
		elif not selected.get("void") or "doc" in selected:
			frappe.throw("没有指定这张单的改动")
	elif not patch and not alone and doc.docstatus == 1 and doctype != "Payment Entry" and (others := booked_together(doc)):   # 付款的由作废钩子带走
		# 货单和应收应付是一起记的：作废哪张都一起作废（和网页一样），应收应付先撤、货单后撤，各留各的底稿和时间线。
		parts = [_change(f"{item.doctype}:{item.name}", {}, ref, why, versions, alone=True)[1:] for item in ((*others, doc) if doctype in _PAIR else (doc, *others))]
		return (doctype, name), [action for part, _rows in parts for action in part], [row for _part, rows in parts for row in rows]
	if f"{doctype}:{name}" in versions:
		frappe.throw(f"{name} 在几步里只能出现一次，要改的栏写进同一步；一起记的货单和应收应付，作废写一张就都作废")
	versions[f"{doctype}:{name}"] = str(doc.modified)
	versions[f"@files:{doctype}:{name}"] = sorted(filter(None, _attached_urls(doctype, name)))
	if doc.docstatus == 2:
		current = name
		while newer := frappe.db.get_value(doctype, {"amended_from": current}):
			current = newer
		if current == name and not patch:
			return (doctype, name), [], []
		frappe.throw(f"{name} 已作废" + (f"，现在的单是 {current}，请照它现在的内容和明细行号重新写" if current != name else ""))
	if doctype == "Notification" and (set(patch) != {"fields"} or set(patch["fields"]) - _NOTIFICATION_FIELDS):
		frappe.throw("提醒规则只许改启用（enabled）和提前天数（days_in_advance）")
	special = set(patch) - {"fields", "rows"}
	if special and len(patch) > 1 and not (special == {"order_lines"} or "mode_of_payment" in patch and len(patch) == 2 and _ALLOCATIONS.keys() & patch.keys()):
		frappe.throw("关闭重开、提交草稿、改名、合并、挂附件各自单独办，不和改栏位写在一起")
	kind = next(iter(special), None)
	if kind == "files":
		return _files(doc, patch["files"], why)
	if kind in _ALLOCATIONS or kind == "mode_of_payment":
		target, core, verify, shown = _payment_patch(doc, patch, ref)
	elif kind == "order_lines":
		if doctype != "Delivery Note" or doc.docstatus != 1:
			frappe.throw("只能给有效的发货单补挂订单行")
		target, core, verify, shown = _edit(doc, patch, ref)
		if target != name:
			frappe.throw("需要重开的发货单请先修订再补挂订单行")
		if not shown:
			core, verify = [], {}
		link = {"op": "link_order_lines", "lines": patch[kind], "customer": doc.customer, "name": name}
		from bizhub_erp.ledger_apply import _link_order_lines
		if not _link_order_lines(link, versions=versions):
			core.append(link)
			shown += [_shown(f"发货行 {line} 补挂订单行", None, detail) for line, detail in patch[kind].items()]
	elif kind == "separate_delivery_confirmation":
		if doctype != "Delivery Note" or not actor or not why:
			frappe.throw("请从值班台指明第二笔独立发货和确认原因")
		from bizhub_erp.money_common import _company
		target, core = name, [{"op": "confirm_separate_delivery", "company": _company(), "confirmation": patch[kind], "actor": actor, "reason": why}]
		verify, shown = {"fields": {"docstatus": 1}}, [_shown("独立发货", "草稿", f"与 {patch[kind].get('original')} 分开提交")]
	elif kind in ("rename_to", "merge_into"):
		target, core, verify, shown = _rename(doc, str(patch[kind] or "").strip(), kind == "merge_into")
	elif kind == "status":
		target, core, verify, shown = _status(doc, patch["status"])
	elif kind == "docstatus":
		target, core, verify, shown = _submit(doc, patch["docstatus"])
	elif patch:
		target, core, verify, shown = _edit(doc, patch, ref, selected=selected, stock=stock)
		if by_evidence:
			_keep_owner_said(doc, shown)
			if doc.docstatus == 1 and doctype in _PAIR and any(str(row.get("row") or "").startswith("+items") for row in patch.get("rows") or ()):
				_untouched_since(doc)
	else:
		target, core, verify, shown = _void(doc)
	if by_evidence and kind in (*_ALLOCATIONS, "mode_of_payment", "order_lines"):
		_keep_owner_said(doc, shown)
	if doctype == "Payment Entry":
		_payment_versions(doc, verify.get("payment_references", ()), versions)
	if not shown and not selected:
		return (doctype, name), [], []
	if core:
		core[0]["expected_modified"] = str(doc.modified)
	redo = bills_to_redo(doc) if core and core[0]["op"] == "revise" else []

	renamed = target if core and core[0]["op"] == "rename" else None  # 改名后原名不在了，快照挂到新名上
	note = why if selected else f"{why}{_text(shown)}"
	before, after = [] if selected else [_backup(doc, renamed)], []
	for number, bill in enumerate(redo):  # 一起记的应收应付跟着重开：同样先留底、回读核账、时间线留一句
		versions[f"{bill.doctype}:{bill.name}"] = str(bill.modified)
		saved = _backup(bill)
		new, mine = f"${ref}b{number}", f"{why}和它一起记的{_(doctype)}改了（{_text(shown)}），这张照改好的重开"
		before.append(saved)
		after += [{"op": "verify", "doctype": bill.doctype, "name": new, "fields": {"docstatus": 1}},
			*({"op": "comment", "doctype": bill.doctype, "name": item, "note": mine} for item in (new, bill.name))]
	shown += [_shown(f"一起记的 {_about(bill)}", "有效", "照改好的重开，收付款挂回来") for bill in redo]
	core = [{"doctype": doctype, "name": name, **action} for action in core]
	return (doctype, target), [
		*(core + before if renamed else before + core),
		*([{"op": "verify", "doctype": doctype, "name": target, **verify}] if verify else []),
		*({"op": "comment", "doctype": doctype, "name": item, "note": note} for item in dict.fromkeys((target, renamed or name))),
		*after,
	], shown


def _files(doc, files, why):
	"""挂上、解绑站上已有的文件：不删文件记录和原件，所以不另存改前快照。"""
	attached = _attached_urls(doc.doctype, doc.name)
	detach = [row.get("file_url") for row in files if row.get("_delete") and row.get("file_url") in attached]
	attach = [row.get("file_url") for row in files if not row.get("_delete") and row.get("file_url") not in attached]
	shown = [*(_shown(f"挂上附件 {url}", None, "挂上") for url in attach), *(_shown(f"解绑附件 {url}", "挂着", "解绑（原件不删）") for url in detach)]
	target = {"doctype": doc.doctype, "name": doc.name}
	return (doc.doctype, doc.name), [
		{"op": "files", **target, "attach": attach, "detach": detach}, {"op": "comment", **target, "note": why + "；".join(
			f"{word}附件 {url.rsplit('/', 1)[-1]}" for word, urls in (("挂上", attach), ("解绑", detach)) for url in urls)},
	] if shown else [], shown


def _rename(doc, new, merge):
	guard_document_rename(doc.doctype)
	if not new or not doc.meta.allow_rename or merge and doc.doctype == "Batch":
		frappe.throw(f"{_(doc.doctype)}不能{'合并' if merge else '改名'}（没写新名、单据没开放改名，或批次合并要重算库存）")
	shown = [_shown("并入" if merge else "改名为", doc.name, new)] if new != doc.name else []
	return new, [{"op": "rename", "new_name": new, "merge": merge}], None, shown


def _status(doc, wanted):
	closed = _CLOSABLE_CLOSED_STATUS.get(doc.doctype)
	if not closed or doc.docstatus != 1 or wanted not in ("Closed", "Open"):
		frappe.throw(f"status 只写 Closed（关闭）或 Open（重新打开），只用于已提交的 {'、'.join(map(_, _CLOSABLE_CLOSED_STATUS))}")
	closing = wanted == "Closed"
	shown = [] if (doc.status == closed) == closing else [_shown("状态", _(doc.status), "关闭" if closing else "重新打开")]
	return (doc.name, [{"op": "close_order" if closing else "reopen_order"}],
		{"fields": {"status": closed}} if closing else {"fields": {"docstatus": 1}, "status_not": closed}, shown)


def _submit(doc, wanted):
	if cint(wanted) != 1 or not doc.meta.is_submittable:
		frappe.throw("docstatus 只能写 1，用来提交一张草稿单")
	return doc.name, [{"op": "submit_draft"}], {"fields": {"docstatus": 1}}, [] if doc.docstatus else [_shown("提交状态", "草稿", "提交入账")]


def _undone(doc):
	"""作废的是哪张、有什么不跟着退，写给点确认的人看；库存和欠款各退回多少见 ``moved``。"""
	shown = [_shown(_about(doc), "有效", "作废")]
	# 收过、付过款的单账本默认也让作废：核销自动解开，钱还在账上。不写出来，老板会以为款也跟着撤了。
	if paid := flt(sum(frappe.get_all("Payment Ledger Entry", filters={"against_voucher_type": doc.doctype, "against_voucher_no": doc.name,
			"voucher_no": ["!=", doc.name], "delinked": 0}, pluck="amount"))):
		shown.append(_shown("这张单已经收付过的款", f"{abs(paid):,.10g} 元", "不会撤，留着抵下一张"))
	if doc.doctype == "Purchase Invoice" and (held := _invoice_allocations(doc.doctype, doc.name)):   # 作废钩子放开的
		shown.append(_shown(f"挂在它上面的进项票 {'、'.join(sorted({vat for vat, _ in held}))}", f"{flt(sum(flt(amount) for _, amount in held)):,.10g} 元", "放开，票留着等挂到对的单上"))
	if doc.doctype == "Payment Entry":   # 付款带出来的费用由作废钩子带走；别的应付可能真欠着，不替人定，写出来（#5090）
		spent = {bill.name for bill in booked_together(doc)}
		shown += [{**_shown(f"这笔钱付的应付 {flt(row.total_amount):,.10g} 元（{frappe.db.get_value(row.reference_doctype, row.reference_name, 'posting_date')} 记的）", "有效",
			"跟着作废" if row.reference_name in spent else "还留着，变回没付；这笔账也不要了请说，一起作废"), "kept": [f"{row.reference_doctype}:{row.reference_name}"]}
			for row in doc.references if row.reference_doctype in ("Purchase Invoice", "Journal Entry")]
	# 货单和应收应付有的是各记一张：只作废后一张，货还算出去（进来）了。不写出来，老板会以为货也退了；同一张卡里货单也作废的，``plan`` 去掉这行。
	for goods, (bill, link, _row_link) in _PAIR.items():
		if doc.doctype == bill and (kept := frappe.get_all(goods, filters={"docstatus": 1, "name": ["in", list(
				{row.get(link) for row in doc.items} - {None, *(item.name for item in booked_together(doc))})]}, pluck="name")):
			shown.append({**_shown(f"这批货的{_(goods)}（{len(kept)} 张）", "有效", "不作废，库存不动"), "kept": [f"{goods}:{name}" for name in kept]})
	return shown


def void_in_transaction(doc, reason):
	"""导入和计划清理已在原事务锁单，按发起导入或运行任务的当前账号办理。"""
	_, actions, verify, _ = _void(doc)
	if not actions or actions[0]["op"] != "cancel":
		frappe.throw("只能作废考勤或未执行的计划")
	cancel_document(doc)
	if frappe.db.get_value(doc.doctype, doc.name, "docstatus") != verify["fields"]["docstatus"]:
		frappe.throw("作废回读不一致")
	doc.add_comment("Comment", reason)


def cancel_document(doc, checks=None):
	if doc.docstatus == 0:
		return doc.discard()
	if not checks:
		doc.cancel()
		return
	from bizhub_erp.ledger_apply import _point_revision_links
	from bizhub_erp.stock_batch_rules import revising_voucher
	from erpnext.stock.serial_batch_bundle import update_batch_qty
	from erpnext.stock.stock_ledger import make_sl_entries

	def post_reversal(sl_entries, **_):
		# Only the original voucher's reversal can cross the temporary stock gap. The flag on update_batch_qty only
		# skips its negative check; submitting the replacement (same batches) runs that check on the final quantity.
		make_sl_entries(sl_entries, allow_negative_stock=True)
		update_batch_qty(doc.doctype, doc.name, doc.docstatus, via_landed_cost_voucher=True)

	_point_revision_links(checks, None)
	post_entries = doc.make_sl_entries
	doc.make_sl_entries = post_reversal
	token = revising_voucher.set((doc.doctype, doc.name))
	try:
		doc.cancel()
	finally:
		revising_voucher.reset(token)
		doc.make_sl_entries = post_entries


def _void(doc):
	if doc.docstatus == 1:
		if doc.doctype == "Stock Reconciliation" and len(doc.items) > 100:
			frappe.throw("这张盘点单明细过多，请到原生盘点单页面办理")
		return doc.name, [{"op": "cancel", "require_active": True}], {"fields": {"docstatus": 2}}, _undone(doc)
	status = doc.meta.get_field("status")
	if status and not (doc.doctype == "Production Run" and is_planned_status(doc.status)) and DISCARDED in str(status.options or "").split("\n"):  # 生产轮次一直是草稿，弃用认它自己的状态（#4589）
		values = _changed(doc, {"status": DISCARDED})
		return doc.name, [{"op": "edit", "values": values}] if values else [], {"fields": {**values, "docstatus": 0}}, _cells(doc, values, [])
	if not doc.meta.is_submittable:
		frappe.throw(f"{_(doc.doctype)}不能作废；它自己有“已作废”或“停用”那一栏的，改那一栏")
	# 草稿走账本自带的“丢弃”：单子和明细都留着（所有者 12-10 不许物理删），状态成已作废，录入页、盘点页、账本后台、总管都按这一栏认。
	# 为什么不写备注、不打标签：两边各认各的，总管弃用的录入页还挂着（所有者 12-27“一件事只有一份数据”，#5098）。
	return doc.name, [{"op": "cancel", "draft": True}], {"fields": {"docstatus": 2}}, [_shown("草稿", "没入账", "丢弃，单子留着备查")]


def _edit(doc, patch, ref, *, selected=None, stock=None):
	meta, header = doc.meta, _changed(doc, patch.get("fields") or {})
	_check_payment_account(doc, header)
	lines = {row.name: row for row in doc.get_all_children()}
	edits, deletes, appends = [], [], []
	if stock:
		if not ref or [row.name for row in doc.items] != [row.get("name") if isinstance(row, dict) else None for row in patch["items"]]:
			frappe.throw("修订后的明细行与原库存凭证不一致，无法逐行核对")
		edits = list(zip(doc.items, stock["items"], strict=True))
	elif "items" in patch:
		# 原生更新保留旧行次序，新行排最后；停用换货品时旧行和替代行可能交错。
		rank = {row.name: row.idx for row in doc.items}
		items = sorted(patch["items"], key=lambda row: rank.get(row.get("docname"), len(rank) + 1))
		return doc.name, [_order_items(doc, items=items)], _item_checks(items, ("item_code", "qty", "rate", "fg_item", "fg_item_qty", _ORDER_DATE[doc.doctype])), []
	for item in patch.get("rows") or ():
		line = str(item.get("row") or "")
		values = {key: value for key, value in item.items() if key not in ("row", "_delete", "table", "idx")}
		if doc.doctype in _ORDER_DATE and {"fg_item", "fg_item_qty"} & values.keys():
			if not doc.get("is_subcontracted"):
				frappe.throw("只有委外订单能填写成品和成品数量")
			if not line.startswith("+") and "fg_item" in values and (line not in lines or lines[line].fg_item != values["fg_item"]):
				frappe.throw("原订单行不能更换成品")
		if line.startswith("+"):
			table = line[1:].partition("#")[0]
			appends.append((table, _child_values(meta, table, values)))
		elif (row := lines.pop(line, None)) is None:
			frappe.throw(f"{doc.name} 里没有明细行 {line}，或同一行列了两次")
		elif item.get("_delete"):
			deletes.append(row)
		elif changed := _changed(row, values):
			edits.append((row, changed))
	gone, tables = {row.name for row in deletes}, dict.fromkeys(
		[*(row.parentfield for row, _values in edits), *(row.parentfield for row in deletes), *(table for table, _values in appends)])
	kept = {table: [row for row in doc.get(table) if row.name not in gone] for table in tables}
	shown = [] if stock else _cells(doc, header, edits)
	shown += [_shown(f"明细 {row.parentfield} 第 {row.idx} 行（{row.name}）", _row_text(row), "删掉这一行") for row in deletes]
	verify_rows, counts = [], {table: len(rows) for table, rows in kept.items()}
	for row, values in edits:
		verify_rows.append({"table": row.parentfield, "index": kept[row.parentfield].index(row), "values": values})
	for table, values in appends:   # 流水挂单金额写 0 是让账本自己分，它分的时候顺带写清算日；写了数的它不管清算
		verify_rows.append({"table": table, "index": counts[table], "values": {key: value for key, value in values.items() if value or table != "payment_entries"}})
		counts[table] += 1
		child = frappe.get_meta(meta.get_field(table).options)
		shown.append(_shown(f"明细 {table} 补第 {counts[table]} 行", None, _row_text(values, child)) | {"said": _row_text(values, child, _said)})
	new_values = {row.name: values for row, values in edits}
	for table in {"references", "allocations"} & tables.keys():
		shown += _booked(doc.get(table), [*({**row.as_dict(), **new_values.get(row.name, {})} for row in kept[table]), *(values for name, values in appends if name == table)])
	verify = {"fields": header, "rows": verify_rows, "table_counts": counts}
	whole = {"op": "edit", "values": header, "rows": [{"table": row.parentfield, "row": row.name, "values": values} for row, values in edits],
		"deletes": [{"table": row.parentfield, "row": row.name} for row in deletes],
		"appends": [{"table": table, "values": values} for table, values in appends]}
	header_free = all(meta.get_field(key).allow_on_submit for key in header)
	rows_free = not stock and all(meta.get_field(table).allow_on_submit for table in tables if table in {row.parentfield for row in deletes} | {t for t, _v in appends}
		) and all(meta.get_field(row.parentfield).allow_on_submit or all(row.meta.get_field(key).allow_on_submit for key in values)
			for row, values in edits)
	# 合一销售单（直接出库）换批次要连库存一起重过，不能原地改。
	if doc.get("update_stock") and any("batch_no" in values for _row, values in [*edits, *appends]):
		rows_free = False
	if selected and not stock and (appends or deletes or not header_free and doc.docstatus or any(
			not row.meta.get_field(key).allow_on_submit for row, values in edits for key in values)):
		frappe.throw(f"{_(doc.doctype)}这几栏提交后不能补，请交人核对")
	if not stock and (not shown or doc.docstatus == 0 or header_free and rows_free):
		return doc.name, [whole], verify, shown
	first = [{"op": "edit", "values": header}] if header else []
	if header_free and list(tables) == ["items"] and (order := _order_items(doc, edits, gone, appends)):
		return doc.name, [*first, order], verify, shown
	if header_free and list(tables) == ["references"] and (moved := _references(doc, edits, gone, appends)) is not None:
		return doc.name, [*first, *moved[0]], {"fields": header, "payment_references": moved[1]}, shown
	if header_free and doc.doctype == "Sales Order" and list(tables) == ["items"] and not gone and not appends:
		# 订单数量单价和提交后可改的自有栏可同改，更新明细后照原行号保存，不能重开订单。
		standard = _ORDER_FIELDS | {_ORDER_DATE[doc.doctype]}
		extra = [{**item, "values": {k: v for k, v in item["values"].items() if k not in standard}} for item in whole["rows"]]
		if all(row.meta.get_field(k).allow_on_submit for row, values in edits for k in values.keys() - standard):
			order = _order_items(doc, [(row, {k: v for k, v in values.items() if k in standard}) for row, values in edits], gone, appends)
			return doc.name, [order, {**whole, "rows": [item for item in extra if item["values"]], "expected_modified": str(doc.modified)}], verify, shown
	# 其余已提交的单：原生作废＋修订。底稿和网页读到的同一个样子；过账日期锁住（原生修订会改成今天），回读再核。
	after = {**json.loads(frappe.as_json(doc.as_dict())), **header}
	if meta.has_field("set_posting_time") and "set_posting_time" not in header:
		after["set_posting_time"] = 1
	for key in ("posting_date", "transaction_date"):
		if meta.has_field(key) and key not in header and doc.get(key):
			verify["fields"] = {**verify["fields"], key: str(doc.get(key))}
	if doc.doctype in ("Purchase Invoice", "Purchase Receipt", "Sales Invoice", "Sales Order"):   # 只改单价：原来带的折扣、价目价会把新价又改回去，应付上的批号也会；应收、收货单的批号留着
		new_values = {name: {**(fixed_price(values["rate"], moves_stock=doc.doctype != "Purchase Invoice" or bool(doc.get("update_stock"))) if "rate" in values else {}), **values} for name, values in new_values.items()}
		if any("rate" in values for values in new_values.values()):
			after["ignore_pricing_rule"] = 1   # 不然账本又按打折规则把新价改掉
	if "posting_date" in header and "due_date" not in header and meta.has_field("payment_schedule"):   # 到期日是按原日期算的，照抄会比新日期还早，存不进去
		after.update(due_date=None, payment_schedule=[])
	if doc.doctype == "Stock Entry":
		for values in new_values.values():
			if "basic_rate" in values:
				values["set_basic_rate_manually"] = 1
	for table in tables:
		after[table] = [{**row, **new_values.get(row["name"], {})} for row in after[table] if row["name"] not in gone] + [
			dict(values) for name, values in appends if name == table]
	# 原生大盘点会排队作废和提交，无法保证同一个事务。
	if doc.doctype == "Stock Reconciliation" and max(len(doc.items), len(after["items"])) > 100:
		frappe.throw("这张盘点单明细过多，请到原生盘点单页面办理")
	if stock:   # 沿用库存入口的来源键和原图；连续撤交保留按键判重和延后核负库存。
		after.update({k: v for k, v in stock.items() if k != "items"}, set_posting_time=1)
		for row in after["items"]:
			if row.get("batch_no") or row.get("serial_no"):
				row["use_serial_batch_fields"] = 1
		body = _amended_copy(after, _COPY_SKIP | {"bizhub_prior_name", "serial_and_batch_bundle", "current_serial_and_batch_bundle"})
		core, check = _void(doc)[1:3]
		core += [{"op": "submit", "ref": ref, "doc": dict(body, amended_from=doc.name), "attachments": selected.get("attachments") or []}, {"op": "verify", **check}]
		verify.update(_item_checks(stock["items"], ("item_code", "qty", "s_warehouse", "t_warehouse", "warehouse", "batch_no")), fields={"docstatus": 1, "posting_date": stock["posting_date"]})
		return f"${ref}", core, verify, shown
	return f"${ref}", [{"op": "revise", "ref": ref, "doc": _amended_copy(after)}], verify, shown


def _amended_copy(doc: dict, skip=_COPY_SKIP) -> dict:
	"""照原生“修订”复制：系统栏和子表行号不带，其余（含不复制栏）照抄，行序照旧；每行改自哪一行也照原生带上（``_insert_amended``）。"""
	return {key: [{**_amended_copy(row, skip), "_amended_from": row.get("name")} for row in value] if isinstance(value, list) and value and isinstance(value[0], dict) else value
		for key, value in doc.items() if key not in skip and not key.startswith("_")}


def _row_text(row, meta=None, say=lambda _meta, key, row: row.get(key)) -> str:
	"""``meta`` 不给就是账上已有的行，只说列表里显示的那几栏；要新加的行（一串值）给明细表的 ``meta``，写了的都说。"""
	keys, meta = row if meta else [df.fieldname for df in row.meta.fields if df.in_list_view], meta or row.meta
	return "，".join(f"{_(meta.get_label(key), context=meta.name)} {say(meta, key, row)}" for key in keys if row.get(key) not in (None, ""))


def _said(meta, key, values):
	"""一栏存的值怎么跟人说：选项和单据类型用账本自带译名，指到别的单的说哪天、谁家、什么单，指到档案的说名字。
	为什么：确认卡“看明细”直接摆存的值，老板看到的是 Receive、Sales Invoice 和一串内部单号（#5186）。"""
	field, value = meta.get_field(key), values.get(key)
	kind = field.options if field.fieldtype == "Link" else values.get(field.options) if field.fieldtype == "Dynamic Link" else None
	if field.fieldtype == "Check":
		return "是" if cint(value) else "否"
	if kind and str(value).startswith("$"):
		return f"第 {value.lstrip('$s')} 步那张{_(kind)}"
	if kind and kind != "DocType" and frappe.db.exists(kind, value):
		doc = frappe.get_doc(kind, value)
		return "元" if value == "CNY" else _about(doc) if doc.meta.is_submittable else _(doc.get_title())
	return _(value, context=meta.name) if kind or field.fieldtype == "Select" else value


def _child_values(meta, table, values) -> dict:
	field = meta.get_field(table)
	if not field or field.fieldtype not in table_fields:
		frappe.throw(f"{_(meta.name)}没有“{table}”这张明细表")
	child = frappe.get_meta(field.options)
	new = {key: _value(child, key, value, creating=True) for key, value in values.items()}
	return {key: value for key, value in new.items() if value is not None}


def _item_checks(items, fields):
	return {"table_counts": {"items": len(items)}, "rows": [{"table": "items", "index": i, "values": {k: row[k] for k in fields if row.get(k) is not None}} for i, row in enumerate(items)]}


def _order_items(doc, edits=(), gone=(), appends=(), *, items=None):
	"""已提交订单：读单给整份目标，其余由行差还原；超出原生更新明细范围的走修订。"""
	if items is None:
		date = _ORDER_DATE.get(doc.doctype)
		allowed, changed = _ORDER_FIELDS | {date}, {row.name: values for row, values in edits}
		if (not date or any(set(values) - allowed for values in changed.values()) or any(
				not {"item_code", "qty"} <= set(values) or set(values) - allowed - {"item_code", "warehouse", "fg_item", "fg_item_qty"}
				for _table, values in appends)):
			return None
		due = {date: str(doc.get(date))} if doc.get(date) else {}
		items = [{"docname": row.name, **changed.get(row.name, {})} for row in doc.items if row.name not in gone] + [
			{**due, **values} for _table, values in appends]
	return {"op": "order_items", "items": items, "allow_structural": True}


def _references(doc, edits, gone, appends):
	"""已提交收付款只改核销：先撤变了的那几对、再按新数挂（自带付款对账），收付款单不作废。认不了的回空，走修订。"""
	if doc.doctype != "Payment Entry" or any(set(values) != {"allocated_amount"} for _row, values in edits) or any(
			set(values) != {"reference_doctype", "reference_name", "allocated_amount"} for _table, values in appends):
		return None
	changed, after = {row.name: values for row, values in edits}, defaultdict(float)
	for row in doc.references:
		pair = (row.reference_doctype, row.reference_name)
		after[pair] += 0 if row.name in gone else flt(changed.get(row.name, row).get("allocated_amount"))
	for _table, values in appends:
		pair = (values["reference_doctype"], values["reference_name"])
		if after[pair] or flt(values["allocated_amount"]) <= 0:
			frappe.throw("同一张单只挂一次，金额须大于零")
		after[pair] = flt(values["allocated_amount"])
	if any(doctype not in PAYMENT_REFERENCE_DOCTYPES for doctype, _name in after) or min(after.values()) < 0:
		return None
	return payment_allocations(doc, after)[:2]


def _payment_versions(doc, booked, versions):
	# 付款核销可能只改余额，不改付款单时间。原挂接、目标票、定金及同记费用一起锁住。
	pairs = {(row.get("reference_doctype"), row.get("reference_name")) for row in (*doc.references, *booked)}
	pairs.update((bill.doctype, bill.name) for bill in booked_together(doc))
	pairs.update(pair for kind, name in list(pairs) if name for pair in invoice_orders(kind, name))
	versions[f"@{doc.name}"] = [doc.unallocated_amount, *(row.as_dict() for row in doc.references)]
	for kind, name in sorted(pairs):
		if name and not name.startswith("$"):
			fields = ["modified", "docstatus"]
			fields.extend(k for k in ("outstanding_amount", "advance_paid") if frappe.get_meta(kind).has_field(k))
			versions[f"@{kind}:{name}"] = frappe.db.get_value(kind, name, fields, for_update=True)


def _payment_patch(doc, patch, ref):
	from bizhub_erp.money_common import _allocations
	from bizhub_erp.procurement_money import _number

	key = next((k for k in _ALLOCATIONS if k in patch), "payment_allocations" if doc.get("payment_type") == "Receive" else "purchase_payment_allocations")
	way, party, bill, label = _ALLOCATIONS[key]
	if doc.doctype != "Payment Entry" or doc.docstatus != 1 or doc.payment_type != way or doc.party_type != party:
		frappe.throw("请核对收付款方向、往来方及原单状态")
	moves, booked, shown = [], None, []
	if key in patch:
		wanted = _allocations(patch[key], frappe.scrub(bill), label, number=_number)
		moves, booked, summary = payment_allocations(doc, wanted, bill=bill)
		shown = _booked(doc.references, booked)
		if moves and not shown:
			shown.append(_shown("改挂接", None, summary))
	if "mode_of_payment" in patch:
		mode = str(patch["mode_of_payment"] or "").strip()
		if not mode:
			frappe.throw("请填写改成的付款方式")
		if mode != doc.mode_of_payment:
			fields = {"mode_of_payment": mode}
			target, core, verify, cells = _edit(doc, {"fields": fields}, ref)
			if moves:
				if target != doc.name:
					core[0]["doc"]["references"] = list(revised_references(doc, booked))
				else:
					core += moves
				verify["payment_references"] = booked
			return target, core, verify, cells + shown
	return doc.name, moves, {"payment_references": booked or []}, shown


def invoice_orders(kind, name):
	if kind in ("Sales Invoice", "Purchase Invoice") and not name.startswith("$"):
		order = "Sales Order" if kind == "Sales Invoice" else "Purchase Order"
		for source in frappe.get_all(kind + " Item", filters={"parent": name, "parenttype": kind}, pluck=order.lower().replace(" ", "_"), distinct=True):
			if source:
				yield order, source


def payment_allocations(payment, wanted, *, bill=None):
	"""逐行改传整单前后数；整份指定只替换这类发票，不够才松订单定金。"""
	before = payment_balances(payment)
	linked = {k: v for k, v in before.items() if cents(v) > 0}
	if bill:
		before = {k: v for k, v in linked.items() if k[0] == bill}
		wanted = {(bill, n): v for n, v in wanted.items()}

	def changed(value, other):
		return cents(value) != cents(other) if bill else value > 0.005 and abs(value - other) >= 0.005

	drop, add = ({k: v for k, v in side.items() if changed(v, other.get(k, 0))} for side, other in ((before, wanted), (wanted, before)))
	# 只认发票明细实际引用的订单。优先结转自己的定金，挪给别单的才解除原挂接。
	sources, advances, parts = defaultdict(list), defaultdict(dict), []
	carried = [row for row in payment.references if row.advance_voucher_type in PAYMENT_ORDER_DOCTYPES
		and (row.reference_doctype, row.reference_name) in drop]
	if carried or any(k[0] in PAYMENT_ORDER_DOCTYPES for k in (linked if bill else drop)):
		for kind, name in sorted(add):
			for source in invoice_orders(kind, name):
				sources[source].append((kind, name))
	if bill:
		short = flt(sum(add.values()) - sum(drop.values()) - payment.unallocated_amount, 2)
		for key in sorted(linked, key=lambda k: k not in sources):
			if key[0] in PAYMENT_ORDER_DOCTYPES and short > 0:
				amount = linked[key]
				drop[key], left, short = amount, flt(amount - short, 2), flt(short - amount, 2)
				if left > 0:
					add[key] = left
		add = dict(sorted(add.items()))
		wanted = {k: v for k, v in linked.items() if k not in drop} | add
		parts = [f"撤下 {key[1]}" for key in drop if key[0] == bill or key not in add] + [
			f"{'挂' if kind == bill else '定金还留在订单'} {name} {value:,.2f}" for (kind, name), value in add.items()]

	def rows(values):
		return [{"reference_doctype": k, "reference_name": n, "allocated_amount": v} for (k, n), v in values.items() if bill or v > 0.005]

	# 分两次抵同一发票时，撤旧核销也会释放上次结转的部分。仍冲本订单的先还原定金，再一起核销。
	restore = defaultdict(float)
	for row in carried:
		order, left = row.advance_voucher_no, row.allocated_amount
		for invoice in sources.get((row.advance_voucher_type, order), ()):
			used = advances[invoice[1]]
			take = min(left, flt(add[invoice] - sum(used.values()), 2))
			if take > 0:
				used[order] = flt(used.get(order, 0) + take, 2)
				left -= take
				if not row.payment_request:   # 带付款请求的由原生解除核销自动还回订单
					restore[order] += take
	# 只结转订单实际减少的部分。若同次还要挪给别单，先把留存加结转的金额挂回订单。
	for key in [k for k in drop if k in sources]:
		reserved = add.get(key, 0)
		for invoice in sources[key]:
			portion = min(flt(drop[key] - reserved, 2), flt(add[invoice] - sum(advances[invoice[1]].values()), 2))
			if portion > 0:
				advances[invoice[1]][key[1]] = flt(advances[invoice[1]].get(key[1], 0) + portion, 2)
				reserved = flt(reserved + portion, 2)
		if cents(reserved) == cents(drop[key]):
			drop.pop(key)
			add.pop(key, None)
		elif reserved:
			add[key] = reserved
	moves = payment_moves(payment, rows(dict(sorted(add.items(), key=lambda item: item[0][0] not in PAYMENT_ORDER_DOCTYPES))), drop)
	if advances:
		moves[-1].update(advances=dict(advances), restore=dict(restore))
	return moves, rows(wanted), "；".join(parts)


def payment_moves(payment, add, drop=()):
	target = {"doctype": "Payment Entry", "name": payment.name} if payment else {}
	off = [{"reference_doctype": k, "reference_name": n} for k, n in drop]
	return ([{"op": "unreconcile", "references": off, **target}] if off else []) + ([{"op": "reconcile", "allocations": add, **target}] if add else [])


def revised_links(old, hung, spent, links, bill, order, amount, act):
	if any(one[0] not in (bill, order) for one, value in hung.items() if one not in spent and cents(value) > 0):
		frappe.throw(f"这笔{act}款还挂着别的单据，请核对原挂接后更正")
	if links is None:   # 同一往来方且没指定挂接，照原单保留。
		links = {name: value for (kind, name), value in hung.items() if kind == bill and cents(value) > 0}
		for name, value in (deposits := [(name, value) for (kind, name), value in hung.items() if kind == order and cents(value) > 0]):   # 各张照原来的数挂；整笔就付这一张订单的，金额改了跟着变
			if (left := flt(min(amount - sum(links.values()), value if links or len(deposits) > 1 or old.unallocated_amount else amount, _deposit_room(order, name, value)), 2)) > 0:
				links[name] = left
	return {name: value for name, value in links.items() if name not in {one for _kind, one in spent}}


def revised_references(old, references):
	"""修订保留原引用已经结转的来源订单；同一发票也可能分几次从不同订单结转。"""
	for ref in references:
		for row in old.references:
			if not row.advance_voucher_no or (row.reference_doctype, row.reference_name) != (ref["reference_doctype"], ref["reference_name"]):
				continue
			if (take := min(row.allocated_amount, ref["allocated_amount"])) > 0:
				yield dict(ref, allocated_amount=take, advance_voucher_type=row.advance_voucher_type, advance_voucher_no=row.advance_voucher_no)
				ref["allocated_amount"] = flt(ref["allocated_amount"] - take, 2)
		if ref["allocated_amount"]:
			yield ref


def payment_transfers(doc):
	"""修订单的同一发票可能抵过几张订单，或又用了未分配款。原生提交不收重复发票行，分来源的留到提交后核销。"""
	if doc.doctype != "Payment Entry" or not doc.amended_from:
		return
	groups, advances, restore = defaultdict(list), defaultdict(dict), defaultdict(float)
	for row in doc.references:
		groups[row.reference_doctype, row.reference_name, row.payment_term, row.payment_request].append(row)
	kept, moved = [], []
	for (kind, name, term, request), rows in groups.items():
		if len(rows) == 1:
			kept.extend(rows)
			continue
		parts = defaultdict(float)
		for row in rows:
			parts[row.advance_voucher_no or None] += row.allocated_amount
		if len(parts) == 1:
			rows[0].allocated_amount = flt(sum(parts.values()), 2)
			kept.append(rows[0])
			continue
		if term or request:
			frappe.throw("同一付款请求或账期含多笔定金，请先核对原核销")
		for order, amount in parts.items():
			if order:
				advances[name][order] = flt(amount, 2)
				restore[order] += amount
		moved.append({"reference_doctype": kind, "reference_name": name, "allocated_amount": flt(sum(parts.values()), 2)})
	if len(kept) != len(doc.references):
		doc.set("references", kept)
	if moved:
		return {"op": "reconcile", "doctype": doc.doctype, "allocations": moved, "advances": advances, "restore": restore}


def _check_payment_account(doc, header):
	"""改付款方式要连银行、现金科目一起改：ERPNext 只在网页脚本里带科目，后台保存不核这一对。"""
	side = {"Receive": "paid_to", "Pay": "paid_from"}.get(doc.get("payment_type"))
	mode = header.get("mode_of_payment")
	if doc.doctype != "Payment Entry" or not side or not mode or side in header:
		return
	accounts = frappe.get_all("Mode of Payment Account", filters={"parent": mode, "company": doc.company}, pluck="default_account")
	kind = frappe.db.get_value("Mode of Payment", mode, "type")
	if doc.get(side) in accounts or not accounts and kind not in (
			"Bank", "Cash") or not accounts and kind == frappe.db.get_value("Account", doc.get(side), "account_type"):
		return
	accounts = accounts or frappe.get_all("Account", filters={"company": doc.company, "account_type": kind, "is_group": 0, "disabled": 0},
		pluck="name", limit=12)
	frappe.throw(f"付款方式改成“{mode}”要同时写 {side}（现在是 {doc.get(side) or '空'}，对不上），可选：{'、'.join(accounts) or '先查本站科目'}")


def _create(patch, ref, why, key, documents):
	"""新建一张单（可从来源单生成）、往来对冲、拆批次。"""
	if {"offset", "split_batch"} & set(patch):
		if len(patch) > 1:
			frappe.throw("对冲、拆批次各自单独办")
		if spec := patch.get("offset"):
			(voucher_type, _s, voucher_no), (invoice_type, _s, invoice_no) = (
				str(spec.get(side) or "").partition(":") for side in ("voucher", "invoice"))
			shown = [_shown(f"{_(voucher_type)} {voucher_no} 冲 {_(invoice_type)} {invoice_no}", None, flt(spec.get("amount"), 2))]
			return (invoice_type, invoice_no), [
				{"op": "offset", "voucher_type": voucher_type, "voucher_no": voucher_no, "invoice_type": invoice_type,
					"invoice_no": invoice_no, "amount": flt(spec.get("amount"), 2), "key": key},
				*({"op": "comment", "doctype": doctype, "name": name, "note": why + _text(shown), "key": key}
					for doctype, name in ((invoice_type, invoice_no), (voucher_type, voucher_no)))], shown
		spec = {name: patch["split_batch"].get(name) for name in ("batch", "warehouse", "qty", "new_batch_id")}
		shown = [_shown(f"批次 {spec['batch']} 在 {spec['warehouse']} 拆出新批次 {spec['new_batch_id']}", None, spec["qty"])]
		return ("Batch", spec["new_batch_id"]), [{"op": "split_batch", "ref": ref, **spec, "key": key},
			*({"op": "comment", "doctype": "Batch", "name": name, "note": why + _text(shown), "key": key} for name in (spec["batch"], f"${ref}"))], shown
	doctype, source = str(patch.get("doctype") or "").strip(), patch.get("from")
	if not doctype or not (source or patch.get("fields")):
		frappe.throw("新建要写 doctype（单据类型）和 fields（表头栏），从来源单生成写 from")
	meta = frappe.get_meta(doctype)
	_allowed(meta)
	if doctype == "Payment Entry" and "clearance_date" in (patch.get("fields") or {}):
		frappe.throw("银行对账日期（clearance_date）由银行对账填，新建时不写")
	if doctype == "Stock Reconciliation" and len((patch.get("tables") or {}).get("items") or ()) > 100:
		frappe.throw("超过 100 行的盘点单请在盘点单页面办")
	if doctype == "Sales Invoice" and not source and patch["fields"].get("return_against") and any(row.get("item_code") for row in (patch.get("tables") or {}).get("items") or ()):
		# 为什么：手写的红字没写减的是原应收哪一行，后来整块退认不出已经扣过，又冲一遍（#5281）。
		frappe.throw("扣某样货的钱要从原应收生成：from 写原应收，fields 写 update_stock 0（货没回来，不动库存），明细每行写 row（原应收那一行的行号）和 qty（负数），没扣的行写 _delete")
	header = {name: _value(meta, name, value, creating=True) for name, value in (patch.get("fields") or {}).items()}
	header = {name: value for name, value in header.items() if value is not None}
	if doctype == "Payment Entry" and header.get("remarks"):
		header["custom_remarks"] = 1   # 不勾这个，自己写的备注会被账本自动写的那句盖掉
	submit = bool(meta.is_submittable and patch.get("submit") is not False)
	shown = [_shown("单据类型", None, _(doctype))]
	tables, mapped = {}, []
	if source:
		_allowed(frappe.get_meta(source.get("doctype")))
		if str(source.get("name")).startswith("$"):
			source = {**source, "name": _made(documents, source["doctype"], source["name"])}
		said = str(patch["from"]["name"])
		shown.append(_shown("来源", None, f"第 {said[1:]} 步那张{_(source['doctype'])}" if said.startswith("$") else f"{_(source['doctype'])} {said}") | ({} if said.startswith("$") else {"said": _about(frappe.get_doc(source["doctype"], said))}))
	shown += [_shown(f"{_(meta.get_label(name))}（{name}）", None, value) | {"said": _said(meta, name, header)} for name, value in header.items()]
	for table, items in (patch.get("tables") or {}).items():
		for index, item in enumerate(items):
			values = _child_values(meta, table, {name: value for name, value in item.items() if not source or name not in ("row", "_delete")})
			if source:  # 每行写来源明细行号，改它带出的那一行或去掉；没列的行照官方底稿
				mapped.append({"table": table, "row": item.get("row"), **({"delete": True} if item.get("_delete") else {"values": values})})
			else:
				tables.setdefault(table, []).append(values)
			shown.append(_shown(f"明细 {table} 第 {index + 1} 行", None, "去掉这一行" if item.get("_delete")
				else _row_text(values, child := frappe.get_meta(meta.get_field(table).options))) | ({} if item.get("_delete") else {"said": _row_text(values, child, _said)}))
	shown.append(_shown("建完即提交", None, "是" if submit else "否"))
	# 写了过账日就锁住，否则 ERPNext 保存时改成今天，补记往日的单一张也办不成。
	doc = {**header, **tables, **({"set_posting_time": 1} if "posting_date" in header and meta.has_field("set_posting_time") else {})}
	if submit and doctype == "Purchase Invoice" and "is_return" not in header:   # 先付过的钱自动抵上
		doc.setdefault("allocate_advances_automatically", 1)
	if meta.has_field("bizhub_source_key"):
		doc["bizhub_source_key"] = _fresh_key(doctype, f"ai_dialog_agent:erpnext_document:{key}")
	target = {"doctype": doctype, "name": f"${ref}"}
	return (doctype, f"${ref}"), [
		{"op": "create", "ref": ref, "doctype": doctype, "key": key, "doc": doc, "submit": submit,
			**({"from": source, "rows": mapped} if source else {})},
		{"op": "verify", **target, "fields": {**header, "docstatus": int(submit)},
			"rows": [{"table": table, "index": index, "values": row} for table, rows in tables.items() for index, row in enumerate(rows)]},
		{"op": "comment", **target, "note": f"{why}新建{_(doctype)}" + (f"，照{_(source['doctype'])}生成" if source else ""), "key": key},
	], shown
