"""ERPNext 收付款和增值税发票直写共用的动作。"""

from decimal import Decimal
import hashlib
from html import escape
import json
import re

import frappe
from frappe.database.database import savepoint
from frappe.utils import flt

from bizhub_erp.api import api_token_call
from bizhub_erp.attention_keys import PAYMENT_ALLOCATION_REMAINDER, PROCUREMENT_WATCH
from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import DIRECTIONS, cents, check_void_vat_allocations, waiting_reds
from bizhub_erp.document_change import execute_batch, dedicated_change, payment_allocations, revised_links, revised_references, said_by
from bizhub_erp.ledger_apply import write_gate, PAGE_WRITER_ROLE, VAT_FACE_FIELDS, WRITER_ROLE, _in_write_gate, _deposit_room, _invoice_allocations, _linked, booked_together, execute, home_account, vat_face_rows


def _request(payload, *, payment_party=None) -> dict:
	if not ({WRITER_ROLE, PAGE_WRITER_ROLE} & set(frappe.get_roles())):
		frappe.throw("这个账号不能写账", frappe.PermissionError)
	request = json.loads(payload or "{}") if isinstance(payload, str) else dict(payload or {})
	checked = request.pop("_checked_payment", None)
	if _in_write_gate.get() and isinstance(checked, tuple):
		request["_checked_payment"] = checked
	if payment_party and not request.get("payment_entry") and (party := str(request.get(payment_party.lower()) or "").strip()):
		# 只在单独收付款请求开头结束登录快照。现结/开票已写的单绝不能回滚。
		if not _in_write_gate.get() and not frappe.db.transaction_writes:
			if seen := request.get("payment_choice"):
				from bizhub_erp.same_one import recheck
				query = payment_query(request, payment_party, _company(), request["source_key"])
				recheck({"document_choices": [{"request": query, "result": seen}]})
				request["_checked_payment"] = (query, seen)
			else:
				frappe.db.rollback()
				frappe.db.get_value(payment_party, party, "name", for_update=True)
		else:
			frappe.db.get_value(payment_party, party, "name", for_update=True)
	return request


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
	result = execute_batch({"preview": bool(request.get("preview")), "expect": request.get("expect"),
		"actions": actions, "files": request.get("files") or {}}, caller="money")
	docs = result.get("created") or {}
	return {**{k: result[k] for k in ("expect", "changes", "targets") if k in result}, "status": result["status"], "docs": docs, "cancelled": result.get("cancelled") or [], "summary": summary,
		**({"auto_allocated": result["auto_allocated"]} if result.get("auto_allocated") else {}),
		**({"name": docs.get(docs_key)} if docs_key else {})}


# 所有者 11-19：钱以每家总数为准。收付款挂哪张单、税票分到哪张单，调用方看不出（请求里带 ``auto_allocate``、没给挂接）时，
# 按单据记账日期从早到晚挂满，备注写这句；挂不下的才提醒（fixtures/notification.json 那两条）。
WALLETS = ("微信", "支付宝")
FROM_LIST = "bizhub:vat_invoice:list-"  # 批量清单取回来的票，来源键这样开头（tax_list）
AUTO_NOTE = "看不出对应哪笔，按先后自动挂"
OVERPAID = f"{PROCUREMENT_WATCH}:{PAYMENT_ALLOCATION_REMAINDER}:"  # “是不是多付了”那条待办的编号，后面接付款单号


def _by_date(request: dict, payment_ref: str) -> list:
	"""收付款按先后自动挂：排在建收付款单后面，执行器用 ERPNext 自带付款对账的“分配”挂（ledger_apply._allocate_by_date）。"""
	return [{"op": "allocate_by_date", "doctype": "Payment Entry", "name": payment_ref, "note": AUTO_NOTE}] \
		if request.get("auto_allocate") else []


def _named_bills(request: dict, party_type: str, party: str, amount: float, booked=None, linked=None) -> dict:
	"""这笔收付款说了付的是哪张：``original`` 是应收应付单、收发货单或订单的单号；同一批里刚记的那张，读单时还没有单号，
	后端认准了是同批的，给它的群消息号 ``original_message``（几条用逗号隔开）。先挂那张，多出来的再按先后。订单上还没开应收应付的那部分是定金，
	直接挂在订单上，开票时自带的“自动分配预付款”带过去（#5367）；超过订单的、同一批那张还没记上的，留作没挂的预收预付，不挂到旧单上。单号对不上就停下问，不悄悄按先后挂到最早那张
	（收款 #5047；付款 #5041：合同和回单同一批来，钱挂到了年初的旧应付上）。
	``booked``：这笔早就记过、又送来一次。返回按类型和单号分的补挂差额；钱已经挂在别的单上、不够挂的停下说。
	为什么：合同后记的，先记的那笔付款一直留在预付，应付也一直欠着，没有别处会提醒。"""
	from bizhub_erp.same_one import MESSAGE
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
		frappe.throw(f"说的那条消息上有几张单（{'、'.join(row.name for row in owed)}），这笔不够付全部。在“原单号”里写上付的是哪张再入账")
	said = [row.link_name for row in frappe.get_all("Communication", {"bizhub_source_key": ["in", [MESSAGE + number for number in message.split(",")]]},   # 那条消息上挂着的订单、货单
		["timeline_links.link_doctype", "timeline_links.link_name"]) if row.link_doctype in (order, frappe.unscrub(goods))] if message else [named]
	orders = frappe.get_all(order, {**mine, "name": ["in", said], "per_billed": ["<", 99.99], "status": ["!=", "Closed"]}, order_by="transaction_date asc, name asc", pluck="name")
	for name, room in [*((row.name, flt(row.outstanding_amount)) for row in owed), *((name, _deposit_room(order, name)) for name in orders)]:
		if (left := flt(min(room, (booked.unallocated_amount if booked else amount) - sum(out.values())), 2)) > 0:
			out[name] = left
	if booked:
		hung = {*(row.name for row in bills), *orders} & {name for (_kind, name), value in linked.items() if cents(value) > 0}
		if not hung and cents(sum(out.values())) < cents(min(amount, sum(flt(row.outstanding_amount) for row in owed))):
			frappe.throw(f"这笔{act}款已经记过（{booked.name}），钱挂在别的单上，剩下的不够挂 {'、'.join(row.name for row in owed)}。先核对付的是哪张，挂错了到这笔{act}款上改挂接")
		return {(order if name in orders else bill, name): value for name, value in out.items()}
	if not out and message and request.get("expense"):
		return out  # 费用多半没有账单，照常当时记成费用
	if message and not bills and not said and (side == "Sales" or held(party_type, party)):   # 没挂订单的预收、先挂着的预付都不自动抵，先记了就没有谁再把它挂过去
		frappe.throw(f"说是{act}同一批里那张单的钱，那张还停着、没记上。先把那张记上，再照原样入账这笔")
	if orders or not out:
		if not message and not orders:
			frappe.throw(f"说是付 {named} 的，可是账上{party}没有这张单，或者已经{act}清了。在“原单号”里换成对的那张再入账")
		request["auto_allocate"] = False
	return out


