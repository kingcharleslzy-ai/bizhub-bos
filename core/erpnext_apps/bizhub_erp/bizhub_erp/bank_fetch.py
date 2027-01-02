"""银行流水记账只有这一套：柠檬云拉的、网页导表的都从这里过。照 ERPNext 接国外银行的写法（plaid_settings.sync_transactions）直接写官方
Bank Transaction，核销用官方对账工具。官方新导入器不查重、不核余额、不认中文表头和 20260104 这种日期，所以没用（#5387）。

从哪天取，看官方 Bank Account 的“最近同步日期”（官方说明就是“改它来定下次从哪天取”）；没填的从账上最后一笔那天接着取。
官方那段照抄会出错的三处，这里补上：
- 官方只看编号：一个号会对着两笔（转账和它的手续费），搬来的老流水也没有编号。所以先按“哪天、收还是支、多少钱”，再看号、看对方（见 _same_deal）。
  银行一天的流水是全的，账上那天的每一笔都得在里面。账上有、银行没有的，不猜，停下说是哪一笔、去哪处理；处理完从那天重来就接得上。
- 逐笔核余额，也和上次取到的日终余额接一遍：少一笔、记反一笔，这一段就不收。网页导的表先后是准的，再照表上的先后一行一行核。
- 账号对得上账上唯一一个银行账户才取。
"""

import re
import unicodedata
from collections import Counter
from decimal import Decimal
from itertools import pairwise

import frappe
from babel.numbers import get_currency_name
from erpnext.accounts.doctype.bank_account.bank_account import _set_closing_balance_as_per_statement
from erpnext.accounts.doctype.bank_transaction_rule.bank_transaction_rule import run_rule_evaluation
from frappe.utils import add_days, add_months, get_first_day, get_last_day, getdate, now_datetime

from bizhub_erp.tax_fetch import STORE, _ask
from bizhub_erp.tax_list import _ours

SAME = ("reference_number", "bank_party_name", "bank_party_account_number", "description")  # 银行给的内容，原样写进去的几栏
WHY = {
	"off": "柠檬云还没有能取的银行账户。先在柠檬云“企业税务信息设置”里打开“银行账户”填好存下，再给钥匙勾上“银行流水获取”",
	"login": "网银登录失效了，柠檬云没能自己登上。请到柠檬云“企业税务信息设置 → 银行账户”点“验证登录”，通了再拉一次",
	"quota": "柠檬云这个月的免费次数用完了，下月 1 号会恢复，急用的找柠檬云客服加",
}


def pull():
	_say(["正在拉"])
	said, closed, listed = [], {}, []
	for uscc, company in _ours().items():
		answer = _ask(uscc, name="bank-flow-analysis")
		if answer["state"] != "ok":
			closed.setdefault(_why(answer), []).append(company.name)
		listed += [(uscc, one["accountId"], str(one.get("bankAccountNo") or "")) for one in answer.get("accounts") or []]
	for uscc, account, number in listed:
		_say([*said, f"正在拉尾号 {number[-4:]}"])
		said.append(_account(uscc, account, number, [other for *_, other in listed]))
	run_rule_evaluation()
	_say(said + [f"{'、'.join(names)}：{why}" for why, names in closed.items()])


