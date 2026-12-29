"""ERPNext 收付款和增值税发票直写共用的动作。"""

import hashlib
from html import escape
import json
import re

import frappe
from frappe.utils import flt

from bizhub_erp.api import api_token_call
from bizhub_erp.attention_keys import PAYMENT_ALLOCATION_REMAINDER, PROCUREMENT_WATCH
from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import DIRECTIONS, cents, check_void_vat_allocations
from bizhub_erp.document_change import dedicated_change, said_by
from bizhub_erp.ledger_apply import PAGE_WRITER_ROLE, VAT_FACE_FIELDS, WRITER_ROLE, _linked, booked_together, execute, vat_face_rows


def _request(payload) -> dict:
	if not ({WRITER_ROLE, PAGE_WRITER_ROLE} & set(frappe.get_roles())):
		frappe.throw("这个账号不能写账", frappe.PermissionError)
	return json.loads(payload or "{}") if isinstance(payload, str) else dict(payload or {})


def _digest(content) -> str:
	return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _source_key(request: dict, kind: str, content: dict) -> str:
	"""来源键：后端给了身份就用它；页面没给，按“经办人＋内容”算身份。后面接内容摘要。"""
	identity = str(request.get("source_key") or "").strip()
	if not identity:
		identity = f"{kind}:page:{_digest({'user': frappe.session.user, **content})[:24]}"
	return f"{identity}:{_digest(content)[:12]}"


def _company() -> str:
	return frappe.defaults.get_global_default("company") or frappe.get_all("Company", pluck="name", limit=1)[0]


def _run(request: dict, actions: list, summary: str, docs_key: str | None = None) -> dict:
	# 有人看过这几笔、确认这次是另一笔：同日同额防重只放行点了名的这几笔。以前答了也记不进，前一笔没流水号时怎么填都过不去（#4807）。
	frappe.flags.bizhub_distinct_from = [str(name) for name in request.get("distinct_from") or ()]
	frappe.flags.updater_reference = said_by(api_token_call() and request.get("actor"), request.get("basis"))
	result = execute({"preview": bool(request.get("preview")), "actions": actions, "files": request.get("files") or {}})
	docs = result.get("created") or {}
	return {"status": result["status"], "docs": docs, "cancelled": result.get("cancelled") or [], "summary": summary,
		**({"auto_allocated": result["auto_allocated"]} if result.get("auto_allocated") else {}),
		**({"name": docs.get(docs_key)} if docs_key else {})}


# 所有者 11-19：钱以每家总数为准。收付款挂哪张单、税票分到哪张单，调用方看不出（请求里带 ``auto_allocate``、没给挂接）时，
# 按单据记账日期从早到晚挂满，备注写这句；挂不下的才提醒（fixtures/notification.json 那两条）。
AUTO_NOTE = "看不出对应哪笔，按先后自动挂"
OVERPAID = f"{PROCUREMENT_WATCH}:{PAYMENT_ALLOCATION_REMAINDER}:"  # “是不是多付了”那条待办的编号，后面接付款单号


def _by_date(request: dict, payment_ref: str) -> list:
	"""收付款按先后自动挂：排在建收付款单后面，执行器用 ERPNext 自带付款对账的“分配”挂（ledger_apply._allocate_by_date）。"""
	return [{"op": "allocate_by_date", "doctype": "Payment Entry", "name": payment_ref, "note": AUTO_NOTE}] \
		if request.get("auto_allocate") else []


def _named_bills(request: dict, party_type: str, party: str, amount: float, booked=None) -> dict:
	"""这笔收付款说了付的是哪张：``original`` 是应收应付单、收发货单或订单的单号；同一批里刚记的那张，读单时还没有单号，
	后端认准了是同批的，给它的群消息号 ``original_message``（几条用逗号隔开）。先挂那张，多出来的再按先后。只有订单、还没开应收应付的是定金，
	同一批那张没记成应收应付的也一样：先留着，不挂到别的单上。单号对不上就停下问，不悄悄按先后挂到最早那张
	（收款 #5047；付款 #5041：合同和回单同一批来，钱挂到了年初的旧应付上）。
	``booked``：这笔早就记过、又送来一次。没挂出去的那部分补挂到说的那张；钱已经挂在别的单上、不够挂的停下说。
	为什么：合同后记的，先记的那笔付款一直留在预付，应付也一直欠着，没有别处会提醒。"""
	named, message = (str(request.get(key) or "").strip() for key in ("original", "original_message"))
	if not named and not message:
		return {}
	side, goods, act = ("Sales", "delivery_note", "收") if party_type == "Customer" else ("Purchase", "purchase_receipt", "付")
	bill, order = f"{side} Invoice", f"{side} Order"
	mine, out = {party_type.lower(): party, "company": _company(), "docstatus": 1}, {}
	bills = frappe.get_all(bill, filters=mine, or_filters=[[bill, "bizhub_source_message", "in", message.split(",")],
		*([bill, "bizhub_source_key", "like", f"%:src:msg%3A{number}:%"] for number in message.split(","))] if message else [[bill, "name", "=", named],
		[f"{bill} Item", goods, "=", named], [f"{bill} Item", frappe.scrub(order), "=", named]],
		fields=["name", "outstanding_amount", "posting_date", "bizhub_source_key"], distinct=True)
	owed = [row for row in sorted(bills, key=lambda row: (row.posting_date, row.name)) if flt(row.outstanding_amount) > 0]
	# 一条消息上有几票货，消息号分不出付的是哪票：照先后挂会挂到别的那票上（#5142）。一票货开成开票、不开票两张的算一票；一份采购合同本来就按行开几张应付，不这样问。
	if side == "Sales" and message and not booked and len({(row.bizhub_source_key or row.name).split(":invoice")[0] for row in owed}) > 1 and cents(amount) < cents(sum(flt(row.outstanding_amount) for row in owed)):
		frappe.throw(f"说的那条消息上有几张单（{'、'.join(row.name for row in owed)}），这笔不够付全部。在“原单号”里写上付的是哪张再入账；说不清是哪张就空着，按先后挂")
	for row in owed:
		if (left := flt((booked.unallocated_amount if booked else amount) - sum(out.values()), 2)) > 0:
			out[row.name] = min(left, flt(row.outstanding_amount))
	if booked:
		hung = {row.name for row in bills} & {name for (_kind, name), value in _linked(booked).items() if cents(value) > 0}
		if not hung and cents(sum(out.values())) < cents(min(amount, sum(flt(row.outstanding_amount) for row in owed))):
			frappe.throw(f"这笔{act}款已经记过（{booked.name}），钱挂在别的单上，剩下的不够挂 {'、'.join(row.name for row in owed)}。"
				f"挂错了先到这笔{act}款上改挂接；没挂错就把“原单号”空着再入账")
		if not request.get("preview") and (hung or out) and (basis := request.get("basis") or booked.remarks) != booked.remarks:  # 挂上了，当时写的“先留作预付”不成立了
			frappe.db.set_value(booked.doctype, booked.name, "remarks", basis)
		return out
	if not out:
		if message and request.get("expense"):
			return out  # 费用多半没有账单，照常当时记成费用
		if not message and not frappe.db.exists(order, {**mine, "name": named, "per_billed": ["<", 100]}):
			frappe.throw(f"说是付 {named} 的，可是账上{party}没有这张单，或者已经{act}清了。在“原单号”里换成对的那张再入账；说不清是哪张就空着，按先后挂")
		what = "同一批里那张单的钱，那张没有能挂的应" if message else f"订单 {named} 的定金，还没开应"
		request.update(auto_allocate=False, basis="；".join(filter(None, (request.get("basis"), f"是{what}{act}，先留作预{act}"))))
	return out


def held(party_type: str, party: str) -> bool:
	"""供应方勾了“这家付款先挂着，不按先后挂，也不提醒”（``bizhub_no_unallocated_reminder``，由所有者勾选，付款暂挂后按发票匹配）：按先后挂、提醒都跳过它。读单、决定包、提醒同一个开关。"""
	return party_type == "Supplier" and bool(party) and bool(frappe.db.get_value("Supplier", party, "bizhub_no_unallocated_reminder"))


def _tail(party_type: str, party: str) -> float:
	"""剩这么多以内算对上：客户按客户栏的尾差（没填按 10 元），供应方一分也算。"""
	return flt(frappe.db.get_value("Customer", party, "bizhub_amount_tolerance") or 10) if party_type == "Customer" else 0


