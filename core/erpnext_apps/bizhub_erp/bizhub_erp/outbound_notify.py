"""主动发消息设置、账本定时触发与统一转发（议题 #5517）。

数据全存 ERPNext 自带单据（零新表、零新栏）：7 张内置＋规则页单据提醒共用 ``Notification(System Notification)``；
开关用 ``enabled``、收件人放 ``recipients[].cc``、按公司过滤放 ``recipients[].condition``；
``User.social_logins``（``provider=bizhub_wechat``）存微信备注与企微号；零权限角色 ``BizHub 问总管`` 管能否微信问总管；
``Scheduler Event(Notification)`` ＋ ``Scheduled Job Type`` 存定时点（升级不冲）；复用 ``Notification Log.after_insert`` 转后端发。
"""

import ast
import hashlib
import re
import secrets
from datetime import timedelta

import frappe
import requests
from frappe.utils import cint, get_datetime, now_datetime

from bizhub_erp import tax_list
from bizhub_erp.api import _require_staff

ASK_ROLE, WECHAT_PROVIDER = "BizHub 问总管", "bizhub_wechat"
PAIR_PREFIX, META_PREFIX, NONCE_PREFIX, SETTLED_PREFIX = "bizhub_wechat_pair:", "bizhub_notify_meta:", "bizhub_internal_nonce:", "bizhub_notify_settled:"
_CHANNEL_NAMES = {"wechat": "微信"}
_SPLIT_RE = re.compile(r"[\n,;]+")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_UNSAFE_REMARK_RE = re.compile(r"[-\s()（）@＠/\\]")
# 只拦专属程序服务角色（不含 BizHub Ledger Writer：正式站所有者真人号也挂着写账角色；防误改程序号另靠 api_key 兜底）。
_MACHINE_ROLES = frozenset({"BizHub 值班台", "BizHub 任务服务", "BizHub 直投收件", "BizHub 收件服务", "BizHub 身份核验", "BizHub 读单服务"})
# 7 种内置主动发消息；「有新异常」默认关（所有者 10-11 关过、11-26 定继续关着）。
KINDS = (
	{"key": "morning", "docname": "BizHub 早报", "name": "早报", "about": "天气、行情和今天要办的事", "doctype": "Company", "by_company": False, "default_enabled": 1, "event_type": "morning_brief", "job": "bizhub_erp.outbound_notify.run_morning", "cron": "30 8 * * *", "editable_time": True},
	{"key": "evening", "docname": "BizHub 晚报", "name": "晚报", "about": "今天出了多少货、收了多少钱、有什么异常", "doctype": "Company", "by_company": False, "default_enabled": 1, "event_type": "evening_brief", "job": "bizhub_erp.outbound_notify.run_evening", "cron": "0 18 * * *", "editable_time": True},
	{"key": "attendance", "docname": "BizHub 考勤条", "name": "考勤条", "about": "早上谁到了、谁没打卡", "doctype": "Company", "by_company": False, "default_enabled": 1, "event_type": "morning_attendance", "job": "bizhub_erp.outbound_notify.run_attendance", "cron": "45 8 * * *", "editable_time": False, "when_text": "早报后考勤到了就发，最晚 08:45"},
	{"key": "issue", "docname": "BizHub 有新异常", "name": "有新异常", "about": "账对不上、单子读不懂这类新出的事", "doctype": "ToDo", "by_company": False, "default_enabled": 0, "event_type": "business_issue", "when_text": "出了就发"},
	{"key": "outage", "docname": "BizHub 系统出故障", "name": "系统出故障", "about": "读单、记账停了，好了再说一声", "doctype": "Company", "by_company": False, "default_enabled": 1, "event_type": "runtime_alert", "when_text": "出了就发"},
	{"key": "tax", "docname": "BizHub 税局登录链接", "name": "税局登录链接", "about": "取票要登录税局时，把登录链接发过来", "doctype": "Payer Entity", "by_company": True, "default_enabled": 1, "event_type": "tax_fetch"},
	{"key": "mail", "docname": "BizHub 客户来信", "name": "客户来信", "about": "询价、催货这类要紧的来信", "doctype": "Company", "by_company": False, "default_enabled": 1, "event_type": "mail_watch", "when_text": "要紧的来信到了就发"},
)
_BY_KEY = {s["key"]: s for s in KINDS}
_BY_DOCNAME = {s["docname"]: s for s in KINDS}


def _emails(raw) -> list[str]:
	return [e.strip() for e in _SPLIT_RE.split(str(raw or "")) if e.strip()]


def _wechat_ok(title: str) -> bool:
	return bool(title) and ("微信" in title or "＠微信" in title or "@微信" in title)


def _is_machine(uname: str, roles: set[str], api_key: str | None = None) -> bool:
	return uname in ("Administrator", "Guest") or bool(api_key) or bool(re.match(r"^bizhub-[a-z0-9-]+@.+", uname)) or bool(roles & _MACHINE_ROLES)


def _default_company() -> str:
	return frappe.db.get_single_value("Global Defaults", "default_company") or (frappe.get_all("Company", pluck="name", limit_page_length=1) or [""])[0]


def _wechat_title_of(user: str) -> str:
	return str(frappe.db.get_value("User Social Login", {"parent": user, "provider": WECHAT_PROVIDER}, "username") or "").strip()


def _rule_event_type(docname: str) -> str:
	return f"rule_{hashlib.sha1(docname.encode('utf-8')).hexdigest()[:10]}"


def _settle(log_name: str):
	if log_name:
		frappe.cache.set_value(f"{SETTLED_PREFIX}{log_name}", 1, expires_in_sec=86400)


def _enqueue(method: str, **kwargs):
	sync = bool(frappe.in_test or frappe.flags.in_test)
	frappe.enqueue(method, now=sync, enqueue_after_commit=not sync, **kwargs)


def _new_log(user: str, dtype: str, dname: str, subject: str, text: str):
	log = frappe.get_doc({"doctype": "Notification Log", "type": "Alert", "for_user": user, "from_user": frappe.session.user,
		"document_type": dtype, "document_name": dname, "subject": subject, "email_content": text})
	log.flags.bizhub_sync_send = True
	return log.insert(ignore_permissions=True)


def _resolve_kind(key: str) -> tuple[dict | None, str]:
	spec = _BY_KEY.get(key)
	docname = spec["docname"] if spec else str(key or "").removeprefix("notif:")
	if not spec and not frappe.db.exists("Notification", {"name": docname, "is_standard": 0, "channel": "System Notification"}):
		frappe.throw(f"没有这种消息：{key}")
	return spec, docname


def _ensure_wechat_qr_app() -> str:
	return str(frappe.db.get_value("Connected App", {"provider_name": "老板微信"}, "name") or frappe.get_doc(
		{"doctype": "Connected App", "provider_name": "老板微信", "authorization_uri": "https://work.weixin.qq.com", "token_uri": "https://work.weixin.qq.com"}).insert(ignore_permissions=True).name)


