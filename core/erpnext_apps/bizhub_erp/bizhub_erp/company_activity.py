"""公司动态：某几天里提交、作废、更正的正式单据，一件业务一行（报表 Company Activity 的算法）。

页面和总管读同一份（页面取数合同，所有者 12-12，#4271）：发票和它的发货、收货按官方关联并成一件，作废后修订的折叠成一件，
同一个来由的几张合成一条（``one_matter``），补记单独一组；算法只在这里和企业钩子 ``bizhub_company_activity`` 里，网页只显示、求和。
照搬后台 ``native_company_activity.py`` 和 ``company_activity_projection.py`` 正在跑的那条路（业务日口径），
字段和说法逐字不变；后台那份等页面和其它调用方都转过来后再删（#4271 第四步）。

权限按登录人：每类单据先核读权限，没权的整类跳过（不算没读全）；单据都经 ``frappe.get_list`` 读，只回本人能读的单。
企业钩子 ``bizhub_company_activity``（hooks.py 里点名一个函数，返回一份贡献）可以给：库存单怎么认来源和分类、
明细怎么补规格、标题数量怎么说、另外的来源（如生长日报、回款）和单据类型的小标签。
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any, Callable
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import frappe
from erpnext import get_default_company

from bizhub_erp.document_change import _first
from bizhub_erp.production_attention import run_crystal_id
from bizhub_erp.stock_batch_rules import batch_label

SALES = "erpnext_sales_activity"
PROCUREMENT = "erpnext_procurement_activity"
STOCK = "erpnext_inventory"
CHANGES = "erpnext_changes"
MATTER = "matter"
MAX_DAYS = 31

_DOC_FIELDS = (
	"name", "posting_date", "transaction_date", "business_date", "creation", "modified", "owner",
	"modified_by", "docstatus", "amended_from", "bizhub_source", "bizhub_source_key",
	"bizhub_source_message", "remarks", "customer", "customer_name", "supplier", "supplier_name",
	"party", "party_name", "grand_total", "outstanding_amount", "paid_amount", "unallocated_amount",
	"payment_type", "mode_of_payment", "due_date", "payer_entity", "po_no", "lr_no", "lr_date",
	"bill_no", "bill_date", "invoice_no", "direction", "is_return", "update_stock", "per_billed", "per_received",
	"operation", "operator", "purpose", "stock_entry_type", "voucher_type", "total_debit", "currency", "paid_from_account_currency",
)
_PAIR_FIELDS = {
	"Sales Invoice": ("Delivery Note", "delivery_note", "dn_detail", "against_sales_invoice", "si_detail", "customer"),
	"Purchase Invoice": ("Purchase Receipt", "purchase_receipt", "pr_detail", "purchase_invoice", "purchase_invoice_item", "supplier"),
}
_DOCTYPES = {
	SALES: {"Sales Invoice": "posting_date", "Delivery Note": "posting_date", "Sales Order": "transaction_date",
			"Payment Entry": "posting_date", "VAT Invoice": "posting_date"},
	PROCUREMENT: {"Purchase Invoice": "posting_date", "Purchase Receipt": "posting_date", "Purchase Order": "transaction_date",
				  "Payment Entry": "posting_date", "VAT Invoice": "posting_date", "Journal Entry": "posting_date"},
	STOCK: {"Stock Entry": "posting_date", "Stock Reconciliation": "posting_date",
			"Subcontracting Order": "transaction_date", "Subcontracting Receipt": "posting_date"},
}
# 自己没有“登记”那一行、但改了要让人看见的。
_EDITED_IN_PLACE = ("Production Run", "Work Order", "Customer", "Supplier", "Item", "Item Price")
_NATIVE_MODULES = {STOCK: "inventory", SALES: "sales", PROCUREMENT: "procurement"}
_TABLE_FIELDS = ("items", "service_items")
_PRICE = re.compile(r" ?[¥$€£] ?-?[\d,.]+")  # 大屏的字里不带钱，电视上不给看


@dataclass(frozen=True)
class Window:
	"""要读的那几天（本地时区的起止时刻，止不含）。

	``by_registration``：按登记日算（这几天登记了什么，不管业务日），大屏“今日 AI 工作量”数的是这个；
	默认按业务日（公司动态页、今日动态）。"""

	first: datetime
	last: datetime
	by_registration: bool = False


@dataclass
class Hooks:
	"""企业钩子给的：分类、明细补充、数量说法。都不给就只按通用说法。"""

	classify: Callable[[str, dict, tuple | None], tuple | None] | None = None
	prepare_line_facts: Callable[[list], Callable | None] | None = None
	child_rows: Callable[[str, dict, list], list] | None = None
	activity_lines: Callable[[list, list], list] | None = None
	quantity_summary: Callable[[list, str], str] | None = None
	screen_label: Callable[[str, str], str] | None = None


@dataclass
class Contribution:
	native_modules: dict = field(default_factory=dict)
	native: list = field(default_factory=list)
	draft_sources: list = field(default_factory=list)
	sources: list = field(default_factory=list)
	tag_labels: dict = field(default_factory=dict)
	agent_source_kinds: set = field(default_factory=set)


def local_zone():
	return ZoneInfo(frappe.utils.get_system_timezone() or "Asia/Shanghai")


def contribution() -> Contribution:
	merged = Contribution(tag_labels={"sales_payment": "收款", "procurement_batch": "采购单"})
	for path in frappe.get_hooks("bizhub_company_activity"):
		part = frappe.get_attr(path)() or {}
		merged.native_modules.update(part.get("native_modules") or {})
		merged.native.extend(filter(None, [part.get("native")]))
		merged.draft_sources.extend(part.get("draft_sources") or ())
		merged.sources.extend(part.get("sources") or ())
		merged.tag_labels.update(part.get("tag_labels") or {})
		merged.agent_source_kinds.update(part.get("agent_source_kinds") or ())
	return merged


# ---- 读单据（和后台读 ERPNext 接口回来的样子一致：日期、时刻是文字，小数是浮点） ----

def _plain(value):
	if isinstance(value, datetime | date | timedelta):
		return str(value)
	if isinstance(value, Decimal):
		return float(value)
	return value


def _row(row) -> dict:
	return {key: _plain(value) for key, value in dict(row).items()}


def _document(row) -> dict:
	"""整张单的样子和接口读单一致：没填的栏不带。"""
	return {key: _plain(value) for key, value in dict(row).items() if value is not None}


def can_read(doctype) -> bool:
	return bool(frappe.db.exists("DocType", doctype)) and frappe.has_permission(doctype, "read")


def read_list(doctype, *, fields, filters=None, or_filters=None) -> list[dict]:
	"""按单号从小到大读：同一件业务有几张单（如一次入库拆成两张库存单）时，认号小的那张当这件的原单，
	和后台接口读回的先后一致（接口不带排序时数据库按单号给）。"""
	return [_row(row) for row in frappe.get_list(doctype, fields=fields, filters=filters or [], or_filters=or_filters or [],
												 order_by=f"`tab{doctype}`.`name` asc", limit_page_length=0)]


def read_documents(doctype, names) -> dict[str, dict]:
	"""整张单（单头全部栏和明细表）一次批量读：单头一次列表，明细表按单号名单一次读。只回本人能读的单。"""
	names = sorted(set(names))
	if not names:
		return {}
	docs = {row["name"]: _document(row) for row in frappe.get_list(doctype, fields=["*"], filters=[["name", "in", names]],
																	 order_by="name asc", limit_page_length=0)}
	if not docs:
		return docs
	meta = frappe.get_meta(doctype)
	for fieldname in _TABLE_FIELDS:
		table = meta.get_field(fieldname)
		if not table or table.fieldtype != "Table":
			continue
		for doc in docs.values():
			doc[fieldname] = []
		rows = frappe.get_all(table.options, fields=["*"], order_by="idx asc", limit_page_length=0, filters=[
			["parent", "in", list(docs)], ["parenttype", "=", doctype], ["parentfield", "=", fieldname]])
		for row in rows:
			docs[row.parent][fieldname].append(_document(row))
	return docs


# ---- 说法里共用的小件 ----

def plain_number(value):
	try:
		number = Decimal(str(value).replace(",", ""))
	except InvalidOperation:
		return None
	if not number.is_finite():
		return None
	if number == number.to_integral_value():
		return str(number.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
	return format(number.normalize(), "f")


def registered_by_kind(kind, agent_kinds=frozenset()) -> str:
	"""谁登记的：微信、邮件识别和各自动代理算 AI，manual_*、review*、页面录入算人工，其余算系统。
	大屏字幕的来源标签和“今日 AI 工作量”都只看这一个字段。来源写法：msg=微信消息识别登记，page=页面人工录入，
	mail=邮件识别，alloc/taxinv=系统分摊与税票导入（10-31 线上核过近 10 天全部来源写法）。"""
	kind = str(kind or "").lower()
	if kind.startswith(("manual", "review")) or kind == "page":
		return "human"
	if kind.startswith("wechat") or kind in {"msg", "ocr", "auto"}:
		return "ai_wechat"
	if kind.startswith("mail"):
		return "ai_mail"
	if "agent" in kind or kind in agent_kinds:
		return "ai"
	return "system"


def _iso(value: datetime) -> str:
	"""登记时间按站点时区给（带 +08:00）：总管、ERPNext 报表页直接读这一栏，给世界时会差 8 小时，
	凌晨登记的日期还错一天（体检 12-19 P1-7）。"""
	stamp = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
	return stamp.astimezone(local_zone()).isoformat()


def activity_item(*, key, module, action, business_date, recorded_at, source_ref, evidence_refs,
				  doc_type=None, sequence=0, content=None, registered_by=None, agent_kinds=frozenset(), **extra):
	stamp = recorded_at.replace(tzinfo=timezone.utc) if recorded_at.tzinfo is None else recorded_at
	day = date.fromisoformat(str(business_date)[:10]) if business_date else None
	zone = local_zone()
	item = {
		"activity_ref": key, "module": module, "action": action, "sequence": sequence,
		"effect_kind": "actual", "business_date": day.isoformat() if day else None,
		"recorded_at": _iso(stamp), "recorded_date": stamp.astimezone(zone).date().isoformat(),
		"is_late_entry": bool(day and day < stamp.astimezone(zone).date()),
		"source_ref": source_ref, "evidence_refs": evidence_refs,
		"registered_by": registered_by or registered_by_kind(str(source_ref).partition(":")[0], agent_kinds),
		"document_type": doc_type,
		**(content or {"title": "正式登记", "business_summary": "原记录没有可展开业务明细", "details": [], "subjects": [],
					   "content_status": "unavailable"}),
	}
	item.update(extra)
	return item


def _stamp(value):
	stamp = datetime.fromisoformat(str(value))
	return stamp if stamp.tzinfo else stamp.replace(tzinfo=local_zone())


# ---- 原生单据：读、配对、折叠、合并、说成一件 ----

def _is_allowance(doctype, doc):
	"""只少收钱、不退货的红字单：明细里一行货品都没有（账本自带的写法，折让行只有名目和金额）。

	为什么：折让以前跟退货一个说法，写成“销售退货 · 1 个 · 已冲红”，看的人以为货退回来了。"""
	return doctype == "Sales Invoice" and bool(doc.get("is_return")) and not any(
		row.get("item_code") for row in doc.get("items") or ())


def _activity_group(doctype, doc, scope, hooks):
	returning = bool(doc.get("is_return"))
	if _is_allowance(doctype, doc):
		group = ("sales_return_inbound", "销售折让", "")
	elif doctype in {"Sales Invoice", "Delivery Note"}:
		group = ("sales_return_inbound" if returning else "sales_batch", "销售退货" if returning else "销售", "")
	else:
		# 收货收进外协仓：这家做完没送回，直接转给下一家了，不能说成回库。
		passed_on = doctype == "Subcontracting Receipt" and doc.get("supplier_warehouse") in {
			row.get("warehouse") for row in doc.get("items") or ()}
		group = {
			"VAT Invoice": ("vat_invoice", "开票" if scope == SALES else "收票", ""),
			"Purchase Invoice": ("procurement_batch", "采购退货" if returning else "采购", ""),
			"Purchase Receipt": ("procurement_batch", "采购退货" if returning else "采购到货", ""),
			"Purchase Order": ("purchase_order", "采购下单", ""),
			"Payment Entry": ("sales_payment", "收款", "") if scope == SALES else ("purchase_payment", "付供应商", ""),
			"Sales Order": ("sales_order", "客户下单", ""),
			# 对账拿红字票抵欠款时账本自动生成的凭证，没有钱退出去，自带翻译却叫“退款”；人记的退款照旧。
			"Journal Entry": ("journal_entry", "红字抵欠款" if doc.get("is_system_generated") and "Note" in doc["voucher_type"] else "补记上年欠款" if ":expense:" in str(doc.get("bizhub_source_key") or "") else frappe._(doc.get("voucher_type"), lang="zh"), ""),
			# 仓库之间挪货不列（所有者 12-01：内部调拨隐藏）；委外发料和它挂的委外订单说的是同一次实物移动，只列订单。
			"Stock Entry": None if doc.get("purpose") == "Material Transfer" or doc.get("subcontracting_order") else ("Stock Entry", frappe._(doc.get("stock_entry_type"), lang="zh"), ""),
			"Stock Reconciliation": ("Stock Reconciliation", "库存调账", ""),
			"Subcontracting Order": ("subcontracting_order", "委外发出", ""),
			"Subcontracting Receipt": ("subcontracting_receipt", "转下一家" if passed_on else "委外回库", ""),
		}.get(doctype)
	return hooks.classify(doctype, doc, group) if hooks.classify else group


def _read_activity_documents(company, scope, doctypes, draft_filters, hooks, window):
	entries = {}
	first, last = window.first, window.last
	day_start, day_end = first.date().isoformat(), (last.date() - timedelta(days=1)).isoformat()
	start, end = (stamp.replace(tzinfo=None).isoformat(sep=" ") for stamp in (first, last))

	def stamp_range(fieldname):
		return [[fieldname, ">=", start], [fieldname, "<", end]]

	for doctype, day_field in doctypes.items():
		if not can_read(doctype):
			# 本人没有这类单据的读权限：整类不看，不算没读全。
			continue
		filters = [list(item) for item in draft_filters] if draft_filters else [["company", "=", company]]
		if doctype == "VAT Invoice":
			filters.append(["direction", "=", "销项" if scope == SALES else "进项"])
		if doctype == "Payment Entry":
			filters.extend([["party_type", "=", "Customer"], ["payment_type", "=", "Receive"]] if scope == SALES
						   else [["party_type", "=", "Supplier"], ["payment_type", "=", "Pay"]])
		if doctype == "Purchase Order":
			filters.append(["is_subcontracted", "=", 0])
		if doctype in _PAIR_FIELDS or doctype == "Journal Entry":
			# 期初应收应付是开账前的旧账，不算当天买卖（所有者 12-23 定，和账本自带销售分析、采购分析同一口径）。
			filters.append(["is_opening", "=", "No"])
		if doctype == "Stock Reconciliation":
			filters.append(["purpose", "!=", "Opening Stock"])
		visible = [["docstatus", "=", 0 if draft_filters else 1]]
		selections = [filters + visible + stamp_range("creation")]
		statuses = visible if draft_filters else [["docstatus", "in", [1, 2]]]
		for day in ([] if window.by_registration else [day_field, "bill_date"] if doctype == "Purchase Invoice" else [day_field]):
			selections.append(filters + statuses + [[day, "between", [day_start, day_end]]])
		selections.append(filters + [["voided", "=", 1] if draft_filters else ["docstatus", "=", 2], *stamp_range("modified")])
		names = dict.fromkeys(row["name"] for selection in selections for row in read_list(doctype, fields=["name"], filters=selection))
		docs = read_documents(doctype, names)
		entries.update({(doctype, name): docs[name] for name in names if name in docs and _activity_group(doctype, docs[name], scope, hooks)})
	# 从没入过账、只是丢弃的草稿不算一件事：自带的“丢弃”和作废落在同一个状态，真作废的才有“从已提交到已作废”那条自带修改记录（#5098）。
	gone = {name for (_doctype, name), doc in entries.items() if doc["docstatus"] == 2}
	booked = gone and {*frappe.get_all("Version", filters={"ref_doctype": ["in", list(doctypes)], "docname": ["in", gone],
		"data": ["like", '%["docstatus",1,2]%']}, pluck="docname"),  # 盘点单的修改记录是后来才打开的，早先作废的看冲掉的库存流水
		*frappe.get_all("Stock Ledger Entry", filters={"voucher_no": ["in", gone], "is_cancelled": 1}, pluck="voucher_no")}
	return {key: doc for key, doc in entries.items() if key[1] not in gone or key[1] in booked}


def _child_values(doc, fieldname):
	return {row[fieldname] for row in doc.get("items") or () if row.get(fieldname)}


def _parents_for_child_links(doctype, links):
	child = f"{doctype} Item"
	criteria = [[child, fieldname, "in", sorted(values)] for fieldname, values in links if values]
	if not criteria or not can_read(doctype):
		return set()
	rows = read_list(doctype, fields=["name"], filters=[["docstatus", "=", 1]], or_filters=criteria)
	return {row["name"] for row in rows}


def _linked_movements(doctype, invoices, movements):
	"""按 ERPNext 明细上的挂接两头都找。"""
	movement_type, forward, line_field, reverse, reverse_line, party = _PAIR_FIELDS[doctype]
	# 作废的也配：发货连应收一起作废是一件事，以前只配生效的，作废后动态里一件变两条。作废的只跟作废的配、只认明细上的挂接。
	active = [doc for doc in invoices if doc["docstatus"] in (1, 2)]
	if not active:
		return {}
	needed = set().union(*(_child_values(doc, forward) for doc in active))
	needed.update(_parents_for_child_links(movement_type, (
		(reverse, {doc["name"] for doc in active}),
		(reverse_line, set().union(*(_child_values(doc, "name") for doc in active))),
		("name", set().union(*(_child_values(doc, line_field) for doc in active))),
	)))
	if can_read(movement_type):
		movements.update(read_documents(movement_type, needed - movements.keys()))
	pairs = {}
	for doc in active:
		linked_names, linked_rows = _child_values(doc, forward), _child_values(doc, line_field)
		eligible = [movement for movement in movements.values() if movement["docstatus"] == doc["docstatus"]
					and doc.get("company") == movement.get("company")
					and doc.get(party) == movement.get(party)
					and bool(doc.get("is_return")) == bool(movement.get("is_return"))]
		linked = [movement for movement in eligible if movement["name"] in linked_names
				  or linked_rows & _child_values(movement, "name")
				  or doc["name"] in _child_values(movement, reverse)
				  or _child_values(doc, "name") & _child_values(movement, reverse_line)]
		if linked:
			pairs[doc["name"]] = linked
	return pairs


def _invoices_for_movements(doctype, documents):
	"""发货、收货和发票不在同一天时，也把另一头找回来。"""
	movement_type, forward, forward_line, reverse, reverse_line, _ = _PAIR_FIELDS[doctype]
	active = [doc for (dt, _), doc in documents.items() if dt == movement_type and doc["docstatus"] == 1]
	if not active or not can_read(doctype):
		return {}
	needed = set().union(*(_child_values(doc, reverse) for doc in active))
	needed.update(_parents_for_child_links(doctype, (
		(forward, {doc["name"] for doc in active}),
		(forward_line, set().union(*(_child_values(doc, "name") for doc in active))),
		("name", set().union(*(_child_values(doc, reverse_line) for doc in active))),
	)))
	needed = {name for name in needed if (doctype, name) not in documents}
	docs = read_documents(doctype, needed)
	return {(doctype, name): docs[name] for name in sorted(needed) if name in docs}


def _line_facts(row):
	uom = row.get("uom") or row.get("stock_uom") or ""
	return {"item_name": row.get("item_name") or row.get("item_code") or "",
			"batch": batch_label(row.get("batch_no"), row.get("item_code")),
			"spec": row.get("spec") or "", "qty": row.get("qty"),
			"uom": "件" if uom == "Nos" else uom,  # 和网页 sayUom 同一个说法
			"rate": row.get("rate"), "amount": row.get("amount"), "group": row.get("item_group") or "", **_received(row)}


def _received(row):
	"""采购收货、委外回库的官方栏位分良品（``qty``）、次品（``rejected_qty``）和实收：有次品才带，没有的行照旧。

	只显示良品数容易让人误以为次品漏登。委外回库时，账本把次品的加工费也摊到良品上。
	展示给用户时按加工方报价计算，每片加工费 × 实收。"""
	facts = {}
	if row.get("rejected_qty"):
		facts = {key: row.get(key) for key in ("received_qty", "rejected_qty", "warehouse", "rejected_warehouse")}
	if row.get("service_cost_per_qty") and row.get("received_qty"):
		facts.update(rate=row["service_cost_per_qty"], amount=row["service_cost_per_qty"] * row["received_qty"])
	return facts


def _shown_rows(doctype, doc, rows):
	"""一件货在单据里只列一次。

	ERPNext 的“重新包装”（Repack）、组装完工（Manufacture）把用掉的记一行出、做成的记一行进：换批次的移库也只能这样记。
	动态只列进的那一行（变成了什么、去了哪）。为什么：12-07 委外外发每件列了两遍，标题克数也翻倍，
	所有者以为账重复记了两遍；账本身没重复。"""
	if doctype == "Stock Entry" and doc.get("purpose") in ("Repack", "Manufacture"):
		return [row for row in rows if row.get("t_warehouse")]
	return rows


def _stocktake_change(row):
	return Decimal(str(row.get("current_qty") or 0)), Decimal(str(row.get("qty") or 0))


def _stocktake_summary(doc, uom_of):
	"""盘点单：标题只说账面差额，不说盘后总数；明细逐行写“账面 现在 → 改成”。

	为什么：盘点单每行记的是盘后数量，合计是这些货的全部账面（如贵金属盘点更正单账面总重数千克），
	真正改动的只是差额（如几十克）；把盘后总数当成当天的量会被误看成当天新盘入几千克。"""
	totals = defaultdict(Decimal)
	for row in doc.get("items") or ():
		before, after = _stocktake_change(row)
		totals[uom_of(row)] += after - before
	change = "、".join(f"{'+' if qty > 0 else ''}{plain_number(qty)} {unit}".strip() for unit, qty in totals.items() if qty)
	return f"账面 {change}" if change else "账面不变"


def _quantity_summary(lines):
	totals = defaultdict(Decimal)
	for row in lines:
		if row["uom"]:
			totals[row["uom"]] += abs(Decimal(str(row["qty"] or 0)))
	return "、".join(f"{plain_number(qty)} {unit}" for unit, qty in totals.items() if qty)


def _rejected_summary(lines):
	"""标题数的是实收；有次品的再写明良品、次品各多少。"""
	units = {line["uom"] for line in lines if line.get("rejected_qty")}
	if not units:
		return ""
	good = _quantity_summary([line for line in lines if line["uom"] in units])
	bad = _quantity_summary([{**line, "qty": line.get("rejected_qty")} for line in lines])
	return "（" + "，".join(f"{word} {text}" for word, text in (("良品", good), ("次品", bad)) if text) + "）"


def accounts_of(*roles):
	return frappe.get_all("Has Role", filters={"role": ["in", roles], "parenttype": "User"}, pluck="parent")


def _is_void(doc):
	return doc["docstatus"] == 2 or bool(doc.get("voided"))


def message_source(doc):
	for fieldname in ("bizhub_source_message", "bizhub_source", "source_detail", "bizhub_source_key"):
		value = unquote(str(doc.get(fieldname) or ""))
		if value.isdecimal():
			return f"opening:wechat_messages:{value}"
		if match := re.search(r"(?:^|:)(msg|message|wechat|wechat_messages|mail|mail_messages):(\d+)(?:$|:)", value):
			origin = "mail_messages" if match[1].startswith("mail") else "wechat_messages"
			return f"opening:{origin}:{match[2]}"
	return ""


def _public_document(doctype, doc, lines):
	fields = {key: doc[key] for key in _DOC_FIELDS if key in doc}
	if source := message_source(doc):
		fields["bizhub_source_message"] = source
	return {"doctype": doctype, "doc": {**fields, "items": lines}}


def _project_native(scope, module, records, hooks, vat, enhance_line, agent_kinds):
	doctype, doc = records[0]
	kind, label, service = _activity_group(doctype, doc, scope, hooks)
	if kind == "procurement_batch" and {dt for dt, _ in records} >= {"Purchase Invoice", "Purchase Receipt"} and not doc.get("is_return"):
		label = "采购到货"

	def line_facts(row):
		facts = _line_facts(row)
		return enhance_line(row, facts) if enhance_line else facts

	delivery_lines = {
		row["name"]: row for dt, movement in records if dt == "Delivery Note"
		for row in movement.get("items") or () if row.get("name")
	}
	matched_delivery_lines = set()
	receipt_lines = {row["name"]: row for dt, receipt in records if dt == "Purchase Receipt"
					 for row in receipt.get("items") or () if row.get("name")}
	lines, amount_only, sources, refs, related = [], [], set(), [], []
	for dt, record in records:
		child_rows = record.get("items") or ()
		if dt == "Subcontracting Receipt":
			child_rows = [row for row in child_rows if not row.get("is_scrap_item")]
		child_rows = _shown_rows(dt, record, child_rows)
		if hooks.child_rows:
			child_rows = hooks.child_rows(kind, record, child_rows)
		facts = []
		for row in child_rows:
			line = line_facts(row)
			if dt == "Stock Reconciliation":
				before, after = _stocktake_change(row)
				line["spec"] = " ".join(filter(None, (line["spec"], f"账面 {plain_number(before)} → {plain_number(after)}")))
			if dt == "Purchase Invoice" and row.get("pr_detail") in receipt_lines:   # 应付单只记良品，实收和次品在收货单上
				line.update(_received(receipt_lines[row["pr_detail"]]))
			if dt == "Sales Invoice" and row.get("dn_detail") in delivery_lines:
				movement = line_facts(delivery_lines[row["dn_detail"]])
				matched_delivery_lines.add(row["dn_detail"])
				line["batch"] = line["batch"] or movement["batch"]
				line["spec"] = line["spec"] or movement["spec"]
				line["group"] = line["group"] or movement["group"]
				if movement["uom"] != line["uom"] and movement["uom"] == "克":
					line["weight_g"] = abs(movement["qty"])
			facts.append(line)
			if not row.get("item_code") or dt in ("Purchase Invoice", "Purchase Order") and row.get("qty") == 1 and not frappe.get_cached_value("Item", row["item_code"], "is_stock_item"):
				# 按票面补记的行没挂货品，只有总额的加工费（货品不管库存），数量都是凑数的 1：标题不拿它当货的数量（不然写成“采购 · 2 Nos”）。
				amount_only.append(line)
		if dt == doctype:
			lines.extend(facts)
		if source := message_source(record):
			sources.add(source)
		refs.append(f"erpnext:{dt}:{record['name']}")
		related.append(_public_document(dt, record, facts))
	if doctype == "Sales Invoice":
		represented_batches = {line["batch"] for line in lines if line["batch"]}
		for name, row in delivery_lines.items():
			fact = line_facts(row)
			if name not in matched_delivery_lines and fact["batch"] and fact["batch"] not in represented_batches:
				lines.append(fact)
				represented_batches.add(fact["batch"])
	if doctype == "Purchase Invoice":   # 整行都是次品的不开应付，从收货单补上
		billed = {row.get("pr_detail") for row in doc.get("items") or ()}
		lines.extend(line_facts(row) for name, row in receipt_lines.items() if name not in billed and row.get("rejected_qty"))
	if hooks.activity_lines:
		lines = hooks.activity_lines(records, lines)
	stock_effect = any(dt == "Delivery Note" or (dt == "Sales Invoice" and record.get("update_stock"))
					   for dt, record in records)
	tags = []
	if kind in {"sales_batch", "sales_return_inbound"} and stock_effect:
		tags.append("已回库" if kind == "sales_return_inbound" else "已出库")
	allowance = _is_allowance(doctype, doc)
	if allowance:
		tags.append("已减应收")
	elif kind == "sales_return_inbound" and any(dt == "Sales Invoice" for dt, _ in records):
		tags.append("已冲红")
	if kind == "sales_batch" and any(record["name"] in vat for dt, record in records if dt == "Sales Invoice"):
		tags.append("已开票" if all(vat.get(record["name"], 0) >= (record.get("grand_total") or 0) - 0.005
								   for dt, record in records if dt == "Sales Invoice") else "部分开票")
	if kind == "procurement_batch" and {dt for dt, _ in records} >= {"Purchase Invoice", "Purchase Receipt"}:
		tags.extend(("已到货", "已记应付"))
	cancelled = _is_void(doc)
	action = "cancelled" if cancelled else "amended" if doc.get("amended_from") else "submitted"
	# 总管、值班代记、又没有原消息的盘点单是改以前记错的账，没有真去盘，进改账那天的“补记”，不算那天的业务（所有者 12-07：
	# “那明明是我们修复 bug 又没真的盘点，你应该记到补记里才对吧”）。
	correction = doctype == "Stock Reconciliation" and not sources and doc["owner"] in accounts_of("BizHub 值班台", "BizHub 任务服务")
	arrived = [{**line, "qty": line.get("received_qty") or line["qty"]} for line in lines]
	quantity = ("" if allowance else frappe.get_cached_value("Account", doc.get("title"), "account_name") or doc.get("title") if doctype == "Journal Entry"
				else _stocktake_summary(doc, lambda row: line_facts(row)["uom"]) if doctype == "Stock Reconciliation"
				else (hooks.quantity_summary(arrived, service) if hooks.quantity_summary
					  else _quantity_summary([line for line in arrived if line not in amount_only])) + _rejected_summary(lines))
	screen_label = hooks.screen_label(doctype, label) if hooks.screen_label else label
	screen = " · ".join(filter(None, (screen_label, quantity or (doc.get("party_name") if doctype == "Payment Entry" else ""), *tags)))
	headline = " · ".join(filter(None, (label, quantity)))
	counted = ([], "") if allowance or doctype in ("Journal Entry", "Stock Reconciliation") else ([line for line in arrived if line not in amount_only], service)
	amounts = [record["grand_total"] for dt, record in records
			   if dt == doctype and record.get("grand_total") is not None]
	amount = doc.get("paid_amount") if doctype == "Payment Entry" else sum(amounts) if amounts else doc.get("total_debit")
	recorded_at = _stamp(doc["modified"] if cancelled else doc["creation"])
	if not cancelled:
		recorded_at = max(_stamp(record["creation"]) for _, record in records)
	movement_days = [record["posting_date"] for dt, record in records if dt in {"Delivery Note", "Purchase Receipt"}]
	day = doc.get("posting_date") or doc.get("transaction_date") or doc.get("business_date")
	if movement_days:
		day = min(movement_days)
	elif doctype == "Purchase Invoice" and doc.get("bill_date"):
		day = min(day, doc["bill_date"])
	key = f"{scope}:{doctype}:{doc['name']}"
	source_ref = str(doc.get("bizhub_source") or doc.get("bizhub_source_key") or refs[0])
	return activity_item(
		key=key, module=module, agent_kinds=agent_kinds,
		action=action, business_date=day, recorded_at=recorded_at, source_ref=source_ref,
		evidence_refs=[*refs, *sorted(sources)], doc_type=kind,
		registered_by=registered_by_kind("msg" if any("wechat_messages" in key for key in sources)
										 else "mail" if sources else source_ref.partition(":")[0], agent_kinds),
		headline=headline, screen_text=screen, belt_amount=amount, source_keys=sorted(sources), counted=counted,
		native_document=_public_document(doctype, doc, lines), related_documents=related[1:], activity_tags=tags,
		content={"title": label, "business_summary": headline, "details": [], "subjects": [], "content_status": "expanded"},
		**({"correction": True, "is_late_entry": True} if correction else {}),
		**({"cause": _squared_up(doctype, doc["name"], recorded_at.date())} if doc.get("is_system_generated") else {}),
	)


def _vat_by_sales(names):
	if not names or not can_read("VAT Invoice"):
		return {}
	child = "VAT Invoice Allocation"
	rows = read_list("VAT Invoice", fields=[f"`tab{child}`.reference_name as sale", f"`tab{child}`.allocated_amount as amount"],
					 filters=[["docstatus", "=", 1], ["is_return", "=", 0],
							  [child, "reference_doctype", "=", "Sales Invoice"],
							  [child, "reference_name", "in", sorted(names)]])
	totals = defaultdict(float)
	for row in rows:
		totals[row["sale"]] += float(row["amount"] or 0)
	return totals


def _read_native_events(company, scope, module, doctypes, draft_filters, hooks, window, agent_kinds):
	documents = _read_activity_documents(company, scope, doctypes, draft_filters, hooks, window)
	# 这几天里重开了的，旧的那张不另列（一天改两回的，头一张也不列）；隔几天才重开的，原来那天照旧看得到它作废。
	replaced = set()
	for (dt, _), doc in documents.items():
		doc = doc if doc["docstatus"] == 1 else None
		while doc and (old := doc.get("amended_from")):
			replaced.add((dt, old))
			doc = documents.get((dt, old))
	documents = {key: doc for key, doc in documents.items() if key not in replaced}
	groups, hidden = {}, set()
	if scope in (SALES, PROCUREMENT):
		invoice_type = "Sales Invoice" if scope == SALES else "Purchase Invoice"
		movement_type, _, line_field = _PAIR_FIELDS[invoice_type][:3]
		extra = _invoices_for_movements(invoice_type, documents)
		invoices = [doc for (dt, _), doc in (documents | extra).items() if dt == invoice_type]
		movements = {name: doc for (dt, name), doc in documents.items() if dt == movement_type}
		claimed_by = {}
		for invoice_name, linked in _linked_movements(invoice_type, invoices, movements).items():
			invoice_key = (invoice_type, invoice_name)
			records = [(movement_type, row) for row in linked]
			if not (invoice_key in documents or any((movement_type, row["name"]) in documents for row in linked)):
				continue
			if invoice_key in extra:
				documents[invoice_key] = extra[invoice_key]
			roots = {claimed_by[record[1]["name"]] for record in records if record[1]["name"] in claimed_by}
			if roots and documents[invoice_key]["docstatus"] == 2:
				# 同一行货的票开错作废、重开又作废：每张票各占一行，发货只跟第一张。并成一行，一批货会按票数翻倍（1 块写成 2 块）。
				# 一车货分开开票、一起作废的不重行，照旧并成一件。
				billed = _child_values(documents[invoice_key], line_field)
				others = [documents[root] for root in roots] + [row for root in roots for dt, row in groups[root] if dt == invoice_type]
				if any(billed & _child_values(other, line_field) for other in others):
					records, roots = [record for record in records if record[1]["name"] not in claimed_by], set()
			if roots:
				parent = next(root for root in groups if root in roots)
				groups[parent].append((invoice_type, documents[invoice_key]))
				groups[parent].extend(record for record in records if record[1]["name"] not in claimed_by)
				hidden.add(invoice_key)
				for root in [key for key in groups if key in roots and key != parent]:
					merged = [(invoice_type, documents[root]), *groups.pop(root)]
					groups[parent].extend(merged)
					claimed_by.update({row["name"]: parent for dt, row in merged if dt == movement_type})
					hidden.add(root)
			else:
				parent = invoice_key
				groups[parent] = records
			claimed_by.update({record[1]["name"]: parent for record in records})
			hidden.update((movement_type, row["name"]) for row in linked)
		# 下单当天就发了货、开了单的，一笔买卖只列发货那一行。
		for (dt, _), doc in documents.items():
			if dt in ("Sales Invoice", "Delivery Note") and doc["docstatus"] == 1:
				orders = {("Sales Order", row.get("against_sales_order") or row.get("sales_order")) for row in doc.get("items") or ()}
				hidden.update(key for key in orders & documents.keys() if documents[key].get("transaction_date") == doc.get("posting_date"))
		vat = _vat_by_sales({doc["name"] for doc in invoices if doc["docstatus"] == 1}) if scope == SALES else {}
	else:
		vat = {}
	records = [[(key[0], doc), *groups.get(key, [])] for key, doc in documents.items() if key not in hidden]
	enhance_line = hooks.prepare_line_facts(records) if hooks.prepare_line_facts else None
	return [_project_native(scope, module, group, hooks, vat, enhance_line, agent_kinds) for group in records]


def native_source(scope, module, doctypes, draft_filters=()):
	def read(window, hooks, agent_kinds):
		company = get_default_company()
		if not company:
			frappe.throw("没有设默认公司")
		items = _read_native_events(company, scope, module, doctypes, draft_filters, hooks, window, agent_kinds)
		if not window.by_registration:
			# 发票和发货、收货可能不在同一天过账。
			# 更正单只在改账那天出现（进补记），回看它的记账日不再当成那天的业务，免得一件事两天各算一次（体检 12-19 P0-12）。
			first, last = window.first.date().isoformat(), window.last.date().isoformat()
			items = [item for item in items if (first <= item["recorded_date"] < last if item.get("correction") else (
				first <= item["business_date"] < last or (item["business_date"] < first and first <= item["recorded_date"] < last)))]
		items.sort(key=lambda row: (row["recorded_at"], row["activity_ref"]), reverse=True)
		return items
	return read


def _money(number, doc):
	return frappe.utils.fmt_money(number, currency=doc.get("currency") or doc.get("paid_from_account_currency") or frappe.get_cached_value("Company", get_default_company(), "default_currency")).removeprefix("CNY ")


def _said_changes(doc, versions):
	"""自带修改记录说成人话：只说人填的栏，跟着重算的不说（订单改明细，账本只记下合计，就说合计；原单修订后税票、核销跟着换单号的也不说）；
	一天改几次并成从头到尾。回 (改了什么, 改挂到哪几张单)：{单: [原来挂多少, 现在挂多少]}，按单算净变化，松开又照原样挂回的没有。

	为什么改挂不照栏位报：账本是先全松开、再一笔笔挂上，未分配从 0 涨到整笔又回到 0，松开那一下还不留痕，看着像整笔款都没分（12-28）。"""
	cells, rows, hung = {}, defaultdict(int), {}

	def note(where, meta, changes):
		for key, before, after in changes:
			cell = meta.get_field(key)
			# 改挂那一下里，提交后人改不了的栏（自带“提交后可改”没勾）是账本跟着重算的，如未分配金额。
			if cell and not cell.hidden and key != "reference_name" and not key.startswith("base_") and (not cell.read_only and (cell.allow_on_submit or not moved) or key in ("total_qty", "grand_total")) and doc.has_permlevel_access_to(key, cell):
				cells[where, key] = (cell, cells.get((where, key), (cell, before))[1], after)

	def value(cell, raw):
		if cell.fieldtype == "Check":
			return "是" if frappe.utils.cint(raw) else "否"
		if raw in (None, ""):
			return "空"
		said = frappe._(raw, lang="zh", context=cell.parent) if cell.fieldtype == "Select" else batch_label(raw).partition("@")[0] if cell.options == "Batch" else plain_number(raw) or str(raw).removeprefix("CNY ")
		# 内部编码不给人看，当空的说（两头都空就不列）：小写字母打头、带下划线或冒号（review:7585），或只是一个英文词（expense）；网址、邮箱、关联栏不算。
		return "空" if cell.fieldtype != "Link" and re.fullmatch(r"[a-z][\w%./=-]*[_:](?!//)[^\s@]*|[a-z]{3,}", said) else said

	for version in versions:
		moved = defaultdict(lambda: [0, 0])
		for side, word in enumerate(("removed", "added")):
			for table, row in version.get(word) or ():
				if table in ("references", "allocations", "accounts"):  # 收付款、税票、日记账挂在哪几张单上
					if kind := row.get("reference_name") and (row.get("reference_doctype") or row.get("reference_type")):
						moved[kind, _first(kind, row["reference_name"])][side] += abs(row.get("allocated_amount") or row.get("debit") or row.get("credit") or 0)
				elif (field := doc.meta.get_field(table)) and not field.hidden:
					rows[field.label] += 1 if side else -1
		for bill, (off, on) in moved.items():
			hung.setdefault(bill, [off, off])[1] += on - off
		note("", doc.meta, version.get("changed") or ())
		if doc.doctype in _EDITED_IN_PLACE and doc.doctype != "Production Run":
			continue  # 往来方、货品的明细行多是读单认名字时自己学的别名
		for table, index, _name, changes in version.get("row_changed") or ():
			if (field := doc.meta.get_field(table)) and not field.hidden:
				note(f"{frappe._(field.label, lang='zh')}第 {index + 1} 行", frappe.get_meta(field.options), changes)
	return [f"改了{where}{frappe._(cell.label, lang='zh')}" if cell.fieldtype in ("Small Text", "Text", "Long Text", "Text Editor", "Dynamic Link")
			or cell.fieldtype == "Link" and frappe.get_meta(cell.options).is_submittable  # 不摆内部单号
			else f"{where}{frappe._(cell.label, lang='zh')} {value(cell, before)}→{value(cell, after)}" for (where, _key), (cell, before, after) in cells.items() if value(cell, before) != value(cell, after)] + [
		f"{frappe._(label, lang='zh')}{'加' if count > 0 else '减'} {abs(count)} 行"
		for label, count in rows.items() if count and doc.doctype not in _EDITED_IN_PLACE], {  # 炉次加工序有生长日报那一行
		bill: ends for bill, ends in hung.items() if abs(ends[1] - ends[0]) > 0.005}


def _say_hung(label, docs, hung):
	"""改挂说成一句：一张的写日期和金额，一次办几张的写几笔；挂到几张什么单；款没挂完的写还有多少（票差几毛是常事，不写）。"""
	on, off = {bill for bill, (_was, now) in hung if now > 0.005}, {bill for bill, (was, now) in hung if now < was}
	bill = {"Sales Invoice": "销售单", "Purchase Invoice": "采购单"}.get("".join({kind for kind, _name in on or off}), "单")
	left = sum(doc.get("unallocated_amount") or 0 for doc in docs if doc.get("payment_type"))
	what = f"{label} {len(docs)} {'笔' if docs[0].get('payment_type') else '张'}" if len(docs) > 1 else (
		f"{docs[0]['posting_date']} {label} {_money(docs[0].get('paid_amount') or docs[0].get('grand_total') or docs[0].get('total_debit'), docs[0])} ")
	more = "，".join(["金额没变"] * bool(off) + [f"还有没挂的 {_money(left, docs[0])}"] * (left > 0.005))
	return what + (f"{'改挂' if off else '挂'}到 {len(on)} 张{bill}" if on else f"从 {len(off)} 张{bill}上松开") + (f"（{more}）" if more else "")


def _bill_rows(hung):
	"""点开看：每张单是哪天、哪一类，原来挂多少、现在挂多少。不摆内部单号。"""
	return sorted([f"{bill.get('posting_date') or bill.get('transaction_date')} {(_activity_group(kind, bill, SALES, Hooks()) or ('', frappe._(kind, lang='zh')))[1]}",
		*(_money(number, bill) for number in hung[kind, name])] for kind in {kind for kind, _name in hung}
		for name, bill in read_documents(kind, [name for each, name in hung if each == kind]).items())


def _squared_up(doctype, name, day):
	"""没写来由的改挂、对账自动生成的凭证，同一家同一天算一件事：自带的付款对账一次就办一家，挂接、冲抵都是那一次的。"""
	party = frappe.db.get_value(*(("Journal Entry Account", {"parent": name, "party": ["is", "set"]}) if doctype == "Journal Entry" else (doctype, name)), ["party_type", "party"])
	return party and (party[0], f"{party[1]} {day}")


def note_stop(doc, _method=None):
	"""生产工单停下、关闭、重开时，照账本关订单的写法在时间线留一条；账本自己只改状态、不留痕，从哪个口停的都看不出是哪天、谁停的。"""
	before = doc.get_doc_before_save()
	if before and before.status != doc.status and doc.docstatus == 1 and {"Stopped", "Closed"} & {before.status, doc.status}:
		doc.add_comment("Label", frappe._(doc.status))
		before.status = doc.status  # 同一次办理里后面还会存别的栏，只留一条


def changed_source(modules):
	"""改了已有的记录（没作废重开的），一张单一天一行：改了什么读账本自带的修改记录，关闭、停下、重开读单据自己的状态（#5090）。

	从总管、网页、账本后台哪个口改都一样。提交、作废的那一次有自己的一行，不算。
	读单每天照日报给炉次添工序、推预计日，日报那一行已经说了，也不算；它把一炉记成“失败”（群里发的 0 克）照列。
	为什么要有：老板记了一炉提炉报废，账上改了状态，动态里却是空的（12-27）。"""
	def read(window, _hooks, _agent_kinds):
		programs = accounts_of("BizHub 读单服务")
		span = [["creation", ">=", window.first.replace(tzinfo=None)], ["creation", "<", window.last.replace(tzinfo=None)]]
		closed = {word for status in ("Closed", "Stopped") for word in (status, frappe._(status), frappe._(status, lang="zh"))}
		edits, states, stamps, writers = defaultdict(list), {}, {}, {}
		for row in frappe.get_all("Version", fields=["ref_doctype", "docname", "creation", "owner", "data"], order_by="creation asc", filters=[
				["ref_doctype", "in", list(modules)], *span]):
			data, key = frappe.parse_json(row.data), (row.ref_doctype, row.docname, row.creation.date())
			changed = {change[0]: change[2] for change in data.get("changed") or ()}
			daily = row.ref_doctype == "Production Run" and row.owner in programs and changed.get("status") != "失败"
			if not daily and not changed.keys() & {"docstatus", "amended_from"}:
				edits[key].append(data)
				stamps[key], writers[key] = row.creation, row.owner
		for row in frappe.get_all("Comment", fields=["reference_doctype", "reference_name", "creation", "content"], order_by="creation asc", filters=[
				["comment_type", "=", "Label"], ["reference_doctype", "in", list(modules)], *span]):
			before = {"comment_type": "Label", "reference_doctype": row.reference_doctype, "reference_name": row.reference_name, "creation": ["<", row.creation]}
			if row.content in closed or frappe.db.get_value("Comment", before, "content", order_by="creation desc") in closed:
				key = row.reference_doctype, row.reference_name, row.creation.date()
				states[key], stamps[key] = frappe._(row.content, lang="zh") if row.content in closed else "重新打开", row.creation
		items = []
		for (doctype, name, day), stamp in stamps.items():
			if not frappe.db.exists(doctype, name) or not frappe.has_permission(doctype, "read", name):
				continue
			doc, state = frappe.get_doc(doctype, name), states.get((doctype, name, day))
			if doc.get("company") and doc.company != get_default_company():
				continue
			(said, hung), fields = _said_changes(doc, edits[doctype, name, day]), _document(doc.as_dict())
			label = {"Receive": "收款", "Pay": "付款", "销项": "税票", "进项": "税票"}.get(bool(hung) and (doc.get("payment_type") or doc.get("direction")), frappe._(doctype, lang="zh"))
			said = ([label + state] if state else []) + ([_say_hung(label, [fields], hung.items())] if hung else []) + said
			if not said or doc.docstatus == 2 or (not doc.docstatus and any(doctype in kinds for kinds in _DOCTYPES.values())):
				continue
			who = run_crystal_id(doc) if doc.get("run_no") else doc.get("party_name") or frappe._(doc.get_title() or name, lang="zh")
			if doctype != "Production Run" and doc.get("batch"):  # 加工任务：先说是哪根
				who = f"{batch_label(doc.batch).partition('@')[0]} {who}"
			title = f"{who}：{'；'.join(said[:4])}" + (f"，另改 {len(said) - 4} 处" if len(said) > 4 else "")
			items.append(activity_item(
				key=f"{CHANGES}:{day}:{doctype}:{name}", module=modules[doctype], action="field_changed", business_date=day,
				recorded_at=_stamp(stamp), source_ref=f"erpnext:{doctype}:{name}", evidence_refs=[f"erpnext:{doctype}:{name}"],
				registered_by="ai" if writers.get((doctype, name, day)) in programs else "human", headline=title, screen_text=_PRICE.sub("", title), closed=bool(state),
				cause=next(filter(None, (_cause(data) for data in reversed(edits[doctype, name, day]))), None) or hung and _squared_up(doctype, name, day),
				hung=hung, facts_tables=[{"title": "挂到哪几张单", "columns": ["单据", "原来金额", "现在金额"], "rows": _bill_rows(hung)}] if hung else [],
				native_document=_public_document(doctype, fields, []),
				content={"title": label, "business_summary": title, "details": [], "subjects": [], "content_status": "expanded"}))
		return items
	return read


# ---- 同一件事：同一个来由的几张合成一条 ----

# 来由指到留言、待办时，它挂在哪张单、哪条消息上（自带关联栏）。
_HANGS_ON = {"Comment": ["reference_doctype", "reference_name"], "ToDo": ["reference_type", "reference_name"]}


def _cause(data) -> tuple | None:
	"""这次改动因哪一件事：自带修改记录“因哪张单而改”那一格，自带数据导入、自动重复也写这里。只指到老板这个角色的，说的是谁定的，不是哪件事。"""
	why = data.get("updater_reference") or {}
	at = (why.get("doctype"), why.get("docname"))
	while at[0] in _HANGS_ON and all(up := frappe.db.get_value(*at, _HANGS_ON[at[0]]) or (None,)):
		at = up
	return at if at[1] and at[0] != "Role" else None


def party_of(doc) -> str:
	return doc.get("customer_name") or doc.get("supplier_name") or doc.get("party_name") or doc.get("customer") or doc.get("supplier") or doc.get("party") or ""


def _causes(items) -> list:
	"""每一行因哪一件事来的，顺着走到头；单子没写的认它自己的来源消息。

	为什么只认这一格：以前按种类、日期、客户、来源文字各写一条合并规则，换一批单又得再写一条（所有者 12-28）。
	不看种类、往来方、金额、时间远近，也不比文字；没写来由的对账见 ``_squared_up``。"""
	# 空集合会让原生查询仍扫描修改记录和消息；没有行就没有要追的来由。
	if not items:
		return []
	own = [tuple(ref.split(":", 2)[1:]) if (ref := next(iter(item["evidence_refs"]), "")).startswith("erpnext:") else ("", item["activity_ref"]) for item in items]
	home = {}  # 指着并进这一行的货单、或指着它改单重开前那张的，都算指着这一行
	for item, key in zip(items, own):
		for each in filter(None, (item.get("native_document"), *(item.get("related_documents") or ()))):
			doctype, name, old = each["doctype"], each["doc"]["name"], each["doc"].get("amended_from")
			while name:
				home.setdefault((doctype, name), key)
				name, old = old, old and frappe.db.get_value(doctype, old, "amended_from")
	home.update({key: key for key in own})
	status = {key: 2 if item["action"] == "cancelled" else 1 for item, key in zip(items, own)}
	why = {}
	for row in frappe.get_all("Version", fields=["ref_doctype", "docname", "data"], order_by="creation asc", filters=[
			["ref_doctype", "in", sorted({doctype for doctype, _name in own})], ["docname", "in", sorted({name for _doctype, name in own})],
			["data", "like", '%"docname":%']]):
		key, data = (row.ref_doctype, row.docname), frappe.parse_json(row.data)
		if data.get("creation") or any(cell[0] == "docstatus" and cell[2] == status.get(key) for cell in data.get("changed") or ()):
			why[key] = _cause(data)
	why.update({key: item["cause"] for item, key in zip(items, own) if item.get("cause")})
	told = {key: item["source_keys"][0] for item, key in zip(items, own) if item.get("source_keys")}
	letters = dict(frappe.get_all("Communication", fields=["bizhub_source_key", "name"], filters={"bizhub_source_key": ["in", sorted(set(told.values()))]}, as_list=True)) if told else {}
	ends = []
	for key in own:
		seen = {key}
		while (up := home.get(why.get(key), why.get(key))) and up not in seen:
			seen.add(key := up)
		ends.append(("Communication", letters.get(told[key], told[key])) if key in told else key)
	return ends


def one_matter(items, say, is_late):
	"""一件事一组，回 (当天, 补记)。逐张先分当天和补记，再在各自那边合：合成一条只管排版，上个月的旧账不跟着今天那张算进今天。
	只有一张的照旧一行；有几张的，头一行说总的，下面缩一格列每一张（官方报表的上下级行，``indent``）。"""
	groups, sides = defaultdict(list), ([], [])
	for item, cause in zip(items, _causes(items)):
		groups[is_late(item), *cause].append(item)
	for (late, doctype, name), rows in groups.items():
		if len(rows) > 1:
			rows = [_together(f"{MATTER}:{late:d}:{doctype}:{name}", rows, say), *({**row, "indent": 1} for row in rows)]
		sides[late].extend(rows)
	return sides


def _together(ref, rows, say):
	"""几张说成一句：哪几家、各类几张、多少货、多少钱。作废的只说几张，不加进数里（不然作废重开会翻倍）；种类、币种不同的不硬加。"""
	live = [row for row in rows if row["action"] != "cancelled"]
	kinds, parties, screen, money = defaultdict(list), {}, [], defaultdict(Decimal)
	for row in live or rows:
		kinds[{"amended": "更正", "field_changed": "改"}.get(row["action"], "") + row["title"]].append(row)
	for kind, same in kinds.items():
		counted = [row["counted"] for row in same if row.get("counted")]
		goods = say([line for lines, _service in counted for line in lines], counted[0][1]) if counted else ""
		for doc, amount in (((row.get("native_document") or {}).get("doc") or {}, row.get("belt_amount")) for row in same):
			parties.setdefault(doc.get("customer") or doc.get("supplier") or doc.get("party"), party_of(doc))
			if amount:
				money[kind, doc.get("currency") or doc.get("paid_from_account_currency")] += Decimal(str(amount))
		screen.append(_say_hung(same[0]["title"], [row["native_document"]["doc"] for row in same], [each for row in same for each in row["hung"].items()]) if same[0].get("hung")
			else " ".join(filter(None, (kind, goods, f"{len(same)} 张" if len(same) > 1 or not goods else ""))))
	whole = len(kinds) == len(money) == 1  # 只有一种、一个币种的，钱放金额那一栏，句子里不再说一遍
	said = [" ".join((text, *(_money(total, {"currency": unit}) for (at, unit), total in money.items() if at == kind and not whole)))
		for kind, text in zip(kinds, screen)]
	gone = [f"另作废 {len(rows) - len(live)} 张"] if live and len(live) < len(rows) else []
	names = [party for party in parties.values() if party]
	who, screen = "、".join(names[:3]) + (f"等共 {len(names)} 家" if len(names) > 3 else ""), _PRICE.sub("", "、".join([*screen, *gone]))
	return {**rows[0], "activity_ref": ref, "indent": 0, "action": "submitted" if live else "cancelled", "document_type": None, "party": who,
		"title": f"共 {len(rows)} 张", "tag_label": f"共 {len(rows)} 张", "headline": "、".join([*said, *gone]), "business_summary": screen,
		"screen_text": f"{who} · {screen}" if len(names) > 1 else screen,
		"belt_amount": float(next(iter(money.values()))) if whole else None,
		"native_document": None, "related_documents": [], "activity_tags": [], "facts_tables": [],
		"modules": sorted({row["module"] for row in rows}), "source_keys": sorted({key for row in rows for key in row.get("source_keys") or ()}),
		"evidence_refs": [each for row in rows for each in row["evidence_refs"]], "business_date": max(row["business_date"] or "" for row in rows) or None}


# ---- 汇总：各来源读一遍，按登记时间排，分出补记 ----

def _is_late(item, first, last):
	"""“补记”一组：这几天补录、业务日期在前的单，和这几天代改旧账的盘点单（``correction``）：
	它的记账日就是改账那天，但不是那天的业务，不算进当天。"""
	return bool(item.get("is_late_entry") and item.get("business_date") and (item["business_date"] < first or item.get("correction"))
		and first <= item.get("recorded_date", "") <= last)


def read_activity(*, from_date: date, to_date: date, by_registration: bool = False):
	"""回 (当天各件, 补记各件, 各来源读没读全)。按登记日算时都放在当天里，不分补记，也不合：那是逐张数工作量的。"""
	if to_date < from_date or (to_date - from_date).days >= MAX_DAYS:
		frappe.throw(f"日期范围要在 {MAX_DAYS} 天以内")
	zone = local_zone()
	window = Window(first=datetime.combine(from_date, time.min, zone),
					last=datetime.combine(to_date + timedelta(days=1), time.min, zone),
					by_registration=by_registration)
	part = contribution()
	hooks = Hooks()
	opened = []
	for opener in part.native:
		values = opener()
		opened.append(values)
		for name, value in values.items():
			setattr(hooks, name, value)
	agent_kinds = frozenset(part.agent_source_kinds)
	sources = [*part.sources]
	modules = {**_NATIVE_MODULES, **part.native_modules}
	sources.extend((scope, native_source(scope, modules[scope], _DOCTYPES[scope])) for scope in (STOCK, SALES, PROCUREMENT))
	sources.extend((source["key"], native_source(source["key"], source["module"], source["doctypes"], source.get("draft_filters") or ()))
				   for source in part.draft_sources)
	sources.append((CHANGES, changed_source({
		**dict.fromkeys(_EDITED_IN_PLACE, "changes"), **{doctype: modules[scope] for scope in _DOCTYPES for doctype in _DOCTYPES[scope]},
		**{doctype: source["module"] for source in part.draft_sources for doctype in source["doctypes"]}})))
	items, states = [], {}
	for key, read in sources:
		try:
			rows = read(window, hooks, agent_kinds)
		except Exception as exc:  # noqa: BLE001 - 一个来源读不到不拖垮别的，报没读全
			frappe.log_error(title="公司动态来源没读到", message=f"{key}: {frappe.get_traceback()}")
			states[key] = {"status": "unknown", "count": None, "error": type(exc).__name__}
			continue
		if key == CHANGES:  # 当天新开、作废重开的已经有自己那一行；关闭那一下照列
			shown = {ref for item in items for ref in item["evidence_refs"]}
			rows = [row for row in rows if row.pop("closed") or row["source_ref"] not in shown]
		items.extend(rows)
		states[key] = {"status": "ok", "count": len(rows), "error": None}
	for item in items:
		item["tag_label"] = part.tag_labels.get(item.get("document_type")) or str(item.get("title") or "") or "业务登记"
	items.sort(key=lambda item: (item["recorded_at"], item["activity_ref"].split(":", 1)[0], item["sequence"], item["action"]), reverse=True)
	if by_registration:
		return items, [], states
	return *one_matter(items, hooks.quantity_summary or (lambda lines, _service: _quantity_summary(lines)),
		lambda item: _is_late(item, from_date.isoformat(), to_date.isoformat())), states
