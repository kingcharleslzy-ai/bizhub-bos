"""退货该减哪张应收应付、减多少：照账本自带的“从原应收、应付生成红字”开，减在原单上。读单和改单口（总管的卡、值班台）都问这里。

为什么放在账本（#5281）：原来读单在后台算一套，总管的卡靠退货单自带的“退款”勾另开一张；那种红字没写冲哪张，
欠款负数挂在红字自己身上，原应收还显示没减，催款会多催。两边合成这一份，退给供应商也走它。"""
import json
from decimal import Decimal
from math import floor

import frappe

_TINY = Decimal("0.001")   # 换过单位的尾数，不算差数
_SIDES = {
	"Delivery Note": frappe._dict(bill="Sales Invoice", link="delivery_note", line="dn_detail", order="so_detail", goods_order="so_detail", red="sales_invoice_item", ahead="si_detail",
		owes="应收", goods="发货单", pay="收款", pre="预收", whom="这家客户"),
	"Purchase Receipt": frappe._dict(bill="Purchase Invoice", link="purchase_receipt", line="pr_detail", order="po_detail", goods_order="purchase_order_item", red="purchase_invoice_item",
		ahead="purchase_invoice_item", owes="应付", goods="收货单", pay="付款", pre="预付", whom="这家供应商"),
}


class Unclear(Exception):
	"""算不下去、要人看的；``loose`` 是没写减哪一行的旧红字，等人说是不是同一件事。"""

	def __init__(self, text, loose=None):
		super().__init__(text)
		self.loose = loose


def _side(doctype: str):
	return _SIDES.get(doctype) or next(side for side in _SIDES.values() if side.bill == doctype)


def _dec(value) -> Decimal:
	return Decimal(str(value or 0))


def _factor(row) -> Decimal:
	return Decimal(str(row.get("conversion_factor") or 1))


def _stock(row) -> Decimal:
	return abs(_dec(row.qty)) * _factor(row)


def _billed(side, field: str, values, *, credit: int = 0) -> list:
	return frappe.get_all(side.bill, order_by="posting_date asc, name asc", limit_page_length=0, filters={"docstatus": 1, "is_return": credit, f"items.{field}": ["in", sorted(values)]},
		fields=["name", *(f"items.{name} as {alias}" for name, alias in ((
			"name", "line"), (side.line, "goods_line"), (side.order, "order_line"), (side.red, "against"), ("qty", "qty"), ("rate", "rate"), ("conversion_factor", "conversion_factor")))]) if values else []


def _bills_of(side, sold: list) -> list:
	"""这几行货开在哪几张应收应付的哪几行上。货走之前就开好的，不带货单行：按货单行上挂的那行认，没有就按订单行认。"""
	found = {row.line: row for row in _billed(side, side.line, {row.name for row in sold})}
	for field, values in (("name", {row.get(side.ahead) for row in sold}), (side.order, {row.get(side.goods_order) for row in sold})):
		found.update({row.line: row for row in _billed(side, field, values - {None, ""}) if not row.goods_line and row.line not in found})
	return list(found.values())


def _unlined(side, whole: set) -> dict:
	"""整块退的（应收、货品）上，没写减哪一行的旧红字（总管以前手写的、人在账本上手开的，#5281）：{红字: 那几行}。折让不写货品，跟退货单一起开的挂着退货单的行，都不算。"""
	found = {}
	for row in frappe.get_all(side.bill, filters={"docstatus": 1, "is_return": 1, "return_against": ["in", sorted({name for name, _ in whole})]}, limit_page_length=0, fields=[
			"name", "grand_total", "return_against", "items.name as line", "items.item_code as item_code", f"items.{side.red} as red", f"items.{side.line} as goods_line"]) if whole else ():
		if (row.return_against, row.item_code) in whole and not row.red and not row.goods_line:
			found.setdefault(row.name, {**row, "lines": []})["lines"].append(row.line)
	return found