def prepare():
	"""装机与升级后补建缺失的角色、角色包、连接单、通知单和定时任务，已有的不覆盖。"""
	if not frappe.db.exists("Role", ASK_ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ASK_ROLE, "desk_access": 0}).insert(ignore_permissions=True)
	if not frappe.db.exists("Role Profile", ASK_ROLE):
		frappe.get_doc({"doctype": "Role Profile", "role_profile": ASK_ROLE, "roles": [{"role": ASK_ROLE}]}).insert(ignore_permissions=True)
	_ensure_wechat_qr_app()
	now = now_datetime()
	for s in KINDS:
		if not frappe.db.exists("DocType", s["doctype"]):
			continue
		if not frappe.db.exists("Notification", s["docname"]):
			frappe.get_doc({"doctype": "Notification", "name": s["docname"], "enabled": s["default_enabled"], "is_standard": 0,
				"channel": "System Notification", "notification_type": "Alert", "document_type": s["doctype"], "event": "Custom",
				"subject": f"{s['docname']}｜{{{{ doc.bizhub_notify_ref or '' }}}}", "message_type": "Plain Text",
				"message": "{{ doc.bizhub_notify_text or '' }}"}).insert(ignore_permissions=True, set_name=s["docname"])
		if method := s.get("job"):
			ev = frappe.db.get_value("Scheduler Event", {"method": method, "scheduled_against": "Notification"}) or frappe.get_doc(
				{"doctype": "Scheduler Event", "scheduled_against": "Notification", "method": method}).insert(ignore_permissions=True).name
			if not frappe.db.exists("Scheduled Job Type", {"method": method}):
				frappe.get_doc({"doctype": "Scheduled Job Type", "method": method, "frequency": "Cron", "cron_format": s["cron"],
					"scheduler_event": ev, "last_execution": now}).insert(ignore_permissions=True)


def _call_backend(method: str, path: str, payload: dict | None = None, *, timeout: int = 60) -> dict:
	url = str(frappe.conf.get("bizhub_backend_url") or "").strip().rstrip("/")
	if not url:
		raise RuntimeError("站点未配置 bizhub_backend_url")
	nonce = frappe.generate_hash(length=48)
	frappe.cache.set_value(NONCE_PREFIX + nonce, path, expires_in_sec=60)
	resp = requests.request(method, f"{url}{path}", json=payload, timeout=timeout, headers={"X-BizHub-Internal-Nonce": nonce})
	if resp.status_code >= 400:
		try:
			detail = str(resp.json().get("detail") or resp.json().get("message") or "")
		except Exception:
			detail = resp.text[:200]
		raise RuntimeError(detail or f"后台返回 {resp.status_code}")
	return resp.json() if resp.content else {}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def verify_internal_nonce(nonce: str = "") -> dict:
	"""192 位一次性随机码反向核验（60 秒过期、用一次即作废），兼顾通用版与定制版网关。"""
	key = NONCE_PREFIX + str(nonce or "").strip()
	if not (found := frappe.cache.get_value(key) if key != NONCE_PREFIX else None):
		return {"ok": False}
	frappe.cache.delete_value(key)
	return {"ok": True, "path": found}


def _companies() -> list[dict]:
	rows = []
	if frappe.db.exists("DocType", "Payer Entity"):
		tax_ids = dict(frappe.get_all("Company", fields=["name", "tax_id"], as_list=True))
		rows = [{"id": r["name"], "name": r["name"]} for r in frappe.get_all("Payer Entity", filters={"disabled": 0}, fields=["name", "tax_id"], order_by="name asc") if (r.get("tax_id") or tax_ids.get(r["name"]) or "").strip()]
	return rows or [{"id": c["name"], "name": c.get("company_name") or c["name"]} for c in frappe.get_all("Company", fields=["name", "company_name"], order_by="name asc")]


def _parse_condition(expr: str, valid_ids: set[str]) -> tuple[list[str], str, bool]:
	text = str(expr or "").strip()
	if not text:
		return [], "", False
	try:
		node = ast.parse(text, mode="eval").body
	except SyntaxError:
		return [], f"筛选条件「{text}」语法不对，请重新保存", True
	if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.left, ast.Attribute) and isinstance(node.left.value, ast.Name) and node.left.value.id == "doc" and node.left.attr == "name":
		op, right = node.ops[0], node.comparators[0]
		picked = [right.value] if isinstance(op, ast.Eq) and isinstance(right, ast.Constant) and isinstance(right.value, str) else [el.value for el in right.elts] if isinstance(op, ast.In) and isinstance(right, (ast.Tuple, ast.List)) and all(isinstance(el, ast.Constant) and isinstance(el.value, str) for el in right.elts) else None
		if picked is not None:
			kept, missing = [c for c in picked if not valid_ids or c in valid_ids], [c for c in picked if valid_ids and c not in valid_ids]
			if picked and not kept:
				return [], f"筛选条件里的「{'、'.join(missing)}」都已停用或不存在，当前不会发给任何人", True
			return kept, (f"筛选条件里的「{'、'.join(missing)}」不在现有公司里" if missing else ""), False
	return [], f"筛选条件「{text}」系统认不出来，请重新保存或去账本后台核对", True


def _parse_daily_cron(cron_format: str) -> tuple[str, str]:
	p = str(cron_format or "").strip().split()
	if len(p) == 5 and p[2:] == ["*", "*", "*"] and p[0].isdigit() and p[1].isdigit() and 0 <= int(p[1]) <= 23 and 0 <= int(p[0]) <= 59:
		return f"{int(p[1]):02d}:{int(p[0]):02d}", ""
	return "", f"定时「{cron_format}」格式系统认不出来，请重新选一个时间"


def _rule_when_text(notif) -> str:
	ev = str(notif.event or "")
	if ev in ("Days After", "Days Before"):
		return f"到期{'后' if ev == 'Days After' else '前'} {cint(notif.days_in_advance)} 天提醒"
	return {"Submit": "单据提交时提醒", "New": "新建单据时提醒", "Value Change": "单据变动时提醒", "Save": "保存单据时提醒"}.get(ev, "满足条件时提醒")


