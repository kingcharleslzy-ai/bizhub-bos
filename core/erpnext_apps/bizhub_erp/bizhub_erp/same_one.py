"""这一笔账上记过没有。收款、付款、发货、收货、外协送回、订单、退货减应收都问这里，全系统只此一处（#4985）。

为什么只认消息和内容：读单从来不写“第几张图、第几笔”，同一条消息重读，笔数、次序、金额都会变。拿第几笔当身份，
记过的会再记一遍，或者把旁边那笔改掉（12-26 两台机的旧单里有 15 笔）。所以把这次读出来的几笔和这条消息已经记下的
几张，一张对一笔：
1. 对得上（写的号一样，或家、数、日子都一样）就是记过；改过的单，改之前的样子也算；
2. 这条消息记过、没对上的，作废过的，同一个号数却不同的，别的消息记的像是同一笔的：停下来问，不去改账；
3. 都不是，才是新的一笔。
每条判断是哪张真单碰到的，写在 #4985；没有真单碰过的不加，停下来问。
"""

import json
import re
from collections import defaultdict
from decimal import Decimal
from types import SimpleNamespace
from unicodedata import normalize


# 站外预览和站内保存共用本文件。预览使用已按权限读出的单据，不加载站点和数据库。
if __package__ == "bizhub_erp":
	import frappe
	from frappe.permissions import get_role_permissions, has_user_permission
	from frappe.utils import date_diff, flt

	from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import cents
	from bizhub_erp.ledger_apply import EXPENSE, _PAIR, _paper_differs
	from bizhub_erp.native_attention import settings_for
	from bizhub_erp.shipment_business import WAYBILL_FIELDS, waybills
	from bizhub_erp.stock_batch_rules import batch_label

# 往来方栏、日期栏、原件自己的号
BOOKS = {
	"Payment Entry": ("party", "posting_date", "reference_no"),
	"Delivery Note": ("customer", "posting_date", "instructions"),
	"Purchase Receipt": ("supplier", "posting_date", "supplier_delivery_note"),
	"Purchase Invoice": ("supplier", "posting_date", None),  # 买不管库存的、货还没到的，只有应付、没有收货单（#5281）
	"Subcontracting Receipt": ("supplier", "posting_date", "supplier_delivery_note"),
	"Sales Order": ("customer", "transaction_date", "po_no"),
	"Purchase Order": ("supplier", "transaction_date", None),
	"Sales Invoice": ("customer", "posting_date", None),
}
# 给了金额就只看钱：折让只看一共少收多少，不看货品，早先的折让单上写着货；货还没到先减应收的退货也记在销售单上，那种照货比
MONEY = {"Payment Entry": "base_paid_amount", "Sales Invoice": "grand_total", "Purchase Invoice": "grand_total"}
BILLED_FIRST = ("bos:invoice:", ":expense:")
AUTO_BILL = "bizhub:subcontract_bill"  # 委外收货时自动开的应付，来源键这么开头
VERIFIED_SOURCE_ROW = "verified_source_row"
MESSAGE = "opening:wechat_messages:"  # 群消息在往来记录上的来源键


def plain(number) -> str:
	"""原件的号去掉标点、空格、全半角、大小写再比：同一张纸再拍一次，多半只差在写法。票面上的往来方名称也这么比。"""
	return "".join(filter(str.isalnum, normalize("NFKC", str(number or "")))).casefold()


def _written(field, value):
	"""单号栏里写的号：发货单没有备注栏，写在“说明”里，前头带“凭证 ”。"""
	return str(value or "").partition("凭证 ")[2] if field == "instructions" else value


def _numbers(number, waybill=None, sure=True) -> dict:
	"""一张单上写过的号，哪一栏写的都收进 ``nos``。录入页自编的（“自编…”，见前端 ``autoVoucher``）不算，换张表就换一个（#5250）；快递单号一格能写几个，会分段写、会漏写“SF”，切出来的短头家家一样，不算号。
	``sure``：单号栏里的确是送货单号。录入页分两栏以前快递单号也写在那里，手工记的、没写快递单号、又有连着九位以上数字的，认不清是哪种（#5254）。"""
	number = "" if str(number or "").strip().startswith("自编") else str(number or "")
	parcels, loose = ({plain(one).removeprefix("sf") for one in (*re.split(r"[,;/、\n]+", normalize("NFKC", str(text or ""))), *(long for long in waybills(text) if len(long) > 7))} - {""}
		for text in (waybill, number))
	return {"number": plain(number), "waybills": parcels, "nos": parcels | loose, "sure": bool(sure or parcels) or not re.search(r"\d{9}", "".join(number.split()))}


def _compare(one, two) -> str:
	"""看号是不是同一批，全在这里判：``same`` 有一个号相同；``number``、``waybill`` 同一种号两边都写了却不同，是两批；空的是说不准，没写号，或者写的不是同一种。``order`` 是客户单号，只有自己减库存的销售单上有（#5251）。"""
	if one.order and two.order and one.order != two.order or one.sure and two.sure and one.number and two.number and one.number != two.number:
		return "number"
	return "same" if one.nos & two.nos else "waybill" if one.waybills and two.waybills else ""


def _goods(rows, digits=6) -> list:
	"""货单按货品比合格数和拒收数。合格的和拒收的，有人写一行，有人分两行写，是一回事。"""
	total = {}
	for row in rows:
		line = total.setdefault(row.get("item_code") or row.get("item_name"), [0, 0])
		line[0], line[1] = flt(line[0] + abs(flt(row.get("qty"))), 6), flt(line[1] + abs(flt(row.get("rejected_qty"))), 6)
	return sorted([item, *(flt(number, digits) for number in line)] for item, line in total.items())


