"""“定制”里官方没有现成口的三样：把定制目录交给外面的 AI，单独读存“写给助手的规矩”，
外面的 AI 用本人账号登录时只许跳回本人电脑。

别的（开关、菜单、助手、改过什么）都用官方接口，写法在 ``skills/customize/SKILL.md``。
为什么规矩要单开：它和自动生成的公司数据地图同在系统设置“给 AI 的说明”一栏，官方只能整栏存，
两万多字让外面的 AI 原样抄一遍再存，容易抄错、抄丢。这里只换规矩那一块；谁能改、改动记录、
防互相覆盖都还是官方保存判的。页面、总管出的卡也走这里，两段的记号只在目录里写一次。
"""

import json
from copy import deepcopy
from difflib import get_close_matches
from urllib.parse import urlsplit

import frappe
from frappe import _
from frappe.integrations.oauth2 import register_client as official_register_client
from frappe.utils.caching import request_cache

from bizhub_erp.api import _require_staff

SETTINGS = "System Settings"
MAX_CHARS = 8000


@frappe.whitelist(methods=["GET"])
def catalog() -> dict:
	"""能改的每一项叫什么、落在哪张单哪一栏、改了会怎样。"""
	_require_staff()
	found = _catalog()
	# 企业应用有自己的出厂菜单时，沿用最后安装的那份。
	found["menu"]["sidebar"] = frappe.get_hooks("bizhub_menu")[-1]
	return found


@request_cache
def _catalog():
	with open(frappe.get_app_source_path("bizhub_erp", "skills", "customize", "catalog.json"), encoding="utf-8") as file:
		return json.load(file)


def page_issue(view, company):
	"""安装器只取核对结果，原配置还要用于后续试装和切换。"""
	return prepare_page(deepcopy(view), company)


def prepare_page(view, company):
	"""按登录账号给页面副本补齐列表列定义，失败返回原因。"""
	from frappe.desk.query_report import get_report_doc
	from frappe.model import get_permitted_fields, std_fields

	from bizhub_erp.cost_access import _hidden

	if not company or not company.strip():
		return "请先选择公司"
	policy = _catalog()["pages"]
	for src in view["sources"]:
		dt, filters = src["doctype"], src["filters"]
		if not frappe.db.exists("DocType", dt, cache=True) or not frappe.has_permission(dt, "read"):
			return f"{dt} 不存在或没有查看权"
		src["company_currency"] = frappe.get_cached_value("Company", company, "default_currency")
		if src["kind"] == "report":
			shown = len(frappe.local.message_log)
			try:
				get_report_doc(src["report_name"])
			except (frappe.DoesNotExistError, frappe.PermissionError, frappe.ValidationError):
				del frappe.local.message_log[shown:]  # 登录响应不能带出受限报表名。
				return f"{src['report_name']} 不存在、已停用或没有查看权"
		else:
			meta = frappe.get_meta(dt)
			field = meta.get_field("company")
			if not field or field.fieldtype != "Link" or field.options != "Company" or field.is_virtual:
				return f"{dt} 无法直接归到本公司，请用按公司或仓库归属筛选的明细报表"
			if error := page_columns(view, src, {f.get("fieldname"): f for f in (*std_fields, *meta.fields)}):
				return error
		# 报表入口默认补公司；列表必须自己给。两者都不能覆盖成别家公司。
		if filters.get("company", "$company" if src["kind"] == "report" else None) != "$company":
			return f"{dt} 公司筛选要填 $company"
		fields = set(filters).union(src.get("fields", ()), (src[k] for k in ("group", "date", "status", "document") if src.get(k)))
		fields.update(c["field"] for c in view["columns"] if c["source"] == src["id"])
		if src["kind"] == "list" and (missing := fields - set(get_permitted_fields(dt, ignore_virtual=True))):
			return f"{dt} 栏名不存在或没有查看权：{'、'.join(sorted(missing))}"
		# 有些站点没提高估价栏的权限级别，仍须有原成本报表允许的岗位。
		if fields.intersection(policy["cost_fields"]) and (
			src["kind"] == "list" or _hidden() or set(frappe.get_roles()).isdisjoint(policy["cost_roles"])
		):
			return f"{dt} 的成本、毛利或库存占款只能由有成本权限的人通过限权报表查看"


