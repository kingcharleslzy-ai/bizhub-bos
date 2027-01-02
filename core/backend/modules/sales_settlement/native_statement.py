"""客户、供应商发来的对账单：逐行和账上的应收应付、收付款核，对得上归档，对不上出一张待办写到哪天哪行。任何情况都不改账。

为什么另写一段（#4807 第四步）：``read_customer_statement_context`` 按“客户＋规格”认同一笔，要先有这家的表头和规格写法，只核客户、
只核发货。新公司什么都没配，对账单也有供应商发来的，所以这里按钱核：同一笔先认单号，再认金额相同、日期最近的；几行合成一张、
一张拆成几行的按合计认。读表格仍用同一个 ``read_statement_sheet``。"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.modules.master_data.public import normalize_identity
from backend.modules.platform.agent_runtime.public import (
    MASTER_DATA_ROOT_FIELDS, extend_object_schema, record_spec, strict_object_schema,
)

from backend.modules.trade_core.public import statement_sum_matches

from .statement_reconciliation import read_statement_sheet, statement_source

WINDOW = timedelta(days=15)  # 对方按收到货那天写、我们按发出那天记，隔半个月以内都算可能是同一笔
_SHOWN = 30
# 通用中文表头的叫法，新公司不用自己配；客户的对账单，企业登记了自己的版式（``policy.statement_layouts``）先用企业的。
GENERAL_LAYOUT = {
    "name": "通用中文对账单", "required": ("date", "amount"), "customer_from_sheet": True, "carry_date": True, "any_year": True,
    "columns": {
        "date": ("日期", "单据日期", "业务日期", "发货日期", "送货日期", "出货日期", "出库日期", "销售日期", "收货日期", "入库日期", "采购日期", "交货日期", "开单日期", "制单日期", "记账日期", "时间"),
        "spec": ("规格", "规格型号", "型号"),
        "quantity": ("数量", "发货数量", "送货数量", "出库数量", "实发数量", "收货数量", "入库数量"),
        "unit_price": ("单价", "含税单价", "价格"),
        "amount": ("金额", "总金额", "合计金额", "含税金额", "价税合计", "货款", "货款金额", "应收货款", "应付货款", "销售金额", "采购金额", "发货金额", "应收", "应收金额", "应付", "应付金额", "本期应收", "本期应付"),
        "balance": ("欠款", "余额", "结余", "未收", "未收款", "未收金额", "未付", "未付款", "未付金额", "应收余额", "应付余额", "期末余额", "累计欠款"),
    },
    "summary_labels": ("小计", "累计", "合计", "总计", "期初", "上期结余", "上期欠款", "承前页", "结转"),
}


def account_statement_spec():
    text, number = {"type": ["string", "null"]}, {"type": ["number", "null"]}

    def enrich(_spec, schema):
        extend_object_schema(schema, MASTER_DATA_ROOT_FIELDS)  # 人在卡上挑对方时要清掉的编号
        schema["properties"]["owner_context"] = {"type": "object"}
        return schema

    spec = record_spec(
        "account_statement", agents=("generic-reader", "trade-ledger-agent"), owner=None, effect="context", compiler="account_statement", context=(),
        identity=("customer_name", "supplier_name"), owner_schema_enricher=enrich, owner_case_context_reader=read_account_statement,
        risks=("source_required_field_missing", "source_text_conflict", "master_data_ambiguous", "owner_lifecycle_conflict"),
        description="客户或供应商发来的对账单、往来明细；只核对，不改账，里面的发货、收款行都不是新交易",
        facts=strict_object_schema({
            "customer_name": {**text, "description": "和客户对的（我们卖给他的货）写客户名称，照原件，不写本公司；和供应商对的留空"},
            "customer_code": {**text, "description": "客户在账上的档名（Customer 的 name），查到才写"},
            "supplier_name": {**text, "description": "和供应商对的（我们买他的货）写供应商名称，照原件，不写本公司；和客户对的留空"},
            "supplier_code": {**text, "description": "供应商在账上的档名（Supplier 的 name），查到才写"},
            "statement_date": {**text, "description": "对账截止日，写成 YYYY-MM-DD；没写留空"},
            "ending_balance": {**number, "description": "对账单最后写明的还欠多少（欠款、余额、累计未付）；只写了本期合计、本期已付的留空，不要自己算"},
            "lines": {"type": "array", "description": "图片、PDF、正文及另查原表的独立明细逐行照抄，有余额也交齐。不抄小计、合计、期初和本批 source_sheets 已含的行。分不清是否重复就 review", "items": strict_object_schema({
                "date": {**text, "description": "这一行的日期，写成 YYYY-MM-DD"}, "number": {**text, "description": "这一行的单号"},
                "item": {**text, "description": "品名规格"}, "quantity": number,
                "amount": {**number, "description": "货款金额；退货写负数，收付款行留空"},
                "paid": {**number, "description": "这一行收了（付了）多少钱；没有留空"}})},
        }),
    )
    # 一封信可以有两家的表。复用看原件时的部件和页签，只描述这次核哪份，不是账本栏位。
    extend_object_schema(spec.facts_schema, {
        "attachment_refs": {"type": "array", "default": [], "items": {"type": "string"}, "description": "外查原件的 File:名称，明细仍交 lines"},
        "source_sheets": {"type": "array", "default": [], "description": "本批交程序核的原表逐页列出 part_ref 和 sheet，未选填空列表，不会自动核其他附件",
            "items": strict_object_schema({"part_ref": {"type": "string"}, "sheet": {"type": "string"}})}})
    return spec


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _role(payload: dict[str, Any]) -> str:
    return "supplier" if payload.get("supplier_code") or payload.get("supplier_name") else "customer"


def _rows(payload: dict[str, Any], source_files: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """只读选中的原表。另一来源的行不能被原表盖掉，也不能把同一行算两遍。"""
    from .policy import settlement_policy

    end = date.fromisoformat(str(payload.get("statement_date") or payload["business_date"])[:10])
    # 企业登记的版式是给客户对账表写的：套到供应商头上，去年的行和已付、单号都不读（#5224）
    layouts = (GENERAL_LAYOUT,) if _role(payload) == "supplier" else (*settlement_policy().statement_layouts, GENERAL_LAYOUT)
    selected = {(s["part_ref"], s["sheet"]) for s in payload.get("source_sheets") or []}
    remaining, rows, unread = selected.copy(), [], []
    seen = []
    def record(row, quantity, earlier, spec=""):
        # 不同来源少抄品名、数量不能当第二笔。有明确区分的同号多行都照算。
        detail = (row["number"].strip().upper(), row["date"], Decimal(str(quantity)) if quantity is not None else None)
        # 抄行只有一栏，可能只写了原表的品名或规格。两边都写全时仍按完整品名规格区分。
        parts = (normalize_identity(row["item"]), normalize_identity(spec))
        row["item"] = " ".join(filter(None, (row["item"], spec)))
        item = normalize_identity(row["item"])
        money = (_decimal(row["amount"]), _decimal(row["paid"]))
        # 一次补抄了已付，也不能把原货款再加一遍。只提示疑重，不改原文或删行。
        if any(any(a and a == b for a, b in zip(money, prior, strict=True))
               and all(not a or not b or a == b for a, b in zip(detail, other, strict=True))
               and (not item or not label or item == label or item in fields or label in parts)
               for prior, other, label, fields in seen[:earlier]):
            unread.append(f"{row['where']}（{row['number'] or '无单号'}）与前面明细可能重复")
        seen.append((money, detail, item, parts))
        rows.append(row)

    if payload.get("attachment_refs") and not payload.get("lines"):
        unread.append("另查原件未交明细")
    for item in source_files:
        ref = item.get("part_ref")
        if not any(part == ref for part, _ in selected):
            continue
        if Path(item["filename"]).suffix.lower() not in {".xls", ".xlsx", ".xlsm"}:
            continue
        metadata, sheets, datemode = statement_source(item, unread)
        for name, values in sheets.items():
            if (ref, name) not in selected:
                continue
            remaining.discard((ref, name))
            label = f"{item['filename']} 的“{name}”"
            parsed = read_statement_sheet(name, values, layouts=layouts, year=end.year, datemode=datemode)
            if not parsed or not parsed["rows"]:
                unread.append(f"{label}没读出明细")
                continue
            if any(s.get("unverified_formula") and s["name"] == name for s in metadata["sheets"]):
                unread.append(f"{label}公式未刷新")
            for summary in parsed["summaries"]:
                if summary["label"] in {"小计", "合计", "累计", "总计"} and not statement_sum_matches(summary):
                    unread.append(f"{label}第 {summary['row']} 行{summary.get('column', '货款')}合计未核清")
            earlier = len(seen)
            for row in parsed["rows"]:
                where = f"{label}第 {row['row']} 行"
                if any(key in row["reported_fields"] and row[key] is None for key in ("amount", "received")) and (row["amount"] or row["received"]):
                    unread.append(f"{where}金额未读全")
                day = row["date"]
                if day and date.fromisoformat(day) > end + WINDOW:  # 没写年份的，十二月的行在一月对账时算上一年
                    day = f"{int(day[:4]) - 1}{day[4:]}"
                record({"where": where, "date": day, "number": row["number"], "item": row["item"],
                        "amount": row["amount"], "paid": row["received"]}, row["quantity"], earlier, row["spec"])
    unread.extend(f"{ref} 的“{name}”没有随单收到" for ref, name in sorted(remaining))
    for index, line in enumerate(payload.get("lines") or [], 1):
        number = (line.get("number") or "").strip().upper()
        record({"where": f"第 {index} 行", "date": str(line.get("date") or "")[:10], "number": number, "item": line.get("item") or "",
                     "amount": line.get("amount"), "paid": line.get("paid")}, line.get("quantity"), len(seen))
    unread.extend(f"{r['where']}未读到金额" for r in rows if r["amount"] is None and r["paid"] is None)
    return ([], unread) if unread else (rows, [])


async def _ledger_entries(erp, *, party: str, role: str, company: str, start: date, end: date) -> tuple[list[dict], list[dict]]:
    """这家这段时间账上的（应收应付逐行，收付款）。行上的钱按整张含税合计摊，对账单写的是含税价。"""
    buying = role == "supplier"
    doctype, goods, link = ("Purchase Invoice", "Purchase Receipt", "purchase_receipt") if buying else ("Sales Invoice", "Delivery Note", "delivery_note")
    order, theirs, voucher = ("purchase_order", "bill_no", "supplier_delivery_note") if buying else ("sales_order", "po_no", "instructions")
    span = [["company", "=", company], ["docstatus", "=", 1], ["posting_date", "between", [start.isoformat(), end.isoformat()]]]
    lines = await erp.list(doctype, live=True, order_by="posting_date asc, name asc", filters=[*span, [role, "=", party], ["is_opening", "!=", "Yes"]], fields=[
        "name", "posting_date", "grand_total", "total", theirs, *(f"`tab{doctype} Item`.{name} as {name}" for name in ("item_name", "amount", link, order))])
    notes = {row["name"]: str(row.get(voucher) or "").removeprefix("凭证 ") for row in await erp.list(
        goods, live=True, fields=["name", voucher], filters=[["name", "in", sorted({row[link] for row in lines if row.get(link)})]])} if any(row.get(link) for row in lines) else {}
    entries = [{"doc": row["name"], "date": str(row["posting_date"])[:10], "item": row.get("item_name") or "",
                "numbers": {str(value).upper() for value in (row["name"], row.get(theirs), row.get(link), row.get(order), notes.get(row.get(link))) if value},
                "amount": _decimal(Decimal(str(row.get("amount") or 0)) * (Decimal(str(row["grand_total"] or 0)) / Decimal(str(row["total"])) if row.get("total") else 1))}
               for row in lines]
    payments = [{"doc": row["name"], "date": str(row["posting_date"])[:10], "item": "", "numbers": {str(row.get("reference_no") or "").upper()},
                 "amount": _decimal(row["paid_amount"]) * (1 if (row["payment_type"] == "Pay") == buying else -1)}
                for row in await erp.list("Payment Entry", live=True, order_by="posting_date asc, name asc", fields=["name", "posting_date", "paid_amount", "payment_type", "reference_no"],
                                          filters=[*span, ["party_type", "=", role.title()], ["party", "=", party]])]
    return entries, payments


def match(rows: list[dict[str, Any]], entries: list[dict[str, Any]], tolerance: Decimal) -> tuple[list[dict], list[dict]]:
    """对掉同一笔，回（对账单剩下的行，账上剩下的行）。先一行对一行，再一行对一张、几行对一张、同一天对同一天。"""
    rows, entries = list(rows), list(entries)

    def grouped(items, key):
        groups = defaultdict(list)
        for index, item in enumerate(items):
            groups[key(index, item)].append(item)
        return [group for name, group in groups.items() if name]

    alone, day = (lambda index, _: (index,)), (lambda _, item: item["date"])
    number, doc = (lambda _, item: item["number"]), (lambda _, item: item["doc"])
    for row_key, entry_key in ((alone, alone), (alone, doc), (number, doc), (day, doc), (day, day)):
        pairs = []
        for group in grouped(rows, row_key):
            wanted, near = sum(row["amount"] for row in group), date.fromisoformat(group[0]["date"])
            for other in grouped(entries, entry_key):
                apart = abs(date.fromisoformat(other[0]["date"]) - near)
                if apart <= WINDOW and abs(sum(entry["amount"] for entry in other) - wanted) <= tolerance:
                    pairs.append((not (group[0]["number"] and group[0]["number"].upper() in other[0]["numbers"]), apart, len(pairs), group, other))
        for *_, group, other in sorted(pairs, key=lambda pair: pair[:3]):
            if all(any(row is left for left in rows) for row in group) and all(any(entry is left for left in entries) for entry in other):
                rows = [row for row in rows if not any(row is done for done in group)]
                entries = [entry for entry in entries if not any(entry is done for done in other)]
    return rows, entries


def _differences(rows: list[dict], entries: list[dict], *, first: str, last: str, paid: bool) -> list[str]:
    """剩下的一行一句：哪天、第几行、对账单多少、账上多少。"""
    out, money = [], "付款" if paid else "货款"
    for row in rows:
        near = next((entry for entry in entries if row["number"] and row["number"].upper() in entry["numbers"]), None) or next(
            (entry for entry in entries if entry["date"] == row["date"]  # 只同一天、写的是两样货，不当成同一笔去报差多少
             and (paid or not row["item"] or not entry["item"] or row["item"] in entry["item"] or entry["item"] in row["item"])), None)
        what = f"{row['date'][5:]}（{row['where']}{'，' + row['item'] if row['item'] and not paid else ''}）：对账单{money} {row['amount']:,}，"
        if near is None:
            out.append(what + "账上没有")
            continue
        entries = [entry for entry in entries if entry is not near]
        out.append(what + f"账上 {near['doc']} 是 {near['amount']:,}，差 {abs(row['amount'] - near['amount']):,}")
    return out + [f"{entry['date'][5:]}：账上有{money} {entry['amount']:,}（{entry['doc']}{'，' + entry['item'] if entry['item'] else ''}），对账单上没有"
                  for entry in entries if first <= entry["date"] <= last]


async def read_account_statement(db, *, payload: dict[str, Any], source_files: list[dict[str, Any]] | None = None,
                                 source_catalog=None, recheck=False) -> dict[str, Any]:
    """读单预览时核一遍；``recheck`` 是没核成的（没认出是哪一家），人改好再点会重核，核过的人点了就归档。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.config import settings
    from backend.modules.trade_core.public import ROUNDING_TAIL, ledger_party, structure_movement_party

    from .policy import settlement_policy

    before = payload.get("owner_context") or {}
    if source_files is None:
        return before
    rows, unread = _rows(payload, source_files)

    def stop(say: str, code: str, **more) -> dict[str, Any]:
        return {"rows": rows, **more, "risks": [{"code": code, "field": "lines" if code == "source_required_field_missing" else "notes", "detail": say, "observed_value": {"say": say}}]}

    if unread or not any(_decimal(r[key]) for r in rows for key in ("amount", "paid")) and payload.get("ending_balance") is None:
        return stop("对账单没读全：" + ("、".join(unread) if unread else "没读出明细行，请核实原件是否有明细")
                    + "；自己已经核过的，点“归档”。对账单不改账。", "source_required_field_missing")
    role = _role(payload)
    erp = get_runtime_registry().resolve_capability("platform.operations.composition", "ErpClient").from_settings()
    try:
        try:
            party = await ledger_party(db, await structure_movement_party(
                db, payload={key: payload.get(key) for key in (f"{role}_name", f"{role}_code")}, source_scope=""), role)
        except ValueError:
            return stop(f"账上没认出这份对账单是哪一家的（原件写的是“{payload.get(f'{role}_name') or '没写'}”）。在下面挑上这一家，点“再核一遍”。",
                        "master_data_ambiguous", recheck=True)
        rows = [{**row, "date": row["date"] or str(payload["business_date"])[:10]} for row in rows]
        first, last = min((row["date"] for row in rows), default=""), max((row["date"] for row in rows), default="")
        end = str(payload.get("statement_date") or last or payload["business_date"])[:10]
        tolerance = max(ROUNDING_TAIL, Decimal(str(settlement_policy().threshold("statement_amount_tolerance"))))
        entries, payments = await _ledger_entries(erp, party=party, role=role, company=settings.erpnext_company, start=date.fromisoformat(first) - WINDOW,
                                                  end=date.fromisoformat(last) + WINDOW) if rows else ([], [])
        found, total = [], 0
        for key, booked in (("amount", entries), ("paid", payments)):
            listed = [{**row, "amount": value} for row in rows if (value := _decimal(row.get(key)))]
            total += len(listed)
            found += _differences(*match(listed, booked, tolerance), first=first, last=last, paid=key == "paid") if listed or key == "amount" else []
        if payload.get("ending_balance") is not None:
            booked = (await erp.list("GL Entry", live=True, fields=[{"SUM": "debit", "as": "debit"}, {"SUM": "credit", "as": "credit"}], filters=[
                ["company", "=", settings.erpnext_company], ["party_type", "=", role.title()], ["party", "=", party],
                ["is_cancelled", "=", 0], ["posting_date", "<=", end]]) or [{}])[0]
            ours = (_decimal(booked.get("debit") or 0) - _decimal(booked.get("credit") or 0)) * (-1 if role == "supplier" else 1)
            theirs = _decimal(payload["ending_balance"])
            if not total:
                return {"checked": 0, **stop(f"未核到明细，只比较了余额（表上 {theirs:,}，账上 {ours:,}）。请核实原件是否有明细。", "source_required_field_missing")}
            if abs(ours - theirs) > tolerance:
                found.append(f"对账单写截到 {end} 还欠 {theirs:,}，账上是 {ours:,}，差 {abs(ours - theirs):,}" + ("" if found else "；明细都对得上，差的在更早的账里"))
    finally:
        await erp.close()
    context = {"party": party, "rows": [], "checked": total, "differences": found, "risks": []}
    if not found:
        return context
    shown = "\n".join(f"{index}. {line}" for index, line in enumerate(found[:_SHOWN], 1)) + (f"\n还有 {len(found) - _SHOWN} 处没列" if len(found) > _SHOWN else "")
    return {**context, **stop(f"{party} 的对账单{f'（{first} 到 {last}，{total} 笔）' if rows else ''}和账上有 {len(found)} 处对不上：\n{shown}\n"
                              "是我们漏记、记错的，去补记或改对；是对方错了，跟对方说。处理完点“归档”，对账单不改账。", "owner_lifecycle_conflict"), "rows": []}