class _Books:
	"""账上的单，读成同一个样子再比。"""

	def __init__(self, doctype, where, sources, money, everyone=False):
		self.doctype, self.where, self.pay, self.everyone = doctype, where, doctype == "Payment Entry", everyone
		self.money, self.rejects = money, doctype in ("Purchase Receipt", "Subcontracting Receipt")
		self.party, self.day, self.number = BOOKS[doctype]
		self.waybill = WAYBILL_FIELDS.get(doctype)
		self.sold = bool(where.get("update_stock"))  # 自己减库存的销售单，也是一次发货（#5251）
		self.split = doctype == "Sales Invoice" and bool(where.get("is_return"))  # 一块货开在几张应收上，一次扣重就有几张红字，合起来才是一笔（#5292）
		self.digits = 4 if self.split else 6  # 按块分票的换回克，小数尾巴凑不满六位
		self.noted = frappe.get_meta(doctype).has_field("bizhub_source_message")
		# 订单、折让、外协送回和早先的单上没登记消息：看它挂在哪条消息上。
		links = frappe.get_all("Communication Link", filters={"parenttype": "Communication", "link_doctype": doctype, "parent": ["in", list(sources)]}, fields=["parent", "link_name"]) if sources else []
		self.hung = defaultdict(list)
		for row in sorted(links, key=lambda row: list(sources).index(row.parent)):
			self.hung[row.link_name].append(sources[row.parent])

	def read(self, lock=False, **filters) -> list:
		"""``lock``：同一条消息同时在记的那笔刚提交，普通读看不见，要加锁读（C210a）；只许用在带索引的栏上，不然锁住整张表。"""
		fields = ["name", "modified", "docstatus", "amended_from", self.party, self.day, *filter(None, (self.number, self.waybill, self.sold and "po_no")),
			*(["bizhub_source_message"] if self.noted else []), *([self.money] if self.money else []), *(["return_against"] if self.where.get("is_return") else []), *(["bizhub_source_key"] if self.split or self.doctype == "Purchase Invoice" else [])]
		options = {"filters": {**self.where, **filters}, "order_by": "creation asc, name asc"}
		rows = (frappe.db.get_values(self.doctype, fieldname=fields, as_dict=True, for_update=True, **options) if lock
			else frappe.get_list(self.doctype, fields=fields, limit_page_length=0, ignore_permissions=self.everyone, **options))
		return [SimpleNamespace(doctype=self.doctype, order=plain(row.get("po_no")) if self.sold else "", against=row.get("return_against"), name=row.name, modified=str(row.modified), docstatus=row.docstatus, amended_from=row.amended_from, party=row[self.party], day=str(row[self.day])[:10],
			ahead=any(mark in str(row.get("bizhub_source_key") or "") for mark in BILLED_FIRST), spent=EXPENSE in str(row.get("bizhub_source_key") or ""), once=self.once(row) if self.split else row.name, message=str(row.get("bizhub_source_message") or next(iter(self.hung.get(row.name, ())), "")),
			**_numbers(_written(self.number, row.get(self.number)),
				row.get(self.waybill), not self.waybill or row.get("bizhub_source_message")), what=abs(cents(row[self.money])) if self.money else None) for row in rows]

	def once(self, row) -> str:
		"""一次记的几张红字是同一个键，后几张加 ``:bill``，修订过的加 ``~``。"""
		key = str(row.get("bizhub_source_key") or "").partition(":bill")[0]
		return row.amended_from and key.rpartition("~")[0] or key or row.name

	def fill(self, docs) -> list:
		"""货单的明细一次取齐。"""
		items = []
		for doctype in {doc.doctype for doc in docs}:
			names = [doc.name for doc in docs if doc.what is None and doc.doctype == doctype]
			items += frappe.get_all(f"{doctype} Item", filters={"parent": ["in", names]}, fields=["parent", "item_code", "item_name", "qty",
				*(["rejected_qty"] if self.rejects else []), *(["stock_qty", "conversion_factor", "sales_invoice_item"] if self.split else [])]) if names else []
		if self.split and items:  # 来件的数是发货单的单位（克），应收可以按块开：换回去再比
			billed = dict(frappe.get_all("Sales Invoice Item", {"name": ["in", [row.sales_invoice_item for row in items]]}, ["name", "dn_detail"], as_list=True))
			unit = dict(frappe.get_all("Delivery Note Item", {"name": ["in", [*billed.values()]]}, ["name", "conversion_factor"], as_list=True))
			for row in items:
				row.qty = flt(row.stock_qty) / (unit.get(billed.get(row.sales_invoice_item)) or row.conversion_factor or 1)
		for doc in docs:
			if doc.what is None:
				mates = {one.name for one in docs if one.once == doc.once and one.docstatus == 1} if doc.docstatus == 1 else {doc.name}
				doc.what = _goods([row for row in items if row.parent in mates], self.digits)
		return docs

	def chains(self, docs) -> list:
		"""取消后修订的还是原来那一笔：顺着账本自带的修订链，一条链算一张。"""
		known, found = {doc.name: doc for doc in docs}, {}
		for doc in self.fill(docs):
			root = doc
			while root.amended_from in known:
				root = known[root.amended_from]
			found.setdefault(root.once, []).append(doc)
		return [SimpleNamespace(versions=versions, names={doc.name for doc in versions}, message=versions[-1].message,
			doc=next((doc for doc in versions if doc.docstatus == 1), versions[-1])) for versions in found.values()]


def _messages(**filters) -> dict:
	"""{往来记录: 群消息号}"""
	rows = frappe.get_all("Communication", filters=filters, fields=["name", "bizhub_source_key"], order_by="creation asc")
	return {row.name: row.bizhub_source_key.removeprefix(MESSAGE) for row in rows if str(row.bizhub_source_key or "").startswith(MESSAGE)}


def _resent(own) -> dict:
	"""发过同一个文件的别的消息，认附件自带的内容摘要，不看图。"""
	files = {"attached_to_doctype": "Communication"}
	hashes = frappe.get_all("File", filters={**files, "attached_to_name": ["in", own], "content_hash": ["is", "set"]}, pluck="content_hash") if own else []
	twins = frappe.get_all("File", filters={**files, "attached_to_name": ["not in", own], "content_hash": ["in", hashes]}, pluck="attached_to_name") if hashes else []
	return _messages(name=["in", twins]) if twins else {}


def _ask(kind, me, docs, doctype) -> dict:
	unit, doc, money = "笔" if doctype == "Payment Entry" else "张", docs[0], isinstance(me.what, int)
	names = "、".join(row.name + ("（草稿）" if row.docstatus == 0 else "") for row in docs)
	differs = "；".join(filter(None, (
		doc.party != me.party and f"往来方那张是 {doc.party}，这次是 {me.party}",
		doc.what != me.what and (f"金额那张是 {doc.what / 100:,.2f}，这次是 {me.what / 100:,.2f}" if money else "货品或数量不一样"),
		_compare(me, doc) == "waybill" and "运单号不一样",
		_compare(me, doc) == "number" and "单号不一样",
		me.against and doc.against and me.against != doc.against and f"退的原单那张是 {doc.against}，这次是 {me.against}",
		me.day != doc.day and f"日期那张是 {doc.day}，这次是 {me.day}"))) or "那张还没提交"
	mend, other = "那张记错了就到那张单上改", f"是另外一{unit}，点“按原样入账”。"
	fact, then = {
		"changed": (f"这条消息已经记过 {names}，这次读出来的不一样（{differs}）。", f"就是那一{unit}，点“不入账”，{mend}。"),
		"voided": (f"这一{unit}记过 {names}，后来作废了。", f"要重新记，点“按原样入账”；这{unit}不做了，点“不入账”。"),
		"number": (f"同一个号已经记在 {names}，这次的不一样（{differs}）。", f"就是那一{unit}，点“不入账”，{mend}；不是同一{unit}，把号改对再入账。"),
		"paper": (f"同一份原件已经记过 {names}，像是同一{unit}。", f"就是同一{unit}，点“不入账”；{other}"),
		"beside": (f"一起发来的另一处也写着收了这么多，已经记成 {names}，这两处说的是不是同一笔？", f"是同一笔，点“不入账”；{other}"),
		"alike": (f"账上已经记过同一家、{'同金额' if money else '同样的货'}、{'运单号也一样' if me.nos & doc.nos else '日期相近'}的一{unit}（{names}），像是同一{unit}。", f"就是同一{unit}，点“不入账”；{other}"),
	}[kind]
	if kind == "alike" and me.nos and doc.nos and not _compare(me, doc):
		fact += "两边写的单号可能不是同一种（送货单号、运单号），单看号分不出是不是同一批。"
	return {"kind": kind, "doctype": doc.doctype, "names": [row.name for row in docs], "fact": fact, "then": then, "other": kind not in ("number", "changed"),
		"numbered": kind in ("number", "changed", "voided") and bool(me.number) and all(row.number for row in docs)}


