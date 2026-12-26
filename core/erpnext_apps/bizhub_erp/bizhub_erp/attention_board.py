"""异常和关注工作台：开着的带编号待办（ToDo）按编号并成一件，认模块、类别，并上值班台已关的副本，
去掉值班台已接手的待审，再看待办下的评论认“在问你”“值班台在办”，分到 要你处理／值班台在办／异常／关注 四栏。

为什么在这里：页面取数合同（所有者 12-12，原话见 owner-decisions 第一节“页面取数合同”）要求页面上的数总管也能照样取到，
算法不许只写在网页里。原来这套归并只在网页 ``frontend/src/erpnext/attention.ts``（``groupTodos``、``useAttentionBoard``、
``askingOf``、``dutyWorkOf``、``attentionTabOf``）里，这里照它一条一条搬过来，页面和总管读同一张报表“Attention Board”。

只回结构（编号、模块、类别、分栏、在问的那条、值班台在办的状态和时间、各份待办原样），标题和原因仍由页面从第一份待办的说明里拆，
显示文字不经过两套解析（#4271 摸底）。“要你处理”按站点所有者角色认（不随谁在看变），“值班台在办”的领取租约按服务器当前时间认，
租约到期时间一并回给页面，页面到点自己改判，不用重读。读单故障那一路在后台工作队列、不在账本里，报表不管，页面照旧叠上去。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape, unescape
import json
import re

import frappe

TODO_FIELDS = [
    "name", "bizhub_todo_key", "status", "description", "priority", "reference_type", "reference_name",
    "allocated_to", "date", "creation", "modified", "bizhub_attention_since", "bizhub_watch_reason", "_user_tags",
]
OPEN_LIMIT = 5000
COMMENT_LIMIT = 2000
KINDS = ("异常", "关注", "待审")
TAB_LABELS = {"todo": "要你处理", "duty": "值班台在办", "anomaly": "异常", "watch": "关注"}
OTHER_MODULE = "__other__"
# 和值班台同一口径：领取后 30 分钟内有进展才算还在办；同一份待办在最近一次实质进展之后领了 3 次没推进就算停住。
DUTY_LEASE = timedelta(minutes=30)
DUTY_STALL_LIMIT = 3
DUTY_EVENT_KINDS = {"wechat_review", "mail_review", "wechat_technical_failure", "mail_technical_failure"}

# 网页里的正则 \b 只认英文字母数字，Python 默认连汉字也算字，所以一律带 re.ASCII。
_EVENT_MARK = re.compile(r'data-bizhub-duty-event="([^"]*)"')
_DUTY_MARK = re.compile(r'data-bizhub-duty="([^"]*)"')
_HELD_MARK = re.compile(r"data-bizhub-held")  # 老板把这件交给某个人、或收回自己办（下面的 hand_over 记的）
_BREAK = re.compile(r"<br\s*/?>", re.I)
_BLOCK_END = re.compile(r"</(p|div|li)>", re.I)
_TAG = re.compile(r"<[^>]*>")
_UNESCAPE_MD = re.compile(r"\\([\\`*_])")
_DUTY_SOURCE_KEY = re.compile(r"^duty:(wechat|mail):\d+$", re.A)
_REVIEW_REF = re.compile(r"\b(wechat|mail)-review:((?:\d+:)*\d+)\b", re.A)
_MAIL_ROUND = re.compile(r"^mail-review:\d+:(\d+)$", re.A)
_REVIEW_SOURCE = re.compile(r"^(?:(?:wechat|mail)-review|expense-claim):", re.A)
_SOURCE_NUMBER = re.compile(r"^[1-9]\d*$", re.A)
_FIELD_PREFIX = re.compile(r"^(对象|事项|原因|说明|处理意见|结果|来源|关闭原因|原备注) *: *", re.M)
_OWNER_PREFIX = re.compile(r"^[^：]{1,12}：")
_TZ_SUFFIX = re.compile(r"(?:Z|[+-]\d\d:\d\d)$")


def _pack():
	return frappe.conf.get("bizhub_profile_pack") or {}


def plain_text(html) -> str:
	"""和网页 ``plainText`` 同一写法：换行标记变换行，去标签、还原实体，每行去空白、丢空行。"""
	text = _BLOCK_END.sub("\n", _BREAK.sub("\n", str(html or "")))
	text = unescape(_TAG.sub("", text))
	return "\n".join(line.strip() for line in text.split("\n") if line.strip())


def marked_json(content, marker):
	match = marker.search(str(content or ""))
	if not match:
		return None
	raw = unescape(match.group(1) or "")
	for candidate in (raw, _UNESCAPE_MD.sub(r"\1", raw)):
		try:
			value = json.loads(candidate)
		except ValueError:
			continue
		return value if isinstance(value, dict) else None
	return None


def _event(row):
	return marked_json(row.get("description"), _EVENT_MARK)


def _source_number(value):
	if isinstance(value, bool) or not isinstance(value, (int, str)):
		return None
	digits = str(value)
	return int(digits) if _SOURCE_NUMBER.match(digits) and int(digits) <= 2**53 - 1 else None


def _review_key(event) -> str:
	event = event or {}
	if event.get("event_kind") == "wechat_review" and _source_number(event.get("object_id")):
		return f"wechat-review:pending:{event['object_id']}"
	round_ = _MAIL_ROUND.match(str(event.get("event_key") or ""))
	return f"mail-review:pending:{round_.group(1)}" if round_ else ""


def _modules():
	return _pack().get("attentionModules") or []


def module_of_scope(scope):
	return next((module["key"] for module in _modules() if scope in (module.get("scopes") or [])), OTHER_MODULE)


def rule_label(scope, code) -> str:
	groups = _pack().get("nativeAttention") or {}
	module = next((item for item in _modules() if scope in (item.get("scopes") or [])), None)
	for group in [scope, *((module or {}).get("scopes") or []), *groups]:
		rule = ((groups.get(group) or {}).get("rules") or {}).get(code) or {}
		if rule.get("label"):
			return rule["label"]
	return ""


def parse_todo_key(key):
	scope, *rest = key.split(":")
	if len(rest) < 2:
		short = ((_pack().get("nativeAttention") or {}).get(scope) or {}).get("shortKeyRule") or (
			"resident_attention" if scope.endswith("-watch") else ""
		)
		return scope, short, rest[0] if rest else ""
	return scope, rest[0], ":".join(rest[1:])


def _kind(rows, scope, code):
	"""待办自带标签上的“异常／关注／待审”先说了算；没打标签的按企业包的待办分类登记（和扩展包建待办打标签同一认法）。"""
	for row in rows:
		tags = [tag.strip() for tag in str(row.get("_user_tags") or "").split(",")]
		found = next((kind for kind in KINDS if kind in tags), None)
		if found:
			return found
	kinds = _pack().get("todoKinds") or {}
	fallback = kinds.get(f"{scope}:{code}") or kinds.get(scope)
	return fallback if fallback in KINDS else "异常"


def _return_reason(description) -> bool:
	"""退货案的“待办事项”一行：有它就是值班台可直接办的待审。"""
	text = _FIELD_PREFIX.sub(lambda match: f"{match.group(1)}：", plain_text(description))
	for line in text.split("\n"):
		index = line.find("：")
		if 0 < index <= 8 and line[:index].strip() == "待办事项" and line[index + 1:].strip():
			return True
	return False


def _str(value) -> str:
	return "" if value is None else str(value)


def group_todos(rows):
	"""同一编号的几份并成一件（网页 ``groupTodos`` 的结构部分）。"""
	groups: dict[str, list] = {}
	for row in rows:
		groups.setdefault(row["bizhub_todo_key"], []).append(row)
	modules = {module["key"] for module in _modules()}
	items = []
	for key, copies in groups.items():
		scope, code, subject = parse_todo_key(key)
		first = copies[0]
		event = _event(first) or {}
		event_kind = _str(event.get("event_kind") or "")
		technical = event_kind.endswith("_technical_failure")
		kind = _kind(copies, scope, code)
		return_ready = scope == "sales-return-case" and kind == "待审" and _return_reason(first.get("description"))
		watch_reason = next((copy["bizhub_watch_reason"] for copy in copies if copy.get("bizhub_watch_reason")), "")
		event_module = event_kind.split("_")[0]
		items.append({
			"key": key, "scope": scope, "code": code, "subject": subject,
			"module": event_module if technical and event_module in modules else module_of_scope(scope),
			"rule_label": rule_label(scope, code), "kind": kind,
			"watched": bool(watch_reason) or kind == "关注",
			"duty_ready": not watch_reason and (event_kind in DUTY_EVENT_KINDS or return_ready),
			"review": not watch_reason and not return_ready and (kind == "待审" or event_kind in ("wechat_review", "mail_review")),
			"technical": technical, "watch_reason": watch_reason,
			"since": sorted(_str(copy.get("bizhub_attention_since") or copy["creation"]) for copy in copies)[0],
			"modified": sorted(_str(copy["modified"]) for copy in copies)[-1],
			"status": first["status"], "reference_type": first.get("reference_type"),
			"reference_name": first.get("reference_name"),
			"event_key": _str(event.get("event_key") or ""), "rows": copies,
		})
	return sorted(items, key=lambda item: item["since"], reverse=True)


def related_todo_keys(item):
	keys = {row["bizhub_todo_key"] for row in item["rows"]}
	for row in item["rows"]:
		for match in _REVIEW_REF.finditer(str(row.get("description") or "")):
			keys.add(f"{match.group(1)}-review:pending:{match.group(2).split(':')[-1]}")
		event = _event(row)
		review = _review_key(event)
		if review:
			keys.add(review)
		owner_keys = (event or {}).get("owner_todo_keys")
		if isinstance(owner_keys, list):
			keys.update(key for key in owner_keys if isinstance(key, str))
	return sorted(keys)


def parse_comment(row, owner):
	content = str(row.get("content") or "")
	text = plain_text(content)
	author = str(row.get("comment_email") or "")
	base = {"todo": row["reference_name"], "at": _str(row["creation"]), "author": author}
	if _DUTY_MARK.search(content):
		meta = marked_json(content, _DUTY_MARK)
		if meta is None:
			return None
		body = meta["text"] if isinstance(meta.get("text"), str) else _OWNER_PREFIX.sub("", text, count=1)
		return {**base, "tag": _str(meta.get("t")), "meta": meta, "text": body}
	if author in owner and _HELD_MARK.search(content):
		return {**base, "tag": "held", "meta": {}, "text": text}
	if author in owner and text:
		return {**base, "tag": "owner", "meta": {"t": "owner"}, "text": text}
	return None


def _timeline(item, comments, sources):
	names = {row["name"] for row in item["rows"]}
	since = item["since"].replace("T", " ")[:19]
	picked = []
	for comment in comments:
		meta = comment["meta"]
		event = (meta.get("event") or {}).get("event_key") if isinstance(meta.get("event"), dict) else None
		event = event or meta.get("event_key")
		if item["event_key"] and event and item["event_key"] != event:
			continue
		if (comment["todo"] in names and comment["at"].replace("T", " ")[:19] >= since) or (
			comment["tag"] == "owner" and comment["todo"] in (sources or ())
		):
			picked.append(comment)
	picked.sort(key=lambda comment: comment["at"])
	# 老板交给了某个人、或收回自己办：值班台前面问的、他前面答的都翻篇，按“等这个人点”重新算，不再说值班台在办。
	return picked[max((index + 1 for index, comment in enumerate(picked) if comment["tag"] == "held"), default=0):]


def _stall(timeline):
	attempts: dict[str, dict] = {}
	count, paused_at = 0, ""
	for comment in reversed(timeline):
		if comment["meta"].get("stalled") is True:
			count = max(count, DUTY_STALL_LIMIT)
			paused_at = paused_at or comment["at"]
		if comment["tag"] in ("note", "ask", "result", "owner"):
			break
		if comment["tag"] != "claim":
			continue
		run = attempts.setdefault(comment["todo"], {"count": 0, "latest": comment["at"]})
		run["count"] += 1
		count = max(count, run["count"])
		if run["count"] == DUTY_STALL_LIMIT and not paused_at:
			paused_at = run["latest"]
	return count, paused_at


def reply_todo(item, owner) -> str:
	opened = [row for row in item["rows"] if row["status"] == "Open"]
	mine = next((row for row in opened if row.get("allocated_to") in owner), None) or (opened[0] if opened else None)
	return mine["name"] if mine else ""


def asking_of(item, comments, owner, sources):
	timeline = _timeline(item, comments, sources)
	ask = next((comment for comment in reversed(timeline) if comment["tag"] == "ask"), None)
	if not ask:
		return None
	if any(comment["tag"] in ("owner", "result") for comment in timeline if comment["at"] > ask["at"]):
		return None
	suggestions = ask["meta"].get("suggestions")
	return {
		"question": _str(ask["meta"].get("question") or ask["text"] or ""),
		"suggestions": [str(value) for value in suggestions if value] if isinstance(suggestions, list) else [],
		"at": ask["at"], "todo": reply_todo(item, owner) or ask["todo"],
	}


def _instant(value):
	text = str(value or "")
	if not _TZ_SUFFIX.search(text):
		text += "Z"
	try:
		instant = datetime.fromisoformat(text.replace("Z", "+00:00"))
	except ValueError:
		return None
	return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def duty_work_of(item, comments, sources, now):
	"""值班台在办的状态（网页 ``dutyWorkOf``）。文字回原话，页面照旧写成人话；技术故障的文字由页面用这件事的原因填。
	领取租约还有效时另回到期时间 ``until`` 和到期后的状态 ``after``，页面到点改判。"""
	if item["status"] != "Open":
		return None
	timeline = _timeline(item, comments, sources)
	_, paused_at = _stall(timeline)
	if paused_at:
		return {"state": "paused", "text": "值班台连续尝试未推进，已暂停重领。", "at": paused_at}
	latest = list(reversed(timeline))
	result = next((comment for comment in latest if comment["tag"] == "result"), None)
	reply = next((comment for comment in latest if comment["tag"] == "owner"), None)
	instructed = bool(reply and (not result or reply["at"] > result["at"]))
	technical = {"state": "technical", "text": "", "at": item["since"]}
	if item["technical"] and (result or {}).get("meta", {}).get("outcome") != "dev":
		return technical
	if result and not instructed:
		if result["meta"].get("outcome") != "dev":
			return None
		work = {"state": "dev", "text": _str(result["meta"].get("summary") or result["text"] or ""), "at": result["at"]}
		if result["meta"].get("handoff_label"):
			work["handoff_label"] = str(result["meta"]["handoff_label"])
		return work
	if item["watched"] and not instructed:
		return None
	if item["technical"]:
		return technical
	last_claim = next((comment for comment in latest if comment["tag"] == "claim"), None)
	after = {"state": "working", "text": "已提交，等待值班台接手", "at": reply["at"]} if (
		reply and instructed and (not last_claim or reply["at"] > last_claim["at"])
	) else None
	mark = next((comment for comment in latest if comment["tag"] in ("claim", "release", "ask", "result")), None)
	if mark and mark["tag"] == "claim":
		touch = next((comment for comment in latest if comment["tag"] in ("note", "rerun")
					  and comment["meta"].get("claim") == mark["meta"].get("id") and comment["at"] >= mark["at"]), None) or mark
		instant = _instant(touch["meta"].get("at"))
		if instant and now - instant < DUTY_LEASE:
			until = (instant + DUTY_LEASE).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
			return {"state": "working", "text": "" if touch is mark else touch["text"], "at": mark["at"],
					"until": until, "after": after}
	return after


def tab_of(item, work, asking, handled, with_todo=True):
	"""分到哪一栏（网页 ``attentionTabOf``）：在问你的进“要你处理”，读单故障、停住的进“异常”，交开发的异常进“异常”，
	值班台领在手上的和待核对的单进“值班台在办”（所有者 12-09），其余按分类分关注、异常。

	本身是关注的（标签“关注”或转过关注），值班台交了开发仍留在“关注”。"""
	if handled:
		return None
	if asking:
		return "todo" if with_todo else None
	state = (work or {}).get("state")
	if item["technical"] or state == "paused" or (state == "dev" and not item["watched"]):
		return "anomaly"
	if (work or {}).get("state") == "working":
		return "duty" if with_todo else None
	if item["watched"]:
		return "watch"
	if item["review"]:
		return ("todo" if item.get("waiting") else "duty") if with_todo else None
	return "anomaly"


def _rows(doctype, fields, filters, order_by, limit):
	rows = frappe.get_list(doctype, fields=fields, filters=filters, order_by=order_by, limit_page_length=limit)
	for row in rows:
		for field in ("creation", "modified", "date", "bizhub_attention_since"):
			if row.get(field) is not None:
				row[field] = str(row[field])
	return rows


# 所有者账号按站点里分配了这个角色的人认（后台同名配置 ERPNEXT_OWNER_ROLE 的默认值），不按当前登录人认。
OWNER_ROLE = "BizHub 所有者"


def owner_users():
	"""所有者是谁：站点里分配了所有者角色、还在用的账号。为什么不认当前登录人：总管服务号、电视号来读时，
	所有者已经回过的话也该算“已回话”，同一件事不能因为谁在看而一会儿在问你、一会儿不在（12-19 体检 P1-11，
	所有者 12-01“三处统一读原生待办同一口径”）。站点没分配这个角色（通用试用站）才退回当前登录人。"""
	users = frappe.get_all("Has Role", filters={"role": OWNER_ROLE, "parenttype": "User"}, pluck="parent")
	enabled = set(frappe.get_all("User", filters={"name": ["in", users], "enabled": 1}, pluck="name")) if users else set()
	return enabled or {frappe.session.user}


# 待审只派给老板、财务或值班台，认出值班台就够（企业站、通用站角色名不同），不用另抄一份程序账号名单。
_DUTY_ROLES = ("BizHub 值班台", "BizHub 任务服务")


def _assigned_to_person(rows, owner):
	"""这件待审派给了人，不是派给值班台。先认所有者：老板本人也可能兼着值班角色。"""
	users = {row["allocated_to"] for row in rows if row["status"] == "Open" and row.get("allocated_to")}
	return bool(users & owner) or bool(users - set(frappe.get_all("Has Role", filters={
		"parent": ["in", sorted(users)], "parenttype": "User", "role": ["in", _DUTY_ROLES]}, pluck="parent")))


@frappe.whitelist()
def hand_over(todo: str, to: str, words: str, held: bool = False) -> str:
	"""老板把一件待办连同他的话交给 ``to``（收回来就是交给他自己），按点的人本人的权限一次办完；网页按钮、总管确认卡同一处。

	官方“分派”会另开一条待办，这里要改派原来那条（来回说的话都挂在上面），它顺手共享来件那一步就得自己补：邮件只有
	绑了那个邮箱的人看得到，不共享，接手的人连是哪封都不知道（#4823）。``held``：不是说给值班台的话，只记交给了谁。"""
	from frappe.desk.form.utils import add_comment
	from frappe.share import add as share

	user = frappe.session.user
	if user != "Administrator" and user not in owner_users():
		frappe.throw("只有老板能把事交出去", frappe.PermissionError)
	doc = frappe.get_doc("ToDo", todo, for_update=True)
	if doc.status != "Open":
		frappe.throw("这件事已经关了，请刷新后再看")
	content = escape(words.strip()).replace("\n", "<br>")
	last = frappe.get_all("Comment", filters={"reference_doctype": "ToDo", "reference_name": todo, "comment_type": "Comment"},
		fields=["name", "content"], order_by="creation desc, name desc", limit=1)
	if doc.allocated_to == to and last and plain_text(last[0].content) == plain_text(content):
		return last[0].name  # 连点两下、两个窗口都点了，不重复记
	if to != user and doc.reference_type == "Communication" and frappe.db.get_value(
			"Communication", doc.reference_name, "communication_medium") == "Email":
		share("Communication", doc.reference_name, to, read=1, write=1)
	said = add_comment("ToDo", todo, f'<p data-bizhub-held="1">{content}</p>' if held else content, user, user)
	if doc.allocated_to != to:
		doc.allocated_to = to
		doc.save()
	return said.name


