from urllib.parse import parse_qs, urlparse

import frappe
from frappe.rate_limiter import rate_limit


def active_role_recipients(roles, *, required=True):
	users = frappe.get_all("Has Role", filters={"parenttype": "User", "role": ["in", roles],
		"parent": ["!=", "Administrator"]}, pluck="parent") if roles else []
	active = frappe.get_all("User", filters={"name": ["in", users], "enabled": 1}, pluck="name") if users else []
	# 关注、退货案只派给第一个人，所以老板排最前，其余按字母。为什么：以前全按字母，关注会派给一个没人用的
	# 管理员账号，老板在账本自带的待办里看不到（#5062）。
	from bizhub_erp.attention_board import OWNER_ROLE

	owners = set(frappe.get_all("Has Role", filters={"parenttype": "User", "role": OWNER_ROLE}, pluck="parent"))
	recipients = sorted(set(active) - {"Administrator", "Guest"}, key=lambda user: (user not in owners, user))
	if required and not recipients:
		frappe.throw("待办角色没有启用的经办人，请核对角色和账号")
	return recipients


# 纯只读号（只挂下面这几个只读角色，外加系统自动给的角色）不能建、改、删待办、便签、附件。
# 为什么：E3 实测（12-21）Frappe 自带权限把待办、附件给了 All 角色，便签给了 Desk User，只读号经接口能建、改、删。
# 那几行 All 权限不动（录单岗、值班台、所有者照常指派和上传），只按角色把纯只读号的写拦下；
# ERPNext 自己连带建的（不核权限，比如预先生成的报表文件、指派）不受影响。
READONLY_ROLES = frozenset({"BizHub 只读查询", "BizHub 只读查看", "BizHub 库存结存报表只读"})
_AUTOMATIC_ROLES = frozenset({"All", "Guest", "Desk User", "BizHub 问总管"})


def readonly_side_table_permission(doc, ptype=None, user=None, debug=False):
	if ptype not in ("create", "write", "delete"):
		return True
	roles = set(frappe.get_roles(user)) - _AUTOMATIC_ROLES
	return not roles or not roles <= READONLY_ROLES


@frappe.whitelist()
def translate(texts: str | list | None = None, context: str | None = None) -> dict[str, str]:
	"""把页面上要显示的 ERPNext 原词（客户分组、地区、计量单位这类）按登录账号的语言翻好返回。

	用的是 ERPNext／Frappe 自带的翻译（frappe._），新前端不自己写翻译；一次最多 200 个词，只翻字符串。
	给了 context（比如 "UOM"）就先找带这个场合的译法，没有再找通用的：同一个词在别处另有意思时（Set 是“套”也是“设置”）不串。
	扩展包自己补的译法在 translations/zh.csv，和 ERPNext 后台共用一份。
	"""
	words = frappe.parse_json(texts) if isinstance(texts, str) else (texts or [])
	return {word: frappe._(word, context=context) for word in words[:200] if isinstance(word, str) and word}


def boot_data() -> dict:
	"""登录后页面要的几样：当前是谁、公司、企业配置包、能不能写账、站点时区，以及防伪令牌。

	桌面版登录后调 desktop_boot 取这一份。
	"""
	from bizhub_erp.production_config import production_profile

	company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
	pack = frappe.conf.get("bizhub_profile_pack")
	if pack and pack.get("customViews"):
		from copy import deepcopy

		from bizhub_erp.customize import prepare_page

		# 整页同放同收，避免删掉一份来源后仍把另一份当作全部。不能修改站点共享配置。
		pack = dict(pack, customViews=[v for v in deepcopy(pack["customViews"]) if "layout" not in v or not prepare_page(v, company)])
	return {
		"csrf_token": frappe.sessions.get_csrf_token(),
		"user": frappe.session.user,
		"default_company": company,
		# 企业私有的标签和图标登记（品类专色这类）：镜像公开所以不打包，部署时由私有层写进站点配置；没有就是空。
		"bizhub_profile_pack": pack,
		"bizhub_production_profile": production_profile(),
		# 写入页的按钮能不能点：有“BizHub 页面写账”角色。页面直接调扩展包的直写方法 sales_money.*（T9），
		# 方法自己再核一遍角色；不再经老后台、不要后端地址和钥匙（销售的钱切成只认 ERPNext 那天起）。
		"bizhub_page_write": "BizHub 页面写账" in frappe.get_roles(),
		# 站点时区（System Settings 的 time_zone）：页面上的“今天”、今年、按月分组都按它算，不按浏览器所在时区。
		"time_zone": frappe.utils.get_system_timezone(),
	}