def same_one(request=None, *, groups=None, lock=False, everyone=False, **evidence):
	"""同源、硬号、明确指认、疑似依次交证。每组给出范围及其中已核实的对象，首个非空组只能认一张。"""
	if evidence:
		groups = _catalog_rows(**evidence)
	if groups is None:
		if "supplier" in request:
			frappe.has_permission("Purchase Invoice", "read", throw=True)
			facts = _fee_lines(request)
		elif "doctypes" in request:
			facts = _stock_lines(request)
		else:
			facts = _ledger_rows(request, lock=lock, everyone=everyone)
		# 整组行可拼出几张实单。对上的几行不能盖掉余行冲突。
		group = facts.get("docs") or facts.get("booked") or facts.get("names")
		if not group and not facts.get("kind") and (prior := request.get("prior")) and set(prior["names"]) - set(request.get("distinct_from") or ()):
			facts = {**prior, "kind": "alike"}
		return {**facts, "status": "ask" if facts.get("kind") else "recorded" if group else "new"}
	for basis, candidates, verified, *details in groups:
		if not candidates:
			continue
		match = verified[0] if len(verified) == 1 else None
		if details:
			return details[0](match)
		return {"status": "recorded" if match is not None else "ask", "basis": basis, "match": match, "candidates": candidates}
	return None if evidence else {"status": "new"}