def _ticket_bills(request: dict, party: str, amount: float) -> dict:
	"""收款冲它付的那张税票：``original`` 写了票号的就是那几张；没说付哪张的，看哪张还没收完的票正好是这个数，或连着几张加起来正好，
	只有一种凑法才认，收过的票（收款备注里写着付的是它）不再凑。作废的、全额红冲的票不算；部分红冲的实付不是票面数，点了票号才认。挂到那几张票开的销售单上，每张不超过票上挂的数和还欠的数，剩下的照旧按先后。
	说了好几张、有一张对不上的停下来问：不停，那一张的钱会悄悄冲到别的老单上。
	为什么（所有者 12-28“行，改”）：月结客户每笔钱都对得上一两张票，按发货先后往后冲，早付清的反而显示逾期。"""
	if request.get("original_message") or not (said := str(request.get("original") or "").strip()) and not request.get("auto_allocate"):
		return {}
	numbers = [number.strip() for number in re.split("[、,，]", said) if number.strip()]
	tickets = frappe.get_all("VAT Invoice", {"docstatus": 1, "company": _company(), "direction": "销项", "party": party, "is_return": 0,
		**({"invoice_no": ["in", numbers]} if numbers else {"invoice_status": ["!=", "已红冲-部分"], "name": ["not in", frappe.get_all("VAT Invoice",
			{"docstatus": 1, "is_return": 1, "party": party, "return_against": ["is", "set"], "invoice_status": ["!=", "已作废"]}, pluck="return_against")]})}, ["name", "invoice_no", "grand_total", "invoice_status"], order_by="posting_date asc, invoice_no asc")  # 同一天开的按票号：几条消息一起来时，账上单号的先后不是开票的先后
	hung, owed, out = {}, {}, {}
	for row in frappe.get_all("VAT Invoice Allocation", {"parent": ["in", [row.name for row in tickets]], "docstatus": 1, "reference_doctype": "Sales Invoice"},
			["parent", "reference_name", "allocated_amount"], order_by="idx asc") if tickets else ():
		hung.setdefault(row.parent, []).append(row)
	for row in frappe.get_all("Sales Invoice", {"name": ["in", [row.reference_name for rows in hung.values() for row in rows]], "docstatus": 1, "outstanding_amount": [">", 0]},
			["name", "outstanding_amount"]) if hung else ():
		owed[row.name] = flt(row.outstanding_amount)
	paid = set() if numbers else {number for remarks in frappe.get_all("Payment Entry", {"docstatus": 1, "party_type": "Customer", "party": party, "remarks": ["like", "%付的是税票 %"]}, pluck="remarks")
		for said in re.findall("付的是税票 ([^，；]+)", remarks) for number in said.split("、")}
	waiting = [row for row in tickets if row.invoice_status not in ("已作废", "已红冲-全额") and row.invoice_no not in paid and any(one.reference_name in owed for one in hung.get(row.name, ()))]
	if tickets and (missing := [number for number in numbers if number not in {row.invoice_no for row in waiting}]):
		frappe.throw(f"说付的是税票 {'、'.join(numbers)}，可是 {'、'.join(missing)} 账上没有、作废红冲了，或者它开的销售单已经收清。在“原单号”里换成对的再入账")
	runs = [waiting] if numbers else [waiting[start:end] for start in range(len(waiting)) for end in range(start + 1, len(waiting) + 1)
		if sum(cents(row.grand_total) for row in waiting[start:end]) == cents(amount)]
	if len(runs) != 1 or not runs[0]:
		return {}
	# 下次要排除的是本笔实际冲过的票。钱不够时，后面点名的票仍是候选（#5397）。
	picked = {}
	for ticket in runs[0]:
		for row in hung[ticket.name]:
			name = row.reference_name
			if (take := flt(min(flt(row.allocated_amount), owed.get(name, 0) - out.get(name, 0), amount - sum(out.values())), 2)) > 0:
				out[name] = flt(out.get(name, 0) + take, 2)
				picked[ticket.invoice_no] = None
	if picked:
		request["basis"] = "；".join(filter(None, (request.get("basis"), f"付的是税票 {'、'.join(picked)}，挂到它开的销售单上")))
	return out


def held(party_type: str, party: str) -> bool:
	"""供应方勾了“这家付款先挂着，不按先后挂，也不提醒”（``bizhub_no_unallocated_reminder``，由所有者勾选，付款暂挂后按发票匹配）：按先后挂、提醒都跳过它。读单、决定包、提醒同一个开关。"""
	return party_type == "Supplier" and bool(party) and bool(frappe.db.get_value("Supplier", party, "bizhub_no_unallocated_reminder"))


def of_other_entity(doctype: str, names: list, entity: str | None) -> set:
	"""开单自动抵时放过明确异主体的预付，避免同一供电单位的两家电费互冲（12-08，#5303）。"""
	return set(frappe.get_all(doctype, {"name": ["in", names], "payer_entity": ["not in", ["", entity]]}, pluck="name")) if entity and names else set()


def other_debts(payment, names, accounts):
	"""期初和按先后挂账都看付款台账的欠款行。只有同一往来、同一科目范围内明确异主体才跳过（#5405）。"""
	entity = payment.get("payer_entity")
	return {(r.voucher_type, r.voucher_no) for r in frappe.get_all("Payment Ledger Entry", {
		**{key: payment.get(key) for key in ("company", "party_type", "party")}, "account": ["in", accounts], "delinked": 0,
		"amount": [">", 0], "voucher_no": ["in", names], "payer_entity": ["not in", ["", entity]]}, ["voucher_type", "voucher_no"])} if entity and names else set()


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
		return held(self.party_type, self.party) or str(self.get("bizhub_source_key")).startswith(FROM_LIST)  # 批量清单来的一家一月合成一条（tax_list.list_loose），不逐张提醒

	@property
	def beyond_tolerance(self):
		"""剩下没分的算不算数，见 ``_tail``；自家两个主体互开的票本来就没有应收应付可分，不算。"""
		if self.get("party_name") and frappe.db.exists("Payer Entity", self.party_name):
			return False
		return abs(round(flt(self.unallocated_amount), 9)) > _tail(self.party_type, self.party)

	@property
	def party_just_made(self):
		"""这张票的供应商账上没有、存票时照票面全称新建的：给提醒带上那份档案的链接，多半是哪家改了名（总管 12-30）。"""
		from bizhub_erp.return_claims import document_link

		return document_link(self.party_type, self.party) if (self.party_type, self.party) in (frappe.flags.bizhub_made or ()) else ""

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
	sign = -1 if flt(amount) < 0 else 1
	picked = [row for row in targets if row.name in named]
	if isinstance(named, tuple):  # 读单已选好顺序（付款时记的费用优先）；票面原单号仍按开单日。
		order = {name: i for i, name in enumerate(named)}
		picked.sort(key=lambda row: order[row.name])
	if set(named) - {row.name for row in picked} or named and not any(row.left * sign > 0 for row in picked):
		if isinstance(named, tuple):
			frappe.throw("原拟挂接的单据已变动或开满，请重新预览核对后再入账")
		frappe.throw(f"说这张票开的是 {'、'.join(named)}，可是账上{doc['party']}没有这张要开票的单，或者票已经开满了。在“原单号”里换成对的再入账")
	left, rows, tail = abs(cents(amount)), [], cents(_tail(party_type, doc["party"]))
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
		if row.left * sign > 0:
			take = min(row.left * sign, left)
			rows.append({"reference_doctype": reference_doctype, "reference_name": row.name, "allocated_amount": sign * take / 100})
			left -= take
	return rows, f"{'；'.join(taken) or '认出来的几张不够票额'}。差的 {left / 100:,.2f} 没挂，也没放到别的单上" if picked and left > tail else ""