class AllocationReminder:
	"""收付款单、增值税发票多认几件事，给“付款可能多付了”“按先后也分不下”两条提醒的判断用（#4825）。

	为什么：账本现在只许提醒的判断看这张单自己，不许查库，也不认 abs。照旧写法一碰就整条报错：
	开票那条会把开票拦住，按天跑的那条会连累当天别的提醒。要查库的判断都写成单据上的一个属性。
	"""

	@property
	def party_held(self):
		return held(self.party_type, self.party)

	@property
	def beyond_tolerance(self):
		"""剩下没分的算不算数，见 ``_tail``；自家两个主体互开的票本来就没有应收应付可分，不算。"""
		if self.get("party_name") and frappe.db.exists("Payer Entity", self.party_name):
			return False
		return abs(round(flt(self.unallocated_amount), 9)) > _tail(self.party_type, self.party)

	@property
	def paid_in_full_again(self):
		"""付的正好是某张采购单的整张金额，付完那张单不欠了，这笔却还有余款：那张单先前抵过一截，多半是付全款时忘了扣定金
		（12-28 查出一笔，五个多月没人知道）。没票、票没到的预付没有这样的单，不算（所有者 12-28“只有真正多付了才需要提醒”）。"""
		return not frappe.db.exists("ToDo", {"bizhub_todo_key": OVERPAID + self.name}) and any(row.reference_doctype == "Purchase Invoice" and flt(row.total_amount, 2) == flt(self.received_amount, 2)
			and flt(frappe.db.get_value("Purchase Invoice", row.reference_name, "outstanding_amount"), 2) <= 0 for row in self.references)

	def validate_transaction_reference(self):
		"""银行户没流水号也能存：群里说收了、付了就先记，这一栏空着，空就是没有（所有者 12-07、12-10）。
		自带一律要填，以前只好塞内部编号，查重、催回单、打印再各猜一遍哪串是假的（#5090）。填了号的照自带核。"""
		if self.reference_no:
			super().validate_transaction_reference()


def _vat_room(doctype: str, filters: dict, *, named=(), reserved=None, lock=False) -> list:
	"""要开票的应收（应付），从早到晚，各带还差多少票（``left``，分）：不含勾了“不开发票”的、期初单（``named`` 点了名的除外：搬家前没开票的老货，
	票就开在它上面）；票面作废但仍留着的分配也占额度。只看本位币：税票按人民币开，外币单的原币额不能直接减。"""
	filters = {**filters, "docstatus": 1, "currency": frappe.get_cached_value("Company", filters["company"], "default_currency")}
	if frappe.get_meta(doctype).has_field("bizhub_no_vat_invoice"):
		filters["bizhub_no_vat_invoice"] = 0
	party = "supplier" if doctype == "Purchase Invoice" else "customer"
	targets = [row for row in frappe.db.get_values(doctype, filters, ["name", party, "posting_date", "grand_total", "currency", "bizhub_source_key", "return_against", "is_opening"],
		as_dict=True, order_by="posting_date asc, name asc", for_update=lock) if row.is_opening != "Yes" or row.name in named]
	used = {name: cents(amount) for name, amount in (reserved or {}).items()}
	for row in frappe.db.get_values("VAT Invoice Allocation", {"reference_doctype": doctype,
			"reference_name": ["in", [row.name for row in targets]], "docstatus": 1},
			["reference_name", "allocated_amount"], as_dict=True, for_update=lock) if targets else ():
		used[row.reference_name] = used.get(row.reference_name, 0) + cents(row.allocated_amount)
	for row in targets:
		row.left = cents(row.grand_total) - used.get(row.name, 0)
	rooms = {row.name: row for row in targets}
	for row in targets:  # 退的先抵原单还没开票的，抵不完的才等红字票：不抵，后来的票会挂到退光了的单上（正式账上已有五张）
		if (sold := rooms.get(row.return_against)) and (back := min(sold.left, -row.left)) > 0:
			sold.left, row.left = sold.left - back, row.left + back
	return targets


@frappe.whitelist(methods=["GET"])
def vat_gaps(doctype: str, company: str, party: str = "") -> list:
	"""“收票”页和读单问的那份 ``_vat_room``。"""
	for needed in (doctype, "VAT Invoice"):
		frappe.has_permission(needed, "read", throw=True)
	party_field = {reference: field for _type, reference, field in DIRECTIONS.values()}[doctype]
	return [{**row, "left": row.left / 100} for row in _vat_room(doctype, {"company": company, **({party_field: party} if party else {})})]


def _vat_rows_by_date(doc: dict, direction: str, amount: float, *, named=(), reserved=None, lock=False) -> tuple:
	"""同一账本、同一往来方，按未开票余额分配；我方开票主体不限制候选。返回分配行，和有一截故意没挂时的那句说明。
	``named``：这张票开的是哪几张，和收付款的“原单号”一个道理（``_named_bills``）：只挂那几张。单号对不上、都开满了就停下问。
	那几张不够票额的（没认全、被别的票占了、退光了），差的留着不挂：按先后猜到别的单上，那张自己的票来了又没处挂，一张串一张。尾差以内的零头同理。"""
	party_type, reference_doctype, party_field = DIRECTIONS[direction]
	targets = _vat_room(reference_doctype, {"company": doc["company"], party_field: doc["party"]}, named=named, reserved=reserved, lock=lock)
	picked = [row for row in targets if row.name in named]
	if set(named) - {row.name for row in picked} or named and not any(row.left > 0 for row in picked):
		frappe.throw(f"说这张票开的是 {'、'.join(named)}，可是账上{doc['party']}没有这张要开票的单，或者票已经开满了。在“原单号”里换成对的再入账；说不清是哪张就空着，按先后挂")
	left, rows, tail = cents(amount), [], cents(_tail(party_type, doc["party"]))
	exact = [row for row in targets if row.left == left]
	if len(exact) == 1 and not named:
		return [{"reference_doctype": reference_doctype, "reference_name": exact[0].name, "allocated_amount": left / 100}], ""
	sold = [row.name for row in picked if row.grand_total > 0]
	held = frappe.get_all("VAT Invoice Allocation", {"reference_doctype": reference_doctype, "reference_name": ["in", sold], "docstatus": 1},
		["parent", "reference_name", "allocated_amount"]) if sold else []
	taken = [f"{row.reference_name} 已被 {row.parent} 挂了 {flt(row.allocated_amount):,.2f}" for row in held] + [
		f"{row.name} 已退光" for row in picked if row.name in sold and row.left <= 0 and row.name not in {hung.reference_name for hung in held}]
	for row in picked or targets:
		if left <= (0 if picked or not rows or row.left == left == cents(row.grand_total) else tail):
			break
		if row.left > 0:
			take = min(row.left, left)
			rows.append({"reference_doctype": reference_doctype, "reference_name": row.name, "allocated_amount": take / 100})
			left -= take
	return rows, f"{'；'.join(taken) or '认出来的几张不够票额'}。差的 {left / 100:,.2f} 没挂，也没放到别的单上" if picked and left > tail else ""


def _note(doctype: str, name: str, basis: str, what: str, *, actor=None, old=None, **change) -> list:
	"""改单、改挂、改分配、作废的理由记时间线（同样文字已记过就不再记）。改数的给原单 ``old``、改成什么、谁办的 ``actor``：先核是不是
	老板定过的数，理由后面写清改了什么（``document_change.dedicated_change``）。页面上自报的不认，照登录的人算。"""
	text = str(basis or "").strip()
	if said := old and dedicated_change(old, api_token_call() and actor or "", **change):
		text = f'{text}{"。" if text else ""}{said}'
	return [{"op": "comment", "doctype": doctype, "name": name, "note": f"{what}：{text}"}] if text else []