@frappe.whitelist(methods=["POST"])
def book_sheet(company, bank_account, rows, own=None, openings=None, approved=None):
	"""网页导的表：后台把表读成和柠檬云一样的行送来。不给 approved 只核不记；给了的，和预览时要新记的几笔一样才记。"""
	frappe.has_permission("Bank Transaction", "submit", throw=True)
	bank = next(iter(_banks(name=bank_account, company=company, account=["is", "set"])), None)
	if not bank or not frappe.has_permission("Bank Account", "read", doc=bank.name):
		frappe.throw("先选本公司启用的资金账户")
	if wrong := bank.bank_account_no and next((no for no in frappe.parse_json(own or "[]") if not _same(bank.bank_account_no, no)), None):
		frappe.throw(f"表上的账号是 {wrong.strip()}，所选账户填的是 {bank.bank_account_no}，对不上。选错了就在上面换一个账户；没选错的，点“改账号”把账户的账号填全、改对再传")
	raw = frappe.parse_json(rows)
	if not raw:
		return {"new": [], "out": [], "open": ""}
	if raw[0]["currency"] != bank.currency:
		frappe.throw(f"所选币种是 {raw[0]['currency']}，这个资金账户是 {bank.currency}，请改成一样的再传")
	days = [row["transactionDate"] for row in raw]
	rows, fresh, ends = _settle(bank, raw, min(days), max(days), frappe.parse_json(openings or "[]"))
	told = {"new": sorted(row.place for row in fresh), "out": [row.place for row in rows if row.moved < 0]}
	if approved is not None:
		if frappe.parse_json(approved) != told["new"]:
			frappe.throw("账上有变化，请重新预览")
		_write(bank, fresh, ends)
		if fresh:
			frappe.db.after_commit.add(run_rule_evaluation)
	told["open"] = _open(bank, max(days))
	return told


@frappe.whitelist(methods=["POST"])
def fee_entry(company: str, bank_transaction: str, fee_account: str, posting_date: str | None = None,
              approved: dict | None = None):
	"""确认时先锁流水，再核同一份预览并建账。否则另一个入口刚记的凭证会被再记一遍。"""
	from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import (
		create_journal_entry_bts, get_linked_payments,
	)

	tx = frappe.get_doc("Bank Transaction", bank_transaction, for_update=approved is not None, check_permission="read")
	if tx.docstatus != 1:
		frappe.throw("这笔流水未提交或已撤销")
	if not tx.date or not tx.bank_account:
		frappe.throw("请先补齐这笔流水的银行扣款日和银行账户，再记手续费")
	bank = frappe.get_doc("Bank Account", tx.bank_account, check_permission="read")
	if bank.company != company or not bank.is_company_account or not bank.account or bank.disabled:
		frappe.throw("这笔流水不属于本公司启用的资金账户")
	funds = frappe.get_doc("Account", bank.account, check_permission="read")
	expense = frappe.get_doc("Account", fee_account, check_permission="read")
	if funds.account_type not in {"Bank", "Cash"}:
		frappe.throw("流水所属账户的科目须是银行或现金类")
	if expense.company != company or expense.root_type != "Expense" or expense.is_group or expense.disabled:
		frappe.throw("手续费科目须是本公司启用的费用明细科目")
	if tx.deposit or tx.withdrawal <= 0:
		frappe.throw("手续费流水须是一笔支出")
	if tx.unallocated_amount != tx.withdrawal or tx.payment_entries:
		frappe.throw("这笔流水已核过凭证，请先核对")
	if tx.included_fee and tx.included_fee != tx.withdrawal:
		frappe.throw("这笔支出里含本金，不能整笔记成手续费，请在对账工具里核到原付款单")
	# 同参考号可能本金和手续费合记或分笔。按官方扣除已核后的余额比，不能按凭证原额筛掉分次核过的。
	# 付款单、日记账只查前后 31 天，以免不相干的小票挡住办理。只容官方浮点计算的尾差。
	rows = get_linked_payments(tx.name, ["payment_entry", "journal_entry", "purchase_invoice"],
	                           from_date=add_days(tx.date, -31), to_date=add_days(tx.date, 31))
	reference = (tx.reference_number or "").strip()
	amount = Decimal(str(tx.withdrawal))
	same = [f"{row['doctype']} {row['name']}" for row in rows
	        if abs(Decimal(str(row.get("paid_amount") or 0)) - amount) < Decimal("0.000001")
	        or reference and str(row.get("reference_no") or "").strip() == reference]
	if same:
		frappe.throw(f"该账户已有同额未核凭证 {'、'.join(same[:5])}，请在对账工具里核到它，不要另建")
	# 核上即按扣款日清算，不能在入账之前清算。
	when = getdate(posting_date or tx.date)
	if when > tx.date:
		frappe.throw("过账日不能晚于银行扣款日")
	preview = dict(action="fee_entry", company=company, bank_transaction=tx.name, bank_account=bank.name,
	               funds_account=funds.name, fee_account=expense.name, amount=format(amount.normalize(), "f"),
	               currency=tx.currency, posting_date=str(when), reference=tx.reference_number or tx.transaction_id or tx.name)
	if approved is None:
		return preview
	if approved != preview:
		frappe.throw("科目或流水有变化，请重新确认")
	frappe.has_permission("Journal Entry", "create", throw=True)
	frappe.has_permission("Journal Entry", "submit", throw=True)
	tx.check_permission("write")
	create_journal_entry_bts(tx.name, reference_number=preview["reference"][:140], reference_date=when,
	                         posting_date=when, entry_type="Journal Entry", second_account=fee_account)


