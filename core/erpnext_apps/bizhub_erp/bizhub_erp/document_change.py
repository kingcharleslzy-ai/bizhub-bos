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

import frappe
from frappe.model import no_value_fields, table_fields
from frappe.utils import cast, cint, flt, now_datetime

from bizhub_erp.ledger_apply import (
	_CLOSABLE_CLOSED_STATUS, _PAIR, PAYMENT_REFERENCE_DOCTYPES, _attached_urls, _fresh_key, _same_field_value, bills_to_redo,
	booked_together,
)

_ = partial(frappe._, lang="zh")  # 栏名和单据名都是写给老板看的；接口账号的语言是英文，不点名就写成“Remarks”“Job Worker”（#4863）
DISCARDED = "已弃用"
MAX_STEPS = 6  # 防一次请求失控批量改账
_EDIT_KEYS = frozenset({"fields", "rows", "status", "docstatus", "rename_to", "merge_into", "files"})
_CREATE_KEYS = frozenset({"doctype", "fields", "tables", "submit", "from", "offset", "split_batch"})
_SHAPES = {"fields": dict, "tables": dict, "from": dict, "offset": dict, "split_batch": dict, "rows": list, "files": list}
# 账号、权限、脚本、工作流、邮件、网站，以及公司、科目、底层流水、值班待办：要改由所有者在运维会话亲口说，不在改单口里办。
_DENIED_MODULES = frozenset({"Core", "Custom", "Integrations", "Desk", "Workflow", "Email", "Website"})
_DENIED_DOCTYPES = frozenset({
	"Company", "ToDo", "Email Account", "Email Domain", "GL Entry", "Stock Ledger Entry", "Payment Ledger Entry",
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
_ORDER_FIELDS = frozenset({"qty", "rate", "uom", "conversion_factor", "description"})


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


def plan(steps: list, *, actor: str, reason: str) -> dict:
	"""返回 ``actions``（交执行器）、``changes``（改前改后，给人看）、``expect``（预览指纹：内容或单据版本变了就对不上）、
	``documents``（每步办完是哪张单，修订和新建的写 ``$sN``，执行完换成单号）。已经是要的样子的步不出动作。

	时间线那句只写给人看的：为什么、改了哪几栏。谁代办的、凭哪几条来源、防重要用的键、快照叫什么放 ``trace``，由
	``page_apply`` 藏进标签属性。为什么：以前全写在正文里，老板点开一张回库单看到的是“建完即提交 是；重放键 8435771d…”（#4863）。"""
	if len(steps) > MAX_STEPS:
		frappe.throw(f"一次最多 {MAX_STEPS} 步，多了分几次办")
	why, many = f"{reason.strip().rstrip('。；')}。" if reason.strip() else "", len(steps) > 1
	actions, changes, versions, documents = [], [], {}, []
	for number, step in enumerate(steps, 1):
		with step_errors(number if many else None):
			patch, row_key = step.get("patch") or {}, str(step.get("row_key") or "").strip()
			allowed = _EDIT_KEYS if row_key else _CREATE_KEYS
			if not isinstance(patch, dict) or bool(patch) == bool(step.get("void")) or not row_key and not patch:
				frappe.throw("改单写 row_key 和 patch，作废写 row_key 和 void: true，新建只写 patch")
			if unknown := set(patch) - allowed:
				frappe.throw(f"patch 里不认识 {'、'.join(sorted(unknown))}，只能写 {'、'.join(sorted(allowed))}")
			for name in _SHAPES.keys() & patch.keys():
				if not isinstance(patch[name], _SHAPES[name]) or not all(isinstance(row, dict) for row in patch[name] if _SHAPES[name] is list):
					frappe.throw(f"{name} 要写成" + ("清单，每行 {row: 明细行号, 栏名: 新值}" if _SHAPES[name] is list else " {栏名: 值}"))
			key = digest([steps, number] if many else patch)[:24]
			target, part, shown = (_change(row_key, patch, f"s{number}", why, versions) if row_key
				else _create(patch, f"s{number}", why, key, documents))
			documents.append(target)
			actions += [dict(action, step=number, **({"trace": "；".join(filter(None, (actor, action.get("trace"))))}
				if action["op"] == "comment" else {})) for action in part]
			changes += [dict(row, label=f"第 {number} 步 {row['label']}") for row in shown] if many else shown
	return {"actions": actions, "changes": changes, "expect": digest([steps, versions, changes])[:32],
		"documents": [{"doctype": doctype, "name": str(name)} for doctype, name in documents]}


def _shown(label, before, after) -> dict:
	return {"field": label, "label": label, "before": before, "after": after}


def _text(changes) -> str:
	"""时间线里“改了什么”：栏名后面括号里的英文栏名、明细表名和行号编码是给调用方核对用的，不写给人看。"""
	return "；".join(re.sub(r"（[\w.]+）$", "", re.sub(r"^明细 \w+ (?=补?第)", "", row["label"]), flags=re.ASCII) + " "
		+ ("" if row["before"] is None else f"{row['before'] if row['before'] != '' else '空'}→")
		+ str("空" if row["after"] in (None, "") else row["after"]) for row in changes)


def _allowed(meta, doc=None):
	if meta.issingle or meta.istable:
		frappe.throw(f"{_(meta.name)}是系统设置或明细表，不在改单口里直接改；明细写在它那张单的 rows 里")
	if (meta.name in _DENIED_DOCTYPES or meta.module in _DENIED_MODULES and meta.name not in ("Notification", "Note")
			or meta.name == "Notification" and doc is None
			or doc and meta.name == "Note" and not doc.public and str(doc.get("bizhub_source_key") or "").startswith("bizhub:")):
		frappe.throw(f"{_(meta.name)}属账号权限、系统配置、底层流水或值班待办，不在改单口里办")


def _value(meta, key, value, *, creating=False):
	"""栏名、只读和数字日期写法先核一遍：原生保存遇到不认识的栏会丢掉、文字当数字会存成 0，都不报错。"""
	field = None if key in _SYSTEM_FIELDS else meta.get_field(key)
	if not field:
		frappe.throw(f"{_(meta.name)}没有能填的“{key}”栏" + ("（系统自己维护，请去掉）" if key in _SYSTEM_FIELDS else ""))
	label = f"{_(field.label or key)}（{key}）"
	if field.fieldtype in no_value_fields:
		frappe.throw(f"{label}不是能填值的栏；改明细写 rows，新建的明细写 tables")
	# 新建时只读栏也能填：有些是网页脚本代填的（如会计维度过滤明细的“会计维度”），后台新建得自己给。
	if field.is_virtual or field.read_only and not creating:
		frappe.throw(f"{label}是系统算出来或带出来的，请改它的来源栏")
	if value in (None, ""):
		return None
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


def _changed(row, values) -> dict:
	new = {key: _value(row.meta, key, value) for key, value in values.items()}
	return {key: value for key, value in new.items() if not _same_field_value(row.meta.get_field(key), row.get(key), value)}


def _change(row_key, patch, ref, why, versions, *, alone=False):
	doctype, _sep, name = (part.strip() for part in row_key.removeprefix("erpnext.document:").partition(":"))
	if not name or not frappe.db.exists("DocType", doctype):
		frappe.throw("row_key 写成“单据类型:单号”，如 Payment Entry:ACC-PAY-YYYY-NNNNN")
	_allowed(frappe.get_meta(doctype))
	if not frappe.db.exists(doctype, name):
		moved = frappe.get_meta(doctype).has_field("bizhub_prior_name") and frappe.db.get_value(doctype, {"bizhub_prior_name": name})
		frappe.throw(f"找不到{_(doctype)} {name}" + (f"；它是换站前的原单号，现在是 {moved}" if moved else ""))
	doc = frappe.get_doc(doctype, name)
	_allowed(doc.meta, doc)
	if not patch and not alone and doc.docstatus == 1 and (others := booked_together(doc)):
		# 货单和应收应付是一起记的：作废哪张都一起作废（和网页一样），应收应付先撤、货单后撤，各留各的底稿和时间线。
		group = [(f"{item.doctype}:{item.name}", _(item.doctype)) for item in ((*others, doc) if doctype in _PAIR else (doc, *others))]
		parts = [(label, *_change(key, {}, ref, why, versions, alone=True)[1:]) for key, label in group]
		return (doctype, name), [action for _label, part, _rows in parts for action in part], [
			dict(row, label=f"{label} {row['label']}") for label, _part, rows in parts for row in rows]
	if f"{doctype}:{name}" in versions:
		frappe.throw(f"{name} 在几步里只能出现一次，要改的栏写进同一步；一起记的货单和应收应付，作废写一张就都作废")
	versions[f"{doctype}:{name}"] = str(doc.modified)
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
	if special and len(patch) > 1:
		frappe.throw("关闭重开、提交草稿、改名、合并、挂附件各自单独办，不和改栏位写在一起")
	kind = next(iter(special), None)
	if kind == "files":
		return _files(doc, patch["files"], why)
	if kind in ("rename_to", "merge_into"):
		target, core, verify, shown = _rename(doc, str(patch[kind] or "").strip(), kind == "merge_into")
	elif kind == "status":
		target, core, verify, shown = _status(doc, patch["status"])
	elif kind == "docstatus":
		target, core, verify, shown = _submit(doc, patch["docstatus"])
	elif patch:
		target, core, verify, shown = _edit(doc, patch, ref)
	else:
		target, core, verify, shown = _void(doc, why)
	if not shown:
		return (doctype, name), [], []
	if core:
		core[0]["expected_modified"] = str(doc.modified)
	redo = bills_to_redo(doc) if core and core[0]["op"] == "revise" else []

	def backup(owner, attach_to=None):
		file_name = f"更正前快照-{owner.name.replace('/', '-').replace(':', '-')}-{now_datetime():%Y%m%d%H%M%S}.json"
		return file_name, {"op": "attach", "doctype": owner.doctype, "name": attach_to or owner.name, "file_name": file_name}

	renamed = target if core and core[0]["op"] == "rename" else None  # 改名后原名不在了，快照挂到新名上
	snapshot, attach = backup(doc, renamed)
	note = f"{why}{_text(shown)}"
	before, after = [], []
	for number, bill in enumerate(redo):  # 一起记的应收应付跟着重开：同样先留底、回读核账、时间线留一句
		versions[f"{bill.doctype}:{bill.name}"] = str(bill.modified)
		file_name, saved = backup(bill)
		new, mine = f"${ref}b{number}", f"{why}和它一起记的{_(doctype)}改了（{_text(shown)}），这张照改好的重开"
		before.append(saved)
		after += [{"op": "verify", "doctype": bill.doctype, "name": new, "fields": {"docstatus": 1}},
			*({"op": "comment", "doctype": bill.doctype, "name": item, "note": mine, "trace": f"改前原样见附件 {file_name}"} for item in (new, bill.name))]
	shown += [_shown(f"一起记的{_(bill.doctype)} {bill.name}", "有效", "照改好的重开，收付款挂回来") for bill in redo]
	core = [{"doctype": doctype, "name": name, **action} for action in core]
	return (doctype, target), [
		*(core + [attach] if renamed else [attach, *before] + core),
		*([{"op": "verify", "doctype": doctype, "name": target, **verify}] if verify else []),
		*({"op": "comment", "doctype": doctype, "name": item, "note": note, "trace": f"改前原样见附件 {snapshot}"}
			for item in dict.fromkeys((target, renamed or name))),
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
	if not new or not doc.meta.allow_rename or merge and doc.doctype in ("Batch", "Item"):
		frappe.throw(f"{_(doc.doctype)}不能{'合并' if merge else '改名'}（没写新名、单据没开放改名，或批次货品合并要重算库存）")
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


def _void(doc, why):
	if doc.docstatus == 1:
		return doc.name, [{"op": "cancel", "require_active": True}], {"fields": {"docstatus": 2}}, [_shown("提交状态", "有效", "作废")]
	# 草稿不做物理删除，只标【已弃用】留痕（所有者 12-10）；状态栏有“已弃用”的一并改，免得按状态取数还当在产（#4589）。
	values = {}
	remark = next((key for key in ("remarks", "description") if (df := doc.meta.get_field(key)) and not df.read_only and not df.is_virtual), None)
	if remark and DISCARDED not in str(doc.get(remark) or ""):
		values[remark] = "\n".join(filter(None, [doc.get(remark), f"【{DISCARDED}】{why.removesuffix('。')}"]))
	status = doc.meta.get_field("status")
	if status and DISCARDED in str(status.options or "").split("\n") and doc.status != DISCARDED:
		values["status"] = DISCARDED
	shown = [_shown("草稿", "保留", "标成已弃用，不删")] if values or not remark else []
	return doc.name, [{"op": "edit", "values": values}] if values else [], {"fields": {**values, "docstatus": 0}}, shown


def _edit(doc, patch, ref):
	meta, header = doc.meta, _changed(doc, patch.get("fields") or {})
	_check_payment_account(doc, header)
	lines = {row.name: row for row in doc.get_all_children()}
	edits, deletes, appends = [], [], []
	for item in patch.get("rows") or ():
		line = str(item.get("row") or "")
		values = {key: value for key, value in item.items() if key not in ("row", "_delete", "table", "idx")}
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
	shown = [_shown(f"{_(meta.get_label(key))}（{key}）", doc.get(key), value) for key, value in header.items()]
	for row, values in edits:
		shown += [_shown(f"明细 {row.parentfield} 第 {row.idx} 行 {_(row.meta.get_label(key))}（{key}）", row.get(key), value)
			for key, value in values.items()]
	shown += [_shown(f"明细 {row.parentfield} 第 {row.idx} 行（{row.name}）", _row_text(row), "删掉这一行") for row in deletes]
	verify_rows, counts = [], {table: len(rows) for table, rows in kept.items()}
	for row, values in edits:
		verify_rows.append({"table": row.parentfield, "index": kept[row.parentfield].index(row), "values": values})
	for table, values in appends:
		verify_rows.append({"table": table, "index": counts[table], "values": values})
		counts[table] += 1
		shown.append(_shown(f"明细 {table} 补第 {counts[table]} 行", None, _row_text(values, frappe.get_meta(meta.get_field(table).options))))
	verify = {"fields": header, "rows": verify_rows, "table_counts": counts}
	whole = {"op": "edit", "values": header, "rows": [{"table": row.parentfield, "row": row.name, "values": values} for row, values in edits],
		"deletes": [{"table": row.parentfield, "row": row.name} for row in deletes],
		"appends": [{"table": table, "values": values} for table, values in appends]}
	header_free = all(meta.get_field(key).allow_on_submit for key in header)
	rows_free = all(meta.get_field(table).allow_on_submit for table in tables if table in {row.parentfield for row in deletes} | {t for t, _v in appends}
		) and all(meta.get_field(row.parentfield).allow_on_submit or all(row.meta.get_field(key).allow_on_submit for key in values)
			for row, values in edits)
	# 合一销售单（直接出库）换批次要连库存一起重过，不能原地改。
	if doc.get("update_stock") and any("batch_no" in values for _row, values in [*edits, *appends]):
		rows_free = False
	if not shown or doc.docstatus == 0 or header_free and rows_free:
		return doc.name, [whole], verify, shown
	first = [{"op": "edit", "values": header}] if header else []
	if header_free and list(tables) == ["items"] and (items := _order_items(doc, edits, gone, appends)) is not None:
		return doc.name, [*first, {"op": "order_items", "items": items, "allow_structural": True}], verify, shown
	if header_free and list(tables) == ["references"] and (moved := _references(doc, edits, gone, appends)) is not None:
		return doc.name, [*first, *moved[0]], {"fields": header, "payment_references": moved[1]}, shown
	# 其余已提交的单：原生作废＋修订。底稿和网页读到的同一个样子；过账日期锁住（原生修订会改成今天），回读再核。
	after = {**json.loads(frappe.as_json(doc.as_dict())), **header}
	if meta.has_field("set_posting_time") and "set_posting_time" not in header:
		after["set_posting_time"] = 1
	for key in ("posting_date", "transaction_date"):
		if meta.has_field(key) and key not in header and doc.get(key):
			verify["fields"] = {**verify["fields"], key: str(doc.get(key))}
	new_values = {row.name: values for row, values in edits}
	for table in tables:
		after[table] = [{**row, **new_values.get(row["name"], {})} for row in after[table] if row["name"] not in gone] + [
			dict(values) for name, values in appends if name == table]
	return f"${ref}", [{"op": "revise", "ref": ref, "doc": _amended_copy(after)}], verify, shown


def _amended_copy(doc: dict) -> dict:
	"""照原生“修订”复制：系统栏和子表行号不带，其余（含不复制栏）照抄，行序照旧。"""
	return {key: [_amended_copy(row) for row in value] if isinstance(value, list) and value and isinstance(value[0], dict) else value
		for key, value in doc.items() if key not in _COPY_SKIP and not key.startswith("_")}


def _row_text(row, meta=None) -> str:
	"""``meta`` 不给就是账上已有的行，只说列表里显示的那几栏；要新加的行（一串值）给明细表的 ``meta``，写了的都说。"""
	keys, meta = row if meta else [df.fieldname for df in row.meta.fields if df.in_list_view], meta or row.meta
	return "，".join(f"{_(meta.get_label(key))} {row.get(key)}" for key in keys if row.get(key) not in (None, ""))


def _child_values(meta, table, values) -> dict:
	field = meta.get_field(table)
	if not field or field.fieldtype not in table_fields:
		frappe.throw(f"{_(meta.name)}没有“{table}”这张明细表")
	child = frappe.get_meta(field.options)
	new = {key: _value(child, key, value, creating=True) for key, value in values.items()}
	return {key: value for key, value in new.items() if value is not None}


def _order_items(doc, edits, gone, appends):
	"""已提交订单只改明细：ERPNext 自带“更新明细”认的栏才走它，不作废下游单；有别的栏就回空，走修订。"""
	date = _ORDER_DATE.get(doc.doctype)
	allowed, changed = _ORDER_FIELDS | {date}, {row.name: values for row, values in edits}
	if (not date or any(set(values) - allowed for values in changed.values()) or any(
			not {"item_code", "qty"} <= set(values) or set(values) - allowed - {"item_code", "warehouse", "fg_item", "fg_item_qty"}
			for _table, values in appends)):
		return None
	due = {date: str(doc.get(date))} if doc.get(date) else {}
	return [{"docname": row.name, **changed.get(row.name, {})} for row in doc.items if row.name not in gone] + [
		{**due, **values} for _table, values in appends]


def _references(doc, edits, gone, appends):
	"""已提交收付款只改核销：先撤变了的那几对、再按新数挂（自带付款对账），收付款单不作废。认不了的回空，走修订。"""
	if doc.doctype != "Payment Entry" or any(set(values) != {"allocated_amount"} for _row, values in edits) or any(
			set(values) != {"reference_doctype", "reference_name", "allocated_amount"} for _table, values in appends):
		return None
	changed, before, after = {row.name: values for row, values in edits}, defaultdict(float), defaultdict(float)
	for row in doc.references:
		pair = (row.reference_doctype, row.reference_name)
		before[pair] += flt(row.allocated_amount)
		after[pair] += 0 if row.name in gone else flt(changed.get(row.name, row).get("allocated_amount"))
	for _table, values in appends:
		after[(values["reference_doctype"], values["reference_name"])] += flt(values["allocated_amount"])
	if any(doctype not in PAYMENT_REFERENCE_DOCTYPES for doctype, _name in after) or min(after.values()) < 0:
		return None

	def rows(pairs, **extra):
		return [{"reference_doctype": pair[0], "reference_name": pair[1], **{key: after[pair] for key in extra}} for pair in pairs]

	moved = [pair for pair in after if abs(before.get(pair, 0) - after[pair]) >= 0.005]
	off, on = [pair for pair in moved if before.get(pair, 0) > 0.005], [pair for pair in moved if after[pair] > 0.005]
	return [*([{"op": "unreconcile", "references": rows(off)}] if off else []),
		*([{"op": "reconcile", "allocations": rows(on, allocated_amount=1)}] if on else [])], rows(
			[pair for pair in after if after[pair] > 0.005], allocated_amount=1)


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
	trace = f"重放键 {key}"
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
				*({"op": "comment", "doctype": doctype, "name": name, "note": why + _text(shown), "trace": trace}
					for doctype, name in ((invoice_type, invoice_no), (voucher_type, voucher_no)))], shown
		spec = {name: patch["split_batch"].get(name) for name in ("batch", "warehouse", "qty", "new_batch_id")}
		shown = [_shown(f"批次 {spec['batch']} 在 {spec['warehouse']} 拆出新批次 {spec['new_batch_id']}", None, spec["qty"])]
		return ("Batch", spec["new_batch_id"]), [{"op": "split_batch", "ref": ref, **spec, "key": key},
			*({"op": "comment", "doctype": "Batch", "name": name, "note": why + _text(shown), "trace": trace} for name in (spec["batch"], f"${ref}"))], shown
	doctype, source = str(patch.get("doctype") or "").strip(), patch.get("from")
	if not doctype or not (source or patch.get("fields")):
		frappe.throw("新建要写 doctype（单据类型）和 fields（表头栏），从来源单生成写 from")
	meta = frappe.get_meta(doctype)
	_allowed(meta)
	if doctype == "Payment Entry" and "clearance_date" in (patch.get("fields") or {}):
		frappe.throw("银行对账日期（clearance_date）由银行对账填，新建时不写")
	if doctype == "Stock Reconciliation" and len((patch.get("tables") or {}).get("items") or ()) > 100:
		frappe.throw("超过 100 行的盘点单请在盘点单页面办")
	header = {name: _value(meta, name, value, creating=True) for name, value in (patch.get("fields") or {}).items()}
	header = {name: value for name, value in header.items() if value is not None}
	submit = bool(meta.is_submittable and patch.get("submit") is not False)
	shown = [_shown("单据类型", None, _(doctype))]
	tables, mapped = {}, []
	if source:
		_allowed(frappe.get_meta(source.get("doctype")))
		if str(source.get("name")).startswith("$"):
			number = cint(source["name"][1:])
			if not 1 <= number <= len(documents) or documents[number - 1][0] != source["doctype"]:
				frappe.throw("from.name 的 $序号 要指前面办出这种单据的那一步")
			source = {**source, "name": documents[number - 1][1]}
		shown.append(_shown("来源", None, f"{_(source['doctype'])} {patch['from']['name']}"))
	shown += [_shown(f"{_(meta.get_label(name))}（{name}）", None, value) for name, value in header.items()]
	for table, items in (patch.get("tables") or {}).items():
		for index, item in enumerate(items):
			values = _child_values(meta, table, {name: value for name, value in item.items() if not source or name not in ("row", "_delete")})
			if source:  # 每行写来源明细行号，改它带出的那一行或去掉；没列的行照官方底稿
				mapped.append({"table": table, "row": item.get("row"), **({"delete": True} if item.get("_delete") else {"values": values})})
			else:
				tables.setdefault(table, []).append(values)
			shown.append(_shown(f"明细 {table} 第 {index + 1} 行", None, "去掉这一行" if item.get("_delete")
				else _row_text(values, frappe.get_meta(meta.get_field(table).options))))
	shown.append(_shown("建完即提交", None, "是" if submit else "否"))
	doc = {**header, **tables}
	if meta.has_field("bizhub_source_key"):
		doc["bizhub_source_key"] = _fresh_key(doctype, f"ai_dialog_agent:erpnext_document:{key}")
	target = {"doctype": doctype, "name": f"${ref}"}
	return (doctype, f"${ref}"), [
		{"op": "create", "ref": ref, "doctype": doctype, "key": key, "doc": doc, "submit": submit,
			**({"from": source, "rows": mapped} if source else {})},
		{"op": "verify", **target, "fields": {**header, "docstatus": int(submit)},
			"rows": [{"table": table, "index": index, "values": row} for table, rows in tables.items() for index, row in enumerate(rows)]},
		{"op": "comment", **target, "note": f"{why}新建{_(doctype)}" + (f"，照{_(source['doctype'])}生成" if source else ""), "trace": trace},
	], shown
