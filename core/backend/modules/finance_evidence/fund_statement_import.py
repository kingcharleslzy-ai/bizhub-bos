"""银行 CSV/Excel 与微信支付、支付宝商户资金明细：把表读成一行一笔，交给账本核和记（三方合议 6.1、6.4“流水及税票”）。

这里只管读表。认账户、逐行核余额、对重复、记账都在账本里（``bizhub_erp.bank_fetch``），和柠檬云拉的走同一套（#5387）。
为什么不直接用官方的两种导入（16.64 实跑，#5213）：不查重复，不逐行核余额，不认 20260104 这种日期。官方 Bank 上的列映射财务岗
读不到，配了也不生效，所以不用：认不出的栏，请他把表上的栏名改成我们认得的。
- 处理中、待结算的不入账；交易订单表、商户结算汇总不当单笔流水。
- 有一格读不懂，整份不收，一笔不建。
"""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.modules.platform.operations.public import SUMMARY_ROW, TableRejected, read_table

from .native_funds import FundsRefused, _ensure_todo, _get_list, money

_HEADER_SCAN = 40
_CENT = Decimal("0.01")
# 整格只写着这些的，不是一笔流水。期初那几种的余额拿来当起点。
_OPENING = re.compile(r"((期初|上[期日月年页]|昨日|年初|月初|承前|承上|结转)(账户)?(余额|结余|结存|金额)|余额(承前|结转)|承前页|期初)[:：]?")
_TOTAL = re.compile(r"(本[页日周月季年期]|当[日月年]|累计)?(合计|小计|总计|累计|共计|发生额)[:：]?|(期末|本[页日月年期]|当前)(余额|结余|结存)[:：]?|过次页")
_NO_NUMBER = re.compile(r"(?i)null|n/?a|无|[0\-/—]+|[\d.]+E\+\d+")   # 等于没有流水号；最后一种是被表格软件改坏的长号
_NOTE = re.compile(r"[（(\[【][^）)\]】]*[）)\]】]\s*$")   # 表头末尾的说明，去掉再认；去掉后重名的不认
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


def parse_statement(content: bytes, *, currency: str) -> dict:
    """规范化一份资金明细：返回逐笔（栏名同柠檬云给的行）、期初余额、未结算行、剔除的汇总说明行和表上写的本方账号。不读账本。"""
    rows = _rows(content)
    start, columns = _header(rows)
    if "balance" not in columns:
        raise StatementRejected(_NO_BALANCE)

    def cell(row: list[str], field: str) -> str:
        position = columns.get(field)
        return str(row[position]).strip() if position is not None and position < len(row) else ""

    lines: list[dict] = []
    openings: list[dict] = []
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
                openings.append({"row": offset, "balance": str(balance)})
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
        clock = re.search(r"(?:^|\D|\d{8})(\d{1,2}):?(\d\d):?(\d\d)?$", re.sub(r"\.\d+$", "", cell(row, "time") or cell(row, "date").partition(when[:4])[2][4:]))
        line = {"row": offset, "transactionDate": when, "transactionTime": f"{int(clock[1]):02d}{clock[2]}{clock[3] or '00'}" if clock else "",
                "sourceTransactionId": "" if _NO_NUMBER.fullmatch(reference) else reference, "direction": "out" if out else "in",
                "amount": str(abs(value)), "currency": currency, "counterpartyName": cell(row, "counterparty") or cell(row, "payee" if out else "payer"),
                "summary": description, "balance": str(balance),
                "plain": plain, "said": f"{flag}{'+' if value > 0 else '-'}"}   # 表上怎么写收支的；写法本身说没说清是收还是支
        if any(word in status_text for word in _FAILED) and not any(word in status_text for word in _PENDING):
            dropped.append({"row": offset, "text": f"{status_text}，未发生"})
            continue
        if "status" in columns and status_text.strip() not in _SETTLED:
            waiting = any(word in status_text for word in _PENDING)
            pending.append({**_view(line), "reason": "处理中或待结算，不入账" if waiting else "状态认不出是否已结算，不入账，请核实"})
            continue
        if not cell(row, "balance"):
            raise refuse("没有余额，核不下去，请重新导出每行都带余额的")
        if line_currency != currency:
            raise refuse(f"的币种是“{line_currency}”，和所选的 {currency} 不同。选错了就在上面改；表上写中文币名的，改成 CNY、USD 这种代码再传")
        # 独立手续费列拆成自己一行，参考号加后缀，手续费分录照原有入口从这一行办。本金那行的后余是扣手续费之前的。
        if value:
            lines.append({**line, "balance": str(balance + abs(fee))})
        if fee:
            lines.append({**line, "sourceTransactionId": line["sourceTransactionId"] and f"{line['sourceTransactionId']}:fee", "direction": "out",
                          "amount": str(abs(fee)), "summary": f"手续费 {description}".strip(), "plain": True, "said": "手续费"})
    own = {cell(row, "own") for row in rows[start + 1:] if _parse_date(cell(row, "date"))} - {""}
    own |= set(re.findall(r"(?<![子款])(?<!对方)(?:账号|账户号码|卡号)[:： \t]*([\d*＊xX• -]{4,})", "\n".join("\t".join(row) for row in rows[:start])))
    return {"lines": lines, "openings": openings, "pending": pending, "dropped": dropped, "own": sorted(own)}


