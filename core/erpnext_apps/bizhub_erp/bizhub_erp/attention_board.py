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

from bizhub_erp.bank_proof_attention import owner_overrides

TODO_FIELDS = [
    "name", "bizhub_todo_key", "status", "description", "priority", "reference_type", "reference_name",
    "allocated_to", "assigned_by", "date", "creation", "modified", "bizhub_attention_since", "bizhub_watch_reason", "_user_tags",
]
OPEN_LIMIT = 5000
COMMENT_LIMIT = 2000
KINDS = ("异常", "关注", "待审")
TAB_LABELS = {"todo": "要你处理", "duty": "值班台在办", "anomaly": "异常", "watch": "关注"}
OTHER_MODULE = "__other__"
# 和值班台同一口径：领取后 30 分钟内有进展才算还在办。停没停手由值班台自己数、自己记，这里只认它的记号。
DUTY_LEASE = timedelta(minutes=30)
DUTY_STALL_LIMIT = 3
DUTY_EVENT_KINDS = {"wechat_review", "mail_review", "wechat_technical_failure", "mail_technical_failure"}

# 网页里的正则 \b 只认英文字母数字，Python 默认连汉字也算字，所以一律带 re.ASCII。
_EVENT_MARK = re.compile(r'data-bizhub-duty-event="([^"]*)"')
_DUTY_MARK = re.compile(r'data-bizhub-duty="([^"]*)"')
_REVIEW_MARK = re.compile(r'data-bizhub-review="([^"]*)"')  # 待审自己的那几栏（后台 review_todo_store 存的）
_BREAK = re.compile(r"<br\s*/?>", re.I)
_BLOCK_END = re.compile(r"</(p|div|li)>", re.I)
_TAG = re.compile(r"<[^>]*>")
_UNESCAPE_MD = re.compile(r"\\([\\`*_])")
_DUTY_SOURCE_KEY = re.compile(r"^duty:(wechat|mail):\d+$", re.A)
_REVIEW_REF = re.compile(r"\b(wechat|mail)-review:((?:\d+:)*\d+)\b", re.A)
_MAIL_ROUND = re.compile(r"^mail-review:\d+:(\d+)$", re.A)
_REVIEW_SOURCE = re.compile(r"^(?:(?:wechat|mail)-review|expense-claim|mail-lost):", re.A)
_SOURCE_NUMBER = re.compile(r"^[1-9]\d*$", re.A)
_FIELD_PREFIX = re.compile(r"^(对象|事项|原因|说明|处理意见|结果|来源|原备注) *: *", re.M)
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
	keys = {key for row in item["rows"] if (key := row.get("bizhub_todo_key"))}  # 人在账本里直接派的待办没有编号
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
	author = str(row.get("owner") or "")  # 谁说的看评论真正是哪个账号建的，署名（comment_email）能随便填
	base = {"todo": row["reference_name"], "at": _str(row["creation"]), "author": author}
	if _DUTY_MARK.search(content):
		meta = marked_json(content, _DUTY_MARK)
		if meta is None:
			return None
		body = meta["text"] if isinstance(meta.get("text"), str) else _OWNER_PREFIX.sub("", text, count=1)
		return {**base, "tag": _str(meta.get("t")), "meta": meta, "text": body}
	if author in owner and text:
		return {**base, "tag": "owner", "meta": {"t": "owner"}, "text": text}
	return None


def kept_by_person(rows, owner, desk) -> bool:
	"""老板收回自己办、或交给了某个人：只看待办派给谁、谁派的（谁改派就记谁，native_attention.note_assigner）。
	和后台 duty_todo_store.kept_by_person 同一条，改一处要一起改。

	为什么：以前网页往留言里藏记号，在账本后台直接改派的没有，同一件事两边说法不一（所有者 12-27“一件事只有一份数据”，#5098）。
	待审、交办这几种只在老板和值班台之间来回，派在别人名下就是交出去了；各模块自己的提醒本来就派给车间、仓库的人，值班台照旧去核。"""
	return any(row["status"] == "Open" and row.get("allocated_to") and row["allocated_to"] not in desk and (
		row.get("assigned_by") in owner or row["allocated_to"] not in owner and (
			_REVIEW_SOURCE.match(row["bizhub_todo_key"]) or row["bizhub_todo_key"].startswith(("handover:", "duty:")))) for row in rows)