@frappe.whitelist(methods=["GET"])
def desktop_boot() -> dict:
	"""给已登录的后台用户及指定只读角色返回桌面启动数据，写账能力仍按角色判断。"""
	_require_staff()
	return boot_data()


@frappe.whitelist(methods=["POST"])
def link_vouchers(name: str, links: list | str, status: str, modified: str) -> None:
	"""人点了入账，系统把记成的单挂回那条来件（后台 ``message_store.restate_messages`` 调）。

	为什么不让他自己写：“挂了哪些单”这一栏只有管理员和收件账号能改，老板、财务去写，账本不报错、悄悄丢掉；岗位权限不另加（#5206）。
	只替他挂单：来件要他本人看得到、改得了，新挂的单要他看得到、正式记着；已挂着的只有作废了、删掉了才撤。"""
	doc = frappe.get_doc("Communication", name, for_update=True)
	doc.check_permission("read")  # 光核“改”，官方不看它挂在哪家公司、哪张单上，会改到本人看不到的来件
	doc.check_permission("write")
	own = doc.has_permlevel_access_to("timeline_links", permission_type="write")  # 官方本来就让他写这一栏的（管理员），挂什么照官方；生产那边的单没有“提交”
	old, new = ({(row.get("link_doctype"), row.get("link_name")) for row in rows} for rows in (doc.timeline_links, frappe.parse_json(links)))
	for voucher in new - old:
		target = frappe.get_doc(*voucher)
		target.check_permission("read")
		if not own and not (target.meta.is_submittable and target.docstatus == 1):
			frappe.throw("只能挂正式记着的单，草稿、作废的和不是单据的都不行")
	state = {voucher: frappe.db.get_value(*voucher, "docstatus") for voucher in old}
	new = {voucher for voucher in old | new if voucher not in old or state[voucher] is not None and (voucher in new or state[voucher] != 2)}
	doc.update({"timeline_links": [{"link_doctype": kind, "link_name": voucher} for kind, voucher in sorted(new)], "status": status, "modified": modified})
	doc.save(ignore_permissions=True)


@frappe.whitelist(methods=["GET"])
def agent_instructions() -> str:
	"""系统设置里“给 AI 的说明”那一段文字，和官方发给外部 AI 的是同一段。

	为什么单开一个口：总管、读单这些后台助手用的是只读账号，没有系统设置的读权，直接读被拒，
	公司写的规矩就送不到；给只读岗位开整张系统设置又放得太宽。
	"""
	_require_staff()
	return frappe.db.get_single_value("System Settings", "agent_instructions") or ""


def _require_staff() -> None:
	user = frappe.session.user
	if not user or user == "Guest" or not (
		frappe.get_cached_value("User", user, "user_type") == "System User"
		or set(frappe.get_roles()) & {"BizHub 只读查看", "BizHub 库存结存报表只读"}
	):
		raise frappe.PermissionError


# 扫码登录：已登录的手机出一张一次性登录码，平板（浏览器或 App）扫了就以同一个账号登录（所有者 12-09，议题 #3990）。
# 为什么这样做：平板被微信桥接藏了键盘输不了密码。码用 ERPNext 自带“邮件链接登录”的底层出（frappe.www.login 的
# _generate_temporary_login_link：码 56 位随机、存缓存到点作废）；登录后是和输密码一样的会话，按系统设置“会话有效期”记住，
# 改密码退出所有会话或在用户表单里退出那条会话就失效，每次登录记进活动日志。
# 这里只补自带没有的：给“当前登录的自己”出码（自带只能发邮件）、同一账号只留一张有效码、关卡片立刻作废，
# 以及用码登录的入口（见 device_login）。
DEVICE_LOGIN_MINUTES = 2
_DEVICE_LOGIN_SLOT = "bizhub_device_login_key:{}"