def _bank_account(company: str, mode: str | None, *, receive: bool = False, entity: str | None = None) -> str:
	"""承兑不进银行户，记进应收票据：企业登记了科目的照登记的，付款方式上配了的照配的，都没有就认本公司叫“应收票据”的那一个。
	为什么按名字认：账本的付款方式只收银行、现金、应收三类科目，票据哪类都不是，配不上去（#5047）。"""
	default_account = frappe.db.get_value("Mode of Payment Account",
		{"parent": mode, "company": company}, "default_account") if mode else None
	spec = (frappe.conf.get("bizhub_profile_pack") or {}).get("acceptanceReceivableAccount") or {}
	if mode == "承兑" and (receive if spec else not default_account):
		named = {key: spec.get(key) or "" for key in ("account_number", "account_name")} if spec else {"account_name": "应收票据"}
		accounts = frappe.get_all("Account", filters={"company": company, **named, "root_type": "Asset", "disabled": 0, "is_group": 0},
			fields=["name", "account_type"], limit=2)
		if len(accounts) == 1 and accounts[0].account_type not in {"Bank", "Cash", "Receivable"}:
			if default_account and default_account != accounts[0].name:
				frappe.throw("承兑付款方式的默认科目与本公司登记的应收票据科目不同，请核对后再收款")
			return accounts[0].name
		frappe.throw("承兑要记在“应收票据”科目，账上没找到能用的，这笔没有记。请到账本后台的“科目表”，在应收账款那一组下面加一个叫“应收票据”的科目、"
			"科目类型空着，再来入账；已经有的，看是不是停用了、类型没空着，或者有两个同名的")
	if not default_account or mode == "转账":
		# 转账按付款主体专属银行户记账：多付款主体共用账套核算时，若主体通过会计维度过滤绑定了唯一银行户则入该户
		# （避免误落默认基本户，#3924）；别的方式自己填了账户的（现金、微信、支付宝）照它记，不然微信付的又进了银行户（#4795）。
		if bank := _entity_bank_account(company, entity):
			return frappe.db.get_value("Bank Account", bank, "account")
	if account := default_account or frappe.get_cached_value("Company", company, "default_bank_account"):
		return account
	# 公司没设默认银行账户：同 ERPNext 自带取法，全公司只有一个银行科目就用它，有几个就不替人选。
	if len(banks := _own_banks(company)) != 1:
		# 空着往下走，账本只会报“目标汇率是必填项”，看不出缺的是银行账户。
		frappe.throw("还没告诉系统转账的钱进出哪个银行账户。请到账本后台打开“公司”（Company），在“默认银行账户”里选一个再记；"
			"科目表里还没有银行户的，先在“科目表”的银行存款下面加一个")
	return banks[0]


def _own_banks(company: str) -> list:
	"""本公司在用的银行科目，微信、支付宝的钱包不算；只看有没有、是不是唯一，最多取两个。"""
	wallets = frappe.get_all("Mode of Payment Account", {"company": company, "parent": ["in", ["微信", "支付宝"]]}, pluck="default_account")
	return frappe.get_all("Account", {"company": company, "account_type": "Bank", "is_group": 0, "disabled": 0,
		"name": ["not in", wallets]}, pluck="name", limit=2)


def ensure_company_basics(doc, method=None):
	"""新公司存下来时，把程序记钱要用、ERPNext 开张时没有的两样补齐；已经有的公司不动。"""
	_ensure_own_entity(doc)
	_ensure_payment_modes()


def seed_company_basics():
	"""已经在用的公司，升级时补上（同 ensure_company_basics）。"""
	if company := frappe.db.get_value("Company", {}, "name", order_by="creation asc"):
		ensure_company_basics(frappe.get_doc("Company", company))


def _ensure_own_entity(doc):
	"""登记税票必选“我方主体”。一个主体都没有时，照公司名和税号补一个；已经登记过主体的公司不动。"""
	entities = frappe.get_all("Payer Entity", fields=["name", "tax_id"], limit=2)
	if not entities:
		frappe.get_doc({"doctype": "Payer Entity", "entity_name": doc.name, "tax_id": doc.tax_id}).insert(ignore_permissions=True)
	elif len(entities) == 1 and entities[0].name == doc.name and doc.tax_id and not entities[0].tax_id:
		frappe.db.set_value("Payer Entity", doc.name, "tax_id", doc.tax_id)


def _ensure_payment_modes():
	"""页面和读单要用“转账、现金、承兑、其他”，ERPNext 开张建的却是英文名，新公司勾“现金已收款”、读单记收付款
	都会说找不到付款方式。自带的英文名改成中文，缺的补上；停用的、已有中文名的不动。"""
	from frappe.model.rename_doc import rename_doc

	for old, new in {"Cash": "现金", "Wire Transfer": "转账", "Cheque": "支票", "Credit Card": "信用卡",
			"Bank Draft": "银行汇票"}.items():
		if frappe.db.get_value("Mode of Payment", old, "enabled") and not frappe.db.exists("Mode of Payment", new):
			rename_doc("Mode of Payment", old, new, ignore_permissions=True, show_alert=False)
	for name, kind in {"现金": "Cash", "转账": "Bank", "承兑": "Bank", "其他": "General"}.items():
		if not frappe.db.exists("Mode of Payment", name):
			frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": name, "type": kind}).insert(ignore_permissions=True)


def ensure_wallet_modes(company: str):
	"""微信、支付宝各有自己的付款方式和账户，收付的钱不再混进现金、银行户（#4795）；承兑记的“应收票据”科目也在这里补上（#5047）。
	通用版安装器装好、升级时各调一次；客户建过的接着用；配好的、停用的不动，有好几个的不替他挑。补不上的跳过，不挡升级：收到这种钱时会停下来问。"""
	from frappe.database.database import savepoint

	group = frappe.db.get_value("Account", {"company": company, "account_type": "Bank", "is_group": 1, "disabled": 0, "root_type": "Asset"})
	for name in ("微信", "支付宝"):
		with savepoint():
			mode = frappe.get_doc("Mode of Payment", name) if frappe.db.exists("Mode of Payment", name) else frappe.get_doc(
				{"doctype": "Mode of Payment", "mode_of_payment": name, "type": "Bank", "enabled": 1})
			if not mode.enabled or any(row.company == company for row in mode.accounts):
				continue
			wallets = frappe.get_all("Account", {"company": company, "account_type": ["in", ["Bank", "Cash"]], "disabled": 0,
				"is_group": 0, "account_name": ["like", f"{name}%"]}, pluck="name", limit=2)
			if not wallets and group and not frappe.db.exists("Account", {"company": company, "account_name": f"{name}钱包"}):
				wallets = [frappe.get_doc({"doctype": "Account", "company": company, "account_name": f"{name}钱包",
					"parent_account": group, "account_type": "Bank"}).insert(ignore_permissions=True).name]
			if len(wallets) == 1:
				mode.append("accounts", {"company": company, "default_account": wallets[0]})
				mode.save(ignore_permissions=True)
	with savepoint():
		if not frappe.db.exists("Mode of Payment Account", {"parent": "承兑", "company": company}) and not frappe.db.exists(
				"Account", {"company": company, "account_name": "应收票据"}):
			frappe.get_doc({"doctype": "Account", "company": company, "account_name": "应收票据", "parent_account": frappe.db.get_value(
				"Account", frappe.get_cached_value("Company", company, "default_receivable_account"), "parent_account")}).insert(ignore_permissions=True)
	# 没设默认银行账户的公司，账本自带的建单页也只在就一个银行科目时用它；多出钱包户以后把原来那一个写明。
	if len(banks := _own_banks(company)) == 1 and not frappe.db.get_value("Company", company, "default_bank_account"):
		frappe.db.set_value("Company", company, "default_bank_account", banks[0])


def _entity_bank_account(company: str, entity: str | None) -> str | None:
	"""付款主体自己的本公司银行户（Bank Account 单号），读 ERPNext 自带的会计维度过滤：哪个本公司在用银行户的科目
	“只允许”这个付款主体，就是它的户。不唯一或没配就是没有，照旧按付款方式。主体和户的对应只记在这份配置里，
	同一份配置还替 ERPNext 拦住别的主体记进这个户（防线）。"""
	from erpnext.accounts.doctype.accounting_dimension_filter.accounting_dimension_filter import get_dimension_filter_map

	if not entity:
		return None
	fieldname = frappe.db.get_value("Accounting Dimension", {"document_type": "Payer Entity"}, "fieldname")
	accounts = [account for (dimension, account), rule in get_dimension_filter_map().items()
		if dimension == fieldname and rule["allow_or_restrict"] == "Allow" and entity in rule["allowed_dimensions"]]
	banks = frappe.get_all("Bank Account", filters={"company": company, "is_company_account": 1, "disabled": 0,
		"account": ["in", accounts]}, pluck="name", limit=2) if accounts else []
	return banks[0] if len(banks) == 1 else None


def _bank_side(company: str, mode: str | None, *, receive: bool = False, entity: str | None = None) -> dict:
	"""收付款单银行侧的栏：收款 ``paid_to``、付款 ``paid_from`` 记哪个科目；用的是主体银行户时一并填原生“公司银行账户”栏
	（``bank_account``，ERPNext 据此带出开户行和账号）。收付款写口和一次办完写口都从这里取，账户只在这一处定。"""
	account = _bank_account(company, mode, receive=receive, entity=entity)
	side = {"paid_to" if receive else "paid_from": account}
	bank = _entity_bank_account(company, entity)
	if bank and frappe.db.get_value("Bank Account", bank, "account") == account:
		side["bank_account"] = bank
	return side


def source_message(value) -> str:
	"""来源消息：只存群消息号（``消息号`` 或 ``消息号:票号`` 都取冒号前那段）；没有就是空。"""
	text = str(value or "").strip().split(":", 1)[0]
	return text if text.isdigit() else ""