def hang_waiting(doc, method=None) -> None:
	"""票先到、单后记：应收应付一提交，同一家正好有一张这个数（差一角以内）、一点没挂过的正常票，就挂上；两张同额的分不出是哪张，不替人挑。
	单先记、票后到的，存票时自己找（``_vat_rows_by_date``）。挂不上不退回单据：票还在“没挂的”里，能再挂。
	为什么挂在账本的提交钩子上（#5281）：读单、更正、交草稿、委外自动开、账本后台自己点，都从这里过，不用各处各补。
	为什么等整趟要存了才挂：改单先提交、后搬原来的挂接，带着票来补应付的也是单先提交，当场就挂会抢；只预览的整趟退掉，走不到这里。"""
	flags = frappe.flags
	if flags.in_import or flags.in_patch or flags.in_install or flags.in_migrate:   # 导入、升级、装机时交的是旧单，不该去占新到的票；官方自己的提交钩子也跳过这几种
		return
	if flt(doc.grand_total) > 0 and doc.is_opening != "Yes":
		frappe.db.before_commit.add(lambda: _hang_waiting(doc.doctype, doc.name))


def _hang_waiting(doctype, name):
	from bizhub_erp.tax_list import _answered, _month, available
	doc = frappe.db.exists(doctype, {"name": name, "docstatus": 1}) and frappe.get_doc(doctype, name)
	if not doc or doc.get("bizhub_no_vat_invoice") or _invoice_allocations(doctype, name):
		return
	answered = _answered()
	direction = next(way for way, (_type, bill, _field) in DIRECTIONS.items() if bill == doctype)
	waiting = [row for row in frappe.db.get_values("VAT Invoice", {"docstatus": 1, "company": doc.company, "direction": direction,
			"party": doc.get(DIRECTIONS[direction][2]), "unallocated_amount": [">", 0]},
			["name", "grand_total", "unallocated_amount", "invoice_status", "bizhub_business_classification", "payer_entity", "creation", "direction", "party_tax_id", "party_name", "invoice_no"], as_dict=True, for_update=True)
		if abs(cents(row.grand_total) - cents(doc.grand_total)) <= 10 and (_month(row), row.name) not in answered
			and cents(available(row)) == cents(row.grand_total)]
	if len(waiting) != 1:
		return
	name, rows = waiting[0].name, [{"reference_doctype": doc.doctype, "reference_name": doc.name, "allocated_amount": min(flt(doc.grand_total), waiting[0].grand_total)}]
	shown, why = len(frappe.local.message_log), frappe.flags.updater_reference
	frappe.flags.updater_reference = {"doctype": doc.doctype, "docname": doc.name}   # 票是因这张单挂上的，不算老板定的数
	try:
		with savepoint(catch=(frappe.ValidationError, frappe.PermissionError)):
			execute({"actions": [{"op": "vat_allocations", "doctype": "VAT Invoice", "name": name, "allocations": rows},
				*_note("VAT Invoice", name, "单后记，挂上先到的票", "改分配", old=frappe.get_doc("VAT Invoice", name), booked=rows)]})
			return
		frappe.log_error(f"先到的票没挂上：{name}，{doc.name}", frappe.as_json(frappe.local.message_log[shown:]))
		del frappe.local.message_log[shown:]
	finally:
		frappe.flags.updater_reference = why


def _note(doctype: str, name: str, basis: str, what: str, *, actor=None, old=None, **change) -> list:
	"""改单、改挂、改分配、作废的理由记时间线（同样文字已记过就不再记）。改数的给原单 ``old``、改成什么、谁办的 ``actor``：先核是不是
	老板定过的数，理由后面写清改了什么（``document_change.dedicated_change``）。页面上自报的不认，照登录的人算。"""
	text = str(basis or "").strip()
	if said := old and dedicated_change(old, api_token_call() and actor or "", **change):
		text = f'{text}{"。" if text else ""}{said}'
	return [{"op": "comment", "doctype": doctype, "name": name, "note": f"{what}：{text}"}] if text else []


def _mode_account(company: str, mode: str | None, receive: bool) -> str | None:
	"""承兑不进银行户，记进应收票据：企业登记了科目的照登记的，付款方式上配了的照配的，都没有就认本公司叫“应收票据”的那一个。
	为什么按名字认：账本的付款方式只收银行、现金、应收三类科目，票据哪类都不是，配不上去（#5047）。"""
	default_account = frappe.db.get_value("Mode of Payment Account",
		{"parent": mode, "company": company}, "default_account") if mode else None
	if not default_account and mode and (mode in WALLETS or frappe.get_cached_value("Mode of Payment", mode, "type") == "Cash"):
		frappe.throw(f"请先到账本后台的“付款方式”打开“{mode}”，给本公司设置默认科目，再记收付款")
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
	return default_account if mode != "转账" else None


def _wallet_accounts(company):
	return frappe.get_all("Mode of Payment Account", {"company": company, "parent": ["in", WALLETS]}, pluck="default_account")


def _own_banks(company: str) -> list:
	"""本公司在用的银行科目，微信、支付宝的钱包不算；只看有没有、是不是唯一，最多取两个。"""
	return frappe.get_all("Account", {"company": company, "account_type": "Bank", "is_group": 0, "disabled": 0,
		"name": ["not in", _wallet_accounts(company)]}, pluck="name", limit=2)


def ensure_company_basics(doc, method=None):
	"""新公司存下来时，把程序记钱要用、ERPNext 开张时没有的两样补齐；已经有的公司不动。"""
	_ensure_own_entity(doc)
	_ensure_payment_modes()
	if doc.flags.in_insert:
		_open_accounts(doc.name)
	if doc.flags.in_insert and frappe.db.count("Company") == 1:  # 头一家公司开张：票面优惠、税摊进单价后和订单差一点，账本默认会拦，带批号的还会改回订单价；读单自己会比（#5273）
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 0)
		# 同一家供应商的发票号一年里不许重复，账本自带、默认关着；开着，同一张票不会记两次（#4988）。
		frappe.db.set_single_value("Accounts Settings", "check_supplier_invoice_uniqueness", 1)
		frappe.db.set_single_value("Accounts Settings", "unlink_advance_payment_on_cancelation_of_order", 1)   # 收过定金的订单作废，自带松开；关着就作废、修订不了（#5367）


def _open_accounts(company: str):
	"""新公司开张时，把自带科目表里没有的几个税科目建好，再建一个记管理费用的货品组“日常费用”。
	为什么：没有这一组，买来的办公、日常用品照官方顺序只能落进公司默认的销货成本；别的组就该落那里，不用写。
	照自带科目找上级，自己导科目表的公司找不到就跳过，不挡开张。"""
	account = lambda **where: frappe.db.get_value("Account", {"company": company, "disabled": 0, **where}, ["name", "parent_account"]) or (None, None)  # noqa: E731
	taxes, _group = account(account_type="Tax", is_group=1)
	office, daily = account(account_name=["in", ["Administrative Expenses", frappe._("Administrative Expenses")]], is_group=0)
	for name, parent, kind in (("应交附加税", taxes, "Tax"), ("未交增值税", taxes, "Tax"), ("增值税支出", daily, ""), ("所得税费用", daily, "")):
		if parent and not account(account_name=name)[0]:
			frappe.get_doc({"doctype": "Account", "company": company, "account_name": name, "parent_account": parent, "account_type": kind}).insert(ignore_permissions=True)
	if office:
		group = frappe.get_doc("Item Group", "日常费用") if frappe.db.exists("Item Group", "日常费用") else frappe.get_doc({"doctype": "Item Group", "item_group_name": "日常费用"})
		group.append("item_group_defaults", {"company": company, "expense_account": office})
		group.save(ignore_permissions=True)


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
	for name in WALLETS:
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