def _parse_recipients(notif, *, strict: bool, by_company: bool, valid_ids: set[str], email_to_user: dict[str, str],
                      all_users: dict[str, dict], notif_disabled: set[str], problems: list[str], label: str) -> tuple[list[dict], set[str]]:
	seen_to: dict[str, dict] = {}
	for row in notif.recipients or []:
		if strict and (row.receiver_by_role or row.receiver_by_document_field or row.bcc):
			problems.append(f"「{label}」里有条后台手改的收件人写法，系统只认收件邮箱那栏")
		if not (emails := _emails(row.cc)):
			continue
		raw_cond = str(row.condition or "").strip()
		picked, cond_err, invalid = _parse_condition(raw_cond, valid_ids)
		if cond_err:
			problems.append(f"「{label}」{cond_err}")
		for em in emails:
			if not (uname := email_to_user.get(em.lower())):
				problems.append(f"「{label}」收件人里有找不到的邮箱 {em}")
				continue
			if not all_users[uname]["enabled"]:
				problems.append(f"「{label}」收件人「{all_users[uname].get('full_name') or uname}」账号已停用，不会收到消息")
				continue
			if uname in notif_disabled:
				problems.append(f"「{all_users[uname].get('full_name') or uname}」的账本通知总开关关着，消息会被账本跳过")
			if not (cur := seen_to.get(uname)):
				seen_to[uname] = {"companies": list(picked), "all": (not raw_cond), "invalid": invalid, "condition": raw_cond if invalid else ""}
			elif not raw_cond:
				cur.update(companies=[], all=True, invalid=False, condition="")
			elif not invalid and not cur["all"]:
				cur.update(companies=list(dict.fromkeys([*cur["companies"], *picked])), invalid=False, condition="")
	out = [({"user": u, "companies": [], "invalid": True, "condition": i["condition"]} if by_company and i["invalid"]
		else {"user": u, "companies": [] if (not by_company or i["all"] or (len(valid_ids) > 1 and set(i["companies"]) >= valid_ids)) else i["companies"]})
		for u, i in seen_to.items()]
	return out, set(seen_to)


def _last_sent(event_type: str, docname: str, *, by_company: bool, who_map: dict[str, str], companies: list[dict], allow_log_fallback: bool = False) -> dict | None:
	rows = frappe.get_all("Communication", filters=[
		["bizhub_source_key", "like", f"wechat_out:{event_type}:%"],
		["bizhub_source_key", "not like", f"wechat_out:{event_type}:%:try_message:%"],
		["delivery_status", "=", "Sent"],
	], fields=["communication_date", "content", "recipients"], order_by="communication_date desc, name desc", limit_page_length=20)
	if rows:
		at, text = str(rows[0]["communication_date"] or "")[:16], str(rows[0]["content"] or "")
		comps = [c["id"] for c in companies if c["name"] in text or c["id"] in text] if by_company else []
		comps = [] if len(comps) >= len(companies) else comps
		users = list(dict.fromkeys(who_map.get(rec.lower(), rec) for r in rows if str(r["content"] or "") == text and str(r["communication_date"] or "")[:10] == at[:10] and (rec := str(r.get("recipients") or "").strip())))
		return {"at": at, "text": text, "to": [{"user": u, "companies": list(comps)} for u in users]}
	if allow_log_fallback and (logs := frappe.get_all("Notification Log", filters=[["type", "=", "Alert"], ["subject", "like", f"{docname}｜%"], ["subject", "not like", f"{docname}｜try:%"]],
			fields=["creation", "subject", "email_content", "for_user"], order_by="creation desc, name desc", limit_page_length=20)):
		from bizhub_erp.attention_board import plain_text

		subj, at = logs[0]["subject"], str(logs[0]["creation"] or "")[:16]
		users = list(dict.fromkeys(str(r["for_user"]) for r in logs if r["subject"] == subj and r.get("for_user")))
		return {"at": at, "text": plain_text(logs[0].get("email_content") or subj), "to": [{"user": u, "companies": []} for u in users]}
	return None


@frappe.whitelist(methods=["GET"])
def read_messages() -> dict:
	"""页面、总管确认卡、外部 AI 共用的唯一读口；后台手改坏的在这里认出并报大白话。"""
	_require_staff()
	companies, problems, modified = _companies(), [], {}
	valid_ids = {c["id"] for c in companies}
	status, backend_ok = {"connected": [], "wechat_ready": False, "has_evening": True}, False
	if str(frappe.conf.get("bizhub_backend_url") or "").strip():
		try:
			status, backend_ok = _call_backend("GET", "/api/internal/outbound/status", timeout=8), True
		except Exception:
			problems.append("发消息后台暂时连不上，通道状态没核到")
	connected, wechat_ready = list(status.get("connected") or []), bool(status.get("wechat_ready"))
	if "wechat" in connected and not wechat_ready:
		problems.append("发微信的那台平板现在没连上，消息暂时发不出去")

	all_users = {u["name"]: u for u in frappe.get_all("User", filters={"name": ["not in", ["Guest", "Administrator"]]}, fields=["name", "email", "full_name", "first_name", "enabled", "modified", "api_key"])}
	social_by_user, roles_by_user = {}, {}
	for r in frappe.get_all("User Social Login", filters={"provider": ["like", "bizhub_%"]}, fields=["parent", "provider", "username", "userid"]):
		social_by_user.setdefault(r["parent"], []).append(r)
	for r in (frappe.get_all("Has Role", filters={"parenttype": "User", "parent": ["in", list(all_users)]}, fields=["parent", "role"]) if all_users else []):
		roles_by_user.setdefault(r["parent"], set()).add(r["role"])
	email_to_user, who_map = {}, {}
	for u in all_users.values():
		if em := str(u.get("email") or "").strip().lower():
			email_to_user[em] = who_map[em] = u["name"]
		for alias in (u["name"], u.get("full_name"), u.get("first_name"), *(r.get("username") for r in social_by_user.get(u["name"], []))):
			if alias and str(alias).strip():
				who_map.setdefault(str(alias).strip().lower(), u["name"])
	notif_disabled = set(frappe.get_all("Notification Settings", filters={"enabled": 0}, pluck="name"))
	referenced, kinds_out = set(), []

	def _append_kind(*, key, docname, name, about, notif, by_comp, when, event_type, strict, fallback=False):
		to_list: list[dict] = []
		if notif is not None:
			modified[f"notif:{key}" if strict else key] = str(notif.modified)
			if strict and (notif.channel != "System Notification" or notif.event != "Custom"):
				problems.append(f"「{name}」通知单的通道或事件在后台被改坏了，重新保存即可恢复")
			to_list, refs = _parse_recipients(notif, strict=strict, by_company=by_comp, valid_ids=valid_ids, email_to_user=email_to_user,
				all_users=all_users, notif_disabled=notif_disabled, problems=problems, label=name)
			referenced.update(refs)
			if strict and connected and key == "outage" and notif.enabled and not to_list:
				problems.append("「系统出故障」还没选收件人，系统出毛病时没人会收到提醒")
		kinds_out.append({"key": key, "name": name, "about": about, "enabled": bool(notif and notif.enabled), "when": when, "by_company": by_comp,
			"to": to_list, "last": _last_sent(event_type, docname, by_company=by_comp, who_map=who_map, companies=companies, allow_log_fallback=fallback)})

	for s in KINDS:
		if s["key"] == "evening" and backend_ok and not bool(status.get("has_evening", True)):
			continue
		notif = frappe.get_doc("Notification", s["docname"]) if frappe.db.exists("Notification", s["docname"]) else None
		if notif is None:
			problems.append(f"账本里少了「{s['name']}」的通知单，请先保存一次或运行升级同步")
		job_doc = None
		if method := s.get("job"):
			if jn := frappe.db.get_value("Scheduled Job Type", {"method": method}):
				job_doc = frappe.db.get_value("Scheduled Job Type", jn, ["name", "cron_format", "modified", "stopped"], as_dict=True)
				modified[f"job:{s['key']}"] = str(job_doc["modified"])
				if job_doc.get("stopped"):
					problems.append(f"「{s['name']}」的定时任务在账本后台被停掉了，到点不会自动发")
			else:
				problems.append(f"「{s['name']}」缺少账本定时任务，请运行一次升级同步")
		if s.get("editable_time"):
			hm, err = _parse_daily_cron((job_doc or {}).get("cron_format") or s["cron"])
			if err:
				problems.append(f"「{s['name']}」{err}")
			when = {"text": "时间格式有误" if err else f"每天 {hm}", "time": hm or _parse_daily_cron(s["cron"])[0]}
		else:
			when = {"text": f"每月 {cint(frappe.db.get_default('day', tax_list.STORE) or 1)} 号起，要登录时发" if s["key"] == "tax" else (s.get("when_text") or "有事才发"), "time": ""}
		_append_kind(key=s["key"], docname=s["docname"], name=s["name"], about=s["about"], notif=notif, by_comp=bool(s["by_company"]), when=when, event_type=s["event_type"], strict=True)

	for name in frappe.get_all("Notification", filters={"is_standard": 0, "channel": "System Notification", "name": ["not in", list(_BY_DOCNAME)]}, pluck="name", order_by="creation asc"):
		notif = frappe.get_doc("Notification", name)
		label = name.removeprefix("BizHub ").strip() or name
		_append_kind(key=f"notif:{name}", docname=name, name=label, about=f"满足「{label}」条件时提醒", notif=notif, by_comp=notif.document_type == "Payer Entity",
			when={"text": _rule_when_text(notif), "time": ""}, event_type=_rule_event_type(name), strict=False, fallback=True)

	ask_users = {u for u, rs in roles_by_user.items() if ASK_ROLE in rs}
	people_out = []
	for uname in sorted((set(social_by_user) | ask_users | referenced) & set(all_users)):
		u, roles = all_users[uname], roles_by_user.get(uname, set())
		if not u["enabled"] or _is_machine(uname, roles, u.get("api_key")):
			continue
		label = u.get("full_name") or u.get("first_name") or uname
		modified[f"user:{uname}"] = str(u["modified"])
		wrow, via = next((r for r in social_by_user.get(uname, []) if r["provider"] == WECHAT_PROVIDER), None), []
		if wrow:
			title = str(wrow.get("username") or "").strip()
			if not _wechat_ok(title):
				problems.append(f"「{label}」的微信备注名没填好（需要带“微信”两个字），消息发不出去")
			via.append({"channel": "wechat", "ok": bool(_wechat_ok(title) and (wechat_ready or "wechat" not in connected))})
		if (can_ask := ASK_ROLE in roles) and wrow and not str(wrow.get("userid") or "").strip():
			problems.append(f"「{label}」开了微信问总管，但还没对上企微编号，发话还认不出他")
		people_out.append({"user": uname, "name": label, "via": via, "can_ask": can_ask})
	return {"kinds": kinds_out, "people": people_out, "companies": companies, "channels": [{"channel": ch, "name": _CHANNEL_NAMES[ch]} for ch in connected if ch in _CHANNEL_NAMES],
		"me": frappe.session.user, "problems": list(dict.fromkeys(problems)), "modified": modified}


