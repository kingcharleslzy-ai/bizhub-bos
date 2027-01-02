"""“一次办完”的批量写入口：一次请求在 ERPNext 里把一串动作做完，要么全成、要么全不成。

原来是站点上的服务端脚本 ``bizhub_ledger_apply``（在服务器部署目录里，不在版本库），11-17 搬进扩展包，
做成白名单方法 ``bizhub_erp.ledger_apply.apply``，跟镜像走。行为和原脚本（指纹 3de06be52c9f）一致，只多一种行引用写法（见下）。
站点上的旧脚本等正式站点换上带本文件的镜像、后端改调新路径后停用。

入参 ``payload``（JSON 文本）：
	{"preview": false,
	 "actions": [
	   {"ref": "pi1", "op": "submit", "doctype": "Purchase Invoice", "doc": {...}},     # 建并提交（doc 里带 bizhub_source_key）
	   {"op": "cancel", "doctype": "Payment Entry", "name": "ACC-PAY-..."},            # 作废
	   {"op": "set", "doctype": "Purchase Invoice", "name": "...", "values": {...}},    # 改提交后还能改的字段（或主数据）
	   {"op": "ensure", "doctype": "Supplier", "name": "...", "doc": {...}},             # 主数据缺了就建（不提交）
	   {"op": "order_items", "doctype": "Sales Order" | "Purchase Order", "name": "...", "items": [{"docname": "行ID", "qty": 950, "rate": 10}, ...]},
	   {"op": "close_order" | "reopen_order", "doctype": "Sales Order" | "Delivery Note" | "Purchase Order" | "Purchase Receipt" | "Subcontracting Order" | "Material Request" | "Work Order", "name": "..."},  # 自带的关闭／重新打开
	   {"op": "attach", "doctype": "Sales Invoice", "name": "...", "attachments": ["f1"]},   # 给已有单补挂原图
	   {"op": "reconcile", "doctype": "Payment Entry", "name": "ACC-PAY-...",                 # 付款对账：把收付款挂到单上
	    "allocations": [{"reference_doctype": "Sales Invoice", "reference_name": "...", "allocated_amount": 100}]},
	   {"op": "unreconcile", "doctype": "Payment Entry", "name": "ACC-PAY-...",               # 撤销挂接：从这几张单上撤下来
	    "references": [{"reference_doctype": "Sales Invoice", "reference_name": "..."}]},
	   {"op": "allocate_by_date", "doctype": "Payment Entry"|"VAT Invoice", "name": "$payment"|"...", "note": "…"},  # 按先后挂满，备注记时间线
	   {"op": "remind", "doctype": "VAT Invoice", "name": "...|$<ref>", "user": "<账号>", "key": "范围:规则:对象",  # 记待办、记备注（通用）
	    "description": "新票种原文：xxx，请补对照", "note": "时间线上留的一句原文"},
	   {"op": "sync_todos", "scope": "logistics", "role": "Stock Manager", "items": [{"key": "logistics:…", "description": "…"}]},  # 按编号同步待办（可带 reference_doctype、reference_name）
	   {"op": "master_allocate" | "master_insert" | "master_rows" | "master_rename", ...},  # 全量历史站主档写口，见 master_apply.py
	 ],
	 "files": {"f1": {"file_name": "群图片 2026-11-16 16:10 第1张.jpg", "content": "<base64>"}}}
原图附件（A2）：“建并提交”的动作可带 ``"attachments": [文件引用]``，引用指向请求里的 ``files``（同一张图被几张单
用到只传一次）。单据提交后在同一个事务里建成 Frappe 自带的私有附件（File，``is_private=1``，挂在这张单上）：
点开要登录、对这张单有读权限；同样内容 Frappe 只在磁盘上存一份。这张单已挂过同样内容的就跳过；改单时 Frappe
自己把旧单的附件带到修订单上。只预览时不建附件（预览会整体回滚，磁盘上的文件回滚不掉）。
``attach`` 可另外带 ``source_key`` 和 ``expected_content_hash``，把单个私有日常原档按来源键补挂或更新。
首次补挂的原指纹为空；替换前核对原指纹，同样内容重交不写。
``files`` 里一项也可以不带内容、只给站点原件目录（``/private/files/legacy/``）里的地址：``{"file_name": ..., "file_url": ...}``，
建出的附件只记这个地址、不复制原件（群消息原图就在这个只读挂载目录里，一张原图只留一份）。
doc 里的字符串值：
- ``"$<ref>"`` 换成同一请求里前面那张新单的单号（付款挂刚建的应付单）；
- ``"$<ref>.<明细表>.<第几行>"`` 换成那张新单那一行的行号（收货单行连刚建的应付单行 ``purchase_invoice_item``，
  发票行连刚建的发货单行 ``dn_detail``）。这种写法只在这里一份，各写账口共用。
挂接（T9）：收付款单挂到哪张单、挂多少，用它自带的付款对账（Payment Reconciliation）和撤销挂接（Unreconcile Payment），
收付款单本身不作废重开；改挂金额＝先撤这一对再按新数挂。作废应收单时它按会计设置“作废发票时摘掉付款”自己把挂着的收款摘下来。
记待办、记备注（通用，各条提醒都走它）：在这张单上记一条 ERPNext 原生待办（ToDo，派给启用的 ``user``），
并在单据时间线留一条备注（``note``，不给就不留）。同一张单同样文字的待办、备注已有就不再记，所以重放不会重复。
重放：按来源键、作废状态、字段和挂接金额逐项核对，只做还没办的动作。全都办过就零写入，仍返回各个建单引用对应的单号。
只预览：执行还没办的动作，算出结果后整体回滚（库里什么都不留）。
权限：只有带“BizHub Ledger Writer”角色的账号（值班台／读单那把接口钥匙）能调；单据本身的权限照 ERPNext 的。
"""

import base64
import hashlib
import json
import mimetypes
import os
import re
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from decimal import Decimal
from html import escape, unescape
from math import isfinite
from pathlib import Path
from urllib.parse import quote

import frappe
from frappe.core.doctype.file.utils import get_content_hash
from frappe.utils import cint, flt, get_datetime, get_time, getdate, now_datetime, nowdate, sanitize_html

from bizhub_erp import master_apply, production_apply
from bizhub_erp.attention_keys import (
	ALLOCATION_WATCH_SCOPES, DELIVERY_OVERDUE, NOTIFICATION_TODO_RULES, SALES_DELIVERY_NOTIFICATION,
	SALES_WATCH, fingerprint, todo_key,
)
from bizhub_erp.business_rule_errors import BusinessRuleRejected
from bizhub_erp.office_records import sync_office_record
from bizhub_erp.stock_batch_rules import keeping_ledger_position

WRITER_ROLE = "BizHub Ledger Writer"
# 新前端写入页点得动按钮的角色（先只给所有者）：页面直接调直写方法，方法按它或接口账号放行。
PAGE_WRITER_ROLE = "BizHub 页面写账"
_SALES_DELIVERY_TODO = "销售订单 % 第 % 行：%还差 %，交期 %"
ORDER_OPS = ("order_items", "close_order", "reopen_order")
LINK_OPS = ("reconcile", "unreconcile")
_replacing_vat_invoice = ContextVar("_replacing_vat_invoice", default=None)
# 正在写账口里办（写账口自己核来源键、重放和防重）；下面建单前检查按它放过，不靠调用方自报。
_in_write_gate = ContextVar("_in_write_gate", default=False)
# 带来源键唯一约束的账务单。E3 实测（12-21）：接口账号经原生建单不带来源键，同样内容能建出两张草稿，
# 唯一约束管不到空值。所以接口账号（带写账角色、用接口钥匙）原生建这几类单必须带来源键；
# 人在网页建单、数据导入、迁移、写账口内部、ERPNext 连带建的单（不核权限）都不拦。
SOURCE_KEYED_VOUCHERS = frozenset({
	"Sales Order", "Delivery Note", "Sales Invoice", "Purchase Order", "Purchase Receipt", "Purchase Invoice",
	"Payment Entry", "Journal Entry", "Stock Entry", "Stock Reconciliation", "Subcontracting Order",
	"Subcontracting Receipt",
})


@contextmanager
def write_gate():
	token = _in_write_gate.set(True)
	try:
		yield
	finally:
		_in_write_gate.reset(token)


def require_assistant_source_key(doc, method=None):
	from bizhub_erp.api import api_token_call

	if doc.get("amended_from") and doc.doctype in SOURCE_KEYED_VOUCHERS:  # 账本里点“取消”再“修订”会照抄来源键，作废的那张还占着，存不进去
		doc.bizhub_source_key = _fresh_key(doc.doctype, doc.get("bizhub_source_key"))
	if (doc.doctype not in SOURCE_KEYED_VOUCHERS or doc.get("bizhub_source_key") or _in_write_gate.get()
			or doc.flags.ignore_permissions or frappe.flags.in_import or frappe.flags.in_migrate
			or frappe.flags.in_install or frappe.flags.in_patch or not api_token_call()
			or WRITER_ROLE not in frappe.get_roles()):
		return
	frappe.throw("接口账号建账务单必须带来源键（bizhub_source_key），请走写账口或带上来源键", frappe.ValidationError)


@contextmanager
def _allowing_vat_invoice_replacement(doctype: str, name: str):
	token = _replacing_vat_invoice.set((doctype, name))
	try:
		yield
	finally:
		_replacing_vat_invoice.reset(token)


def guard_invoice_cancel_vat_allocations(doc, method=None):
	"""作废之前核对还挂在这张单上的增值税发票：应付的，票上那几行放开，票留着等挂到对的那张；销售单的，先去那张发票解开核销，再来作废。

	为什么（所有者 2026-12-10，#4127）：防止税票还挂在一张已作废的单上。应付放在这里放开，网页、确认卡、值班台点作废都不用先去改票（#5281）。
	同一事务里修订、替换重开的不管，挂接会搬到新单上。
	从发货单作废也在这里说：账本自己只说“销售发票已提交过”，人不知道是哪张税票、去哪里解（#5310）。"""
	if _is_frozen_migration(doc):
		return
	if _replacing_vat_invoice.get() == (doc.doctype, doc.name):
		return
	if doc.doctype == "Purchase Invoice":
		for name in sorted({parent for parent, _ in _invoice_allocations(doc.doctype, doc.name)}):
			vat = frappe.get_doc("VAT Invoice", name, for_update=True)
			vat.set("allocations", [row for row in vat.allocations if (row.reference_doctype, row.reference_name) != (doc.doctype, doc.name)])
			vat.save()
		return
	bill, link, _row_link = _PAIR.get(doc.doctype, (doc.doctype, "", ""))
	names = set(frappe.get_all(f"{bill} Item", filters={link: doc.name, "docstatus": 1}, pluck="parent")) if link else {doc.name}
	taxes = sorted({row[0] for name in sorted(names) for row in _invoice_allocations(bill, name)})
	if taxes:
		said = "、".join(frappe.db.get_value("VAT Invoice", tax, "invoice_no") or tax for tax in taxes)
		frappe.throw(f"这笔账上挂着增值税发票 {said}，先解开再作废：跟总管说“把发票 {said} 从这笔账上解开”；"
			"发票也不要了，就打开那张发票，在“更正或作废”里作废它")


def no_vat_follows(doc, method=None):
	"""销售单改了开不开票，它挂的发货单行跟着改，不然两张单说法不一。挂在账本的保存钩子上：网页、值班台、账本后台改都一样。
	跟着发货单一起重开的应收，挂的是新发货单，行上本来就对，不动。"""
	before = frappe.get_doc(doc.doctype, doc.amended_from) if method == "on_submit" and doc.amended_from else doc.get_doc_before_save()
	flag = cint(doc.get("bizhub_no_vat_invoice"))
	if not before or cint(before.get("bizhub_no_vat_invoice")) == flag:
		return
	lines = ({row.dn_detail for row in before.items} & {row.dn_detail for row in doc.items}) - {None, ""}
	for name in sorted({row.delivery_note for row in doc.items if row.dn_detail in lines}):
		delivery = frappe.get_doc("Delivery Note", name, for_update=True)
		for row in delivery.items:
			if row.name in lines:
				row.update({"bizhub_no_vat_invoice": flag, **({} if flag else {"bizhub_no_vat_invoice_basis": None})})
		delivery.flags.update(ignore_permissions=True, updater_reference={"doctype": doc.doctype, "docname": doc.name})
		delivery.save()


# 销售和采购的钱直写用同一个执行器：
# - invoice_from：从来源行开销售单 {"ref","op":"invoice_from","lines":[{"dn_detail"|"so_detail": 行号或"$引用.items.N","qty","rate"?}],"doc":{来源键、日期、备注…}}
#   发货单行用自带“从发货单生成”、订单行用自带“从订单生成”，拼成一张提交；行上来源栏原生带，开超原生量就拦。
# - vat_allocations：改一张增值税发票的整份分配行（提交后可改）{"op","doctype":"VAT Invoice","name","allocations":[…]}
# - vat_face_lines：改一张增值税发票的整份票面货品行（提交后可改，同分配行）{"op","doctype":"VAT Invoice","name","face_lines":[…]}
# - comment：时间线记一句（改单、改挂、作废的理由）{"op","doctype","name"|"$引用","note"}；同样文字记过就不再记
# - link_order_lines：已提交（含已开销售单）的发货行补挂原订单行 {"op","doctype":"Delivery Note","name","customer",
#   "lines":{发货行: 订单行}}；只补关联、不动库存和金额，挂完按原生办法重算订单已发、已开票和状态。
PAYMENT_ORDER_DOCTYPES = ("Sales Order", "Purchase Order")
PAYMENT_REFERENCE_DOCTYPES = ("Sales Invoice", "Purchase Invoice", *PAYMENT_ORDER_DOCTYPES)


@frappe.whitelist(methods=["POST"])
def apply(payload: str | None = None) -> dict:
	request = json.loads(payload or "{}")
	roles = set(frappe.get_roles())
	if any(not isinstance(a, dict) for a in request.get("actions") or ()):
		frappe.throw("动作不完整，请重新预览")
	if WRITER_ROLE not in roles and not (PAGE_WRITER_ROLE in roles and _only_person_decisions(request)) and not _only_comments(request):
		frappe.throw("这个口子只给值班台／读单的接口账号用", frappe.PermissionError)
	if any(a.get("op") in ("link_order_lines", "confirm_separate_delivery") for a in request.get("actions") or ()):
		frappe.throw("补挂订单和独立发货请从改单预览办理")
	if any(a.get("op") == "reconcile" and (a.get("advances") or a.get("restore")) for a in request.get("actions") or []):
		frappe.throw("订单定金结转请从改单预览办理")
	from bizhub_erp.document_change import execute_batch
	result = execute_batch(request, caller="apply")
	if request.get("preview") and any("attendance_version" in a for a in request["actions"]):
		result["attendance_versions"] = {a["ref"]: a["attendance_version"] for a in request["actions"] if "attendance_version" in a}
	return result


def _only_comments(request: dict) -> bool:
	"""整批只是在单上留一句话：照账本自带评论的权限，本人能建评论、看得到那张单才行，纯只读的账号不行。页面确认的记号不收：带了，那张卡真来办会被当成办过。

	为什么：公司选“先给人点一下”时，读单账号没有写账的角色，读到哪一步、卡在哪还是要留在时间线上。"""
	from bizhub_erp.api import readonly_side_table_permission

	actions = request.get("actions")
	return (isinstance(actions, list) and bool(actions) and not request.get("files")
		and frappe.has_permission("Comment", "create") and readonly_side_table_permission(None, "create")
		and all(isinstance(action, dict) and action.get("op") == "comment" and "data-bizhub-confirm" not in str(action.get("note")).lower()
			and frappe.has_permission(action.get("doctype"), "read", doc=action.get("name")) for action in actions))


def _only_person_decisions(request: dict) -> bool:
	"""整批只有本人在待办上点的两种事，不带附件：结待办（结案、转关注、转异常），给停下来的单建一家客户或供应商。

	为什么页面写账角色也能办：这是人在页面上自己办事（同收付款直写认这个角色，见 sales_money），以前只认接口写账账号，
	通用站老板点结案被拒（12-12 首日真机，#4379），点“建档并记这张单”也会被拒（#4807）。
	只放行这两种，能不能办仍按本人权限判：待办要本人读得到（_resolve_todo），建档、补编号、记叫法走原生 insert／save。"""
	actions = request.get("actions")
	return (isinstance(actions, list) and bool(actions) and not request.get("files")
		and all(isinstance(action, dict) and (action.get("op") == "resolve_todo" or _party_step(action)) for action in actions))


def _party_step(action: dict) -> bool:
	"""建一家客户或供应商用到的几步：取往来方编号、建档、给已有那家补编号、加叫法（不删不改别的栏）、时间线记一句。"""
	op, table = action.get("op"), action.get("table")
	if op == "master_allocate":
		return action.get("series") == "bizhub_party_id"
	return action.get("doctype") in ("Customer", "Supplier") and (op in ("master_insert", "comment")
		or op == "set" and set(action.get("values") or ()) == {"bizhub_party_id"}
		or op == "master_rows" and table == "bizhub_aliases" and not action.get("remove"))


# 页面确认口认的动作。对冲、拆批和按来源键建账这些不在页面确认里办；作废只认站内自己规划出来的（带一起记的那几张、先预览）。
_PAGE_WRITES = frozenset({"edit", "revise", "submit_draft", "rename", "files", *ORDER_OPS, *LINK_OPS})
_PAGE_FOLLOWUPS = frozenset({"attach", "verify", "comment"})
_CONFIRM_MARK = '<span data-bizhub-confirm="{}"></span>'


@frappe.whitelist(methods=["POST"])
def page_apply(payload: str | None = None) -> dict:
	"""改单的唯一确认口，页面、总管确认卡和值班台改单共用：``{"key": 这次确认的编号, "preview": bool, "actions": [...]}``。

	为什么在站内（#4749 起替掉外部后台的改单中转）：请求就是本人的登录会话，权限、版本冲突、同一事务、时间线署名都由
	ERPNext 按本人算，不再由外部后台用接口账号代写、自己再判一遍权限。预览和确认交同一串动作，预览整体回滚。
	- 逐单核本人权限；修订要有作废、新建、提交、修订四样，只原地改的要写和提交。
	- 改前快照（attach 只给 ``file_name``）按库里现单生成，不收页面传来的文件。
	- 时间线那句带确认卡编号：同一张卡再交一次认作已办过，零写入；没收到回执时再预览一次就知道写没写成。
	- 动作写 ``{"op": "change", "row_key", "patch" | "void"}`` 时只说改成什么，怎么办由 ``document_change.plan`` 照现单定；
	  预览回改前改后（``changes``）和指纹（``expect``），真办要带回来，单据版本或内容变了就拦。
	- 接口钥匙只有值班台那把（写账角色）能用，而且只能交 ``change``；对冲、拆批只有它能办，页面和总管不行。
	  作废本人也能办（#5068）：记错的单老板自己撤，退货时撤以前只扣一部分的红字，照样逐张核本人的作废权限。
	"""
	from bizhub_erp.api import api_token_call
	from bizhub_erp.document_change import digest, for_people, plan, said_by, step_errors

	request, roles, desk = json.loads(payload or "{}"), set(frappe.get_roles()), api_token_call()
	key, actions, preview = str(request.get("key") or ""), request.get("actions"), bool(request.get("preview"))
	if not re.fullmatch(r"[0-9a-f]{16,40}", key) or not isinstance(actions, list) or not actions or any(not isinstance(a, dict) for a in actions):
		frappe.throw("确认内容不完整，请重新预览")
	change = all(action.get("op") == "change" and "items" not in action and "values" not in action for action in actions)
	if not (change and WRITER_ROLE in roles if desk else {WRITER_ROLE, PAGE_WRITER_ROLE, "System Manager"} & roles):
		frappe.throw("当前账号不可在这里确认改单", frappe.PermissionError)
	# 同时点两次、同样内容的两张卡、没等到回执又重新预览：排队办。先结束登录核对时的旧快照再锁，后一个才看得到前一个刚写的。
	frappe.db.rollback()
	frappe.db.get_value("DocType", "Comment", "name", for_update=True)
	from bizhub_erp.same_one import recheck
	recheck(request, page=True)
	tax_invoice = request.get("tax_invoice") if desk and change else None
	mark = digest([key, tax_invoice[:2], tax_invoice[-1], actions])[:32] if tax_invoice else key
	# 原确认凭据带实际步骤；同一步的两张回执都认该步，不能按评论先后分配来源。
	done = [{"doctype": row.reference_doctype, "name": row.reference_name, "bills": int(found[1] or 1)} for row in frappe.get_all("Comment",
		filters={"comment_type": "Comment", "content": ["like", f'%data-bizhub-confirm="{mark}%']}, fields=["reference_doctype", "reference_name", "content"])
		if (found := re.search(rf'data-bizhub-confirm="{mark}(?::(\d+))?"', row.content))]
	# 办过的单后来又作废了就不算（同样内容可以再建）；作废本身重交，由规划认出单已作废。
	if done := [row for row in done if cint(frappe.db.get_value(row["doctype"], row["name"], "docstatus")) != 2]:
		return {"status": "already_done", "created": {}, "cancelled": [], "set": [], "documents": done}
	planned = {}
	native = change and not desk and len(actions) == 1 and actions[0].get("versions") is not None
	if change:
		actor, reason = str(request.get("actor") or "") if desk else "", str(request.get("reason") or "")
		frappe.flags.updater_reference = said_by(actor, reason, note=frappe.generate_hash(length=10), matter=str(desk and request.get("matter") or ""))
		planned = plan([{name: value for name, value in action.items() if name != "op"} for action in actions], actor=actor, reason=reason, tax_invoice=tax_invoice, bill_terms=request.get("bill_terms"))
		actions = planned.pop("actions")
		if not actions:
			return {"status": "already_done", "created": {}, "cancelled": [], "set": [], **planned}
		if not preview and request.get("expect") != planned["expect"]:
			frappe.throw("预览之后单据变了，或还没预览过，请重新预览")

	elif any(a.get("op") == "change" for a in actions):
		actions = plan(actions, caller="page")["actions"]

	targets, desk_only = {}, ("cancel", "offset", "split_batch") if desk else ()
	for action in actions:
		if not change and action.get("op") == "reconcile" and (action.get("advances") or action.get("restore")):
			frappe.throw("订单定金结转请从改单预览办理")
		if action.get("op") in (*_PAGE_WRITES, "cancel") or (change and action.get("op") in ("link_order_lines", "confirm_separate_delivery")):
			targets.update(_page_targets(action, native=native))
		elif action.get("op") not in ("create", "resolve_todo", "receive_payment", "take_bill", "bill_goods", *_PAGE_FOLLOWUPS, *desk_only):
			frappe.throw(f"页面确认不办这个动作 {action.get('op')}")
	files, noted = {}, False
	for index, action in enumerate(actions):
		if action["op"] not in _PAGE_FOLLOWUPS:
			continue
		target = (action.get("doctype"), action.get("name"))
		if target not in targets and not str(target[1]).startswith("$"):
			targets.update(_page_targets(action))  # 合办里本来就不用改的那步，也留一句
		doc = targets.get(target)
		if action["op"] == "attach":
			if doc is None:
				frappe.throw("改前快照要指明原单，请重新预览")
			_snapshot_file(action, doc, files)
		elif action["op"] == "comment":
			again = _CONFIRM_MARK.format(action.pop("key")) if action.get("key") else ""  # 新建、对冲、拆批的重放键
			action["note"], noted = escape(str(action.get("note") or ""), quote=False) + again + _CONFIRM_MARK.format(f"{mark}:{action.get('step') or 1}"), True
	if not noted:
		frappe.throw("页面确认要在时间线留一句，请重新预览")
	with step_errors():
		result = execute({"actions": actions, "preview": preview, "files": files, "tax_invoice": tax_invoice})
	for row in planned.get("documents") or ():
		row["name"] = result["created"].get(row["name"][1:], row["name"])
	if planned:   # 退的货开在几张应收上的，红字有几张
		planned["documents"] += [{**row, "name": name} for row in list(planned["documents"]) if "bills" in row for ref, name in result["created"].items() if re.fullmatch(rf"s{row['bills']}b\d+", ref)]
		planned["documents"] += [{"doctype": "Payment Entry", "name": name, "bills": int(ref[1:-2])} for ref, name in result["created"].items() if re.fullmatch(r"s\d+bc", ref)]   # 现结客户当场记的收款
	if planned:   # 没有要开的应收应付（白送的、订单上早开过的），不列
		planned["documents"] = [row for row in planned["documents"] if "bills" not in row or not row["name"].startswith("$")]
	made = result.pop("made", {})
	for row in [row for row in planned.get("changes") or () if row["label"].endswith("来源")]:   # 从来源单生成的那步没写明细，补上开了几个、多少钱
		more = "".join(f"；{one['after']}" for one in made.get(row["ref"], ()) if one["label"] in ("货品", "收到", "付出"))
		row.update({key: row[key] + more for key in ("after", "said") if key in row})
	if planned:
		planned["changes"] = [*([*planned["changes"], *result.get("moved", ())] if desk else for_people(planned["changes"], made)), *result.pop("alike", ())]
	return {**result, **planned}


def _page_targets(action, *, native=False) -> dict:
	"""这一步要改的单（改名另认新名），逐张核本人原生权限。新建由 ``insert`` / ``submit`` 自己核。"""
	doctype, name, new_name = action.get("doctype"), action.get("name"), action.get("new_name")
	doc = frappe.get_doc(doctype, name)
	if not _own_threshold_note(doc):
		# 原地改“提交后可改”的栏，账本自己保存时也只查“写”和“提交”，别的栏 ``_edit`` 会拦。为什么不照样查四样：银行流水这类单自带没有“修订”权，谁都改不了（#5281）。
		op = action["op"]
		required = ("write", "submit") if doc.docstatus == 1 or op == "submit_draft" else ("write",)
		if op in LINK_OPS:
			# 有改单版本不代表有核销权。与官方付款对账一致，解除时另由解除核销单核本人权限。
			frappe.has_permission("Payment Reconciliation", "write", throw=True)
			required = ("write",)
		elif doc.docstatus == 1 and op not in ("edit", "link_order_lines"):
			required = ("write", "cancel", "create", "submit", "amend")
			# 原生单据面板只交版本和改动，由站内规划。作废、改订单行和开关订单各沿用原生权限。
			if native:
				if op == "revise" and not {WRITER_ROLE, PAGE_WRITER_ROLE}.intersection(frappe.get_roles()):
					frappe.throw("当前账号不可办理单据修订", frappe.PermissionError)
				required = {"revise": required[1:], "cancel": ("cancel",), "order_items": ("write",),
					"close_order": ("submit",), "reopen_order": ("submit",)}.get(op, required)
		for ptype in required:
			doc.check_permission(ptype)
	if action.get("merge"):
		frappe.get_doc(doctype, new_name).check_permission("write")
	return {(doctype, name): doc, **({(doctype, new_name): doc} if new_name else {})}


def _own_threshold_note(doc) -> bool:
	"""业务阈值存在接口账号名下的私有笔记里，本人原生打不开；能改系统设置的人可以经确认卡改它。"""
	return (doc.doctype == "Note" and doc.get("bizhub_source_key") == "owner-thresholds:v1"
		and bool(frappe.has_permission("System Settings", "write")))


def _snapshot_file(action, doc, files):
	content = json.dumps(doc.as_dict(), ensure_ascii=False, indent=1, default=str).encode()
	key = frappe.generate_hash(length=24)
	files[key] = {"file_name": action["file_name"], "content": base64.b64encode(content).decode()}
	action["attachments"] = [key]


def _snapshot_payment_references(original, after_doc: dict | None = None) -> list:
	"""作废原单前先取挂在原单上的已提交收付款明细；有日记账核销或带着收付款改往来方/币种时直接拦。

	为什么拦日记账核销：开启作废自动解绑收付款（unlink_payment_on_cancellation_of_invoice=1）后，ERPNext 原生作废会调
	remove_ref_doc_link_from_jv 把关联日记账分录的 reference_name 静默清空；而日记账核销多为多方代收、互抵货款或期初结清等
	双向分录，不能按普通单张收付款自动拆改重挂，故在作废前显式拦下并提示先处理核销或走调整凭证，防静默解绑冲抵。"""
	doctype = original.doctype
	if doctype not in PAYMENT_REFERENCE_DOCTYPES:
		return []
	if frappe.db.exists("Journal Entry Account", {
		"reference_type": doctype, "reference_name": original.name, "docstatus": 1,
	}):
		frappe.throw(f"{original.name} 挂有日记账核销，请先撤挂核销后再办理作废修订", BusinessRuleRejected)
	payments = frappe.get_all(
		"Payment Entry Reference",
		filters={"reference_doctype": doctype, "reference_name": original.name, "docstatus": 1},
		fields=["parent", "allocated_amount", "account", "advance_voucher_type", "advance_voucher_no", "payment_request"],
		order_by="creation asc, idx asc",
	)
	if payments and isinstance(after_doc, dict):
		party_field = "customer" if doctype in ("Sales Invoice", "Sales Order") else "supplier"
		if after_doc.get(party_field) and after_doc.get(party_field) != original.get(party_field):
			frappe.throw(f"{original.name} 已挂有收付款，修改往来方前请先撤挂收付款", BusinessRuleRejected)
		if after_doc.get("currency") and after_doc.get("currency") != original.get("currency"):
			frappe.throw(f"{original.name} 已挂有收付款，修改币种前请先撤挂收付款", BusinessRuleRejected)
	return payments


def _check_payment_references_restored(doc, expected_by_parent: dict[str, float]) -> list[str]:
	"""回读核对新单上重挂的收付款核销金额与原单快照一致，缺漏或少挂一律报错回滚。"""
	if not expected_by_parent:
		return []
	rows = frappe.get_all(
		"Payment Entry Reference",
		filters={"reference_doctype": doc.doctype, "reference_name": doc.name, "docstatus": 1},
		fields=["parent", "allocated_amount"],
	)
	actual_by_parent = defaultdict(float)
	for row in rows:
		actual_by_parent[row.parent] += flt(row.allocated_amount)
	problems = []
	for parent, expected_amt in expected_by_parent.items():
		actual_amt = flt(actual_by_parent.get(parent, 0.0))
		if abs(actual_amt - flt(expected_amt)) >= 0.005:
			problems.append(f"收付款 {parent} 核销金额应为 {flt(expected_amt, 2)}，实为 {flt(actual_amt, 2)}")
	if doc.doctype in PAYMENT_ORDER_DOCTYPES:
		expected_total = flt(sum(expected_by_parent.values()))
		if flt(doc.get("advance_paid")) + 0.005 < expected_total:
			problems.append(f"订单已收付预款栏应不少于 {flt(expected_total, 2)}，实为 {flt(doc.get('advance_paid'), 2)}")
	return problems