def _receipt_banks(company, number, chosen):
	"""只看回单上写明的账号或人点选的户。None 表示没给，空集表示有矛盾。"""
	from bizhub_erp.bank_fetch import _same

	banks = {chosen} if chosen else None
	if number:
		numbered = {b.name for b in frappe.get_all("Bank Account", filters={"company": company, "is_company_account": 1, "disabled": 0},
			fields=["name", "bank_account_no"]) if b.bank_account_no and _same(b.bank_account_no, number)}
		banks = banks & numbered if banks is not None else numbered
	return banks


def _bank_side(company, mode, *, receive=False, entity=None, evidence=None, old=None, ask=False):
	"""按回单认户，维度过滤认主体。公司默认科目不能证明客户把钱打到了哪一个户。"""
	from erpnext.accounts.doctype.accounting_dimension_filter.accounting_dimension_filter import get_dimension_filter_map

	side = "paid_to" if receive else "paid_from"
	if old:
		return {side: old.get(side)}
	if account := _mode_account(company, mode, receive):
		if not receive or mode in WALLETS or frappe.get_cached_value("Account", account, "account_type") != "Bank":
			if evidence is not None:
				frappe.throw("回单有银行收款账号，请核对付款方式")
			return {side: account}
	if not receive and not entity and not ask and evidence is None and (account := frappe.get_cached_value("Company", company, "default_bank_account")):
		return {side: account}
	banks = frappe.get_all("Bank Account", filters={"company": company, "is_company_account": 1, "disabled": 0, "account": ["is", "set"]},
		fields=["name", "account", "account_name", "bank_account_no"], order_by="name asc")
	field = frappe.db.get_value("Accounting Dimension", {"document_type": "Payer Entity"}, "fieldname")
	rules = {account: rule["allowed_dimensions"] for (dimension, account), rule in get_dimension_filter_map().items()
		if dimension == field and rule["allow_or_restrict"] == "Allow"}
	if entity == "未指明主体":
		entity = None
	# 公司新开账时还没有银行档案。只走这家公司的官方默认科目，不拿它覆盖回单上明确的账号。
	if not banks and evidence is None and (not entity or entity == company):
		if account := frappe.get_cached_value("Company", company, "default_bank_account"):
			return {side: account}
		if len(accounts := _own_banks(company)) == 1:
			return {side: accounts[0]}
		frappe.throw("请在银行账户中登记我方账号和对应科目，再记收付款")
	# 户名只认完整名称，或档案名末尾另列了本户的四位尾号。没配维度不能证明是哪个主体。
	choices = [b for b in banks if (evidence is None or b.name in evidence)
		and (not entity or (entity in rules[b.account] if b.account in rules else
			(len(banks) == 1 and entity == company) or b.account_name == entity or b.bank_account_no and b.account_name == f"{entity} {b.bank_account_no[-4:]}"))]
	if len(choices) == 1:
		bank = choices[0]
		owners = rules.get(bank.account, ())
		return {side: bank.account,
			**({"payer_entity": owners[0]} if not entity and len(owners) == 1 else {})}
	if choices:
		if not ask:
			frappe.throw("请核对回单，选择我方收款户" if receive else "请核对回单，选择我方付款户")
		return {"bank_choices": [b.name for b in choices]}
	frappe.throw("回单上的我方户名或账号无法对应到唯一的在用银行户，请核对后再记")


def source_message(value) -> str:
	"""来源消息：只存群消息号（``消息号`` 或 ``消息号:票号`` 都取冒号前那段）；没有就是空。"""
	text = str(value or "").strip().split(":", 1)[0]
	return text if text.isdigit() else ""


def payment_query(request, party_type, company, identity):
	return {**{key: request.get(key) for key in ("index", "days", "distinct_from", "prior", "rows")},
		"redo": request.get("redo") or not request.get("rows"), "doctype": "Payment Entry", "source_key": request.get("source_key") or identity,
		"where": {"payment_type": "Receive" if party_type == "Customer" else "Pay", "party_type": party_type, "company": company}}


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
		rows = rows or [{"party": party, "amount": amount, "day": posting, "number": request.get("reference_no"),
			"messages": [message] if (message := source_message(request.get("source_message"))) else []}]
		query = {**payment_query(request, party_type, where["company"], identity), "rows": rows}
		if seen := request.get("payment_choice"):
			from bizhub_erp.same_one import valid_choice
			line = rows[int(query["index"] or 0)]
			if (line.get("party") != party or cents(line.get("amount")) != cents(amount)
					or request.get("_checked_payment") != (query, seen) and not valid_choice(query, seen)):
				frappe.throw("原单或同笔候选已变化，请重新预览")
		else:
			seen = same_one(query, lock=True)
		if seen["status"] == "ask" and not request.get("rows"):
			frappe.throw(seen["fact"])
		target = seen["names"][0] if seen["status"] == "recorded" else ""
	old = frappe.get_doc("Payment Entry", target, for_update=True, check_permission="read") if target else None
	if old and (old.docstatus != 1 or any(old.get(field) != value for field, value in where.items())):
		frappe.throw(f"这笔单不是有效的{'客户收款' if receive else '供应方付款'} {target}")
	return old, seen


def payment_doc(party_type, party, amount, posting, said, key, references, basis="", message=None, *, old=None, evidence=None, ask=False) -> dict:
	"""收款单、付款单只差方向和两头科目。``said``：付款方式、流水号、收付款主体。"""
	from erpnext.accounts.party import get_party_account

	receive, company, mode = party_type == "Customer", _company(), said["mode_of_payment"]
	return {"payment_type": "Receive" if receive else "Pay", "company": company, "party_type": party_type, "party": party,
		"posting_date": posting, "set_posting_time": 1, "payer_entity": said["entity"],
		**_bank_side(company, mode, receive=receive, entity=said["entity"], old=old, evidence=evidence, ask=ask),
		"paid_from" if receive else "paid_to": home_account(get_party_account(party_type, party if frappe.db.exists(party_type, party) else None, company)),
		"paid_amount": amount, "received_amount": amount, "reference_no": said["reference_no"], "reference_date": posting,
		"mode_of_payment": mode or None, "bizhub_source_key": key,
		"bizhub_source_message": source_message(message), "references": references, **({"custom_remarks": 1, "remarks": basis} if basis else {})}