def _ledger_rows(request, *, lock, everyone):
	"""``rows`` 是同一次读出来的几笔（``index`` 是要记的这笔）：``{party, amount 或 goods, day（这笔要记在哪天）, number, waybill, against（退自哪张原单，说得出才带）, order（客户单号，只跟自己减库存的销售单比）, messages:[主消息, 引用的…], doc: 早先记成的那张，formal_refs: 读单指到的原单线索，paper: 待核的货单明细}``，
	``days``：别的消息记的，日期差几天以内算像（不给就不查）；``distinct_from``：有人答过不是它们；``redo``：有人叫它重记，作废过的不再问；
	``source_key``：同一个号（或同一次请求）固定的键；``where``：收还是付、是不是退货；``name``：正在看的这张草稿，不和自己比。
	回 ``status``：recorded（``names`` 是哪张，``own`` 是不是这条消息自己记的）、new（``key`` 是能用的来源键，``siblings`` 是同一次读出来的另几笔已经记成的那几张，不是这笔）、
	``pages``：一张单分几页发、合成一张记的，前一页再点入账要认得出已经合进哪张；
	ask（``fact`` 说给人听，``then`` 怎么点，``other`` 能不能答“是另一笔”，``numbered`` 两边都写着号）。"""
	doctype, days, redo, denied = request["doctype"], request.get("days"), request.get("redo"), set(request.get("distinct_from") or ())
	numbers = {str(number) for row in request["rows"] for number in row.get("messages") or ()}
	own = _messages(bizhub_source_key=["in", [MESSAGE + number for number in numbers]]) if numbers else {}
	twins = _resent(list(own))
	money = MONEY.get(doctype) if all("amount" in line for row in request["rows"] for line in row.get("goods") or [row]) else None
	books = _Books(doctype, request.get("where") or {}, {**own, **twins}, money, everyone)
	rows = [SimpleNamespace(party=row.get("party"), day=str(row.get("day") or "")[:10], **_numbers(row.get("number"), row.get("waybill"), not books.waybill or row.get("messages")), order=plain(row.get("order")), against=row.get("against"), doc=row.get("doc"),
		messages=[str(value) for value in row.get("messages") or []],
		what=sum(cents(line.get("amount")) for line in row.get("goods") or [row]) if money else _goods(row.get("goods") or [], books.digits)) for row in request["rows"]]
	at = int(request.get("index") or 0)
	me, source = rows[at], request["rows"][at]
	docs = books.read(lock, docstatus=["!=", 0], bizhub_source_message=["in", list(numbers)]) if numbers and books.noted else []
	more = {name for name, hung in books.hung.items() if numbers & {*hung}} | {row.doc for row in rows if row.doc}
	docs += books.read(docstatus=["!=", 0], name=["in", list(more - {doc.name for doc in docs})]) if more else []
	# 同消息只记应付的旧读法也占这笔。发票或付款先到的费用不占收货，照旧挂到货单（#5278）。
	if doctype == "Purchase Receipt" and request.get("include_bills"):
		frappe.has_permission("Purchase Invoice", "read", throw=True)
		bills = _Books("Purchase Invoice", books.where, {**own, **twins}, None, everyone)
		linked = {name for name, hung in bills.hung.items() if numbers.intersection(hung)}
		invoices = bills.read(docstatus=["!=", 0], bizhub_source_message=["in", list(numbers)]) if numbers and bills.noted else []
		if missing := linked - {d.name for d in invoices}:
			invoices += bills.read(docstatus=["!=", 0], name=["in", list(missing)])
		by_source = {d.message for d in docs}
		docs += bills.fill([d for d in invoices if d.message not in by_source and not d.ahead])

	pool, taken = books.chains(docs), {}

	def alike(row, doc):   # 退货说得出退的是哪张原单的，退自另一张就不是同一笔
		return doc.what == row.what and not (row.against and doc.against and row.against != doc.against)

	def same(row, doc):
		return alike(row, doc) and doc.party == row.party

	def equal(row, doc):
		return bool(row.number) and row.number == doc.number

	def by_day(row, doc):
		return same(row, doc) and row.day == doc.day and not _compare(row, doc)

	for test in (
		lambda row, doc: same(row, doc) and _compare(row, doc) == "same",
		lambda row, doc: row.doc == doc.name and _compare(row, doc) != "waybill",  # 早先记成哪张是按次序记的，两张面单重读会换次序（#5254）
		equal,
		by_day,
	):
		# 没有每笔回执的旧消息，两笔都对得上同一张收付款单时，按行序认走会把另一笔再记一次（#5281）。
		if books.pay and test is by_day and id(me) not in taken:
			for chain in pool:
				if chain.doc.docstatus != 1 or chain in taken.values():
					continue
				matches = [row for row in rows if id(row) not in taken and chain.message in row.messages
					and any(by_day(row, doc) for doc in chain.versions)]
				if any(row is me for row in matches) and len(matches) > 1:
					return {**_ask("changed", me, [chain.doc], doctype), "other": False, "numbered": False,
						"fact": f"同一条来源有几笔款都对得上 {chain.doc.name}。", "then": "请先核对是哪笔，不能按行序认领。"}
		for row in rows:
			free = (chain for chain in pool if chain.doc.docstatus == 1 and chain not in taken.values()
				and (chain.message in row.messages or row.doc in chain.names) and any(test(row, doc) for doc in chain.versions))
			if id(row) not in taken and (chain := next(free, None)):
				taken[id(row)] = chain
	chain = taken.get(id(me))
	# 换图跨日补拍可能只剩读单指到的原单（#5281）。先按原来的公司、方向和往来方核实，不能把引用当作同一笔的证据。
	paper = doctype in _PAIR and not books.where.get("is_return") and source.get("paper")
	# 收付款也可能是退货抵款，挂凭据前按红字单的往来方、有效状态、金额核实（#5281）。
	refs = source.get("formal_refs") if books.pay or paper or books.money and books.where.get("is_return") else ()
	named = {ref.removeprefix(doctype + ":") for ref in refs or () if ref.startswith(doctype + ":")} - denied
	if paper and request.get("same_as"):
		named = {request["same_as"]}
	shelves = [books, *([_Books("Sales Invoice", {**(request.get("where") or {}), "update_stock": 1}, {}, None, everyone)] if doctype == "Delivery Note" and frappe.has_permission("Sales Invoice", "read") else [])]
	theirs = {name for row_id, other in taken.items() if row_id != id(me) for name in other.names}   # 同一次读出来的另一笔已经认走的，不再拿来和这笔比
	others = [doc for shelf in shelves for doc in shelf.read(**{shelf.party: me.party}) if doc.name != request.get("name")] if not chain or me.number else []
	# 同号是硬约束：旧卡排除过，或人指了另一张空号单，也不能藏掉同号原件（#5281）。
	numbered = books.fill([doc for doc in others if equal(me, doc)]) if me.number else []
	if here := [doc for doc in numbered if doc.docstatus != 2]:
		if len(here) > 1:
			return {**_ask("number", me, here, doctype), "numbered": False,
				"fact": "同号有多张单：" + "、".join(doc.name for doc in here) + "。", "then": "请核实哪一张是原单。"}
		name = here[0].name
		if name in theirs or (named and {name} != named) or (chain and name not in chain.names):
			return {**_ask("number", me, here, doctype), "numbered": False,
				"fact": f"这次写的号已在 {here[0].name}，与指明的原单或同批认领的行不符。", "then": "请核对原件和原单号后再办。"}
	if named:
		found = books.read(name=["in", list(named)], docstatus=1, **{books.party: me.party})
		old = found[0] if len(found) == len(named) == 1 else None
		verified = old and _compare(me, old) not in ("number", "waybill") and (not chain or chain.doc.name == old.name)
		if verified and paper:
			goods = frappe.get_doc(doctype, old.name, check_permission="read")
			# 纸没写价不是矛盾。数量对上的交回原待核，展示账上价格，答了同一张才补开（#5281）。
			verified = goods.status != "Closed" and not _paper_differs(goods, paper)[0]
		elif verified:
			verified = same(me, old)
		if not verified or old.name in theirs:
			if here or chain:
				return _ask("number" if here else "changed", me, here or [chain.doc], doctype)
			return {"kind": "changed", "doctype": doctype, "names": sorted(named), "numbered": False, "other": True,
				"fact": f"没能从提到的原单（{'、'.join(sorted(named))}）中核实唯一一张相符的有效单。",
				"then": "请核对原单和本次明细。已记过点“不入账”，确是另一笔才点“按原样入账”。"}
	if chain and any(same(me, doc) and _compare(me, doc) != "number" for doc in chain.versions):
		return {"names": [chain.doc.name], "own": True, "target": chain.doc.doctype}
	if chain:
		return _ask("number" if any(equal(me, doc) for doc in chain.versions) else "changed", me, [chain.doc], doctype)
	# 付款时顺手记的费用（运费、维修），和同一条消息里买的东西是两回事，不算这条消息“还剩一张没对上”。
	left = [chain.doc for chain in pool if not chain.doc.spent and chain not in taken.values() and (chain.message in me.messages[:1] or me.doc in chain.names) and (chain.doc.docstatus == 1 or not chain.names & denied)]
	for kind, docs in (("changed", [doc for doc in left if doc.docstatus == 1]), ("voided", [doc for doc in left if doc.docstatus == 2 and not redo])):
		if docs:
			return _ask(kind, me, docs, doctype)
	if here:
		doc, = here
		if doc.docstatus != 1 or not alike(me, doc):
			return _ask("number", me, here, doctype)
		return {"names": [doc.name], "own": False}
	if numbered and not redo:
		return _ask("voided", me, numbered, doctype)
	if paper and request.get("same_as") and named:
		return {"names": [old.name], "own": False}
	others = [doc for doc in others if doc.name not in denied and doc.name not in theirs]
	if days is not None or named:
		# 发货编号在不同客户之间会重复。这里只看前面取到的同一客户、可见的发货单，按库存单位比数量。
		marked = set()
		if doctype == "Delivery Note" and source.get("shipment_markers"):
			wanted = {(plain(number), flt(qty, 3)) for number, qty in source["shipment_markers"]}
			names = [doc.name for doc in others if doc.doctype == doctype and doc.docstatus == 1]
			marked = {row.parent for row in frappe.get_all("Delivery Note Item", filters={"parent": ["in", names],
				"bizhub_customer_shipment_no": ["is", "set"]}, fields=["parent", "bizhub_customer_shipment_no", "stock_qty"])
				if (plain(row.bizhub_customer_shipment_no), flt(row.stock_qty, 3)) in wanted} if names else set()
		again = {doc.name for doc in others if {*twins.values()} & {doc.message, *books.hung.get(doc.name, ())}  # 几条消息记成一张的，登记的是打头那条
			or request.get("pages") and doc.message not in me.messages and _compare(me, doc) != "waybill"  # 对账表一张图列几次发货，几张发货单上都挂着它：运单号不同的是各发各的（#5281）
			and {*me.messages} & {*books.hung.get(doc.name, ())}}  # 这一页已经和后来那页合成那张了（#5267）
		beside = {row.get("doc") for row in request["rows"] if row.get("beside")}  # 一起发来的另一处写的钱，不看日期
		# 从流水记的那笔写的是流水号，回单印的是回单号，两套号本来不同：同一天、还没有回单的，停下来看原图定（所有者 12-07，#5134）。
		# 先发模糊收据、另一天才拍清原件日期，原款可能记在首发日。写账、原件和消息三处相近款合在一起问（#5281）。
		dates = {me.day}
		if books.pay:
			dates.update(day for day in (source.get("payment_date"), source.get("message_date")) if day)
		near = books.fill([doc for doc in others if doc.docstatus != 2 and (doc.name in marked or me.waybills & doc.waybills or (said := _compare(me, doc)) == "same" or said != "number" and doc.name in again
			or (not said or books.pay and me.messages and not doc.message and me.day == doc.day) and (doc.name in again or doc.name in beside or days is not None and any(abs(date_diff(day, doc.day)) <= days for day in dates)))])
		twin = sorted((doc for doc in near if doc.name in marked or doc.name in again or alike(me, doc) or doctype == "Delivery Note" and me.waybills & doc.waybills), key=lambda doc: (doc.name not in again, doc.name not in beside))
		if named:
			options = [old, *(doc for doc in twin if doc.name != old.name)]
			return {**_ask("alike", me, options, doctype), "fact": f"请核对是否就是账上这次记过的（{'、'.join(doc.name for doc in options)}）。"}
		if doctype == "Delivery Note" and twin and (marked or any(not alike(me, doc) for doc in twin)):
			return {**_ask("alike", me, twin, doctype), "fact": "请核对发货单：" + "；".join(
				f"{doc.name}（{'发货编号和数量相同' if doc.name in marked else '运单相同' if me.waybills & doc.waybills else '日期相近'}，{'明细相同' if alike(me, doc) else '明细不同'}）" for doc in twin)}
		if twin:
			return _ask("paper" if twin[0].name in again else "beside" if twin[0].name in beside else "alike", me, twin, doctype)
	# 键只管不重样，认是不是同一笔不看它。页面上录的没有消息，同一次请求再交一遍键不变，写账口认得出是同一次。
	key = fresh = str(request.get("source_key") or "")
	bill, serial = {"Delivery Note": "Sales Invoice", "Purchase Receipt": "Purchase Invoice"}.get(doctype), 1  # 货单和一起开的应收应付同一个键
	used = {row.rpartition(":")[0] if books.pay else row for name in filter(None, (doctype, bill)) for row in frappe.get_all(
		name, filters={"bizhub_source_key": ["like", f"{key}%"]}, pluck="bizhub_source_key")} if key and me.messages else ()
	while fresh in used:
		serial += 1
		fresh = f"{key}%3Aslot%3A{serial}" if books.pay else f"{key}~{serial - 1}"
	return {"names": [], "key": fresh, "siblings": sorted({name for chain in taken.values() for name in chain.names})}