def page_columns(view, src, fields):
	"""报表在试装时用实际返回列，登录时不预跑报表。"""
	from frappe.model import get_permitted_fields, no_value_fields

	grouped = view["layout"] in ("卡片看板", "工作台", "按月统计", "大屏")
	if fields.get(src["date"], {}).get("fieldtype") not in ("Date", "Datetime"):
		return f"{src['title']} 的 date 请换成日期栏，当前填了 {src['date']}"
	for col in view["columns"]:
		if col["source"] != src["id"]:
			continue
		key = col["field"]
		if key not in fields:
			visible = set(fields) if src["kind"] == "report" else set(fields).intersection(get_permitted_fields(src["doctype"], ignore_virtual=True))
			near = get_close_matches(key, visible.difference(_catalog()["pages"]["cost_fields"], {None}))
			return f"{src['title']} 找不到栏名 {key}" + "".join(f" · {k}（{_(fields[k].get('label') or k, lang='zh')}）" for k in near)
		kind, ref = fields[key].get("fieldtype"), fields[key].get("options")
		if not kind or kind == "Password" or kind in no_value_fields:
			return f"{key} 不能作为显示栏"
		col["fieldtype"] = kind
		if kind in ("Currency", "Link", "Dynamic Link") and (ref or key == "name"):
			col["options"] = ref or src["doctype"]
			if kind != "Link" and src["kind"] == "list" and ref in fields and ref not in src["fields"]:
				src["fields"].append(ref)
		if kind in ("Date", "Datetime"):
			if (grouped or col.get("aggregate")) and col.get("aggregate") not in ("最近一次", "最早一次"):
				return f"{key} 的 aggregate 请选择最近一次或最早一次"
		elif grouped and kind not in ("Currency", "Float", "Int", "Long Int"):
			return f"{key} 不能归并，请改用台账逐单查看"
		elif col.get("aggregate"):
			return f"{key} 不是日期栏，请去掉 aggregate"


@frappe.whitelist(methods=["GET"])
def read_rules() -> dict:
	"""现在的规矩，一行一条；``modified`` 存的时候带回来。"""
	_require_staff()
	text = frappe.db.get_single_value(SETTINGS, "agent_instructions") or ""
	return {"rules": _split(text)[1], "modified": str(frappe.db.get_single_value(SETTINGS, "modified") or "")}


@frappe.whitelist(methods=["POST"])
def save_rules(rules: list[str], modified: str) -> dict:
	"""整份换掉规矩。没有系统设置写权的由官方拒绝；``modified`` 不是刚读到的那个，也由官方拦下。"""
	lines = [line.strip() for line in rules if line.strip()]
	if any(mark in line for line in lines for mark in ("<", ">", "\n", "```", "{{", "}}")):
		frappe.throw(_("规矩一行一条，用平常说话的写法，不要放尖括号和代码。"))
	if sum(map(len, lines)) > MAX_CHARS:
		frappe.throw(_("规矩太长了，合起来不能超过 {0} 个字。").format(MAX_CHARS))
	doc = frappe.get_doc(SETTINGS)
	marks = catalog()["rules"]
	before, _old, after = _split(doc.agent_instructions or "")
	block = "\n".join([marks["begin"], *lines, marks["end"]]) if lines else ""
	doc.agent_instructions = "\n\n".join(part for part in (before, block, after) if part)
	doc.modified = modified
	doc.save()
	return read_rules()


def _split(text: str) -> tuple[str, list[str], str]:
	"""（规矩前面的、规矩、规矩后面的）。"""
	marks = catalog()["rules"]
	before, found, rest = text.partition(marks["begin"])
	if found:
		own, _end, after = rest.partition(marks["end"])
	else:
		# 有人在账本后台直接写、没带记号的：自动生成那段以外的都算规矩，下次存时补上记号。
		above, start, rest = text.partition(marks["map_begin"])
		generated, end, below = rest.partition(marks["map_end"])
		before, own, after = start + generated + end, above + "\n" + below, ""
	return before.strip(), [line.strip() for line in own.splitlines() if line.strip()], after.strip()


from bizhub_erp.outbound_notify import person_status, read_messages, save_messages, start_person, try_message, verify_person  # noqa: F401


def only_back_to_own_computer(doc, _method=None):
	"""外面的 AI 用本人账号登录：点“允许”以后只许跳回本人电脑。

	为什么：官方自助登记谁都能登，https 什么网址都收；“允许”那页只写对方自报的名字，不写会跳到哪。
	外人起名“WorkBuddy”、发个链接骗用户点一下，就拿走他的全部权限。管理员手工加的也一样拦，不留口子。

	不接 Claude 客户端，其余客户端保留。名字是对方自报的，挡正常用的，挡不住冒名的。"""
	if "claude" in (doc.app_name or "").lower():
		frappe.throw(_("这套系统不接 Claude，请换别的 AI 来连，比如 WorkBuddy、Codex"))
	for uri in f"{doc.redirect_uris or ''} {doc.default_redirect_uri or ''}".split():
		# 浏览器把反斜杠当斜杠，照它的读法认主机名。
		where = urlsplit(uri.replace("\\", "/"))
		if where.scheme not in ("http", "https") or where.hostname not in ("localhost", "127.0.0.1", "::1"):
			frappe.throw(_("只能登记跳回本人电脑的程序（localhost、127.0.0.1），这个地址不行：{0}").format(frappe.utils.escape_html(uri)))


@frappe.whitelist(allow_guest=True, methods=["POST"])
def register_client():
	"""官方自助登记照旧，只把“跳回地址不收”的错误名换成规范里那个（RFC 7591 3.2.2）。

	为什么：WorkBuddy 桌面版先登记自己的程序地址（workbuddy://），听懂“跳回地址不收”才会自己改用
	127.0.0.1 再来；官方回的是 invalid_client_metadata，它听不懂就直接失败。收哪些地址没有变。官方改对了就删掉这个。"""
	answer = official_register_client()
	if answer.status_code == 400 and "redirect_uris" in answer.get_data(as_text=True):
		answer.data = frappe.as_json({**answer.get_json(), "error": "invalid_redirect_uri"})
	return answer