def put_payment(request, party_type, party, links, masters=()) -> dict:
	"""记一笔收款、付款，两边走同一份。记过没有只问 ``payment_on_book``：
	- 记过、这次没改什么：原样认回；这次说了是哪张、当时没挂出去的，补挂上。
	- 点名 ``payment_entry`` 来更正的：按原单作废＋修订，没说的栏照旧，挂接和当场补记的费用跟过去。
	- 没记过的：先挂说了的那张，多出来的（带 ``auto_allocate``）按单据日期从早到晚挂满，挂不下的留作预收预付（所有者 11-19）。
	为什么并成一份：原来各抄一份，补挂只接了付款，客户先付定金、单子后到的一直挂着预收，没有别处会提醒（#5041、#5090）。"""
	from bizhub_erp.procurement_money import expense_bill, owed_before, spent_on

	receive = party_type == "Customer"
	act, side, bill, order = ("收", "sales", "Sales Invoice", "Sales Order") if receive else ("付", "procurement", "Purchase Invoice", "Purchase Order")
	amount, posting = flt(request.get("amount")), str(request.get("posting_date") or frappe.utils.today())[:10]
	if not party or amount <= 0:
		frappe.throw(f"{act}款要写{'客户' if receive else '供应方'}和大于 0 的金额")
	said = {key: str(request.get(key) or "").strip() for key in ("mode_of_payment", "reference_no", "entity")}
	refs = lambda rows: [{"reference_doctype": order if frappe.db.exists(order, name) else bill, "reference_name": name, "allocated_amount": value} for name, value in sorted(rows.items())]  # noqa: E731
	number, chosen = (str(request.get(key) or "").strip() for key in ("payee_account_no", "bank_account"))
	content = lambda: {party_type.lower(): party, "amount": amount, "posting_date": posting, "mode": said["mode_of_payment"],  # noqa: E731
		"reference_no": said["reference_no"], "entity": said["entity"], "allocations": links, **({"bank_account": chosen} if chosen else {})}
	identity, expense, spent = _identity_of(_source_key(request, f"bizhub:{side}_money:payment", content())), request.get("expense"), {}
	old, seen = payment_on_book(request, party_type, party, amount, posting, identity)
	if seen.get("status") == "ask":
		return seen
	# 一条消息同家同额两笔，前一笔已经记上：同日同额防重别把它当成这一笔拦下，拦了老板答也过不去（#5290）。
	request["distinct_from"] = [*(request.get("distinct_from") or ()), *(seen.get("siblings") or ())]
	evidence = _receipt_banks(_company(), number if receive else "", chosen)
	keep = None
	if old:
		posting, hung = str(request.get("posting_date") or old.posting_date)[:10], _linked(old)
		was = {"mode_of_payment": old.mode_of_payment, "reference_no": old.reference_no, "entity": old.get("payer_entity")}
		# 只有点名修改主体或方式才重选科目。补拍有冲突要先核对，不能替人作废、换户或补挂。
		side = old.paid_to if receive else old.paid_from
		different = evidence is not None and frappe.db.get_value("Bank Account", {"company": old.company,
			"account": side, "is_company_account": 1, "disabled": 0}) not in evidence
		change_bank = different and not seen and (chosen or not request.get("rows"))
		# 当场补记的费用跟着原付款一起作废，照改后的重记；说明了不是费用、换了科目的也算改了。
		spent = {(one.doctype, one.name): spent_on(one) for one in booked_together(old)}
		was_spent = next(iter(spent.values()), None)
		expense = expense if "expense" in request else was_spent
		if expense and was_spent and not expense["account"] and not was_spent.get("opening"):   # 这次没说科目的，照原来那笔；原来记的是上年欠款的不照，那是权益科目
			expense = {**expense, "account": was_spent["account"]}
		same = party == old.party and cents(amount) == cents(old.paid_amount)
		if seen or (not change_bank and same and posting == str(old.posting_date)[:10] and all(not value or value == str(was[key] or "") for key, value in said.items())
				and (hung.keys() - spent.keys() or [row["account"] for row in spent.values()] == ([expense["account"]] if expense else []))):
			if different:
				frappe.throw("新回单的收款户和原单不符，请核对我方收款户后再办")
			# 核销按每一对的最终总额算差。旧款不再按今天的配置选户（#5371、#5427）。
			missing = _named_bills(request, party_type, old.party, flt(old.paid_amount), old, hung)
			wanted = hung | {key: flt(hung.get(key, 0) + extra, 2) for key, extra in missing.items()}
			actions, booked, _ = payment_allocations(old, wanted)
			if actions:
				actions.append({"op": "verify", "doctype": "Payment Entry", "name": old.name, "payment_references": booked})
				actions += _note("Payment Entry", old.name, request.get("basis"), "补挂", actor=request.get("actor"), old=old, booked=booked)
			return (_run(request, actions, f"补上{act}款 {old.name} 的挂接")
				if actions else {"status": "already_done", "docs": {"payment": old.name}, "cancelled": [], "summary": f"这笔{act}款已经记过（{old.name}）"}
				) | {"name": old.name, "allocated_amount": flt(sum(wanted.values()), 2)}
		if not same and not request.get("rows"):   # 没说原消息、只点单号的，不改往来方和金额
			frappe.throw(f"更正{act}款不改{'客户' if receive else '供应方'}和金额，请核对原{act}款")
		change_entity = said["entity"] and said["entity"] != was["entity"]
		mode = said["mode_of_payment"]
		# 空方式补填保留普通户，钱包即使用银行或现金类科目也要单独认（#5427）。
		wallets = _wallet_accounts(old.company)
		kind = None if side in wallets else frappe.get_cached_value("Account", side, "account_type")
		change_mode = mode and mode != was["mode_of_payment"]
		if change_mode and not was["mode_of_payment"]:
			account = _mode_account(old.company, mode, receive)
			change_mode = kind != "Bank" if not account else account != side and not (
				kind == "Cash" and account not in wallets and frappe.get_cached_value("Account", account, "account_type") == "Cash")
		if not change_bank and not change_mode and not (change_entity and kind == "Bank"):
			keep = old
			if different:
				frappe.throw("新回单的收款户和原单不符，请核对我方收款户后再办")
		links = revised_links(old, hung, spent, None if request.get("allocations") is None and party == old.party else links, bill, order, amount, act)
		if change_bank:
			was["entity"] = None
			if not mode and kind != "Bank":
				said["mode_of_payment"] = "转账"
		said, identity = {key: value or str(was[key] or "") for key, value in said.items()}, _identity_of(old.bizhub_source_key) or identity
	key = _source_key({"source_key": seen.get("key") or identity}, "", content())
	named = {} if links else receive and _ticket_bills(request, party, amount) or _named_bills(request, party_type, party, amount)
	links = links or named
	if cents(sum(links.values())) > cents(amount):
		frappe.throw(f"挂接合计超过{act}款金额" + ("" if receive else "；原来挂着的应付已经配上发票的，先到“收票”页把那张票撤下来再改"))
	references = refs(links)
	if old and old.party == party:
		references = list(revised_references(old, references))
	if receive and not old and not evidence and not said["entity"] and references and (request.get("allocations") or request.get("original") or request.get("original_message")):
		# 只认点名的原单。不能用按日期自动冲掉的单反推收款户。
		entities = {value for row in references if frappe.get_meta(row["reference_doctype"]).has_field("payer_entity")
			and (value := frappe.db.get_value(row["reference_doctype"], row["reference_name"], "payer_entity"))
			and value != "未指明主体"}
		if len(entities) == 1:
			said["entity"] = entities.pop()
	doc = payment_doc(party_type, party, amount, posting, said, key, references, str(request.get("basis") or "").strip(),
		old and old.get("bizhub_source_message") or request.get("source_message"), old=keep, evidence=evidence, ask=bool(request.get("rows") if receive else old))
	if choices := doc.pop("bank_choices", None):
		if not request.get("rows"):
			frappe.throw("请核对回单，选择我方付款户")
		return {"status": "choose_bank", "banks": choices}
	actions, before = list(masters), expense and expense.get("opening") and request.get("auto_allocate") is not False
	if before and not (old and party == old.party and any(row.get("opening") for row in spent.values())):   # 更正补记过的那笔，照原来补的重开，不再找别的单冲
		owed = owed_before(doc, request["distinct_from"])
		if owed["status"] == "ask":
			return owed
		before = expense = owed["status"] == "new" and expense
	if old:
		actions.append({"op": "replace_payment", "name": old.name, "spent": spent, "doc": doc})
	fee = expense and (before or not links) and request.get("auto_allocate") is not False and expense_bill(doc, expense, content(), keep=before or spent and old.party == party)
	if fee:
		fee[0]["attachments"] = request.get("attachments")
		actions += fee
	actions.append({"ref": "payment", "op": "submit", "doctype": "Payment Entry", "doc": doc, "attachments": request.get("attachments")})
	if old:
		actions += _note("Payment Entry", "$payment", doc.get("remarks") or "", f"更正{act}款", actor=request.get("actor"), old=old,
			booked=None if fee else doc["references"], header={key: doc[key] for key in ("party", "paid_amount", "posting_date", "mode_of_payment", "reference_no", "payer_entity")})
	if not before and (named or not doc["references"]):
		actions += _by_date(request, "$payment")
	what = "补记上年欠款" if fee and before else "记成费用" if fee else f"挂 {len(doc['references'])} 张{'销售单' if receive else '应付单'}"
	if receive and request.get("preview") and (number := frappe.db.get_value("Bank Account",
			{"company": doc["company"], "account": doc["paid_to"], "is_company_account": 1, "disabled": 0}, "bank_account_no")):
		what += f"，收款账号尾号 {number[-4:]}"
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