def resolved_answers(answers):
	"""同一问的答复从新到旧。只排除答过的那些候选，新答复优先。"""
	same, denied = {}, set()
	for answer in answers:
		if (name := answer.get("same_as")) and not same and name not in denied:
			same = answer
		for key in ("candidate_ids", "distinct_from", "recorded", "voided", "orders", "billed"):
			denied.update(str(name) for name in answer.get(key) or () if name != same.get("same_as"))
	return same, denied


def _catalog_rows(*, rule=None, rows=(), documents=(), numbers=(), photos=None, day=None, carry=None,
		decimal=None, refs=(), answers=(), identity="", sources=(), proof=None, correction=False):
	"""站外只交可见单据和证据。已核实的同源重送直接认回，跨来源要有原图读者的引用或经办人选单。"""
	answer, denied = resolved_answers(answers)
	chosen = answer.get("same_as")
	selected = {chosen} if chosen else set(refs) - denied
	if proof and all(left == right for left, right in proof[1]):
		doc = proof[0]
		yield VERIFIED_SOURCE_ROW, [doc], [doc], lambda row: ("same_source", VERIFIED_SOURCE_ROW, row, f"原报这行与人工核过的 {row.document_id} 一致。")

	def ask(basis, matches, reason, evidence=(), *, choose=True):
		return ("amend", basis, matches[0] if len(matches) == 1 else None, reason, "", tuple(matches),
			tuple(evidence), identity if choose else "", tuple(sorted(selected)) if choose else ())

	# 正式更正的原单由写入方核差额，其他来源的单仍要比。普通改栏和“另记”不能跳过同源核对。
	live = tuple(doc for status, doc in sources if status == 1)
	if live and not correction:
		yield "erpnext_formal_source", live, [live], lambda rows: ("recorded", "erpnext_formal_source", rows[0], "同来源已有正式单据，须核对内容。", "", rows)
	voided = [doc for status, doc in sources if status != 1 and doc.document_type not in ("Stock Entry", "Delivery Note")]
	if voided and not correction:
		yield "cancelled_source", voided, [], lambda _: ask("cancelled_source", voided, "同来源单据未提交或已撤销，请核对原单。", choose=False)

	def values(row, fields):
		return tuple(n for field in fields if (n := decimal(row.get(field))) is not None and n > 0)

	def quantity(row):
		return next(iter(values(row, (rule.quantity_field,))), None) if rule.quantity_field else None

	def fact(value):
		if value is None or str(value).strip() in ("", "unknown"):
			return None
		number = decimal(value)
		return number if number is not None else str(value).strip()

	def lines(items, fields):
		result = {}
		for row in items:
			key = rule.line_key(row)
			if key is None:
				continue
			measures = values(row, fields) if fields else (Decimal(1),)
			if not key or key in result or not measures:
				return {}
			result[key] = measures, quantity(row)
		return result

	def attach(doc, basis):
		# 余料必须记在外发单自己身上，不能因实发行已齐就丢掉结转。
		if rule and carry and carry > 0 and doc.document_type in rule.processor_outbound_types and doc.rows:
			recorded = sum(next(iter(values(row, rule.formal_measures())), 0) for row in doc.rows)
			shipped = sum(next(iter(values(row, rule.line_measure_fields)), 0) for row in rows if rule.line_key(row) is not None)
			if recorded - shipped + rule.processor_input_tolerance < carry:
				return ("amend", "carryover_unrecorded", doc,
					f"来源写明带入上批余料 {carry:f} 克，原单 {doc.document_id} 只记了 {recorded:f} 克，请核对并补入余料行。",
					"carryover_residual_weight_g")
		if basis == "same_source":
			return "same_source", basis, doc, f"本来源已记在 {doc.document_id}（{doc.label}），不重复写入。"
		return "supplement", basis, doc, f"凭据已核对，补到原单 {doc.document_id}（{doc.label}）。"

	def own(doc):
		return doc.relation_type == rule.relation_type and doc.document_type in rule.document_types

	same = [doc for doc in documents if doc.same_source and rule and own(doc)]
	if same and not correction:
		key = rule.same_source_line_key or rule.line_key
		def covered_by(doc):
			if not key or not doc.rows and rule.line_matching:
				return True
			free = list(doc.rows)
			stock = [row for row in rows if rule.line_key(row) is not None]
			for row in stock:
				identity, qty = key(row), quantity(row)
				for index, old in enumerate(free):
					if not identity or key(old) != identity:
						continue
					# 逐件按已经确认的实物认。批量行还须核数量；一行用过即划掉。
					if rule.line_matching or ((qty is None or quantity(old) in (None, qty)) and any(
						abs(a-b) <= rule.measure_tolerance for a in values(row, rule.line_measure_fields)
						for b in values(old, rule.formal_measures()))):
						free.pop(index)
						break
				else:
					return False
			return bool(stock)

		yield "same_source", same, [doc for doc in same if covered_by(doc)], lambda doc: (
			attach(doc, "same_source") if doc else ask("same_source_conflict", same, "同来源已有单据，无法逐行核实唯一原单，请核对。", choose=False))

	# 人工改答优先于旧图上的引用。候选只在这一次的原件和业务行内有效。
	others = [doc for doc in documents if not doc.same_source]
	pictures, latest = defaultdict(set), {}
	for doc in others:
		for source in doc.source_message_ids:
			for token in (photos or {}).get(source, ()):
				pictures[token].add(doc.reference)
		# 同一器具回库后可再发，不能拿上一轮的出库拦这一次。跨方向取每一件最近的收发。
		if rule and rule.line_key and doc.relation_type == rule.relation_type and doc.business_date:
			for row in doc.rows:
				key = rule.line_key(row)
				if key and (key not in latest or doc.business_date > latest[key]):
					latest[key] = doc.business_date
	unique = {next(iter(names)) for names in pictures.values() if len(names) == 1}
	observed = lines(rows, rule.line_measure_fields) if rule and rule.line_key else {}
	options, reasons, picked = [], [], []
	for doc in others:
		if doc.reference in denied:
			continue
		named = selected.intersection(doc.references or (doc.reference,))
		why = []
		if named:
			why.append("已指明原单")
		if not rule:
			why.append("同一天同一块的同一道工序")
		if doc.identifiers.intersection(numbers):
			why.append("凭证号相同")
		if doc.reference in unique:
			why.append("原图相同")
		if rule and rows and rule.line_key:
			formal = lines(doc.rows, rule.formal_measures())
			covered = bool(observed and observed.keys() <= formal.keys())
			exact = covered and all((qty is None or formal[k][1] in (None, qty)) and
				any(abs(a - b) <= rule.measure_tolerance for a in weights for b in formal[k][0])
				for k, (weights, qty) in observed.items())
			gap = abs((doc.business_date - day).days) if day and doc.business_date else None
			near = covered and gap is not None and gap <= rule.near_days and observed.keys() == formal.keys() and abs(
				sum(v[0][0] for v in observed.values()) - sum(v[0][0] for v in formal.values())) <= rule.near_total_tolerance
			if not why and not (own(doc) and rule.line_matching and gap is not None and gap <= rule.window_days
					and (exact or near) and all(latest.get(k) == doc.business_date for k in observed)):
				continue
			why.append("逐行数量相符" if exact else "合计接近，明细不同" if near else "明细或数量对不上")
			if not own(doc):
				why.append("单据方向不同")
			if covered and rule.fact_fields:
				old = {rule.line_key(row): row for row in doc.rows}
				for index, row in enumerate(rows, 1):
					if (key := rule.line_key(row)) not in observed:
						continue
					for field in rule.fact_fields:
						before, after = fact(old[key].get(field)), fact(row.get(field))
						if before is not None and after is not None and before != after:
							why.append(f"第{index}行原单是{before}，这次是{after}")
							exact = False
			if named and (chosen or own(doc) and exact):
				picked.append(doc)
		elif named:
			picked.append(doc)
		if why:
			options.append(doc)
			reasons.append("，".join(why))
	basis = "confirmed" if chosen else "formal_reference"
	yield basis, options or selected, [doc for doc in picked if selected <= set(doc.references or (doc.reference,))], lambda doc: (
		attach(doc, basis) if doc else ask("identity_conflict", options, "请核对是补充凭据还是另一笔。" if options else
			"指定的原单已不在有效候选中，请重新核对：" + "、".join(sorted(selected)), reasons))