def _reconcile_order_advance(payment, doctype: str, order_doc, amount: float) -> None:
	"""用 ERPNext 自带对账入口把收付款重新挂回修订后的销售/采购订单，并同步预收预付台账与订单已付额。

	为什么要有：开启作废订单解绑预付款（unlink_advance_payment_on_cancelation_of_order=1）后，原单作废会摘掉预收预付引用；
	自带 Payment Reconciliation 单据只面向发票、原 _amend 曾跳过订单收付款导致修订后预付款脱落，故直调官方底层
	reconcile_against_document 与独立预收预付科目下的 repost_advance_payment_ledger + set_total_advance_paid 完整重挂。"""
	from erpnext.accounts.utils import reconcile_against_document

	payment.reload()   # 同一次里刚挂过别的单，余额变了
	party_account = home_account(payment.paid_from if payment.payment_type == "Receive" else payment.paid_to)
	unallocated = flt(payment.unallocated_amount)
	if unallocated + 0.005 < amount:
		frappe.throw(f"收付款单 {payment.name} 可挂余额不足，无法重挂到 {order_doc.name}", BusinessRuleRejected)
	entry = frappe._dict(
		voucher_type="Payment Entry",
		voucher_no=payment.name,
		voucher_detail_no=None,
		against_voucher_type=doctype,
		against_voucher=order_doc.name,
		account=party_account,
		party_type=payment.party_type,
		party=payment.party,
		dr_or_cr="credit_in_account_currency" if payment.payment_type == "Receive" else "debit_in_account_currency",
		unreconciled_amount=unallocated,
		unadjusted_amount=unallocated,
		allocated_amount=min(amount, unallocated),
		exchange_rate=payment.get_exchange_rate(),
		difference_amount=0,
		difference_posting_date=payment.posting_date,
		difference_account=frappe.get_cached_value("Company", payment.company, "exchange_gain_loss_account"),
	)
	reconcile_against_document([entry])
	_recount_advance(payment, {(doctype, order_doc.name)})


def recount_unlinked_advances(doc, method):
	"""解除核销和发票作废（含修订）都经官方解绑。解绑会抹掉来源，先记下本次涉及的订单，再按收付款重算一次。"""
	if method in ("on_submit", "on_cancel"):
		for payment, orders in (doc.flags.unlinked_orders or {}).items():
			_recount_advance(frappe.get_doc("Payment Entry", payment), orders)
		return
	orders = doc.flags.unlinked_orders = defaultdict(set)
	filters = {"parenttype": "Payment Entry", "docstatus": 1}
	if method == "before_submit":
		if doc.voucher_type != "Payment Entry":
			return
		targets = {(r.reference_doctype, r.reference_name) for r in doc.allocations}
		filters["parent"] = doc.voucher_no
	else:
		if not frappe.get_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice"):
			return
		targets = {(doc.doctype, doc.name)}
		filters.update(reference_doctype=doc.doctype, reference_name=doc.name, advance_voucher_type=["in", PAYMENT_ORDER_DOCTYPES])
	for row in frappe.get_all("Payment Entry Reference", filters=filters,
			fields=["parent", "reference_doctype", "reference_name", "advance_voucher_type", "advance_voucher_no"]):
		key = row.reference_doctype, row.reference_name
		if key in targets:
			if key[0] in PAYMENT_ORDER_DOCTYPES:
				orders[row.parent].add(key)
			elif row.advance_voucher_type in PAYMENT_ORDER_DOCTYPES and row.advance_voucher_no:
				orders[row.parent].add((row.advance_voucher_type, row.advance_voucher_no))


def _recount_advance(payment, orders) -> None:
	"""预收预付单独记账时，自带挂订单、从订单撤下都不重算订单的已收付预款：撤下剩的那截，连早就转到发票上的也一起不算了（关单后已预收变 0，#5367）。照自带不单独记账时那步补算。"""
	from erpnext.accounts.utils import get_payment_ledger_entries, repost_advance_payment_ledger
	if payment.book_advance_payments_in_separate_party_account:
		current = frappe.get_doc("Payment Entry", payment.name)
		repost_advance_payment_ledger(current)
		# 官方重算只还原基础分录。照收付款提交再结转一次，只补预付台账，否则已抵发票的金额会重新挂回订单。
		current.set_transaction_currency_and_rate()
		transfers = []
		current.add_advance_gl_entries(transfers, None)
		for entry in get_payment_ledger_entries(transfers):
			if entry.doctype == "Advance Payment Ledger Entry":
				advance = frappe.get_doc(entry)
				advance.flags.ignore_permissions = True
				advance.submit()
		for key in sorted(orders):
			frappe.get_doc(*key).set_total_advance_paid()


def home_account(account: str) -> str:
	"""这个往来科目是公司本位币的才往下办。外币的收付、挂接有汇差，要记汇兑损益，这里不算；记收付款、挂订单、挂应收应付都从这里过（#5367）。"""
	currency, company = frappe.get_cached_value("Account", account, ["account_currency", "company"])
	if currency != frappe.get_cached_value("Company", company, "default_currency"):
		frappe.throw(f"科目 {account} 是外币，有汇差要记汇兑损益，请在 ERPNext 的收付款单、付款对账页办")
	return account


def _restore_payment_references(new_doc, payments: list, *, strict_full: bool = True) -> dict[str, float]:
	"""新单提交后在同一事务里把原单收付款重挂回新单；超额挂不下或回读少挂时抛错回滚整笔事务。"""
	if not payments:
		return {}
	doctype = new_doc.doctype
	total_wanted = flt(sum(flt(row.allocated_amount) for row in payments))
	capacity = max(0.0, _deposit_room(doctype, new_doc.name)) if doctype in PAYMENT_ORDER_DOCTYPES else flt(new_doc.get("outstanding_amount"))
	if strict_full and total_wanted > capacity + 0.005:
		frappe.throw(
			f"修订后的单据可核销金额 {flt(capacity, 2)} 小于原单已核销收付款金额 {flt(total_wanted, 2)}，请先撤挂或调整收付款后再修订",
			BusinessRuleRejected,
		)
	from bizhub_erp.document_change import invoice_orders
	sources = set(invoice_orders(doctype, new_doc.name))
	left = capacity
	expected_by_parent: dict[str, float] = {}
	why, frappe.flags.updater_reference = frappe.flags.updater_reference, {"doctype": doctype, "docname": new_doc.name}
	for row in payments:
		wanted = flt(row.allocated_amount)
		amount = wanted if strict_full else min(wanted, left)
		if amount > 0.005:
			payment = frappe.get_doc("Payment Entry", row.parent)
			origin = row.get("advance_voucher_type"), row.get("advance_voucher_no")
			# 新票还来自同一张订单才带回定金。带付款请求的，官方解绑时已还回订单。
			if origin in sources and not row.get("payment_request"):
				_reconcile_order_advance(payment, origin[0], frappe.get_doc(*origin), amount)
			_allocate_sources(payment, doctype, new_doc.name, amount, {origin[1]: amount} if origin in sources else {}, row.get("payment_request") or "")
			expected_by_parent[row.parent] = flt(expected_by_parent.get(row.parent, 0.0) + amount)
			left -= amount
		if doctype in PAYMENT_ORDER_DOCTYPES and wanted - amount > 0.005:
			_timeline_note("Payment Entry", row.parent, f"{new_doc.name} 改低或关了，定金松开 {wanted - max(amount, 0):,.2f}，留作没挂的", execute=True)
	frappe.flags.updater_reference = why
	new_doc.reload()
	problems = _check_payment_references_restored(new_doc, expected_by_parent)
	if problems:
		frappe.throw("收付款重挂回读对不上，整笔撤回：" + "；".join(problems), BusinessRuleRejected)
	new_doc.flags.expected_payment_allocations = dict(expected_by_parent)
	return expected_by_parent


def _deposits(order, name):
	return frappe.get_all("Payment Entry Reference", {"reference_doctype": order, "reference_name": name, "docstatus": 1, "allocated_amount": [">", 0]},
		["parent", "allocated_amount"], order_by="creation asc, idx asc")


def _deposit_room(order: str, name: str, own: float = 0) -> float:
	"""这张订单还能挂多少定金，按本位币（往来科目只收本位币的，见 ``home_account``）：不超过总额减已收付的，也不超过还没开票的部分；关了的不挂。``own``：正在算的这笔自己占着的。"""
	rounded, grand, paid, billed, status = frappe.db.get_value(order, name, ["base_rounded_total", "base_grand_total", "advance_paid", "per_billed", "status"])
	# 已转发票的定金仍计入 advance_paid。未开票部分只扣还挂在订单上的参考行，重送不能再占一遍（#5371）。
	total = flt(rounded or grand)
	reserved = sum(row.allocated_amount for row in _deposits(order, name)) - own if billed else 0
	return 0 if status == "Closed" else flt(min(total - flt(paid) + own, total * (1 - flt(billed) / 100) - reserved), 2)


def _free_deposits(doctype: str, name: str) -> None:
	"""订单改低、关闭以后，挂着的定金超过还用得上的，多的松开（自带不管，会一直挂在这张订单上，后来的单抵不到，#5367）。"""
	hung = _deposits(doctype, name)
	if not hung or (total := flt(sum(row.allocated_amount for row in hung), 2)) <= _deposit_room(doctype, name, total):
		return
	for parent in dict.fromkeys(row.parent for row in hung):
		_link_action({"op": "unreconcile", "doctype": "Payment Entry", "name": parent, "references": [{"reference_doctype": doctype, "reference_name": name}]}, {}, execute=True)
	_restore_payment_references(frappe.get_doc(doctype, name), hung, strict_full=False)


_BUNDLE_FIELDS = ("serial_and_batch_bundle", "rejected_serial_and_batch_bundle")


def _snapshot_revision_bundles(original, doc: dict) -> list[tuple[dict, str, object, dict]]:
	"""作废原单前，把修订单仍引用原单批次包的行记下来；改了批号/序列号的摘掉旧包改走批号栏，其余留待作废后同事务克隆。"""
	orig_bundles = {}
	for table in original.meta.get_table_fields():
		for row in original.get(table.fieldname) or ():
			for field in _BUNDLE_FIELDS:
				if bundle_name := row.get(field):
					orig_bundles[bundle_name] = row
	if not orig_bundles:
		return []
	queued = []
	for table in original.meta.get_table_fields():
		for new_row in doc.get(table.fieldname) or ():
			if not isinstance(new_row, dict):
				continue
			for field in _BUNDLE_FIELDS:
				old_name = new_row.get(field)
				if not old_name or old_name not in orig_bundles:
					continue
				orig_row = orig_bundles[old_name]
				batch_changed = bool(new_row.get("batch_no")) and new_row.get("batch_no") != orig_row.get("batch_no")
				serial_changed = bool(new_row.get("serial_no")) and new_row.get("serial_no") != orig_row.get("serial_no")
				if field == "serial_and_batch_bundle" and (batch_changed or serial_changed):
					new_row.pop(field, None)
					new_row["use_serial_batch_fields"] = 1
					continue
				orig_bundle = frappe.get_doc("Serial and Batch Bundle", old_name)
				if orig_bundle.docstatus != 1:
					continue
				snap = {
					"name": orig_bundle.name,
					"company": orig_bundle.company,
					"item_code": orig_bundle.item_code,
					"warehouse": orig_bundle.warehouse,
					"type_of_transaction": orig_bundle.type_of_transaction,
					"has_serial_no": orig_bundle.has_serial_no,
					"has_batch_no": orig_bundle.has_batch_no,
					"entries": [
						{
							"batch_no": entry.batch_no,
							"serial_no": entry.serial_no,
							"qty": entry.qty,
							"warehouse": entry.warehouse,
							"incoming_rate": entry.incoming_rate,
						}
						for entry in (orig_bundle.entries or ())
					],
				}
				queued.append((new_row, field, orig_row, snap))
	return queued


def _clone_revision_bundles(doctype: str, doc: dict, queued: list[tuple[dict, str, object, dict]]) -> None:
	"""在原单作废释放库存后、修订单提交前，同事务克隆新草稿批次包并挂到修订单对应行。"""
	for new_row, field, orig_row, snap in queued:
		if field == "rejected_serial_and_batch_bundle":
			wh = new_row.get("rejected_warehouse") or snap["warehouse"]
			old_qty = flt(orig_row.get("rejected_qty"))
			new_qty = flt(new_row.get("rejected_qty"))
		elif snap["type_of_transaction"] == "Outward":
			wh = new_row.get("s_warehouse") or new_row.get("warehouse") or snap["warehouse"]
			old_qty = flt(orig_row.get("qty"))
			new_qty = flt(new_row.get("qty"))
		else:
			wh = new_row.get("t_warehouse") or new_row.get("warehouse") or snap["warehouse"]
			old_qty = flt(orig_row.get("qty"))
			new_qty = flt(new_row.get("qty"))
		old_cf = flt(orig_row.get("conversion_factor") or 1)
		new_cf = flt(new_row.get("conversion_factor") or old_cf or 1)
		old_stock_qty = abs(old_qty * old_cf)
		new_stock_qty = abs(new_qty * new_cf)
		entries = [dict(entry, warehouse=wh or entry.get("warehouse")) for entry in snap["entries"]]
		if abs(new_stock_qty - old_stock_qty) > 1e-6:
			if len(entries) != 1 or entries[0].get("serial_no"):
				frappe.throw(
					f"明细行批次包 {snap['name']} 无法自动拆分，请先核对各批次或序列号的数量",
					BusinessRuleRejected,
				)
			entries[0]["qty"] = -new_stock_qty if snap["type_of_transaction"] == "Outward" else new_stock_qty
		bundle = frappe.get_doc({
			"doctype": "Serial and Batch Bundle",
			"docstatus": 0,
			"company": doc.get("company") or snap["company"],
			"item_code": new_row.get("item_code") or snap["item_code"],
			"warehouse": wh,
			"type_of_transaction": snap["type_of_transaction"],
			"has_serial_no": snap["has_serial_no"],
			"has_batch_no": snap["has_batch_no"],
			"voucher_type": doctype,
			"voucher_no": None,
			"voucher_detail_no": None,
			"is_cancelled": 0,
			"entries": entries,
		})
		bundle.insert()
		new_row[field] = bundle.name
		if field == "serial_and_batch_bundle":
			new_row["use_serial_batch_fields"] = 0


# 发货、收货、退货由系统连应收应付一次记成的几张：来源键都是这两个开头（后端 native_fulfillment 的 key；后一个是早先的写法，老单还在用）。
# 为什么账本里也要认（#4823）：值班台改单不经网页，只改或只作废其中一张，库存和应收应付就对不上。
# 第三个是总管卡、值班台、网页登记收货从改单口开的货单（``document_change``），应收应付也是当场跟着开的。
CARD_PAIR = "ai_dialog_agent:erpnext_document:pair:"
_PAIR_KEY = ("bos:fulfillment:", "bos:inventory:move:", CARD_PAIR)
EXPENSE = ":expense:"   # 付费用时当场补记的应付、付开账前欠款时补记的凭证（procurement_money.pay_supplier），来源键里带这一段
_BILLS = ("Sales Invoice", "Purchase Invoice")
_PAIR = {"Delivery Note": ("Sales Invoice", "delivery_note", "dn_detail"),
	"Purchase Receipt": ("Purchase Invoice", "purchase_receipt", "pr_detail")}


def booked_together(doc) -> list:
	"""和这张一起记成、还有效的另几张，应收应付在前、货单在后（作废照这个先后）。"""
	if doc.doctype == "Payment Entry":
		# 付费用时当场补记的应付。已经配上发票的、挂上收货单的（#5278）、这笔只付了一部分的不算：那是真有这笔费用，付款没了就还欠着（#5047）。
		bills = [frappe.get_doc(row.reference_doctype, row.reference_name) for row in doc.references
			if row.reference_doctype in ("Purchase Invoice", "Journal Entry") and 0 < flt(row.total_amount) <= flt(row.allocated_amount)]
		return [bill for bill in bills if bill.docstatus == 1 and EXPENSE in str(bill.get("bizhub_source_key") or "") and not frappe.db.exists(
			"VAT Invoice Allocation", {"reference_doctype": bill.doctype, "reference_name": bill.name, "docstatus": 1}) and not frappe.db.exists(
			"Purchase Receipt Item", {"purchase_invoice": bill.name, "docstatus": 1})]
	goods_type = next((goods for goods, pair in _PAIR.items() if doc.doctype in (goods, pair[0])), None)

	def find(doctype, key, linked=()):
		names = frappe.get_all(doctype, filters={"bizhub_source_key": ["like", re.split("~|:bill", key, maxsplit=1)[0] + "%"]}, pluck="name")
		found = [frappe.get_doc(doctype, name) for name in sorted({*names, *filter(None, linked)})]
		return [item for item in found if item.docstatus == 1 and cint(item.is_return) == cint(doc.is_return)
			and str(item.get("bizhub_source_key") or "").startswith(_PAIR_KEY)]

	if goods_type == "Delivery Note" and (doc.doctype == goods_type and not cint(doc.is_return) or not str(doc.get("bizhub_source_key") or "").startswith(_PAIR_KEY)):
		# 只挂着这一张发货单的应收都算，不看来源键：期初带进来的没有这种键，有的还开了开票、不开票两张；来源键认不出的退货单也这样认。几张货单合开的那种不动，账本自己会拦。
		# 退货从红字那边点也一样：红字行上挂的是退货单的，就从那张退货单认；只扣钱的红字挂的是原发货，不算。
		held = {doc.name} if doc.doctype == goods_type else {row.delivery_note for row in doc.items} if cint(doc.is_return) else set()
		goods = frappe.get_doc(goods_type, held.pop()) if len(held) == 1 and None not in held else None
		if not goods or goods.docstatus != 1 or cint(goods.is_return) != cint(doc.is_return):
			return []
		bills = [frappe.get_doc("Sales Invoice", name) for name in sorted(set(frappe.get_all(
			"Sales Invoice Item", filters={"delivery_note": goods.name, "docstatus": 1}, pluck="parent")))]
		return [item for item in (*(bill for bill in bills if cint(bill.is_return) == cint(doc.is_return) and {row.delivery_note for row in bill.items} == {goods.name}), goods)
			if (item.doctype, item.name) != (doc.doctype, doc.name)]
	if not goods_type or not str(doc.get("bizhub_source_key") or "").startswith(_PAIR_KEY):
		return []
	bill_type, link, _row_link = _PAIR[goods_type]
	# 改过价的应收应付换了来源键，按明细行上挂的货单认；退货的红字单行上挂的是原货单，只按来源键认（上面按是不是退货筛掉；早先的应收是货单的键后面加 :invoice）。
	goods = [doc] if doc.doctype == goods_type else find(goods_type, doc.bizhub_source_key.split(":invoice")[0], (row.get(link) for row in doc.items))
	if len(goods) > 1 or not goods and not cint(doc.is_return):
		return []
	# 货没到、只先减应收的，没有货单，开在几张应收上就有几张红字。
	bills = find(bill_type, (goods or [doc])[0].bizhub_source_key,
		frappe.get_all(f"{bill_type} Item", filters={link: goods[0].name, "docstatus": 1}, pluck="parent") if goods else ())
	return [item for item in (*bills, *goods) if (item.doctype, item.name) != (doc.doctype, doc.name)]


def billed_ahead(goods_type: str, lines, but: str = "") -> dict:
	"""订单每一行开过票、货还没走（没到）的净数量，按库存单位：开过的减收发过的，红字、退货都算进去；没有剩的不回。``but`` 是正在开票的那张货单，它自己和退它的都不算（``_bill_due`` 直接减）。

	为什么按行自己减（#5171）：看整张订单开满没满、直接开过没有，都漏开、重开过。账本自带的两种摊法也用不上：按金额摊的，应收价和订单价
	一不一样就摊错；按数量摊的照货单日期先后，补记早日子的货会占掉别张的份，也认不出我们不带货单行的红字。"""
	lines, buying, left = list(filter(None, lines)), goods_type == "Purchase Receipt", defaultdict(float)
	for doctype, link, sign, only in ((_PAIR[goods_type][0], "po_detail" if buying else "so_detail", 1, {"update_stock": 0}), (
			goods_type, "purchase_order_item" if buying else "so_detail", -1, {"name": ["!=", but], **({"return_against": ["!=", but]} if but else {}), **({"items.return_qty_from_rejected_warehouse": 0} if buying else {})})):
		for row in frappe.get_list(doctype, filters={"docstatus": 1, f"items.{link}": ["in", lines], **only}, limit_page_length=0,
				fields=["items.name as row", f"items.{link} as line", "items.stock_qty as qty"]) if lines else ():
			left[row.line] += sign * flt(row.qty)
	return {line: flt(qty, 9) for line, qty in left.items() if flt(qty, 9) > 0}


def _bill_due(goods) -> dict | None:
	"""这张发货单、收货单该开的应收应付：一张货单只开一张，订单上早开过的、已经退回的数先抵掉。开过的（有草稿的也算）、挂在先记的应付上的、退货的、关了的，回 None；
	全是白送的、订单上早开满的，``amount`` 是 0，不开。读单、总管卡、录入页、补开都只在这里算（#5281）。"""
	from erpnext.stock.doctype.delivery_note.delivery_note import get_returned_qty_map
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import get_item_wise_returned_qty

	bill_type, link, _row_link = _PAIR[goods.doctype]
	if goods.docstatus != 1 or cint(goods.is_return) or goods.status == "Closed" or goods.name and frappe.db.exists(f"{bill_type} Item", {link: goods.name, "docstatus": ["<", 2]}):
		return None
	order_line = "purchase_order_item" if goods.doctype == "Purchase Receipt" else "so_detail"
	left, rows, owed, plain, less = billed_ahead(goods.doctype, [row.get(order_line) for row in goods.items], goods.name or ""), [], 0, set(), False
	ahead = bool(left)
	back = {} if not goods.name else get_returned_qty_map(goods.name) if goods.doctype == "Delivery Note" else get_item_wise_returned_qty(goods)   # 没开应收就退过的，下面数量写死，要自己减（#5318 审查）
	for row in goods.items:
		line, factor = row.get(order_line), flt(row.conversion_factor) or 1
		opened = flt(row.qty) if row.get("purchase_invoice") or row.get("against_sales_invoice") else min(flt(row.qty), left.get(line, 0) / factor)
		if line in left:
			left[line] -= opened * factor
		qty = max(flt(row.qty - opened - flt(back.get(row.name)), 9), 0)
		owed += flt(qty * flt(row.rate), 2)
		if qty > 0 and flt(row.rate):
			plain.add(bool(cint(row.get("bizhub_no_vat_invoice"))))
		less = less or qty != flt(row.qty, 9) or bool(flt(row.get("rejected_qty")))
		# 拒收的不付钱：账本默认按到货总数开应付，这里只留合格数。单价照货单写死，不许再套一次价规（#5273）；写死时账本会清掉批号，照货单填回，挂退货要靠它认是哪块。
		rows.append({"table": "items", "row": row.name, **({"values": {"qty": qty, "rate": flt(row.rate), **({"batch_no": row.batch_no} if row.get("batch_no") else {})}} if qty else {"delete": True})})
	if len(plain) > 1:   # “不开发票”只记在应收单头，混在一张里，不开票的钱会算进该开的票（总管 12-29）
		frappe.throw("这张发货单里又有开票的货，又有不开票的货，应收要分两张：先留下开票的那几样，不开票的另记一张")
	return {"doctype": bill_type, "amount": flt(owed if less or not goods.name else goods.get("rounded_total") or goods.grand_total, 2), "rows": rows, "ahead": ahead,
		"doc": {"bizhub_no_vat_invoice": 1} if plain == {True} and bill_type == "Sales Invoice" else {}}


def _paper_differs(goods, paper: dict) -> tuple[str, bool]:
	"""账上这张货单和纸上写的对不对得上：每样货的数（按库存单位）和钱，拒收的另比。回（哪里不一样，纸上有没有没写价的）；没写价的只比数，钱照账上的。
	``paper``：``lines`` 那几行，``total`` 该付的合计。合计对上了就只比数：优惠、税摊进过单价的，照订单价记的，每行的价本来就和纸上不一样；合计对不上的一律算不一样。

	为什么（#5281 审查）：总管先按 100 一个记了，送货单写的是 120，答“是同一张”就悄悄照账上的少开了应收。整单优惠的同理，照原价记的 400、纸上实收 360，不能照 400 补开（#5273）。"""
	from erpnext.stock.get_item_details import get_conversion_factor

	sides, names, unpriced = ({}, {}), {row.item_code: row.item_name for row in goods.items}, False
	near = lambda money: flt(abs(flt(money) - flt(paper["total"])), 2) <= 0.1  # noqa: E731
	counts = paper.get("total") is not None and near(goods.grand_total)
	# 合计连拒收的一起印的：逐行再比。
	even = counts or paper.get("total") is None or any(flt(row.get("rejected_qty")) for row in paper["lines"]) and near(sum(flt(row["rate"]) * (flt(row["qty"]) + flt(row.get("rejected_qty"))) for row in paper["lines"]))
	for side, rows in zip(sides, (goods.items, map(frappe._dict, paper["lines"])), strict=True):
		for row in rows:
			code, uom = row.item_code or row.item_name, row.uom
			factor = flt(row.get("conversion_factor")) or next((flt(one.conversion_factor) for one in goods.items if one.item_code == code and uom in (None, "", one.uom)), 0) or (
				flt(get_conversion_factor(code, uom)["conversion_factor"]) if frappe.db.exists("Item", code) else 0) or 1
			total = side.setdefault(code, [0, 0, 0])
			total[0] += flt(row.qty) * factor
			total[1] += flt(row.get("rejected_qty")) * factor
			if row.rate is None or counts and side is sides[1]:
				total[2], unpriced = None, not counts
			elif total[2] is not None:
				total[2] += flt(flt(row.qty) * flt(row.rate), 2)
	said = lambda one: "没有" if not one else f"{one[0]:.12g}" + (f"（拒收 {one[1]:.12g}）" if one[1] else "") + ("" if one[2] is None else f"、{one[2]:.12g} 元")  # noqa: E731
	differs = [f"“{names.get(code) or code}”账上 {said(book)}，纸上 {said(own)}" for code in dict.fromkeys([*sides[0], *sides[1]]) for book, own in [[side.get(code) for side in sides]]
		if not book or not own or flt(book[0] - own[0], 4) or flt(book[1] - own[1], 4) or own[2] is not None and abs(book[2] - own[2]) > 0.1]   # 一毛以内是逐行四舍五入的尾差
	return "；".join(differs or ([] if even else [f"账上合计 {flt(goods.grand_total):.12g} 元，纸上 {flt(paper['total']):.12g} 元"])), unpriced


@frappe.whitelist()
def bill_due(goods=None, doctype: str = "", name: str = "", paper=None, spot=None, coming=0) -> dict | None:
	"""读单先问：账上那张货单（``doctype``、``name``）还差多少应收应付没开；``paper`` 是纸上写的（见 ``_paper_differs``），对不上的写在 ``differs``。
	``goods`` 是还没记进去的那张，照它算要开多少。``spot``：来源没说收没收钱的发货，再问要不要替现结客户记现金（见 ``_spot_cash``）。"""
	if goods:
		said = frappe.parse_json(goods)
		frappe.has_permission(said["doctype"], "read", throw=True)
		goods = frappe.new_doc(said["doctype"]).update({**said, "docstatus": 1})
	else:
		goods = frappe.get_doc(doctype, name, check_permission="read")
	if not (due := _bill_due(goods)) or goods.name and not due["amount"]:
		return None
	differs, unpriced = _paper_differs(goods, frappe.parse_json(paper)) if paper else ("", False)
	return {**due, "differs": differs, "unpriced": unpriced, "spot": _spot_cash(goods, cint(coming)) if cint(spot) and due["amount"] else None}


def _spot_cash(goods, coming=False) -> str | None:
	"""客户档案勾了“现结”的，发货就付了现金：该替他记一笔现金收款的回空串，不能替他记的回为什么，没勾的回 None。只在这里判（#5281）。
	现结是账上两清、发一票收一票。还有没挂完的收款（钱先到，或订单上先付了定金）、没收清的应收，就不是当场付清：只用已经收的，差的留作应收。
	``coming``：一起读到的另有一笔收款写明付的就是这张，还没记到（#5142）；同一条消息里已经记了收款的一样。
	为什么：群里先说“已收款”记了一张，发货又记一张，同一笔钱两张，值班台还把对的那张作废了（12-18，#5041）；定金分几次发货的，自动补差额会造出没收过的钱。
	退过货、欠款成了负数的同样不算两清。"""
	if goods.doctype != "Delivery Note" or not frappe.db.get_value("Customer", goods.customer, "bizhub_cash_settlement"):
		return None
	theirs = {"docstatus": 1, "company": goods.company}
	got = {**theirs, "payment_type": "Receive", "party_type": "Customer", "party": goods.customer}
	orders, source = [row.against_sales_order for row in goods.items if row.get("against_sales_order")], goods.get("bizhub_source_message")
	if (coming or frappe.db.exists("Payment Entry", {**got, "unallocated_amount": [">", 0]})
			or orders and frappe.db.exists("Payment Entry Reference", {"docstatus": 1, "reference_doctype": "Sales Order", "reference_name": ["in", orders], "allocated_amount": [">", 0]})
			or source and frappe.db.exists("Payment Entry", {**got, "bizhub_source_message": source, "bizhub_source_key": ["not like", "%:cash:%"]})
			or frappe.db.exists("Sales Invoice", {**theirs, "customer": goods.customer, "outstanding_amount": ["!=", 0]})):
		return "现结客户，但发货前账上有没挂完的收款或没收清的应收，或者一起发来的有这票的收款：先用已经收的，差额留作应收，没自动记现金"
	return ""


