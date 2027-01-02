"""按主体、月份调柠檬云官方命令行。凭据在已连接应用，逐月进度在同一趟任务里，登录验证只去官方页面。"""

import base64
from datetime import timedelta
from html import escape
from urllib.parse import quote

import frappe
import requests
from frappe.utils import add_days, add_months, cint, get_datetime, get_first_day, get_last_day, get_url, getdate, now_datetime
from frappe.utils.background_jobs import is_job_enqueued
from frappe.utils.password import get_decrypted_password

from bizhub_erp import tax_list
from bizhub_erp.attention_board import _DUTY_ROLES, OWNER_ROLE

APP, STORE = "柠檬云取票", tax_list.STORE
BANK = STORE + ":bank"  # 拉银行流水另用一个任务号：和取票同号的话，谁后点谁会被悄悄丢掉
ADMINS = [OWNER_ROLE, "System Manager"]
REMIND, GIVE_UP = timedelta(hours=2), timedelta(hours=24)
OPEN, CODE = "/api/method/bizhub_erp.tax_fetch.open_", "bizhub_tax_code:"
CONNECTORS = "/customize/connectors"


def _set(name):
	return frappe.db.get_default(name, STORE)


def _trip():
	return frappe._dict(frappe.parse_json(_set("trip") or "{}"))


def _keep(trip):
	from bizhub_erp.ledger_apply import execute

	frappe.defaults.set_default("trip", frappe.as_json(trip), STORE)
	# 编号每一轮都是新的：老板关掉的这一轮不再开，下一轮照样提醒（#5335）。只有老板本人去点才行的（``step``：按钮上的字、去哪）编成
	# login 类，直接摆进“要你处理”，值班台不领。为什么：它办不了，领了只会多问老板一句“今天要继续取吗”（2027-01-01，#5321）。
	execute({"actions": [{"op": "sync_todos", "scope": "tax-fetch", "roles": ADMINS, "reopen_closed": False, "items": [
		{"key": f"tax-fetch:{'login:' + one['own'] if one.get('own') else one['id']}",
			"description": "异常类型：税票自动取回<br>类别：待审<br>" + (f"对象：{escape(one['who'])}<br>" if one.get("who") else "")
			+ "原因：" + escape(one["note"] if one.get("own") else one["text"]).replace("\n", "<br>")
			+ ('<br><a href="{1}">{0}</a>'.format(*one["step"]) if one.get("step") else "")}
		for one in _news(trip) if one["todo"]]}]})
	try:
		from bizhub_erp.outbound_notify import notify_tax_news

		notify_tax_news(trip)
	except Exception:
		frappe.log_error(title="税局通知转发失败", message=frappe.get_traceback())


def _app():
	return frappe.db.get_value("Connected App", {"provider_name": APP})


def _key():
	return get_decrypted_password("Connected App", _app(), "client_secret")


@frappe.whitelist(methods=["POST"])
def save(payload=None):
	frappe.only_for("System Manager")
	given, name = {field: str(value or "").strip() for field, value in (frappe.parse_json(payload) or {}).items()}, _app()
	key, day = given.get("key"), cint(given.get("day") or _set("day") or 1)
	if not 1 <= day <= 28:
		frappe.throw("每月哪天取，请填 1 到 28")
	if not key and not name:
		frappe.throw("请填写钥匙")
	ours = tax_list._ours()  # 没填我方税号的，这里就停下说去哪填，不等到取的时候
	if key:
		# 这张单必填的两个网址收票用不上，填官网
		doc = frappe.get_doc("Connected App", name) if name else frappe.new_doc("Connected App")
		doc.update({"provider_name": APP, "client_id": "发票批量获取", "client_secret": key, "authorization_uri": "https://www.nmy.cn", "token_uri": "https://www.nmy.cn"})
		doc.save()
	frappe.defaults.set_default("day", day, STORE)
	for field, new in (("since", given.get("since")), ("expires", given.get("expires") or key and add_days(getdate(), 365))):
		if new:
			frappe.defaults.set_default(field, str(getdate(new)), STORE)
	names = _start(_set("since") if given.get("since") or not name else None, retry=True, ours=ours)
	return f"{'银行流水正在拉，拉完接着' if is_job_enqueued(BANK) else '正在'}取{names}的，几分钟后这一页会写结果。以后每月 {day} 号上午自己取"