def payment_on_book(request, party_type, party, amount, posting, identity="") -> tuple:
	"""收付款记之前都先问这里。返回（账上那张单, 认单的结果）：点名 ``payment_entry`` 是来更正那一笔的，结果为空，改过的认改后的那张；
	没点名的问 ``same_one``，记过的原样认回，从来不改。读单带 ``rows``（一次读出的几笔），要问人的带回去问；页面上直接说给点的人听，
	他亲手录的就是要记，作废过的不拦。"""
	from bizhub_erp.same_one import same_one

	receive, rows = party_type == "Customer", request.get("rows")
	where = {"payment_type": "Receive" if receive else "Pay", "party_type": party_type, "company": _company()}
	target, seen = str(request.get("payment_entry") or "").strip(), {}
	while later := target and frappe.db.get_value("Payment Entry", {"amended_from": target}, "name", order_by="creation desc"):
		target = later
	if rows and target and frappe.db.get_value("Payment Entry", target, "docstatus") == 2:
		target = ""  # 要更正的那张已经作废，没有原单可改，照重记办
	if not target:
		frappe.db.get_value(party_type, party, "name", for_update=True)  # 同一家的收付款排着记
		rows = rows or [{"party": party, "amount": amount, "day": posting, "number": request.get("reference_no"),
			"messages": [message] if (message := source_message(request.get("source_message"))) else []}]
		seen = same_one({**{key: request.get(key) for key in ("index", "days", "distinct_from")}, "redo": request.get("redo") or not request.get("rows"),
			"doctype": "Payment Entry", "where": where, "rows": rows, "source_key": identity}, lock=True)
		if seen["status"] == "ask" and not request.get("rows"):
			frappe.throw(seen["fact"])
		target = seen["names"][0] if seen["status"] == "recorded" else ""
	old = frappe.get_doc("Payment Entry", target, for_update=True, check_permission="read") if target else None
	if old and (old.docstatus != 1 or any(old.get(field) != value for field, value in where.items())):
		frappe.throw(f"这笔单不是有效的{'客户收款' if receive else '供应方付款'} {target}")
	return old, seen


def payment_doc(party_type, party, amount, posting, said, key, references, basis="", message=None) -> dict:
	"""收款单、付款单只差方向和两头科目。``said``：付款方式、流水号、收付款主体。"""
	from erpnext.accounts.party import get_party_account

	receive, company, mode = party_type == "Customer", _company(), said["mode_of_payment"]
	return {"payment_type": "Receive" if receive else "Pay", "company": company, "party_type": party_type, "party": party,
		"posting_date": posting, "set_posting_time": 1, **_bank_side(company, mode, receive=receive, entity=said["entity"]),
		"paid_from" if receive else "paid_to": get_party_account(party_type, party if frappe.db.exists(party_type, party) else None, company),
		"paid_amount": amount, "received_amount": amount, "reference_no": said["reference_no"], "reference_date": posting,
		"mode_of_payment": mode or None, "payer_entity": said["entity"], "bizhub_source_key": key,
		"bizhub_source_message": source_message(message), "references": references, **({"custom_remarks": 1, "remarks": basis} if basis else {})}


def put_payment(request, party_type, party, links, masters=()) -> dict:
	"""记一笔收款、付款，两边走同一份。记过没有只问 ``payment_on_book``：
	- 记过、这次没改什么：原样认回；这次说了是哪张、当时没挂出去的，补挂上。
	- 点名 ``payment_entry`` 来更正的：按原单作废＋修订，没说的栏照旧，挂接和当场补记的费用跟过去。
	- 没记过的：先挂说了的那张，多出来的（带 ``auto_allocate``）按单据日期从早到晚挂满，挂不下的留作预收预付（所有者 11-19）。
	为什么并成一份：原来各抄一份，补挂只接了付款，客户先付定金、单子后到的一直挂着预收，没有别处会提醒（#5041、#5090）。"""
	from bizhub_erp.procurement_money import expense_bill, spent_on

	receive = party_type == "Customer"
	act, side, bill = ("收", "sales", "Sales Invoice") if receive else ("付", "procurement", "Purchase Invoice")
	amount, posting = flt(request.get("amount")), str(request.get("posting_date") or frappe.utils.today())[:10]
	if not party or amount <= 0:
		frappe.throw(f"{act}款要写{'客户' if receive else '供应方'}和大于 0 的金额")
	said = {key: str(request.get(key) or "").strip() for key in ("mode_of_payment", "reference_no", "entity")}
	refs = lambda rows: [{"reference_doctype": bill, "reference_name": name, "allocated_amount": value} for name, value in sorted(rows.items())]  # noqa: E731
	content = lambda: {party_type.lower(): party, "amount": amount, "posting_date": posting, "mode": said["mode_of_payment"],  # noqa: E731
		"reference_no": said["reference_no"], "entity": said["entity"], "allocations": links}
	identity, expense, spent = _identity_of(_source_key(request, f"bizhub:{side}_money:payment", content())), request.get("expense"), {}
	old, seen = payment_on_book(request, party_type, party, amount, posting, identity)
	if seen.get("status") == "ask":
		return seen
	if old:
		posting, hung = str(request.get("posting_date") or old.posting_date)[:10], _linked(old)
		was = {"mode_of_payment": old.mode_of_payment, "reference_no": old.reference_no, "entity": old.get("payer_entity")}
		# 当场补记的费用跟着原付款一起作废，照改后的重记；说明了不是费用、换了科目的也算改了。
		spent = {one.name: spent_on(one) for one in booked_together(old)}
		expense = expense if "expense" in request else next(iter(spent.values()), None)
		same = party == old.party and cents(amount) == cents(old.paid_amount)
		if seen or (same and posting == str(old.posting_date)[:10] and all(not value or value == str(was[key] or "") for key, value in said.items())
				and ({name for _kind, name in hung} - spent.keys() or [row["account"] for row in spent.values()] == ([expense["account"]] if expense else []))):
			missing = _named_bills(request, party_type, old.party, flt(old.paid_amount), old)
			return (_run(request, [{"op": "reconcile", "doctype": "Payment Entry", "name": old.name, "allocations": refs(missing)}], f"补上{act}款 {old.name} 的挂接")
				if missing else {"status": "already_done", "docs": {"payment": old.name}, "cancelled": [], "summary": f"这笔{act}款已经记过（{old.name}）"}
				) | {"name": old.name, "allocated_amount": flt(sum(hung.values()) + sum(missing.values()), 2)}
		if not same and not request.get("rows"):   # 没说原消息、只点单号的，不改往来方和金额
			frappe.throw(f"更正{act}款不改{'客户' if receive else '供应方'}和金额，请核对原{act}款")
		if any(kind != bill for (kind, _name), value in hung.items() if cents(value) > 0):
			frappe.throw(f"这笔{act}款还挂着别的单据，请核对原挂接后更正")
		if request.get("allocations") is None:
			links = {name: value for (_kind, name), value in hung.items() if cents(value) > 0}
		links = {name: value for name, value in links.items() if name not in spent}
		said, identity = {key: value or str(was[key] or "") for key, value in said.items()}, _identity_of(old.bizhub_source_key) or identity
	key = _source_key({"source_key": seen.get("key") or identity}, "", content())
	named = {} if links else _named_bills(request, party_type, party, amount)
	links = links or named
	if cents(sum(links.values())) > cents(amount):
		frappe.throw(f"挂接合计超过{act}款金额" + ("" if receive else "；原来挂着的应付已经配上发票的，先到“收票”页把那张票撤下来再改"))
	doc = payment_doc(party_type, party, amount, posting, said, key, refs(links), str(request.get("basis") or "").strip(),
		old and old.get("bizhub_source_message") or request.get("source_message"))
	actions = list(masters)
	if old:
		doc["amended_from"] = old.name
		actions += [{"op": "cancel", "doctype": doctype, "name": name} for doctype, name in (("Payment Entry", old.name), *((bill, name) for name in spent))]
	fee = expense and not links and request.get("auto_allocate") is not False and expense_bill(doc, expense, content(), keep=spent and old.party == party)
	if fee:
		actions += fee
		doc["references"] = refs({"$expense": amount})
	actions.append({"ref": "payment", "op": "submit", "doctype": "Payment Entry", "doc": doc, "attachments": request.get("attachments")})
	if old:
		actions += _note("Payment Entry", "$payment", doc.get("remarks") or "", f"更正{act}款", actor=request.get("actor"), old=old,
			booked=None if fee else doc["references"], header={key: doc[key] for key in ("party", "paid_amount", "posting_date", "mode_of_payment", "reference_no", "payer_entity")})
	if named or not doc["references"]:
		actions += _by_date(request, "$payment")
	what = "记成费用" if fee else f"挂 {len(links)} 张{'销售单' if receive else '应付单'}"
	result = _run(request, actions, f"给{party}{'更正' if old else '记'}一笔{act}款 {amount:,.2f}，{what}", "payment")
	return result | {"allocated_amount": flt(sum(row["allocated_amount"] for row in doc["references"]) + sum(flt(row[2]) for row in result.get("auto_allocated") or ()), 2)}