def _bill_goods(goods, action, created, created_docs) -> tuple:
	"""货单记好，当场照它开应收、应付（账本自带的“从货单生成”），记在同一天。回（开的那张，接着要办的动作，要在卡上说的一句）；没有要开的都是空。
	``spot``：来源没说收没收钱的，现结客户当场跟着记一笔现金收款。

	为什么在账本里（#5281）：总管的卡一次提交好几步，货单的号、订单的行这时才有。原来靠总管自己多写一步开票，漏写没人知道，
	样板机上发了 1760 的货、账上不欠钱，送货单再来答“是同一张”，应收和当场收的 500 都没了（12-29）。"""
	if not (due := _bill_due(goods)) or not due["amount"]:
		return None, [], ""
	if action.get("paper") and (differs := _paper_differs(goods, action["paper"])[0]):   # 问和答之间，账上那张又被改过
		frappe.throw(f"{goods.name} 和纸上对不上：{differs}。先把那张改对再补开")
	key, source = str(action.get("key") or goods.get("bizhub_source_key") or ""), goods.get("bizhub_source_message")
	spot = _spot_cash(goods, action.get("coming")) if action.get("spot") else None
	# 只补原单的答复不能跨过退货、撤票或现结变化。用账本此刻的来源行、金额和收现动作复核（#5281）。
	if action.get("fills") and action["fills"] != {**{key: due[key] for key in ("doctype", "amount", "rows")}, "spot": spot, "differs": ""}:
		frappe.throw(f"{goods.name} 现在要补开的明细或收款有变化，请重新核对。")
	# 表头填什么由叫开的一方带来，这里不替企业定抵不抵预收；现结客户不能替他记现金的，先用已经收的。
	doc = _create({"doctype": due["doctype"], "from": {"doctype": goods.doctype, "name": goods.name}, "rows": due["rows"],
		"paid_now": action.get("paid_now"), "doc": {**({"allocate_advances_automatically": 1} if due["doctype"] == "Purchase Invoice" else {}), "posting_date": str(goods.posting_date), "set_posting_time": 1, **due["doc"],
			**({"bizhub_source_key": _fresh_key(due["doctype"], key)} if key else {}), **({"bizhub_source_message": source} if source else {}), **(action.get("doc") or {}), **({"allocate_advances_automatically": 1, "only_include_allocated_payments": 0} if spot else {})}}, created, created_docs)
	_timeline_note(doc.doctype, doc.name, "；".join(filter(None, (str(action.get("note") or ""), spot))), execute=True)
	if spot != "" or flt(doc.outstanding_amount) <= 0:
		return doc, [], spot or ""
	# 收款的来源键跟着货单，隔几天原件再来认得出收过（和后台 native_direct.cash_key 同一把）。
	paid = goods.get("bizhub_source_key") or f"bos:fulfillment:{goods.name}"
	day, amount = str(goods.posting_date), doc.outstanding_amount
	others = [row for own in ({"party": goods.customer, "paid_amount": amount}, *([{"bizhub_source_message": source}] if source else [])) for row in frappe.get_all("Payment Entry",
		filters={"docstatus": 1, "payment_type": "Receive", "party_type": "Customer", **own}, fields=["name", "party", "paid_amount", "posting_date", "bizhub_source_message"])]
	# 以前的收款都挂完了，收的是别的单的钱：隔两天又买同样多、一条消息报两张现结的，都不算这笔。同一条消息里已经收的和这笔一起报，各认各的：
	# 只报这一笔，同客户同额的第二张会被认成第一张那笔，现金少记、应收一直挂着（#5318 审查）。
	rows = [*({"party": row.party, "amount": row.paid_amount, "day": str(row.posting_date), "messages": [source], "doc": row.name} for row in {row.name: row for row in others}.values() if source and row.bizhub_source_message == source),
		{"party": goods.customer, "amount": amount, "day": day, "messages": [source] if source else []}]
	return doc, [{"op": "receive_payment", "ref": f"{action['ref']}c", "step": action.get("step"), "payload": {
		"customer": goods.customer, "posting_date": day, "amount": amount, "mode_of_payment": "现金", "source_message": source,
		"source_key": f"{paid.partition('~')[0] if goods.amended_from else paid}:cash", "basis": "现结客户，照发货当场记收现金",
		"allocations": [{"sales_invoice": doc.name, "amount": amount}], "distinct_from": [row.name for row in others], "rows": rows, "index": len(rows) - 1, "redo": True}}], ""


def cancel_expense(doc, method=None):
	"""付款作废，当场补记的费用跟着作废，不然费用还在、看着像欠这家的钱（#5047）。挂在账本的作废钩子上：网页、账本后台、值班台走哪条路都一样。"""
	doc.flags.expenses = booked_together(doc)
	for bill in doc.flags.expenses:
		bill.flags.ignore_permissions = True
		bill.cancel()


@frappe.whitelist()
def booked_with(doctype: str, name: str) -> list:
	"""网页作废前问：这张和哪几张是一起记的。"""
	return [{"doctype": item.doctype, "name": item.name}
		for item in booked_together(frappe.get_doc(doctype, name, check_permission="read"))]


def bills_to_redo(doc) -> list:
	"""改这张货单要跟着重开的应收应付、红字。"""
	return booked_together(doc) if doc.doctype in _PAIR else []


def _guard_booked_together(original, doc) -> None:
	"""一起记的几张里，改的不是（能带着应收应付走的）货单：数量、货品、往来方不许单改。"""
	def said(source):
		return source.get("customer") or source.get("supplier"), [
			(row.get("item_code"), flt(row.get("qty")), row.get("uom")) for row in source.get("items") or ()]

	if said(original) != said(doc) and not original.flags.part and (others := booked_together(original)):
		names = "、".join(item.name for item in others)
		frappe.throw(f"{original.name} 和 {names} 是一起记的，数量、货品、往来方不能只改这一张：" + (
			"退货请两张一起作废，再照原件重记" if cint(original.is_return) else f"请改 {others[-1].name}，这张会跟着改"
			+ ("。货没少发、只是少收钱的，别改数量，对这张开一张红字销售单" if original.doctype == "Sales Invoice" else "")), BusinessRuleRejected)


def _take_down_bills(original, doc: dict, bills: list, cancelled: list | None) -> list:
	"""改货单前先撤下一起记的应收应付，回 [(原应收应付, 挂着的收付款单号)]。"""
	taken = []
	for bill in bills:
		payments = list(dict.fromkeys(row.parent for row in _snapshot_payment_references(bill, doc)))
		with _allowing_vat_invoice_replacement(bill.doctype, bill.name):
			from bizhub_erp.document_change import cancel_document
			cancel_document(bill)
		if cancelled is not None:
			cancelled.append(bill.name)
		taken.append((bill, payments))
	original.reload()   # 撤应收应付会回写货单的开票进度，作废前按最新那一版来
	doc["per_billed"] = 0
	for row in doc.get("items") or ():
		row["billed_amt"] = 0
	return taken


def _redo_bill(bill, payments: list, old, new, bills: list):
	"""照改好的货单重开应收应付，和当初一起记时同一个官方“从货单生成”；单独改过的单价、对方票号和来源、单头的几个勾照旧，收付款挂回来。
	``bills`` 是这张货单原来开的全部几张：都没开进去的数（订单上早开过票的）照旧不开，不然同一批货开两遍；分开票、不开票两张的，各开各的行。"""
	moved = str(old.posting_date) != str(new.posting_date) and str(bill.posting_date) == str(old.posting_date)
	if cint(bill.is_return):   # 退货的红字挂在原应收上，不是照退货单生成的：照抄重开，行指到改好的退货单
		redone, lines = frappe.copy_doc(bill), {was.name: now.name for was, now in zip(old.items, new.items)}
		redone.update({"amended_from": bill.name, "bizhub_source_key": bill.bizhub_source_key and _fresh_key(bill.doctype, bill.bizhub_source_key), "set_posting_time": 1,
			"posting_date": new.posting_date if moved else bill.posting_date, "due_date": None, "payment_schedule": []})
		for row in redone.items:
			if row.get(_PAIR[old.doctype][1]) == old.name:
				row.update({_PAIR[old.doctype][1]: new.name, _PAIR[old.doctype][2]: lines[row.get(_PAIR[old.doctype][2])]})
		_submit_revision(redone)
		return redone
	order_link = "so_detail" if old.doctype == "Delivery Note" else "purchase_order_item"
	opened, ahead = defaultdict(float), defaultdict(float)
	for row in (row for one in bills for row in one.items):
		opened[row.get(_PAIR[old.doctype][2])] += flt(row.qty)
	for row in old.items:
		ahead[row.get(order_link) or row.item_code] += max(flt(row.qty) - opened[row.name], 0) * flt(row.conversion_factor or 1)
	billed = {row.get(_PAIR[old.doctype][2]): flt(row.rate) for row in bill.items}
	# 单独改过的价跟着原来那一行走，同货同价的几行不串；新加的行照货单上的价。
	came, own = new.flags.rows_from or {}, {row.name: (row.item_code, flt(row.rate), billed.get(row.name, flt(row.rate))) for row in old.items}
	if not any(came.values()) and any(was != now for _item, was, now in own.values()):
		frappe.throw(f"{bill.name} 上有单独改过的价，这次增删了行又没带着改自哪一行，分不清哪行是哪个价。请一行一行改，或两张一起作废，再照原件重记")
	rows = []
	for row in new.items:
		item, was, now = own.get(came.get(row.name)) or (row.item_code, 0, 0)
		values = {"rate": now} if now != was and (item, was) == (row.item_code, flt(row.rate)) else {}
		line, factor = row.get(order_link) or row.item_code, flt(row.conversion_factor or 1)
		skipped = min(flt(row.qty), flt(ahead[line] / factor, 6))
		ahead[line] -= skipped * factor
		left = 0 if len(bills) > 1 and cint(row.get("bizhub_no_vat_invoice")) != cint(bill.get("bizhub_no_vat_invoice")) else flt(row.qty - skipped, 6)
		if flt(row.get("rejected_qty")) or left != flt(row.qty):   # 拒收的不付钱：官方底稿按到货总数开，这里只留合格数（同 _bill_due）
			values["qty"] = left
		if values:
			rows.append({"table": "items", "row": row.name, **({"values": values} if left else {"delete": True})})
	if len([row for row in rows if row.get("delete")]) == len(new.items):
		frappe.throw(f"照这样改，{bill.name} 上一样货都不剩了。请整张作废，再照原件重记")
	redone, _source = _mapped_draft({"doctype": bill.doctype, "from": {"doctype": new.doctype, "name": new.name}, "rows": rows, "doc": {
		**{key: bill.get(key) for key in ("remarks", "bill_no", "bill_date", "bizhub_source_message", "payer_entity", "bizhub_no_vat_invoice", "bizhub_estimated") if bill.meta.has_field(key)},
		"amended_from": bill.name, "bizhub_source_key": bill.bizhub_source_key and _fresh_key(bill.doctype, bill.bizhub_source_key), "set_posting_time": 1,
		"posting_date": new.posting_date if moved else bill.posting_date, "due_date": None if moved else bill.due_date,
		"payment_schedule": [], "allocate_advances_automatically": 0}}, {}, None)
	_submit_revision(redone)
	_check_mapped(redone, new.name, rows)
	# 先挂回原来那几笔，挂满为止；数量改大了，同一笔没用完的也接着挂，改小了多出来的留作预收预付。
	_restore_payment_references(redone, [frappe._dict(parent=name, allocated_amount=frappe.db.get_value(
		"Payment Entry", name, "unallocated_amount")) for name in payments], strict_full=False)
	return redone


def _amend_in_place(original, doc: dict, *, cancelled: list | None = None):
	"""已锁定的已提交原单原生作废，按 ``doc``（改好的整份单据）修订再提交；页面修订和通用更正（``revise``）共用这一份。
	来源键被作废原单占着时接 ``~n``；原单挂着的收付款核销与采购收货单在同一事务里快照并重挂回新单，入库腿负库存延后到新单提交后再核。
	和应收应付一起记的货单，应收应付跟着重开（放在新单的 ``flags.bills``）。"""
	doctype = original.doctype
	doc = dict(doc)
	doc.update(doctype=doctype, amended_from=original.name, docstatus=0)
	doc.pop("name", None)
	if doctype == "Purchase Receipt":   # 收到数＝合格＋拒收：自带网页靠页面脚本代算，这里不算的话到货单一改数量就被拒收（#4823）
		for row in doc.get("items") or ():
			row["received_qty"] = flt(row.get("qty")) + flt(row.get("rejected_qty"))
	bills = bills_to_redo(original)
	if not bills or cint(original.is_return):   # 红字是照原应收开的，退货单改了数量它跟不了，只跟日期、仓库、批号
		_guard_booked_together(original, doc)
	if bills and cint(original.is_return):
		doc["issue_credit_note"] = 0   # 红字由下面照原样重开，自带的“退款”勾不许再开一张
	bills = _take_down_bills(original, doc, bills, cancelled) if bills else []
	queued_bundles = _snapshot_revision_bundles(original, doc)
	payments = _snapshot_payment_references(original, doc)
	receipts = _purchase_receipts(doctype, original.name) if doctype in PURCHASE_RECEIPT_LINKS else []
	from bizhub_erp.document_change import cancel_document
	receipt_copies = []
	if receipts:
		after_items = doc.get("items") or []
		if len(after_items) != len(original.items):
			frappe.throw(f"{original.name} 已关联采购收货单，增删明细行前请先处理关联收货单", BusinessRuleRejected)
		changes = {
			old_row.name: new_row
			for old_row, new_row in zip(original.items, after_items)
			if isinstance(new_row, dict)
		}
		receipt_copies = [_copy_purchase_receipt(receipt, original, changes) for receipt in receipts]
		for receipt in receipts:
			cancel_document(receipt)
			if cancelled is not None and receipt.name not in cancelled:
				cancelled.append(receipt.name)
		original.reload()
	checks = _stock_revision_checks(original, {"op": "submit", "doctype": doctype, "doc": doc})
	if doctype in ("Sales Invoice", "Purchase Invoice"):
		with _allowing_vat_invoice_replacement(doctype, original.name):
			cancel_document(original, checks)
	else:
		cancel_document(original, checks)
	if original.flags.expenses:   # 付款原地改了日期、金额：当场补记的费用照改后的重开
		from bizhub_erp.procurement_money import redo_expense
		redo_expense(original, doc)
	if doctype == "Payment Entry" and original.book_advance_payments_in_separate_party_account:
		# 先记成预收预付、后来挂上发票的，照抄预收预付科目自带存不进去。没点名改的留空，自带按往来方补；没挂发票的它再自己转回预收预付（#5090）。
		side = original.party_account_field
		if doc.get(side) == original.get(side):
			doc.update({side: None, f"{side}_account_type": None, f"{side}_account_currency": None})
	if queued_bundles:
		_clone_revision_bundles(doctype, doc, queued_bundles)
	doc.pop("bizhub_source_key", None)
	if source_key := original.get("bizhub_source_key"):
		doc["bizhub_source_key"] = _fresh_key(doctype, source_key)
	if payments:
		doc.pop("advances", None)
		doc.pop("outstanding_amount", None)
		if doctype in PAYMENT_ORDER_DOCTYPES:
			doc["advance_paid"] = 0
	if receipts:
		doc["per_received"] = original.get("per_received") or 0
		for old_row, new_row in zip(original.items, doc.get("items") or []):
			if isinstance(new_row, dict):
				for field in ("received_qty", "received_stock_qty"):
					if field in new_row:
						new_row[field] = old_row.get(field) or 0
	new_doc = frappe.get_doc(doc)
	with keeping_ledger_position(new_doc, checks):
		_submit_revision(new_doc)
	if checks:
		_settle_stock_revision(checks, new_doc)
	# 销售单、订单改低了价，收付过的款挂满为止，多的留作预收预付；别的单少挂一分都不行。
	expected_payments = _restore_payment_references(new_doc, payments, strict_full=doctype not in ("Sales Invoice", *PAYMENT_ORDER_DOCTYPES))
	for copy in receipt_copies:
		_restore_purchase_receipt(copy, original, new_doc)
	if receipt_copies:
		new_doc.reload()
		if expected_payments:
			new_doc.flags.expected_payment_allocations = expected_payments
	new_doc.flags.bills = [_redo_bill(bill, names, original, new_doc, [one for one, _ in bills]) for bill, names in bills]
	return new_doc


# 通用更正（所有者 12-07：「为什么不把这种权限全部放开给值班台？？ 非要碰到事情一点一点补吗？」「好的 就这样做」）：
# 值班台对任意单据改栏位、作废重做、作废，不再按单据类型逐个登记写口。只守三条底线：改前整份备份成私有附件（``attach``）、
# 改完在同一事务里回读并核总账借贷（``verify``，对不上整个请求回滚，库里什么都不留）、原单和新单时间线各留一句（``comment``）。
# - revise：已提交的单原生作废＋修订 {"ref","op":"revise","doctype","name","expected_modified","doc":{改好的整份单据}}；
#   只去掉几行、其余照旧的，不给 ``doc``，给 ``without``：[明细行号]（退货时撤红字上只扣一部分的那几行）
# - edit：没提交的单（不能提交的单、草稿）原单原生保存；已提交的单只改“提交后允许修改”的栏时原生提交后修改
#   {"op":"edit","doctype","name","expected_modified",
#   "values":{表头栏: 值},"rows":[{"table","row":原单行号,"values":{栏: 值}}]}
# - verify：回读核对 {"op":"verify","doctype","name"|"$引用","fields":{栏: 值},"rows":[{"table","index":第几行(0起),"values":{…}}]}
# - create：新建 {"ref","op":"create","doctype","key":重放键,"doc":{表头栏: 值, 子表栏: [{栏: 值}]}}（所有者 12-08 选
#   “给值班台的改数据入口加上新建”，首个用途是会计维度过滤这类只有管理员后台能建的配置）。Frappe 自带 insert，
#   可提交的单接着 submit（和 /api/resource 新建同一条路，必填、链接、重复等由 ERPNext 自己校验）。新建没有“改前”，
#   留痕靠后面的 comment；同样内容重交按时间线里的重放键认回同一张有效单，不建第二张。
# - rename：改名或合并 {"op":"rename","doctype","name":原名,"new_name":新名,"merge":false}，见 ``_rename_document``。
# 以下四种是 ERPNext 16.61 自带能力的薄壳（#4596，所有者 12-17「全部一起接」）：
# - create 带 "from":{"doctype":来源单据类型,"name":来源单号|"$引用"}：官方“从来源单生成”出底稿，
#   "doc" 改表头，"rows":[{"table","row":来源明细行号,"values"|"delete":true}] 改或去底稿里来自那一行的行，见 ``_mapped_draft``。
# - files：给单挂上站上已有的文件、或把挂着的解绑 {"op":"files","doctype","name","attach":[文件地址],"detach":[文件地址]}。
# - offset：往来对冲 {"op":"offset","voucher_type","voucher_no","invoice_type","invoice_no","amount","key":重放键}。
# - split_batch：拆批次 {"op":"split_batch","batch","warehouse","qty","new_batch_id","key":重放键}。
# 多步：同一请求里各动作带 "step":第几步（``erpnext.document`` 的 steps），开头一次锁住各步原单，见 ``_lock_steps``。


def _revise(action, cancelled: list | None = None):
	original = frappe.get_doc(action["doctype"], action["name"], for_update=True)
	if (not original.meta.is_submittable or original.docstatus != 1
			or str(original.modified) != str(action.get("expected_modified") or "")):
		frappe.throw("原单已变化，请重新预览")
	doc = action.get("doc") or {}
	if gone := action.get("without"):
		from bizhub_erp.document_change import _amended_copy
		original.flags.part, kept = True, {**json.loads(frappe.as_json(original.as_dict())), "set_posting_time": 1,
			"due_date": None, "payment_schedule": [], "grand_total": 0, "rounded_total": 0}  # 少了几行，旧合计作废，账本自己重算
		doc = _amended_copy({**kept, "items": [row for row in kept["items"] if row["name"] not in gone]})
	return original, _amend_in_place(original, doc, cancelled=cancelled)


def _edit_rows(doc, rows):
	"""``rows`` 指到的明细行：[(table, 行, 要改的栏)]；行号不在这张单里就拦。"""
	found = []
	for item in rows or ():
		table = item.get("table")
		row = next((line for line in doc.get(table) or () if line.name == item.get("row")), None)
		if row is None:
			frappe.throw(f"{doc.doctype} {doc.name} 里没有明细行 {item.get('row')}")
		found.append((table, row, item.get("values") or {}))
	return found


def _edit_deletes(doc, deletes):
	"""``deletes`` 指到的要删明细行：[(table, 行)]；行号不在这张单里就拦。"""
	found = []
	for item in deletes or ():
		table = item.get("table")
		row = next((line for line in doc.get(table) or () if line.name == item.get("row")), None)
		if row is None:
			frappe.throw(f"{doc.doctype} {doc.name} 里没有明细行 {item.get('row')}")
		found.append((table, row))
	return found


def _edit_same(action) -> bool:
	if action.get("appends") or action.get("deletes"):
		return False
	if not frappe.db.exists(action["doctype"], action["name"]):
		return False
	doc = frappe.get_doc(action["doctype"], action["name"])
	return all(_same_field_value(doc.meta.get_field(key), doc.get(key), value)
		for key, value in (action.get("values") or {}).items()) and all(
		_same_field_value(row.meta.get_field(key), row.get(key), value)
		for _table, row, values in _edit_rows(doc, action.get("rows")) for key, value in values.items())


def _edit(action):
	doc = frappe.get_doc(action["doctype"], action["name"], for_update=True)
	if doc.docstatus not in (0, 1) or str(doc.modified) != str(action.get("expected_modified") or ""):
		frappe.throw("单据刚被改过，请重新预览")
	rows = _edit_rows(doc, action.get("rows"))
	deletes = _edit_deletes(doc, action.get("deletes"))
	appends = list(action.get("appends") or ())
	if doc.docstatus == 1:
		# 已提交的单只改“提交后允许修改”的栏（ERPNext 原生提交后修改，不作废、不重过账）；别的栏走 revise 作废重做。
		locked = [key for key, _ in (action.get("values") or {}).items()
			if not (doc.meta.get_field(key) and doc.meta.get_field(key).allow_on_submit)]
		for table, row, values in rows:
			table_df = doc.meta.get_field(table)
			table_allowed = bool(table_df and table_df.allow_on_submit)
			locked += [key for key in values
				if not (table_allowed or (row.meta.get_field(key) and row.meta.get_field(key).allow_on_submit))]
		for table, _row in deletes:
			table_df = doc.meta.get_field(table)
			if not (table_df and table_df.allow_on_submit):
				locked.append(table)
		for item in appends:
			table = item.get("table")
			table_df = doc.meta.get_field(table)
			if not (table_df and table_df.allow_on_submit):
				locked.append(str(table or ""))
		if locked:
			frappe.throw(f"{doc.doctype} {doc.name} 已提交，{'、'.join(dict.fromkeys(locked))} 提交后不能直接改，请重新预览")
	for key, value in (action.get("values") or {}).items():
		doc.set(key, value)
	for _table, row, values in rows:
		for key, value in values.items():
			row.set(key, value)
	touched_tables = set()
	for table, row in deletes:
		doc.remove(row)
		touched_tables.add(table)
	for item in appends:
		table = item.get("table")
		if not (doc.meta.get_field(table) and doc.meta.get_field(table).fieldtype in ("Table", "Table MultiSelect")):
			frappe.throw(f"{doc.doctype} 没有明细表 {table}")
		doc.append(table, dict(item.get("values") or {}))
		touched_tables.add(table)
	for table in touched_tables:
		for idx, row in enumerate(doc.get(table) or (), 1):
			row.idx = idx
	doc.save(ignore_permissions=_own_threshold_note(doc) or None)
	return doc


def _submit_draft(action):
	"""将已存在的草稿单（docstatus=0）原生提交入账。"""
	doc = frappe.get_doc(action["doctype"], action["name"], for_update=True)
	if not doc.meta.is_submittable:
		frappe.throw(f"{doc.doctype} 不是可提交单据")
	if doc.docstatus == 1:
		return doc
	if doc.docstatus != 0 or str(doc.modified) != str(action.get("expected_modified") or ""):
		frappe.throw("草稿单已变化，请重新预览")
	doc.submit()
	return doc


def _created_by_key(action):
	"""同一份新建已经办过：时间线里记着这个重放键、还有效（没作废）的那张。键现在藏在标签属性里，旧单写在正文里，两种都认。"""
	key = str(action.get("key") or "").strip()
	if not key:
		frappe.throw("通用新建要带重放键")
	names = frappe.get_all("Comment", filters={"reference_doctype": action["doctype"], "comment_type": "Comment",
		"content": ["like", f"%{key}%"]}, pluck="reference_name")
	for name in dict.fromkeys(names):
		status = frappe.db.get_value(action["doctype"], name, "docstatus")
		if status is not None and cint(status) != 2:
			return name
	return None


def _create(action, created=None, created_docs=None):
	if not action.get("from"):
		doc = frappe.get_doc(dict(_resolve(action.get("doc") or {}, created or {}, created_docs), doctype=action["doctype"]))
		for index, was in (action.get("fixed") or {}).items():   # 票面优惠、税摊进了单价的行（#5273）：{第几行: 原价}
			row, doc.ignore_pricing_rule = doc.items[cint(index)], 1
			row.update({**fixed_price(row.rate, moves_stock=True), "price_list_rate": flt(was), "discount_percentage": 0 if flt(row.rate) else 100, "discount_amount": max(flt(was) - flt(row.rate), 0)})  # 账本自动存价目表时存的是折前的价
	else:  # 来源行可以写 ``$goods.items.<第几行>``：指同一次请求里刚建的那张单，同一批号、同一订单行分几行的也分得清
		action = {**action, "rows": _resolve(action.get("rows") or [], created or {}, created_docs)}
		doc, source_name = _mapped_draft(action, created or {}, created_docs)
	_prepare_voucher(doc)
	doc.flags.updater_reference = frappe.flags.updater_reference  # 新建自带不记修改记录，给了这一格才记一条“谁叫建的”
	doc.insert()
	if paid := flt(action.get("paid_now")):
		# 当场收了钱的应收：收的钱先抵它，自带的“自动抵预收”只补不够的那一截（官方“当场收款”的单干脆不抵，见 AccountsController.validate）。
		# 不留这一截，旧预收先把单抵满，今天收的钱反倒没单可挂（#5278）。
		left, doc.allocate_advances_automatically = max(flt(doc.rounded_total or doc.grand_total) - paid, 0), 0
		for row in list(doc.advances):
			row.allocated_amount = min(flt(row.allocated_amount), flt(left, 2))
			left -= row.allocated_amount
			if not row.allocated_amount:
				doc.remove(row)
		doc.save()
	if doc.meta.is_submittable and action.get("submit", True):
		doc.submit()
	if action.get("from"):
		_check_mapped(doc, source_name, action.get("rows"))
	return doc


# 来源单据类型＋目标单据类型 → ERPNext 16.61 自带的“从来源单生成”（页面上“创建 → …”按钮调的同一个方法）。
# 为什么（#4596，盘点 A.3 第 11 项）：值班台手搭整张单常漏 so_detail / dn_detail / return_against 这类关联，
# 官方映射一次带全。调用方只给两种单据类型和来源单号，不收方法名、不按传入路径反射，表外的一律拒。
_MAPPERS = {
	("Quotation", "Sales Order"): "erpnext.selling.doctype.quotation.quotation.make_sales_order",
	("Sales Order", "Delivery Note"): "erpnext.selling.doctype.sales_order.sales_order.make_delivery_note",
	("Sales Order", "Sales Invoice"): "erpnext.selling.doctype.sales_order.sales_order.make_sales_invoice",
	("Delivery Note", "Sales Invoice"): "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_invoice",
	("Delivery Note", "Delivery Note"): "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_return",
	("Sales Invoice", "Delivery Note"): "erpnext.accounts.doctype.sales_invoice.sales_invoice.make_delivery_note",
	("Sales Invoice", "Sales Invoice"): "erpnext.accounts.doctype.sales_invoice.sales_invoice.make_sales_return",
	("Material Request", "Purchase Order"): "erpnext.stock.doctype.material_request.material_request.make_purchase_order",
	("Material Request", "Stock Entry"): "erpnext.stock.doctype.material_request.material_request.make_stock_entry",
	("Purchase Order", "Purchase Receipt"): "erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_receipt",
	("Purchase Order", "Purchase Invoice"): "erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_invoice",
	("Purchase Receipt", "Purchase Invoice"): "erpnext.stock.doctype.purchase_receipt.purchase_receipt.make_purchase_invoice",
	("Purchase Receipt", "Purchase Receipt"): "erpnext.stock.doctype.purchase_receipt.purchase_receipt.make_purchase_return",
	("Purchase Receipt", "Stock Entry"): "erpnext.stock.doctype.purchase_receipt.purchase_receipt.make_stock_entry",
	("Purchase Invoice", "Purchase Receipt"): "erpnext.accounts.doctype.purchase_invoice.purchase_invoice.make_purchase_receipt",
	("Purchase Invoice", "Purchase Invoice"): "erpnext.accounts.doctype.purchase_invoice.purchase_invoice.make_debit_note",
}
# 收付款单按官方 get_payment_entry 从这几种单生成（带好往来方、科目和核销行）。
_PAYMENT_SOURCES = ("Sales Order", "Sales Invoice", "Purchase Order", "Purchase Invoice")


def fixed_price(rate, *, moves_stock: bool) -> dict:
	"""写明了单价的行就照它记：来源单抄来的折扣、加价、价目价会把它改掉，应收应付还会按抄来的批号重新取价，都清掉；动库存的单批号留着。"""
	return {"price_list_rate": flt(rate), "discount_percentage": 0, "discount_amount": 0, "margin_type": None, "margin_rate_or_amount": 0,
		"mapped_additional_discount_amount": 0,
		**({} if moves_stock else {"use_serial_batch_fields": 0, "batch_no": None, "serial_no": None, "serial_and_batch_bundle": None})}


def _source_line(doc, table, line):
	"""官方底稿（或生成好的单）里来自来源明细行 ``line`` 的那一行：映射把来源行号写进 so_detail、dn_detail 这类栏，按值认；
	认出不止一行就拒（不猜改哪行）。"""
	rows = [row for row in doc.get(table) or () if line in row.as_dict().values()]
	if len(rows) > 1:
		frappe.throw(f"{table} 里有 {len(rows)} 行都带着 {line}，认不出是哪一行")
	return rows[0] if rows else None


def _mapped_draft(action, created, created_docs):
	source = action.get("from") or {}
	source_doctype, target = source.get("doctype"), action["doctype"]
	source_name = _resolve(source.get("name"), created, created_docs)
	if (source_doctype, target) not in _MAPPERS and not (target == "Payment Entry" and source_doctype in _PAYMENT_SOURCES):
		frappe.throw(f"不支持从 {source_doctype} 生成 {target}：只认 ERPNext 自带的“从来源单生成”")
	if frappe.db.get_value(source_doctype, source_name, "docstatus") != 1:
		frappe.throw(f"来源单 {source_doctype} {source_name} 不是已提交的有效单")
	if target == "Payment Entry":
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		doc = get_payment_entry(source_doctype, source_name)
	else:
		doc = frappe.get_attr(_MAPPERS[(source_doctype, target)])(source_name)
		if doc.get("is_return") and target in ("Sales Invoice", "Purchase Invoice"):
			# 冲红连订单的已开票数一起退回（官方只有从退货发货单开红字时自带这样做，采购没有）：不退，同一张订单补发、补收会报超额。
			doc.set("update_billed_amount_in_" + ("sales_order" if target == "Sales Invoice" else "purchase_order"), 1)
		if source_doctype == target and doc.get("is_return") and target in _BILLS:
			# 红字减在原单上。旧合计要清掉：账本重算之前先拿它比原单没收的数，照整张退的合计比，会改成另挂、原单不减。
			# “估价”和税票号是原单自己的：原单定了价、红字还会一直挂在“还没定价”里。钟点照原单：隔天才说昨天退的，按现在的钟点会早过原单，账本不收。
			doc.update({"posting_time": frappe.db.get_value(target, source_name, "posting_time"), "update_outstanding_for_self": 0, "grand_total": 0, "rounded_total": 0, "bizhub_estimated": 0, "bizhub_tax_invoice_no": ""})
	for key, value in (action.get("doc") or {}).items():
		doc.set(key, value)
	if target in ("Sales Invoice", "Purchase Invoice") and source_doctype != target and not (action.get("doc") or {}).get("due_date"):
		doc.update({"due_date": None, "payment_schedule": []})   # 来源单抄来的是按开单那天算的，补记以前日子会被拦；清掉，账本存单时自己按这张单的日期重算
	doc.flags.dont_auto_add_taxes = (action.get("doc") or {}).get("taxes") == []   # 说了不带税的，自带存单时别又补上
	for item in action.get("rows") or ():
		row = _source_line(doc, item.get("table"), item.get("row"))
		if row is None and item.get("delete"):
			continue  # 早开完的行官方本来就不带出，不用去掉
		if row is None:
			frappe.throw(f"官方底稿 {item.get('table')} 里没有来自来源明细行 {item.get('row')} 的行（已发完、已开完的行官方不带出）")
		if item.get("delete"):
			doc.remove(row)
		else:
			values = item.get("values") or {}
			if values.get("rate") is not None:
				doc.ignore_pricing_rule = 1
				row.update(fixed_price(values["rate"], moves_stock=target not in ("Sales Invoice", "Purchase Invoice") or bool(cint(doc.get("update_stock")))))
			row.update(values)
	for table in {item.get("table") for item in action.get("rows") or ()}:
		for idx, row in enumerate(doc.get(table) or (), 1):
			row.idx = idx
	return doc, source_name


