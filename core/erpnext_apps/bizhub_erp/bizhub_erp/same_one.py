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
from collections import defaultdict
from types import SimpleNamespace
from unicodedata import normalize

import frappe
from frappe.utils import date_diff, flt

from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import cents
from bizhub_erp.stock_batch_rules import batch_label

# 往来方栏、日期栏、原件自己的号
BOOKS = {
	"Payment Entry": ("party", "posting_date", "reference_no"),
	"Delivery Note": ("customer", "posting_date", "instructions"),
	"Purchase Receipt": ("supplier", "posting_date", "supplier_delivery_note"),
	"Subcontracting Receipt": ("supplier", "posting_date", "supplier_delivery_note"),
	"Sales Order": ("customer", "transaction_date", "po_no"),
	"Purchase Order": ("supplier", "transaction_date", None),
	"Sales Invoice": ("customer", "posting_date", None),
}
# 给了金额就只看钱：折让只看一共少收多少，不看货品，早先的折让单上写着货；货还没到先减应收的退货也记在销售单上，那种照货比
MONEY = {"Payment Entry": "base_paid_amount", "Sales Invoice": "grand_total"}
MESSAGE = "opening:wechat_messages:"  # 群消息在往来记录上的来源键


def plain(number) -> str:
	"""原件的号去掉标点、空格、全半角、大小写再比：同一张纸再拍一次，多半只差在写法。票面上的往来方名称也这么比。"""
	return "".join(filter(str.isalnum, normalize("NFKC", str(number or "")))).casefold()


def _goods(rows) -> list:
	"""货单按货品比合格数和拒收数。合格的和拒收的，有人写一行，有人分两行写，是一回事。"""
	total = {}
	for row in rows:
		line = total.setdefault(row.get("item_code") or row.get("item_name"), [0, 0])
		line[0], line[1] = flt(line[0] + abs(flt(row.get("qty"))), 6), flt(line[1] + abs(flt(row.get("rejected_qty"))), 6)
	return sorted([item, *line] for item, line in total.items())


class _Books:
	"""账上的单，读成同一个样子再比。"""

	def __init__(self, doctype, where, sources, money):
		self.doctype, self.where, self.pay = doctype, where, doctype == "Payment Entry"
		self.money, self.rejects = money, doctype in ("Purchase Receipt", "Subcontracting Receipt")
		self.party, self.day, self.number = BOOKS[doctype]
		self.noted = frappe.get_meta(doctype).has_field("bizhub_source_message")
		# 订单、折让、外协送回和早先的单上没登记消息：看它挂在哪条消息上。
		links = frappe.get_all("Communication Link", filters={"parenttype": "Communication", "link_doctype": doctype, "parent": ["in", list(sources)]}, fields=["parent", "link_name"]) if sources else []
		self.hung = defaultdict(list)
		for row in sorted(links, key=lambda row: list(sources).index(row.parent)):
			self.hung[row.link_name].append(sources[row.parent])

	def read(self, lock=False, **filters) -> list:
		"""``lock``：同一条消息同时在记的那笔刚提交，普通读看不见，要加锁读（C210a）；只许用在带索引的栏上，不然锁住整张表。"""
		fields = ["name", "docstatus", "amended_from", self.party, self.day, *([self.number] if self.number else []),
			*(["bizhub_source_message"] if self.noted else []), *([self.money] if self.money else [])]
		options = {"filters": {**self.where, **filters}, "order_by": "creation asc, name asc"}
		rows = (frappe.db.get_values(self.doctype, fieldname=fields, as_dict=True, for_update=True, **options) if lock
			else frappe.get_list(self.doctype, fields=fields, limit_page_length=0, **options))
		return [SimpleNamespace(name=row.name, docstatus=row.docstatus, amended_from=row.amended_from, party=row[self.party], day=str(row[self.day])[:10],
			message=str(row.get("bizhub_source_message") or next(iter(self.hung.get(row.name, ())), "")),
			number=plain(str(row.instructions or "").partition("凭证 ")[2] if self.number == "instructions" else row.get(self.number)),
			what=abs(cents(row[self.money])) if self.money else None) for row in rows]

	def fill(self, docs) -> list:
		"""货单的明细一次取齐。"""
		names = [doc.name for doc in docs if doc.what is None]
		items = frappe.get_all(f"{self.doctype} Item", filters={"parent": ["in", names]}, fields=["parent", "item_code", "item_name", "qty",
			*(["rejected_qty"] if self.rejects else [])]) if names else []
		for doc in docs:
			if doc.what is None:
				doc.what = _goods([row for row in items if row.parent == doc.name])
		return docs

	def chains(self, docs) -> list:
		"""取消后修订的还是原来那一笔：顺着账本自带的修订链，一条链算一张。"""
		known, found = {doc.name: doc for doc in docs}, {}
		for doc in self.fill(docs):
			root = doc
			while root.amended_from in known:
				root = known[root.amended_from]
			found.setdefault(root.name, []).append(doc)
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
		me.day != doc.day and f"日期那张是 {doc.day}，这次是 {me.day}"))) or "那张还没提交"
	mend, other = "那张记错了就到那张单上改", f"是另外一{unit}，点“按原样入账”。"
	fact, then = {
		"changed": (f"这条消息已经记过 {names}，这次读出来的不一样（{differs}）。", f"就是那一{unit}，点“不入账”，{mend}；{other}"),
		"voided": (f"这一{unit}记过 {names}，后来作废了。", f"要重新记，点“按原样入账”；这{unit}不做了，点“不入账”。"),
		"number": (f"同一个号已经记在 {names}，这次的不一样（{differs}）。", f"就是那一{unit}，点“不入账”，{mend}；不是同一{unit}，把号改对再入账。"),
		"paper": (f"同一份原件已经记过 {names}，像是同一{unit}。", f"就是同一{unit}，点“不入账”；{other}"),
		"beside": (f"一起发来的另一处也写着收了这么多，已经记成 {names}，这两处说的是不是同一笔？", f"是同一笔，点“不入账”；{other}"),
		"alike": (f"账上已经记过同一家、{'同金额' if money else '同样的货'}、日期相近的一{unit}（{names}），像是同一{unit}。", f"就是同一{unit}，点“不入账”；{other}"),
	}[kind]
	return {"status": "ask", "kind": kind, "doctype": doctype, "names": [row.name for row in docs], "fact": fact, "then": then, "other": kind != "number",
		"numbered": kind in ("number", "changed", "voided") and bool(me.number) and all(row.number for row in docs)}