def _cc_rows(entries: list, notif, *, by_company: bool, valid_ids: set[str], removed_emails: set[str]) -> list[dict]:
	existing_conds: dict[str, list[str]] = {}
	for r in notif.recipients or []:
		for em in _emails(r.cc):
			existing_conds.setdefault(em.lower(), []).append(str(r.condition or "").strip())
	rows, seen_u = [], set()
	for entry in entries:
		uname = str((entry or {}).get("user") or "").strip() if isinstance(entry, dict) else ""
		if not uname or uname in seen_u:
			continue
		seen_u.add(uname)
		uinfo = frappe.db.get_value("User", uname, ["email", "enabled"], as_dict=True)
		if not uinfo or not uinfo.enabled or not uinfo.email:
			frappe.throw(f"账号 {uname} 不存在或已停用")
		if (em_low := uinfo.email.strip().lower()) in removed_emails:
			continue
		comps, prior = entry.get("companies") or [], existing_conds.get(em_low) or []
		if by_company and entry.get("invalid"):
			prior_invalid = [c for c in prior if _parse_condition(c, valid_ids)[2]]
			req_cond = str(entry.get("condition") or "").strip()
			if not prior_invalid or (req_cond and req_cond not in prior_invalid):
				frappe.throw("这条自定义筛选条件已变更或已被移除，不能自动恢复，请重新选公司或在账本后台核对")
			rows.extend({"cc": uinfo.email, "condition": raw} for raw in prior_invalid)
			continue
		if by_company and not comps and not entry.get("all_companies") and any(prior):
			rows.extend({"cc": uinfo.email, "condition": raw} for raw in prior)
			continue
		if by_company and (bad := [c for c in comps if valid_ids and c not in valid_ids]):
			frappe.throw(f"没有这家公司：{'、'.join(bad)}")
		norm = [] if (not by_company or not comps or entry.get("all_companies") or (len(valid_ids) > 1 and set(comps) >= valid_ids)) else list(dict.fromkeys(comps))
		rows.append({"cc": uinfo.email, "condition": "" if not norm else (f"doc.name == {norm[0]!r}" if len(norm) == 1 else f"doc.name in {tuple(norm)!r}")})
	return rows


def _strip_removed_emails(notif, removed_emails: set[str]) -> bool:
	kept, changed = [], False
	for r in notif.recipients or []:
		ems = _emails(r.cc)
		rem = [e for e in ems if e.lower() not in removed_emails]
		if len(rem) != len(ems):
			changed = True
			if not rem and not (r.receiver_by_role or r.receiver_by_document_field):
				continue
		kept.append({"receiver_by_role": r.receiver_by_role, "receiver_by_document_field": r.receiver_by_document_field, "cc": "\n".join(rem), "condition": r.condition})
	if changed:
		notif.set("recipients", kept)
	return changed