def make_room(side, invoice, amount: Decimal, outstanding: Decimal, *, before: str = "") -> dict:
	"""红字比原单没收的多时，先从哪几张收付款单上撤下多少：``before``、``after`` 是开红字前后要办的动作，``back`` 是撤下来留作预收预付的数。

	为什么（所有者 12-16“退货立刻就冲红 应收就减掉”）：账本规定红字超过原单没收的数就改成另挂，原单会照旧显示没付清；
	撤下来的留在收付款单上，下一张自动抵。"""
	over, steps = (amount - outstanding).quantize(Decimal("0.01")), {"before": [], "after": [], "back": 0}
	for row in frappe.get_all("Payment Entry", order_by="posting_date desc", limit_page_length=0, filters={"docstatus": 1, "references.reference_name": invoice.name},
			fields=["name", "references.allocated_amount as paid"]) if over > 0 else ():
		if not (back := min(over, _dec(row.paid))) > 0:
			continue
		over, to = over - back, {"reference_doctype": side.bill, "reference_name": invoice.name}
		steps["back"] += float(back)
		steps["before"].append({"op": "unreconcile", "doctype": "Payment Entry", "name": row.name, "references": [to]})
		if _dec(row.paid) > back:
			steps["after"].append({"op": "reconcile", "doctype": "Payment Entry", "name": row.name, "allocations": [{**to, "allocated_amount": float(_dec(row.paid) - back)}]})
	if over > 0 and before:
		raise Unclear(f"{side.owes} {invoice.name} 以前用红字 {before} 减过，剩下的不够这次减，还差 {float(over):.12g} 元，没有记。请先到账本上处理 {before}，再回来办这条")
	if over > 0:
		raise Unclear(f"{side.owes} {invoice.name} 有一部分不是用{side.pay}单{side.pay[0]}的（比如日记账抵的），减多少要人看，没有记。请到账本的这张{side.owes}单上办，办完这条就不用再记")
	return steps


def _take_back(side, name: str, lines: list) -> dict:
	"""撤下以前只扣了一部分的红字；同一张上还扣着别的货的，只去掉这几行。被收付款、税票挂着的停下，不绕。"""
	red = frappe.get_doc(side.bill, name)
	for doctype, table, what in (("Payment Entry", "references", "收付款"), ("VAT Invoice", "allocations", "税票"), ("Journal Entry", "accounts", "日记账")):
		if held := frappe.get_all(doctype, filters={"docstatus": 1, f"{table}.reference_name": name}, pluck="name", limit=1):
			raise Unclear(f"这次整块退，要先撤掉以前扣钱的红字 {name}，它被{what} {held[0]} 挂着，撤不下来，没有记。先把那张解开再办")
	gone, step = [row for row in red.items if row.name in lines], {"doctype": side.bill, "name": name}
	part, whole = sum(_dec(row.amount) for row in gone) / _dec(red.total), len(gone) == len(red.items)
	return {"name": name, "against": red.return_against, "amount": Decimal(0) if red.update_outstanding_for_self else -_dec(red.grand_total) * part, "steps": [
		{**step, "expected_modified": str(red.modified), **({"op": "cancel"} if whole else {"op": "revise", "ref": f"kept_{name}", "without": lines})},
		*([] if whole else [{**step, "op": "verify", "name": f"$kept_{name}", "fields": {"return_against": red.return_against, "update_outstanding_for_self": red.update_outstanding_for_self or 0}}]),
		{**step, "op": "comment", "note": "这块货改成整块退，照原单重新冲足，以前只扣一部分的撤掉"}]}