def _identity_of(key: str) -> str:
	"""来源键去掉内容摘要（和 ``~n``）＝ 单子的身份（和后端 ``identity_of`` 同一认法）。"""
	return str(key or "").split("~", 1)[0].rsplit(":", 1)[0]


def _allocations(rows, field: str, label: str, *, number=flt) -> dict:
	out = {}
	for row in rows or []:
		name, amount = str(row.get(field) or "").strip(), number(row.get("amount"))
		if not name or amount <= 0:
			frappe.throw(f"挂接每行要写{label}号和大于 0 的金额（不挂的那张就别列）")
		if name in out:
			frappe.throw(f"同一张{label}列了两次：{name}")
		out[name] = amount
	return out


def _set_payment_allocations(request, name, wanted, reference_doctype, label):
	current = {invoice: amount for (doctype, invoice), amount in _linked(frappe.get_doc("Payment Entry", name)).items()
		if doctype == reference_doctype and cents(amount) > 0}
	drop = [invoice for invoice, amount in current.items() if cents(wanted.get(invoice, 0)) != cents(amount)]
	add = {invoice: amount for invoice, amount in wanted.items() if cents(current.get(invoice, 0)) != cents(amount)}
	actions = []
	if drop:
		actions.append({"op": "unreconcile", "doctype": "Payment Entry", "name": name,
			"references": [{"reference_doctype": reference_doctype, "reference_name": invoice} for invoice in drop]})
	if add:
		actions.append({"op": "reconcile", "doctype": "Payment Entry", "name": name,
			"allocations": [{"reference_doctype": reference_doctype, "reference_name": invoice, "allocated_amount": amount}
				for invoice, amount in sorted(add.items())]})
	if not actions:
		return {"status": "already_done", "docs": {"payment": name}, "cancelled": [], "summary": "挂接已经是这样，没有要改的"}
	actions += _note("Payment Entry", name, request.get("basis"), "改挂接", actor=request.get("actor"), old=frappe.get_doc("Payment Entry", name),
		booked=[{"reference_doctype": reference_doctype, "reference_name": invoice, "allocated_amount": amount} for invoice, amount in wanted.items()])
	parts = [f"撤下 {invoice}" for invoice in drop] + [f"挂 {invoice} {amount:,.2f}" for invoice, amount in sorted(add.items())]
	return _run(request, actions, f"{label} {name}：" + "；".join(parts))


def _vat_target(direction):
	return ("sales_invoice", "销售单") if direction == "销项" else ("purchase_invoice", "应付单")


def _vat_amounts(rows, direction):
	return _allocations([{**row, "amount": abs(flt(row.get("amount")))} for row in rows or []], *_vat_target(direction))


def _set_vat_allocations(request, direction):
	name = str(request.get("vat_invoice") or "").strip()
	vat = frappe.db.get_value("VAT Invoice", name, ["docstatus", "grand_total", "direction"], as_dict=True)
	if not vat or vat.docstatus != 1 or vat.direction != direction:
		frappe.throw("这张增值税发票不是有效单 " + name)
	if direction == "进项":
		vat = frappe.get_doc("VAT Invoice", name, check_permission="read", for_update=True)
	sign = 1 if flt(vat.grand_total) > 0 else -1
	wanted = _vat_amounts(request.get("allocations"), direction)
	rows = [{"reference_doctype": DIRECTIONS[direction][1], "reference_name": invoice, "allocated_amount": sign * amount}
		for invoice, amount in sorted(wanted.items())]
	if direction == "进项":
		check_void_vat_allocations(vat.invoice_status, rows, vat.allocations)
	actions = [{"op": "vat_allocations", "doctype": "VAT Invoice", "name": name, "allocations": rows}]
	actions += _note("VAT Invoice", name, request.get("basis"), "改分配", actor=request.get("actor"), old=frappe.get_doc("VAT Invoice", name), booked=rows)
	return _run(request, actions, f"增值税发票 {name} 分到 {len(rows)} 张{_vat_target(direction)[1]}，共 {sum(wanted.values()):,.2f}")


VAT_FIELDS = ("invoice_no", "payer_entity", "posting_date", "party", "party_name", "party_tax_id", "invoice_type",
	"invoice_status", "net_total", "tax_amount", "grand_total")
# 票面上提交后可改的两栏（VAT Invoice 里 allow_on_submit）：只改它们时原地改，不作废修订
LABEL_FIELDS = ("invoice_type", "invoice_status")
# 同一张票（开票主体＋方向＋票号）的要紧事实：开票日、往来方、三个金额。已记的票和后到的说法在这几项上对不上时，
# 谁先到认谁：不作废重开，留原票，在原票上开一条待办问所有者；所有者要按后到的改，走更正入口（请求带 correction）。
# 老系统同一条规矩（11-18 搬 ERPNext 时丢了，总管 11-30 定改回）。
VAT_KEY_FACTS = {"posting_date": "开票日", "party": "往来方", "net_total": "金额", "tax_amount": "税额",
	"grand_total": "价税合计"}


GRAM_UNITS = {"", "g", "克", "gram", "grams"}
KILO_UNITS = {"kg", "千克", "公斤"}


def _vat_face_lines(request, party, sign):
	"""票面货品行：调用方给读单读出的票面 ``face_lines:[{name, quantity, unit, amount, tax_amount, item_code?}]``。
	票面原文（品名、未税、税额）每行都存；货品和克重是另一层对照，两样都认得出才填。
	货品：调用方给了货品编码就用；专门对账的客户按企业参数里的品种对照（和整库搬迁同一份
	``salesMonthlyReconciliation.products``）；别的客户按品名找唯一一个货品。克重：票面单位是克或千克才算得出。
	认不出的那行只留原文、不挂货品（不猜），返回原因写进时间线。没给票面返回 (None, "")：改票时照原票带。
	为什么原文和对照分开（C229a，#3760）：原先一行认不出整张票存成零行，认得出的行和全部票面原文一起丢了；
	对账报表只按挂了货品的行算克重，没挂货品的行不进克重，和原来对那一行的效果一样。"""
	printed = request.get("face_lines")
	if not printed:
		return None, ""
	profile = (frappe.conf.get("bizhub_profile_pack") or {}).get("salesMonthlyReconciliation") or {}
	products = (profile.get("products") or {}) if party and party == profile.get("customer") else {}
	archive = bool(request.get("archive_import"))
	rows, missing = [], []
	for index, line in enumerate(printed, 1):
		name = str(line.get("name") or line.get("printed_item_name") or "").strip()
		code = str(line.get("item_code") or "").strip()
		if not code and products:
			matches = [label for label in products if label.upper() in name.upper()]
			code = products[matches[0]][0] if len(matches) == 1 and products[matches[0]] else ""
		elif not code:
			found = frappe.get_all("Item", filters={"item_name": name, "disabled": 0}, pluck="name", limit=2)
			code = found[0] if len(found) == 1 else ""
		unit = str(line.get("unit") or "").strip().casefold()
		quantity = line.get("quantity")
		weight = (flt(quantity) * (1000 if unit in KILO_UNITS else 1)
			if quantity not in (None, "") and unit in GRAM_UNITS | KILO_UNITS else None)
		net, tax = flt(line.get("amount")), flt(line.get("tax_amount"))
		row = {"printed_item_name": name, "line_net_amount": net if archive else sign * abs(net),
			"line_tax_amount": tax if archive else sign * abs(tax)}
		if code and weight is not None:
			row.update(item_code=code, weight_g=weight if archive else sign * abs(weight))
		else:
			missing.append(f"第 {index} 行“{name}”认不出{'货品' if not code else '克重'}")
		rows.append(row)
	if archive and sign < 0:
		for field in ("weight_g", "line_net_amount", "line_tax_amount"):
			if sum(row.get(field, 0) for row in rows) > 0:
				for row in rows:
					if field in row:
						row[field] = -row[field]
	return rows, (f"票面{'；'.join(missing)}，这几行只记了票面原文、没挂货品" if missing else "")