@frappe.whitelist(methods=["POST"])
def save_messages(kinds=None, people=None, modified=None) -> dict:
	"""唯一存口：同 save_rules 由官方核系统设置写权；只动约定项，User 只动 social_logins 与能不能问总管。"""
	frappe.get_doc("System Settings").check_permission("write")
	kinds_in, people_in, mod_map = (frappe.parse_json(v) if isinstance(v, str) else (v or d) for v, d in ((kinds, []), (people, []), (modified, {})))
	if not isinstance(kinds_in, list) or not isinstance(people_in, list) or not isinstance(mod_map, dict):
		frappe.throw("参数格式不对")
	prepare()
	valid_ids, removed_emails, touched_to, rm_titles, dirty = {c["id"] for c in _companies()}, set(), set(), [], False

	for item in people_in:
		uname = str((item or {}).get("user") or "").strip() if isinstance(item, dict) else ""
		if not uname or not frappe.db.exists("User", uname):
			frappe.throw(f"账本里没有账号 {uname or '(空)'}")
		udoc = frappe.get_doc("User", uname)
		roles = {r.role for r in udoc.roles}
		if _is_machine(uname, roles, udoc.get("api_key")):
			frappe.throw("系统或程序账号不能在这里改")
		if mod_map.get(f"user:{uname}"):
			udoc.modified = mod_map[f"user:{uname}"]
		if item.get("remove") or ("can_ask" in item and not item["can_ask"]):
			udoc.role_profiles = [r for r in udoc.role_profiles if r.role_profile != ASK_ROLE]
			udoc.roles = [r for r in udoc.roles if r.role != ASK_ROLE]
		if item.get("remove"):
			rm_titles.extend(str(r.username or "").strip() for r in udoc.social_logins if r.provider == WECHAT_PROVIDER and r.username)
			udoc.social_logins = [r for r in udoc.social_logins if not str(r.provider or "").startswith("bizhub_")]
			if udoc.email:
				removed_emails.add(udoc.email.strip().lower())
		elif item.get("can_ask"):
			if udoc.role_profiles:
				if not any(r.role_profile == ASK_ROLE for r in udoc.role_profiles):
					udoc.append("role_profiles", {"role_profile": ASK_ROLE})
			elif ASK_ROLE not in roles:
				udoc.append("roles", {"role": ASK_ROLE})
		udoc.save()
		dirty = True

	for item in kinds_in:
		if not isinstance(item, dict) or not item.get("key"):
			frappe.throw("消息种类缺少 key")
		key = str(item["key"])
		spec, docname = _resolve_kind(key)
		notif = frappe.get_doc("Notification", docname)
		if mod_map.get(f"notif:{key}" if spec else key):
			notif.modified = mod_map[f"notif:{key}" if spec else key]
		changed = False
		if "enabled" in item:
			notif.enabled, changed = (1 if item["enabled"] else 0), True
		if "to" in item:
			if not isinstance(item["to"], list):
				frappe.throw("收件人列表格式不对")
			kept_non_cc = [] if spec else [{"receiver_by_role": r.receiver_by_role, "receiver_by_document_field": r.receiver_by_document_field, "condition": r.condition} for r in notif.recipients if r.receiver_by_role or r.receiver_by_document_field]
			notif.set("recipients", kept_non_cc + _cc_rows(item["to"], notif, by_company=bool(spec["by_company"]) if spec else (notif.document_type == "Payer Entity"), valid_ids=valid_ids, removed_emails=removed_emails))
			touched_to.add(docname)
			changed = True
		if changed:
			if spec:
				notif.channel, notif.notification_type, notif.event = "System Notification", "Alert", "Custom"
			notif.save()
			dirty = dirty or key == "outage"
		if item.get("time") not in (None, ""):
			if not (spec and spec.get("editable_time")):
				frappe.throw("这种消息按事件触发，不能改时间")
			if not (m := _TIME_RE.fullmatch(str(item["time"]).strip())):
				frappe.throw("时间请按 24 小时制填写，例如 08:30 或 18:30")
			new_cron = f"{int(m.group(2))} {int(m.group(1))} * * *"
			job_doc = frappe.get_doc("Scheduled Job Type", frappe.db.get_value("Scheduled Job Type", {"method": spec["job"]}))
			if mod_map.get(f"job:{key}"):
				job_doc.modified = mod_map[f"job:{key}"]
			if job_doc.cron_format != new_cron or job_doc.stopped:
				job_doc.cron_format, job_doc.stopped, job_doc.last_execution = new_cron, 0, now_datetime()
				job_doc.save()

	if removed_emails:
		for dn in frappe.get_all("Notification", filters={"is_standard": 0, "channel": "System Notification"}, pluck="name"):
			if dn not in touched_to and _strip_removed_emails(notif := frappe.get_doc("Notification", dn), removed_emails):
				notif.save()
				dirty = dirty or dn == _BY_KEY["outage"]["docname"]

	if dirty or rm_titles:
		_enqueue("bizhub_erp.outbound_notify.sync_runtime_snapshot", remove_titles=rm_titles)
	return read_messages()


@frappe.whitelist(methods=["POST"])
def try_message(key: str) -> dict:
	"""先发一条看看：只发给当前点的人自己。"""
	frappe.get_doc("System Settings").check_permission("write")
	spec, docname = _resolve_kind(key)
	me = frappe.session.user
	if not _wechat_title_of(me):
		frappe.throw("您的账号还没绑微信号，先在「谁在收」里加上自己再试")
	label = spec["name"] if spec else (docname.removeprefix("BizHub ").strip() or docname)
	text = (str(_call_backend("POST", "/api/internal/outbound/build", {"kind": key}, timeout=60).get("text") or "").strip() or f"【试发】{label}") if (spec and key in ("morning", "evening", "attendance")) else f"【试发】{label}：有对应事件发生时会发到这里。"
	comp = _default_company()
	log = _new_log(me, "Company" if comp else "User", comp or me, f"{docname}｜try:{frappe.generate_hash(length=10)}", text)
	if (res := send_log(log.name, notif_name=docname)).get("status") != "sent":
		frappe.throw(str(res.get("detail") or "试发没发出去，请检查发微信通道"))
	return {"ok": True, "message": f"已发一条{label}到您的微信"}


@frappe.whitelist(methods=["POST"])
def start_person(channel: str = "wechat", user: str = "", name: str = "") -> dict:
	"""一次给齐加好友的码（图与附件目标单据）、一次性配对码与失效时刻。"""
	frappe.get_doc("System Settings").check_permission("write")
	if str(channel or "wechat").strip().lower() != "wechat":
		frappe.throw("这一版只支持加微信，飞书、钉钉、邮件下一版接上")
	code, expires_at = str(100000 + secrets.randbelow(900000)), (now_datetime() + timedelta(seconds=900)).strftime("%Y-%m-%d %H:%M")
	app = _ensure_wechat_qr_app()
	qr = str(frappe.db.get_value("File", {"attached_to_doctype": "Connected App", "attached_to_name": app}, "file_url", order_by="creation desc") or "")
	frappe.cache.set_value(PAIR_PREFIX + code, {"code": code, "channel": "wechat", "status": "waiting", "expires_at": expires_at,
		"created_by": frappe.session.user, "user": str(user or "").strip(), "name": str(name or "").strip()}, expires_in_sec=900)
	return {"code": code, "channel": "wechat", "qr": qr, "qr_doctype": "Connected App", "qr_docname": app, "expires_at": expires_at, "expires_in": 900,
		"steps": ["请对方用微信扫这个码，加公司企业微信为好友", "弹出“同意会话内容存档”时，请对方点同意", f"请对方在 {expires_at[-5:]} 前把配对码 {code} 直接发过来"]}


@frappe.whitelist(methods=["GET"])
def person_status(code: str) -> dict:
	frappe.get_doc("System Settings").check_permission("write")
	clean = str(code or "").strip()
	return data if isinstance(data := (frappe.cache.get_value(PAIR_PREFIX + clean) if clean else None), dict) else {"status": "expired", "code": clean}