def _vat_target(direction):
	return ("sales_invoice", "销售单") if direction == "销项" else ("purchase_invoice", "应付单")


def _vat_rows(request, direction, doc):
	"""读单只选单号，照已有的账本分配口算；会计明确填的金额仍照填。"""
	if isinstance(names := request.get("original"), list) and request.get("allocations") is None:
		return _vat_rows_by_date(doc, direction, doc["grand_total"], named=tuple(names), lock=not request.get("preview")) if names else ([], "")
	sign = 1 if flt(doc["grand_total"]) > 0 else -1
	wanted = _allocations([{**row, "amount": abs(flt(row.get("amount")))} for row in request.get("allocations") or []], *_vat_target(direction))
	return [{"reference_doctype": DIRECTIONS[direction][1], "reference_name": name, "allocated_amount": sign * amount}
		for name, amount in sorted(wanted.items())], ""


def _set_vat_allocations(request, direction):
	name = str(request.get("vat_invoice") or "").strip()
	vat = frappe.get_doc("VAT Invoice", name, check_permission="read", for_update=True)
	if vat.docstatus != 1 or vat.direction != direction:
		frappe.throw("这张增值税发票不是有效单 " + name)
	bill = direction == "进项" and request.get("payable")   # 票先登记、应付后记的：应付和挂票一次提交；已经挂了的就是记过（#5281）
	if (bill or isinstance(request.get("original"), list)) and (vat.allocations or cents(vat.allocated_before_cutover)):
		return {"status": "already_done", "docs": {"vat_invoice": name}, "cancelled": [], "summary": f"增值税发票 {name} 已经挂了应付", **_allocation_receipt(name)}
	rows, short = ([{"reference_doctype": bill["doctype"], "reference_name": "$payable", "allocated_amount": flt(vat.grand_total)}], ""
		) if bill else _vat_rows(request, direction, vat.as_dict())
	if direction == "进项":
		check_void_vat_allocations(vat.invoice_status, rows, vat.allocations)
	actions = _payable_first(request) if bill else []
	actions.append({"op": "vat_allocations", "doctype": "VAT Invoice", "name": name, "allocations": rows})
	actions += _note("VAT Invoice", name, request.get("basis"), "改分配", actor=request.get("actor"), old=vat, booked=None if bill else rows)
	actions += _note("VAT Invoice", name, short, "没挂完")
	summary = f"增值税发票 {name} 分到 {len(rows)} 张{_vat_target(direction)[1]}，共 {sum(abs(row['allocated_amount']) for row in rows):,.2f}"
	return _run(request, actions, summary) | ({"hung": f"{summary}。{short}"} if short else {})


def _payable_first(request) -> list:
	"""按票面补记的那张应付：和挂票、存票一次提交，断在中间不剩半笔（#5281）。"""
	bill = dict(request["payable"])
	note = bill.pop("note")
	return [{"ref": "payable", "op": "submit", "attachments": request.get("attachments"), **bill}, {"op": "comment", "doctype": bill["doctype"], "name": "$payable", "note": note}]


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
	parties = frappe.get_all(kind, fields=["name", "tax_id", "disabled", f"{kind.lower()}_name as title"])
	by_tax = [row for row in parties if tax_id and row.tax_id == tax_id]
	if live := [row.name for row in by_tax if not row.disabled]:
		return live[0] if len(live) == 1 else ""
	if not name:
		return ""
	aliases = {row.parent for row in frappe.get_all("BizHub Alias", filters={"parenttype": kind, "parentfield": "bizhub_aliases"},
		fields=["parent", "alias"]) if plain(row.alias) == plain(name)}
	by_name = [row for row in parties if row.name in aliases or plain(name) in (plain(row.name), plain(row.title))]
	matches = [row for row in by_name if not row.disabled]
	if len(matches) == 1 and (not tax_id or not matches[0].tax_id or tax_id == matches[0].tax_id):
		return matches[0].name
	# 第一次打交道的供应方按税局全称建档：空着的话，值班台照这张票建不了应付（12-04 那批三张里有一张是新店）。自家公司互开的不建。
	# 票上没读出税号、账上又有像是同一家的（总公司和分公司、短名字），认不准，也空着等人认：另建一家，付款时记过的费用就对不上，会再记一遍。
	# 这家的档案停用了的也空着：照全称另建，一家就成了两份档案。
	known = by_tax or by_name or frappe.db.exists("Payer Entity", name) or not tax_id and _same_house(name)
	return name if kind == "Supplier" and not known else ""


def has_original(name) -> bool:
	return bool(frappe.db.exists("File", {"attached_to_doctype": "VAT Invoice", "attached_to_name": name,
		"file_type": ["in", ["PDF", "PNG", "JPG", "JPEG", "OFD", "XML", "WEBP"]]}))


def _late_original(request, old) -> list:
	"""票已在账上，后到的那份原件补挂上去；已经挂着照片或 PDF 的不再加，不管哪儿来的、叫什么名字。
	为什么：一件事可以有几个来源，账上只记一份（所有者 12-27）；“包括原件啥的都只留一份就行”（所有者 12-30）。原先只认打了标签、名字带票号的，别处来的会再挂一份。"""
	if not request.get("attachments") or has_original(old.name):
		return []
	return [{"op": "attach", "doctype": "VAT Invoice", "name": old.name, "attachments": request["attachments"]}]


def _supplement_archived_vat(request, direction, old, doc):
	# 票的状态只往前走：账上还写“正常”、税局已经红冲或作废的，照税局的改；倒着来的（旧清单、旧原件）不改回去。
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
	if doc.get("return_against") and old.return_against != doc["return_against"]:
		if old.return_against or old.allocated_total or old.invoice_status == "已作废":
			facts.append("return_against")
	if facts:
		return _keep_recorded_vat(request, direction, old, doc, facts)
	actions = []
	labels = {key: doc[key] for key in LABEL_FIELDS if doc.get(key) and (not old.get(key) or key == "invoice_status" and doc[key] != "正常" and (old.get(key) == "正常" or old.get(key) == "已红冲-部分" and doc[key] in ("已红冲-全额", "已作废")))}
	if doc.get("return_against") and not old.return_against:
		return _bind_red(request, old, doc["return_against"], labels)
	if labels:
		actions.append({"op": "set", "doctype": "VAT Invoice", "name": old.name, "values": labels})
	actions += _late_original(request, old)
	if actions:
		return _run(request, actions, f"补齐增值税发票 {old.invoice_no} 的原件或标签") | {"name": old.name, "restated": labels.get("invoice_status") not in (None, "正常")}
	return {"status": "already_done", "name": old.name}


