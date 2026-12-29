"""银行 CSV/Excel 与微信支付、支付宝商户资金明细：规范化预览、按余额逐行核、防重导入（三方合议 6.1、6.4“流水及税票”）。

为什么不直接用官方的两种导入（16.64 实跑，#5213）：不查重复，不逐行核余额，不认 20260104 这种日期。
这里沿用同一个 Bank Transaction 契约（字段、提交、对账工具都不变）。官方 Bank 上的列映射财务岗读不到，配了也不生效，
所以不用：认不出的栏，请他把表上的栏名改成我们认得的。
- 先选定资金账户和币种；表上写着本方账号、账本这个户也填了账号的，对不上就不收。处理中、待结算的不入账；
  交易订单表、商户结算汇总不当单笔流水。
- “余额”逐行核：上一行余额加减这一行等于这一行余额。有一行接不上、有一格读不懂，整份不收，一笔不建。
- 防重只认自己导过的：来源键里有这一笔的全部内容和余额。日期范围里账上有一笔不是这样来的（手工记的、搬来的、
  旧版导的），或者有一笔在这份表里找不到，就整份停下，说清是哪天哪笔、从哪天导起；不猜“像不像同一笔”，
  猜错了不是漏记就是重复记。
- 已有回单记成的付款单只预选，须本人确认后在官方对账工具逐笔核销。
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.modules.platform.operations.public import SUMMARY_ROW, TableRejected, read_table

from .native_funds import FundsRefused, _ensure_todo, _get_list, _need, money

_HEADER_SCAN = 40
_CENT = Decimal("0.01")
# 整格只写着这些的，不是一笔流水。期初那几种的余额拿来当起点。
_OPENING = re.compile(r"((期初|上[期日月年页]|昨日|年初|月初|承前|承上|结转)(账户)?(余额|结余|结存|金额)|余额(承前|结转)|承前页|期初)[:：]?")
_TOTAL = re.compile(r"(本[页日周月季年期]|当[日月年]|累计)?(合计|小计|总计|累计|共计|发生额)[:：]?|(期末|本[页日月年期]|当前)(余额|结余|结存)[:：]?|过次页")
_NO_NUMBER = re.compile(r"(?i)null|n/?a|无|[0\-/—]+|[\d.]+E\+\d+")   # 等于没有流水号；最后一种是被表格软件改坏的长号
_NOTE = re.compile(r"[（(\[【][^）)\]】]*[）)\]】]\s*$")   # 表头末尾的说明，去掉再认；去掉后重名的不认
_KEY = re.compile(r"bizhub:bank_txn:([0-9a-f]{32}:bal-?\d+\.\d\d):(\d+)")   # 自己导过、带余额的来源键
# 规范字段 → 常见表头（去空白、去括号单位后比较），写在前面的先认。
COLUMNS = {
    "date": ("交易日期", "交易日", "记账日期", "日期", "交易时间", "记账时间", "发生时间", "入账时间", "date", "transactiondate"),
    "time": ("交易时间", "记账时间", "入账时间", "发生时间", "时间"),   # 日期另成一栏时，拿它定同一天的先后
    "reference": ("资金流水单号", "账务流水号", "交易流水号", "银行流水号", "账户明细编号-交易流水号", "核心流水号",
                  "柜员交易号", "流水号", "支付宝流水号", "交易参考号", "凭证号", "transactionid", "referencenumber"),
    "deposit": ("贷方发生额", "收入金额", "收入", "贷方金额", "deposit"),
    "withdrawal": ("借方发生额", "支出金额", "支出", "借方金额", "withdrawal"),
    "amount": ("收支金额", "交易金额", "发生额", "金额", "amount"),
    "direction": ("收支类型", "收/支", "收支", "借贷标志", "借贷方向"),
    "fee": ("手续费", "服务费", "fee"),
    "status": ("交易状态", "处理状态", "结算状态", "状态", "status"),
    "counterparty": ("对方户名", "对方名称", "对方账号名称", "对方账户名称", "收(付)方名称", "对方账户", "对方账号",
                     "交易对方", "partyname"),
    "payer": ("付款人名称", "付款人姓名"), "payee": ("收款人名称", "收款人姓名"),   # 中行不写“对方”，按收支取其中一个
    "description": ("摘要", "用途", "附言", "业务名称", "业务类型", "备注", "商品名称", "description"),
    "currency": ("币种", "currency"),
    "balance": ("余额", "账户余额", "本次余额", "交易后余额", "账户结余", "联机余额", "balance"),
    "own": ("本方账号", "客户账号", "交易账号", "查询账号", "我方账号"),   # 这份表自己是哪个户的
}
_OUT, _IN = ("支", "借", "出", "付", "转出", "D"), ("收", "贷", "入", "存", "转入", "C")   # 收支标志明写的开头
_KEPT = "。整份没导，账上没动"
_NO_BALANCE = ("这份表没有“余额”一栏，核不出有没有漏行、收支有没有记反。表上有、只是叫别的名字的，把那一栏的栏名改成“余额”再传。没有的，"
               "在网银电脑版换“账户明细”或“对账单”再导一份带余额的；微信导“资金账单”，支付宝导“账务明细”；都没有的，"
               "请开户行发一份带余额的电子对账单。等的时候收款、付款照平常记" + _KEPT)
_ADD_OPENING = ("。请把开始日期往前放一天再导；前面确实没有流水的，在表里最早那一笔的外侧（从早到晚排的放它上面，倒着排的放它下面）"
                "加一行，摘要写“期初余额”，余额栏填那之前的余额，新开的户填 0，再传")
_PENDING = ("处理中", "待结算", "未结算", "等待", "进行中", "未到账", "待入账", "processing", "pending")
_FAILED = ("失败", "关闭", "已撤销", "撤销", "failed", "closed")
# 有状态列时只认明确成功的状态入账；认不出的不当成功（合议 6.4：处理中不入账，宁可留待核实）。
_SETTLED = frozenset({"交易成功", "成功", "已完成", "已结算", "已入账", "已到账", "支付成功", "success", "completed",
                      "settled"})   # 整格精确相等才算，“交易成功（尚未清算）”“unsettled”都不算
# 交易订单表、结算汇总的特征表头：有它们却没有资金流水号就不是资金明细。
_ORDER_TABLE = ("商户订单号", "微信订单号", "交易单号", "订单号")
_SETTLEMENT_TABLE = ("结算周期", "结算金额", "应结订单金额", "结算批次")


class StatementRejected(FundsRefused):
    """整份文件不能当资金明细导入（订单表、汇总表、读不出表头）。"""


@dataclass(frozen=True)
class Line:
    row: int
    date: str
    reference: str
    direction: str          # in / out
    amount: Decimal
    currency: str
    counterparty: str
    description: str
    kind: str = "normal"    # normal / fee
    balance: str = ""       # 这一行之后的余额

    @property
    def text(self) -> str:
        return f"{self.date} {'收入' if self.direction == 'in' else '支出'} {self.amount} {self.counterparty or self.description}".strip()

    def view(self) -> dict:
        return {"row": self.row, "date": self.date, "reference": self.reference, "direction": self.direction,
                "amount": str(self.amount), "currency": self.currency, "counterparty": self.counterparty,
                "description": self.description, "kind": self.kind, "balance": self.balance}


def _norm(text: Any) -> str:
    return re.sub(r"[\s（）()【】\[\]元:：+\-]|人民币", "", str(text or "")).lower()


def _rows(content: bytes) -> list[list[str]]:
    try:
        return read_table(content, only_sheet=True)
    except TableRejected as exc:
        raise StatementRejected(str(exc)) from exc


def _columns(row: list[str]) -> dict[str, int]:
    cells, short = [_norm(cell) for cell in row], [_norm(_NOTE.sub("", cell)) for cell in row]
    found: dict[str, int] = {}
    for field, names in COLUMNS.items():
        for name in map(_norm, names):
            hits = [i for i, cell in enumerate(cells) if cell == name] or [i for i, cell in enumerate(short) if cell == name]
            if field not in found and hits and hits[0] not in found.values() and (len(hits) == 1 or cells[hits[0]] == name):
                found[field] = hits[0]
    balances = [i for i, cell in enumerate(cells) if re.search("余额|结余", cell)]
    if "balance" not in found and len(balances) == 1:
        found["balance"] = balances[0]
    if "own" not in found and cells.count("账号") == 1 and any("方" in cell and "账" in cell for cell in cells):
        found["own"] = cells.index("账号")   # 另有对方账号栏时，“账号”才是自己的
    return found


def _header(rows: list[list[str]]) -> tuple[int, dict[str, int]]:
    for index, row in enumerate(rows[:_HEADER_SCAN]):
        found = _columns(row)
        if "date" in found and ("amount" in found or {"deposit", "withdrawal"} <= found.keys()):
            raw = {_norm(cell) for cell in row}
            if "reference" not in found and {_norm(t) for t in _ORDER_TABLE} & raw:
                raise StatementRejected("这是交易订单表，不是资金账户明细，请导出资金账单")
            if {_norm(t) for t in _SETTLEMENT_TABLE} & raw and "reference" not in found:
                raise StatementRejected("这是商户结算汇总，不是逐笔资金流水")
            return index, found
    likely = max(rows[:_HEADER_SCAN], key=lambda row: sum(map(bool, row)), default=[])
    raise StatementRejected("没认出日期和收支金额是哪几栏。请在表里把栏名改成“日期”“收入”“支出”“余额”再传；收支合在一栏的改成“金额”，"
                            f"支出写成负数。这份表现在的栏名：{'、'.join(filter(None, likely[:30])) or '没找到'}{_KEPT}")


def _parse_date(text: str) -> str:
    match = re.match(r"\s*(\d{4})\D?(\d{1,2})\D?(\d{1,2})", str(text or ""))   # 只认年在前的
    if not match:
        return ""
    try:
        return date(*(int(p) for p in match.groups())).isoformat()
    except ValueError:
        return ""


def _amount(text: str) -> Decimal | None:
    cleaned = re.sub(r"[¥￥,\s元]", "", str(text or ""))
    if not cleaned.strip("-—/"):   # 空的那一侧，有的银行画一横
        return Decimal("0.00")
    try:
        value = Decimal(cleaned)
        if not value.is_finite() or (value and value.adjusted() > 14):
            return None
        return value.quantize(_CENT)
    except (InvalidOperation, ValueError):
        return None


@dataclass(frozen=True)
class _Step:
    row: int
    balance: Decimal
    lines: list[Line]       # 空的是期初行
    said: str = ""          # 表上怎么写收支的：哪一栏、什么标志、正数还是负数
    plain: bool = False     # 这种写法明说了收还是支
    at: str = ""            # 日期，表上有时间的带时间


def parse_statement(file_name: str, content: bytes, *, currency: str) -> dict:
    """规范化一份资金明细：返回逐行的余额和收支、未结算行、剔除的汇总说明行和表上写的本方账号。不读账本。"""
    rows = _rows(content)
    start, columns = _header(rows)
    if "balance" not in columns:
        raise StatementRejected(_NO_BALANCE)

    def cell(row: list[str], field: str) -> str:
        position = columns.get(field)
        return str(row[position]).strip() if position is not None and position < len(row) else ""

    steps: list[_Step] = []
    pending, dropped = [], []
    # 只有一栏金额又没有收支标志：见过负数，正数才算明写了收入。
    signed_column = any((_amount(cell(row, "amount")) or 0) < 0 for row in rows[start + 1:])
    minus_out = "withdrawal" in columns and bool(re.search(r"[（(\[].*-", str(rows[start][columns["withdrawal"]])))   # “支出（-元）”
    for offset, row in enumerate(rows[start + 1:], start=start + 2):
        words = [str(c).strip() for c in row if str(c).strip()]
        if not words:
            continue

        def refuse(reason: str) -> StatementRejected:
            return StatementRejected(f"第 {offset} 行{reason}{_KEPT}")
        opening = any(map(_OPENING.fullmatch, words))
        amounts = [cell(row, field) for field in ("deposit", "withdrawal", "amount", "fee")]
        when = _parse_date(cell(row, "date"))
        if opening or any(map(_TOTAL.fullmatch, words)) or not when and (
                SUMMARY_ROW.match(words[0]) or not any([*amounts, cell(row, "balance")])):
            if opening and cell(row, "balance").strip("-—/") and (balance := _amount(cell(row, "balance"))) is not None:
                steps.append(_Step(offset, balance, []))
            dropped.append({"row": offset, "text": " ".join(words)[:40]})
            continue
        if not when:
            raise refuse(f"的日期认不出：{cell(row, 'date')[:20] or '空的'}。请改成 2026-05-01 这种写法再传；不是流水的，把这一行删掉")
        deposit, withdrawal, signed, fee = map(_amount, amounts)
        balance = _amount(cell(row, "balance"))
        if None in (deposit, withdrawal, signed, fee, balance):
            raise refuse("的金额或余额不是数字，请在表里改好再传")
        if deposit and withdrawal:
            raise refuse("收入、支出两栏都有金额，请核对")
        value = deposit or withdrawal or signed
        if not value and not fee:
            raise refuse("没读到金额，请在表里补上再传；不是流水的，把这一行删掉")
        flag = "收" if deposit else "支" if withdrawal else cell(row, "direction").upper()
        out = flag.startswith(_OUT) or not flag and value < 0
        plain = not value or value > 0 and (out or flag.startswith(_IN) or not flag and (signed_column or amounts[2].startswith("+"))) \
            or value < 0 and (not flag or bool(withdrawal) and minus_out)
        status_text = cell(row, "status").lower()
        line_currency = re.sub("^(人民币|RMB).*", "CNY", cell(row, "currency").upper()) or currency
        description, reference = cell(row, "description"), cell(row, "reference")[:140]
        line = Line(offset, when, "" if _NO_NUMBER.fullmatch(reference) else reference, "out" if out or not value else "in", abs(value),
                    line_currency, cell(row, "counterparty") or cell(row, "payee" if out else "payer"), description,
                    kind="fee" if "手续费" in description or "服务费" in description else "normal", balance=str(balance + 0))
        if any(word in status_text for word in _FAILED) and not any(word in status_text for word in _PENDING):
            dropped.append({"row": offset, "text": f"{status_text}，未发生"})
            continue
        if "status" in columns and status_text.strip() not in _SETTLED:
            waiting = any(word in status_text for word in _PENDING)
            pending.append({**line.view(), "reason": "处理中或待结算，不入账" if waiting else "状态认不出是否已结算，不入账，请核实"})
            continue
        if not cell(row, "balance"):
            raise refuse("没有余额，核不下去，请重新导出每行都带余额的")
        if line_currency != currency:
            raise refuse(f"的币种是“{line_currency}”，和所选的 {currency} 不同。选错了就在上面改；表上写中文币名的，改成 CNY、USD 这种代码再传")
        # 独立手续费列拆成自己一行，参考号加后缀，手续费分录照原有入口从这一行办。
        fees = [replace(line, reference=f"{line.reference}:fee" if line.reference else "", direction="out", amount=abs(fee),
                        kind="fee", description=f"手续费 {description}".strip())] if fee else []
        clock = re.search(r"(?:^|\D|\d{8})(\d{1,2}):?(\d\d):?(\d\d)?$", re.sub(r"\.\d+$", "", cell(row, "time") or cell(row, "date").partition(when[:4])[2][4:]))
        steps.append(_Step(offset, balance, [*([line] if value else []), *fees],
                           f"{flag}{'+' if value > 0 else '-'}" if value else "只有手续费", plain, when + (
                               f" {int(clock[1]):02d}{clock[2]}{clock[3] or '00'}" if clock else "")))
    own = {cell(row, "own") for row in rows[start + 1:] if _parse_date(cell(row, "date"))} - {""}
    own |= set(re.findall(r"(?<![子款])(?<!对方)(?:账号|账户号码|卡号)[:： \t]*([\d*＊xX• -]{4,})", "\n".join("\t".join(row) for row in rows[:start])))
    return {"steps": steps, "pending": pending, "dropped": dropped, "own": sorted(own)}


def _follow(order: list[_Step]) -> tuple[list[Line], list[tuple]]:
    """按这个先后一行一行核：返回收支核定的明细，和接不上的那几处。"""
    order = [step for i, step in enumerate(order) if step.lines or not i]   # 期初行只在最前面当起点，翻页时中间那种“承前页”不管
    lines, broken = list(order[0].lines) if order else [], []
    ways: dict[str, str] = {}
    for before, step in zip(order, order[1:]):
        turned = [replace(step.lines[0], direction="in" if step.lines[0].direction == "out" else "out"), *step.lines[1:]]
        moved = next((way for way in ((step.lines,) if step.plain else (step.lines, turned))
                      if step.balance - before.balance == sum(
                          (line.amount if line.direction == "in" else -line.amount for line in way), Decimal(0))), None)
        if moved is None or ways.setdefault(step.said, moved[0].direction) != moved[0].direction:
            broken.append((step.row, before.balance, step.balance))
        lines += moved or []
    return lines, broken


def _walk(steps: list[_Step], start: Decimal | None = None) -> list[Line]:
    """照表里的“余额”逐行走，返回收支核定的明细，从早到晚。少了行、混了两个账户，都会在某一行断开，整份不收。
    表上明说收还是支的，余额得和它一致；没明说的由余额定，同一种写法前后得一致。最早那一行前面没有余额可比，表上得明说。
    先后看日期和时间多数是往后还是往前；全是同一天又没有时间的看期初行在哪头，再看哪头接得上 ``start``（账上导过的最后一天
    剩多少）；还看不出的两头都试，分不清就不收：几笔正好互相抵掉时，倒过来也接得上，中间少一笔就看不出来。"""
    moments = [step.at for step in steps if step.lines]
    pairs = [(a, b) if len(a) == len(b) else (a[:10], b[:10]) for a, b in zip(moments, moments[1:])]
    trend = sum((b > a) - (b < a) for a, b in pairs)
    if steps and not (steps[0].lines and steps[-1].lines):
        end = -1 if steps[0].lines else 1   # 期初行在哪头，哪头就是最早
        if trend * end < 0 and (steps[0].lines or steps[-1].lines):
            raise StatementRejected(f"期初余额那一行放反了，请把它挪到最早那一笔的旁边再传{_KEPT}")
        trend = trend or end
    if not trend and start is not None and steps:
        opens = [step.balance == start + sum((line.amount if line.direction == "in" else -line.amount for line in step.lines), Decimal(0))
                 for step in (steps[0], steps[-1])]
        trend = opens[0] - opens[1]
    walked = [(order, *_follow(order)) for order, fits in ((steps, trend >= 0), (steps[::-1], trend <= 0)) if fits]
    order, lines, broken = min(walked, key=lambda way: len(way[2]))
    if broken:
        row, before, after = broken[0]
        raise StatementRejected(f"第 {row} 行的余额接不上：前一笔后余 {before}，这一行后余 {after}，和这一行的收支金额对不上。可能少了行，"
                                f"或混了不止一个账户，请重新导出完整的再传{_KEPT}")
    first = order[0] if order else None
    if not first or not first.lines:
        return lines
    said = [{line.row: line.direction for line in way[1]} for way in walked]
    if not first.plain or len(walked) > 1 and (len(walked[0][2]) + len(walked[1][2]) == 1 or said[0] != said[1] and not walked[0][2] and not walked[1][2]):
        raise StatementRejected(f"第 {first.row} 行前面没有余额可比，表上也看不出是收还是支，或看不出这几笔谁先谁后{_ADD_OPENING}{_KEPT}")
    if first.balance == first.lines[0].amount and not first.lines[0].reference:
        raise StatementRejected(f"第 {first.row} 行的金额和余额一样，分不清是期初余额还是一笔真收款。是期初的，把摘要改成“期初余额”；"
                                f"是真收款的，在它外侧（从早到晚排的放上面，倒着排的放下面）加一行，摘要写“期初余额”，余额填 0，再传{_KEPT}")
    return lines


async def _account_context(erp, company: str, bank_account: str, currency: str) -> dict:
    rows = await _get_list(erp, "Bank Account", fields=["name", "account", "company", "is_company_account",
                                                        "disabled", "bank_account_no"],
                           filters=[["name", "=", bank_account]], limit=1)
    bank = rows[0] if rows else None
    if not bank or bank.get("company") != company or not bank.get("is_company_account") or bank.get("disabled") \
            or not bank.get("account"):
        raise FundsRefused("先选本公司启用的资金账户")
    account = (await _get_list(erp, "Account", fields=["name", "account_currency", "account_type"],
                               filters=[["name", "=", bank["account"]]], limit=1) or [{}])[0]
    if str(account.get("account_currency") or "").upper() != currency.upper():
        raise FundsRefused(f"所选币种 {currency} 与资金账户科目币种 {account.get('account_currency')} 不同")
    return {"bank_account": bank["name"], "gl_account": bank["account"], "account_no": str(bank.get("bank_account_no") or "")}


def _same_account(one: str, other: str) -> bool:
    """两个账号是不是同一个：星号遮住的按露出来的头尾比，只填了末几位的按末几位比。"""
    def ends(text: str) -> tuple[str, str]:
        parts = re.split(r"[*＊xX•]+", re.sub(r"[\s-]", "", text))
        return ("", parts[0]) if len(parts) == 1 and len(parts[0]) < 8 else (parts[0], parts[-1])
    (head, tail), (head2, tail2) = ends(one), ends(other)
    return (head.startswith(head2) or head2.startswith(head)) and (tail.endswith(tail2) or tail2.endswith(tail))


async def _last_balance(erp, bank_account: str, steps: list[_Step]) -> Decimal | None:
    """这份表之前，账上自己导过的最后一天剩多少。一天里各笔的先后没存，但前一笔的后余就是后一笔的前余，配完剩下的那个就是日终。"""
    days = [line.date for step in steps for line in step.lines]
    rows = await erp.list("Bank Transaction", fields=["date", "deposit", "withdrawal", "bizhub_source_key"], filters=[
        ["bank_account", "=", bank_account], ["date", "<", min(days)], ["docstatus", "=", 1]],
        order_by="date desc", limit_page_length=500, live=True) if days else []
    last: set[Decimal] = set()
    for day in sorted({row["date"] for row in rows}, reverse=True):
        before, after = Counter(), Counter()
        for row in (row for row in rows if row["date"] == day):
            if not (match := _KEY.fullmatch(str(row.get("bizhub_source_key") or ""))):
                return None
            balance = Decimal(match[1].partition(":bal")[2])
            after[balance] += 1
            before[(balance - money(row.get("deposit")) + money(row.get("withdrawal"))).quantize(_CENT)] += 1
        last = last or set(after)
        if left := list((after - before).elements()):
            return left[0] if len(left) == 1 and left[0] in last else None
    return None   # 那天收支正好抵平，回到了头一天的日终，所以往前接着找；找不到就不猜


def _next_day(text: str) -> str:
    return (date.fromisoformat(text[:10]) + timedelta(days=1)).isoformat()


async def _booked_keys(erp, bank_account: str, lines: list[Line], keys: list[str]) -> Counter[str]:
    """账上这段日期里自己导过的，按来源键去掉序号数笔数。有一笔不是自己导的，或在这份表里找不到，就整份停下。
    作废的不算，只是它的来源键还占着，返回里用“键 used”记到第几号了，补导时接着往后编。"""
    if not lines:
        return Counter()
    span = [min(line.date for line in lines), max(line.date for line in lines)]
    rows = await erp.list("Bank Transaction", fields=["name", "date", "deposit", "withdrawal", "bank_party_name", "description",
                                                      "bizhub_source_key", "docstatus"],
                          filters=[["bank_account", "=", bank_account], ["date", "between", span]], live=True)
    found: Counter[str] = Counter()
    wanted, foreign, missing = Counter(keys), [], []
    for row in rows:
        text = Line(0, str(row["date"])[:10], "", "in" if money(row.get("deposit")) else "out",
                    (money(row.get("deposit")) or money(row.get("withdrawal"))).quantize(_CENT), "",
                    str(row.get("bank_party_name") or ""), str(row.get("description") or "")[:40]).text
        match = _KEY.fullmatch(str(row.get("bizhub_source_key") or ""))
        if match:
            found[f"{match[1]} used"] = max(found[f"{match[1]} used"], int(match[2]))
        if row.get("docstatus") == 2:
            continue
        if not match or row.get("docstatus") != 1:
            foreign.append(text)
            continue
        found[match[1]] += 1
        if found[match[1]] > wanted[match[1]]:
            missing.append(text)
    if foreign:
        after = _next_day(max(foreign))
        raise StatementRejected(f"账上这段日期里有 {len(foreign)} 笔不是从流水表导进来的（最后一笔：{max(foreign)}），分不清和表里哪笔是同一笔。"
                                f"请从 {after} 起重新导出一份再传；{after} 以前的照账上的为准，缺的手工补{_KEPT}")
    if missing:
        after = _next_day(max(str(row["date"]) for row in rows))
        raise StatementRejected(f"账上导过的“{min(missing)}”在这份表里找不到一样的。请用上次那种明细，把 {min(missing)[:10]} 起每天都导全再传，银行分成几页的先拼成一张；"
                                f"换了别的明细格式的，从 {after} 起导，以前的照账上的为准，缺的手工补{_KEPT}")
    return found


async def _vouchers(erp, company: str, gl_account: str, line: Line) -> list[str]:
    """已由回单截图记成的付款单（同参考号、同资金科目、同方向同额）：导入流水后只预选它核销，不另记收付款。"""
    if not line.reference:
        return []
    field = "paid_to" if line.direction == "in" else "paid_from"
    amount_field = "received_amount" if line.direction == "in" else "paid_amount"
    rows = await erp.list("Payment Entry", fields=["name", amount_field],
                          filters=[["company", "=", company], ["docstatus", "=", 1], [field, "=", gl_account],
                                   ["reference_no", "=", line.reference]], live=True)
    return [row["name"] for row in rows if money(row.get(amount_field)) == line.amount]


def _source_key(bank_account: str, line: Line) -> str:
    """一笔流水的全部内容加这一行的余额；完全一样的几笔另在后面编号。"""
    content = (bank_account, line.date, line.direction, str(line.amount), line.reference, line.counterparty, line.description)
    return f"{hashlib.sha256(chr(10).join(content).encode()).hexdigest()[:32]}:bal{line.balance}"


async def statement_preview(erp, *, company: str, bank_account: str, currency: str, file_name: str,
                            content: bytes) -> dict:
    context = await _account_context(erp, company, bank_account, currency)
    parsed = parse_statement(file_name, content, currency=currency.upper())
    if context["account_no"] and (wrong := [no for no in parsed["own"] if not _same_account(no, context["account_no"])]):
        raise StatementRejected(f"表上的账号是 {wrong[0].strip()}，所选账户填的是 {context['account_no']}，对不上。选错了就在上面换一个账户；"
                                f"没选错的，点“改账号”把账户的账号改对再传{_KEPT}")
    lines = _walk(parsed["steps"], await _last_balance(erp, context["bank_account"], parsed["steps"]))
    keys = [_source_key(context["bank_account"], line) for line in lines]
    booked = await _booked_keys(erp, context["bank_account"], lines, keys)
    new, already = [], []
    fresh: set[str] = set()   # 有新流水的日子
    for line, key in zip(lines, keys):
        if booked[key] > 0:
            # 同一天里导过的总在前头：反过来，说明账上那笔是内容、余额碰巧全一样的另一笔，或者那天是从中间导起的。
            if line.date in fresh:
                raise StatementRejected(f"{line.date} 这天账上只导过一部分，和这份表接不上。请从 {_next_day(line.date)} 起重新导出一份再传，"
                                        f"{line.date} 缺的手工补{_KEPT}")
            booked[key] -= 1
            already.append({**line.view(), "reason": "已导入，不重复建流水"})
            continue
        if not booked[f"{key} used"]:   # 作废过的补回来不算新的
            fresh.add(line.date)
        booked[f"{key} used"] = number = booked[f"{key} used"] + 1
        vouchers = await _vouchers(erp, company, context["gl_account"], line)
        new.append({**line.view(), "key": f"bizhub:bank_txn:{key}:{number}",
                    "preselected": vouchers[0] if len(vouchers) == 1 else None, "voucher_candidates": vouchers})
    return {"action": "fund_statement_import", "company": company, "bank_account": context["bank_account"],
            "currency": currency.upper(), "file_name": file_name, "new": new, "already": already,
            "pending": parsed["pending"], "dropped": parsed["dropped"]}


async def statement_apply(erp, preview: dict, *, user: str) -> dict:
    """逐行建官方 Bank Transaction 并提交。调用方持锁并刚重算过预览；来源键在账本里唯一，断在一半时再导一次就补齐。
    预选的付款单不在这里核销：本人确认后在官方对账工具逐笔核（native_funds 已有的 reconcile_vouchers 路径）。"""
    await _need(erp, "Bank Transaction", "create", "submit")
    created = []
    for line in preview["new"]:
        amount = float(Decimal(line["amount"]))
        doc = await erp.insert("Bank Transaction", {
            "date": line["date"], "bank_account": preview["bank_account"], "company": preview["company"],
            "currency": preview["currency"], "deposit": amount if line["direction"] == "in" else 0,
            "withdrawal": amount if line["direction"] == "out" else 0, "description": line["description"][:500],
            "reference_number": line["reference"], "transaction_id": line["reference"],
            "bank_party_name": line["counterparty"][:140], "bizhub_source_key": line["key"], "docstatus": 1})
        created.append(doc["name"])
    return {"status": "recorded", "created": created,
            "preselected": [{"reference": line["reference"], "voucher": line["preselected"]}
                            for line in preview["new"] if line.get("preselected")]}


async def receipt_claim_check(erp, *, company: str, bank_account: str, currency: str, reference: str,
                              direction: str, amount: Any, user: str = "", record_todo: bool = False) -> dict:
    """回单截图声称的一笔对正式流水和付款单：同号同额就是已记；同号异额（如错回单比已记多 1 元）留待办、不增收付款；
    找不到只作候选核实，不据截图自动建款。"""
    context = await _account_context(erp, company, bank_account, currency)
    value = money(amount).quantize(_CENT)
    line = Line(0, "", str(reference or "").strip(), direction, value, currency.upper(), "", "")
    if not line.reference:
        return {"status": "candidate", "reason": "回单没有机构流水号，进候选核实"}
    rows = await erp.list("Bank Transaction", fields=["deposit", "withdrawal"],
                          filters=[["bank_account", "=", context["bank_account"]], ["transaction_id", "=", line.reference],
                                   ["docstatus", "=", 1]], live=True)
    field = "deposit" if direction == "in" else "withdrawal"
    # 付款单只认本账户科目上同方向的（收款核收款科目和实收额，付款核付款科目和实付额），草稿流水不算已记。
    account_field = "paid_to" if direction == "in" else "paid_from"
    amount_field = "received_amount" if direction == "in" else "paid_amount"
    vouchers = await erp.list("Payment Entry", fields=["name", amount_field],
                              filters=[["company", "=", company], ["docstatus", "=", 1],
                                       [account_field, "=", context["gl_account"]], ["reference_no", "=", line.reference]],
                              live=True)
    recorded = [money(r.get(field)) for r in rows] + [money(v.get(amount_field)) for v in vouchers]
    if value in recorded:
        return {"status": "recorded", "reason": "与已记一笔同号同额，只记一次"}
    if recorded:
        reason = f"回单金额 {value} 与已记 {'、'.join(str(x) for x in sorted(set(recorded)))} 不符，留待办核实，不增收付款"
        todo = None
        if record_todo:
            todo = await _ensure_todo(erp, key=f"receipt-claim:{context['bank_account']}:{line.reference}", user=user,
                                      doctype="Bank Account", name=context["bank_account"], description=reason)
        return {"status": "amount_mismatch", "reason": reason, "todo": todo}
    return {"status": "candidate", "reason": "正式流水和付款单都没有这一笔，进候选核实"}