def _carry_face_mapping(rows, old_rows):
	"""改票时这次认不出的行，原票同一行（品名、未税、税额都一样）已挂了货品和克重的照带过来：对照是票面原文之外的另一层，
	不因这次没认出就丢掉原来认好的。返回还没挂上货品的行数。"""
	recorded = {}
	for old in old_rows or []:
		if old.get("item_code"):
			key = (str(old.get("printed_item_name") or ""), cents(old.get("line_net_amount")), cents(old.get("line_tax_amount")))
			recorded.setdefault(key, []).append(old)
	left = 0
	for row in rows:
		if row.get("item_code"):
			continue
		key = (row["printed_item_name"], cents(row["line_net_amount"]), cents(row["line_tax_amount"]))
		if recorded.get(key):
			old = recorded[key].pop(0)
			row.update({field: old.get(field) for field in ("item_code", "weight_g", "receipt_no", "rt_line")
				if old.get(field) not in (None, "")})
		else:
			left += 1
	return left


def _set_vat_face_lines(request, direction):
	"""一张增值税发票的整份票面货品行，直接改行（提交后可改，同分配行，不作废重开）。
	``{vat_invoice, face_lines:[{name, quantity, unit, amount, tax_amount, item_code?}], basis?, preview}``"""
	name = str(request.get("vat_invoice") or "").strip()
	vat = frappe.db.get_value("VAT Invoice", name, ["docstatus", "grand_total", "direction", "party"], as_dict=True)
	if not vat or vat.docstatus != 1 or vat.direction != direction:
		frappe.throw("这张增值税发票不是有效单 " + name)
	if direction == "进项":
		frappe.get_doc("VAT Invoice", name).check_permission("read")
	rows, note = _vat_face_lines(request, vat.party, 1 if flt(vat.grand_total) > 0 else -1)
	if not rows:
		frappe.throw("要给这张票的票面行")
	if note and not _carry_face_mapping(rows, frappe.get_all("VAT Invoice Face Line",
			filters={"parenttype": "VAT Invoice", "parent": name}, fields=list(VAT_FACE_FIELDS), order_by="idx asc")):
		note = ""
	actions = [{"op": "vat_face_lines", "doctype": "VAT Invoice", "name": name, "face_lines": rows}]
	actions += _note("VAT Invoice", name, request.get("basis"), "补票面行")
	if note:
		actions.append({"op": "comment", "doctype": "VAT Invoice", "name": name, "note": note})
	total = sum(row["line_net_amount"] + row["line_tax_amount"] for row in rows)
	return _run(request, actions, f"增值税发票 {name} 票面行 {len(rows)} 行，价税合计 {total:,.2f}")


def _archive_party(doc):
	from bizhub_erp.procurement_money import _same_house
	from bizhub_erp.same_one import plain

	kind = DIRECTIONS[doc["direction"]][0]
	tax_id, name = doc.get("party_tax_id"), doc.get("party_name")
	if tax_id:
		by_tax = frappe.get_all(kind, filters={"tax_id": tax_id, "disabled": 0}, pluck="name", limit=2)
		if by_tax:
			return by_tax[0] if len(by_tax) == 1 else ""
	if not name:
		return ""
	aliases = {row.parent for row in frappe.get_all("BizHub Alias", filters={"parenttype": kind, "parentfield": "bizhub_aliases"},
		fields=["parent", "alias"]) if plain(row.alias) == plain(name)}
	matches = [row for row in frappe.get_all(kind, filters={"disabled": 0}, fields=["name", "tax_id", f"{kind.lower()}_name as title"])
		if row.name in aliases or plain(name) in (plain(row.name), plain(row.title))]
	if len(matches) == 1 and (not tax_id or not matches[0].tax_id or tax_id == matches[0].tax_id):
		return matches[0].name
	# 第一次打交道的供应方按税局全称建档：空着的话，值班台照这张票建不了应付（12-04 那批三张里有一张是新店）。自家公司互开的不建。
	# 票上没读出税号、账上又有像是同一家的（总公司和分公司、短名字），认不准，也空着等人认：另建一家，付款时记过的费用就对不上，会再记一遍。
	known = matches or frappe.db.exists("Supplier", name) or frappe.db.exists("Payer Entity", name) or not tax_id and _same_house(name)
	return name if kind == "Supplier" and not known else ""


def _late_original(request, old) -> list:
	"""票已在账上，后到的那份原件补挂上去；税局的 PDF 已经挂着的不再加。为什么：一件事可以有几个来源，账上只记一份（所有者 12-27）。"""
	if not request.get("attachments") or frappe.db.exists("File", {"attached_to_doctype": "VAT Invoice", "attached_to_name": old.name,
			"is_private": 1, "file_name": ["like", f"%{old.invoice_no}%.pdf"], "_user_tags": "发票回单"}):
		return []
	return [{"op": "attach", "doctype": "VAT Invoice", "name": old.name, "attachments": request["attachments"]}]


def _supplement_archived_vat(request, direction, old, doc):
	# An external archive is a second source for this existing invoice. It may fill blank labels
	# and supply its PDF. It never amends the invoice or recalculates existing allocations.
	facts = [key for key in ("posting_date", "net_total", "tax_amount", "grand_total")
		if (str(old.get(key)) != str(doc.get(key)) if key == "posting_date" else cents(old.get(key)) != cents(doc.get(key)))]
	if old.party and doc.get("party") and old.party != doc["party"]:
		facts.append("party")
	if old.party_tax_id and doc.get("party_tax_id") and old.party_tax_id != doc["party_tax_id"]:
		facts.append("party_tax_id")
	elif str(old.party_name or "").strip() != str(doc.get("party_name") or "").strip() and not (
		old.party and old.party == doc.get("party") or old.party_tax_id and old.party_tax_id == doc.get("party_tax_id")
	):
		facts.append("party_name")
	if facts:
		return _keep_recorded_vat(request, direction, old, doc, facts)
	actions = []
	labels = {key: doc[key] for key in LABEL_FIELDS if not old.get(key) and doc.get(key)}
	if labels:
		actions.append({"op": "set", "doctype": "VAT Invoice", "name": old.name, "values": labels})
	actions += _late_original(request, old)
	if actions:
		return _run(request, actions, f"补齐增值税发票 {old.invoice_no} 的原件或标签") | {"name": old.name}
	return {"status": "already_done", "name": old.name}


def _allocation_receipt(name=None, doc=None) -> dict:
	"""回执里这张票分了多少、还剩多少：读提交后票上 ERPNext 校验算好的已分配、未分配（``allocated_total``、
	``unallocated_amount``）；只预览时库已整体回滚，按要提交的分配行和起算日前已分，用单据校验同一算法算。
	为什么（C229b，#3760）：回执原先按请求里有没有给分配行说“已分／未分”，自动分配或沿用原票分配时票已分完仍报“未分配”。"""
	if doc is None:
		doc = frappe.db.get_value("VAT Invoice", name, ["allocated_total", "unallocated_amount"], as_dict=True) or {}
		return {"allocated_total": flt(doc.get("allocated_total"), 2), "unallocated_amount": flt(doc.get("unallocated_amount"), 2)}
	total = sum(flt(row.get("allocated_amount")) for row in doc.get("allocations") or []) + flt(doc.get("allocated_before_cutover"))
	return {"allocated_total": flt(total, 2), "unallocated_amount": flt(flt(doc.get("grand_total")) - total, 2)}