@frappe.whitelist(methods=["POST"])
def pull_bank():
	"""点一下才拉一次银行流水，没有定时。和取票排同一条队，谁先点谁先跑。"""
	frappe.only_for("System Manager")
	if not _app():
		frappe.throw("请先把柠檬云的钥匙填好")
	if is_job_enqueued(BANK):
		frappe.throw("银行流水正在拉，拉完再点")
	frappe.enqueue("bizhub_erp.bank_fetch.pull", queue="long", timeout=7200, job_id=BANK, deduplicate=True)
	return "正在问柠檬云开了哪些银行账户，开了就接着拉流水，几分钟后这一页会写结果"


@frappe.whitelist(methods=["POST"])
def remove():
	frappe.only_for("System Manager")
	if name := _app():
		frappe.delete_doc("Connected App", name)
	_keep({})
	frappe.defaults.clear_default("bank", parent=STORE)
	return "已停用，钥匙已从账本里删掉"


@frappe.whitelist(methods=["GET"])
def status():
	frappe.has_permission("VAT Invoice", throw=True)
	if not _app():
		return {}
	trip = _trip()
	news = _news(trip)
	state = "waiting" if not news else "notice" if any(one["todo"] for one in news) else "ok"
	bank = _set("bank") or ""
	if "正在拉" in bank and not is_job_enqueued(BANK):
		bank += "，中途断了，再点一次接着拉"
	note = "。".join(filter(None, ["；".join(one["note"] for one in news) or "正在取", bank]))
	return {"state": state, "note": note, "at": trip.at, "since": _set("since"), "day": cint(_set("day")), "say": [{"id": one["id"], "text": one["text"][:1500], "link": one.get("link")} for one in news]}


def _ask_id(one):
	"""微信里说的哪一句：再提醒一次是新的一句。"""
	return f"{one['uscc']}:{one.get('again') or one['asked']}"


def _login_id(one):
	"""哪家公司的哪一次登录：再提醒也还是这一次，待办不另开，先发的链接照样能点。"""
	return f"{one['uscc']}:{one['asked']}"


def _news(trip):
	news = []
	for one in trip.get("run") or []:
		if one.get("link"):
			# 不说“登录过期了”：老板会当成天天都要填（所有者 2027-01-01，#5321）。
			note, page = f"要取{one['entity']}的税票，每月自动取一次。请您填一次手机验证码，填完自动取完，这家这个月不再找您", f"{OPEN}login?uscc={one['uscc']}"
			link = get_url(page)
			news.append({"id": _ask_id(one), "todo": True, "note": note, "link": link, "text": f"{'还没填：' if one.get('again') else ''}{note}。点这里填：{link}",
				"own": _login_id(one), "who": one["entity"], "entity": one["entity"], "step": ("去填验证码", page)})
	for uscc, fail in (trip.get("failed") or {}).items():
		# 第五格是哪一次登录，满一天没填停下的才有：还是老板那一步没做，接着用原来那条待办。
		late = {"own": f"{uscc}:{fail[4]}", "who": fail[3], "step": ("去点“试一下”再取", CONNECTORS)} if len(fail) > 4 else {}
		entity_info = {"entity": fail[3]} if len(fail) > 3 else {}
		news.append({"id": f"{uscc}:{fail[1]}", "todo": True, "note": fail[2], "text": fail[2], **entity_info, **late})
	if day := trip.get("key_ends"):
		note = f"柠檬云的钥匙 {day} 到期，请先新建一把，到“定制 → 连接器 → 柠檬云”换上"
		news.append({"id": f"key:{trip['month']}", "todo": True, "note": note, "text": note, "own": f"key:{trip['month']}", "step": ("去换钥匙", CONNECTORS)})
	if trip.get("at") and (trip["said"] or trip["more"]):
		entities = sorted(frappe.get_all("Payer Entity", pluck="name"), key=len, reverse=True)
		more_by, matched_more = trip.get("more_by") or {}, set()
		for line in trip["said"]:
			ent = next((e for e in entities if line.startswith(e)), "")
			ent_more = list(more_by.get(ent) or []) if ent else []
			if ent:
				matched_more.add(ent)
			note = "取票结果。" + line + (f"。{len(ent_more)} 处要看" if ent_more else "")
			news.append({"id": f"{trip['at']}:{ent}" if ent else trip["at"], "todo": bool(ent_more), "note": note,
				"text": "\n".join([note, *ent_more]), **({"who": ent, "entity": ent} if ent else {})})
		leftover = [m for e, rows in more_by.items() if e not in matched_more for m in rows] if more_by else (trip["more"] if not trip["said"] else [])
		if leftover:
			note = f"取票结果。{len(leftover)} 处要看"
			news.append({"id": trip["at"], "todo": True, "note": note, "text": "\n".join([note, *leftover])})
	return news