def _stock_lines(request: dict) -> dict:
	"""库存：这条消息名下别的口记的有效单（人补的、从旧库搬来的），和这次要记的逐行比：一模一样、一行不多一行不少才算记过，其余停下来，看原文的人定。
	为什么：那种单的来源键按键认不出，消息重读就再记一遍；合计一样就算记过，又会把真的那笔悄悄漏掉（#5224）。
	``rows``：{要记的那张: [行]}，一张抵一张。``ours``：自己写的来源键怎么开头。
	``booked``：程序自己记的那几张（作废的也给）也一起比，自己记一部分、人补另一部分，合起来一行不差也是记过；有效的不一样只能去改那张，不给“照记”：重读出旧数会把人更正过的改回去。
	``returns``：这几种单这次记的是退货，只和退货单比。
	回 recorded（``docs`` 哪张记在哪张单上，不在里面的是新的）、new、ask。"""
	booked, denied = request.get("booked") or (), request.get("distinct_from") or ()

	def said(row):   # 晶片没有批次，是哪块写在行键“#”后面，毛坯批次“@”后面是哪次收的、手工补的没有；库存单的仓写在来去两栏，发货单写在“仓库”
		piece = str(row.get("batch_no") or "").partition("@")[0] or str(row.get("bizhub_line_key") or "").partition("#")[2].partition("~")[0]
		return (row.get("item_code") or "", f"{flt(row.get('qty')) * (flt(row.get('conversion_factor')) or 1):.9g}", *(str(value or "") for value in (
			row.get("party"), piece, *map(row.get, ("warehouse", "s_warehouse", "t_warehouse")))))

	def take(there, want):
		return [there.pop([one[0] for one in there].index(line))[1] for line in want]

	def read(doctype):   # 只给本人看得到的单（#5259）
		filters = {"company": request["company"], "docstatus": ["in", [1, 2] if booked else [1]], "is_return": int(doctype in request.get("returns", ())), "bizhub_source_message": str(request["message"])}
		return frappe.get_list(doctype, filters=filters, fields=["name", "docstatus", "bizhub_source_key"], order_by="creation asc", limit_page_length=0)

	docs = [frappe.get_doc(doctype, row.name) for doctype in request["doctypes"] for row in read(doctype)
		if row.name in booked and (row.docstatus == 1 or row.name not in denied) or row.docstatus == 1 and not str(row.bizhub_source_key or "").startswith(tuple(request["ours"])) and row.name not in denied]
	left = [[(said({**row.as_dict(), "party": doc.get("customer") or doc.get("supplier")}), row) for row in doc.items] for doc in docs if doc.docstatus != 2]
	every, lines, wanted = sum(left, []), {}, {key: [said(row) for row in rows] for key, rows in request["rows"].items()}
	for key, want in wanted.items():
		if (same := next((there for there in left if sorted(one[0] for one in there) == sorted(want)), None)):
			left.remove(same)
			lines[key] = take(same, want)
	rest, new = sum(left, []), [line for key, want in wanted.items() if key not in lines for line in want]
	if new and sorted(one[0] for one in rest) == sorted(new):
		lines, new = {**lines, **{key: take(rest, want) for key, want in wanted.items() if key not in lines}}, []
	voided = [doc.name for doc in docs if doc.docstatus == 2]
	fixed = {doc.name for doc in docs} & {*booked} - {*voided}
	if not new or not (rest or voided or fixed):
		return {"docs": {key: there[0].parent for key, there in lines.items()}}
	on_book = [one[0] for one in rest]
	missing = [line for line in new if line not in on_book or on_book.remove(line)]
	rest = rest + [(said({**row.as_dict(), "party": doc.get("customer") or doc.get("supplier")}), row) for doc in docs if doc.docstatus == 2 for row in doc.items] or every
	names = [*dict.fromkeys(row.parent for _said, row in rest)]
	there, now = ("；".join(" ".join(filter(None, (frappe.db.get_value("Item", item, "item_name") or item, *(batch_label(one, item) for one in more)))) for item, *more in rows) for rows in ([one[0] for one in rest], missing or new))
	marked = "、".join(name + "（已作废）" * (name in voided) for name in names)
	other = "点“按原样入账”改不了已经记的" if fixed else f"说的是另外的事{'，或作废了要重新记' if voided else ''}，点“按原样入账”"
	return {"kind": "alike", "doctype": rest[0][1].parenttype, "names": names, "other": False, "numbered": True, "voided": bool(voided),
		"fact": f"这条消息已经记过 {marked}：{there}。这次{'读出来、账上没有的是' if missing else '只读出'}：{now}。", "then": f"看原文和那几张单：都记全了，点“不入账”；{'记错了先到那张单上改，' if fixed else ''}缺哪行先补哪行，再点“不入账”；{other}。",
		"answers": {"已经记过或不用记：不入账": {"disposition": "ignore_source"}, **({} if fixed else {f"是另外的，不是已记的 {marked}：照记": {"occurrence_decision": "distinct"}})}}