def _view(line: dict, out: bool | None = None) -> dict:
    return {"row": line["row"], "date": line["transactionDate"], "reference": line["sourceTransactionId"], "amount": line["amount"],
            "direction": line["direction"] if out is None else "out" if out else "in", "counterparty": line["counterpartyName"],
            "description": line["summary"], "balance": line["balance"]}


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


async def statement(erp, *, company: str, bank_account: str, currency: str, file_name: str, content: bytes,
                    approved: dict | None = None) -> dict:
    """读表，交账本核：哪几笔是新的、哪几笔记过。带上看过的那份预览 ``approved`` 才记账；账本锁着账户重核一遍，和看过的不一样就不记。"""
    parsed = parse_statement(content, currency=currency.upper())
    lines = parsed["lines"]
    told = await erp.call("bizhub_erp.bank_fetch.book_sheet", company=company, bank_account=bank_account, rows=json.dumps(lines),
                          own=json.dumps(parsed["own"]), openings=json.dumps(parsed["openings"]),
                          **({"approved": json.dumps(approved["fresh"])} if approved else {}))
    views = [_view(line, place in told["out"]) for place, line in enumerate(lines)]
    fresh = set(told["new"])
    return {"action": "fund_statement_import", "company": company, "bank_account": bank_account, "currency": currency.upper(),
            "file_name": file_name, "fresh": told["new"], "open": told["open"], "new": [view for place, view in enumerate(views) if place in fresh],
            "already": [{**view, "reason": "已导入，不重复建流水"} for place, view in enumerate(views) if place not in fresh],
            "pending": parsed["pending"], "dropped": parsed["dropped"]}


async def receipt_claim_check(erp, *, company: str, bank_account: str, currency: str, reference: str,
                              direction: str, amount: Any, user: str = "", record_todo: bool = False) -> dict:
    """回单截图声称的一笔对正式流水和付款单：同号同额就是已记；同号异额（如错回单比已记多 1 元）留待办、不增收付款；
    找不到只作候选核实，不据截图自动建款。"""
    context = await _account_context(erp, company, bank_account, currency)
    value = money(amount).quantize(_CENT)
    reference = str(reference or "").strip()
    if not reference:
        return {"status": "candidate", "reason": "回单没有机构流水号，进候选核实"}
    rows = await erp.list("Bank Transaction", fields=["deposit", "withdrawal"],
                          filters=[["bank_account", "=", context["bank_account"]], ["transaction_id", "=", reference],
                                   ["docstatus", "=", 1]], live=True)
    field = "deposit" if direction == "in" else "withdrawal"
    # 付款单只认本账户科目上同方向的（收款核收款科目和实收额，付款核付款科目和实付额），草稿流水不算已记。
    account_field = "paid_to" if direction == "in" else "paid_from"
    amount_field = "received_amount" if direction == "in" else "paid_amount"
    vouchers = await erp.list("Payment Entry", fields=["name", amount_field],
                              filters=[["company", "=", company], ["docstatus", "=", 1],
                                       [account_field, "=", context["gl_account"]], ["reference_no", "=", reference]],
                              live=True)
    recorded = [money(r.get(field)) for r in rows] + [money(v.get(amount_field)) for v in vouchers]
    if value in recorded:
        return {"status": "recorded", "reason": "与已记一笔同号同额，只记一次"}
    if recorded:
        reason = f"回单金额 {value} 与已记 {'、'.join(str(x) for x in sorted(set(recorded)))} 不符，留待办核实，不增收付款"
        todo = None
        if record_todo:
            todo = await _ensure_todo(erp, key=f"receipt-claim:{context['bank_account']}:{reference}", user=user,
                                      doctype="Bank Account", name=context["bank_account"], description=reason)
        return {"status": "amount_mismatch", "reason": reason, "todo": todo}
    return {"status": "candidate", "reason": "正式流水和付款单都没有这一笔，进候选核实"}