def _official(one):
	"""柠檬云的官方验证链接里带着整把钥匙，存的时候挖掉了，只在跳转那一下填回去。"""
	return one["link"].replace("{key}", quote(base64.b64encode(_key().encode()).decode(), safe=""))


def _mint_code_link(id: str) -> str:
	key = frappe.generate_hash()
	login = next((_login_id(one) for one in _trip().run or [] if one.get("link") and _ask_id(one) == id), id)
	frappe.cache.set_value(CODE + key, login, expires_in_sec=int(GIVE_UP.total_seconds()))
	return get_url(f"{OPEN}code?uscc={quote(id.split(':')[0])}&key={key}")


@frappe.whitelist(methods=["POST"])
def code_link(id: str):
	"""发微信那一刻才给的限时链接。status 有权看税票的员工都读得到，所以不放那里；这里只认老板和发微信的程序账号。"""
	frappe.only_for([*ADMINS, _DUTY_ROLES[0]])
	return _mint_code_link(id)


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
def open_code(key=None, uscc=None):
	"""凭限时链接去官方验证页，不登录任何账号。发串、限时照官方的邮件链接登录（frappe/www/login.py 的 login_via_key），
	参数也叫 key，报错时框架自己会遮住。不照它用后删：老板点开又误关了，回来得能再点（所有者 12-31）。点了按钮才跳：微信会先替人打开一遍网址做检查。
	串对着哪一次登录，再提醒一次先发的照样能用；填好、停下以后就对不上了。不限次数：串有 224 位，猜不出来，限了反而会把同一个出口的老板挡在外面。"""
	key, uscc = str(key or ""), str(uscc or "")
	asked = frappe.cache.get_value(CODE + key)
	one = next((one for one in _trip().run or [] if one.get("link") and _login_id(one) == asked), None)
	if one and frappe.request.method == "POST":
		frappe.local.response.update(type="redirect", location=_official(one))
	elif one:
		frappe.respond_as_web_page("填税局验证码", f"""
			要取{escape(one['entity'])}的税票，每月自动取一次。点下面的按钮，到柠檬云的官方页面填手机验证码，填完自动取完，这家这个月不再找您。不小心关了，回来再点一次就行，别转发给别人。
			<form method="post" action="{OPEN}code" style="margin-top: 20px">
			<input type="hidden" name="key" value="{escape(key)}"><input type="hidden" name="uscc" value="{escape(uscc)}">
			<input type="hidden" name="csrf_token" value="{frappe.sessions.get_csrf_token()}">
			<button class="btn btn-primary btn-block">去填验证码</button></form>""", primary_action="")
	else:
		why = "验证码已经填好了，或者满一天没填停下了。" if asked else "链接一天内有效，这个过期了，或者网址没复制全。"
		frappe.respond_as_web_page("这个链接不能用了", why + "还没填的，登录必知也能接着去填。",
			primary_action=f"{OPEN}login?uscc={quote(uscc)}", primary_label="登录必知去填")