def _fee_lines(request: dict) -> dict:
	"""外协加工费按收回来的片数自己算、当时就记了应付（#4914），后到的对账单又把它列一遍：消息和日期都对不上，照开就记两遍（拿真账试，两份多开 39 张，#5224）。
	``rows``：这家的几行 ``{item_code, qty, uom, rate, amount, po_detail（委外订单上的哪一行，没认出来的空着）, said（给人看的那句）}``。
	认出是哪张委外单的：同价、片数等于账上其中几趟加起来的就是记过，``booked`` 回 {第几行: 哪张应付}；账上有却凑不上的，停下来问。
	没认出委外单的（``loose``）：同样的片数每个月都有，程序认不定，逐行列出账上像的那张，看原文的人定，一条消息只问一次。"""
	bill, denied, booked, asked = "Purchase Invoice", {*(request.get("distinct_from") or ())}, {}, []
	where = {"docstatus": 1, "is_return": 0, "company": request["company"], "supplier": request["supplier"]}
	for index, row in enumerate(request["rows"]) if not request.get("loose") else ():
		mine = {"items.po_detail": row["po_detail"]} if row.get("po_detail") else {}
		if not mine or not settings_for("procurement").get("billOnReceipt", True):
			mine["bizhub_source_key"] = ["like", f"{AUTO_BILL}:%"]
		bills = [name for name in frappe.get_all(bill, {**where, **mine}, pluck="name") if name not in denied]
		there = frappe.get_all(f"{bill} Item", {"parent": ["in", bills], "item_code": row["item_code"]}, ["parent", "qty", "rate"]) if bills else []
		sums, qty = {0.0}, flt(row["qty"], 9)
		for item in there:
			sums |= {flt(some + item.qty, 9) for some in sums if flt(item.rate, 6) == flt(row["rate"], 6)}
		if there and qty in sums:
			booked[index] = max(there, key=lambda item: flt(item.qty, 9) == qty).parent
		elif there:
			asked.append(({item.parent for item in there}, f"{row['said']} {qty:g} {row['uom']}：这批货收回来时已经记过 {sum(item.qty for item in there):g} {row['uom']}，片数或单价对不上"))
	books = defaultdict(list)
	for index, row in enumerate(request["rows"]) if request.get("loose") else ():
		if (item := row["item_code"]) not in books:
			books[item] = frappe.get_all(bill, {**where, "items.item_code": item}, ["name", "posting_date", "items.qty as qty", "items.uom as uom", "items.amount as amount"], order_by="posting_date desc")
		if like := min((one for one in books[item] if one.uom == row["uom"] and flt(one.qty) == flt(row["qty"])), key=lambda one: cents(one.amount) != cents(row["amount"]), default=None):
			books[item].remove(like)
		asked.append(({like.name} if like else {request["supplier"]}, f"{index + 1}. {row['said']} {flt(row['qty']):g} {row['uom']} {flt(row['amount']):,.2f} 元，"
			+ (f"像 {like.name}（{like.posting_date}，{like.amount:,.2f} 元）" if like else "账上没有同样数的")))
	names = {name for some, _said in asked for name in some}
	if not names - denied:
		return {"booked": booked}
	return {"kind": "alike", "doctype": bill, "names": sorted(names - {request["supplier"]}), "orders": sorted(names & {request["supplier"]}), "other": True, "numbered": False,
		"fact": ("加工费没写是哪张委外单，先没记。和账上这家已有的应付逐行比：" if request.get("loose") else "这几行加工费和账上已经记的对不上，先没记：") + "\n" + "\n".join(said for _some, said in asked) + "\n",
		"then": "看原文和这几张单：是对账单、是已经记过的那几趟，点“不入账”；只漏了几行，说清是哪几行，只补那几行；有委外单的，说清是哪张；都没记过，点“按原样入账”。"}


def _by_someone_else(doctype, name) -> dict | None:
	"""角色勾了“只看自己建的”，别人记的他打不开，两位仓管各录一遍就记重（#5279）。只拿他自己存下的这张草稿去比，比什么都从草稿上读，
	不收问的人填的数，免得一样一样试出别人单上写了什么；回的也只有谁记的、哪天，没有单号、货、钱，也不说差在哪。"""
	if doctype not in ("Delivery Note", "Purchase Receipt", "Sales Order", "Purchase Order") or not isinstance(name, str) or "read" not in get_role_permissions(doctype).get("if_owner", {}):
		return None
	if not frappe.db.exists(doctype, {"name": name, "owner": frappe.session.user, "docstatus": 0}):   # 不是他的草稿、没有这张，回的一样
		return None
	draft = frappe.get_doc(doctype, name)
	party, day, number = BOOKS[doctype]
	twin = same_one({"doctype": doctype, "name": name, "days": 3, "redo": True, "where": {"company": draft.company, **({"is_return": 0} if draft.meta.has_field("is_return") else {})},
		"rows": [{"party": draft.get(party), "day": draft.get(day), "number": _written(number, draft.get(number)) if number else None,
			"waybill": draft.get(WAYBILL_FIELDS.get(doctype) or ""), "goods": [row.as_dict() for row in draft.items]}]}, everyone=True)
	if not twin["names"]:
		return None
	doc = frappe.get_doc(twin.get("doctype") or doctype, twin["names"][0])  # 本人看得到的前面已经说过，走到这里的都是别人的
	if not has_user_permission(doc):
		return None
	who, when = frappe.db.get_value("User", doc.owner, "full_name") or doc.owner, doc.get(BOOKS[doc.doctype][1])
	return {"status": "ask", "names": [], "fact": f"账上已经有像是同一张的，{who} {when} 记的，问一下记的人。"}