def same_one(request: dict, *, lock=False) -> dict:
	"""``rows`` 是同一次读出来的几笔（``index`` 是要记的这笔）：``{party, amount 或 goods, day（这笔要记在哪天）, number, messages:[主消息, 引用的…], doc: 早先记成的那张}``，
	``days``：别的消息记的，日期差几天以内算像（不给就不查）；``distinct_from``：有人答过不是它们；``redo``：有人叫它重记，作废过的不再问；
	``source_key``：同一个号（或同一次请求）固定的键；``where``：收还是付、是不是退货；``name``：正在看的这张草稿，不和自己比。
	回 ``status``：recorded（``names`` 是哪张，``own`` 是不是这条消息自己记的）、new（``key`` 是能用的来源键）、
	ask（``fact`` 说给人听，``then`` 怎么点，``other`` 能不能答“是另一笔”，``numbered`` 两边都写着号）。"""
	doctype, days, redo, denied = request["doctype"], request.get("days"), request.get("redo"), set(request.get("distinct_from") or ())
	numbers = {str(number) for row in request["rows"] for number in row.get("messages") or ()}
	own = _messages(bizhub_source_key=["in", [MESSAGE + number for number in numbers]]) if numbers else {}
	twins = _resent(list(own))
	money = MONEY.get(doctype) if all("amount" in line for row in request["rows"] for line in row.get("goods") or [row]) else None
	books = _Books(doctype, request.get("where") or {}, {**own, **twins}, money)
	rows = [SimpleNamespace(party=row.get("party"), day=str(row.get("day") or "")[:10], number=plain(row.get("number")), doc=row.get("doc"),
		messages=[str(value) for value in row.get("messages") or []],
		what=sum(cents(line.get("amount")) for line in row.get("goods") or [row]) if money else _goods(row.get("goods") or [])) for row in request["rows"]]
	me = rows[int(request.get("index") or 0)]
	docs = books.read(lock, docstatus=["!=", 0], bizhub_source_message=["in", list(numbers)]) if numbers and books.noted else []
	more = {name for name, hung in books.hung.items() if numbers & {*hung}} | {row.doc for row in rows if row.doc}
	docs += books.read(docstatus=["!=", 0], name=["in", list(more - {doc.name for doc in docs})]) if more else []
	pool, taken = books.chains(docs), {}

	def same(row, doc):
		return doc.what == row.what and doc.party == row.party

	def equal(row, doc):
		return bool(row.number) and row.number == doc.number

	def clash(row, doc):
		return bool(row.number and doc.number) and row.number != doc.number

	for test in (
		lambda row, doc: row.doc == doc.name,
		equal,
		lambda row, doc: same(row, doc) and row.day == doc.day and not clash(row, doc),
	):
		for row in rows:
			free = (chain for chain in pool if chain.doc.docstatus == 1 and chain not in taken.values()
				and (chain.message in row.messages or row.doc in chain.names) and any(test(row, doc) for doc in chain.versions))
			if id(row) not in taken and (chain := next(free, None)):
				taken[id(row)] = chain
	if (chain := taken.get(id(me))) and any(same(me, doc) for doc in chain.versions):
		return {"status": "recorded", "names": [chain.doc.name], "own": True}
	if chain and not chain.names & denied:
		return _ask("number" if any(equal(me, doc) for doc in chain.versions) else "changed", me, [chain.doc], doctype)
	left = [chain.doc for chain in pool if chain not in taken.values() and (chain.message in me.messages[:1] or me.doc in chain.names) and not chain.names & denied]
	for kind, docs in (("changed", [doc for doc in left if doc.docstatus == 1]), ("voided", [doc for doc in left if doc.docstatus == 2 and not redo])):
		if docs:
			return _ask(kind, me, docs, doctype)
	others = [doc for doc in books.read(**{books.party: me.party}) if doc.name != request.get("name") and doc.name not in denied]
	numbered = books.fill([doc for doc in others if equal(me, doc)])
	if here := [doc for doc in numbered if doc.docstatus != 2]:
		doc = min(here, key=lambda doc: (doc.docstatus != 1, doc.what != me.what))
		return {"status": "recorded", "names": [doc.name], "own": False} if doc.docstatus == 1 and doc.what == me.what else _ask("number", me, [doc], doctype)
	if numbered and not redo:
		return _ask("voided", me, numbered, doctype)
	if days is not None:
		again = {doc.name for doc in others if {*twins.values()} & {doc.message, *books.hung.get(doc.name, ())}}  # 几条消息记成一张的，登记的是打头那条
		beside = {row.get("doc") for row in request["rows"] if row.get("beside")}  # 一起发来的另一处写的钱，不看日期
		# 从流水记的那笔写的是流水号，回单印的是回单号，两套号本来不同：同一天、还没有回单的，停下来看原图定（所有者 12-07，#5134）。
		near = books.fill([doc for doc in others if doc.docstatus != 2 and (not clash(me, doc) or books.pay and me.messages and not doc.message and me.day == doc.day) and (doc.name in again or doc.name in beside or abs(date_diff(me.day, doc.day)) <= days)])
		if alike := sorted((doc for doc in near if doc.name in again or doc.what == me.what), key=lambda doc: (doc.name not in again, doc.name not in beside)):
			return _ask("paper" if alike[0].name in again else "beside" if alike[0].name in beside else "alike", me, alike, doctype)
	# 键只管不重样，认是不是同一笔不看它。页面上录的没有消息，同一次请求再交一遍键不变，写账口认得出是同一次。
	key = fresh = str(request.get("source_key") or "")
	bill, serial = {"Delivery Note": "Sales Invoice", "Purchase Receipt": "Purchase Invoice"}.get(doctype), 1  # 货单和一起开的应收应付同一个键
	used = {row.rpartition(":")[0] if books.pay else row for name in filter(None, (doctype, bill)) for row in frappe.get_all(
		name, filters={"bizhub_source_key": ["like", f"{key}%"]}, pluck="bizhub_source_key")} if key and me.messages else ()
	while fresh in used:
		serial += 1
		fresh = f"{key}%3Aslot%3A{serial}" if books.pay else f"{key}~{serial - 1}"
	return {"status": "new", "names": [], "key": fresh}