def _bind_red(request, red, blue, labels):
	# 已提交的原票关联不可原地改。只修订从未分配的红字档案，原件沿 Frappe 的文件关联带回。
	from bizhub_erp.document_change import _amended_copy
	from bizhub_erp.ledger_apply import _attached_urls, _link_files

	doc = _amended_copy({**red.as_dict(), **labels, "return_against": blue})
	result = _run(request, [*_late_original(request, red), {"op": "revise", "ref": "vat", "doctype": red.doctype, "name": red.name,
		"expected_modified": str(red.modified), "doc": doc}], "补红字发票原票关联", "vat")
	if not request.get("preview") and (urls := _attached_urls(red.doctype, red.name)):
		_link_files({"doctype": red.doctype, "name": result["name"], "attach": list(urls)})
	return result


def _join_waiting_reds(name):
	# 同一批可能也重送了红票。提交前只续接仍未解决、没有其他冲突且从未分配的那一张。
	from bizhub_erp.attention_keys import VAT_SOURCE_CONFLICT
	blue = frappe.get_doc("VAT Invoice", name, for_update=True)
	if blue.docstatus != 1:
		return
	for pending in waiting_reds(blue):
		red = frappe.get_doc("VAT Invoice", pending, for_update=True, check_permission="read")
		claims = frappe.get_all("ToDo", {"status": "Open", "reference_type": "VAT Invoice", "reference_name": pending,
			"bizhub_todo_key": ["like", f"%:{VAT_SOURCE_CONFLICT}:%"]}, pluck="bizhub_todo_key")
		if red.docstatus == 1 and not red.return_against and red.invoice_status != "已作废" and not red.allocated_total and len(set(claims)) == 1:
			with write_gate():  # 同一批蓝票提交前，红蓝两张都已按本次版本锁住。
				_bind_red({}, red, name, {})


def _allocation_receipt(name=None, doc=None) -> dict:
	"""回执里这张票分了多少、还剩多少：读提交后票上 ERPNext 校验算好的已分配、未分配（``allocated_total``、
	``unallocated_amount``）；只预览时库已整体回滚，按要提交的分配行和起算日前已分，用单据校验同一算法算。
	为什么（C229b，#3760）：回执原先按请求里有没有给分配行说“已分／未分”，自动分配或沿用原票分配时票已分完仍报“未分配”。"""
	if doc is None:
		doc = frappe.db.get_value("VAT Invoice", name, ["allocated_total", "unallocated_amount"], as_dict=True) or {}
		return {"allocated_total": flt(doc.get("allocated_total"), 2), "unallocated_amount": flt(doc.get("unallocated_amount"), 2)}
	total = sum(flt(row.get("allocated_amount")) for row in doc.get("allocations") or []) + flt(doc.get("allocated_before_cutover"))
	return {"allocated_total": flt(total, 2), "unallocated_amount": flt(flt(doc.get("grand_total")) - total, 2)}


def _still_hung(old, doc) -> tuple:
	"""更正一张票、没交新挂接的：原来挂的照带，改小了从头数到票面为止，换了对方、正负反了的全放开。返回挂接行和放开了多少。
	和改票同一次提交：以前先放开再改，改那步没过就只放开了一半（#5281）。"""
	left = abs(cents(doc["grand_total"])) - abs(cents(old.allocated_before_cutover)) if (old.party or "") == (doc.get("party") or "") and old.is_return == doc["is_return"] else 0
	rows, freed = [], 0
	for row in old.allocations:
		hung = abs(cents(row.allocated_amount))
		take = max(min(hung, left), 0)
		left, freed = left - take, freed + hung - take
		if take:
			rows.append({"reference_doctype": row.reference_doctype, "reference_name": row.reference_name,
				"allocated_amount": (take if row.allocated_amount > 0 else -take) / 100, "bizhub_line_key": row.bizhub_line_key})
	return rows, f"这次改了票面或对方，原来挂的放开了 {freed / 100:,.2f}" if freed else ""