@frappe.whitelist(allow_guest=True, methods=["GET"])
def open_login(uscc=""):
	"""备用的那条，待办和连接器页也用：先核是老板本人登录着，再跳去官方验证页。"""
	if frappe.session.user == "Guest":
		target = "/login?redirect-to=" + quote(f"{OPEN}login?uscc={quote(uscc)}", safe="")
	else:
		frappe.only_for(ADMINS)
		due = [one for one in _trip().run or [] if one.get("link") and uscc in ("", one["uscc"])]
		# 没说哪家、又不止一家等着填的，去工作台自己挑：每家一条，各有各的按钮。
		target = _official(due[0]) if len(due) == 1 else "/messages/attention?tab=todo" if due else CONNECTORS
	frappe.local.response.update(type="redirect", location=target)


def tick():
	trip, now = _trip(), now_datetime()
	month = now.strftime("%Y-%m")
	# 一家补到了本月，另一家可能还停在上月。失败的等人工重试或下一轮。
	failed = trip.failed or {}
	due = (trip.month != month or any(fail[1][:7] < month for fail in failed.values())
		or any(day[:7] < month and tax not in failed for tax, day in (trip.done or {}).items()))
	if _app() and (trip.run or now.day >= cint(_set("day")) and due):
		_start()
	elif trip:
		try:
			from bizhub_erp.outbound_notify import notify_tax_news

			notify_tax_news(trip, retry_only=True)
		except Exception:
			frappe.log_error(title="税局通知补发失败", message=frappe.get_traceback())


def _start(since=None, retry=False, ours=None):
	old, month = _trip(), now_datetime().strftime("%Y-%m")
	if since or retry or not old.run:
		ours = ours or tax_list._ours()
		# 税号能改，断点跟开票主体走。旧进度只有税号，认不回的从配置起点补，不猜是哪家公司。
		active = {one["entity"]: one for one in old.run or []} if not since else {}
		failed = {} if since else old.failed or {}
		by_entity = {fail[3]: fail for fail in failed.values() if len(fail) > 3}
		legacy = {tax: fail for tax, fail in failed.items() if len(fail) < 4}
		done = {tax: day for tax, day in (old.done or {}).items() if tax in ours} if not since else {}
		resume = active or retry and failed
		trip = frappe._dict(month=month, run=[], failed={}, done=done,
			said=old.said if resume else [], more=old.more if resume else [])
		floor = _set("since") or ""
		fallback = floor or min((v[0] for v in legacy.values()), default=str(get_first_day(add_months(getdate(), -1))))
		for uscc, row in ours.items():
			if one := active.get(row.name):
				if one["uscc"] != uscc:
					one.update(uscc=uscc, link=None, asked=None, again=None)
				trip.run.append(one)
				continue
			fail = by_entity.get(row.name) or legacy.get(uscc)
			last = done.get(uscc)
			if not fail and last and (resume or not retry and last[:7] == month):
				continue
			if fail and not retry and fail[1][:7] == month:
				trip.failed[uscc] = fail
				continue
			if old.done is None and old.month and not failed:
				last = old.month + "-01"
			start = since or (fail[0] if fail else last or fallback)
			trip.run.append({"uscc": uscc, "entity": row.name, "since": max(start, floor), "new": 0, "loose": 0, "bare": 0})
		if retry and not trip.run:
			frappe.throw("没有可以续取的开票主体，请核对主体与税号")
		_keep(trip)
		if not trip.run:
			return
	frappe.enqueue("bizhub_erp.tax_fetch.step", queue="long", timeout=7200, job_id=STORE, deduplicate=True, enqueue_after_commit=True)
	if retry:
		return "、".join(one["entity"] for one in trip.run)