def credits_for(doctype: str, lines: list, *, received: str = "yes", hang: dict | None = None, same=None, booked: dict | None = None) -> tuple[list, dict]:
	"""退货要减的红字（``doctype`` 是原货单，或买来就记费用、没有收货单的那种应付）：从原应收应付生成、记在原单上；货开在几张上的，各减各的。没开过的、上次已经先减过的不再开。回（红字清单，没写减哪一行的旧红字）；有这种旧红字又没说过 ``same`` 的，先不算。

	``lines``：退的是原单哪一行（``line``，几张原单一起退的也行）、几个（``qty``，原单的单位）、说定按什么价扣（``rate``，没说是空的）、怎么称呼（``said``）。
	``received``：yes 货回来了；no 还没到，先减钱；never 货不回来，只扣钱。
	``hang``：{原货单行: [退货单, 退货单行]}，红字挂到那几行上，退货单才算开过红字，对账表也不会把一次退货数两遍。
	``same``：旧红字说过是同一件事（same，撤掉）还是另一件事（keep）。``booked``：退货单已经记了的，这张自己退的数，按库存单位，算“以前退过多少”时去掉它。

	数量一路按库存单位算，落到红字行才换成那张应收的单位：同一块货，发货单按克、应收单按块的都有（#5292）。
	整行都退、以前只减过一部分钱的（先扣重后整退，或整块照低价扣过），旧红字在同一次提交里撤掉，照原单冲足（所有者 12-16“退货立刻就冲红 应收就减掉”）。"""
	side, booked, hang, bill_only = _side(doctype), booked or {}, hang or {}, doctype not in _SIDES
	ahead = received != "yes" or bill_only
	wanted = {line["line"] for line in lines}
	sold = {row.name: row for name in sorted(set(frappe.get_all(f"{doctype} Item", {"name": ["in", sorted(wanted)]}, pluck="parent")))
		for row in frappe.get_doc(doctype, name, check_permission="read").items if row.name in wanted}
	rows = _billed(side, "name", set(sold)) if bill_only else _bills_of(side, list(sold.values()))   # 买来就记费用的没有收货单，退的就是那张应付上的行
	credits, back, undo, whole = _billed(side, side.red, {row.line for row in rows}, credit=1), {}, {}, set()
	for line in lines:
		goods, asked, rate = sold[line["line"]], _dec(line["qty"]), line.get("rate")
		named = line.get("said") or goods.item_code
		bills = {row.line: row for row in rows if (row.line == goods.name if bill_only else row.goods_line == goods.name if row.goods_line else row.line == goods.get(side.ahead) or row.order_line and row.order_line == goods.get(side.goods_order))}
		mine = [credit for credit in credits if credit.against in bills]
		want, returned = asked * _factor(goods), _dec(goods.get("returned_qty")) - _dec(booked.get(goods.name))
		early = sum(map(_stock, mine), Decimal(0)) - returned   # 钱减过、货还没回来的
		if want + returned > _stock(goods) - _TINY and (ahead or early < want - _TINY):   # 已经减足、这次只是货到了的，不再问
			whole |= {(row.name, goods.item_code) for row in bills.values()}
		cut = [credit for credit in mine if credit.goods_line in (None, "", goods.name)]
		cheap = rate is None and any(abs(_dec(credit.rate) - _dec(bills[credit.against].rate)) > Decimal("1e-6") for credit in cut)
		if early > _TINY and (cheap or early < want - _TINY) and want + returned > _stock(goods) - _TINY:
			if abs(sum(map(_stock, cut), Decimal(0)) - early) > _TINY:
				raise Unclear(f"“{named}”以前先减过钱，货也回来过一部分，分不清红字 {'、'.join(sorted({credit.name for credit in cut}))} 里哪些是只扣钱的，没有记。请到账本上核对这几张再办")
			for credit in cut:
				undo.setdefault(credit.name, []).append(credit.line)
			mine, early = [credit for credit in mine if credit not in cut], Decimal(0)
		# 账本先把开过票的数截到九位小数，再看退没退超：259.9 会截成 259.899999999，照 259.9 冲就被拦下，照它截出来的数冲，钱一分不差。
		room = {name: Decimal(str(floor(round(row.qty * 10**9, 6)) / 10**9)) - back.get(name, (0,))[0]
			+ sum((_dec(credit.qty) for credit in mine if credit.against == name), Decimal(0)) for name, row in bills.items()}
		left = sum((room[name] * _factor(row) for name, row in bills.items()), Decimal(0))
		if received == "never" and not bills:   # 几块一起扣，有一块没开过应收：不说就漏减了。货还要退回来的不拦，那样本来就不用减
			raise Unclear(f"“{named}”原来那张{side.goods} {goods.parent} 还没开过{side.owes}，没有可以减的，这次几样都没有记。{side.owes}开了再办")
		if ahead and bills and want - left > _TINY:
			raise Unclear(f"“{named}”在{side.owes} {'、'.join(sorted({row.name for row in bills.values()}))} 上已经减过 {round((early + returned) / _factor(goods), 6).normalize():f}，"
				f"只剩 {round(left / _factor(goods), 6).normalize():f} 没减，核对这次的数量；是同一次退货就不用再记")
		need = want if ahead else max(Decimal(0), want - max(Decimal(0), early))
		for name, row in bills.items():
			if need > _TINY and room[name] > 0:
				qty = round(need / _factor(row), 9) if need < room[name] * _factor(row) - _TINY else room[name]
				need -= qty * _factor(row)
				# 扣多少钱是对方说定的，照说的；没说的照原来那一行的价
				price = _dec(row.rate) if rate is None else (_dec(rate) * _factor(row) / _factor(goods)).quantize(Decimal("1e-9"))
				back[name] = (back.get(name, (Decimal(0),))[0] + qty, price, row, goods.name)
	loose = _unlined(side, whole)
	if loose and not same:   # 先问清是不是同一件事，再算减多少
		return [], loose
	if same == "same":
		undo.update({name: [*undo.get(name, ()), *red["lines"]] for name, red in loose.items()})
	taken = [_take_back(side, name, taken_lines) for name, taken_lines in undo.items()]
	found = []
	for name in sorted({row.name for _, _, row, _ in back.values()}):
		invoice, mine = frappe.get_doc(side.bill, name), {line: one for line, one in back.items() if one[2].name == name}
		if invoice.discount_amount or invoice.additional_discount_percentage:
			raise Unclear(f"{side.owes} {name} 上有整单优惠，这几件该减多少钱分不出来，没有记。请到账本的这张{side.owes}单上办退货，办完回来点“不入账”")
		undone = [one for one in taken if one["against"] == name]
		taxed = _dec(invoice.grand_total) / (_dec(invoice.net_total) or 1)
		if amount := (taxed * sum(qty * price for qty, price, *_ in mine.values())).quantize(Decimal("0.01")):
			room = make_room(side, invoice, amount, _dec(invoice.outstanding_amount) + sum(one["amount"] for one in undone),
				before="、".join(red for red in loose if red not in undo and loose[red]["return_against"] == name))
			found.append({"doctype": side.bill, "against": name, "amount": float(amount), "taken": [one["name"] for one in undone], **room,
				"before": [*(step for one in undone for step in one["steps"]), *room["before"]],
				"from": {"doctype": side.bill, "name": name}, "doc": {"update_outstanding_for_self": 0},
				# 账本默认把整张都带进红字，这里只留这次退的那几行。
				"rows": [{"table": "items", "row": row.name, **({"values": {"qty": -float(one[0]), **(dict(zip((side.link, side.line), hang[one[3]])) if one[3] in hang else {}), **(
					{} if one[1] == _dec(row.rate) else {"rate": float(one[1])})}} if (one := mine.get(row.name)) else {"delete": True})} for row in invoice.items if row.qty]})
	return found, loose