def _open(bank, day):
	"""这天还没有日终余额就回这天，页面照实说。"""
	return "" if not day or frappe.db.exists("Bank Account Balance", {"bank_account": bank.name, "date": day}) else str(day)


def _last(bank):
	return frappe.db.get_value("Bank Transaction", {"bank_account": bank.name, "docstatus": 1}, "date", order_by="date desc")


def _banks(**filters):
	return frappe.get_all("Bank Account", {"is_company_account": 1, "disabled": 0, **filters},
		["name", "bank_account_no", "last_integration_date", "account.account_currency as currency"])


def _say(said):
	frappe.defaults.set_default("bank", f"银行流水（{now_datetime():%m-%d %H:%M}）：" + "；".join(said), STORE)
	frappe.db.commit()


def _why(answer):
	why, state = answer.get("why") or "", answer["state"]
	line = WHY.get("quota" if "额度" in why else state)
	return "，柠檬云原话：".join(filter(None, [line, why])) if line else why


def _account(uscc, account, number, listed):
	found = [row for row in _banks(bank_account_no=["is", "set"]) if _same(row.bank_account_no, number)]
	if len(found) != 1:
		return f"尾号 {number[-4:]} 没拉，" + (f"账上的{'、'.join(row.name for row in found)}都对得上，分不清是哪个。请把账号填全；填全了还分不清，先把不拉的那个账号空着" if found
			else "账上没有银行账户填着这个账号")
	bank, today, new = found[0], getdate(), 0
	if sum(_same(bank.bank_account_no, other) for other in listed) > 1:
		return f"尾号 {number[-4:]} 没拉，柠檬云里有几个账户都和账上的{bank.name}对得上。请把它的账号填全，填全了还分不清，在柠檬云里先只留要拉的那个"
	since = getdate(bank.last_integration_date or _last(bank) or get_first_day(add_months(today, -1)))
	frappe.db.set_value("Bank Account", bank.name, "last_integration_date", since)  # 停下来要人取消流水的，取消以后还得从这天拉，不能跟着最后一笔变
	while since <= today:
		until = min(getdate(get_last_day(since)), today)
		answer = _ask(uscc, str(since), str(until), name="bank-flow-analysis", account=account)
		if answer["state"] == "ok":
			try:
				frappe.db.commit()  # 取数那几分钟里别处可能刚记过：从新的一笔事务起，锁上再看账
				_, fresh, ends = _settle(bank, answer["rows"], since, until)
				_write(bank, fresh, ends)
				new += len(fresh)
			except Exception as exc:
				frappe.db.rollback()
				frappe.log_error(f"银行流水取回来了，没记成：{bank.name}")
				answer = {"state": "failed", "why": frappe.utils.strip_html_tags(str(exc)) if isinstance(exc, frappe.ValidationError) else "取回来了，记账时出错，请让装系统的人看"}
		if answer["state"] != "ok":
			return f"{bank.name}新增 {new} 笔，{since} 起没拉成：{_why(answer)}"
		since = until if until == today else getdate(add_days(until, 1))  # 当天的还会再有，下次从当天重取
		frappe.db.set_value("Bank Account", bank.name, "last_integration_date", since)
		frappe.db.commit()
		if until == today:
			break
	return f"{bank.name}新增 {new} 笔，到 {today} 为止" + (f"，{day} 还没有日终余额" if (day := _open(bank, _last(bank))) else "")