def _check_mapped(doc, source_name, rows):
	"""生成后同一事务回读：确实挂着来源单（明细或表头里有来源单号），改过的行存成要的值、去掉的行不在。"""
	doc.reload()
	wrong = [] if any(source_name in row.as_dict().values() for row in (doc, *doc.get_all_children())) else [
		f"新单没挂上来源单 {source_name}"]
	for item in rows or ():
		row = _source_line(doc, item.get("table"), item.get("row"))
		if item.get("delete"):
			if row is not None:
				wrong.append(f"来源行 {item.get('row')} 应去掉")
		elif row is None:
			wrong.append(f"来源行 {item.get('row')} 不见了")
		else:
			wrong += [f"来源行 {item.get('row')} 的 {key} 要 {value}，存成 {row.get(key)}"
				for key, value in (item.get("values") or {}).items() if key != "description"   # 说明文字存单时会清掉尖括号，不拿它判
				and not _same_field_value(row.meta.get_field(key), row.get(key), value)]
	if wrong:
		frappe.throw("生成回读对不上，整笔撤回、什么都没改：" + "；".join(wrong))


def _done_by_key(doctype: str, name: str, key: str) -> bool:
	"""对冲、拆批这类不建单据的动作：这张单的时间线里记着这个重放键，就是已经办过。"""
	return bool(key) and bool(frappe.db.exists("Comment", {"reference_doctype": doctype, "reference_name": name,
		"comment_type": "Comment", "content": ["like", f"%{key}%"]}))


def _attached_urls(doctype: str, name: str) -> set:
	return set(frappe.get_all("File", filters={"attached_to_doctype": doctype, "attached_to_name": name}, pluck="file_url"))


def _files_same(action) -> bool:
	attached = _attached_urls(action["doctype"], action["name"])
	return set(action.get("attach") or ()) <= attached and not set(action.get("detach") or ()) & attached


def _link_files(action):
	"""给单挂上站上已有的文件、把挂着的解绑（#4596，盘点 A.3 第 19 项）。

	挂：用 Frappe 自带 ``File.create_attachment_copy`` 按原文件地址再建一条挂接记录，原件和它原来挂的单都不动。
	解绑：只清这条挂接记录的 ``attached_to_doctype / attached_to_name``，不删记录、不删磁盘上的原件（删 File 时
	Frappe 会在没有别的记录指着时删原件，所以这里永远不删）；单据栏位里的图和官方“受保护附件”（已提交单）照原生拦。
	通用改单仍不开放 File（Core 模块），只经这一个动作改挂接。
	"""
	doctype, name = action["doctype"], action["name"]
	if not frappe.db.exists(doctype, name):
		frappe.throw(f"要挂附件的单不存在 {doctype} {name}")
	for url in action.get("detach") or ():
		for file_name in frappe.get_all("File", filters={"attached_to_doctype": doctype, "attached_to_name": name,
				"file_url": url}, pluck="name"):
			file = frappe.get_doc("File", file_name)
			if file.attached_to_field:
				frappe.throw(f"{file.file_name} 是单据栏位 {file.attached_to_field} 里的图，改那一栏，不在这里解绑")
			file.validate_protected_file()
			file.attached_to_doctype = file.attached_to_name = None
			file.flags.ignore_permissions = True  # 写账角色已在入口核过，同 _insert_attachment
			file.save()
	for url in action.get("attach") or ():
		if url in _attached_urls(doctype, name):
			continue
		source = frappe.get_all("File", filters={"file_url": url, "is_folder": 0}, pluck="name", limit=1)
		if not source:
			frappe.throw(f"站上没有这份文件 {url}，只能挂已有的文件")
		frappe.get_doc("File", source[0]).create_attachment_copy(doctype, name, ignore_permissions=True)
	if not _files_same(action):
		frappe.throw("附件回读对不上，整笔撤回、什么都没改")
	gone = [url for url in action.get("detach") or () if not frappe.db.exists("File", {"file_url": url})]
	if gone:
		frappe.throw("解绑后文件记录不见了，整笔撤回：" + "、".join(gone))


# 能拿来冲发票的单：收付款单、日记账、红字票（退货发票）。
_OFFSET_VOUCHERS = ("Payment Entry", "Journal Entry", "Sales Invoice", "Purchase Invoice")


def _outstanding(voucher_type: str, voucher_no: str, party_type: str, party: str) -> float:
	"""这张单在付款台账（Payment Ledger Entry）上还没结的数（发票为正、没挂完的收付款和红字票为负）。"""
	return flt(frappe.db.sql("""select coalesce(sum(amount_in_account_currency), 0) from `tabPayment Ledger Entry`
		where against_voucher_type = %s and against_voucher_no = %s and party_type = %s and party = %s and delinked = 0""",
		(voucher_type, voucher_no, party_type, party))[0][0], 2)


def _party_balance(party_type: str, party: str, company: str) -> float:
	return flt(frappe.db.sql("""select coalesce(sum(amount_in_account_currency), 0) from `tabPayment Ledger Entry`
		where party_type = %s and party = %s and company = %s and delinked = 0""", (party_type, party, company))[0][0], 2)


def _offset(action):
	"""往来对冲（#4596，盘点 A.3 第 13 项）：把一张收付款单、日记账或红字票按指定金额冲到一张发票上。

	用 ERPNext 自带付款对账（Payment Reconciliation）的 ``reconcile_allocations``：收付款、日记账走
	``reconcile_against_document``，红字票走 ``reconcile_dr_cr_note``（官方生成一张冲账日记账）。单例表本身不当单据开放。
	同一事务回读：发票未结少了正好这个数、冲账那张未结多了这个数、这家往来在公司里的总余额不变；对不上整笔撤回。
	"""
	voucher_type, voucher_no = action.get("voucher_type"), action.get("voucher_no")
	invoice_type, invoice_no = action.get("invoice_type"), action.get("invoice_no")
	amount = flt(action.get("amount"), 2)
	if voucher_type not in _OFFSET_VOUCHERS or invoice_type not in ("Sales Invoice", "Purchase Invoice") or amount <= 0:
		frappe.throw("对冲要写明冲账单（收付款单、日记账或红字票）、被冲的发票和正的金额")
	invoice = frappe.get_doc(invoice_type, invoice_no)
	if invoice.docstatus != 1 or cint(invoice.get("is_return")):
		frappe.throw(f"被冲的 {invoice_no} 要是已提交的正常发票")
	if frappe.db.get_value(voucher_type, voucher_no, "docstatus") != 1:
		frappe.throw(f"冲账单 {voucher_no} 要是已提交的有效单")
	if voucher_type == invoice_type and not cint(frappe.db.get_value(voucher_type, voucher_no, "is_return")):
		frappe.throw(f"{voucher_no} 不是红字票，不能拿来冲发票")
	# 锁住被冲的发票再查一次重放键：两个进程同时交同一笔对冲，后一个等前一个提交后认出已办过（#4596 审查）。
	frappe.db.get_value(invoice_type, invoice_no, "name", for_update=True)
	if _done_by_key(invoice_type, invoice_no, action.get("key")):
		return
	party_type = "Customer" if invoice_type == "Sales Invoice" else "Supplier"
	party = invoice.customer if party_type == "Customer" else invoice.supplier
	account = invoice.debit_to if party_type == "Customer" else invoice.credit_to
	if voucher_type == "Payment Entry":
		recon = _reconciliation(frappe.get_doc(voucher_type, voucher_no), account)
		if recon.party_type != party_type or recon.party != party:
			frappe.throw(f"{voucher_no} 和 {invoice_no} 不是同一家往来")
	else:
		recon = frappe.new_doc("Payment Reconciliation")
		recon.update({"company": invoice.company, "party_type": party_type, "party": party,
			"receivable_payable_account": home_account(account), "payment_name": voucher_no})
	before = (_outstanding(invoice_type, invoice_no, party_type, party),
		_outstanding(voucher_type, voucher_no, party_type, party), _party_balance(party_type, party, invoice.company))
	_reconcile_pair(recon, voucher_type, voucher_no, invoice_type, invoice_no, amount)
	after = (_outstanding(invoice_type, invoice_no, party_type, party),
		_outstanding(voucher_type, voucher_no, party_type, party), _party_balance(party_type, party, invoice.company))
	wrong = []
	if abs(before[0] - after[0] - amount) > 0.005:
		wrong.append(f"发票未结应少 {amount}，实少 {flt(before[0] - after[0], 2)}")
	if abs(after[1] - before[1] - amount) > 0.005:
		wrong.append(f"冲账单未结应多 {amount}，实多 {flt(after[1] - before[1], 2)}")
	if abs(after[2] - before[2]) > 0.005:
		wrong.append(f"往来总余额变了 {flt(after[2] - before[2], 2)}")
	if wrong:
		frappe.throw("对冲回读对不上，整笔撤回、什么都没改：" + "；".join(wrong))


def _split_batch(action):
	"""拆批次（#4596，盘点 A.3 第 22 项）：ERPNext 自带 ``split_batch``，按原批、仓库、数量生成新批次和一张官方重新包装单。

	防线同批次改名（``stock_batch_rules.guard_batch_rename``）：库存流水上还有老式纯文字批号写着原批的不拆
	（新单据走批次包，老式那几条会和拆出的数对不上）；新批号已存在不拆（官方会接着往已有批次里记）。
	同一事务回读：原批＋新批在这个仓的结存之和等于拆前、新批正好是拆出的数，这个仓这种货的数量和金额都不变。
	"""
	from erpnext.stock.doctype.batch.batch import get_batch_qty, split_batch

	batch, warehouse, new_batch = action.get("batch"), action.get("warehouse"), action.get("new_batch_id")
	qty = flt(action.get("qty"))
	item = frappe.db.get_value("Batch", batch, "item")
	if not item or not warehouse or not new_batch or qty <= 0:
		frappe.throw("拆批次要写明原批次、仓库、新批号和正的数量")
	frappe.db.get_value("Batch", batch, "name", for_update=True)
	if _done_by_key("Batch", batch, action.get("key")):
		return
	if frappe.db.exists("Batch", new_batch):
		frappe.throw(f"新批号 {new_batch} 已经有了，换一个")
	if frappe.db.exists("Stock Ledger Entry", {"batch_no": batch}):
		frappe.throw(f"批次 {batch} 还有老式库存流水直接写着批号，不能拆")
	before = flt(get_batch_qty(batch_no=batch, warehouse=warehouse))
	if qty > before + 1e-9:
		frappe.throw(f"批次 {batch} 在 {warehouse} 只有 {before}，拆不出 {qty}")
	stock = frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, ["actual_qty", "stock_value"])
	made = split_batch(batch, item, warehouse, qty, new_batch)
	kept, moved = flt(get_batch_qty(batch_no=batch, warehouse=warehouse)), flt(get_batch_qty(batch_no=made, warehouse=warehouse))
	stock_after = frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, ["actual_qty", "stock_value"])
	wrong = []
	if made != new_batch:
		wrong.append(f"新批号成了 {made}")
	if abs(moved - qty) > 1e-6 or abs(kept + moved - before) > 1e-6:
		wrong.append(f"拆前 {before}，拆后原批 {kept}、新批 {moved}")
	if abs(flt(stock_after[0]) - flt(stock[0])) > 1e-6 or abs(flt(stock_after[1]) - flt(stock[1])) > 0.01:
		wrong.append("这个仓这种货的结存数量或金额变了")
	if wrong:
		frappe.throw("拆批回读对不上，整笔撤回、什么都没改：" + "；".join(wrong))


def _lock_steps(actions):
	"""多步同一事务（#4596，盘点 A.3 第 18 项）：开头一次锁住各步要改的原单（for update）并核没被别人动过；
	之后每步按本事务里的现状办——前一步联动改了后一步的单（如作废发货单会改订单的已发数）是本请求自己改的，
	不再按规划时的修改时间拦。"""
	for action in actions:
		if action.get("expected_modified") and str(frappe.db.get_value(
				action["doctype"], action["name"], "modified", for_update=True)) != str(action["expected_modified"]):
			frappe.throw(f"第 {action.get('step')} 步的 {action['doctype']} {action['name']} 已被改过，请重新预览")


def _stored(doctype: str, name: str) -> bool:
	"""库里有一张名字一字不差（含大小写）就是它的单（库按不分大小写比，大小写纠错时原名新名会互相查到）。"""
	return frappe.db.get_value(doctype, name, "name") == name


def _renamed_already(action) -> bool:
	"""改名已办过：原名没了、新名在，而且新单时间线上有 ERPNext 改名（合并）时自己记的那句“从原名改来”。
	原名去了别处、新名本来就有的不算（不然会把原单的快照和理由挂到一张不相干的单上）。"""
	doctype, old, new = action.get("doctype"), action.get("name"), action.get("new_name")
	return bool(doctype and old and new) and not _stored(doctype, old) and _stored(doctype, new) and bool(
		frappe.db.exists("Comment", {"reference_doctype": doctype, "reference_name": new, "comment_type": "Edit",
			"content": ["like", f"%{old}%"]}))


def _stale_link_refs(doctype: str, name: str) -> list[str]:
	"""还有哪些地方指着这个名字：Frappe 改名自己用的链接栏和动态链接清单，单例按单例值看。"""
	from frappe.model.dynamic_links import get_dynamic_link_map
	from frappe.model.rename_doc import get_link_fields

	stale = []
	for field in get_link_fields(doctype):
		parent, fieldname = field["parent"], field["fieldname"]
		if field.get("issingle"):
			found = frappe.db.get_singles_dict(parent).get(fieldname) == name
		else:
			found = frappe.db.exists(parent, {fieldname: name})
		if found:
			stale.append(f"{parent}.{fieldname}")
	for df in get_dynamic_link_map().get(doctype, []):
		meta = frappe.get_meta(df.parent)
		if meta.is_virtual:
			continue
		if meta.issingle:
			values = frappe.db.get_singles_dict(df.parent)
			found = values.get(df.options) == doctype and values.get(df.fieldname) == name
		else:
			found = frappe.db.exists(df.parent, {df.options: doctype, df.fieldname: name})
		if found:
			stale.append(f"{df.parent}.{df.fieldname}")
	return stale


def guard_document_rename(doctype):
	if doctype in ("Customer", "Supplier", "Item", "UOM"):
		frappe.throw("往来单位、货品和计量单位请到主档入口办理改名或合并，货品合并还需按账本要求重算库存")


def _rename_document(action):
	"""ERPNext 自带的改名、合并（``frappe.rename_doc``），全站指向它的链接栏（含已提交单据的明细、批次包明细）一次改掉。

	为什么（#4590、#4589）：已出库开单的批号写错，原来只能撤销售单、改发货单和入库单再重开，
	负库存、已提交销售单都会拦下，还要重排应收和挂接；改名只换名字，数量、金额、凭证都不动。
	不传 force：单据自己的 ``allow_rename`` 不开就不改，重名、原单不在、写权限都由 ERPNext 自己核。
	批次的两道防线（老式流水还写着原批号、批次合并）放在批次改名钩子里，页面上原生改名也走它
	（``stock_batch_rules.guard_batch_rename``）；货品不在这里合并（合并要后台重算库存，ERPNext 自己提示要等几小时）。
	改完同一事务回读：新名在、原名没了、哪里都不再指着原名；批次另核批次包明细条数和结存没变。对不上整笔撤回。
	"""
	from frappe.model.rename_doc import rename_doc

	doctype, old, new = action.get("doctype"), action.get("name"), action.get("new_name")
	merge = bool(action.get("merge"))
	if not doctype or not old or not new or old == new:
		frappe.throw("改名要写明单据类型、原名和新名，且新名和原名不同")

	batch = doctype == "Batch"
	if batch:
		entries = frappe.db.count("Serial and Batch Entry", {"batch_no": old})
		qty = flt(frappe.db.get_value("Batch", old, "batch_qty"))
	rename_doc(doctype, old, new, merge=merge, rebuild_search=False, show_alert=False)
	wrong = []
	if not _stored(doctype, new):
		wrong.append(f"新名 {new} 不在")
	if old.lower() != new.lower():  # 只改大小写的，库里按不分大小写比，原名查得到新单，不再核原名
		if frappe.db.exists(doctype, old):
			wrong.append(f"原名 {old} 还在")
		if stale := _stale_link_refs(doctype, old):
			wrong.append("还有地方指着原名：" + "、".join(stale[:10]))
	if batch:
		if (moved := frappe.db.count("Serial and Batch Entry", {"batch_no": new})) != entries:
			wrong.append(f"批次包明细应有 {entries} 条指向新名，实为 {moved} 条")
		if abs(flt(frappe.db.get_value("Batch", new, "batch_qty")) - qty) > 1e-9:
			wrong.append("批次结存变了")
	if wrong:
		frappe.throw("改名回读对不上，整笔撤回、什么都没改：" + "；".join(wrong))


def _verify(action, created, created_docs):
	"""改完回读：同一事务里重读这张单，逐栏核对要写的值（ERPNext 保存时会自己重算的栏，写进去的不是要的值），
	已提交的单再核本单总账借贷平；对不上就抛错，整个请求回滚。只预览时一样跑，预览就能看到对不上。"""
	name = _resolve(action["name"], created, created_docs)
	doc = frappe.get_doc(action["doctype"], name)
	wrong = []

	def check(row, key, value, where=""):
		current = row.get(key)
		if not _same_field_value(row.meta.get_field(key), current, value):
			field = row.meta.get_field(key)
			label = (field.label if field else "") or key
			wrong.append(f"{where}{label}要 {value}，存成 {'' if current is None else current}")

	for key, value in (action.get("fields") or {}).items():
		check(doc, key, value)
	if (status_not := action.get("status_not")) and doc.get("status") == status_not:
		wrong.append(f"单据状态仍为 {status_not}，未退出关闭/停止态")
	for table, expected_count in (action.get("table_counts") or {}).items():
		actual_count = len(doc.get(table) or ())
		if actual_count != cint(expected_count):
			wrong.append(f"{table} 应有 {cint(expected_count)} 行，实为 {actual_count} 行")
	for item in action.get("rows") or ():
		rows = doc.get(item.get("table")) or []
		index = cint(item.get("index"))
		if not 0 <= index < len(rows):
			wrong.append(f"{item.get('table')} 第 {index + 1} 行不见了")
			continue
		for key, value in (item.get("values") or {}).items():
			check(rows[index], key, value, f"第 {index + 1} 行")
	if (expected_refs := action.get("payment_references")) is not None and doc.doctype == "Payment Entry":
		actual_by_pair = payment_balances(doc)
		wanted_by_pair = defaultdict(float)
		for row in expected_refs:
			wanted_by_pair[(row["reference_doctype"], _resolve(row["reference_name"], created))] += flt(row["allocated_amount"])
		for pair in sorted(set(actual_by_pair) | set(wanted_by_pair)):
			if abs(flt(actual_by_pair.get(pair, 0.0)) - flt(wanted_by_pair.get(pair, 0.0))) >= 0.005:
				wrong.append(
					f"核销 {pair[0]} {pair[1]} 应为 {flt(wanted_by_pair.get(pair, 0.0), 2)}，"
					f"实为 {flt(actual_by_pair.get(pair, 0.0), 2)}"
				)
	if doc.meta.is_submittable and doc.docstatus == 1:
		gap = frappe.db.sql("""select coalesce(sum(debit), 0) - coalesce(sum(credit), 0) from `tabGL Entry`
			where voucher_type = %s and voucher_no = %s and is_cancelled = 0""", (doc.doctype, doc.name))[0][0]
		if abs(flt(gap)) > 0.01:
			wrong.append(f"总账借贷差 {flt(gap, 2)}")
		source_doc = next(
			(item for item in created_docs.values() if item.doctype == doc.doctype and item.name == doc.name),
			None,
		)
		if source_doc is not None and (expected_payments := getattr(source_doc.flags, "expected_payment_allocations", None)):
			wrong.extend(_check_payment_references_restored(doc, expected_payments))
	if wrong:
		frappe.throw("改完回读对不上，整笔撤回、什么都没改：" + "；".join(wrong))


def execute(request: dict) -> dict:
	"""执行器（权限由调用方核）：一串动作一次办完；``preview`` 做完整体回滚；全部已是目标样子就零写入。"""
	with write_gate():
		return _execute(request)


def _execute(request: dict) -> dict:
	from bizhub_erp.same_one import recheck
	recheck(request)
	actions = request.get("actions") or []
	preview = bool(request.get("preview"))
	if not actions:
		frappe.throw("没有动作")

	files = _decoded_files(request.get("files") or {})
	actions, existing = _pending_actions(actions, files)
	created = {ref: name for ref, (_, name) in existing.items()}
	if not actions:
		return {"status": "already_done", "created": created, "cancelled": [], "set": []}

	created_docs = {ref: frappe.get_doc(doctype, name) for ref, (doctype, name) in existing.items() if name}
	cancelled, changed, attached, by_date = [], [], [], []
	production_docs, production_result, production_active = [], None, False
	non_production_executed = False
	deferred_stock_checks = ()
	doubts = []
	steps = any(action.get("step") for action in actions)
	if steps:
		from bizhub_erp.document_change import _shown, brief, like_booked, moved

		_lock_steps(actions)
		stood = moved() if preview else {}
	many = steps and len({action.get("step") for action in actions}) > 1
	for index, action in enumerate(actions):
		op = action.get("op")
		frappe.flags.bizhub_change_step = action.get("step") if many else None
		if steps and action.get("expected_modified"):
			action["expected_modified"] = str(frappe.db.get_value(action["doctype"], action["name"], "modified"))
		if op != "receive_payment" and op not in production_apply.PRODUCTION_OPS:
			non_production_executed = True
		if op == "office_sync":
			name, new_files, _ = sync_office_record(action, files, write=True, preview=preview)
			created[action["ref"]] = name
			attached += new_files
		elif op == "sync_communication":
			name, new_files, _ = _sync_communication(action, files, write=True, preview=preview)
			created[action["ref"]] = name
			attached += new_files
		elif op == "sync_return_case":
			name, _ = _sync_return_case(action, write=True, preview=preview)
			created[action["key"]] = name
		elif op == "submit":
			values = _resolve(dict(action["doc"], doctype=action["doctype"]), created, created_docs)
			if values.get("doctype") == "Payment Entry" and values.get("paid_amount") is None:
				refs = [row for row in (values.get("references") or []) if flt(row.get("allocated_amount")) > 0]
				total = flt(sum(flt(row["allocated_amount"]) for row in refs), 2)
				if total <= 0:
					continue
				values["references"] = refs
				values["paid_amount"] = values["received_amount"] = total
			bank_side = {"Receive": "paid_to", "Pay": "paid_from"}.get(values.get("payment_type"))
			if values.get("doctype") == "Payment Entry" and bank_side and not values.get(bank_side):
				# 没给银行侧账户（如出货现结）：按付款方式、付款主体取账户，和收付款写口同一处认法（#3924：现金曾被写死记进银行）。
				# ERPNext 服务端不按付款方式补这个账户（只在网页表单脚本里补），所以在这里补。
				from bizhub_erp.money_common import _bank_side
				values.update(_bank_side(values.get("company"), values.get("mode_of_payment"),
					receive=values.get("payment_type") == "Receive", entity=values.get("payer_entity"),
					evidence={values["bank_account"]} if bank_side == "paid_to" and values.get("bank_account") else None))
			doc = frappe.get_doc(values)
			doc.bizhub_source_key = _fresh_key(doc.doctype, doc.get("bizhub_source_key"))
			repack = action.get("repack_output_grams")
			if repack is not None:
				finished = _manual_repack_outputs(doc, repack)
			if doc.doctype == "Purchase Receipt" and action.get("copy_receipt_bundles"):
				_copy_receipt_bundles(doc)
			if doc.doctype == "Delivery Note" and doc.get("is_return") and doc.get("return_against"):
				frappe.db.get_value("Delivery Note", doc.return_against, "name", for_update=True)
				for row in doc.items:  # 退货挂回原发货那行的订单行（官方从原单开退货就带）：退了的变回没发完，补货才挂得回去（所有者 12-28）
					row.update(frappe.db.get_value("Delivery Note Item", row.dn_detail, ["against_sales_order", "so_detail"], as_dict=True) or {})
			transfers = _prepare_payment_transfers(doc)
			if doc.get("amended_from"):
				_insert_amended(doc)
			else:
				_prepare_voucher(doc)
				doc.insert()
			if repack is not None:
				loss_value = _allocate_repack_cost(doc, finished, repack)
			if preview and doc.doctype == "Stock Reconciliation" and len(doc.items) > 100:
				# Native background submission locks the document outside the DB transaction.
				doc.check_permission("submit")
			else:
				with keeping_ledger_position(doc, deferred_stock_checks):
					doc.submit()
				_finish_payment_transfers(doc, transfers)
			if deferred_stock_checks:
				_settle_stock_revision(deferred_stock_checks, doc)
				deferred_stock_checks = ()
			if repack is not None:
				_verify_repack_cost(doc, loss_value)
			ref = action.get("ref") or doc.bizhub_source_key
			created[ref] = doc.name
			created_docs[ref] = doc
			if not preview:
				attached += _attach(doc.doctype, doc.name, action.get("attachments"), files)
		elif op == "cancel":
			from bizhub_erp.document_change import cancel_document
			expected = action.get("expected_modified")
			doc = frappe.get_doc(action["doctype"], action["name"], for_update=True)
			# 草稿单据尚未提交，不能走作废并假报成功（所有者 2026-12-10 拍板，#4127）；要丢弃草稿的写明 ``draft``，走自带的“丢弃”。
			if int(doc.docstatus or 0) == 0:
				if not action.get("draft"):
					frappe.throw("草稿单据尚未提交，不能执行作废")
				if str(doc.modified) != str(expected):
					frappe.throw("单据已变化，请重新预览")
				cancel_document(doc)
			if action.get("require_active") and doc.docstatus != 1:
				frappe.throw("原单已不再有效，请重新预览")
			if doc.docstatus == 1:
				if expected and str(doc.modified) != str(expected):
					frappe.throw("单据已变化，请重新预览")
				next_action = actions[index + 1] if index + 1 < len(actions) else {}
				deferred_stock_checks = _stock_revision_checks(doc, next_action)
				cancel_document(doc, deferred_stock_checks)
			cancelled.append(doc.name)
		elif op == "set":
			stock_remarks = action["doctype"] == "Stock Entry" and set(action["values"]) == {"bizhub_correction_remarks"}
			# 传了读取时的版本就锁后比对，否则两次请求中间的改动会被直接覆盖。
			expected = action.get("expected_modified")
			doc = frappe.get_doc(action["doctype"], action["name"], for_update=bool(expected))
			if stock_remarks and doc.docstatus != 1:
				frappe.throw("库存凭证已变化，请重新预览")
			if expected:
				if doc.doctype == "Workstation" and doc.get("disabled"):
					frappe.throw("工作站已停用，请重新预览")
				if all(_same_field_value(doc.meta.get_field(key), doc.get(key), value)
						for key, value in action["values"].items()):
					continue
				if str(doc.modified) != str(expected):
					frappe.throw("工作站已变化，请重新预览" if doc.doctype == "Workstation" else "单据已变化，请重新预览")
			for key, value in action["values"].items():
				doc.set(key, value)
			doc.save()
			changed.append(doc.name)
		elif op == "ensure":
			doctype = action["doctype"]
			if doctype == "Item Price":
				# 同一价目表的创建串行，等前一笔提交后再按原生身份查一次。
				frappe.db.get_value("Price List", action["doc"]["price_list"], "name", for_update=True)
				found = frappe.db.get_value(doctype, action["name"], "name", for_update=True)
			else:
				found = frappe.db.exists(doctype, action["name"])
			if not found:
				master_apply.guard_unnumbered_ensure(action)
				frappe.get_doc(dict(action["doc"], doctype=action["doctype"])).insert()
				frappe.flags.setdefault("bizhub_made", []).append((doctype, action["name"]))
		elif op in master_apply.MASTER_OPS:
			master_apply.run(action, created, created_docs)
		elif op in production_apply.PRODUCTION_OPS:
			prod_changed, prod_out = production_apply.run(
				action, files, preview=preview, created=created, changed=changed,
				cancelled=cancelled, attached=attached, production_docs=production_docs,
			)
			if prod_changed:
				production_active = True
			if prod_out is not None:
				production_result = prod_out
		elif op in ORDER_OPS:
			_sales_order_action(action, created, execute=True)
			changed.append(_resolve(action["name"], created, created_docs))
			_free_deposits(action["doctype"], changed[-1])
		elif op == "remind":
			_remind(action, created, created_docs, execute=True)
		elif op == "sync_todos":
			_sync_todos(action, execute=True)
		elif op == "resolve_todo":
			_resolve_todo(action, execute=True)
		elif op == "attach":
			if not frappe.db.get_value(action["doctype"], action["name"], "name", for_update=not preview):  # 带锁读：另一条消息刚记好的那张，不带锁看不见
				frappe.throw("要补挂附件的单不存在 " + str(action["name"]))
			if "source_key" in action:
				if not preview and (file_name := _attach_by_source(action, files, execute=True)):
					attached.append(file_name)
			elif not preview:
				attached += _attach(action["doctype"], action["name"], action.get("attachments"), files,
					frozen_source=action.get("frozen_file_source"))
		elif op in LINK_OPS:
			_link_action(action, created, created_docs, execute=True)
			changed.append(_resolve(action["name"], created, created_docs))
		elif op == "allocate_by_date":
			by_date += _allocate_by_date(action, created, created_docs, execute=True)
		elif op == "invoice_from":
			doc = _invoice_from(action, created, created_docs)
			created[action.get("ref") or doc.bizhub_source_key] = doc.name
			created_docs[action.get("ref") or doc.bizhub_source_key] = doc
			if not preview:
				attached += _attach(doc.doctype, doc.name, action.get("attachments"), files)
		elif op == "vat_allocations":
			_vat_allocations(_resolve(action, created, created_docs), execute=True)
			changed.append(action["name"])
		elif op == "vat_face_lines":
			_vat_face_lines(_resolve(action, created, created_docs), execute=True)
			changed.append(action["name"])
		elif op == "comment":
			_comment(action, created, created_docs, execute=True)
		elif op == "confirm_separate_delivery":
			from bizhub_erp.stock_attention import submit_separate_delivery

			if submit_separate_delivery(action):
				changed.append(action["name"])
		elif op == "link_order_lines":
			if not _link_order_lines(action, execute=True):
				changed.append(action["name"])
		elif op == "revise":
			original, doc = _revise(action, cancelled=cancelled)
			cancelled.append(original.name)
			ref = action.get("ref") or "amended"
			for key, item in ((ref, doc), *((f"{ref}b{number}", bill) for number, bill in enumerate(doc.flags.bills))):
				created[key], created_docs[key] = item.name, item
		elif op == "edit":
			changed.append(_edit(action).name)
		elif op == "submit_draft":
			changed.append(_submit_draft(action).name)
		elif op == "create":
			doc = _create(action, created, created_docs)
			created[action.get("ref") or "created"] = doc.name
			created_docs[action.get("ref") or "created"] = doc
		elif op == "bill_goods":
			goods = frappe.get_doc(action["doctype"], _resolve(action["name"], created, created_docs))
			if cint(goods.is_return):   # 退货：接着照原应收应付开红字，减在原单上
				from bizhub_erp.return_credits import credit_steps

				actions[index + 1:index + 1], said = credit_steps(goods, action)
				doubts += [("以前像是减过", said)] if said else []
			else:
				doc, actions[index + 1:index + 1], said = _bill_goods(goods, action, created, created_docs)
				doubts += [("没记收款", said)] if said else []
				if doc:
					created[action["ref"]], created_docs[action["ref"]] = doc.name, doc
		elif op == "take_bill":
			from bizhub_erp.procurement_money import take_bill

			take_bill(action["name"])
			changed.append(action["name"])
		elif op == "receive_payment":   # 当场收的钱和货单同成同败（#5278：分两次提交，断在中间货记了、钱没记）。谁能收仍由收款那个写账口自己核，和单独调它一样
			from bizhub_erp.sales_money import receive_payment

			mine = {flag: frappe.flags.get(flag) for flag in ("bizhub_distinct_from", "updater_reference")}
			payload = _resolve(action["payload"], created, created_docs)
			done = receive_payment({**payload, "preview": False})  # 只预览的，最后整体回滚
			frappe.flags.update(mine)
			if done["status"] in ("ask", "choose_bank"):
				frappe.throw(done.get("fact") or "请先选收款户，货单和收款一起记")
			payment = frappe.get_doc("Payment Entry", done["name"])
			if done["status"] == "already_done":
				# 同号旧款可能冲的是另一张单。只有已经挂在本单上，才算整组重送。
				linked = _linked(payment)
				if any(flt(linked.get(("Sales Invoice", row["sales_invoice"])), 2) != flt(row["amount"], 2) for row in payload.get("allocations") or ()):
					frappe.throw("这笔款已记过，挂接与本次销售单不同，请核对原收款")
			else:
				non_production_executed = True
			created[action["ref"]], created_docs[action["ref"]] = done["name"], payment
		elif op == "rename":
			_rename_document(action)
			changed.append(action["new_name"])
		elif op == "files":
			_link_files(action)
			changed.append(action["name"])
		elif op == "offset":
			_offset(action)
			changed += [action["voucher_no"], action["invoice_no"]]
		elif op == "split_batch":
			_split_batch(action)
			created[action.get("ref") or "split"] = action["new_batch_id"]
		elif op == "verify":
			_verify(action, created, created_docs)

	if request.get("tax_invoice"):
		from bizhub_erp.tax_list import allocate_invoice
		allocate_invoice(request["tax_invoice"][-1], created_docs)
	status = (
		"already_done"
		if not non_production_executed and not production_active
		else ("preview" if preview else "applied")
	)
	result = {"status": status, "created": created, "cancelled": cancelled,
		"set": changed, "attached": attached,
		**({"auto_allocated": by_date} if by_date else {}),
		**({"production_result": production_result} if production_result is not None else {}),
		**({"production_documents": production_docs} if production_docs else {})}
	if preview:
		# 只预览：全做一遍算出结果，然后整体回滚，库里什么都不留
		result["totals"] = {ref: [doc.grand_total, *(row.amount for row in doc.get("items") or ())] for ref, doc in created_docs.items() if doc.get("grand_total") is not None}  # 核票面合计用账本算的（#5273）
		if steps:
			result["moved"] = moved(stood)
			result["made"] = {action["ref"]: brief(created_docs[action["ref"]]) for action in actions if action.get("step") and action["op"] in ("create", "bill_goods", "receive_payment") and action["ref"] in created_docs}
			result["alike"] = [row for action in actions if action.get("step") and action["op"] == "create" for row in like_booked(created_docs[action["ref"]])]
			result["alike"] += [_shown(label, None, said) for label, said in doubts]
		frappe.db.rollback()
	return result