def _drop_device_login_key(user: str) -> None:
	slot = _DEVICE_LOGIN_SLOT.format(user)
	key = frappe.cache.get_value(slot)
	if key:
		frappe.cache.delete_value([f"one_time_login_key:{key}", f"one_time_login_redirect:{key}"])
	frappe.cache.delete_value(slot)


def api_token_call() -> bool:
	"""这次请求带接口钥匙或 OAuth 令牌（Authorization 头），不是浏览器里真人登录的会话。"""
	request = getattr(frappe.local, "request", None)
	return bool(request and request.headers.get("Authorization"))


def _request_origin() -> str:
	"""平板要打开的网址用页面自己的网址开头（浏览器每次 POST 都带 Origin）。

	不用自带拼的网址：门口网关把 Host 换成了内部站点名，自带拼出来的域名平板打不开。
	"""
	parsed = urlparse(frappe.get_request_header("Origin") or "")
	if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.path not in ("", "/"):
		raise frappe.PermissionError
	return f"{parsed.scheme}://{parsed.netloc}"


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=20, seconds=60 * 60)
def device_login_qr() -> dict:
	"""给当前登录的自己出一张一次性登录二维码：两分钟内有效，扫过一次就作废，再出一张时上一张作废。"""
	from frappe.twofactor import get_qr_svg_code
	from frappe.www.login import _generate_temporary_login_link

	user = frappe.session.user
	# 只给浏览器里真人登录的会话出码：E3 实测（12-21）只读号拿接口钥匙经 REST 调这里能换出浏览器会话，
	# 让“只认真人会话”的确认绕过去。接口钥匙、OAuth 令牌一律拒。
	if not user or user == "Guest" or api_token_call():
		raise frappe.PermissionError
	origin = _request_origin()
	_drop_device_login_key(user)
	link = _generate_temporary_login_link(user, DEVICE_LOGIN_MINUTES)
	key = parse_qs(urlparse(link).query)["key"][0]
	frappe.cache.set_value(_DEVICE_LOGIN_SLOT.format(user), key, expires_in_sec=DEVICE_LOGIN_MINUTES * 60)
	url = f"{origin}/app/login?device_key={key}"
	return {"url": url, "svg": get_qr_svg_code(url).decode(), "expires_in": DEVICE_LOGIN_MINUTES * 60}


@frappe.whitelist(methods=["POST"])
def revoke_device_login_qr() -> None:
	"""关掉二维码卡片时调：还没被扫的那张立刻作废。"""
	user = frappe.session.user
	if not user or user == "Guest":
		raise frappe.PermissionError
	_drop_device_login_key(user)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=30, seconds=60 * 60)
def device_login(key: str) -> dict:
	"""平板扫码后在登录确认页点“确认登录”时调：凭一次性登录码登录，成功回 ok，页面自己进工作台。

	为什么不用自带 login_via_key：正式站这版 Frappe（v16.55）的 login_via_key 登录后固定跳 ERPNext 桌面，
	而且用站点名拼完整网址，经门口网关后是内部站点名，平板打不开（读 v16.55.2 源码 frappe/www/login.py、frappe/utils/oauth.py 得出）。
	为什么只收 POST、要人点一下：二维码里的网址只是前端确认页；扫码软件、聊天软件常先替人打开一遍网址做安全检查或预览，
	码要是在打开网址时就用掉，真人再打开时已作废（一次性登录链接的通行做法：打开只显示页面，点按钮才用码）。
	其余照抄上游新版 login_via_key：同一个缓存键、取到即删（只能用一次）、同样 login_as。
	限频不用自带的“邮件链接登录每小时 5 次”：正式站 ERPNext 容器看到的来访地址全是网关同一个内网地址，
	全公司共用这 5 次，两三人各扫两次就满（12-09 本机取证）。码是 Frappe 随机生成、2 分钟作废、用一次即删，
	猜不中，限频只是兜底，放到每小时 30 次。
	"""
	cache_key = f"one_time_login_key:{key}"
	user = frappe.cache.get_value(cache_key) if isinstance(key, str) and key else None
	if not user:
		raise frappe.PermissionError
	frappe.cache.delete_value([cache_key, f"one_time_login_redirect:{key}"])
	frappe.local.login_manager.login_as(user)
	return {"ok": True}