def _put_vat_invoice(request, direction, kind, *, prepare_party=None):
	number = str(request.get("invoice_no") or "").strip()
	entity = str(request.get("payer_entity") or "").strip()
	if not number or not entity or not flt(request.get("grand_total")):
		frappe.throw("增值税发票要写票号、开票主体和价税合计")
	sign = 1 if flt(request.get("grand_total")) > 0 else -1
	# Both entities can share targets whose payer entity is blank. Serialize archive imports on one row.
	if request.get("archive_import") is True:
		frappe.db.get_value("Payer Entity", {}, "name", order_by="name asc", for_update=True)
	doc = {field: request.get(field) for field in VAT_FIELDS if request.get(field) not in (None, "")}
	doc.update(invoice_no=number, payer_entity=entity, direction=direction, company=_company(), party_type=DIRECTIONS[direction][0],
		posting_date=str(request.get("posting_date") or frappe.utils.today())[:10], is_return=1 if sign < 0 else 0)
	archive_import = request.get("archive_import") is True
	if archive_import:
		if not frappe.db.exists("Payer Entity", entity):
			frappe.throw("票夹的我方主体未登记")
	if archive_import or not doc.get("party"):
		doc["party"] = _archive_party(doc)
	if not doc.get("party_name") and doc.get("party"):
		# 票面往来方名称（必填）没给就照往来方主数据的名称带上
		party_type = DIRECTIONS[direction][0]
		doc["party_name"] = frappe.db.get_value(party_type, doc["party"], f"{party_type.lower()}_name") or doc["party"]
	if archive_import and sign < 0 and request.get("archive_blue_invoice_no"):
		doc["return_against"] = frappe.db.get_value("VAT Invoice", {"payer_entity": entity, "direction": direction,
			"docstatus": 1, "is_return": 0, "party_name": doc["party_name"], "invoice_no": request["archive_blue_invoice_no"]}, "name")
	if request.get("return_against"):
		original = frappe.db.get_value("VAT Invoice", {"payer_entity": entity, "direction": direction, "docstatus": 1,
			"invoice_no": str(request["return_against"]).strip()}, "name")
		if not original:
			frappe.throw(f"红字票指的原票 {request['return_against']} 不是有效增值税发票")
		doc["return_against"] = original
	faces, face_note = _vat_face_lines(request, doc.get("party"), sign)
	actions = []
	rows = []
	given = None if request.get("allocations") is None else [{"reference_doctype": DIRECTIONS[direction][1], "reference_name": name,
		"allocated_amount": sign * amount} for name, amount in sorted(_vat_amounts(request["allocations"], direction).items())]
	current = frappe.db.get_value("VAT Invoice", {"payer_entity": entity, "direction": direction, "invoice_no": number,
		"docstatus": 1}, ["name", "allocated_before_cutover"], as_dict=True, for_update=archive_import)
	amends = str(request.get("amends") or "").strip()
	if amends and not archive_import:
		# 更正指明了原票（C211a，#3760）：票号读错改正时按新票号查不到原票。就修订这张原票——同一次里作废它、按新内容
		# 重开并带上原分配；不能另开一张，让错号票和它的分配仍有效。原票由更正入口按单号指定，不按消息或内容猜。
		original = frappe.db.get_value("VAT Invoice", {"name": amends, "direction": direction, "docstatus": 1},
			["name", "allocated_before_cutover"], as_dict=True, for_update=True)
		# 指明的原票后来又作废重开过（读单更正指的是当时写成的那张）：顺修订链找到现在有效的那张，只认修订关系。
		revision, hops = amends, 0
		while not original and hops < 20:
			revision = frappe.db.get_value("VAT Invoice", {"amended_from": revision, "direction": direction}, "name")
			if not revision:
				break
			original = frappe.db.get_value("VAT Invoice", {"name": revision, "docstatus": 1},
				["name", "allocated_before_cutover"], as_dict=True, for_update=True)
			hops += 1
		if not original:
			frappe.throw(f"要更正的增值税发票 {amends} 已不是有效单，请重新打开再改")
		if current and current.name != original.name:
			frappe.throw(f"票号 {number} 已记在 {current.name}，不能把 {amends} 改成这个票号")
		current = original
	if current:
		old = frappe.get_doc("VAT Invoice", current.name, for_update=archive_import or direction == "进项")
		if archive_import:
			old.check_permission("read")
			return _supplement_archived_vat(request, direction, old, doc) | {"archive_verified": True, "existing": True}
		if faces is None:
			# 没给票面行：照原票的票面行带过去，不因改别的把它丢了
			faces = [{field: row.get(field) for field in VAT_FACE_FIELDS} for row in old.face_lines]
		elif face_note and not _carry_face_mapping(faces, old.face_lines):
			face_note = ""
		if direction == "进项":
			old.check_permission("read")
			doc["company"] = old.company
		if not request.get("correction"):
			given = None
		# 更正时交了整份分配的，按交的来；没交的沿用原票。为什么：开票日和挂接常一起改，只认日期会把新挂接悄悄丢掉（#5134）。
		rows = given if given is not None else [{"reference_doctype": row.reference_doctype, "reference_name": row.reference_name,
			"allocated_amount": row.allocated_amount, "bizhub_line_key": row.bizhub_line_key} for row in old.allocations]
		if direction == "进项":
			if old.get("invoice_status"):
				doc.setdefault("invoice_status", old.invoice_status)
			status = "已作废" if old.get("invoice_status") == "已作废" else doc.get("invoice_status")
			check_void_vat_allocations(status, rows, old.allocations)
		changed = [key for key, value in doc.items() if key != "company" and (
			str(old.get(key) or "") != str(value or "") if key not in ("net_total", "tax_amount", "grand_total")
			else cents(old.get(key)) != cents(value))]
		facts = [key for key in VAT_KEY_FACTS if key in changed]
		if facts and not request.get("correction"):
			return _keep_recorded_vat(request, direction, old, doc, facts)
		rest_same = vat_face_rows(faces) == vat_face_rows(old.face_lines) and {row["reference_name"]: cents(row["allocated_amount"])
			for row in rows} == {row.reference_name: cents(row.allocated_amount) for row in old.allocations}
		if not changed and rest_same:
			if late := _late_original(request, old):
				_run(request, late, f"增值税发票 {number} 补挂原件")
			return {"status": "already_done", "docs": {"vat_invoice": current.name}, "cancelled": [], "name": current.name,
				"summary": f"增值税发票 {number} 已经是这样", **_allocation_receipt(current.name)}
		if rest_same and set(changed) <= set(LABEL_FIELDS):
			# 只改票种、票状态（提交后可改的两栏，票状态本来会变：正常→红冲→作废）：原地改、记时间线，
			# 不为一个标签作废修订（总管 11-18）
			labels = {key: doc.get(key) for key in changed}
			return _run(request, [{"op": "set", "doctype": "VAT Invoice", "name": current.name, "values": labels},
				*_note("VAT Invoice", current.name, request.get("basis"), "改票种／票状态", actor=request.get("actor"), old=old, header=labels)],
				f"改增值税发票 {number} 的票种／票状态", None) | {"name": current.name, **_allocation_receipt(current.name)}
		doc.update(amended_from=current.name, allocated_before_cutover=current.allocated_before_cutover or 0)
		actions.append({"op": "cancel", "doctype": "VAT Invoice", "name": current.name})
	auto, named, short = [], [], ""
	archive_exempt = False
	if not current:
		rows = given or []
		if archive_import or request.get("auto_allocate"):   # 票从哪来都一样分：付款时先记的费用也是应付，票后来了就挂到它上面，不记第二遍
			party = doc.get("party")
			archive_exempt = (sign < 0 or doc.get("invoice_status", None if archive_import else "正常") != "正常"
				or not party or held(doc["party_type"], party)
				or frappe.db.exists("Payer Entity", doc.get("party_name"))
				or bool(doc.get("party_tax_id") and frappe.db.exists("Payer Entity", {"tax_id": doc["party_tax_id"]})))
			if request.get("auto_allocate") and not archive_exempt and request.get("allocations") is None:
				preview = bool(request.get("preview"))
				named = [name.strip() for name in re.split("[、,，]", str(request.get("original") or "")) if name.strip()]
				auto, short = _vat_rows_by_date(doc, direction, doc["grand_total"], named=named,
					reserved=request.get("preview_reserved") if preview else None, lock=not preview)
				rows = auto
			expected = [[r["reference_doctype"], r["reference_name"], cents(r["allocated_amount"])] for r in auto]
			if archive_import and not request.get("preview") and request.get("expected_allocations") != expected:
				frappe.throw("预览后可分配余额有变化，请重新预览")
	doc["allocations"] = rows
	doc["face_lines"] = faces or []
	content = {key: doc.get(key) for key in (*VAT_FIELDS, "return_against")}
	if faces:
		content["face_lines"] = vat_face_rows(faces)
	# 来源身份：调用方没给就用这张票自己的身份（方向＋开票／收票主体＋票号，和切换前迁入的老票同一写法），
	# 不落成“页面＋内容指纹”——读单、值班台、页面记同一张票都认成同一个身份
	identity = {**request, "source_key": request.get("source_key")
		or f"bizhub:vat_invoice:{'received' if direction == '进项' else direction}-{entity}-{number}"}
	doc["bizhub_source_key"] = _source_key(identity, f"{kind}:vat", {**content, "allocations": doc["allocations"]})
	if prepare_party is not None:
		actions += prepare_party(doc.get("party"), entity)
	actions.append({"ref": "vat", "op": "submit", "doctype": "VAT Invoice", "doc": doc,
		"attachments": request.get("attachments")})
	actions += _note("VAT Invoice", "$vat", request.get("basis"), "记票", actor=request.get("actor"), old=current and old, header={key: doc.get(key) for key in VAT_FIELDS}, booked=given)
	hung = "；".join(f'{r["reference_name"]} {r["allocated_amount"]:,.2f}' for r in auto)
	actions += _note("VAT Invoice", "$vat", hung and not named and AUTO_NOTE, hung) + _note("VAT Invoice", "$vat", short, "没挂完")
	if face_note and archive_import:
		face_note = escape(face_note) + "。原票明细：" + "；".join(
			" ".join(escape(str(line.get(k) or "")) for k in ("name", "spec", "quantity", "unit"))
			+ f"（未税 {escape(str(line.get('amount') or '0'))}，税额 {escape(str(line.get('tax_amount') or '0'))}）"
			for line in request.get("face_lines") or [])
	if face_note:
		actions.append({"op": "comment", "doctype": "VAT Invoice", "name": "$vat", "note": face_note})
	what = "改" if current else "记"
	result = _run(request, actions, f"{what}增值税发票 {number}（{flt(doc['grand_total']):,.2f}）", "vat")
	result.update(_allocation_receipt(doc=doc) if result["status"] == "preview" or not result.get("name")
		else _allocation_receipt(result["name"]))
	if auto:
		result["auto_allocated"] = [[r["reference_doctype"], r["reference_name"], r["allocated_amount"]] for r in auto]
		result["hung"] = "。".join(filter(None, (f"挂到 {hung}" if named else f"{hung}：{AUTO_NOTE}", short)))  # 读单的卡照这句说，和时间线一致
	if archive_import:
		result.update(archive_verified=True, existing=False, resolved_party=doc.get("party"), archive_exempt=bool(archive_exempt))
	return result