def _same(one, other):
	"""写全的、中间打星的、只填末几位的都认：两边露出来的头尾都得对上，末尾至少四位。"""
	def ends(text):
		parts = re.split(r"[*＊xX•]+", re.sub(r"[\s-]", "", text))
		return "" if len(parts) == 1 and len(parts[0]) < 8 else parts[0], parts[-1]
	(head, tail), (head2, tail2) = ends(one), ends(other)
	return min(len(tail), len(tail2)) >= 4 and (tail.endswith(tail2) or tail2.endswith(tail)) and (head.startswith(head2) or head2.startswith(head))


def _settle(bank, rows, since, until, openings=None):
	"""锁上这个户，核余额、对重复：回读好的各笔、账上还没有的几笔、要写的日终余额。账还没动。
	停下的只有一条路：在账本后台处理掉那一笔，原样再来一遍，记过的会自己跳过（#5388 复审：叫人从停的那天重导，头一次导的会悄悄漏掉前面的；
	叫人改“参考号码”，官方页面自带一行空的收付款凭证，存不进去）。"""
	frappe.db.get_value("Bank Account", bank.name, "name", for_update=True)
	rows = [_read(row, since, until, bank.currency, place) for place, row in enumerate(rows)]
	again = "再拉一次" if openings is None else "再把同一张表传一遍，记过的会自己跳过"
	ends = _chain(bank, rows, since, again, openings)
	booked = frappe.db.get_values("Bank Transaction", {"bank_account": bank.name, "date": ["between", [since, until]], "docstatus": ["!=", 2]},
		["name", "date", "deposit", "withdrawal", "transaction_id", "bizhub_source_key", "docstatus", *SAME], as_dict=True, order_by="date, name", for_update=True)
	if draft := next((old for old in booked if not old.docstatus), None):  # 官方对账只认提交了的：拿草稿顶数，银行这笔就漏了
		frappe.throw(f"账上 {draft.date} 有一张没提交的{_named(draft)}，不算记过。请在账本后台把它提交或者删掉，{again}")
	# 一笔可能配得上好几笔时，先配内容最像的。
	pairs = sorted(((_alike(old, row), i, j) for i, old in enumerate(booked) for j, row in enumerate(rows)
		if str(old.date) == row.date and _moved(old) == row.moved and _same_deal(old, row)), key=lambda pair: pair[0], reverse=True)
	kept = {}
	for _score, i, j in pairs:
		if i not in kept and j not in kept.values():
			kept[i] = j
	fresh = [row for j, row in enumerate(rows) if j not in kept.values()]
	if lost := next((old for i, old in enumerate(booked) if i not in kept), None):
		near = next((row for row in fresh if row.date == str(lost.date) and row.moved == _moved(lost)), None)
		near = f"；那天同样数目的有一笔是{near.bank_party_name or '没写对方'}的，流水号 {near.reference_number or '没写'}" if near else ""
		frappe.throw(f"账上 {lost.date} 的{_named(lost)}，银行流水里没有{near}。请在账本后台打开这张单取消它，{again}；取消前核销过的，要再核销一次")
	# 配上的那笔换成新的这笔也一样说得通，两笔内容又不同，就是分不清。内容全一样的，哪笔算记过的都一样。
	for i, j in kept.items():
		if twice := next((row for row in fresh if (row.date, row.moved) == (rows[j].date, rows[j].moved) and any(row[field] != rows[j][field] for field in SAME)
			and _same_deal(booked[i], row) and _alike(booked[i], row) == _alike(booked[i], rows[j])), None):
			frappe.throw(f"{twice.date} 有几笔都是 {twice.moved:,.2f}，分不清账上的{_named(booked[i])}是哪一笔。请在账本后台取消它，{again}，这几笔会重新记上")
	return rows, fresh, ends