@frappe.whitelist(methods=["POST"])
def complete_pair(code: str, sender_id: str, sender_name: str = "") -> dict:
	"""企微存档收到 6 位配对码时调用：只认出对方并生成唯一备注名（status=need_remark），等平板改备注并试发通过后再入名单。"""
	_require_staff()
	c, sid, sname = str(code or "").strip(), str(sender_id or "").strip(), str(sender_name or "").strip()
	pair = frappe.cache.get_value(PAIR_PREFIX + c) if (c and sid) else None
	if not isinstance(pair, dict) or pair.get("status") != "waiting":
		return {"matched": False}
	target = pair.get("user") or frappe.db.get_value("User Social Login", {"provider": WECHAT_PROVIDER, "userid": sid}, "parent") or ""
	display = pair.get("name") or sname or f"微信用户{c[-4:]}"
	used = {str(r.get("username") or "").strip() for r in frappe.get_all("User Social Login", filters={"provider": WECHAT_PROVIDER}, fields=["username", "parent"]) if r.get("parent") != target}
	base = _UNSAFE_REMARK_RE.sub("", display).replace("微信", "")[:10] or "联系人"
	remark, idx = f"{base}微信", 2
	while remark in used:
		remark, idx = f"{base}{idx}微信", idx + 1
	updated = {**pair, "status": "need_remark", "user": target, "name": display, "remark": remark, "wechat_title": remark, "sender_id": sid, "sender_name": sname}
	frappe.cache.set_value(PAIR_PREFIX + c, updated, expires_in_sec=1800)
	return {"matched": True, **updated}


@frappe.whitelist(methods=["POST"])
def verify_person(code: str) -> dict:
	"""管理员在平板改完备注后点「发一条试试」：真发一条并确认送达，通过才写入账号与名单；没找到人绝不入名单。"""
	frappe.get_doc("System Settings").check_permission("write")
	c = str(code or "").strip()
	pair = frappe.cache.get_value(PAIR_PREFIX + c) if c else None
	if not isinstance(pair, dict) or pair.get("status") not in ("need_remark", "paired"):
		frappe.throw("配对码还没对上或已失效，请重新生成配对码")
	if pair.get("status") == "paired":
		return {"ok": True, **pair}
	remark, sid, display = str(pair["remark"]), str(pair["sender_id"]), str(pair.get("name") or pair["remark"])
	res = _call_backend("POST", "/api/internal/outbound/pair-verify", {"code": c, "user": pair.get("user") or remark, "remark_title": remark}, timeout=75)
	if not res.get("ok"):
		frappe.throw(str(res.get("message") or f"平板上还没有叫「{remark}」的人，备注改好再试"))
	target = pair.get("user") or frappe.db.get_value("User Social Login", {"provider": WECHAT_PROVIDER, "userid": sid}, "parent")
	udoc = frappe.get_doc("User", target) if (target and frappe.db.exists("User", target)) else frappe.get_doc(
		{"doctype": "User", "email": f"wx-{c}-{frappe.generate_hash(length=6)}@bizhub.local", "first_name": display, "enabled": 1, "send_welcome_email": 0, "user_type": "Website User"}).insert(ignore_permissions=True)
	if row := next((r for r in udoc.social_logins if r.provider == WECHAT_PROVIDER), None):
		row.username, row.userid = remark, sid
	else:
		udoc.append("social_logins", {"provider": WECHAT_PROVIDER, "username": remark, "userid": sid})
	udoc.save(ignore_permissions=True)
	updated = {**pair, "status": "paired", "user": udoc.name, "name": udoc.full_name or display, "warning": ""}
	frappe.cache.set_value(PAIR_PREFIX + c, updated, expires_in_sec=900)
	_enqueue("bizhub_erp.outbound_notify.sync_runtime_snapshot", titles=[remark])
	return {"ok": True, **updated}


@frappe.whitelist(methods=["GET"])
def qa_senders() -> dict:
	_require_staff()
	ask = set(frappe.get_all("Has Role", filters={"role": ASK_ROLE, "parenttype": "User"}, pluck="parent"))
	enabled = {u["name"]: u.get("full_name") or u["name"] for u in frappe.get_all("User", filters={"name": ["in", sorted(ask)], "enabled": 1}, fields=["name", "full_name"])} if ask else {}
	rows = frappe.get_all("User Social Login", filters={"parent": ["in", sorted(enabled)], "provider": WECHAT_PROVIDER}, fields=["parent", "username", "userid"]) if enabled else []
	return {str(r["userid"]).strip(): {"user": r["parent"], "name": enabled[r["parent"]], "wechat_title": str(r["username"]).strip()} for r in rows if str(r.get("userid") or "").strip() and str(r.get("username") or "").strip()}


@frappe.whitelist(methods=["GET"])
def runtime_alert_config() -> dict:
	_require_staff()
	dn = _BY_KEY["outage"]["docname"]
	if not frappe.db.exists("Notification", dn):
		return {"enabled": False, "recipients": []}
	notif = frappe.get_doc("Notification", dn)
	emails = [e for row in notif.recipients or [] for e in _emails(row.cc)]
	users = frappe.get_all("User", filters={"enabled": 1, "email": ["in", emails]}, fields=["name", "full_name"]) if emails else []
	return {"enabled": bool(notif.enabled), "recipients": [{"user": u["name"], "name": u.get("full_name") or u["name"], "wechat_title": t} for u in users if _wechat_ok(t := _wechat_title_of(u["name"]))]}


def sync_runtime_snapshot(titles=None, remove_titles=None):
	if str(frappe.conf.get("bizhub_backend_url") or "").strip():
		try:
			_call_backend("POST", "/api/internal/outbound/snapshot", {**runtime_alert_config(), "titles": list(titles or []), "remove_titles": list(remove_titles or [])}, timeout=15)
		except Exception:
			frappe.log_error(title="同步运行告警只读副本失败", message=frappe.get_traceback())


def _sent_today(event_type: str) -> bool:
	return bool(frappe.db.exists("Communication", [
		["bizhub_source_key", "like", f"wechat_out:{event_type}:%"],
		["bizhub_source_key", "not like", f"wechat_out:{event_type}:%:try_message:%"],
		["delivery_status", "in", ["Sent", "Sending"]],
		["communication_date", ">=", f"{now_datetime().date()} 00:00:00"],
	]))


def _kind_has_recipients(docname: str) -> bool:
	return bool(frappe.db.exists("Notification", docname) and (n := frappe.get_doc("Notification", docname)).enabled and any(str(r.cc or "").strip() for r in n.recipients or []))