@frappe.whitelist()
def credit_due(doctype: str, lines, received: str = "yes", hang=None, same=None) -> dict:
	"""读单问：这次退货要开哪几张红字（``credits``）；算不下去的回 ``ask``；有没写减哪一行的旧红字要人说清的回 ``loose``。"""
	try:
		credits, loose = credits_for(doctype, json.loads(lines), received=received, hang=json.loads(hang or "{}"), same=same)
	except Unclear as exc:
		return {"ask": str(exc)}
	return {"credits": credits, "loose": {red: {"against": row["return_against"], "amount": abs(row["grand_total"]), "doctype": _side(doctype).bill} for red, row in loose.items() if not same}}


@frappe.whitelist()
def room_for(doctype: str, name: str, amount) -> dict:
	"""折让减在一张应收上之前问：要先从收款单上撤下多少。"""
	invoice = frappe.get_doc(doctype, name, check_permission="read")
	try:
		return make_room(_side(doctype), invoice, _dec(amount), _dec(invoice.outstanding_amount))
	except Unclear as exc:
		return {"ask": str(exc)}


def credit_steps(goods, action: dict) -> tuple[list, str]:
	"""改单口刚记好的退货单，当场减原应收应付：回（接着办的动作，要在卡上说的一句）。退的是当初就拒收的那部分不减，那部分本来没开。"""
	rows = [row for row in goods.items if row.get(_line_of(goods.doctype)) and not row.get("return_qty_from_rejected_warehouse")]
	if not goods.return_against or not rows or frappe.db.exists(f"{_side(goods.doctype).bill} Item", {_side(goods.doctype).link: goods.name, "docstatus": 1}):   # 草稿上勾了自带“退款”的，提交时已经开了红字
		return [], ""
	lines, booked, hang, sold = {}, {}, {}, {row.name: row for row in frappe.get_doc(goods.doctype, goods.return_against).items}
	for row in rows:
		was = sold[row.get(_line_of(goods.doctype))]
		qty = abs(_dec(row.qty)) * _factor(row)
		booked[was.name] = booked.get(was.name, Decimal(0)) + qty
		hang.setdefault(was.name, [goods.name, row.name])
		line = lines.setdefault(was.name, {"line": was.name, "qty": Decimal(0), "said": row.item_name, "rate": None})
		line["qty"] += qty / _factor(was)
		if abs(_dec(row.rate) / _factor(row) - _dec(was.rate) / _factor(was)) > Decimal("1e-6"):
			line["rate"] = _dec(row.rate) * _factor(was) / _factor(row)
	try:
		credits, loose = credits_for(goods.doctype, list(lines.values()), hang=hang, same="keep", booked=booked)
	except Unclear as exc:
		frappe.throw(f"{exc}。只退货、不减钱，写 only: goods")
	steps, key, note = [], str(goods.get("bizhub_source_key") or ""), {"note": str(action.get("note") or ""), "step": action.get("step")}
	for index, credit in enumerate(credits):
		ref, bill = action["ref"] + (str(index) if index else ""), credit["doctype"]
		for step in credit["before"]:
			if step["op"] in ("cancel", "revise"):   # 本人撤不了的不代他撤
				frappe.get_doc(step["doctype"], step["name"]).check_permission("cancel")
		steps += [*credit["before"], {"op": "create", "ref": ref, "doctype": bill, "from": credit["from"], "rows": credit["rows"], "step": action.get("step"), "doc": {
				**credit["doc"], "posting_date": str(goods.posting_date), "set_posting_time": 1, **({"bizhub_source_key": f"{key}:bill{index}"} if key else {})}},
			{"op": "verify", "doctype": bill, "name": f"${ref}", "fields": {"update_outstanding_for_self": 0}}, {"op": "comment", "doctype": bill, "name": f"${ref}", **note}, *credit["after"]]
	return steps, "；".join(f"{red} 以前也减过 {row['return_against']}，没写减的是哪样货，先看是不是同一件事，是就先作废它" for red, row in loose.items())


def _line_of(doctype: str) -> str:
	return "dn_detail" if doctype == "Delivery Note" else "purchase_receipt_item"