def _named(old):
	return f"“银行交易流水”{old.name}（{old.bank_party_name or '没写对方'}，{_moved(old):,.2f}）"


def _write(bank, fresh, ends):
	for row in sorted(fresh, key=lambda row: row.date):
		doc = frappe.get_doc({"doctype": "Bank Transaction", "date": row.date, "bank_account": bank.name, "currency": bank.currency, "deposit": max(row.moved, 0),
			"withdrawal": max(-row.moved, 0), "transaction_id": row.reference_number or row.id, **{field: row[field] for field in SAME}})
		doc.insert()
		doc.submit()
	for day, balance in ends.items():
		_set_closing_balance_as_per_statement(bank.name, day, balance)


def _money(value):
	return Decimal(str(value or 0).replace(",", "")).quantize(Decimal("0.01"))


def _moved(old):
	return _money(old.deposit) - _money(old.withdrawal)


def _read(row, since, until, currency, place):
	get = lambda name: "" if row.get(name) is None else str(row[name]).strip()  # noqa: E731
	number = lambda name: re.fullmatch(r"-?[\d,]*\d(\.\d+)?", get(name)) and _money(get(name))  # noqa: E731
	day, amount, balance, coin, party = get("transactionDate"), number("amount"), number("balance"), get("currency").upper(), get("counterpartyName")[:140]
	text = "；".join(dict.fromkeys(filter(None, map(get, ("summary", "postscript", "purpose", "remark")))))[:500]
	# 币种只核和账上这个户是不是同一种，中文名用官方自带的 Babel；人民币另有的两种写法是柠檬云说明里列的。
	coins = {"", currency, get_currency_name(currency, locale="zh"), *(("RMB", "156") if currency == "CNY" else ())}
	if wrong := [why for why, fine in (("不在要的日期里", str(since) <= day <= str(until)), ("没写是收还是支", get("direction") in ("in", "out")),
		("金额是空的、0 或者负数", amount and amount > 0), ("没有余额", balance is not None), (f"币种是{coin}，账上这个户是 {currency}", coin in coins)) if not fine]:
		frappe.throw(f"{day or '没写日期'} {party or text}的 {get('amount') or '（空）'} {'、'.join(wrong)}，核不下去。请从网银导出带余额的明细手工导，再把银行账户的“最近同步日期”改到导完的后一天")
	return frappe._dict(place=place, line=row.get("row"), at=f"{day} {get('transactionTime')}".strip(), plain=row.get("plain"), said=row.get("said"),
		date=day, id=get("id")[:140], balance=balance, moved=amount if get("direction") == "in" else -amount,
		reference_number=get("sourceTransactionId")[:140], bank_party_name=party, bank_party_account_number=get("counterpartyAccount")[:140], description=text)