def _put_vat_invoice(request, direction, kind, *, prepare_party=None):
	number = str(request.get("invoice_no") or "").strip()
	entity = str(request.get("payer_entity") or "").strip()
	if not number or not entity or not flt(request.get("grand_total")):
		frappe.throw("增值税发票要写票号、开票主体和价税合计")
	sign = 1 if flt(request.get("grand_total")) > 0 else -1
	archive_import = request.get("archive_import") is True
	# 存票一张张来，和票夹导入排同一个队：同一张票两条消息同时到，不排队两边都查不到对方，记成两张（#5290）。只预览的不排。
	locked = archive_import or not request.get("preview")
	if locked:
		frappe.db.get_value("Payer Entity", {}, "name", order_by="name asc", for_update=True)
	doc = {field: request.get(field) for field in VAT_FIELDS if request.get(field) not in (None, "")}
	doc.update(invoice_no=number, payer_entity=entity, direction=direction, company=_company(), party_type=DIRECTIONS[direction][0],
		posting_date=str(request.get("posting_date") or frappe.utils.today())[:10], is_return=1 if sign < 0 else 0)
	if archive_import:
		net, tax, gross = [Decimal(str(doc.get(k) or 0)) for k in ("net_total", "tax_amount", "grand_total")]
		if any(not n.is_finite() or n != n.quantize(Decimal(".01")) for n in (net, tax, gross)) or net + tax != gross:
			frappe.throw("票面金额、税额和价税合计须逐分相符，请核实")
		if not frappe.db.exists("Payer Entity", entity):
			frappe.throw("票夹的我方主体未登记")
	if archive_import or not doc.get("party"):
		doc["party"] = _archive_party(doc)
	if not doc.get("party_name") and doc.get("party"):
		# 票面往来方名称（必填）没给就照往来方主数据的名称带上
		party_type = DIRECTIONS[direction][0]
		doc["party_name"] = frappe.db.get_value(party_type, doc["party"], f"{party_type.lower()}_name") or doc["party"]
	if archive_import and sign < 0 and request.get("archive_blue_invoice_no") and doc.get("party_tax_id"):
		doc["return_against"] = frappe.db.get_value("VAT Invoice", {"payer_entity": entity, "direction": direction, "docstatus": 1, "is_return": 0,
			"party_tax_id": doc["party_tax_id"], "invoice_no": request["archive_blue_invoice_no"], "invoice_status": ["!=", "已作废"]}, "name")
	if request.get("return_against"):
		original = frappe.db.get_value("VAT Invoice", {"payer_entity": entity, "direction": direction, "docstatus": 1,
			"invoice_no": str(request["return_against"]).strip()}, "name")
		if not original:
			frappe.throw(f"红字票指的原票 {request['return_against']} 不是有效增值税发票，请核对原票号，先记蓝票再重试")
		doc["return_against"] = original
	faces, face_note = _vat_face_lines(request, doc.get("party"), sign)
	actions = []
	rows = []
	given, _ = _vat_rows(request, direction, doc) if request.get("allocations") is not None else (None, "")
	current = frappe.db.get_value("VAT Invoice", {"payer_entity": entity, "direction": direction, "invoice_no": number,
		"docstatus": 1}, ["name", "allocated_before_cutover"], as_dict=True, for_update=locked)
	if "original_for" in request and (current and current.name) != request["original_for"]:
		frappe.throw("要补的原票已变化，请重新预览")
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
		old = frappe.get_doc("VAT Invoice", current.name, for_update=locked or direction == "进项")
		if archive_import:
			old.check_permission("read")
			return _supplement_archived_vat(request, direction, old, doc) | {"archive_verified": True, "existing": True, "original": old.name}
		# 改票时没给的栏照原票：票面名字没变就还是原来那家。为什么：没给编号、税号的重认一遍常认不出，一空就当成换了对方，挂好的全放开了（#5290）。
		from bizhub_erp.same_one import plain

		same = plain(doc.get("party_name") or old.party_name) in (plain(old.party_name), plain(old.party))
		if same and not request.get("party"):
			doc["party"] = old.party or doc["party"]
		for field in (*LABEL_FIELDS, *(("party_name", "party_tax_id") if same or doc["party"] and doc["party"] == old.party else ())):
			doc.setdefault(field, old.get(field))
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
		rows, short = (given, "") if given is not None else _still_hung(old, doc)
		if direction == "进项":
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
	auto, named, bill = [], [], None if current else request.get("payable")
	waiting = not current and waiting_reds(doc)
	archive_exempt = False
	if not current:
		rows, short = given or [], ""
		if archive_import or request.get("auto_allocate"):   # 票从哪来都一样分：付款时先记的费用也是应付，票后来了就挂到它上面，不记第二遍
			party = doc.get("party")
			archive_exempt = (waiting or sign < 0 or doc.get("invoice_status", None if archive_import else "正常") != "正常"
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
		elif given is None and isinstance(request.get("original"), list):
			named = request["original"]
			auto, short = _vat_rows(request, direction, doc)
			rows = auto
	if bill:  # 没有应付可挂、答了按票面补记的：应付和票一次提交，断在中间不剩半笔（#5281）
		rows = [{"reference_doctype": bill["doctype"], "reference_name": "$payable", "allocated_amount": flt(doc["grand_total"])}]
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
	if bill:
		actions += _payable_first(request)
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
	if waiting and not request.get("preview"):
		frappe.db.before_commit.add(lambda: _join_waiting_reds(result["name"]))
	result.update(_allocation_receipt(doc=doc) if result["status"] == "preview" or not result.get("name")
		else _allocation_receipt(result["name"]))
	if auto:
		result["auto_allocated"] = [[r["reference_doctype"], r["reference_name"], r["allocated_amount"]] for r in auto]
		result["hung"] = "。".join(filter(None, (f"挂到 {hung}" if named else f"{hung}：{AUTO_NOTE}", short)))  # 读单的卡照这句说，和时间线一致
	if archive_import:
		result.update(archive_verified=True, existing=False, resolved_party=doc.get("party"), archive_exempt=bool(archive_exempt))
	return result


def _keep_recorded_vat(request, direction, old, doc, facts, *, claim=None, since=None):
	"""已记的票和后到的说法要紧事实对不上：原票不动；用现成的“按编号同步待办”开一条待审（进所有者工作台“要你处理”，
	规则登记在后端采购／销售的关注清单里），时间线记两边各是什么。同样的对不上（同一组说法）只开一条；所有者关掉
	（按原票不改）以后同样的说法再来不重开，换了说法才另开一条；``since`` 是引出这一问的票哪时记的、或税局哪时改了它的状态，比关掉晚的照样再问。"""
	from html import escape

	from bizhub_erp.attention_board import rule_label
	from bizhub_erp.attention_keys import VAT_SOURCE_CONFLICT, fingerprint, todo_key
	from bizhub_erp.native_attention import settings_for
	from bizhub_erp.tax_list import recipients

	def shown(key, value):
		return f"{flt(value):,.2f}" if key in ("net_total", "tax_amount", "grand_total") else str(value or "空")

	fact_labels = {**VAT_KEY_FACTS, "return_against": "红冲原票", "risk": "税局待核", "party_name": "票面往来方", "party_tax_id": "往来方税号"}
	diff = "；".join(f"{fact_labels[key]} 已记 {shown(key, old.get(key))}、这次 {shown(key, doc.get(key))}" for key in facts)
	scope = "procurement" if direction == "进项" else "sales"
	claim = claim or fingerprint(*(f"{k}={doc.get(k)}" for k in facts))[:8]
	key = todo_key(scope, VAT_SOURCE_CONFLICT, f"{old.name}:{claim}")
	lines = (("对象", f"{direction}票 {old.invoice_no}（{old.party_name or old.party}）"), ("异常类型", rule_label(scope, VAT_SOURCE_CONFLICT)),
		("类别", "待审"), ("业务时间", str(old.posting_date or "")),
		("原因", f"同一张发票两边对不上：{diff}。原票没动；要按这次的改，在更正入口改这张票；按原票不改，关掉这条。"))
	basis = str(request.get("basis") or "").strip()
	note = f"后到的说法和已记的对不上，没改票：{diff}" + (f"（这次的依据：{basis}）" if basis else "")
	actions = [{"op": "sync_todos", "scope": scope, "roles": recipients(settings_for(scope).get("roles")), "keys": [key],
		"items": [{"key": key, "description": "<br>".join(f"{escape(label)}：{escape(value)}" for label, value in lines if value),
			"reference_doctype": "VAT Invoice", "reference_name": old.name}], "reopen_closed": False, "reopen_after": {key: since}},
		{"op": "comment", "doctype": "VAT Invoice", "name": old.name, "note": note}]
	return _run(request, actions, f"增值税发票 {old.invoice_no} 两边对不上，原票没动、交你定") | {
		"name": old.name, "kept_recorded": facts, "diff": diff, **_allocation_receipt(old.name)}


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
	"""应收应付单自动抵预收预付时放过几种（#5218）：还在问、等退款的，抵掉了要退的钱就没人追；写明是另一个主体收付的也放过，挂在自己订单上的定金不算，那是说好了付这张的；
	勾了“这家付款先挂着”的供应商只带挂在本单订单上的定金（自带的“只带已挂本单的付款”），人在单子上点“获取预付”挑的照留（#5281、#5367）。"""

	def validate(self):
		if self.allocate_advances_automatically and held("Supplier", self.get("supplier")):  # 没勾自动的不动：勾上这一格，人点“获取预付”也只剩挂了本单的
			self.only_include_allocated_payments = 1
		super().validate()

	def get_advance_entries(self, include_unallocated=True):
		if not include_unallocated and not any(row.get("sales_order") or row.get("purchase_order") for row in self.items):
			return []   # 没有订单就没有可带的：自带取日记账预收预付时漏了这个条件，会把别家单上的也拿来（v16.64.2 和主开发分支 12-31 都没修，accounts_controller.get_advance_journal_entries）
		asked = frappe.get_all("ToDo", {"status": "Open", "bizhub_todo_key": ["like", OVERPAID + "%"]}, pluck="reference_name")
		rows = super().get_advance_entries(include_unallocated)
		other = of_other_entity("Payment Entry", [row.reference_name for row in rows], self.get("payer_entity")) | of_other_entity(
			"Journal Entry Account", [row.reference_row for row in rows if row.reference_type == "Journal Entry"], self.get("payer_entity"))  # 凭证的主体写在行上
		return [row for row in rows if row.reference_name not in asked and (row.against_order or not {row.reference_name, row.reference_row} & other)]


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