def _prepare_voucher(doc):
	if doc.doctype == "Payment Entry" and doc.payment_type in ("Receive", "Pay"):
		# 这里按等额记本币，银行侧是外币也会凭空产生汇兑损益。
		for account in (doc.paid_from, doc.paid_to):
			if account:
				home_account(account)
		side = doc.paid_to if doc.payment_type == "Receive" else doc.paid_from
		if side:
			# 原生银行档案一户一科目。按实际科目反查，不能让公司默认户盖过回单，也不能把它带到现金单。
			doc.bank_account = frappe.db.get_value("Bank Account",
				{"company": doc.company, "account": side, "is_company_account": 1, "disabled": 0}, "name")
			doc.bank = doc.bank_account_no = None
			doc.set_bank_account_data()
	if doc.doctype == "Sales Invoice" and cint(doc.get("is_return")) and not cint(doc.get("update_stock")):
		# A physical return delivery has its own billing progress.
		deliveries = {row.delivery_note for row in doc.items if row.get("delivery_note")}
		if not deliveries or not frappe.db.exists("Delivery Note", {"name": ["in", sorted(deliveries)], "is_return": 1}):
			doc.update_billed_amount_in_delivery_note = 0
			for row in doc.items:
				if row.get("dn_detail") and not row.get("sales_invoice_item"):
					matches = frappe.get_all("Sales Invoice Item", filters={"parent": doc.return_against,
						"dn_detail": row.dn_detail}, pluck="name", limit=2) if doc.return_against else []
					if len(matches) != 1:
						frappe.throw("请在原销售单中选定商业扣重对应的销售行")
					row.sales_invoice_item = matches[0]
				row.delivery_note = row.dn_detail = None


def _prepare_payment_transfers(doc):
	from bizhub_erp.document_change import payment_transfers
	return payment_transfers(doc)


def _finish_payment_transfers(doc, transfers):
	if transfers:
		_link_action({**transfers, "name": doc.name}, {}, execute=True)
		balances = payment_balances(doc.reload())
		for row in transfers["allocations"]:
			if flt(balances.get((row["reference_doctype"], row["reference_name"])), 2) != row["allocated_amount"]:
				frappe.throw("修订后发票核销金额与原挂接不符")


def _submit_revision(doc):
	if doc.doctype in ("Sales Invoice", "Purchase Invoice"):   # 原来抵的随后原样挂回，照抄会抢同一笔预付、留给下一批的定金
		doc.update({"advances": [], "allocate_advances_automatically": 0})
		# 新单自带重算每期应付和未付，重挂收付款时再累加实付。沿用原分期和到期日，不带上次的实付和折扣（#4752）。
		for term in doc.payment_schedule:
			term.paid_amount = term.base_paid_amount = term.discounted_amount = 0
	transfers = _prepare_payment_transfers(doc)
	_insert_amended(doc)
	doc.submit()
	_finish_payment_transfers(doc, transfers)
	if doc.doctype not in ("Sales Invoice", "Purchase Invoice"):
		return
	_move_invoice_allocations(doc.doctype, doc.amended_from, doc)


def _invoice_allocations(doctype, name):
	return frappe.db.get_values("VAT Invoice Allocation", {"parenttype": "VAT Invoice",
		"parentfield": "allocations", "docstatus": 1, "reference_doctype": doctype,
		"reference_name": name}, ["parent", "allocated_amount"], for_update=True)


def _check_invoice_capacity(doc, transferring=()):
	amounts = (*transferring, *_invoice_allocations(doc.doctype, doc.name))
	if flt(abs(sum(flt(value) for _, value in amounts)), 2) > flt(abs(doc.grand_total), 2):
		frappe.throw("增值税发票匹配金额超过新单金额，请先在对应税票调整分配")


def _move_invoice_allocations(doctype, old_name, target):
	from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import invoice_replacement

	rows = _invoice_allocations(doctype, old_name)
	if not rows:
		return
	if not target or target.doctype != doctype or target.docstatus != 1 or target.get("bizhub_no_vat_invoice"):
		frappe.throw(f"{old_name} 已有增值税发票匹配记录，请先在对应税票调整分配后再办理拆单更正")
	# 开了票又降价：挂接跟着降到新金额，从最后开的那张减起，多出来的留在票上等红字票。为什么：原来整张退回、叫人先去改税票的
	# 分配，记账员够不着那张税票，开了票再降价就走不通（#5043）。拆单换单的照旧拦，那是该挂到别的单上。
	over = max(flt(sum(flt(value) for _, value in rows) - target.grand_total, 2), 0) if (
		doctype == "Sales Invoice" and target.amended_from == old_name and target.grand_total >= 0) else 0
	if not over:
		_check_invoice_capacity(target, rows)
	for name in sorted({parent for parent, _ in rows}, reverse=True):
		vat, had = frappe.get_doc("VAT Invoice", name, for_update=True), over
		for row in vat.allocations[:]:
			if row.reference_doctype == doctype and row.reference_name == old_name:
				row.reference_name = target.name
				if less := min(over, max(row.allocated_amount, 0)):
					over, row.allocated_amount = flt(over - less, 2), flt(row.allocated_amount - less, 2)
					if not row.allocated_amount:
						vat.remove(row)
		vat.flags.update(price_cut=over < had, updater_reference={"doctype": doctype, "docname": target.name})
		token = invoice_replacement.set((doctype, old_name, target.name))
		try:
			vat.save()
		finally:
			invoice_replacement.reset(token)


# 库存单修订后跟着改指新单的链接栏：加工任务的领料凭证、出片单的用料来源（#4698）。不接的话工序和出片会留在作废单上，
# 已提交的出片单还会让 Frappe 直接拒绝作废领料单。其余指向库存单的链接（在途、委外、拆解、日记账）照旧由 Frappe 拦。
REVISION_LINKS = (("Processing Task", "pickup_stock_entry"), ("Stock Entry", "bizhub_input_stock_entry"))


def _point_revision_links(checks, target):
	# 同 Frappe 改名（rename_doc.update_link_field_values）：只换链接值，不动对方的修改时间。
	for (doctype, field), names in checks.links.items():
		frappe.db.set_value(doctype, {"name": ["in", names]}, field, target, update_modified=False)


def _tracking_keys(rows):
	from erpnext.stock.utils import get_serial_nos_data

	keys = set()
	for row in rows:
		route = row.get("item_code"), row.get("s_warehouse") or "", row.get("t_warehouse") or ""
		if bundle := row.get("serial_and_batch_bundle"):
			entries = frappe.get_all("Serial and Batch Entry", filters={"parent": bundle}, fields=["batch_no", "serial_no"])
			if not entries:
				return None
			keys.update((*route, entry.batch_no or "", entry.serial_no or "") for entry in entries)
		else:
			keys.update((*route, row.get("batch_no") or "", serial)
				for serial in get_serial_nos_data(row.get("serial_no")) or [""])
	return keys


def _stock_revision_checks(original, action):
	"""Defer only the receiving legs of one in-place stock amendment that keeps every item, batch and warehouse.

	批次货也延后（#4698）：一张入库或领料单记着好几块晶体，同单别的批次已被后面的单用掉，整单作废的瞬间必为负。
	只放行改数量；换批号、加减批次、带序列号的照旧由 ERPNext 当场拦。
	到货单同理（#4823）：到货记多了、货已经卖掉一部分，改好后的数够用就不该拦在作废那一下。
	到货单补几行也放行（#5267）：原来的行一样不少、只多出几行，货用掉一部分也补得进；不然老板点了头也补不进去。"""
	arrival = original.doctype == "Purchase Receipt" and not original.is_return
	if (not arrival and (original.doctype != "Stock Entry" or original.purpose not in ("Material Receipt", "Material Transfer", "Repack"))
			or action.get("op") != "submit" or action.get("doctype") != original.doctype):
		return ()
	replacement = action["doc"]
	if (replacement.get("amended_from") != original.name or not replacement.get("set_posting_time")
			or not replacement.get("posting_date") or not replacement.get("posting_time")
			or replacement.get("company") != original.company
			or replacement.get("stock_entry_type") != original.get("stock_entry_type")
			or (replacement.get("purpose") or original.get("purpose")) != original.get("purpose")):
		return ()

	from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
	from erpnext.stock.stock_ledger import is_negative_stock_allowed
	from erpnext.stock.utils import get_combine_datetime

	posting = get_combine_datetime(original.posting_date, original.posting_time)
	if posting != get_combine_datetime(replacement.get("posting_date"), replacement.get("posting_time")):
		return ()

	before = original.items
	after = replacement.get("items") or ()
	if arrival:
		if any(flt(row.get("rejected_qty")) or row.get("from_warehouse") for row in (*before, *after)):
			return ()
		before, after = ([frappe._dict(row if isinstance(row, dict) else row.as_dict(), t_warehouse=row.get("warehouse"),
			transfer_qty=row.get("stock_qty")) for row in rows] for rows in (before, after))
	if any(not (row.get("item_code") and (row.get("s_warehouse") or row.get("t_warehouse")))
			for row in (*before, *after)) or any(
			not (0 < flt(row.get("qty")) and 0 < flt(row.get("conversion_factor") or 1)) for row in after):
		return ()
	if original.get("purpose") == "Repack":
		if (any(row.get("s_warehouse") and row.get("t_warehouse") for row in (*before, *after))
				or any(not 0 < flt(row.get("transfer_qty")) for row in before)):
			return ()
		before_inputs = _tracking_keys(row for row in before if row.get("s_warehouse"))
		if before_inputs is None or before_inputs != _tracking_keys(row for row in after if row.get("s_warehouse")):
			return ()
		before = [row for row in before if row.get("t_warehouse")]
		after = [row for row in after if row.get("t_warehouse")]

	before_keys, after_keys = _tracking_keys(before), _tracking_keys(after)
	if not before_keys or not after_keys or not (before_keys <= after_keys if arrival else before_keys == after_keys) or any(not target for _, _, target, *_ in before_keys):
		return ()
	if any(dimension.validate_negative_stock for dimension in get_inventory_dimensions()):
		return ()
	for item in {item for item, *_ in before_keys}:
		if frappe.get_cached_value("Item", item, "has_serial_no") != 0 or is_negative_stock_allowed(item_code=item):
			return ()
	receipts = defaultdict(float)
	for row in before:
		receipts[row.get("item_code"), row.get("t_warehouse")] += flt(row.get("transfer_qty"))
	positions = defaultdict(list)
	for entry in frappe.get_all("Stock Ledger Entry", filters={"voucher_type": original.doctype, "voucher_no": original.name,
			"is_cancelled": 0}, fields=["item_code", "warehouse", "actual_qty", "creation"], order_by="creation asc"):
		positions[entry.item_code, entry.warehouse, entry.actual_qty > 0].append(entry.creation)
	links = {(doctype, field): names for doctype, field in REVISION_LINKS
		if (names := frappe.get_all(doctype, filters={field: original.name, "docstatus": ["<", 2]}, pluck="name"))}
	return frappe._dict(
		receipts=[frappe._dict(item_code=item, warehouse=target, voucher_type=original.doctype,
			voucher_no=original.name, posting_datetime=posting, actual_qty=-qty, is_cancelled=1)
			for (item, target), qty in receipts.items()],
		bundles=frappe.get_all("Serial and Batch Bundle", filters={"voucher_type": original.doctype,
			"voucher_no": original.name, "type_of_transaction": "Inward", "docstatus": 1}, pluck="name"),
		positions=positions, links=links)


def _settle_stock_revision(checks, new_doc):
	# Submitting the replacement checks its outgoing legs. ERPNext does not scan
	# later balances for an incoming leg, so replay the cancelled receipt checks now.
	# A real shortage raises here and rolls back the whole request.
	from erpnext.stock.stock_ledger import validate_negative_qty_in_future_sle

	for args in checks.receipts:
		args.reserved_stock = frappe.db.get_value("Bin", {"item_code": args.item_code, "warehouse": args.warehouse},
			"reserved_stock")
		validate_negative_qty_in_future_sle(args)
	for bundle in checks.bundles:
		frappe.get_doc("Serial and Batch Bundle", bundle).validate_serial_and_batch_inventory()
	_point_revision_links(checks, new_doc.name)


def _frozen_source_key(key) -> bool:
	# 历史整库导入只写本次搬迁计划里的单据：opening: 开头的，或搬迁命令登记进本次计划的其他来源键。
	key = str(key or "")
	planned = getattr(getattr(frappe, "flags", None), "bizhub_frozen_planned_keys", None) or ()
	return key.startswith("opening:") or key in planned


def validate_stock_entry_opening(doc, method=None):
	"""耗材库存单提交前核对：耗材要已开账，登记时间要晚于开账起点。

	Consumables vouchers post after the site's stock opening (the native stock ledger start).
	"""
	if _is_frozen_migration(doc):
		# The incoming vouchers are themselves the history preceding the cutover.
		return
	profile = frappe.conf.get("bizhub_profile_pack") or {}
	config = profile.get("consumables") or {}
	if doc.stock_entry_type not in config.get("stockEntryTypes", ()):
		return
	# 账本按期初开账：起点是站点库存设置里的“原生库存账起点”（整库搬迁按它写了期初），不再另认一张起算盘点单。
	opening = master_apply.native_history_from()
	if not opening:
		frappe.throw("耗材尚未开账，本次登记不进新账。", BusinessRuleRejected)
	if get_datetime(f"{getdate(doc.posting_date)} {get_time(doc.posting_time)}") <= get_datetime(opening):
		frappe.throw("登记时间早于或等于耗材起算时刻，本次登记不进新账。", BusinessRuleRejected)


def _is_frozen_migration(doc=None):
	flags = getattr(frappe, "flags", None)
	if not (getattr(flags, "in_import", False) and getattr(flags, "bizhub_frozen_migration", False)):
		return False
	return doc is None or _frozen_source_key(getattr(doc, "bizhub_source_key", ""))


def _require_frozen_migration():
	# Never accepts an import flag or a draft insert from the HTTP payload.
	if not _is_frozen_migration():
		frappe.throw("历史整库导入只允许本机测试站的搬迁命令", frappe.PermissionError)


def _manual_repack_outputs(doc, grams):
	finished = [row for row in doc.items if row.t_warehouse and not row.s_warehouse and row.is_finished_item]
	if (doc.doctype != "Stock Entry" or doc.stock_entry_type != "Repack"
			or not finished or len(finished) != len(grams)
			or any(not isfinite(flt(weight)) or flt(weight) <= 0 for weight in grams)):
		frappe.throw("按重重装每个成品都需要可用的重量")
	for row in finished:
		# ERPNext validates the manual flag on insert. Rates come from the native draft's
		# outgoing amounts below, before any stock or accounting entries are posted.
		row.set_basic_rate_manually = 1
		row.basic_rate = 0
	return finished


def _allocate_repack_cost(doc, finished, grams):
	"""Spread the native outgoing cost across all grams, including the process loss."""
	weights = [Decimal(str(weight)) for weight in grams]
	loss = Decimal(str(doc.process_loss_qty or 0))
	output_weight = sum(weights)
	places = finished[0].precision("basic_amount")
	outgoing = Decimal(str(flt(doc.total_outgoing_value, places)))
	loss_value = Decimal(str(flt(outgoing * loss / (output_weight + loss), places)))
	output_value = outgoing - loss_value
	weight_so_far = assigned = Decimal(0)
	for row, weight in zip(finished, weights, strict=True):
		weight_so_far += weight
		# Round cumulative shares so the sum of native row amounts stays exact.
		through_row = Decimal(str(flt(output_value * weight_so_far / output_weight, places)))
		row.basic_rate = float((through_row - assigned) / Decimal(str(row.transfer_qty)))
		assigned = through_row
	return loss_value


def _verify_repack_cost(doc, loss_value):
	doc.reload()
	places = doc.precision("value_difference")
	if flt(-doc.value_difference, places) != flt(loss_value, places):
		frappe.throw("按重重装入账价值与工艺损耗金额不一致，请核对投入批次的估价")


def _lock_todo_keys():
	# There is no task row to lock on the first write.
	frappe.db.get_value("DocType", "ToDo", "name", for_update=True)


def _sync_todos(action: dict, *, execute: bool = False) -> bool:
	"""Project one open native task per business key, retaining closed history."""
	from bizhub_erp.api import active_role_recipients
	from bizhub_erp.attention_board import owner_users

	scope, roles, items = action.get("scope"), action.get("roles", action.get("role")), action.get("items")
	if isinstance(roles, str):
		roles = [roles]
	if not isinstance(scope, str) or not scope.strip() or ":" in scope:
		frappe.throw("待办范围不能为空或包含冒号")
	if not isinstance(roles, list) or any(not isinstance(role, str) or not role.strip() for role in roles) or not isinstance(items, list):
		frappe.throw("同步待办必须明确填写角色和待办列表")
	prefix = f"{scope}:"
	key_prefix = action.get("key_prefix", prefix)
	if not isinstance(key_prefix, str) or not key_prefix.startswith(prefix) or not key_prefix.endswith(":"):
		frappe.throw("待办编号前缀须属于本次范围且以冒号结尾")
	priority = action.get("priority", "Medium")
	if priority not in ("Low", "Medium", "High"):
		frappe.throw("待办优先级须为低、中或高")
	keys = action.get("keys")
	if keys is not None and (not isinstance(keys, list) or not keys or any(
			not isinstance(key, str) or not key.startswith(key_prefix) or key == key_prefix for key in keys)):
		frappe.throw("定向同步须填写本次范围内的待办编号")
	alert_keys = action.get("alert_keys", [])
	if not isinstance(alert_keys, list) or any(not isinstance(key, str) or key not in (keys or []) for key in alert_keys):
		frappe.throw("提醒编号须在本次定向同步范围内")
	reopen_closed = action.get("reopen_closed", True)
	if not isinstance(reopen_closed, bool):
		frappe.throw("是否重开已关闭待办须为是或否")
	entries = {}
	for item in items:
		if not isinstance(item, dict):
			frappe.throw("待办条目须包含编号和说明")
		key, description = item.get("key"), item.get("description")
		if not isinstance(key, str) or not key.startswith(key_prefix) or key == key_prefix or key in entries:
			frappe.throw("待办编号必须带本次范围前缀，且不能重复")
		if not isinstance(description, str) or not description.strip():
			frappe.throw("待办必须填写说明")
		reference_type, reference_name = item.get("reference_doctype") or None, item.get("reference_name") or None
		if bool(reference_type) != bool(reference_name):
			frappe.throw("待办关联单据须同时填写类型和单号")
		status = item.get("status", "Open")
		if status not in ("Open", "Closed"):
			frappe.throw("同步待办状态须为打开或关闭")
		description = sanitize_html(description, linkify=True)
		item_priority = item.get("priority", priority)
		if item_priority not in ("Low", "Medium", "High"):
			frappe.throw("待办优先级须为低、中或高")
		entries[key] = {"description": description, "reference_type": reference_type,
			"reference_name": reference_name, "priority": item_priority, "status": status}
		if item.get("date"):
			entries[key]["date"] = getdate(item["date"])
	if keys is not None and entries.keys() - set(keys):
		frappe.throw("待办条目超出本次定向同步范围")
	# 保留原有单据范围限制，空角色、空列表不能被当成整批结案。
	if not roles and (not keys or len(keys) != 1 or len(entries) != 1 or not entries[keys[0]]["reference_type"]):
		frappe.throw("无角色的结案须指定一个编号和关联单据")
	_lock_todo_keys()
	# 空角色不能产生无人接手的新待办，单纯结案不依赖角色仍有成员。
	recipients = active_role_recipients(roles, required=any(v["status"] == "Open" for v in entries.values()))
	pattern = key_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
	fields = ["name", "bizhub_todo_key", "allocated_to", "assigned_by", "description", "reference_type", "reference_name", "priority", "status", "modified",
		"creation", "bizhub_attention_since", "bizhub_watch_reason", "date"]
	key_filter = ["in", keys] if keys is not None else ["like", pattern]
	rows = frappe.db.get_values("ToDo", {"bizhub_todo_key": key_filter, "status": "Open"},
		fields, as_dict=True, for_update=True, order_by="creation asc, name asc")
	# 只认检查方明确互斥的规则。编号第三段含轮次、行号等完整对象；同单不同事不能互相顶替。
	# 仍按旧编号找经办人和打开时间，保存原文档时才换号，评论、到期日和人工指派都留在原处。
	families = {code: group for group in action.get("same_issue", ()) for code in group}
	open_refs = defaultdict(set)
	if families:
		for row in rows:
			open_refs[row.bizhub_todo_key].add((row.reference_type or None, row.reference_name or None))
	for key, values in list(entries.items()) if families else ():
		_, code, subject = (key.split(":", 2) + ["", ""])[:3]
		if not subject or code not in families or key in open_refs or values["status"] != "Open":
			continue
		previous = {todo_key(scope, other, subject) for other in families[code]} & open_refs.keys()
		if len(previous) != 1:
			continue
		old = previous.pop()
		if old in entries or open_refs[old] != {(values["reference_type"], values["reference_name"])}:
			continue
		entries[old] = {**entries.pop(key), "bizhub_todo_key": key}
	open_events = {}
	watch_reasons = {}
	assigned = {}
	preferred = action.get("preferred_recipient")
	for row in rows:
		key = row.bizhub_todo_key
		if not row.allocated_to:
			# 历史空归属留给管理员核查，不能自动转派、关闭或另建一份。
			if key in entries:
				frappe.throw("该编号已有未分派的历史待办，请先人工核查")
			continue
		user = row.allocated_to
		# Prefer the owner's existing copy, then the first eligible one, then the oldest.
		if (key not in assigned or (user == preferred and preferred)
				or (assigned[key] not in recipients and user in recipients)):
			assigned[key] = user
		event = row.get("bizhub_attention_since") or row.get("creation")
		if event and (key not in open_events or event < open_events[key]):
			open_events[key] = event
		if row.get("bizhub_watch_reason"):
			watch_reasons[key] = row.bizhub_watch_reason
	default_recipient = preferred if preferred in recipients else next(iter(recipients), None)
	desired = {(key, assigned.get(key, default_recipient)): values for key, values in entries.items()}
	event_time = now_datetime() if execute else None
	changed = False
	for row in rows:
		if not row.allocated_to or not row.bizhub_todo_key.startswith(key_prefix) or (keys is not None and row.bizhub_todo_key not in keys):
			continue
		values = desired.pop((row.bizhub_todo_key, row.allocated_to or None), None)
		if values is None:
			values = {"status": "Closed"}
		else:
			values = {**values, "bizhub_attention_since": open_events.get(row.bizhub_todo_key),
				"bizhub_watch_reason": watch_reasons.get(row.bizhub_todo_key)}
			continuing = row.bizhub_todo_key.split(":", 2)[1] in families
			if continuing and row.date:
				values.pop("date", None)
			# 值班台问人和收到答复都沿用这一张，换收件人时不再重建一份。老板亲手派给财务、派给值班台的，别的巡检不抢回来：
			# 在谁手上只看派给谁，抢回来就等于他没派过（#5098）。
			if row.allocated_to not in recipients and values["status"] == "Open" and (
					not continuing or not frappe.db.get_value("User", row.allocated_to, "enabled")) and (
					scope == "duty" or row.assigned_by not in owner_users()):
				values["allocated_to"] = default_recipient
		if all((row.get(field) or None) == value for field, value in values.items()):
			continue
		changed = True
		if execute:
			doc = frappe.get_doc("ToDo", row.name, for_update=True)
			doc.update(values)
			doc.flags.bizhub_close_reason = ("这件事另有一份开着，这份收掉" if row.bizhub_todo_key in entries
				else "程序复核过，提醒的条件已经不成立")
			doc.save(ignore_permissions=True)
			if doc.bizhub_todo_key != row.bizhub_todo_key:
				from bizhub_erp.native_attention import todo_kind, write_todo_kind

				# 由等材料升级为需要核实的异常，旧说明留给值班台复核，不能让它继续静默等待。
				# 通用站可能没有企业分类表，巡检自己登记的默认关注也要认。
				watch_codes = action.get("watch_codes")
				if watch_codes is None:
					escalated = todo_kind(row.bizhub_todo_key) == "关注" and todo_kind(doc.bizhub_todo_key) != "关注"
				else:
					escalated = row.bizhub_todo_key.split(":", 2)[1] in watch_codes and doc.bizhub_todo_key.split(":", 2)[1] not in watch_codes
				if escalated:
					write_todo_kind(doc, todo_kind(doc.bizhub_todo_key))
			if (row.reference_type or None, row.reference_name or None) != (
					doc.reference_type or None, doc.reference_name or None):
				doc.get_doc_before_save().update_in_reference()
	closed_descriptions = {key: values["description"] for key, values in desired.items() if values["status"] == "Closed"}
	if closed_descriptions:
		history = frappe.db.get_values("ToDo", {"bizhub_todo_key": ["in", sorted({key for key, _ in closed_descriptions})],
			"status": ["!=", "Open"]}, fields, as_dict=True, for_update=True)
		for row in history:
			key = (row.bizhub_todo_key, row.allocated_to or default_recipient)
			desired.pop(key, None)
			description = closed_descriptions.get(key)
			if row.allocated_to and description is not None and row.description != description:
				changed = True
				if execute:
					doc = frappe.get_doc("ToDo", row.name, for_update=True)
					doc.description = description
					doc.save(ignore_permissions=True)
	if (keys is not None or not reopen_closed) and desired:
		reopen_after = action.get("reopen_after", {})
		closed = frappe.db.get_values("ToDo", {
			"bizhub_todo_key": ["in", sorted({key for key, _ in desired})], "status": ["!=", "Open"],
		}, fields, as_dict=True, for_update=True, order_by="modified desc, name desc")
		latest_closure = {}
		for row in closed:
			latest_closure.setdefault(row.bizhub_todo_key, row.get("modified"))

		def may_open(key):
			if reopen_closed or key not in latest_closure:
				return True
			event_date, closed_at = reopen_after.get(key), latest_closure[key]
			if not event_date or not closed_at:
				return False
			event_text = str(event_date).strip()
			# #4170：完整时间戳（如收付款单 modified）按微秒比对，避免同日撤回对账后漏重开；
			# 10 位纯日期（posting_date）仍严格按 > 比对，确保同日人工关闭的普通关注不误重开。
			if len(event_text) > 10:
				event_dt, closed_dt = get_datetime(event_text), get_datetime(closed_at)
				if (event_dt.tzinfo is None) != (closed_dt.tzinfo is None):
					event_dt, closed_dt = event_dt.replace(tzinfo=None), closed_dt.replace(tzinfo=None)
				return bool(event_dt > closed_dt)
			return bool(date.fromisoformat(event_text) > getdate(str(closed_at)[:10]))

		for row in closed:
			key = (row.bizhub_todo_key, row.allocated_to or default_recipient)
			values = desired.get(key)
			if not values or values["status"] != "Open":
				continue
			desired.pop(key)
			if not may_open(row.bizhub_todo_key):
				continue
			if not row.allocated_to:
				frappe.throw("该编号已有未分派的历史待办，请先人工核查")
			changed = True
			if execute:
				doc = frappe.get_doc("ToDo", row.name, for_update=True)
				doc.update(values)
				doc.bizhub_attention_since = open_events.get(row.bizhub_todo_key, event_time)
				if row.bizhub_todo_key.split(":", 2)[1] in families and "date" not in values:
					doc.date = getdate(nowdate())  # 新一轮不能沿用上次的等待日
				doc.assigned_by = doc.assigned_by_full_name = None   # 又来一回是新的一轮：上回老板收回自己办的不算到这回，仍由值班台先看（#5221）
				doc.bizhub_watch_reason = watch_reasons.get(row.bizhub_todo_key)
				doc.save(ignore_permissions=True)
				if row.bizhub_todo_key in alert_keys and row.allocated_to and row.bizhub_todo_key not in watch_reasons:
					_alert_for_todo(row.allocated_to, values)
		# A recipient change must not create another open copy of a closed event.
		desired = {key: values for key, values in desired.items() if values["status"] != "Open" or may_open(key[0])}
	if any(not user for _, user in desired):
		frappe.throw("新增待办必须有启用的经办人")
	if execute:
		for (key, user), values in desired.items():
			frappe.get_doc(dict(values, doctype="ToDo", bizhub_todo_key=key, allocated_to=user,
				bizhub_attention_since=open_events.get(key, event_time),
				bizhub_watch_reason=watch_reasons.get(key))).insert(ignore_permissions=True)
			if key in alert_keys and user and key not in watch_reasons and values["status"] == "Open":
				_alert_for_todo(user, values)
	return not changed and not desired