def _chain(bank, rows, since, again, openings=None):
	"""逐天核余额，回要新写的日终余额。银行有正着给、倒着给、不给时间的，所以不看先后：上一笔剩的就是下一笔的起点，一天里两两配掉，多出来的
	起点就是日初；正好抵平、多不出来的，每个起点都可能是。前一天剩的和这天的日初得有一样的，没有就是中间少了流水。
	只写走完了、定得准、账上还没有的那几天；账上已有的（人填的也在内）只拿来核，不改。网页的表最后一天可能是半天导的，先不写，下次有流水、接上了再补。"""
	known = {str(day): _money(balance) for day, balance in frappe.get_all("Bank Account Balance", {"bank_account": bank.name}, ["date", "balance"], order_by="date", as_list=True)}
	before, now, ends, between = max((day for day in known if day < str(since)), default=None), None, {}, []
	if before:
		between = frappe.get_all("Bank Transaction", [["bank_account", "=", bank.name], ["docstatus", "=", 1], ["date", ">", before], ["date", "<", since]],
			["name", "date", "deposit", "withdrawal", *SAME], order_by="date, name")
		now = {known[before] + sum(map(_moved, between))}
	if between and rows:  # 上一张表的最后一天：下面和这次的日初接得上，就是那天走完了；这次一笔都没有的，没东西可核，不写
		ends[str(between[-1].date)] = now
	if sheet := openings is not None:
		_in_order(rows, openings, now)
	retry = "可能少了行，请重新导出完整的再传" if sheet else "银行给的可能少了几笔。过一会儿再拉一次，还这样就从网银导出带余额的明细核对"
	for day in sorted({row.date for row in rows}):
		its = [row for row in rows if row.date == day]
		starts = Counter(row.balance - row.moved for row in its)
		head = list((starts - Counter(row.balance for row in its)).elements())
		able = set(head or starts)
		if now is None:  # 头一次：这天的起点就是前一天的日终，一并记下，下次才看得出中间有没有漏
			now = ends[str(add_days(day, -1))] = set(able)
		if not now & able:  # 这几句连接器页上谁都看得到，只说差多少，不写余额
			if before >= str(since):
				frappe.throw(f"{before} 日终到 {day} 中间接不上。{retry}")
			gap, start = f"，差 {head[0] - min(now):,.2f}" if len(head) == len(now) == 1 else "", add_days(before, 1)
			frappe.throw(f"{before} 日终到 {day} 中间接不上{gap}，中间少了流水。请" + (f"从 {start} 起重新导出一份再传" if sheet else f"把银行账户的“最近同步日期”改成 {start} 再拉")
				+ "。已经是从那天起的，就是" + (f"账上 {between[0].date} 的{_named(between[0])}银行没有：请在账本后台取消它" if between and known[before] in able
				else f"账上 {before} 的日终余额不对：请在账本后台“银行账户余额”里把那天的改对或者删掉") + f"，{again}")
		now &= able  # 前面抵平的那几天用的是同一个集合，跟着一起定下来
		reached = {min(now)}
		while more := {row.balance for row in its if row.balance - row.moved in reached} - reached:
			reached |= more
		if len(head) > 1 or starts.keys() - reached:
			frappe.throw(f"{day} 当天的余额接不上。{retry}")
		if head:
			now = {min(now) + sum(row.moved for row in its)}
		if day in known and known[day] not in now:
			frappe.throw(f"{day} 的日终余额，账上记的和银行流水算出来的不一样。请在账本后台“银行账户余额”里把那天的改对或者删掉，{again}")
		if day in known:
			now &= {known[day]}
		ends[day], before = now, day
	unfinished = max(row.date for row in rows) if sheet else str(getdate())
	return {day: min(left) for day, left in ends.items() if len(left) == 1 and day not in known and day < unfinished}