def _retry_state(event_type: str, user: str, ref: str, log=None, *, check_wechat: bool = True) -> str:
	"""铃铛与往来记录共用判定：没绑微信、超 24 小时或渠道关着已定论算 done；Rejected 等 10 分钟；Sending 8 分钟内 wait。"""
	if check_wechat and not _wechat_ok(_wechat_title_of(user)):
		return "done"
	if log and (now_datetime() - get_datetime(log.creation) > timedelta(hours=24) or frappe.cache.get_value(f"{SETTLED_PREFIX}{log.name}")):
		return "done"
	ident = hashlib.sha256(f"{event_type}:{user}:{ref}".encode("utf-8")).hexdigest()[:24]
	row = frappe.db.get_value("Communication", [["bizhub_source_key", "like", f"wechat_out:{event_type}:%:{ident}"]], ["delivery_status", "modified"], as_dict=True)
	if not row:
		return "ready"
	st, ago = str(row.delivery_status or ""), now_datetime() - get_datetime(row.modified)
	if st == "Rejected":
		return "ready" if ago >= timedelta(minutes=10) else "wait"
	return "wait" if (st == "Sending" and ago < timedelta(minutes=8)) else "done"


def _deliver_alert(docname: str, event_type: str, dtype: str, dname: str, users: list[str], ref: str, text: str, *, sync: bool = False, retry_only: bool = False) -> tuple[bool, bool]:
	"""铃铛按「这个人＋这条编号」只建一次；已有且一天内未定论直接对原铃铛补发，没绑微信和渠道关着算有定论。"""
	subject, sent_any, logs, done_now = f"{docname}｜{ref}", False, {}, set()
	for u in users:
		existing = frappe.db.get_value("Notification Log", {"for_user": u, "subject": subject, "type": "Alert"}, ["name", "creation"], as_dict=True)
		if existing:
			logs[u] = existing
			if _retry_state(event_type, u, ref, existing) != "ready":
				continue
			log_name = existing.name
		else:
			if retry_only or _retry_state(event_type, u, ref, check_wechat=False) != "ready":
				continue
			log = _new_log(u, dtype, dname, subject, text)
			logs[u], log_name = log, log.name
			if not _wechat_ok(_wechat_title_of(u)):
				_settle(log_name)
				continue
		if sync:
			st = send_log(log_name, notif_name=docname).get("status")
			if st == "sent":
				sent_any = True
			if st in ("sent", "failed", "disabled"):
				done_now.add(u)
		else:
			_enqueue("bizhub_erp.outbound_notify.send_log", log_name=log_name, notif_name=docname)
	return sent_any, all(u in done_now or _retry_state(event_type, u, ref, logs.get(u)) == "done" for u in users)


def _dispatch(key: str, doc, *, ref: str, text: str, recorded: str = "", severity: str = "info", due_at: str = "", tax_link: str = "") -> bool:
	s = _BY_KEY[key]
	if not _kind_has_recipients(s["docname"]):
		return False
	doc.bizhub_notify_ref, doc.bizhub_notify_text = ref, text
	frappe.cache.set_value(f"{META_PREFIX}{key}:{ref}", {"recorded": recorded, "severity": severity, "due_at": due_at, "tax_link": tax_link}, expires_in_sec=86400)
	frappe.get_doc("Notification", s["docname"]).send(doc)
	return True


def _due_iso(key: str) -> tuple[str, str]:
	s = _BY_KEY[key]
	hm = _parse_daily_cron(frappe.db.get_value("Scheduled Job Type", {"method": s["job"]}, "cron_format") or s["cron"])[0] or _parse_daily_cron(s["cron"])[0]
	return hm, f"{now_datetime().date().isoformat()}T{hm}:00+08:00"


def _due_guard(key: str, time_key: str) -> tuple[str, str] | None:
	s = _BY_KEY[key]
	if _sent_today(s["event_type"]) or not _kind_has_recipients(s["docname"]):
		return None
	hm, due = _due_iso(time_key)
	now_hm = now_datetime().strftime("%H:%M")
	if now_hm < hm or (key != "evening" and _kind_has_recipients(_BY_KEY["evening"]["docname"]) and now_hm >= _due_iso("evening")[0]):
		return None
	return hm, due


def _run_brief(key: str):
	if not (due_info := _due_guard(key, key)):
		return
	hm, due = due_info
	if text := str(_call_backend("POST", "/api/internal/outbound/build", {"kind": key}, timeout=90).get("text") or "").strip():
		_dispatch(key, frappe.get_doc("Company", _default_company()), ref=f"{due[:10]}:{hm}", text=text, due_at=due)


def run_morning():
	_run_brief("morning")
	try:
		run_attendance(only_if_ready=now_datetime().strftime("%H:%M") < "08:45")
	except Exception:
		frappe.log_error(title="早报后考勤条触发失败", message=frappe.get_traceback())


def run_evening():
	_run_brief("evening")


def run_attendance(*, only_if_ready: bool = False) -> bool:
	if not (due_info := _due_guard("attendance", "morning")):
		return False
	built = _call_backend("POST", "/api/internal/outbound/build", {"kind": "attendance"}, timeout=60)
	text, ready = str(built.get("text") or "").strip(), bool(built.get("ready"))
	if not text or (only_if_ready and not ready):
		return False
	return _dispatch("attendance", frappe.get_doc("Company", _default_company()), ref=f"{due_info[1][:10]}:att", text=text, severity="info" if ready else "warning", due_at=due_info[1])


def notify_tax_news(trip, *, retry_only: bool = False):
	from bizhub_erp import tax_fetch

	s = _BY_KEY["tax"]
	if not _kind_has_recipients(s["docname"]):
		return
	notif = frappe.get_doc("Notification", s["docname"])
	for item in tax_fetch._news(trip):
		ref, text = str(item.get("id") or "").strip(), str(item.get("text") or "").strip()
		if not ref or not text:
			continue
		entity = str(item.get("entity") or "").strip()
		if entity and frappe.db.exists("Payer Entity", entity):
			edoc = frappe.get_doc("Payer Entity", entity)
			users, dtype, dname = list(dict.fromkeys(u for g in notif.get_list_of_recipients(edoc, {"doc": edoc}) for u in g)), "Payer Entity", entity
		else:
			# 仅共享钥匙到期无具体公司：只发给不限公司的收件人，若全都限了公司则发给全体税局收件人。
			all_cc = [e for r in notif.recipients or [] if not str(r.condition or "").strip() for e in _emails(r.cc)]
			any_cc = all_cc or [e for r in notif.recipients or [] for e in _emails(r.cc)]
			users, dtype, dname = (frappe.get_all("User", filters={"enabled": 1, "email": ["in", any_cc]}, pluck="name") if any_cc else []), "Company", _default_company()
		if not users:
			continue
		frappe.cache.set_value(f"{META_PREFIX}tax:{ref}", {"recorded": text, "severity": "info", "due_at": "", "tax_link": str(item.get("link") or "")}, expires_in_sec=86400)
		_deliver_alert(s["docname"], s["event_type"], dtype, dname, users, ref, text, retry_only=retry_only)