_RETURN_CASE_KEY = re.compile(r"sales-return-case:[1-9][0-9]*")
_RETURN_FIELDS = {"bizhub_return_" + key for key in (
	"case_no", "customer_name", "po_number", "shipment_num", "waybill_no", "lifecycle_status",
	"physical_return_mode", "inventory_status", "financial_status", "claimed_weight_g",
	"actual_received_weight_g", "original_shipped_weight_g", "items",
)}
_RETURN_ITEM_FIELDS = {
	"item_index", "crystal_id", "item_name", "spec", "original_delivery", "original_delivery_item",
	"original_line_key", "original_weight_g", "claimed_weight_g", "actual_weight_g", "source_key",
}


def _sync_return_case(action, *, write=False, preview=False):
	"""Save one numbered case and its timeline entry in the same transaction."""
	from bizhub_erp.master_apply import native_history_from

	if not native_history_from():
		frappe.throw("退货待办写入口仅用于全量历史站")
	key, values = action["key"], action["doc"]
	receipt = action.get("receipt") or ""
	note = action.get("note") or ""
	if (not _RETURN_CASE_KEY.fullmatch(key) or not values.keys() <= _RETURN_FIELDS | {"bizhub_source_key"}
			or not re.fullmatch(r"[a-f0-9]{64}", receipt) or not note
			or not values.get("bizhub_return_case_no")):
		frappe.throw("退货待办编号、退货栏或处理记录不完整")
	_lock_todo_keys()
	names = frappe.db.get_values("ToDo", {"bizhub_todo_key": key}, "name", for_update=True)
	if len(names) > 1:
		frappe.throw("退货待办编号重复，请先核对")
	name = names[0][0] if names else None
	if name and frappe.db.exists("Comment", {
		"reference_doctype": "ToDo", "reference_name": name, "comment_type": "Comment",
		"content": ["like", f"%BizHubReturnReceipt:{receipt}%"],
	}):
		return name, True
	doc = frappe.get_doc("ToDo", name, for_update=True) if name else frappe.new_doc("ToDo")
	expected = action.get("expected_modified")
	if bool(name) != bool(expected) or (name and get_datetime(expected) != get_datetime(doc.modified)):
		frappe.throw("退货案已变化，请重新预览")
	for related_key, version in (action.get("related_versions") or {}).items():
		if related_key == key or not _RETURN_CASE_KEY.fullmatch(related_key) or not version:
			frappe.throw("重复退货案须关联另一张退货待办")
		related = frappe.db.get_values("ToDo", {"bizhub_todo_key": related_key}, "modified", for_update=True)
		if len(related) != 1 or get_datetime(related[0][0]) != get_datetime(version):
			frappe.throw("关联退货案已变化，请重新预览")
	if values.get("bizhub_return_lifecycle_status") not in (
		"reported", "accepted", "in_transit", "received_pending_weigh", "weighed", "closed",
	):
		frappe.throw("退货案状态无效")
	source_markers = action.get("source_markers") or []
	for marker in source_markers:
		if not re.fullmatch(r"[a-f0-9]{64}", marker):
			frappe.throw("退货来源标记无效")
		if frappe.db.exists("Comment", {
			"reference_doctype": "ToDo", "reference_name": ["!=", name or ""],
			"comment_type": "Comment", "content": ["like", f"%BizHubReturnSource:{marker}%"],
		}):
			frappe.throw("这条来源已经挂到另一张退货待办")
	rows = values.get("bizhub_return_items") or []
	indexes = set()
	for row in rows:
		if not row.keys() <= _RETURN_ITEM_FIELDS or row["item_index"] in indexes:
			frappe.throw("退货明细序号或字段无效")
		indexes.add(row["item_index"])
		delivery, line = row.get("original_delivery"), row.get("original_delivery_item")
		origin = {"name": line, "parent": delivery, "parenttype": "Delivery Note"}
		if row.get("original_line_key"):
			origin["bizhub_line_key"] = row["original_line_key"]
		if bool(delivery) != bool(line) or (delivery and not frappe.db.exists("Delivery Note Item", origin)):
			frappe.throw("退货明细的原发货行不属于登记的发货单")
	if not name or values["bizhub_return_lifecycle_status"] != "closed":
		from bizhub_erp.api import active_role_recipients

		if name and not doc.allocated_to:
			frappe.throw("历史未分派退货案须先人工核查")
		if not name or doc.status != "Open":
			# 和销售退货待办共用销售经理角色，重开优先保留原经办人。
			recipients = active_role_recipients(["Sales Manager"])
			if not name or doc.allocated_to not in recipients:
				doc.allocated_to = recipients[0]
	if not write or preview:
		return name, False
	from .native_attention import write_todo_kind
	from .return_claims import follow_up, settle_case, task_links

	case = frappe._dict({k.removeprefix("bizhub_return_"): v for k, v in values.items()})
	current = [frappe._dict(row) for row in rows]
	doc.bizhub_todo_key = key
	doc.bizhub_source_key = values.get("bizhub_source_key")
	doc.status = "Closed" if case.lifecycle_status == "closed" else "Open"
	def grams(value):
		return f"{value} 克" if value not in (None, "") else "未记"

	quantities = action.get("quantities") or {}
	counted = [quantities[str(row.item_index)] for row in current if str(row.item_index) in quantities]
	kind, reason = follow_up(case.lifecycle_status, case.physical_return_mode, case.inventory_status,
	                         case.financial_status, case.actual_received_weight_g)
	description = "<br>".join(escape(line) for line in (
		f"退货案　{case.customer_name or ''}",  # 案号是程序算的，人认不出；认案看 bizhub_todo_key
		f"退货 {'、'.join(counted)}。" if counted and len(counted) == len(current) else
		f"申报 {grams(case.claimed_weight_g)}，实收 {grams(case.actual_received_weight_g)}。",
		*(f"{row.crystal_id or row.item_name or row.source_key}：退货 {quantities[str(row.item_index)]}。"
		  if str(row.item_index) in quantities else
		  f"{row.crystal_id or row.source_key}：申报 {grams(row.claimed_weight_g)}，实收 {grams(row.actual_weight_g)}。"
		  for row in current),
		*([f"待办事项：{reason}"] if reason else []),
	))
	links = task_links(doc, current, case.waybill_no, action.get("reference"))
	if name and doc.description and doc.description != description + links:
		doc.add_comment("Comment", doc.description)
	doc.description = description + links
	if not name:
		doc.date = action.get("date") or nowdate()
	doc.save(ignore_permissions=True)
	if doc.status == "Open" and not doc.bizhub_watch_reason:
		write_todo_kind(doc, kind)
	markers = "".join(f"<br>BizHubReturnSource:{marker}" for marker in source_markers)
	doc.add_comment("Comment", note + f"<br>BizHubReturnReceipt:{receipt}" + markers)
	if doc.status == "Open":
		# 单据可能比案子先到：写完当场按正式单据核一遍，以后靠发货单变动触发（#5027）。
		settle_case(doc.name)
	return doc.name, False


def _resolve_todo(action, *, execute=False):
	"""Record one decision on every open allocation, under the same ToDo lock.

	调用方只看得到分给自己的那几份副本（ToDo 自带权限按人分），``expected`` 只核对它看到的那几份没变；
	同一来源键下其余人的副本一起处理，不要求调用方列全。

	``watch`` 转为关注（原因记在 ``bizhub_watch_reason``，最晚等到哪天记在待办自带的到期日 ``date``，没写日子的不收：
	所有者 12-31“放进关注的要写清等什么、等到哪天”，没日子的一搁就没人管）；到期没等来的 ``restore`` 带 ``overdue``，规则本身是“待审”的也回“异常”；``restore`` 清掉关注原因、回到异常（分类标签写“异常”，
	原因有字就记一条评论）——天生默认就是关注的待办也是走它升成异常；但规则本身是“待审”的只清原因、标签仍是“待审”，值班台到期复核走这条路时不会把暂挂的待审改成异常；``close`` 结案；
	``cancel`` 取消（看过了，根本不是公司的事）。"""
	from bizhub_erp.native_attention import todo_kind, todo_kind_tag, write_todo_kind

	key, outcome = action.get("key"), action.get("outcome")
	note = str(action.get("note") or "").strip()
	expected = action.get("expected")
	if (not isinstance(key, str) or ":" not in key or not isinstance(expected, dict) or not expected
			or outcome not in ("watch", "restore", "close", "cancel") or (outcome != "restore" and not note)):
		frappe.throw("需要待办编号、原记录版本和处理原因")
	until = getdate(action["date"]) if outcome == "watch" and action.get("date") else None
	ended = {"close": "Closed", "cancel": "Cancelled"}.get(outcome)
	rows = frappe.db.get_values("ToDo", {"bizhub_todo_key": key, "status": "Open"},
		["name", "modified", "bizhub_watch_reason", "_user_tags", "date", "bizhub_attention_since", "creation"], as_dict=True, for_update=True, order_by="name")
	if ended and not rows:
		# 同一笔重送：这几条就是上一次连着账一起关的（时间线上那句理由一样），不再办；是别人关的就停，免得账记两遍。
		if action.get("require_open") and not set(expected) <= {row.reference_name for row in frappe.get_all("Comment",
				{"reference_doctype": "ToDo", "reference_name": ["in", list(expected)]}, ["reference_name", "content"])
				if unescape(frappe.utils.strip_html_tags(row.content or "")).startswith(f"关闭原因：{note.rstrip('。')}")}:
			frappe.throw("待办已变化，请重新预览")
		return True
	current = {row.name: row.modified for row in rows}
	if not set(expected) <= set(current) or any(
			get_datetime(seen).replace(tzinfo=None) != get_datetime(current[name]).replace(tzinfo=None)
			for name, seen in expected.items()):
		frappe.throw("待办已变化，请重新预览")
	# 整组处理只给看得到这件事的人：列的副本里至少一份是当前账号按自带权限能读的，才连同同一来源键的其余副本一起办。
	if not any(frappe.has_permission("ToDo", "read", doc=name) for name in expected):
		frappe.throw("当前账号看不到这件待办，不能处理")
	# 早上复核只撤了关注，原期限仍在。当天新建或重开的待办自带今天，不能当作续等。
	if outcome == "watch":
		today = getdate(nowdate())
		if not until or until < today or (until == today and not all(
				row.date == until and getdate(row.bizhub_attention_since or row.creation) < until for row in rows)):
			frappe.throw("转为关注要写今天以后的日期，只有今天到期的原等待能放回今天")
	watch_reason = note if outcome == "watch" else None

	def decided_kind(row):
		if outcome == "watch":
			return "关注"
		if outcome != "restore":
			return None
		# 规则本身是“待审”的（暂挂时标签可能已被改成“关注”，所以不看当前标签，只看规则默认）恢复成“待审”；其余一律回“异常”。
		return "待审" if todo_kind(key) == "待审" and not action.get("overdue") else "异常"

	if not ended and all((row.bizhub_watch_reason or None) == watch_reason and (not until or row.date == until)
			and todo_kind_tag(row._user_tags) == decided_kind(row) for row in rows):
		return True
	if execute:
		from bizhub_erp.tax_list import MONTH, list_loose
		if ended == "Closed" and key.startswith(MONTH):
			list_loose(answered_key=key)
			return False
		closed_refs = set()
		for row in rows:
			doc = frappe.get_doc("ToDo", row.name, for_update=True)
			kind = decided_kind(row)
			if ended:
				doc.status, doc.flags.bizhub_close_reason = ended, note
			else:
				doc.bizhub_watch_reason, doc.date = watch_reason, until or doc.date
			doc.save(ignore_permissions=True)
			if ended and doc.reference_type and doc.reference_name and doc.reference_type != "ToDo":
				ref = (doc.reference_type, doc.reference_name)
				# 所有者 12-06 原话：“关闭异常必须写合理理由进备注”。
				# 为什么：只在待办里关掉，事后看原单据不知道为什么放过这条异常。
				if ref not in closed_refs and frappe.db.exists(doc.reference_type, doc.reference_name):
					closed_refs.add(ref)
					title = _todo_close_title(key, doc.description)
					_timeline_note(doc.reference_type, doc.reference_name,
						escape(f"异常结案：{title}。理由：{note}", quote=False), execute=True)
			if kind is not None:
				write_todo_kind(doc, kind)
				if outcome == "restore" and kind == "异常" and note:
					_timeline_note("ToDo", row.name, f"转为异常：{escape(note)}", execute=True)
	return False


def _todo_close_title(key: str, description: str) -> str:
	scope, _, rest = key.partition(":")
	code, _, subject = rest.partition(":")
	if subject:
		rules = (((frappe.conf.get("bizhub_profile_pack") or {}).get("nativeAttention") or {}).get(scope) or {}).get("rules") or {}
		label = (rules.get(code) or {}).get("label")
		if label:
			return str(label).strip()
	first_line = re.split(r"<br\s*/?>|\n", description or "", maxsplit=1)[0]
	title = " ".join(unescape(frappe.utils.strip_html_tags(first_line)).split())[:120]
	return title or code or key


def _alert_for_todo(user, values):
	frappe.get_doc({
		"doctype": "Notification Log", "type": "Alert", "for_user": user,
		"from_user": frappe.session.user, "subject": frappe.utils.strip_html_tags(values["description"])[:120],
		"email_content": values["description"],
		"document_type": values["reference_type"], "document_name": values["reference_name"],
	}).insert(ignore_permissions=True)


def _pending_actions(actions: list, files: dict) -> tuple[list, dict]:
	"""逐项保留还需执行的动作，并给后续动作提供已办单据的引用。"""
	# 同一次更正里要作废的原单（含 cancel 及通用修订 revise），即使占着同一个来源键，在预览与动作审计判重时也不能当作修订后的有效单据。
	retiring = {(action["doctype"], action["name"]) for action in actions if action.get("op") in ("cancel", "revise")}
	pending, existing, refs, links, comments, verifies = {}, {}, {}, {}, {}, {}
	# 同一请求里前面要改的主档子表（同一张档、同一张子表）：后面的子表动作按前面改完的样子办，不按请求前的样子判“已办过”
	# （改名再改回：前一步删掉的那一行和后一步要加的写法同一个归一写法，按请求前判会把要加的那一行当成已有而跳过）。
	changing_rows = set()
	merge_reviews = []
	for index, action in enumerate(actions):
		op = action.get("op")
		if op == "office_sync":
			name, _, _ = sync_office_record(action, files)
			same = name is not None
			if same:
				# 和别的动作一样存“单据类型＋单号”；单号为空表示这一条本来就不该有单（如得力没出结果又没打卡的考勤）。
				existing[action["ref"]] = (action["doctype"], name)
		elif op == "sync_communication":
			name, _, same = _sync_communication(action, files)
			if same:
				existing[action["ref"]] = ("Communication", name)
		elif op == "sync_return_case":
			name, same = _sync_return_case(action)
			if same:
				existing[action["key"]] = ("ToDo", name)
		elif op in ("submit", "invoice_from"):
			key = (action.get("doc") or {}).get("bizhub_source_key")
			if not key:
				frappe.throw("要建的单必须带来源键")
			doctype = "Sales Invoice" if op == "invoice_from" else action["doctype"]
			name = _active_by_key(doctype, key)
			same = name and (doctype, name) not in retiring
			if same:
				# 页面没填流水号时按经办人和内容认回。补填的账号不能让另一户的旧收款显示为已办。
				if doctype == "Payment Entry" and action["doc"].get("payment_type") == "Receive" and (
						action["doc"].get("paid_to") and action["doc"]["paid_to"] != frappe.db.get_value(doctype, name, "paid_to")):
					frappe.throw("新回单的收款户和原单不符，请核对我方收款户后再办")
				ref = action.get("ref") or key
				refs[ref] = name
				existing[ref] = (doctype, name)
		elif op == "cancel":
			same = not action.get("require_active") and frappe.db.get_value(action["doctype"], action["name"], "docstatus") == 2
		elif op == "set":
			same = _same_values(action["doctype"], action["name"], action["values"])
		elif op == "ensure":
			same = frappe.db.exists(action["doctype"], action["name"])
		elif op in master_apply.MASTER_OPS:
			same, name = master_apply.pending(action, refs, merge_reviews)
			if name:
				ref = action.get("ref") or action["doc"]["bizhub_source_key"]
				refs[ref] = name
				existing[ref] = (action["doctype"], name)
			if op == "master_rows":
				target = (action.get("doctype"), action.get("name"), action.get("table"))
				same = same and target not in changing_rows
				if not same:
					changing_rows.add(target)
		elif op in production_apply.PRODUCTION_OPS:
			same, name = production_apply.pending(action, files)
			if same and name:
				ref = action.get("ref") or (action.get("doc") or {}).get("bizhub_source_key") or action.get("name")
				if ref:
					refs[ref] = name
					existing[ref] = (action.get("doctype") or "Production Run", name)
		elif op in ORDER_OPS:
			same = _sales_order_action(action, refs)
		elif op == "remind":
			same = _remind(action, refs)
		elif op == "sync_todos":
			same = _sync_todos(action)
		elif op == "resolve_todo":
			same = _resolve_todo(action)
		elif op == "attach":
			if "source_key" in action:
				same = _attach_by_source(action, files)
			else:
				same = all(_has_attachment(action["doctype"], action["name"], files[ref],
					frozen_source=action.get("frozen_file_source")) for ref in _refs(action, files))
		elif op in LINK_OPS:
			links[index] = action
			continue
		elif op == "allocate_by_date":
			# 用请求里的引用时跟着建单走；指现成的单时核对是否还有可挂的款。同一请求前面还有要办的就一起办：
			# 要挂的那张应收可能正要建，这时去核会当成没得挂、跳过（#5041）。
			name = action["name"]
			same = name[1:] in refs if str(name).startswith("$") else not pending and not _allocate_by_date(action, refs)
		elif op == "vat_allocations":
			same = _vat_allocations(_resolve(action, refs))
		elif op == "vat_face_lines":
			same = _vat_face_lines(_resolve(action, refs))
		elif op == "comment":
			if not _comment(action, refs):
				comments[index] = action
			continue
		elif op == "confirm_separate_delivery":
			same = False  # The draft and its receipt must be read together under lock.
		elif op == "link_order_lines":
			same = _link_order_lines(action)
		elif op == "revise":
			same = False  # 原单状态和修改时间在锁内核对；已办过的由调用方按现单判断，不再重发。
		elif op == "edit":
			same = _edit_same(action)
		elif op == "submit_draft":
			same = frappe.db.get_value(action["doctype"], action["name"], "docstatus") == 1
		elif op in ("receive_payment", "take_bill", "bill_goods"):
			same = False  # 办没办过，由那个口子自己认
			if op == "bill_goods" and action.get("key") and (name := frappe.db.get_value(_PAIR[action["doctype"]][0], {"bizhub_source_key": action["key"], "docstatus": 1})):   # 重发的，认回开过的那张
				same, refs[action["ref"]], existing[action["ref"]] = True, name, (_PAIR[action["doctype"]][0], name)
		elif op == "rename":
			guard_document_rename(action["doctype"])
			same = _renamed_already(action)
		elif op == "files":
			same = _files_same(action)
		elif op == "offset":
			same = _done_by_key(action["invoice_type"], action["invoice_no"], action.get("key"))
		elif op == "split_batch":
			same = _done_by_key("Batch", action["batch"], action.get("key"))
			if same:
				refs[action.get("ref") or "split"] = action["new_batch_id"]
				existing[action.get("ref") or "split"] = ("Batch", action["new_batch_id"])
		elif op == "create":
			name = _created_by_key(action)
			same = bool(name)
			if same:
				ref = action.get("ref") or "created"
				refs[ref] = name
				existing[ref] = (action["doctype"], name)
		elif op == "verify":
			# 回读核对跟着改动走：只有它自己时不算还要办。
			verifies[index] = action
			continue
		else:
			frappe.throw("不认识的动作 " + str(op))
		if not same:
			pending[index] = action

	pending.update(_pending_links(links, refs))
	# 时间线理由随改动写，已经办过的单不会因理由换了措辞重写。只有理由的请求仍可单独办。
	if pending or all(action.get("op") == "comment" for action in actions):
		pending.update(comments)
	if pending:
		pending.update(verifies)
	return [pending[index] for index in sorted(pending)], existing


def remind_from_notification(log, method=None):
	"""按已登记的通知规则，为对应收件人在原单上记编号待办。"""
	notification, separator, subject = (log.subject or "").partition("｜")
	rule = NOTIFICATION_TODO_RULES.get(notification)
	if (
		log.type != "Alert"
		or not separator
		or not rule
		or log.document_type != rule[0]
		or not log.document_name
		or not log.for_user
	):
		return
	doctype, code = rule
	if code == DELIVERY_OVERDUE:
		line = re.fullmatch(r"销售订单 " + re.escape(log.document_name) + r" 第 (\d+) 行",
			unescape(subject))
		if line:
			_sync_sales_delivery_todos(log.document_name, line_idx=int(line[1]), recipient=log.for_user)
		return
	description = re.sub(r"<(?!/?a\b)[^>]*>", "", log.email_content or "").strip() or subject.strip()   # 只留链接，点得进说到的档案
	if description:
		_lock_todo_keys()
		party_type = frappe.db.get_value(doctype, log.document_name, "party_type", for_update=True)
		if scope := ALLOCATION_WATCH_SCOPES.get(party_type):
			_record_todo(doctype, log.document_name, description, log.for_user,
				execute=True, document_locked=True,
				key=todo_key(scope, code, log.document_name))


def _sync_sales_delivery_todos(order_name, *, line_idx=None, recipient=None, preview=False):
	from frappe.email.doctype.notification.notification import get_context

	_lock_todo_keys()
	if not frappe.db.get_value("Sales Order", order_name, "name", for_update=True):
		return []
	order = frappe.get_doc("Sales Order", order_name, for_update=True)
	template = frappe.get_cached_value("Notification", SALES_DELIVERY_NOTIFICATION, "message")
	if not template:
		return []
	filters = {"reference_type": "Sales Order", "reference_name": order_name}
	if not recipient:
		filters["status"] = "Open"
	existing = frappe.db.get_values("ToDo", filters, ["name", "description", "status", "bizhub_todo_key", "allocated_to"],
		as_dict=True, for_update=True)
	changes = []
	order_ended = _ORDER_DELIVERY_ENDED.get(order.status)
	for row in order.items:
		if line_idx is not None and row.idx != line_idx:
			continue
		key = todo_key(SALES_WATCH, DELIVERY_OVERDUE, f"{order_name}-{row.idx}")
		prefix = f"销售订单 {order_name} 第 {row.idx} 行："
		todos = [todo for todo in existing if todo.bizhub_todo_key == key or (
			not todo.bizhub_todo_key and unescape(todo.description or "").startswith(prefix))]
		if todos:
			todos = [todo for todo in todos if todo.allocated_to]
			if not todos:
				continue
		ended = order_ended or ("这行已发完" if flt(row.delivered_qty) >= flt(row.qty) else None)
		if ended:
			# 为什么：这条关注只由原生通知在“交期后第 7 天”建一次，以前没有任何一条路在发完后关它，
			# 发货后关注一直挂着（所有者 12-07：“今天发货了之前关注的计划订单 关注也没去掉”）。
			# 发完、订单关闭或完成就当场关；已关的编号待办留着，同一行不会再被通知重开。
			for todo in todos:
				if todo.status != "Open":
					continue
				changes.append({"name": todo.name, "status": "Closed", "reason": ended})
				if not preview:
					doc = frappe.get_doc("ToDo", todo.name, for_update=True)
					doc.status = "Closed"
					doc.flags.bizhub_close_reason = ended
					doc.save(ignore_permissions=True)
			continue
		if not todos and not recipient:
			continue
		# 关注上写“对象：客户 货品（订单第几行）”“原因：……”，不写订单编号（12-08 真人验收：工作台关注标题露出 SAL-ORD-…）。
		# 客户名由这里给：原生通知的模板上下文只有订单行，读不到订单抬头。
		description = frappe.utils.strip_html_tags(frappe.render_template(
			template, {**get_context(row), "customer_name": frappe.utils.escape_html(order.customer_name or "")},
			restrict_globals=True)).strip()
		for todo in todos:
			if todo.status == "Open" and (todo.description != description or todo.bizhub_todo_key != key):
				changes.append({"name": todo.name, "description": description, "bizhub_todo_key": key})
				if not preview:
					doc = frappe.get_doc("ToDo", todo.name, for_update=True)
					doc.description = description
					doc.bizhub_todo_key = key
					doc.save(ignore_permissions=True)
		if not preview and (todos or recipient):
			_record_todo("Sales Order", order_name, description, recipient,
				execute=True, document_locked=True, key=key)
	return changes


# 订单走到这些原生状态就不会再发货，挂着的“交期过 7 天没发完”随之结束（少发按实发结清走的是“关闭”）。
_ORDER_DELIVERY_ENDED = {"Closed": "订单已关闭", "Completed": "订单已完成"}


def sales_order_delivery_changed(doc, method=None):
	"""订单的已发量或状态一变就重核这张单挂着的交期关注。

	为什么：发货单提交／作废、订单关闭、少发结清都会经原生 ``set_status(update=True)`` 落到订单的 ``on_change``；
	以前只有每天一次的刷新，而且它跳过已发完的行，发完的关注永远不关（所有者 12-07 指出）。
	只在这张单真挂着交期关注时排一个后台任务（提交后才跑，读的是已提交的已发量），不拖慢保存。
	"""
	if frappe.flags.in_import or frappe.flags.in_migrate or doc.docstatus != 1:
		return
	if not frappe.get_all("ToDo", filters={"status": "Open", "reference_type": "Sales Order", "reference_name": doc.name},
			or_filters={"description": ["like", _SALES_DELIVERY_TODO],
				"bizhub_todo_key": ["like", todo_key(SALES_WATCH, DELIVERY_OVERDUE, "%")]},
			pluck="name", limit=1):
		return
	frappe.enqueue("bizhub_erp.ledger_apply.refresh_sales_delivery_todos", order_name=doc.name,
		enqueue_after_commit=True, job_id=f"bizhub_sales_delivery_todos:{doc.name}", deduplicate=True)


def refresh_zero_amount_order_billing():
	"""每天核一遍零金额（单价 0）销售订单的开票进度，按原生零金额算法（已开数量 ÷ 订单数量）补对。

	为什么：原生只在销售单提交那一刻按数量算零金额订单的开票进度；之后订单被补挂、改行后再按金额重算，进度就成了 0%，
	订单一直显示“待开票”（12-07 补挂订单行后有两张这样）。范围有界：只看已提交、零金额、进度未满且有已开销售单的订单，
	算出来和现值一样就不写。"""
	orders = frappe.get_all("Sales Order", filters={"docstatus": 1, "base_net_total": 0, "per_billed": ["<", 100],
		"status": ["not in", ["Closed", "On Hold"]]}, pluck="name")
	for order in orders:
		invoice = frappe.db.get_value("Sales Invoice Item", {"sales_order": order, "docstatus": 1, "qty": [">", 0]}, "parent")
		if not invoice:
			continue
		ordered = flt(frappe.db.sql("select ifnull(sum(qty), 0) from `tabSales Order Item` where parent=%s", order)[0][0])
		billed = flt(frappe.db.sql("select ifnull(sum(qty), 0) from `tabSales Invoice Item` where sales_order=%s and docstatus=1",
			order)[0][0])
		expected = min(ordered, billed) / ordered * 100 if ordered else 0
		if abs(expected - flt(frappe.db.get_value("Sales Order", order, "per_billed"))) < 0.01:
			continue
		frappe.get_doc("Sales Invoice", invoice).update_billing_status([order], "Sales Order", "sales_order")
		frappe.db.commit()


def refresh_sales_delivery_todos(order_name=None, *, preview=False):
	"""Refresh the existing delivery reminders on their original sales order lines; close finished ones."""
	if order_name:
		return _sync_sales_delivery_todos(order_name, preview=preview)
	orders = frappe.get_all("ToDo", filters={"status": "Open", "reference_type": "Sales Order"},
		or_filters={"description": ["like", _SALES_DELIVERY_TODO],
			"bizhub_todo_key": ["like", todo_key(SALES_WATCH, DELIVERY_OVERDUE, "%")]},
		pluck="reference_name", distinct=True)
	return [change for order in sorted(filter(None, orders))
		for change in _sync_sales_delivery_todos(order, preview=preview)]


def _record_todo(doctype, name, description, user, *, execute, key, per_recipient=False, document_locked=False):
	from bizhub_erp.native_attention import validate_todo_assignment

	if execute:
		_lock_todo_keys()
	if user is not None or not document_locked:
		validate_todo_assignment(key, user, for_update=execute)
	rows = frappe.db.get_values("ToDo", {"bizhub_todo_key": key},
		["name", "status", "allocated_to", "reference_type", "reference_name"],
		as_dict=True, for_update=execute, order_by="creation asc, name asc")
	if rows:
		if any((row.reference_type, row.reference_name) != (doctype, name)
				or (per_recipient and row.allocated_to != user) for row in rows):
			frappe.throw("提醒编号已用于其他单据或经办人，请核对")
		if execute:
			opened = [row.name for row in rows if row.status == "Open" and row.allocated_to]
			for duplicate in opened[1:]:
				doc = frappe.get_doc("ToDo", duplicate, for_update=True)
				doc.status = "Closed"
				doc.save(ignore_permissions=True)
		return True
	# 原单同文的旧提醒仍防重，不为历史未分派记录自动补号或转派。
	filters = {"reference_type": doctype, "reference_name": name, "description": description,
		"bizhub_todo_key": ["is", "not set"]}
	if per_recipient:
		filters["allocated_to"] = user
	existing = frappe.db.get_value("ToDo", filters, "name", ignore=True, order_by=None,
		for_update=execute and (document_locked or doctype == "Sales Order"))
	if existing:
		if execute:
			doc = frappe.get_doc("ToDo", existing, for_update=True)
			if doc.status == "Open" and doc.allocated_to:
				doc.bizhub_todo_key = key
				doc.save(ignore_permissions=True)
		return True
	if not user:
		frappe.throw("新增提醒必须有启用的经办人")
	if execute:
		frappe.get_doc({"doctype": "ToDo", "reference_type": doctype, "reference_name": name,
			"description": description, "allocated_to": user, "priority": "Medium",
			"bizhub_todo_key": key}).insert(ignore_permissions=True)
	return False