def _scope(request, result):
	"""只取可能碰到这笔的行和版本。锁内比较集合，不分配、不换号。"""
	from bizhub_erp.money_common import _digest
	from frappe.utils.verified_command import get_signed_params

	anchors, versions = set(), set()
	where = request.get("where") or {}
	kind = request.get("doctype")
	if "supplier" in request:
		anchors.add(("Supplier", request["supplier"]))
		items = {row["item_code"] for row in request["rows"]}
		for row in frappe.get_list("Purchase Invoice", filters={"company": request["company"], "supplier": request["supplier"],
				"is_return": 0, "docstatus": 1, "items.item_code": ["in", list(items)]}, fields=["name", "modified"], limit_page_length=0):
			versions.add(("Purchase Invoice", row.name, str(row.modified)))
	elif "doctypes" in request:
		links = _messages(bizhub_source_key=MESSAGE + str(request["message"]))
		anchors.update(("Communication", name) for name in links)
		if not links:
			anchors.update(("Item", row["item_code"]) for rows in request["rows"].values() for row in rows if row.get("item_code"))
		for dt in request["doctypes"]:
			for row in frappe.get_list(dt, filters={"company": request["company"], "bizhub_source_message": str(request["message"]),
					"is_return": int(dt in request.get("returns", ()))}, fields=["name", "modified", "docstatus"], limit_page_length=0):
				versions.add((dt, row.name, str(row.modified), row.docstatus))
	else:
		row = request["rows"][int(request.get("index") or 0)]
		party, days = row["party"], request.get("days")
		anchors.add((where.get("party_type") or BOOKS[kind][0].title(), party))
		messages = {str(m) for r in request["rows"] for m in r.get("messages") or ()}
		own = _messages(bizhub_source_key=["in", [MESSAGE + m for m in messages]]) if messages else {}
		sources = {**own, **_resent(list(own))}
		anchors.update(("Communication", name) for name in sources)
		related = {*messages, *sources.values()}
		dates = [row[k] for k in ("day", "payment_date", "message_date") if row.get(k)]
		types = [kind]
		if kind == "Delivery Note" and frappe.has_permission("Sales Invoice", "read"):
			types.append("Sales Invoice")
		if kind == "Purchase Receipt" and request.get("include_bills"):
			types.append("Purchase Invoice")
		for dt in types:
			money = MONEY.get(dt) if dt == kind and all("amount" in line for r in request["rows"] for line in r.get("goods") or [r]) else None
			book = _Books(dt, {**where, **({"update_stock": 1} if dt != kind == "Delivery Note" else {})}, sources, money)
			me = SimpleNamespace(**_numbers(row.get("number"), row.get("waybill"), not book.waybill or row.get("messages")), order=plain(row.get("order")))
			what = sum(cents(line["amount"]) for line in row.get("goods") or [row]) if money else _goods(row.get("goods") or [], book.digits)
			rows = book.read(**{book.party: party})
			if book.noted and related:
				rows += book.read(bizhub_source_message=["in", list(related)])
			linked = {r["doc"] for r in request["rows"] if r.get("doc")} | set(book.hung) | set(result.get("names") or ())
			if missing := linked - {d.name for d in rows}:
				rows += book.read(name=["in", list(missing)])
			relevant = {d.name for d in rows if d.message in related or d.name in linked or me.number and me.number == d.number
				or me.waybills & d.waybills or _compare(me, d) == "same"}
			if markers := row.get("shipment_markers") if rows and dt == "Delivery Note" else None:
				pairs = {(plain(n), flt(q, 3)) for n, q in markers}
				relevant.update(line.parent for line in frappe.get_all("Delivery Note Item", {"parent": ["in", [d.name for d in rows]]},
					["parent", "bizhub_customer_shipment_no", "stock_qty"]) if (plain(line.bizhub_customer_shipment_no), flt(line.stock_qty, 3)) in pairs)
			near = {d.name: d for d in rows if days is not None and d.docstatus != 2 and d.name not in relevant
				and any(abs(date_diff(day, d.day)) <= days for day in dates) and not (row.get("against") and d.against and row["against"] != d.against)
				and (not _compare(me, d) or book.pay and not d.message and d.day == row.get("day"))}
			relevant.update(d.name for d in book.fill(list(near.values())) if d.what == what)
			versions.update((dt, d.name, d.modified, d.docstatus) for d in rows if d.name in relevant)
	# 本批才会建的主档还没有可锁的行，改锁所属公司。建好后锚点不同，旧预览即失效。
	missing = {(dt, name) for dt, name in anchors if dt in ("Customer", "Supplier", "Item") and not frappe.db.exists(dt, name)}
	if missing:
		anchors = (anchors - missing) | {("Company", where.get("company") or request.get("company"))}
	# 签名只绑定当前人、原始入参、答复和碰撞集合，不授予读写权。
	facts = {k: v for k, v in result.items() if k != "scope"}
	return {"anchors": sorted(anchors), "seal": get_signed_params(_digest([frappe.session.user, request, json.loads(json.dumps(facts, default=str)), sorted(versions), sorted(anchors)]))}


CHANGED = "原单或同笔候选已变化，请重新预览"


def lock_rows(locks, *, page=False):
	# 页面已结束登录快照并锁住 Comment，不能再回滚把确认锁放开。
	tables = [(frappe.qb.DocType(dt), name) for dt, name in locks]
	if not page:
		if frappe.db.transaction_writes:
			frappe.throw("外层写入已开始，无法核对原单，请重新预览")
		frappe.db.rollback()
	for table, name in tables:
		try:
			if not frappe.qb.from_(table).select(table.name).where(table.name == name).for_update(nowait=True).run():
				frappe.throw(CHANGED)
		except Exception as exc:
			if exc.args[:1] == (3572,):
				raise frappe.QueryTimeoutError from exc
			raise


def recheck(request, *, page=False):
	"""先验完整批次，再写第一张。已在本事务验过的现结带回同一凭据，后步不再用前步的新收款验旧快照。"""
	from bizhub_erp.money_common import _company, payment_query

	actions = request.get("actions") or ()
	checks = list(request.get("document_choices") or ())
	payments = []
	for action in actions:
		if action.get("op") != "receive_payment":
			continue
		body = action["payload"]
		if not (seen := body.get("payment_choice")) or isinstance(body.get("_checked_payment"), tuple):
			continue
		company = next((pair["request"]["where"]["company"] for pair in checks if pair["result"] == seen), None)
		query = payment_query(body, "Customer", company or _company(), body["source_key"])
		check = {"request": query, "result": seen}
		if check not in checks:
			checks.append(check)
		payments.append((body, query, seen))
	if not checks:
		return
	if not request.get("preview"):
		steps = [(a["doctype"], a["name"]) for a in actions if a.get("expected_modified") and a.get("name")]
		for check in checks:
			q, seen = check["request"], check["result"]
			if seen["status"] == "recorded" and q.get("doctype") in BOOKS:
				target = seen.get("target") or q["doctype"]
				if target not in BOOKS:
					frappe.throw("请核对原单类型")
				steps.extend((target, name) for name in seen.get("names", ()))
		anchors = sorted({tuple(pair) for check in checks for pair in check["result"]["scope"]["anchors"]})
		if not anchors or any(dt not in ("Customer", "Supplier", "Item", "Communication", "Company") or not name for dt, name in anchors):
			frappe.throw("没有可锁定的原单、往来方或物品，请核对")
		lock_rows([*steps, *anchors], page=page)
	for check in checks:
		if not valid_choice(check["request"], check["result"]):
			frappe.throw(CHANGED)
	for body, query, seen in payments:
		body["_checked_payment"] = (query, seen)  # JSON 入参只能有列表，不能提供这个元组。


def _permitted(request):
	for doctype in (["Purchase Invoice"] if "supplier" in request else request.get("doctypes") or [request.get("doctype")]):
		if doctype not in (*BOOKS, "Stock Entry"):
			frappe.throw("这种单不在这里认")
		frappe.has_permission(doctype, "read", throw=True)


def valid_choice(query, seen):
	from hmac import compare_digest
	_permitted(query)
	scope = _scope(query, seen)
	return list(map(list, scope["anchors"])) == list(map(list, seen["scope"]["anchors"])) and compare_digest(scope["seal"], seen["scope"]["seal"])


def look(payload=None) -> dict:
	"""读单记货单、录入页先来问一声。只读，只看得到本人看得到的单；录入页核对草稿时多比一遍别人记的，见 ``_by_someone_else``。"""
	request = json.loads(payload) if isinstance(payload, str) else payload
	if "check" in request:
		return {"valid": bool(request["check"]) and all(valid_choice(c["request"], c["result"]) for c in request["check"])}
	_permitted(request)
	seen = same_one(request)
	if request.get("name") and seen["status"] == "new":
		return _by_someone_else(request["doctype"], request["name"]) or seen
	if request.get("rows") and not request.get("name"):
		seen["scope"] = _scope(request, seen)
	return seen

if __package__ == "bizhub_erp":
	look = frappe.whitelist(methods=["GET", "POST"])(look)