def notify_business_issue(doc, method=None):
	todo_key, before = str(doc.get("bizhub_todo_key") or "").strip(), doc.get_doc_before_save()
	if doc.status != "Open" or doc.flags.get("bizhub_tagging") or not todo_key or todo_key.startswith(("duty:desk:", "tax-fetch:")) or (before is not None and before.status not in ("Closed", "Cancelled")):
		return
	s = _BY_KEY["issue"]
	if not _kind_has_recipients(s["docname"]) or "异常" not in [t.strip() for t in str(frappe.db.get_value("ToDo", doc.name, "_user_tags") or "").split(",")]:
		return
	lock, subject = f"bizhub_issue_sent:{todo_key}", f"{s['docname']}｜{todo_key}"
	if frappe.cache.get_value(lock) or frappe.db.exists("Notification Log", {"subject": subject, "type": "Alert"}) or frappe.db.exists("Communication", [["bizhub_source_key", "like", "wechat_out:business_issue:%"], ["content", "like", f"%{todo_key}%"]]):
		return
	from bizhub_erp.attention_board import plain_text

	frappe.cache.set_value(lock, 1, expires_in_sec=300)
	_dispatch("issue", doc, ref=todo_key, text=f"有新异常\n{plain_text(doc.description)}"[:1500])


@frappe.whitelist(methods=["POST"])
def dispatch_mail_watch(ref: str, text: str, recorded: str) -> dict:
	_require_staff()
	s = _BY_KEY["mail"]
	if not _kind_has_recipients(s["docname"]):
		return {"sent": False, "settled": True}
	notif, comp = frappe.get_doc("Notification", s["docname"]), _default_company()
	cdoc = frappe.get_doc("Company", comp)
	if not (users := list(dict.fromkeys(u for g in notif.get_list_of_recipients(cdoc, {"doc": cdoc}) for u in g))):
		return {"sent": False, "settled": True}
	frappe.cache.set_value(f"{META_PREFIX}mail:{ref}", {"recorded": recorded, "severity": "info", "due_at": "", "tax_link": ""}, expires_in_sec=86400)
	sent_any, settled = _deliver_alert(s["docname"], s["event_type"], "Company", comp, users, ref, text, sync=True)
	return {"sent": sent_any, "settled": settled}


def _match_dynamic_notif(log) -> str:
	prefix, sep, _ = str(log.subject or "").partition("｜")
	if not (email := str(frappe.db.get_value("User", log.for_user, "email") or "").strip().lower()):
		return ""
	candidates = [prefix] if (sep and frappe.db.exists("Notification", {"name": prefix, "is_standard": 0, "channel": "System Notification"})) else frappe.get_all(
		"Notification", filters={"is_standard": 0, "channel": "System Notification", "enabled": 1, "document_type": log.document_type, "name": ["not in", list(_BY_DOCNAME)]}, pluck="name")
	for name in candidates:
		if any(email == e.lower() for cc in frappe.get_all("Notification Recipient", filters={"parent": name, "parenttype": "Notification"}, pluck="cc") for e in _emails(cc)):
			return name
	return ""


def deliver_from_log(log, method=None):
	if log.type != "Alert" or not log.for_user or log.flags.get("bizhub_sync_send"):
		return
	prefix, sep, _ = str(log.subject or "").partition("｜")
	if notif_name := (prefix if (sep and prefix in _BY_DOCNAME) else _match_dynamic_notif(log)):
		_enqueue("bizhub_erp.outbound_notify.send_log", log_name=log.name, notif_name=notif_name)


def send_log(log_name: str, notif_name: str = "") -> dict:
	"""只把谁、发什么转给后端 send_and_record_worktool_text（记录、防重、失败分类全由后端一处办）。"""
	if not str(frappe.conf.get("bizhub_backend_url") or "").strip() or not frappe.db.exists("Notification Log", log_name):
		_settle(log_name)
		return {"status": "disabled"}
	log = frappe.get_doc("Notification Log", log_name)
	prefix, sep, ref = str(log.subject or "").partition("｜")
	s = _BY_DOCNAME.get(notif_name or (prefix if sep else ""))
	dn = s["docname"] if s else (notif_name or (prefix if sep else ""))
	title = _wechat_title_of(log.for_user) if (dn and log.for_user) else ""
	if not _wechat_ok(title):
		_settle(log_name)
		return {"status": "disabled"}
	is_try = bool(sep and ref.startswith("try:"))
	if s:
		meta = frappe.cache.get_value(f"{META_PREFIX}{s['key']}:{ref}") or {}
		text, due = str(log.email_content or "").strip(), str(meta.get("due_at") or "")
		if s["key"] == "tax" and meta.get("tax_link") and not is_try:
			from bizhub_erp import tax_fetch

			text = text.replace(meta["tax_link"], tax_fetch._mint_code_link(ref))
		event_type, recorded, severity = s["event_type"], str(meta.get("recorded") or "") or None, str(meta.get("severity") or "info")
		idem = f"try:{s['key']}:{log.for_user}:{ref}" if is_try else (f"scheduled_brief:{log.for_user}:{event_type}:{due}" if due else f"{event_type}:{log.for_user}:{ref}")
		src = "try_message" if is_try else ("scheduled_brief" if due else event_type)
	else:
		from bizhub_erp.attention_board import plain_text

		text, due, recorded, severity = plain_text(log.email_content or log.subject), "", None, "info"
		event_type, idem, src = _rule_event_type(dn), f"{_rule_event_type(dn)}:{log.for_user}:{log.name}", ("try_message" if is_try else "rule_alert")
	recipient = str(frappe.db.get_value("User", log.for_user, "full_name") or log.for_user).strip()
	res = _call_backend("POST", "/api/internal/outbound/send", {
		"recipient_name": recipient, "recipient_user": log.for_user, "wechat_title": title, "text": text,
		"recorded": recorded, "event_type": event_type, "source": src, "severity": severity,
		"due_at": due, "idempotency_key": idem, "require_ready": bool(event_type in ("tax_fetch", "mail_watch") and not is_try),
	}, timeout=90)
	if res.get("status") == "disabled":
		_settle(log_name)
	if isinstance(comm := res.get("comm"), dict) and comm.get("bizhub_source_key"):
		vals = {"delivery_status": comm["delivery_status"], "content": comm["content"], "message_id": comm.get("message_id") or "", "communication_date": now_datetime().strftime("%Y-%m-%d %H:%M:%S")}
		if old := frappe.db.get_value("Communication", {"bizhub_source_key": comm["bizhub_source_key"]}, "name"):
			frappe.db.set_value("Communication", old, vals)
			cname = old
		else:
			cname = frappe.get_doc({"doctype": "Communication", "communication_type": "Communication", "communication_medium": "Chat",
				"sent_or_received": "Sent", "recipients": comm["recipients"], "subject": comm["subject"], "bizhub_source_key": comm["bizhub_source_key"], **vals}).insert(ignore_permissions=True).name
		if comm.get("error"):
			frappe.get_doc({"doctype": "Error Log", "method": f"微信没发出去：{comm['subject']}"[:140], "error": comm["error"], "reference_doctype": "Communication", "reference_name": cname}).insert(ignore_permissions=True)
		if not frappe.in_test and not frappe.flags.in_test:
			frappe.db.commit()
	return res