def _remind(action: dict, created: dict, created_docs: dict | None = None, execute: bool = False) -> bool:
	"""记待办、记备注；``execute=False`` 只判断这张单上是不是已经记过（同样文字）。"""
	doctype = action["doctype"]
	name = _resolve(action["name"], created, created_docs)
	description = str(action.get("description") or "").strip()
	note = str(action.get("note") or "").strip()
	if not description:
		frappe.throw("待办要写清楚办什么")
	if execute and doctype == "Sales Order":
		_lock_todo_keys()
		linked_doc = frappe.db.get_value(doctype, name, "name", for_update=True)
	else:
		linked_doc = frappe.db.exists(doctype, name)
	if not linked_doc:
		if execute:
			frappe.throw("要记待办的单不存在 " + str(name))
		return False
	user, per_recipient = action.get("user"), bool(action.get("per_recipient"))
	key = action.get("bizhub_todo_key") or action.get("key")
	if not key and action.get("key_prefix"):
		# 原单可能是本批新单的引用，解析成实际单号后再按原单、原文和分人规则防重。
		key = f"{action['key_prefix']}:{fingerprint(doctype, name, description, user if per_recipient else '')}"
	has_todo = _record_todo(doctype, name, description, user, execute=execute, key=key,
		per_recipient=per_recipient)
	has_note = not note or _timeline_note(doctype, name, note, execute=execute)
	return has_todo and has_note


def _decoded_files(raw: dict) -> dict:
	files = {}
	for ref, item in raw.items():
		name = str((item or {}).get("file_name") or "").strip()
		if name and "/" not in name and item.get("file_url"):
			# 只记地址的原件：搬迁和收件（群消息原图）共用这一种写法；地址必须在站点私有目录里、文件得在
			# （搬迁原件目录谁都能挂，站点上别处已有的私有文件要写账程序账号或本人看得到才能挂，见 private_attachment_path）。
			if item.get("content"):
				frappe.throw("旧原件地址和附件内容不能一起传 " + str(ref))
			path = private_attachment_path(item["file_url"])
			if not path.is_file():
				frappe.throw("站点缺旧原件 " + item["file_url"])
			fingerprint = private_file_fingerprint(path)
			if item.get("expected_content_hash") and fingerprint["content_hash"] != item["expected_content_hash"]:
				frappe.throw("原件内容已变化，请重新预览")
			files[ref] = {"file_name": name, "file_url": item["file_url"],
				"expected_content_hash": item.get("expected_content_hash"), **fingerprint}
			continue
		if not name or "/" in name or not item.get("content"):
			frappe.throw("附件要有文件名和内容 " + str(ref))
		content = base64.b64decode(item["content"])
		files[ref] = {"file_name": name, "content": content, "hash": get_content_hash(content)}
	return files


def _refs(action: dict, files: dict) -> list:
	refs = action.get("attachments") or []
	missing = [ref for ref in refs if ref not in files]
	if missing:
		frappe.throw("附件引用不在 files 里 " + "、".join(map(str, missing)))
	return refs


def legacy_attachment_path(url):
	prefix = "/private/files/legacy/"
	if not isinstance(url, str) or not url.startswith(prefix):
		frappe.throw("旧原件地址必须在站点私有原件目录")
	root = Path(frappe.get_site_path("private", "files")).resolve() / "legacy"
	path = root / url.removeprefix(prefix)
	if not path.resolve().is_relative_to(root) or ".." in path.parts:
		frappe.throw("旧原件地址必须在站点私有原件目录")
	return path


def private_attachment_path(url):
	"""按地址挂的原件放在哪：搬迁原件目录（``/private/files/legacy/``）照旧；站点私有目录里别处已有的私有文件
	（搬迁时没进原件目录的那几份、收件存下的附件）也能按地址挂到别的单上，写账程序账号能用；本人在页面上记账的，
	只能挂他自己看得到的那份（原生附件权限）。站点上得已有这份私有文件的记录，地址不许跳出私有目录。不复制文件，不多占盘（总管 11-30 定）。"""
	from frappe.core.doctype.file.utils import find_file_by_url
	from urllib.parse import unquote

	prefix = "/private/files/"
	if isinstance(url, str) and url.startswith(prefix + "legacy/"):
		return legacy_attachment_path(url)
	if not isinstance(url, str) or not url.startswith(prefix):
		frappe.throw("原件地址必须在站点私有目录")
	roles = frappe.get_roles()
	if WRITER_ROLE not in roles and not (PAGE_WRITER_ROLE in roles and find_file_by_url(url)):
		frappe.throw("当前账号看不到这份原件，不能挂到单上", frappe.PermissionError)
	if not frappe.db.exists("File", {"file_url": url, "is_private": 1}):
		frappe.throw("站点上没有这份私有文件 " + url)
	root = Path(frappe.get_site_path("private", "files")).resolve()
	path = root / unquote(url.removeprefix(prefix))
	if ".." in path.parts or not path.resolve().is_relative_to(root):
		frappe.throw("原件地址必须在站点私有目录")
	return path


def private_file_fingerprint(path):
	with path.open("rb") as stream:
		digest = hashlib.file_digest(stream, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()
		return {"file_size": os.fstat(stream.fileno()).st_size, "content_hash": digest}


def attachment_filters(doctype, name, item, *, frozen_source=None):
	filters = {"attached_to_doctype": doctype, "attached_to_name": name, "is_private": 1}
	if item.get("file_url"):
		filters["file_url"] = item["file_url"]
	else:
		filters["content_hash"] = item["hash"]
	if frozen_source:
		if doctype != "Supplier" or not frozen_source.startswith("opening:office_archive_files:"):
			frappe.throw("供应商原件缺办公归档来源键")
		filters["bizhub_source_key"] = frozen_source
	return filters


def _has_attachment(doctype: str, name: str, item: dict, *, frozen_source=None) -> bool:
	if frozen_source:
		_require_frozen_migration()
	filters = attachment_filters(doctype, name, item, frozen_source=frozen_source)
	if frappe.db.exists("File", filters):
		return True
	if item.get("expected_content_hash") and "file_url" in filters and not frozen_source:
		filters.pop("file_url")
		return bool(frappe.db.exists("File", {**filters, "content_hash": item["expected_content_hash"]}))
	return False


_MAIL_TARGETS = frozenset(("Sales Order", "Sales Invoice", "Purchase Invoice", "VAT Invoice", "ToDo"))
_MAIL_SOURCE_KEY = re.compile(r"opening:mail_messages:([1-9][0-9]*)")


def _sync_communication(action, files, *, write=False, preview=False):
	"""Apply the native references of one source email, including its private originals."""
	from bizhub_erp.master_apply import native_history_from

	if not native_history_from():
		frappe.throw("邮件往来记录写入口仅用于全量历史站")
	values = action.get("doc") or {}
	prepare = action.get("prepare") is True
	key = action["ref"]
	match = _MAIL_SOURCE_KEY.fullmatch(key)
	if not match:
		frappe.throw("邮件往来记录缺少原邮件来源键")
	targets = sorted({(item["doctype"], item["name"]) for item in action.get("targets") or ()})
	for doctype, name in targets:
		if doctype not in _MAIL_TARGETS or not name:
			frappe.throw("邮件挂接对象无效")
		target = frappe.get_doc(doctype, name)
		if doctype == "ToDo" and not _RETURN_CASE_KEY.fullmatch(target.get("bizhub_todo_key") or ""):
			frappe.throw("邮件只能挂到有编号的退货待办")
		target.check_permission("read")
	refs = _refs(action, files)
	name = frappe.db.get_value("Communication", {"bizhub_source_key": key}, "name", for_update=True)
	if not name and not targets and not prepare:
		return None, [], True
	doc = frappe.get_doc("Communication", name, for_update=True) if name else frappe.new_doc("Communication")
	old_reference = (doc.reference_doctype or None, doc.reference_name or None)
	old_links = {(row.link_doctype, row.link_name) for row in doc.timeline_links or ()
		if row.link_doctype in _MAIL_TARGETS}
	old_targets = old_links | ({old_reference} if old_reference[0] in _MAIL_TARGETS else set())
	if old_reference[0] and old_reference[0] not in _MAIL_TARGETS:
		frappe.throw("这封邮件已挂在其他业务对象上，请核对")
	if targets and old_targets and not set(targets).issuperset(old_targets):
		frappe.throw("邮件已有其他挂接，请重新预览")
	reference = old_reference if prepare else targets[0] if len(targets) == 1 else (None, None)
	links = old_links if prepare else set(targets) if len(targets) > 1 else set()
	status = (doc.status or "Open") if prepare else "Linked" if targets else "Open"
	changed = not name or (old_reference, old_links, doc.status) != (reference, links, status)
	missing = [ref for ref in refs if not name or not _has_attachment("Communication", name, files[ref])]
	orders = []
	pack = frappe.conf.get("bizhub_profile_pack") or {}
	prefixes = pack.get("mailOrderSourcePrefixes")
	if prefixes is None:
		prefixes = frappe.get_hooks("bizhub_mail_order_source_prefixes")
	sources = {f"{prefix}{match[1]}" for prefix in prefixes}
	for doctype, order_name in sorted(set() if prepare else old_targets | set(targets)):
		if doctype != "Sales Order":
			continue
		order = frappe.get_doc(doctype, order_name, for_update=True)
		order.check_permission("read")
		lines = (order.bizhub_order_sources or "").splitlines()
		if (doctype, order_name) in targets:
			if prefixes and sources.isdisjoint(lines):
				orders.append((order, "\n".join([*lines, f"{prefixes[0]}{match[1]}"])))
		elif not sources.isdisjoint(lines):
			orders.append((order, "\n".join(line for line in lines if line not in sources)))
	if not write or preview:
		return name, [], not (changed or missing or orders)
	if changed:
		if not name:
			doc.update({field: values[field] for field in ("subject", "content", "sender", "communication_date")
				if values.get(field)})
			doc.update({"bizhub_source_key": key, "communication_type": "Communication",
				"communication_medium": "Email", "sent_or_received": "Received"})
		doc.update({"reference_doctype": reference[0], "reference_name": reference[1],
			"reference_owner": None, "status": status})
		for doctype, target in sorted(old_links - links):
			doc.remove_link(doctype, target)
		for doctype, target in sorted(links - old_links):
			doc.add_link(doctype, target)
		doc.flags.skip_add_signature = True
		doc.save(ignore_permissions=True)
		# Native insertion derives status from the single reference; a timeline-only email is also linked.
		if doc.status != status:
			doc.db_set("status", status)
	for order, sources in orders:
		# This provenance field is read-only and cannot be edited on a submitted order.
		order.db_set("bizhub_order_sources", sources)
	attached = _attach("Communication", doc.name, missing, files)
	return doc.name, attached, False


def _attach_by_source(action, files, *, execute=False):
	key, doctype, name = action["source_key"], action["doctype"], action["name"]
	refs = _refs(action, files)
	if (not isinstance(key, str) or not key.startswith("daily:") or len(key) > 140 or len(refs) != 1
			or "expected_content_hash" not in action):
		frappe.throw("按来源补挂要提供日常来源键、一个附件和预览的原指纹")
	item = files[refs[0]]
	# Lock the parent even on first write, when the unique File key has no row to lock yet.
	if not frappe.db.get_value(doctype, name, "name", for_update=True):
		frappe.throw("要补挂附件的单不存在 " + name)
	stored = frappe.db.get_value("File", {"bizhub_source_key": key},
		["name", "content_hash", "is_private", "attached_to_doctype", "attached_to_name"],
		as_dict=True, for_update=True)
	if stored:
		if not stored.is_private or (stored.attached_to_doctype, stored.attached_to_name) != (doctype, name):
			frappe.throw("来源键已挂在其他附件上，请核对")
		if stored.content_hash == item["hash"]:
			return None if execute else stored.name
	if (stored.content_hash if stored else None) != action["expected_content_hash"]:
		frappe.throw("原档已变化，请重新预览")
	if not execute:
		return None
	if stored:
		doc = frappe.get_doc("File", stored.name, for_update=True)
		doc.save_file(content=item["content"], ignore_existing_file_check=True, overwrite=True)
		doc.save(ignore_permissions=True)
	else:
		doc = _insert_attachment(doctype, name, item, bizhub_source_key=key)
	return doc.name


def _insert_attachment(doctype, name, item, *, set_name=None, **fields):
	# 写账角色已在入口核过；挂到已提交的单上不再要求单据写权限。
	url = item.get("file_url")
	data = ({"file_url": quote(url, safe="/"), "content_hash": item["content_hash"], "file_size": item["file_size"]}
		if url else {"content": item["content"]})
	doc = frappe.get_doc({"doctype": "File", "file_name": item["file_name"], "attached_to_doctype": doctype,
		"attached_to_name": name, "is_private": 1, **data,
		**fields})
	if url:
		# Native File normally reads and saves even when the request only carries a URL.
		doc.flags.copy_from_existing_file = True
	return doc.insert(ignore_permissions=True, set_name=set_name)


def _attach(doctype: str, name: str, refs: list | None, files: dict, *, frozen_source=None) -> list:
	"""把引用的文件建成挂在这张单上的私有附件；已挂过同样内容的跳过。返回新建的附件名。"""
	made = []
	for ref in _refs({"attachments": refs}, files):
		item = files[ref]
		if _has_attachment(doctype, name, item, frozen_source=frozen_source):
			continue
		if (doctype == "Communication" and item.get("hash")
				and mimetypes.guess_type(item["file_name"])[0] == "image/jpeg"
				and frappe.get_system_settings("strip_exif_metadata_from_uploaded_images")):
			frappe.throw("该站点会重存 JPEG，邮件附件须按原件保存")
		fields = {"bizhub_source_key": frozen_source} if frozen_source else {}
		doc = _insert_attachment(doctype, name, item, **fields)
		if doctype == "Communication" and item.get("hash") and (
				not doc.is_private or doc.content_hash != item["hash"] or doc.file_size != len(item["content"])):
			frappe.throw("往来记录附件和原件不一致")
		made.append(doc.name)
	return made


def _resolve(value, created: dict, created_docs: dict | None = None):
	if isinstance(value, str) and value.startswith("$"):
		if value[1:] in created:
			return created[value[1:]]
		parts = value[1:].split(".")
		if created_docs and parts[0] in created_docs:
			if len(parts) == 2 and parts[1] == "outstanding_amount":
				doc = created_docs[parts[0]]
				return flt(frappe.db.get_value(doc.doctype, doc.name, "outstanding_amount"), 2)
			if len(parts) != 3 or not parts[2].isdigit():
				frappe.throw("行引用写成 $引用名.明细表.第几行")
			rows = created_docs[parts[0]].get(parts[1]) or []
			if int(parts[2]) >= len(rows):
				frappe.throw("行引用超出明细行数 " + value)
			return rows[int(parts[2])].name
		return value
	if isinstance(value, dict):
		return {key: _resolve(item, created, created_docs) for key, item in value.items()}
	if isinstance(value, list):
		return [_resolve(item, created, created_docs) for item in value]
	return value


def _same_values(doctype: str, name: str, values: dict) -> bool:
	meta = frappe.get_meta(doctype)
	if any(meta.get_field(key) and meta.get_field(key).fieldtype in ("Table", "Table MultiSelect") for key in values):
		frappe.throw("set只改标量字段；订单行数量请用order_items")
	if not frappe.db.exists(doctype, name):
		return False  # 单据不存在不算“已办过”，交给执行时报错
	current = frappe.db.get_value(doctype, name, list(values.keys()), as_dict=True) or {}
	return all(_same_field_value(meta.get_field(key), current.get(key), value) for key, value in values.items())


def _same_field_value(field, current, value):
	if field and field.fieldtype in ("Currency", "Float", "Percent", "Int", "Check"):
		return flt(current) == flt(value)
	return str(current or "") == str(value or "")


def _order_entry(row, date_field, changes):
	# 原生更新会直接取委外成品和成品数量；服务数量变化不能替人推算成品数量。
	entry = {"docname": row.name, "item_code": row.item_code, "qty": row.qty, "rate": row.rate, "uom": row.uom,
		"conversion_factor": row.conversion_factor, "description": row.description, date_field: str(row.get(date_field) or "")}
	if row.get("fg_item"):
		entry.update(fg_item=row.fg_item, fg_item_qty=row.fg_item_qty)
	return {**entry, **changes}


def _update_order_lines(order, changes: dict) -> None:
	"""已提交的销售、采购订单改行，统一走 ERPNext 自带的“更新明细”（update_child_qty_rate）。

	``changes``：{行号: 要改的栏（qty、rate…）}；没列的栏照这一行现在的值带上。所有行都要列上（没列的行会被当成删掉），
	行说明也要带上——原生这一步不带说明就把它清空。"""
	from erpnext.controllers.accounts_controller import update_child_qty_rate

	date_field = "delivery_date" if order.doctype == "Sales Order" else "schedule_date"
	items = [_order_entry(row, date_field, changes.get(row.name, {})) for row in order.items]
	update_child_qty_rate(parent_doctype=order.doctype, trans_items=json.dumps(items),
		parent_doctype_name=order.name, child_docname="items")


_CLOSABLE_CLOSED_STATUS = {
	"Sales Order": "Closed",
	"Delivery Note": "Closed",
	"Purchase Order": "Closed",
	"Purchase Receipt": "Closed",
	"Subcontracting Order": "Closed",
	"Material Request": "Stopped",
	"Work Order": "Stopped",
}


def _close_reopen_status(action: dict, created: dict, execute: bool = False) -> bool:
	"""ERPNext v16 能原生关闭/停止与重开的单据，统一从这里切换状态。"""
	doctype = action.get("doctype")
	if doctype not in _CLOSABLE_CLOSED_STATUS:
		frappe.throw(f"{doctype} 不支持原生关闭或重新打开")
	name = _resolve(action["name"], created)
	if not execute and not frappe.db.exists(doctype, name):
		return False
	doc = frappe.get_doc(doctype, name)
	if doc.docstatus != 1:
		frappe.throw(f"只能关闭或重新打开已提交的 {doctype}")
	closed_status = _CLOSABLE_CLOSED_STATUS[doctype]
	closing = action["op"] == "close_order"
	same = (doc.status == closed_status) == closing
	if execute and not same:
		if doctype == "Sales Order":
			from erpnext.selling.doctype.sales_order.sales_order import update_status

			update_status(status="Closed" if closing else "Draft", name=name)
		elif doctype == "Delivery Note":
			from erpnext.stock.doctype.delivery_note.delivery_note import update_delivery_note_status

			update_delivery_note_status(docname=name, status="Closed" if closing else "Submitted")
		elif doctype == "Purchase Order":
			from erpnext.buying.doctype.purchase_order.purchase_order import update_status

			update_status(status="Closed" if closing else "Submitted", name=name)
		elif doctype == "Purchase Receipt":
			from erpnext.stock.doctype.purchase_receipt.purchase_receipt import update_purchase_receipt_status

			update_purchase_receipt_status(docname=name, status="Closed" if closing else "Submitted")
		elif doctype == "Subcontracting Order":
			from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
				update_subcontracting_order_status,
			)

			update_subcontracting_order_status(sco=name, status="Closed" if closing else None)
		elif doctype == "Material Request":
			from erpnext.stock.doctype.material_request.material_request import update_status

			update_status(name=name, status="Stopped" if closing else "Submitted")
		elif doctype == "Work Order":
			from erpnext.manufacturing.doctype.work_order.work_order import stop_unstop

			stop_unstop(name, "Stopped" if closing else "Resumed")
	return same


def _sales_order_action(action: dict, created: dict, execute: bool = False) -> bool:
	if action["op"] in ("close_order", "reopen_order"):
		return _close_reopen_status(action, created, execute)
	doctype = action.get("doctype")
	if doctype not in ("Sales Order", "Purchase Order"):
		frappe.throw("order_items 动作只允许 Sales Order、Purchase Order")
	name = _resolve(action["name"], created)
	if not execute and not frappe.db.exists(doctype, name):
		return False
	delivery = action.get("delivered_item")
	conversions = action.get("conversions")
	expected_modified = action.get("expected_modified")
	order = frappe.get_doc(doctype, name, for_update=conversions is not None or bool((delivery or expected_modified) and execute))
	if order.docstatus != 1:
		frappe.throw("订单动作只允许已提交订单")
	if execute and expected_modified and str(order.modified) != str(expected_modified):
		frappe.throw("订单已变化，请重新预览")
	if conversions is not None:
		if doctype != "Sales Order" or action["op"] != "order_items" or delivery or "items" in action or not conversions:
			frappe.throw("发货换算须明确指定销售订单行")
		rows = {row.name: row for row in order.items}
		changes = {}
		for detail, request in conversions.items():
			row = rows.get(detail)
			if row is None or row.item_code != request["item_code"]:
				frappe.throw("待换算的订单行已变化，请重新预览")
			if (row.uom == request["uom"] and flt(row.qty) == flt(request["qty"])
					and flt(row.conversion_factor) == 1):
				continue
			if execute and (row.uom != request["original_uom"] or flt(row.qty) != flt(request["original_qty"])
					or flt(row.delivered_qty) or order.status in ("Closed", "On Hold")):
				frappe.throw("订单行的单位、计划量、已发量或状态已变化，请重新预览")
			changes[detail] = {"qty": request["qty"], "uom": request["uom"], "conversion_factor": 1,
				"description": f"{row.description or row.item_name}；{request['note']}"}
		if execute and changes:
			_update_order_lines(order, changes)
		return not changes
	if delivery:
		if doctype != "Sales Order" or action["op"] != "order_items" or action.get("items"):
			frappe.throw("少发结清只允许改指定销售订单行")
		target = next((row for row in order.items if row.name == delivery["docname"]), None)
		if target is None:
			frappe.throw("要结清的订单行已变化，请重新预览")
		qty = flt(delivery["qty"])
		# 预检查在发货单提交前。执行时才按最新原生已发量核对。
		if flt(target.qty) == qty and flt(target.delivered_qty) == qty:
			return True
		if not execute:
			return False
		if not 0 < qty < flt(delivery["original_qty"]) or flt(target.qty) != flt(delivery["original_qty"]) or flt(target.delivered_qty) != qty:
			frappe.throw("订单计划量或已发量已变化，请重新预览")
		requested = [{"docname": row.name, "qty": qty if row.name == target.name else row.qty, "rate": row.rate}
			for row in order.items]
	else:
		requested = action.get("items") or []
	date_field = "delivery_date" if doctype == "Sales Order" else "schedule_date"
	fields = ("qty", "rate", "uom", "conversion_factor", "description", date_field)
	if order.get("is_subcontracted"):
		fields += ("fg_item_qty",)
	elif any({"fg_item", "fg_item_qty"} & item.keys() for item in requested):
		frappe.throw("只有委外订单能填写成品和成品数量")
	for item in requested:
		if "fg_item" in item and item.get("docname") and not any(row.name == item["docname"] and row.fg_item == item["fg_item"] for row in order.items):
			frappe.throw("原订单行不能更换成品")
	if action.get("allow_structural"):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		existing_by_name = {row.name: row for row in order.items}
		seen_existing = set()
		trans_items = []
		structural_change = False
		for item in requested:
			docname = item.get("docname")
			if docname:
				if docname not in existing_by_name or docname in seen_existing:
					frappe.throw("改订单行须提供有效且不重复的现有行号")
				seen_existing.add(docname)
				row = existing_by_name[docname]
				entry = _order_entry(row, date_field, {k: item[k] for k in fields if item.get(k) is not None})
				trans_items.append(entry)
			else:
				structural_change = True
				if not item.get("item_code"):
					frappe.throw("新增订单行须提供 item_code")
				trans_items.append(dict(item))
		if seen_existing != set(existing_by_name):
			structural_change = True
		same = not structural_change and all(
			(flt(existing_by_name[entry["docname"]].get(key)) == flt(entry[key]))
			if key in ("qty", "rate", "conversion_factor", "fg_item_qty")
			else str(existing_by_name[entry["docname"]].get(key) or "") == str(entry[key] or "")
			for entry in trans_items for key in fields
		)
		if execute and not same:
			update_child_qty_rate(parent_doctype=doctype, trans_items=json.dumps(trans_items),
				parent_doctype_name=order.name, child_docname="items")
			# 自带的更新明细只认数量、单价、交期：新加的行，客户自己的行号、批次和这行从哪来补上，下回才认得出是哪一行。
			order.reload()
			for row, item in zip([row for row in order.items if row.name not in existing_by_name], [item for item in requested if not item.get("docname")], strict=True):
				if marks := {key: item[key] for key in ("bizhub_customer_order_line", "bizhub_customer_delivery_batch", "bizhub_line_key") if item.get(key)}:
					row.db_set(marks)
		return same
	by_name = {row["docname"]: row for row in requested}
	if len(by_name) != len(requested) or set(by_name) != {row.name for row in order.items}:
		frappe.throw("改订单行须提供完整且不重复的现有行号")
	if any("qty" not in row or "rate" not in row for row in requested):
		frappe.throw("订单行须提供 qty 和 rate")
	# 每行可另给 uom、conversion_factor、description、交期（按块下单、按实发克数改行时用）；没给的照这一行现在的（见 _update_order_lines）。
	asked = {row.name: {key: by_name[row.name][key] for key in fields if by_name[row.name].get(key) is not None}
		for row in order.items}
	same = all((flt(row.get(key)) == flt(value)) if key in ("qty", "rate", "conversion_factor", "fg_item_qty")
		else str(row.get(key) or "") == str(value or "") for row in order.items for key, value in asked[row.name].items())
	if execute and not same:
		_update_order_lines(order, asked)
		if delivery:
			_comment(action, created, execute=True)
	return same


def _linked(payment) -> dict:
	"""这张收付款单现在挂在哪些单上、各多少（它自己的付款台账，撤过的不算）。"""
	from erpnext.accounts.doctype.unreconcile_payment.unreconcile_payment import get_linked_payments_for_doc

	linked = {}
	for row in get_linked_payments_for_doc(company=payment.company, doctype="Payment Entry", docname=payment.name):
		key = (row.get("reference_doctype"), row.get("reference_name"))
		linked[key] = linked.get(key, 0) + flt(row.get("allocated_amount"))
	return linked


def payment_balances(payment):
	"""单据和付款台账任一边少一行都不能当作可用余额，否则会重复核销。"""
	actual, linked = defaultdict(float), _linked(payment)
	for row in payment.references:
		actual[row.reference_doctype, row.reference_name] += flt(row.allocated_amount)
	for key in actual.keys() | linked.keys():
		if abs(actual.get(key, 0) - linked.get(key, 0)) >= 0.005:
			frappe.throw(f"{payment.name} 挂到 {key[1]} 的金额与付款台账不一致，请先核对")
	return linked


def _pending_links(actions: dict, refs: dict) -> dict:
	"""先解析已办单据的引用，再按每对单据的最终挂接金额保留需要变更的行。"""
	final, pairs = {}, {}
	for index, action in actions.items():
		if action.get("doctype") != "Payment Entry":
			frappe.throw("挂接动作只允许 Payment Entry")
		name = _resolve(action["name"], refs)
		field = "references" if action["op"] == "unreconcile" else "allocations"
		wanted, rows = {}, []
		for row in action.get(field) or []:
			key = (name, row["reference_doctype"], _resolve(row["reference_name"], refs))
			rows.append((key, row))
			wanted[key] = wanted.get(key, 0) + (0 if field == "references" else flt(row["allocated_amount"]))
		final.update(wanted)
		pairs[index] = (field, rows)

	linked = {}
	for name in {key[0] for key in final}:
		if not str(name).startswith("$") and frappe.db.get_value("Payment Entry", name, "docstatus") == 1:
			linked[name] = _linked(frappe.get_doc("Payment Entry", name))
	missing = {(name, doctype, target) for (name, doctype, target), amount in final.items()
		if name not in linked or str(target).startswith("$") or abs(linked[name].get((doctype, target), 0) - amount) >= 0.005}
	return {index: {**actions[index], field: remaining} for index, (field, rows) in pairs.items()
		if (remaining := [row for key, row in rows if key in missing])}


def _link_action(action: dict, created: dict, created_docs: dict | None = None, execute: bool = False) -> bool:
	"""付款对账／撤销挂接；``execute=False`` 只判断是不是已经是目标样子。"""
	if action.get("doctype") != "Payment Entry":
		frappe.throw("挂接动作只允许 Payment Entry")
	name = _resolve(action["name"], created, created_docs)
	if not execute and not frappe.db.exists("Payment Entry", name):
		return False
	payment = frappe.get_doc("Payment Entry", name)
	if payment.docstatus != 1:
		frappe.throw("挂接动作只允许已提交的收付款单 " + str(name))
	linked = _linked(payment)
	if action["op"] == "unreconcile":
		targets = {(row["reference_doctype"], _resolve(row["reference_name"], created, created_docs))
			for row in action.get("references") or []}
		same = not any(linked.get(key) for key in targets)
		if execute and not same:
			doc = frappe.new_doc("Unreconcile Payment")
			doc.update({"company": payment.company, "voucher_type": "Payment Entry", "voucher_no": payment.name})
			doc.add_references()
			doc.allocations = [row for row in doc.allocations if (row.reference_doctype, row.reference_name) in targets]
			doc.save()
			doc.submit()
		return same
	wanted = {}
	for row in action.get("allocations") or []:
		key = (row["reference_doctype"], _resolve(row["reference_name"], created, created_docs))
		wanted[key] = wanted.get(key, 0) + flt(row["allocated_amount"])
	same = all(abs(linked.get(key, 0) - amount) < 0.005 for key, amount in wanted.items())
	if not execute or same:
		return same
	for order, value in action.get("restore", {}).items():
		kind = "Sales Order" if payment.payment_type == "Receive" else "Purchase Order"
		_reconcile_order_advance(payment, kind, frappe.get_doc(kind, order), flt(value, 2))
	for (doctype, invoice), amount in wanted.items():
		if abs(linked.get((doctype, invoice), 0) - amount) < 0.005:
			continue
		if linked.get((doctype, invoice)):
			frappe.throw("已挂着别的数，先撤这一对再挂 " + str(invoice))
		_allocate_sources(payment, doctype, invoice, amount, action.get("advances", {}).get(invoice, {}))
	return False