def board(require_reference=False, *, owner=None, now=None):
	owner = owner if owner is not None else owner_users()
	if isinstance(owner, str):
		owner = {owner}
	now = now or datetime.now(timezone.utc)
	scope = {"reference_type": ["is", "set"], "reference_name": ["is", "set"]} if require_reference else {}
	opened = _rows("ToDo", TODO_FIELDS, {"status": "Open", "bizhub_todo_key": ["is", "set"], **scope},
				   "modified desc", OPEN_LIMIT)
	task_keys = sorted({row["bizhub_todo_key"] for row in opened if row["bizhub_todo_key"].startswith("duty:")})
	closed = _rows("ToDo", TODO_FIELDS, {"status": "Closed", "bizhub_todo_key": ["in", task_keys], **scope},
				   None, OPEN_LIMIT) if task_keys else []
	names = list(dict.fromkeys(row["name"] for row in [*opened, *closed]))
	comment_rows = list(reversed(_rows(
		"Comment", ["name", "content", "comment_email", "creation", "reference_name"],
		{"reference_doctype": "ToDo", "comment_type": "Comment", "reference_name": ["in", names]},
		"creation desc, name desc", COMMENT_LIMIT,
	))) if names else []
	raw = group_todos(opened)
	keys = {item["key"] for item in raw}
	canonical = {item["event_key"] for item in raw if item["event_key"] and not _DUTY_SOURCE_KEY.match(item["key"])}
	items = []
	for item in raw:
		if item["event_key"] and item["event_key"] in canonical and _DUTY_SOURCE_KEY.match(item["key"]):
			continue
		review = _review_key(_event(item["rows"][0])) if item["scope"] == "duty" and item["rows"] else ""
		if review and review not in keys:
			continue
		item["rows"] = [*item["rows"], *(row for row in closed if row["bizhub_todo_key"] == item["key"] and (
			not item["event_key"] or (_event(row) or {}).get("event_key") == item["event_key"]))]
		items.append(item)
	comments = [comment for row in comment_rows if (comment := parse_comment(row, owner))]
	by_key = {item["key"]: item for item in items}
	review_sources = {item["key"]: [key for key in related_todo_keys(item) if _REVIEW_SOURCE.match(key)]
					  for item in items if item["scope"] == "duty"}
	source_names = {key: {row["name"] for source in sources for row in (by_key.get(source) or {}).get("rows", [])}
					for key, sources in review_sources.items()}
	handled = {key for sources in review_sources.values() for key in sources}
	for item in items:
		sources = source_names.get(item["key"])
		asking = asking_of(item, comments, owner, sources)
		if asking and (item["key"] in handled or (require_reference and not any(
			row["status"] == "Open" and row["name"] == asking["todo"] and row.get("allocated_to") in owner
			for row in item["rows"]
		))):
			asking = None
		work = None if asking else duty_work_of(item, comments, sources, now)
		# 员工交的报销，和消息、邮件读出来派给人点的单（通用版派给老板，老板可以改派给财务），值班台没正领着的，直接进“要你处理”：问过他的、
		# 他在手机上答过还没人接的、值班台停住的都能直接点，不用等值班台（#4945）。
		# 只认这一种：库存核对这类待审是值班台去核的，派在谁名下都不算等人点。
		# 报销还多认两种：值班台记不了、回头请他点批准的（这时挂在值班台名下），和早先开成“异常”的。
		claim = item["key"].startswith("expense-claim:")
		item["waiting"] = bool((claim or item["review"]) and _REVIEW_SOURCE.match(item["key"]) and not item["technical"] and not (work or {}).get("until")
			and not any(comment["tag"] == "result" for comment in _timeline(item, comments, sources)) and (claim and asking or _assigned_to_person(item["rows"], owner)))
		work = None if item["waiting"] else work
		item.update({
			"asking": asking, "work": work, "stall": _stall(_timeline(item, comments, sources))[0],
			"handled": item["key"] in handled, "review_sources": review_sources.get(item["key"], []),
			"reply_todo": reply_todo(item, owner),
			"tab": tab_of(item, work, asking, item["key"] in handled),
		})
		item["tab_label"] = TAB_LABELS.get(item["tab"] or "", "")
		item["description"] = plain_text(item["rows"][0].get("description")) if item["rows"] else ""
	complete = len(opened) < OPEN_LIMIT and len(closed) < OPEN_LIMIT and len(comment_rows) < COMMENT_LIMIT
	return items, complete