def by_others(request: dict, *, lock=False) -> dict:
	"""这条消息名下别的口记的有效单（人补的、从旧库搬来的），和这次要记的逐行比：一模一样、一行不多一行不少才算记过，其余停下来，看原文的人定。
	为什么：那种单的来源键按键认不出，消息重读就再记一遍；合计一样就算记过，又会把真的那笔悄悄漏掉（#5224）。
	``rows``：{要记的那张: [行]}，一张抵一张；``whole``：应付，连同自己记过的 ``own`` 合起来比，那几行带着单号 ``mine``，只对自己那张。``ours``：自己写的来源键怎么开头；``unsure``：一样也说不准是哪回的。
	回 recorded（``docs`` 哪张记在哪张单上，不在里面的是新的；``lines`` 每行对着那张单的哪一行）、new、ask。"""
	def said(row):   # 晶片没有批次，是哪块写在行键“#”后面；库存单的仓写在来去两栏，发货单写在“仓库”；读采购比原文的数和单位，不换算
		piece = row.get("batch_no") or str(row.get("bizhub_line_key") or "").partition("#")[2].partition("~")[0]
		rest = (row.get("uom") or frappe.db.get_value("Item", row.get("item_code"), "stock_uom"), row.get("supplier"), f"{flt(row.get('amount'), 2):,.2f} 元") if request.get("whole") else (piece, *map(row.get, ("warehouse", "s_warehouse", "t_warehouse")))
		return (row.get("mine") or "", row.get("item_code") or "", f"{flt(row.get('qty')) * (not request.get('whole') and flt(row.get('conversion_factor')) or 1):.9g}", *(str(value or "") for value in rest))

	docs = [frappe.get_doc(doctype, row.name) for doctype in request["doctypes"] for row in frappe.db.get_values(doctype, {"company": request["company"],
		"docstatus": 1, "is_return": 0, "bizhub_source_message": str(request["message"])}, ["name", "bizhub_source_key"], as_dict=True, order_by="creation asc", for_update=lock)
		if not str(row.bizhub_source_key or "").startswith(tuple(request["ours"])) and row.name not in (request.get("distinct_from") or ())]
	left = [[(said({**row.as_dict(), "supplier": doc.get("supplier"), "mine": mine and doc.name}), row) for row in doc.items]
		for mine, some in ((False, docs), (True, docs and request.get("own") or ())) for doc in some]
	left, lines, new = [sum(left, [])] if request.get("whole") and left else left, {}, []
	for key, rows in request["rows"].items():
		want = [said(row) for row in rows]
		if (same := next((there for there in left if sorted(one[0] for one in there) == sorted(want)), None)) and not request.get("unsure"):
			left.remove(same)
			lines[key] = [same.pop([one[0] for one in same].index(line))[1] for line in want]
		else:
			new += want
	if not new or not left:
		return {"status": "recorded" if lines else "new", "docs": {key: there[0].parent for key, there in lines.items()}, "lines": lines}
	names = [*dict.fromkeys(row.parent for there in left for _said, row in there)]
	there, now = ("；".join(" ".join(filter(None, (frappe.db.get_value("Item", item, "item_name") or item, *(batch_label(one, item).partition("@")[0] for one in rest)))) for _mine, item, *rest in rows) for rows in ([one[0] for one in sum(left, [])], new))
	return {"status": "ask", "kind": "alike", "doctype": left[0][0][1].parenttype, "names": names, "other": False, "numbered": True,
		"fact": f"这条消息已经记过 {'、'.join(names)}：{there}。这次读出来的是：{now}。", "then": "看原文和那几张单：都记全了，点“不入账”；缺哪行先补哪行，再点“不入账”；说的是另外的事，点“按原样入账”。",
		"answers": {"已经记过或不用记：不入账": {"disposition": "ignore_source"}, f"是另外的，不是已记的 {'、'.join(names)}：照记": {"occurrence_decision": "distinct"}}}


@frappe.whitelist(methods=["GET", "POST"])
def look(payload=None) -> dict:
	"""读单记货单、录入页先来问一声。只读，只看得到本人看得到的单。"""
	request = json.loads(payload) if isinstance(payload, str) else payload
	for doctype in request.get("doctypes") or [request.get("doctype")]:
		if doctype not in (*BOOKS, "Stock Entry"):
			frappe.throw("这种单不在这里认")
		frappe.has_permission(doctype, "read", throw=True)
	return by_others(request) if "doctypes" in request else same_one(request)