def _allocate_sources(payment, doctype, invoice, amount, advances, request=None):
	for order, portion in advances.items():
		# 官方核销要指明定金行。上一步可能刚拆过这笔定金，按此刻的行号取，不借别的订单。
		payment.reload()
		rows = [r for r in payment.references if request is None or (r.payment_request or "") == request]
		rows.sort(key=lambda r: flt(r.allocated_amount, 2) != portion)   # 优先用还原的整行，别拆同订单另一截定金。
		for row in rows:
			if row.reference_doctype not in PAYMENT_ORDER_DOCTYPES or row.reference_name != order or portion <= 0:
				continue
			take = min(portion, flt(row.allocated_amount))
			_reconcile_one(payment, doctype, invoice, take, row.name)
			amount, portion = flt(amount - take, 2), flt(portion - take, 2)
		if portion or amount < 0:
			frappe.throw("订单定金已变化，请重新核对")
	if amount:
		_reconcile_one(payment, doctype, invoice, amount)


def _reconciliation(payment, account: str | None):
	"""这张收付款单的付款对账（自带单据），按 ``account``（单据的应收／应付科目）找单。"""
	recon = frappe.new_doc("Payment Reconciliation")
	recon.company = payment.company
	recon.party_type = payment.party_type
	recon.party = payment.party
	party_account = payment.paid_from if payment.payment_type == "Receive" else payment.paid_to
	recon.receivable_payable_account = home_account(account or party_account)
	if account and party_account != account:
		# 预收／预付记在单独的往来科目（公司“预收预付单独记账”开着时，没挂单的收付款落在那个科目）：
		# 按单据的应收／应付科目找单，预收预付科目给原生的“默认预付科目”栏
		recon.default_advance_account = party_account
	recon.payment_name = payment.name
	return recon


def _allocate_by_date(action: dict, created: dict, created_docs: dict | None = None, execute: bool = False) -> list:
	"""按先后挂满（所有者 11-19）。返回挂了（``execute=False`` 时是会挂）哪些 ``[[单据类型, 单号, 金额]]``，挂上的记一句时间线。
	- 收付款：用自带付款对账取这家往来方还欠钱的单（按记账日期排好），跑它自带的“分配”（allocate_entries，一张张从早到晚
	  挂满）再对账；挂不下的留在收付款上（预收／预付）。写明是另一个主体的单不挂。
	不挂：供应方勾了“这家付款先挂着”（``bizhub_no_unallocated_reminder``，所有者自己勾）的；付款日在账本冻结日及以前的
	收付款——预收预付单独记账时挂接要在冻结期记总账，不绕过冻结（总管 11-19）。"""
	from erpnext.accounts.party import get_party_account

	from bizhub_erp.money_common import held, other_debts

	name = _resolve(action["name"], created, created_docs)
	if str(name).startswith("$"):
		return []
	if action.get("doctype") != "Payment Entry":
		frappe.throw("按先后挂只给收付款用")
	payment = frappe.get_doc("Payment Entry", name)
	if payment.docstatus != 1 or flt(payment.unallocated_amount) < 0.005 or held(payment.party_type, payment.party):
		return []
	frozen = frappe.get_cached_value("Company", payment.company, "accounts_frozen_till_date")
	if frozen and frappe.utils.getdate(payment.posting_date) <= frappe.utils.getdate(frozen):
		return []
	recon = _reconciliation(payment, get_party_account(payment.party_type, payment.party, payment.company))
	recon.invoice_limit = recon.payment_limit = 1000      # 和自带“自动对账”（Process Payment Reconciliation）同一上限
	recon.get_unreconciled_entries()
	payments = [row.as_dict() for row in recon.payments if row.reference_name == payment.name and not row.reference_row]   # 有这一格的是挂在订单上的定金
	other = other_debts(payment, [row.invoice_number for row in recon.invoices],
		[account for account in (recon.receivable_payable_account, recon.default_advance_account) if account])
	invoices = [row.as_dict() for row in recon.invoices if (row.invoice_type, row.invoice_number) not in other]
	if not payments or not invoices:
		return []
	recon.allocate_entries(frappe._dict(payments=payments, invoices=invoices))
	rows = [[row.invoice_type, row.invoice_number, flt(row.allocated_amount)] for row in recon.allocation]
	if not rows or not execute:
		return rows
	recon.validate_allocation()
	recon.reconcile_allocations()
	if action.get("note"):
		payment.add_comment("Comment", f"{action['note']}：" + "；".join(f"{invoice} {amount:,.2f}" for _type, invoice, amount in rows))
	return rows


def _reconcile_one(payment, doctype: str, invoice: str, amount: float, reference_row=None) -> None:
	"""把这张收付款单挂到一张单上，挂 ``amount``：发票用自带的付款对账，订单它不认，走 ``_reconcile_order_advance``。"""
	if doctype in PAYMENT_ORDER_DOCTYPES:
		return _reconcile_order_advance(payment, doctype, frappe.get_doc(doctype, invoice), amount)
	account = frappe.db.get_value(doctype, invoice, "debit_to" if doctype == "Sales Invoice" else "credit_to")
	_reconcile_pair(_reconciliation(payment, account), "Payment Entry", payment.name, doctype, invoice, amount, reference_row)


def _reconcile_pair(recon, voucher_type: str, voucher_no: str, doctype: str, invoice: str, amount: float, reference_row=None) -> None:
	"""在一张填好往来方和科目的付款对账上，把冲账单（收付款、日记账、红字票）这一笔挂到一张单上 ``amount``。
	只用明确指定的订单定金行；未指定时只用未分配的部分。"""
	recon.invoice_name = invoice
	recon.get_unreconciled_entries()
	mine = [row for row in recon.payments if row.reference_type == voucher_type and row.reference_name == voucher_no
		and (voucher_type != "Payment Entry" or (row.get("reference_row") or None) == reference_row)]
	pay = next((row for row in mine if flt(row.amount) + 0.005 >= amount), None) or next(iter(mine), None)
	inv = next((row for row in recon.invoices if row.invoice_type == doctype and row.invoice_number == invoice), None)
	if pay is None or inv is None:
		frappe.throw(f"付款对账里找不到这对（{voucher_no} 没有余额或 {invoice} 不欠钱）")
	pay = pay.as_dict()
	pay["unreconciled_amount"] = pay.get("amount")
	entry = recon.get_allocated_entry(pay, inv.as_dict(), amount)
	entry.update({"difference_amount": 0, "gain_loss_posting_date": pay.get("posting_date"),
		"difference_account": frappe.get_cached_value("Company", recon.company, "exchange_gain_loss_account")})
	recon.set("allocation", [])
	recon.append("allocation", entry)
	recon.validate_allocation()
	recon.reconcile_allocations()


# ---------------------------------------------------------------- 销售的钱直写（T9）

def _submit_purchase_invoice(target, values):
	target.update({**values, "ignore_pricing_rule": 1, "update_stock": 0, "due_date": None, "payment_schedule": []})
	target.bizhub_source_key = _fresh_key("Purchase Invoice", target.bizhub_source_key)
	target.run_method("calculate_taxes_and_totals")
	target.insert()
	target.submit()
	return target


# 补挂后由原生状态更新器重算的订单栏：发货单行 → 订单行已发量，销售单行 → 订单行已开票金额。
_ORDER_LINK_FIELDS = {"Delivery Note Item": ("against_sales_order", "so_detail"),
	"Sales Invoice Item": ("sales_order", "so_detail")}


def _link_order_lines(action, *, execute=False, versions=None):
	"""已提交发货行补挂原订单行，返回是否已经挂好（零变化）。

	为什么：读单认不出订单行时，发货单和销售单入了账却没挂订单（12-07 有几票整行订单就是这样），
	订单一直显示已发 0，交期关注和“发货挂不上订单行”异常都关不掉；原生只能把下游销售单和发货单都作废
	重开，会把库存流水和收款、税票挂接全部重做一遍。订单关联只是两张单之间的引用，不进库存流水和总账，所以只补这两栏，
	再调原生状态更新器（和提交时同一段代码）按全部已提交单据重算订单已发、已开票和状态，超发允许量照原生校验。
	已挂了别的订单行的不改（交人核对），同客户、同货品、订单有效才挂。
	"""
	delivery = frappe.get_doc("Delivery Note", action["name"], for_update=execute)
	if (delivery.docstatus != 1 or delivery.is_return or delivery.customer != action.get("customer")
			or delivery.status == "Closed"):
		frappe.throw("只能给同客户、有效的销售发货单补挂订单行")
	lines = action.get("lines") or {}
	rows = {row.name: row for row in delivery.items}
	if not lines or not isinstance(lines, dict):
		frappe.throw("请逐行写要补挂的发货行和订单行")
	invoice_rows, pending, reserve = [], [], set()
	for dn_detail, so_detail in lines.items():
		row = rows.get(dn_detail)
		target = frappe.db.get_value("Sales Order Item", so_detail, ["parent", "item_code", "warehouse"], as_dict=True)
		if row is None or not target:
			frappe.throw(f"发货行 {dn_detail} 或订单行 {so_detail} 不存在，请重新预览")
		order = frappe.db.get_value("Sales Order", target.parent, ["docstatus", "customer", "status"], as_dict=True,
			for_update=execute)
		if (order.docstatus != 1 or order.customer != delivery.customer or order.status in ("Closed", "On Hold")
				or target.item_code != row.item_code):
			frappe.throw(f"订单行 {so_detail} 不是同客户、同货品的有效订单行，不能补挂")
		if row.so_detail and row.so_detail != so_detail:
			frappe.throw(f"发货行 {dn_detail} 已挂订单行 {row.so_detail}，和这次不同，请交人核对")
		if versions is not None:
			linked_order = frappe.get_doc("Sales Order", target.parent, for_update=True, check_permission="write")
			versions[f"@Sales Order:{target.parent}"] = str(linked_order.modified)
			versions[f"@Delivery Note Item:{dn_detail}"] = row.so_detail
		if not row.so_detail:
			pending.append((row, target.parent, so_detail))
		reserve.add((target.item_code, target.warehouse))
		for invoice_row in frappe.get_all("Sales Invoice Item", filters={"dn_detail": dn_detail, "docstatus": 1},
				fields=["name", "parent", "sales_order", "so_detail"]):
			if invoice_row.so_detail and invoice_row.so_detail != so_detail:
				frappe.throw(f"销售单 {invoice_row.parent} 的这行已挂订单行 {invoice_row.so_detail}，和这次不同，请交人核对")
			if versions is not None:
				invoice = frappe.get_doc("Sales Invoice", invoice_row.parent, for_update=True, check_permission="write")
				versions[f"@Sales Invoice:{invoice.name}:{invoice_row.name}"] = [str(invoice.modified), invoice_row.so_detail]
			if not invoice_row.so_detail:
				invoice_rows.append((invoice_row, target.parent, so_detail))
	stale = _stale_reserved(reserve)
	if not pending and not invoice_rows and not stale:
		return True
	if not execute:
		return False
	if not pending and not invoice_rows:
		_recompute_reserved(stale)  # 早先补挂时漏了重算预留（12-08 前的补挂）：只把预留按订单剩余重算对
		delivery.add_comment("Comment", "补挂订单行：订单行早已挂好，按原生规则重算仓库已预留")
		return False
	for row, order_name, so_detail in pending:
		frappe.db.set_value("Delivery Note Item", row.name, dict(zip(_ORDER_LINK_FIELDS["Delivery Note Item"],
			(order_name, so_detail))), update_modified=False)
	for invoice_row, order_name, so_detail in invoice_rows:
		frappe.db.set_value("Sales Invoice Item", invoice_row.name, dict(zip(_ORDER_LINK_FIELDS["Sales Invoice Item"],
			(order_name, so_detail))), update_modified=False)
	# 原生提交时就是这一步：按全部已提交单据重算订单行已发量／已开票，再按原生规则改订单状态（并做超发校验）。
	relinked = frappe.get_doc("Delivery Note", delivery.name)
	relinked.update_prevdoc_status()
	# 原生提交在改完已发量后紧跟着重算仓库“已预留”（SellingController.update_reserved_qty → 订单的 update_reserved_qty，
	# 按订单剩余没发的量重算 Bin.reserved_qty）。补挂以前漏了这一步，导致订单全部发完后仓库预留量未归零、
	# 影响库存可用量查询。只重算预留，不动库存流水。
	relinked.update_reserved_qty()
	for invoice in sorted({invoice_row.parent for invoice_row, _, _ in invoice_rows}):
		doc = frappe.get_doc("Sales Invoice", invoice)
		doc.update_prevdoc_status()
		doc.update_reserved_qty()  # 原生只对“同时出库”的销售单重算，其余不动
		if not doc.is_return:
			# 原生销售单提交时紧跟着这一步：零金额订单（单价 0）按数量算开票进度，不然按金额算永远 0%、一直“待开票”
			# （12-07 补挂后两张零价订单就这样）。
			doc.update_billing_status_for_zero_amount_refdoc("Sales Order")
	for kind, rows in (("Delivery Note Item", pending), ("Sales Invoice Item", invoice_rows)):
		for row, order_name, detail in rows:
			if tuple(frappe.db.get_value(kind, row.name, list(_ORDER_LINK_FIELDS[kind])) or ()) != (order_name, detail):
				frappe.throw("发货行或销售单行补挂后回读不一致")
	return False


def _stale_reserved(pairs):
	"""仓库“已预留”和原生按订单剩余没发的量算出来的对不上的（货品, 仓库）。"""
	from erpnext.stock.stock_balance import get_reserved_qty

	return [(item, warehouse) for item, warehouse in sorted(pairs) if item and warehouse
		and flt(frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "reserved_qty"))
		!= flt(get_reserved_qty(item, warehouse))]


def _recompute_reserved(pairs):
	"""原生订单 update_reserved_qty 里的同一步：按订单剩余没发的量写回仓库已预留。"""
	from erpnext.stock.stock_balance import get_reserved_qty, update_bin_qty

	for item, warehouse in pairs:
		update_bin_qty(item, warehouse, {"reserved_qty": get_reserved_qty(item, warehouse)})


def _invoice_from(action: dict, created: dict, created_docs: dict):
	"""从来源行开一张销售单：发货单行走自带“从发货单生成”，订单行（不出发货单的，如期初未开票）走自带“从订单生成”，
	拼进同一张；只留要开的那几行，数量、单价按给的（不给单价照来源行）。开超（比来源行还没开的多）、几个来源不是同一客户都拦。"""
	lines = _resolve(action.get("lines") or [], created, created_docs)
	from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice as from_order
	from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice as from_delivery

	if not lines:
		frappe.throw("开销售单要给来源行")
	wanted, parents = {}, []
	for line in lines:
		field = "dn_detail" if line.get("dn_detail") else "so_detail" if line.get("so_detail") else None
		if field is None:
			frappe.throw("来源行要写发货单行（dn_detail）或订单行（so_detail）")
		child = "Delivery Note Item" if field == "dn_detail" else "Sales Order Item"
		parent = frappe.db.get_value(child, line[field], "parent")
		if not parent:
			frappe.throw("来源行不存在 " + str(line[field]))
		wanted[(field, line[field])] = line
		if (field, parent) not in parents:
			parents.append((field, parent))
	target = None
	for field, parent in parents:
		target = (from_delivery if field == "dn_detail" else from_order)(parent, target_doc=target)
	kept = []
	for row in target.items:
		key = ("dn_detail", row.dn_detail) if row.get("dn_detail") else ("so_detail", row.get("so_detail"))
		line = wanted.pop(key, None)
		if line is None:
			continue
		qty = flt(line.get("qty") if line.get("qty") is not None else row.qty)
		# 退货发货单（原生 is_return）生成的是退货销售单，数量为负：按绝对值核“还能开多少”
		if not qty or (qty > 0) != (flt(row.qty) > 0) or abs(qty) > abs(flt(row.qty)) + 1e-9:
			frappe.throw(f"{row.item_name or row.item_code} 还能开 {flt(row.qty)}，这次要开 {qty}")
		row.qty = qty
		if line.get("rate") is not None:
			row.rate = row.price_list_rate = flt(line["rate"])
		kept.append(row)
	if wanted:
		frappe.throw("这几行已经开完票或不属于这张单：" + "、".join(str(key[1]) for key in wanted))
	customers = {frappe.db.get_value("Delivery Note" if field == "dn_detail" else "Sales Order", parent, "customer")
		for field, parent in parents}
	if len(customers) != 1:
		frappe.throw("几个来源不是同一个客户，不能开在一张销售单上")
	if not kept:
		frappe.throw("所选发货行已按扣重结清，没有剩余可开数量")
	target.set("items", kept)
	# 来源单的条款（如期初订单上的估价说明）不带到销售单上；要写条款由调用方在 doc 里给。
	# 不带税表：销售收入不拆增值税、含税整笔记（A1 第 2 条，总管 11-18 选 A），来源单上有税表也不带过来。
	target.update({"tc_name": "", "terms": "", "taxes_and_charges": ""})
	target.set("taxes", [])
	# 付款条件照留（客户／公司默认付款条件）；来源单抄来的付款计划是按来源单日期算的，清掉让它按这张销售单的日期重算到期日。
	target.update(dict(action.get("doc") or {}, ignore_pricing_rule=1, update_stock=0, due_date=None, payment_schedule=[]))
	target.bizhub_source_key = _fresh_key("Sales Invoice", target.get("bizhub_source_key"))
	if target.get("is_return") and not target.get("return_against"):
		# 退货：挂回原销售单＝退货发货单指回的原发货单开出的那张（原生没带上时按发货单补）
		originals = {frappe.db.get_value("Delivery Note", parent, "return_against") for field, parent in parents
			if field == "dn_detail"}
		found = {frappe.db.get_value("Sales Invoice Item", {"delivery_note": dn, "docstatus": 1}, "parent")
			for dn in originals if dn}
		found.discard(None)
		if len(found) == 1:
			target.return_against = found.pop()
	if target.get("is_return") and not target.get("return_against"):
		target.update_outstanding_for_self = 1   # 认不出原单：退货单自己记负欠款，不报错
	target.run_method("set_missing_values")
	target.run_method("calculate_taxes_and_totals")
	target.insert()
	target.submit()
	return target


PURCHASE_RECEIPT_LINKS = {
	"Purchase Invoice": ("purchase_invoice", "purchase_invoice_item"),
	"Purchase Order": ("purchase_order", "purchase_order_item"),
}


def _purchase_receipts(doctype, name):
	field, _row_field = PURCHASE_RECEIPT_LINKS[doctype]
	names = frappe.get_all("Purchase Receipt Item", filters={field: name, "docstatus": 1},
		pluck="parent", distinct=True)
	return [frappe.get_doc("Purchase Receipt", receipt) for receipt in sorted(names)]


def _copy_receipt_bundles(receipt):
	from erpnext.stock.serial_batch_bundle import SerialBatchCreation

	for row in receipt.items:
		for field, warehouse in (("serial_and_batch_bundle", row.warehouse),
				("rejected_serial_and_batch_bundle", row.get("rejected_warehouse"))):
			if not row.get(field):
				continue
			bundle = SerialBatchCreation({
				"item_code": row.item_code, "serial_and_batch_bundle": row.get(field),
				"warehouse": warehouse, "type_of_transaction": "Inward", "do_not_save": True,
				"posting_date": receipt.posting_date, "posting_time": receipt.posting_time,
			}).duplicate_package()
			bundle.voucher_detail_no = None
			bundle.insert()
			row.set(field, bundle.name)


def receipt_batch(row):
	"""Return a single original batch, preserving bundles with multiple batches."""
	if row.get("batch_no"):
		return row.get("batch_no")
	bundle = row.get("serial_and_batch_bundle")
	if bundle:
		batches = set(frappe.get_all("Serial and Batch Entry",
			filters={"parent": bundle}, pluck="batch_no"))
		if len(batches) == 1:
			return batches.pop()


def carry_receipt_row(before, after, *, copy_rate=True) -> None:
	"""Carry batch and serial identity only while the receipt's item stays the same."""
	if before.get("item_code") != after.get("item_code"):
		after.update({"use_serial_batch_fields": 0, "batch_no": None, "serial_no": None,
			"serial_and_batch_bundle": None, "rejected_serial_and_batch_bundle": None})
	else:
		batch = receipt_batch(before)
		serial = before.get("serial_no")
		bundle = before.get("serial_and_batch_bundle")
		if batch and bundle and not serial:
			serial = "\n".join(filter(None, frappe.get_all("Serial and Batch Entry",
				filters={"parent": bundle}, pluck="serial_no")))
		if batch or (before.get("use_serial_batch_fields") and serial):
			after.update({"use_serial_batch_fields": 1, "batch_no": batch, "serial_no": serial,
				"serial_and_batch_bundle": None})
		else:
			after.update({"serial_and_batch_bundle": bundle})
		after.update({"rejected_serial_and_batch_bundle": before.get("rejected_serial_and_batch_bundle")})
	if copy_rate:
		_receipt_row_rate(after)


def _receipt_row_rate(after):
	for child, field in (("Purchase Order Item", "purchase_order_item"), ("Purchase Invoice Item", "purchase_invoice_item")):
		if after.get(field):
			rate = frappe.db.get_value(child, after.get(field), "rate")
			if rate is not None:
				after.update({"rate": rate, "price_list_rate": rate})
			break


def _copy_purchase_receipt(receipt, old, changes):
	"""Read the live receipt and its bundles before cancellation can clear them."""
	field, row_field = PURCHASE_RECEIPT_LINKS[old.doctype]
	copy = frappe.copy_doc(receipt)
	copy.amended_from = receipt.name
	copy.bizhub_source_key = receipt.get("bizhub_source_key")
	copy.set_posting_time = 1
	for before, after in zip(receipt.items, copy.items):
		if before.get(field) == old.name:
			change = changes.get(before.get(row_field), {})
			# 应付先记、货后到的（#5278）：应付那行写的不是这样货，应付怎么改都只换挂的单号，货单上的货、数量、单价、批号不动
			after.flags.own_goods = next((row.item_code for row in old.items if row.name == before.get(row_field)), before.item_code) != before.item_code
			if not after.flags.own_goods:
				after.item_code = change.get("item_code", before.item_code)
		carry_receipt_row(before, after, copy_rate=False)
	_copy_receipt_bundles(copy)
	return copy


def _restore_purchase_receipt(copy, old, new):
	from bizhub_erp.money_common import _identity_of, _source_key

	field, row_field = PURCHASE_RECEIPT_LINKS[old.doctype]
	rows = {before.name: after for before, after in zip(old.items, new.items)}
	if all(row.get(field) == old.name for row in copy.items):
		copy.supplier = new.supplier
	for after in copy.items:
		if after.get(field) == old.name:
			row = rows[after.get(row_field)]
			after.update({field: new.name, row_field: row.name, **({} if after.flags.own_goods else {
				"item_code": row.item_code, "uom": row.uom, "conversion_factor": row.conversion_factor})})
		if not after.flags.own_goods:
			_receipt_row_rate(after)
	identity = _identity_of(copy.bizhub_source_key) or f"bizhub:procurement_money:receipt:{copy.amended_from}"
	key = _source_key({"source_key": identity}, "Purchase Receipt",
		{"from": copy.amended_from, "purchase": new.name, "purchase_key": new.get("bizhub_source_key")})
	copy.bizhub_source_key = _fresh_key("Purchase Receipt", key)
	_insert_amended(copy)
	copy.submit()


def _insert_amended(doc):
	"""插入作废＋修订出来的新单。ERPNext 插修订单时自带把原单附件再存一份，子目录里的原图会另复制成新文件
	（磁盘上多一份）；这里改成新单只挂原单附件的引用，指同一个文件。"""
	def link_attachments():
		for item in frappe.get_all("File", filters={"attached_to_doctype": doc.doctype, "attached_to_name": doc.amended_from},
				fields=["file_url", "file_name", "is_private", "folder", "content_hash", "file_size"]):
			attachment = frappe.get_doc({"doctype": "File", "file_url": item.file_url, "file_name": item.file_name,
				"attached_to_doctype": doc.doctype, "attached_to_name": doc.name, "is_private": item.is_private,
				"content_hash": item.content_hash, "file_size": item.file_size, "folder": item.folder or "Home/Attachments"})
			attachment.flags.copy_from_existing_file = True   # 同 _insert_attachment：只挂引用，不读出来另存
			attachment.insert(ignore_permissions=True)

	doc.copy_attachments_from_amended_from = link_attachments
	_prepare_voucher(doc)
	# 每行改自原单哪一行，照自带“修订”的写法带上，自带的修改记录才写得出改了哪一栏；不带就记成整行删了重加（#5098）。
	# 没带的（整张照抄、网页送来的）没增减行，按次序认。
	before = frappe.get_doc(doc.doctype, doc.amended_from)
	for table in doc.meta.get_table_fields():
		rows = before.get(table.fieldname) or (), doc.get(table.fieldname) or ()
		if len(rows[0]) == len(rows[1]) and not any(row.get("_amended_from") for row in rows[1]):
			for old, new in zip(*rows):
				new._amended_from = old.name
	doc.insert()
	doc.flags.rows_from = {row.name: row.get("_amended_from") for row in doc.get("items") or ()}   # 提交时从库里重读一遍，行上就没有这一栏了


def _vat_allocations(action: dict, execute: bool = False) -> bool:
	"""保留未改变的匹配行，只在税票自身保存并验证分配。"""
	from collections import Counter

	if action.get("doctype") != "VAT Invoice":
		frappe.throw("改分配只给增值税发票用")
	doc = frappe.get_doc("VAT Invoice", action["name"], for_update=execute)

	def key(row):
		return row.get("reference_doctype"), row.get("reference_name"), round(flt(row.get("allocated_amount")), 2)

	rows = action.get("allocations") or []
	wanted = Counter(key(row) for row in rows)
	if action.get("merge"):
		targets = {item[:2] for item in wanted}
		wanted.update(key(row) for row in doc.allocations if key(row)[:2] not in targets)
	current = Counter(key(row) for row in doc.allocations)
	if current == wanted:
		return True
	if execute:
		for row in list(doc.allocations):
			value = key(row)
			if wanted[value]:
				wanted[value] -= 1
			else:
				doc.remove(row)
		for (doctype, name, amount), count in wanted.items():
			for _ in range(count):
				doc.append("allocations", {"reference_doctype": doctype, "reference_name": name, "allocated_amount": amount})
		doc.save()
	return False


VAT_FACE_FIELDS = ("item_code", "printed_item_name", "weight_g", "line_net_amount", "line_tax_amount", "receipt_no", "rt_line")


def vat_face_rows(rows) -> list:
	# 行可能是请求里的字典，也可能是单据上的子表行：一律用 get 取
	return [tuple(round(flt(row.get(field)), 6) if field in ("weight_g", "line_net_amount", "line_tax_amount")
		else str(row.get(field) or "") for field in VAT_FACE_FIELDS) for row in rows or []]


def _vat_face_lines(action: dict, execute: bool = False) -> bool:
	"""改一张增值税发票的整份票面货品行（提交后可改，同分配行）。``execute=False`` 只判断是不是已经是这样。"""
	if action.get("doctype") != "VAT Invoice":
		frappe.throw("改票面行只给增值税发票用")
	doc = frappe.get_doc("VAT Invoice", action["name"])
	rows = [{field: row.get(field) for field in VAT_FACE_FIELDS if row.get(field) not in (None, "")}
		for row in action.get("face_lines") or []]
	same = vat_face_rows(doc.face_lines) == vat_face_rows(rows)
	if execute and not same:
		doc.set("face_lines", rows)
		doc.save()
	return same


def _comment(action: dict, created: dict, created_docs: dict | None = None, execute: bool = False) -> bool:
	"""时间线记一句；同一张单同样文字已记过就不再记。``execute=False`` 只判断记过没有。"""
	name = _resolve(action["name"], created, created_docs)
	note = re.sub(r"\$(s\d+)\b", lambda ref: created.get(ref[1], ref[0]), str(action.get("note") or "").strip())   # 挂到同一次刚开的单上，写它的单号
	if not note:
		return True
	if str(name).startswith("$") or not frappe.db.exists(action["doctype"], name):
		if execute:
			frappe.throw("要记备注的单不存在 " + str(name))
		return False
	return _timeline_note(action["doctype"], name, note, execute=execute)


_MARKDOWN_ACTIVE = re.compile(r"([\\`*_])")
_TIMELINE_TAG = re.compile(r"""(</?[a-zA-Z][\w:-]*(?=[\s/>])(?:[^<>"']|"[^"]*"|'[^']*')*>)""")


def markdown_safe(note: str) -> str:
	"""标签属性可带原始 JSON；Markdown 转义只用于人看的正文。"""
	parts = _TIMELINE_TAG.split(note)
	parts[::2] = [_MARKDOWN_ACTIVE.sub(r"\\\1", text) for text in parts[::2]]
	return "".join(parts)


def _timeline_note(doctype: str, name: str, note: str, *, execute: bool) -> bool:
	"""时间线记一句（记过就不再记）。时间线按 markdown 显示评论（get_docinfo 里 frappe.utils.markdown），规格里的“*”
	会被吃掉、排成斜体（“9*9*5”显示成斜体的“995”）：存之前把 markdown 的格式字符转义，人看到的就是原文。
	同一张单上已有没转义的旧版（转义前写的）就原地改成转义后的，不再加一条。返回“已经记好了”。"""
	stored = markdown_safe(note)
	filters = {"reference_doctype": doctype, "reference_name": name, "comment_type": "Comment"}
	if frappe.db.exists("Comment", {**filters, "content": stored}):
		return True
	previous = {note, _MARKDOWN_ACTIVE.sub(r"\\\1", note)}
	previous.discard(stored)
	old = previous and frappe.db.get_value("Comment", {**filters, "content": ["in", sorted(previous)]}, "name")
	if execute:
		if old:
			frappe.db.set_value("Comment", old, "content", stored)
		else:
			said = frappe.flags.updater_reference or {}   # 老板不在待办下说的话：修改记录先指好了这条留言的名字（``said_by``），头一句用它
			frappe.get_doc({**filters, "doctype": "Comment", "comment_email": frappe.session.user, "content": stored}).insert(ignore_permissions=True,
				set_name=said["docname"] if said.get("doctype") == "Comment" and not frappe.db.exists("Comment", said["docname"]) else None)
	return False


def _active_by_key(doctype: str, key: str) -> str | None:
	"""这个来源键现在的有效单：键本身，或作废后照原样重建时加了 ``~n`` 的那张（和后端 ``base_key`` 同一认法）。"""
	name = frappe.db.get_value(doctype, {"bizhub_source_key": key, "docstatus": 1}, "name")
	if name:
		return name
	for row in frappe.get_all(doctype, filters={"bizhub_source_key": ["like", f"{key}~%"], "docstatus": 1},
			fields=["name", "bizhub_source_key"]):
		if row.bizhub_source_key.split("~", 1)[0] == key:
			return row.name
	return None


def _fresh_key(doctype: str, key: str | None) -> str | None:
	"""来源键已被作废的单占着（唯一约束）：照后端 ``_fresh_key`` 的写法加 ``~n`` 另起，作废后照原样再建能建出来。"""
	if not key or not frappe.db.exists(doctype, {"bizhub_source_key": key}):
		return key
	if frappe.db.exists(doctype, {"bizhub_source_key": key, "docstatus": ["!=", 2]}):
		return key        # 占着的是有效单（或草稿）：不另起，照旧让唯一约束拦，免得造出重复单
	n = 1
	while frappe.db.exists(doctype, {"bizhub_source_key": f"{key}~{n}"}):
		n += 1
	return f"{key}~{n}"