def _timeline(item, comments, sources):
	if item.get("kept"):
		return []  # 交给人、收回自己办的，值班台前面问的、办的都翻篇，按“等这个人点”算，不再说值班台在办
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
	return sorted(picked, key=lambda comment: comment["at"])


def _stall(timeline) -> str:
	"""停手的时刻，没停是空。以前这里照留言再数一遍，和值班台数的不一样：页面说停了，它还在领。"""
	last = next((comment for comment in reversed(timeline) if comment["tag"] in ("claim", "release", "ask", "result", "owner")), None)
	return last["at"] if last and last["meta"].get("stalled") is True else ""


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
	if paused_at := _stall(timeline):
		text = next(comment["text"] for comment in reversed(timeline) if comment["at"] == paused_at and comment["tag"] == "release")
		return {"state": "paused", "text": text, "at": paused_at}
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
	fresh = reply and instructed and (not last_claim or reply["at"] > last_claim["at"])
	# 交办的件从交出去到办完都算值班台在办：还没领的、领过没办完时限过了等着再领的都一样。为什么：以前落到最后一律算异常，
	# 老板每交办一件，大屏就先多一个红点，排队多久挂多久（样板机 12-27，#5043）。
	after = {"state": "working", "text": "已提交，等待值班台接手", "at": reply["at"] if fresh else item["since"]} if (
		fresh or item["key"].startswith("handover:") and not item.get("kept")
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

	交开发的（不管原来是不是关注）都进“异常”，修好为止（所有者 12-27）：程序办不成就是异常，留在关注没人看见。"""
	if handled:
		return None
	if asking:
		return "todo" if with_todo else None
	state = (work or {}).get("state")
	if item["technical"] or state == "dev":
		return "anomaly"
	if state == "paused":  # 停了手的等老板说一句（#5313）
		return "todo" if with_todo else None
	if (work or {}).get("state") == "working":
		return "duty" if with_todo else None
	if item["watched"]:
		return "watch"
	if item["review"]:
		return ("todo" if item.get("waiting") else "duty") if with_todo else None
	# 老板自己交办的事不是系统查出来的异常：改派给财务、收回自己办的，就是等人办，和待审单改派以后摆在同一栏。
	# 为什么：以前落到最后一律算异常，他每改派一件，大屏就多一个红点（样板机 12-27，#5043）。
	if item["scope"] in ("handover", "draft"):
		return "todo" if with_todo else None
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


def owner_users(*, fallback=True):
	"""所有者是谁：站点里分配了所有者角色、还在用的账号。为什么不认当前登录人：总管服务号、电视号来读时，
	所有者已经回过的话也该算“已回话”，同一件事不能因为谁在看而一会儿在问你、一会儿不在（12-19 体检 P1-11，
	所有者 12-01“三处统一读原生待办同一口径”）。站点没分配这个角色（通用试用站）才退回当前登录人。"""
	users = frappe.get_all("Has Role", filters={"role": OWNER_ROLE, "parenttype": "User"}, pluck="parent")
	enabled = set(frappe.get_all("User", filters={"name": ["in", users], "enabled": 1}, pluck="name")) if users else set()
	return enabled or ({frappe.session.user} if fallback else set())


# 待审只派给老板、财务或值班台，认出值班台就够（企业站、通用站角色名不同），不用另抄一份程序账号名单。
_DUTY_ROLES = ("BizHub 值班台", "BizHub 任务服务")


def _duty_users() -> set:
	return set(frappe.get_all("Has Role", filters={"parenttype": "User", "role": ["in", _DUTY_ROLES]}, pluck="parent"))


# 值班台自己记的这几种毛病，隔几分钟再试也好不了，要人来换钥匙、补权限。
_AWAY_CAUSES = {"no_model_key", "no_vision", "cli_auth_expired", "api_auth_expired", "task_permission"}


def _awaits_click(row, chosen) -> bool:
	"""这张只等人点一下，值班台不领：老板选了“每张都先给我看”的那类（``chosen`` 是他改过的开关），或单上写着要人看过、
	是委外的。照单上本来就有的几栏和现在的开关判，不另记记号：另记的，换版前就停着的、他后来才改开关的都没有，就没人管了。
	和后台 review_todo_store.awaits_click 是同一条，改一处要一起改。"""
	stored = marked_json(row.get("description"), _REVIEW_MARK) or {}
	if float(chosen.get(f"agent_runtime/confirm_first:{stored.get('suggested_type') or stored.get('decision_type')}") or 0):
		return True
	try:
		payload = json.loads(stored.get("suggested_data_json") or stored.get("final_data_json") or "{}")
	except ValueError:
		return False
	return isinstance(payload, dict) and (((payload.get("editable_owner_command") or {}).get("payload") or {}).get("not_receipt") == "subcontract" or any(
		isinstance(risk, dict) and (risk.get("code") == "confirm_before_write" or risk.get("field") == "bank_account") for risk in payload.get("risks") or ()))


def desk_away(now, owner, desk) -> bool:
	"""值班台这会儿不在办：老板按了暂停、30 分钟没有正常心跳、钥匙失效、模型看不了图。待审一律挂老板名下，在办时它先去查，
	不在办就得摆给老板，不能停着没人管。记号就是它留在心跳待办下的评论，这里直接读，不另存。"""
	todos = frappe.get_all("ToDo", filters={"bizhub_todo_key": "duty:desk:consumer-heartbeat"}, pluck="name")
	rows = frappe.get_all("Comment", filters={"reference_doctype": "ToDo", "reference_name": ["in", todos], "comment_type": "Comment",
		"owner": ["in", sorted(owner | desk)]}, fields=["content"], order_by="creation desc, name desc", limit=50) if todos else []
	marks = [mark for row in rows if (mark := marked_json(row.content, _DUTY_MARK))]
	beat = next((mark for mark in marks if mark.get("t") == "consumer_heartbeat" and not mark.get("job")), {})
	control = next((mark for mark in marks if mark.get("t") == "duty_control"), {})
	last = _instant(beat.get("last_success_at"))
	return control.get("state") == "paused" or beat.get("failure_category") in _AWAY_CAUSES or not last or now - last > DUTY_LEASE


@frappe.whitelist(methods=["GET"])
def receivers() -> dict:
	"""一件事能交给谁：在用的老板和财务，每人只回登录名和姓名。

	按岗位挑人要读得到整张账号表（手机、生日、最后登录都在里面），老板岗位没有也不该有，所以由这里挑好了回。"""
	from bizhub_erp.api import active_role_recipients

	frappe.only_for((OWNER_ROLE, "System Manager"))
	return {key: frappe.get_all("User", filters={"name": ["in", active_role_recipients([role], required=False)]},
		fields=["name", "full_name"], order_by="name asc") for key, role in (("owners", OWNER_ROLE), ("finance", "BizHub 财务"))}


@frappe.whitelist()
def hand_over(todo: str, to: str, words: str, note: str | None = None, opening: str | None = None) -> str:
	"""老板把一件待办连同他的话交给 ``to``（收回来就是交给他自己），按点的人本人的权限一次办完；网页按钮、总管确认卡同一处。

	官方“分派”会另开一条待办，这里要改派原来那条（来回说的话都挂在上面），它顺手共享来件那一步就得自己补：邮件只有
	绑了那个邮箱的人看得到，不共享，接手的人连是哪封都不知道（#4823）。

	``note`` 是后台带来的整句，里头有它认的记号：同一张确认卡点两次只算一次、上次重读没办完不重复交，都靠它（#5303）。
	``opening`` 是还没交到值班台的那件（编号、说明）：在这里开好，和记话、改派一次办完，不会话记上了、事没交出去。"""
	from frappe.desk.form.utils import add_comment
	from frappe.share import add
	from bizhub_erp.api import active_role_recipients
	from bizhub_erp.ledger_apply import markdown_safe

	def share(name):
		# 照官方“分派”：接手的人凭岗位看得到的不用再共享，老板岗位没有“共享”权限也交得出去；要共享的由官方核点的人自己有没有权（#5206）。
		if frappe.db.get_value("Communication", name, "communication_medium") == "Email" or not frappe.has_permission(
				"Communication", "read", name, user=to):
			add("Communication", name, to, read=1, write=1)

	user = frappe.session.user
	if user != "Administrator" and user not in owner_users():
		frappe.throw("只有老板能把事交出去", frappe.PermissionError)
	if to != user and to not in active_role_recipients([OWNER_ROLE, "BizHub 财务", *_DUTY_ROLES], required=False):
		frappe.throw("只能交给在用的老板、财务或值班台", frappe.PermissionError)
	if not todo:
		new = json.loads(opening or "{}")
		todo = frappe.db.get_value("ToDo", {"bizhub_todo_key": new["bizhub_todo_key"]}, "name", order_by="creation desc") or frappe.get_doc(
			{"doctype": "ToDo", **new, "allocated_to": to, "assigned_by": user}).insert().name
	doc = frappe.get_doc("ToDo", todo, for_update=True)
	doc.check_permission("write")  # 要在改派之前核：派了以后“谁派的”是他自己，存盘时官方就放行了（#5206）
	if opening:
		doc.update(new)  # 以前关过、又冒出来的，重开原来那条
	if doc.status != "Open":
		frappe.throw("这件事已经关了，请刷新后再看")
	content = markdown_safe(note) if note else escape(words.strip()).replace("\n", "<br>")
	last = frappe.get_all("Comment", filters={"reference_doctype": "ToDo", "reference_name": todo, "comment_type": "Comment"},
		fields=["name", "content"], order_by="creation desc, name desc", limit=1)
	if not note and doc.allocated_to == to and last and plain_text(last[0].content) == plain_text(content):
		return last[0].name  # 连点两下、两个窗口都点了，不重复记
	if to != user and doc.reference_type == "Communication":
		share(doc.reference_name)
	said = add_comment("ToDo", todo, content, user, user)
	# 值班台那件管着几张单的，连单一起派过去：单还挂在老板名下，接手的人看不到、也点不了；收回过的单还挂在他名下，值班台也不敢碰。
	# 本来就在他名下的收回自己办，派给谁没变，所以“谁派的”在这里写明。
	keys = [key for key in related_todo_keys({"rows": [doc.as_dict()]}) if _REVIEW_SOURCE.match(key) or key.startswith("duty:")]
	# 没管着单就不查：账本把“在空名单里”当成“没编号的都算”，会把不相干的待办一起派走（#5303）。
	for name in frappe.get_all("ToDo", pluck="name", filters={"status": "Open", "name": ["!=", todo], "bizhub_todo_key": ["in", keys]}) if keys else ():
		review = frappe.get_doc("ToDo", name)
		review.check_permission("write")
		if to != user and review.reference_type == "Communication":
			share(review.reference_name)
		review.allocated_to, review.assigned_by = to, user
		review.save()
	doc.allocated_to, doc.assigned_by = to, user
	doc.save()
	return said.name


def _drafts_to_book():
	"""别人录好、派给他入账的草稿：账本自带的指派已经派了待办、发了提醒，只是没编号，不收进来工作台和首页就没人知道，等于漏记（#5310）。
	自己派出去的不算自己的事；入账或丢弃了的，草稿没了，这里也就没了。"""
	rows = [row for row in _rows("ToDo", TODO_FIELDS, {"status": "Open", "bizhub_todo_key": ["is", "not set"],
		"reference_type": ["is", "set"], "allocated_to": ["is", "set"]}, "modified desc", OPEN_LIMIT)
		if row["allocated_to"] == frappe.session.user or row.get("assigned_by") != frappe.session.user]
	found = []
	for row in rows:
		meta = frappe.get_meta(row["reference_type"])
		title = meta.get_title_field()
		said = meta.is_submittable and frappe.db.get_value(row["reference_type"], row["reference_name"], ["docstatus", f"{title} as title"], as_dict=True)
		if said and said.docstatus == 0:
			who = frappe.utils.get_fullname(row["assigned_by"]) if row.get("assigned_by") else ""
			found.append({**row, "bizhub_todo_key": f"draft:{row['reference_name']}",
				"description": escape(f"{who}录好了一张{frappe._(row['reference_type'], 'zh')}，等人看过入账") + f"<br>对象：{escape(_str(said.title))}"})
	return found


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
		"Comment", ["name", "content", "owner", "creation", "reference_name"],
		{"reference_doctype": "ToDo", "comment_type": "Comment", "reference_name": ["in", names]},
		"creation desc, name desc", COMMENT_LIMIT,
	))) if names else []
	raw = group_todos([*opened, *_drafts_to_book()])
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
	source_rows = {key: [row for source in sources for row in (by_key.get(source) or {}).get("rows", [])]
				   for key, sources in review_sources.items()}
	source_names = {key: {row["name"] for row in rows} for key, rows in source_rows.items()}
	handled = {key for sources in review_sources.values() for key in sources}
	desk = _duty_users()
	away, chosen = desk_away(now, owner, desk), owner_overrides()
	for item in items:
		item["kept"] = kept_by_person([*item["rows"], *source_rows.get(item["key"], [])], owner, desk)
	freed: set[str] = set()  # 值班台领过、现在没在办的单：不再并在它那件里，一张张摆回给人点
	stalled: set[str] = set()
	for item in items:
		reviews = [key for key in review_sources.get(item["key"], []) if key in by_key]
		timeline = _timeline(item, comments, source_names.get(item["key"]))
		working = duty_work_of(item, comments, source_names.get(item["key"]), now) or {}
		if reviews and item["review"] and not working.get("until") and working.get("state") != "dev" and not asking_of(
				item, comments, owner, source_names.get(item["key"])) and (away or _stall(timeline) or item["kept"]):
			freed.update(reviews)
			stalled.update(reviews if _stall(timeline) else ())
			handled.add(item["key"])
	handled -= freed
	for item in items:
		sources = source_names.get(item["key"])
		asking = asking_of(item, comments, owner, sources)
		if asking and (item["key"] in handled or (require_reference and not any(
			row["status"] == "Open" and row["name"] == asking["todo"] and row.get("allocated_to") in owner
			for row in item["rows"]
		))):
			asking = None
		work = None if asking else duty_work_of(item, comments, sources, now)
		# 消息、邮件读出来停着的单一律挂在老板名下，摆不摆给人看值班台现在在不在办：在办的先由它去查，查不清会问；只等人点的、
		# 它停了手的、不在办的、老板交给财务或收回自己办的，进“要你处理”，都能直接点（#4945、#5043）。
		# 库存核对、办公文件这类待审是值班台去核的，派在谁名下都不算等人点；没有值班台在办的公司、老板收回自己办的（值班台不碰了，#5221）也得摆给人，不然停着没人看见（#5202）。员工报销、没收下的信、要他亲自填的验证码从来就等老板，他交给值班台的才先不摆。
		timeline = _timeline(item, comments, sources)
		holders = {row["allocated_to"] for row in item["rows"] if row["status"] == "Open" and row.get("allocated_to")}
		claim = item["key"].startswith(("expense-claim:", "mail-lost:", "tax-fetch:login:"))
		item["waiting"] = item["scope"] == "draft" or bool((claim or item["review"] and (_REVIEW_SOURCE.match(item["key"]) or (away or item["kept"]) and item["scope"] != "duty")) and not item["technical"] and not (work or {}).get("until") and (
			away or item["kept"] or item["key"] in freed or _awaits_click(item["rows"][0], chosen)
			or claim and not any(comment["tag"] == "result" for comment in timeline) and (asking or holders & owner)))
		work = None if item["waiting"] else work
		item.update({
			"asking": asking, "work": work, "stall": DUTY_STALL_LIMIT if item["key"] in stalled or _stall(timeline) else 0,
			"handled": item["key"] in handled, "review_sources": review_sources.get(item["key"], []),
			"reply_todo": reply_todo(item, owner),
			"tab": tab_of(item, work, asking, item["key"] in handled),
		})
		item["tab_label"] = TAB_LABELS.get(item["tab"] or "", "")
		item["description"] = plain_text(item["rows"][0].get("description")) if item["rows"] else ""
	complete = len(opened) < OPEN_LIMIT and len(closed) < OPEN_LIMIT and len(comment_rows) < COMMENT_LIMIT
	return items, complete