def step():
	trip = _trip()
	for one in list(trip.run or []):
		said = _company(trip, one)
		if said is not None:
			trip.run.remove(one)
			if said:
				trip.said.append(one["entity"] + said)
		if not trip.run:
			now, expires = now_datetime(), _set("expires")
			trip.month, trip.at = now.strftime("%Y-%m"), str(now)
			if getdate(expires) <= getdate(add_days(now, 35)):  # 下个月再说就晚了
				trip.key_ends = expires
		_keep(trip)
		frappe.db.commit()  # 后台任务：存一步算一步，断了从这里接着取。网页接口不在中途提交，由官方在请求结束时统一提交


def _company(trip, one):
	while getdate(one["since"]) <= getdate():
		until = min(getdate(get_last_day(one["since"])), getdate())
		answer, now = _ask(one["uscc"], one["since"], str(until)), now_datetime()
		if answer["state"] == "login":
			one.update(link=answer["link"], asked=one.get("asked") or str(now))
			waited = now - get_datetime(one["asked"])
			if waited < GIVE_UP:
				if waited >= REMIND:
					one["again"] = one.get("again") or str(now)
				return None
			answer["why"] = "提醒了两次，一天没填验证码，这次先不取，下个月自己从这里接着取"
		elif answer["state"] == "ok":
			try:
				got = tax_list.book([(file["name"], base64.b64decode(file["content"])) for file in answer["files"]])
			except Exception as exc:  # 不接住的话，每十分钟会重取一次、再扣一次次数
				frappe.db.rollback()
				frappe.log_error(f"税票取回来了，没记成：{one['entity']}")
				answer.update(state="failed", why=frappe.utils.strip_html_tags(str(exc)) if isinstance(exc, frappe.ValidationError) else "取回来了，记账时出错，请让装系统的人看")
		if answer["state"] != "ok":
			trip.setdefault("failed", {})[one["uscc"]] = [one["since"], str(now), f"{one['entity']}新增 {one['new']} 张，{one['since'][:7]} 起没取成：{answer['why']}", one['entity'],
				*([one["asked"]] if answer["state"] == "login" else [])]
			return ""
		one["new"] += len(got["new"])
		one["loose"] += sum(line["loose"] for line in got["new"])
		one["bare"] += got["bare"]
		# 对不上的每张已单独开了一条待审，这里只报个数；再抄一遍就多出一条满是票号、老板答不了的（#5313）。
		one["apart"] = one.get("apart", 0) + sum(bool(line.get("asked")) for line in got["differs"])
		diff_lines = [f"{line['date']} {line['party']} {line['total']:,.2f}（票号 {line['number']}）：{line['why']}" for line in got["differs"] if not line.get("asked")]
		if diff_lines:
			trip.more += diff_lines
			trip.setdefault("more_by", {}).setdefault(one["entity"], []).extend(diff_lines)
		if until == getdate():
			trip.setdefault("done", {})[one["uscc"]] = str(get_first_day(until))
			return f"新增 {one['new']} 张" + (f"，{one['loose']} 张没挂上单" if one["loose"] else "") + (f"，{one['bare']} 张还缺原件" if one["bare"] else "") + (f"，{one['apart']} 张和账上对不上，已单独提醒" if one["apart"] else "")
		one.update(since=str(add_days(until, 1)), link=None, asked=None, again=None)
		_keep(trip)
		frappe.db.commit()
	return "还没到设定的起始日"


def _ask(uscc, since="", until="", name="invoice-fetch-and-risk-analysis", **more):
	try:
		reply = requests.post("http://tax-fetch:8080", timeout=3600, json={
			"name": name, "key": _key(), "uscc": uscc, "since": since, "until": until, **more})
		reply.raise_for_status()
		return reply.json()
	except requests.RequestException:
		return {"state": "failed", "why": "取票的程序没开着，请让装系统的人看"}