def _keep_recorded_vat(request, direction, old, doc, facts):
	"""已记的票和后到的说法要紧事实对不上：原票不动；用现成的“按编号同步待办”开一条待审（进所有者工作台“要你处理”，
	规则登记在后端采购／销售的关注清单里），时间线记两边各是什么。同样的对不上（同一组说法）只开一条；所有者关掉
	（按原票不改）以后同样的说法再来不重开，换了说法才另开一条。"""
	from html import escape

	from bizhub_erp.attention_keys import VAT_SOURCE_CONFLICT, fingerprint, todo_key
	from bizhub_erp.native_attention import settings_for

	def shown(key, value):
		return f"{flt(value):,.2f}" if key in ("net_total", "tax_amount", "grand_total") else str(value or "空")

	fact_labels = {**VAT_KEY_FACTS, "party_name": "票面往来方", "party_tax_id": "往来方税号"}
	diff = "；".join(f"{fact_labels[key]} 已记 {shown(key, old.get(key))}、这次 {shown(key, doc.get(key))}" for key in facts)
	scope = "procurement" if direction == "进项" else "sales"
	key = todo_key(scope, VAT_SOURCE_CONFLICT, f"{old.name}:{fingerprint(*(f'{k}={doc.get(k)}' for k in facts))[:8]}")
	lines = (("对象", f"{direction}票 {old.invoice_no}（{old.party_name or old.party}）"), ("异常类型", VAT_SOURCE_CONFLICT),
		("类别", "待审"), ("业务时间", str(old.posting_date or "")),
		("原因", f"同一张发票两边对不上：{diff}。原票没动；要按这次的改，在更正入口改这张票；按原票不改，关掉这条。"))
	basis = str(request.get("basis") or "").strip()
	note = f"后到的说法和已记的对不上，没改票：{diff}" + (f"（这次的依据：{basis}）" if basis else "")
	actions = [{"op": "sync_todos", "scope": scope, "roles": settings_for(scope).get("roles") or [], "keys": [key],
		"items": [{"key": key, "description": "<br>".join(f"{escape(label)}：{escape(value)}" for label, value in lines),
			"reference_doctype": "VAT Invoice", "reference_name": old.name}], "reopen_closed": False},
		{"op": "comment", "doctype": "VAT Invoice", "name": old.name, "note": note}]
	return _run(request, actions, f"增值税发票 {old.invoice_no} 两边对不上，原票没动、交你定") | {
		"name": old.name, "kept_recorded": facts, **_allocation_receipt(old.name)}


def ask_overpaid(doc, method=None):
	"""整趟记完再查“是不是多付了”那条通知：挂到一半也有余款，自带对账又是先存付款、后改那张单还欠多少。
	只告诉值班台，等票的它自己就收掉了；没有值班台账号的公司给老板，不然没有收件人，自带通知不响、问话也不记。"""
	from bizhub_erp.api import active_role_recipients
	from bizhub_erp.attention_board import _DUTY_ROLES, OWNER_ROLE

	if method:
		# 提交后才排：自带的 enqueue_after_commit 排之前就查重，一趟里这张存两回会排两次、响两声。
		return doc.payment_type == "Pay" and frappe.db.after_commit.add(lambda name=doc.name: frappe.enqueue(
			"bizhub_erp.money_common.ask_overpaid", doc=name, job_id=f"bizhub_overpaid:{name}", deduplicate=True))
	doc = frappe.get_doc("Payment Entry", doc)
	# 改单重开的，那一问接到新的那张上：作废时才跟着关掉、又还有余款的接着开着，早答过的不再问。
	if asked := doc.amended_from and frappe.db.get_value("ToDo", {"bizhub_todo_key": OVERPAID + doc.amended_from}, ["name", "status", "modified"], as_dict=True):
		voided = asked.modified > frappe.db.get_value("Payment Entry", doc.amended_from, "modified")
		frappe.get_doc("ToDo", asked.name).update({"status": "Open" if voided and flt(doc.unallocated_amount) else asked.status,
			"reference_name": doc.name, "bizhub_todo_key": OVERPAID + doc.name}).save(ignore_permissions=True)
	doc.set("记账员", ",".join(active_role_recipients(_DUTY_ROLES, required=False) or active_role_recipients([OWNER_ROLE], required=False)))
	doc.run_notifications("ask_overpaid")


class SparedAdvances:
	"""采购应付单自动抵预付时放过两种（#5218）：还在问、等退款的，抵掉了要退的钱就没人追；备注写明先留着的定金（_named_bills 写的），只给它自己那张订单，还排在最前。"""

	def get_advance_entries(self, include_unallocated=True):
		asked = frappe.get_all("ToDo", {"status": "Open", "bizhub_todo_key": ["like", OVERPAID + "%"]}, pluck="reference_name")
		mine = [f"订单 {row.purchase_order} 的定金" for row in self.items if row.purchase_order]
		kept = lambda row: "先留作预付" in (row.remarks or "")  # noqa: E731
		return sorted((row for row in super().get_advance_entries(include_unallocated) if row.reference_name not in asked
			and (not kept(row) or any(order in row.remarks for order in mine))), key=lambda row: not kept(row))


def check_duplicate_payment(doc, method=None):
	"""收付款保存时拦重复：同一流水号，或同账户同往来方前后一天同金额，已记过的不再记。

	核对新收付款事实；一笔收付款可以拆分核销多张单据。
	"""
	from bizhub_erp.ledger_apply import _is_frozen_migration

	if doc.payment_type not in ("Pay", "Receive") or doc.docstatus == 2 or _is_frozen_migration(doc):
		return
	account_field = "paid_from" if doc.payment_type == "Pay" else "paid_to"
	account = doc.get(account_field)
	if not (doc.company and account and doc.party_type and doc.party):
		return
	# 已入账凭证只调整核销行时，没有录入第二笔钱。
	identity = ("company", "payment_type", account_field, "party_type", "party", "reference_no",
		"posting_date", "paid_amount", "mode_of_payment")
	if doc.name:
		old = frappe.db.get_value("Payment Entry", {"name": doc.name, "docstatus": 1}, list(identity), as_dict=True)
		if old and all(old.get(key) == doc.get(key) for key in identity):
			return
	scope = {"company": doc.company, "payment_type": doc.payment_type, "party_type": doc.party_type,
		"party": doc.party, account_field: account, "docstatus": 1}
	if doc.name:
		scope["name"] = ["!=", doc.name]
	# 串行同账户录入。更正可能已锁原单，交叉占锁时立即退出，让整笔事务回滚。
	frappe.db.get_value("Account", account, "name", for_update=True, wait=False)
	if reference := doc.reference_no:
		same = frappe.db.get_value("Payment Entry", {**scope, "reference_no": reference}, "name", for_update=True)
		if same:
			frappe.throw(f"这笔流水已记在 {same}，请在原收付款单上办理核销")
	day = frappe.utils.getdate(doc.posting_date)
	dates = ["between", [frappe.utils.add_days(day, -1), frappe.utils.add_days(day, 1)]]
	confirmed = frappe.flags.bizhub_distinct_from or ()   # 有人看过这几笔、答了“是另一笔”（见 _run），别的照拦
	for name, previous, posting, mode in frappe.db.get_values("Payment Entry",
			{**scope, "posting_date": dates, "paid_amount": doc.paid_amount},
			["name", "reference_no", "posting_date", "mode_of_payment"], for_update=True):
		if name not in confirmed and (posting == day and not (reference and previous)
				or not reference and not doc.get("bizhub_source_key") and mode == doc.mode_of_payment):
			frappe.throw(f"{doc.party} 已有同账户同金额的收付款单 {name}，若确为两笔请填不同流水号")