def _in_order(rows, openings, start):
	"""网页导的表照表上的先后一行接一行核，哪一行前面少了、记反了当场指出来。表上没明写收还是支的由余额定，同一种写法前后得一样。
	先后看日期时间，再看期初行在哪头（翻页时中间那种“承前页”不管），再看哪头接得上账上那天的起点；还看不出、两头又都说得通的不收：几笔正好抵平时，中间少一笔倒着也接得上。"""
	def walk(way):
		its, last, broken, turned, ways = order[way], edges[way], [], set(), {}
		for row in its:
			if last is not None:
				turn = next((turn for turn in ((1,) if row.plain else (1, -1)) if last + turn * row.moved == row.balance), 0)
				if not turn or ways.setdefault(row.said, turn * row.moved > 0) != (turn * row.moved > 0):
					broken.append((row, last))
				elif turn < 0:
					turned.add(row.place)
			last = row.balance
		return broken, turned, its[0], edges[way]

	pairs = [(a.at, b.at) if len(a.at) == len(b.at) else (a.date, b.date) for a, b in pairwise(rows)]
	trend = sum((b > a) - (b < a) for a, b in pairs)
	order = {way: sorted(rows, key=lambda row: way * row.line) for way in (1, -1)}
	edges = {way: next((_money(one["balance"]) for one in openings[::way] if way * one["row"] < way * end.line), None) for way, end in ((1, rows[0]), (-1, rows[-1]))}
	if (end := (edges[1] is not None) - (edges[-1] is not None)) and trend * end < 0:
		frappe.throw("期初余额那一行放反了，请把它挪到最早那一笔的旁边再传")
	trend = trend or end
	if not trend and start:
		trend = (order[1][0].balance - order[1][0].moved in start) - (order[-1][0].balance - order[-1][0].moved in start)
	walks = [walk(way) for way in (1, -1) if trend * way >= 0]
	broken, turned, first, opening = min(walks, key=lambda walked: len(walked[0]))
	if broken:
		row, last = broken[0]
		frappe.throw(f"第 {row.line} 行的余额接不上：前一笔后余 {last}，这一行后余 {row.balance}，和这一行的收支金额对不上。可能少了行，或混了不止一个账户，请重新导出完整的再传")
	add = "请把开始日期往前放一天再导；前面确实没有流水的，在表里最早那一笔的外侧（从早到晚排的放它上面，倒着排的放它下面）加一行，摘要写“期初余额”，余额栏填那之前的余额，新开的户填 0，再传"
	if opening is None and (not first.plain or len(walks) > 1 and (len(walks[0][0]) + len(walks[1][0]) == 1 or walks[0][1] != walks[1][1] and not walks[0][0] + walks[1][0])):
		frappe.throw(f"第 {first.line} 行前面没有余额可比，表上也看不出是收还是支，或看不出这几笔谁先谁后。{add}")
	if opening is None and not start and first.balance == abs(first.moved) and not first.reference_number and sum(row.line == first.line for row in rows) == 1:
		frappe.throw(f"第 {first.line} 行的金额和余额一样，分不清是期初余额还是一笔真收款。是期初的，把摘要改成“期初余额”；是真收款的，{add.partition('没有流水的，')[2]}")
	for row in rows:
		if row.place in turned:
			row.moved = -row.moved


def _plain(text):
	"""号和名只差全半角、空格、大小写的算一样：建行没号的一份写“2495-null”，另一份写“2495-NULL”。手续费那行的号是我们读表时加的后缀，去掉再比。"""
	return re.sub(r"\s", "", unicodedata.normalize("NFKC", text or "")).lower().removesuffix(":fee")


def _apart(old, row):
	"""户名或对方账号，两边都写了又不一样。"""
	return any(old[field] and row[field] and _plain(old[field]) != _plain(row[field]) and not (field == "bank_party_account_number" and _same(old[field], row[field]))
		for field in ("bank_party_name", "bank_party_account_number"))


def _same_deal(old, row):
	"""日期、收支、金额都一样了，还要：两边都有流水号的，号一样；有一边没号的，户名一样（都没写也算）。户名或对方账号写明了不一样的，号一样也不算，
	代发几笔共用一个号。别的一律不算，停下给人看（#5333：看着像就认，会把乙认成丙，漏记一笔还往后推日期）。"""
	field = "reference_number" if old.reference_number and row.reference_number else "bank_party_name"
	return not _apart(old, row) and _plain(old[field]) == _plain(row[field])


def _alike(old, row):
	return (bool(old.reference_number) and _plain(old.reference_number) == _plain(row.reference_number), bool(old.transaction_id) and old.transaction_id == row.id, all((old[field] or "") == row[field] for field in SAME),
		f":bal{row.balance}:" in (old.bizhub_source_key or ""), _plain(old.bank_party_name) == _plain(row.bank_party_name))
