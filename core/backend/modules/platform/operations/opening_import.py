"""头一天录老底子（#5068）：库存、别人欠的、欠别人的、客户名单，都用本人账号平时开单的权限，走 ERPNext 自带的口：
库存记“期初库存”盘点单，欠款用“期初欠款”工具，账上没有的客户、货品、仓库一次新建一批。

为什么不用自带的“数据导入”：那要另开一项哪个岗位都没有的导入权限，12-27 定了不为这个动权限。
为什么库存不走平时盘点：那边差额进“库存调整”费用，头一批货会把当月费用冲成负数。期初库存的对方是“开账过渡”，不进利润。
为什么录过的要跳过：欠款没有编号，同一份再发一次就翻倍。账上已有几笔同一家、同一天、同一个数的就跳过几笔，
同一张表里本来有两笔一模一样的，照录两笔。"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from .erpnext_client import LedgerError, refusal_text

# 老板表上要哪几栏；带 * 的必填。认表格、认照片、报错都用这一份。
KINDS: dict[str, dict[str, str]] = {
    "stock": {"name": "货品名称*", "qty": "数量*", "rate": "成本单价*", "uom": "单位", "warehouse": "仓库", "amount": "金额"},
    "receivable": {"name": "客户名称*", "amount": "欠多少*", "date": "哪天欠的"},
    "payable": {"name": "供应商名称*", "amount": "欠多少*", "date": "哪天欠的"},
    "customer": {"name": "客户名称*", "person": "联系人", "phone": "电话", "address": "地址"},
}
_PARTY = {"stock": "Item", "receivable": "Customer", "payable": "Supplier", "customer": "Customer"}
_LABEL = {"Fiscal Year": "年度", "Item": "货品", "UOM": "单位", "Warehouse": "仓库", "Customer": "客户", "Supplier": "供应商"}
_SUM = re.compile(r"(合|总|共|小)计")
_CENT = Decimal("0.01")
MAX_LINES = 500  # 网关等 60 秒就断：实测五百笔欠款要四十多秒，一千笔就断了（账上照样录完，再发会跳过）


def _number(text: str) -> Decimal | None:
    try:
        value = Decimal(re.sub(r"[,，¥￥元\s]", "", text))
    except InvalidOperation:
        return None
    return value if value.is_finite() and value > 0 else None


def _day(text: str, fallback: date) -> date | None:
    """2026-11-30、2026年11月30日、2026.11 都认；没写年份的不猜。"""
    parts = [int(part) for part in re.findall(r"\d+", text)][:3]
    try:
        return date(*parts, *[1] * (3 - len(parts))) if len(parts) > 1 and parts[0] > 1900 else None if text else fallback
    except (ValueError, OverflowError):
        return None


def _at(rows: Iterable[dict]) -> str:
    return "、".join(f"第 {row['line']} 行 {row['name']}".strip() for row in rows)


async def _list(erp, doctype: str, fields: list[str], filters: list, order_by: str = "name asc", limit: int = 0) -> list[dict]:
    """名字一多，筛选条件放网址里会超长，走官方取列表那个口的正文。"""
    return await erp.read_method("frappe.client.get_list", doctype=doctype, fields=fields, filters=filters, order_by=order_by, limit_page_length=limit) or []


async def _held(erp, doctype: str, names: Iterable[str], *more: list) -> dict[str, str]:
    """账上同名的已有档案：名字 → 编号。"""
    field, wanted = f"{doctype.lower()}_name", sorted(set(names) - {""})
    return {row[field]: row["name"] for row in await _list(erp, doctype, ["name", field], [[field, "in", wanted], *more])} if wanted else {}


async def plan(erp, *, company: str, kind: str, day: date, rows: list[dict]) -> dict[str, Any]:
    """核一遍，只读：哪几行录、哪几行录过了、哪几行有毛病、要顺手新建什么。``line`` 是老板表里第几行，报错都按它说。"""
    rows = [{"line": str(row.get("line") or at), **{field: str(row.get(field) or "").strip()[:200] for field in KINDS[kind]}} for at, row in enumerate(rows, 1)]
    body = [row for row in rows if any(row[field] for field in KINDS[kind]) and not _SUM.match(row["name"])]
    if len(body) > MAX_LINES:
        raise ValueError(f"这一份有 {len(body)} 行，一次最多 {MAX_LINES} 行，请分成几份发")
    about, party, debt = await erp.get("Company", company), _PARTY[kind], kind in ("receivable", "payable")
    known = await _held(erp, party, (row["name"] for row in body))
    create: list[dict] = []
    booked: dict[tuple, list[str]] = {}
    if kind == "stock":
        unit = await erp.read_method_get("frappe.client.get_single_value", doctype="Stock Settings", field="stock_uom") or "Nos"
        group = (await _list(erp, "Item Group", ["name"], [["is_group", "=", 0]], "lft asc"))[0]["name"]
        units = {row["name"]: row["stock_uom"] for row in await _list(erp, "Item", ["name", "stock_uom"], [["name", "in", list(known.values())], ["disabled", "=", 0]])}
        places = await _held(erp, "Warehouse", (row["warehouse"] for row in body), ["company", "=", company], ["is_group", "=", 0])
        moved = {(row["item_code"], row["warehouse"]) for row in await _list(erp, "Stock Ledger Entry", ["item_code", "warehouse"], [
            ["is_cancelled", "=", 0], ["item_code", "in", list(known.values())]])}
        create += [{"doctype": "Warehouse", "warehouse_name": name, "company": company} for name in dict.fromkeys(row["warehouse"] for row in body) if name and name not in places]
        uoms = {row["uom"] for row in body} - {""}
        create += [{"doctype": "UOM", "uom_name": name} for name in sorted(uoms - set(await _held(erp, "UOM", uoms)))]
    elif debt:
        side = "Sales Invoice" if party == "Customer" else "Purchase Invoice"
        for row in await _list(erp, side, [party.lower(), "posting_date", "grand_total"], [
                ["is_opening", "=", "Yes"], ["docstatus", "=", 1], ["company", "=", company]], "posting_date asc"):
            booked.setdefault((row[party.lower()], Decimal(str(row["grand_total"]))), []).append(str(row["posting_date"]))
    why: dict[str, list[dict]] = {}
    save, ask, sheet = [], [], Decimal(0)
    for row in body:
        got = {field: _number(row[field]) for field in ("qty", "rate", "amount") if field in row}
        worth = (got["qty"] or 0) * (got["rate"] or 0) if kind == "stock" else got.get("amount") or 0
        sheet += Decimal(worth).quantize(_CENT)
        gaps = {field: label[:-1] for field, label in KINDS[kind].items() if label.endswith("*") and not got.get(field, row[field])}
        ask += [{"line": row["line"], "field": field, "label": f"{row['name'] or '第 ' + row['line'] + ' 行'}：{label}"} for field, label in gaps.items()]
        code, when, dated = known.get(row["name"]), _day(row.get("date", ""), day), bool(row.get("date"))
        days = booked.get((code, got.get("amount")), [])
        note = ""
        if gaps:
            note = f"{'、'.join(gaps.values())}没写、没看清，或者不是大于零的数"
        elif not when:
            note = "日期看不懂，写成 2026-11-30 这样"
        elif kind == "customer" and code:
            note = "账上已经有这一家了，跳过"
        elif when.isoformat() in days or (days and not dated):  # 没写日期的按录的那天记，隔天再发日期就变了，所以只认家和数
            days.remove(when.isoformat() if when.isoformat() in days else days[-1])
            note = "账上已经有同一家、同一个数的这一笔，算录过了，跳过"
        elif kind == "stock":
            place = row["warehouse"] or about.get("default_warehouse")
            if got["amount"] and abs(got["amount"] - worth) >= _CENT:
                note = "金额和数量乘单价对不上"
            elif code and code not in units:
                note = "这样货在账上停用了，先启用再录"
            elif code and row["uom"] not in ("", units[code]):
                note = f"账上这样货按“{units[code]}”算，数量要换过来"
            elif not place:
                note = "写上放在哪个仓库"
            elif (code, places.get(place, place)) in moved:
                note = "这样货在这个仓账上已经有数了，跳过；要改数去盘点"
        if note:
            why.setdefault(note, []).append(row)
            continue
        if not code and all(one.get(f"{party.lower()}_name") != row["name"] for one in create):
            create.append({"doctype": party, f"{party.lower()}_name": row["name"], **(
                {"item_code": row["name"], "item_group": group, "stock_uom": row["uom"] or unit, "is_stock_item": 1} if kind == "stock" else {f"{party.lower()}_type": "Company"})})
            if row.get("person") or row.get("phone"):
                create[-1].update(first_name=row["person"] or row["name"], mobile_no=row["phone"])
            if row.get("address"):  # 账本要单独一栏“城市”，从地址里照抄那一段；整句地址原样留着
                city = re.search(r"[^省区\s]{2,6}?[市县州]", row["address"])
                create[-1].update(address_line1=row["address"], city=city[0] if city else row["address"][:10], country=about["country"])
        save.append({"line": row["line"], "name": row["name"], "worth": str(Decimal(worth).quantize(_CENT)), **(
            {"qty": str(got["qty"]), "uom": row["uom"], "rate": str(got["rate"]), "warehouse": place, "place": place.removesuffix(f" - {about['abbr']}")} if kind == "stock" else {"date": when.isoformat()})})
    if kind != "customer":  # 日期照实记，那一年没建的照最早那个年度的起止补上；停用的不算没建，账本自己会拦
        years = await _list(erp, "Fiscal Year", ["year_start_date", "year_end_date"], [], "year_start_date asc")
        for when in sorted({date.fromisoformat(one.get("date") or day.isoformat()) for one in save}):
            if years and not any(str(one["year_start_date"]) <= when.isoformat() <= str(one["year_end_date"]) for one in years):
                first = date.fromisoformat(str(years[0]["year_start_date"]))
                start = first.replace(year=when.year - ((when.month, when.day) < (first.month, first.day)))
                years.append({"year_start_date": start.isoformat(), "year_end_date": (start.replace(year=start.year + 1) - timedelta(days=1)).isoformat()})
                create.append({"doctype": "Fiscal Year", "year": "-".join(dict.fromkeys(value[:4] for value in years[-1].values())), **years[-1]})
    notes = [f"{note}（{len(at)} 行）：{_at(at)}" for note, at in why.items()]
    if (said := [value for row in rows if _SUM.match(row["name"]) and (value := _number(row.get("amount", "")))]) and sheet not in said:
        notes.insert(0, f"表上合计写的是 {said[-1]:,.2f}，各行加起来是 {sheet:,.2f}，差 {abs(said[-1] - sheet):,.2f}，先核一下是不是漏了行、看错了数")
    made = Counter(one["doctype"] for one in create)
    return {"rows": rows, "notes": notes, "count": len(save), "total": f"{sum(Decimal(one['worth']) for one in save):.2f}", "sheet": f"{sheet:.2f}",
            "ask": ask, "create": create, "fresh": [f"{_LABEL[doctype]} {count} 个" for doctype, count in made.items() if kind != "customer"], "save": save}


async def apply(erp, preview: dict, *, company: str, kind: str, day: date) -> dict[str, Any]:
    """缺的档案建好，再记账，最后照账上读回来的逐行对：少了、差了都当场说是哪几行。"""
    create, save, party, notes, names = preview["create"], preview["save"], _PARTY[kind], [], []
    for start in range(0, len(create), 200):  # 官方一次最多收 200 条
        try:
            await erp.call("frappe.client.insert_many", docs=create[start:start + 200])
        except LedgerError as exc:
            if exc.status_code == 403 and (years := [one["year"] for one in create if one["doctype"] == "Fiscal Year"]):  # 建年度要管理员
                raise ValueError(f"账上还没有 {'、'.join(years)} 年度，您的账号建不了，请老板来录这一份") from exc
            raise
    known = await _held(erp, party, (one["name"] for one in save))
    if kind == "customer":
        lost = [one for one in save if one["name"] not in known]
        return {"count": len(save) - len(lost), "total": "0.00", "notes": preview["notes"] + ([f"没建成：{_at(lost)}"] if lost else [])}
    if kind == "stock":
        places = await _held(erp, "Warehouse", (one["warehouse"] for one in save), ["company", "=", company])
        account = await erp.read_method("erpnext.stock.doctype.stock_reconciliation.stock_reconciliation.get_difference_account", purpose="Opening Stock", company=company)
        size, doctype = 100, "Stock Reconciliation"
    else:
        size, side = 49, "Sales" if party == "Customer" else "Purchase"  # 期初欠款工具满 50 笔改到后台慢慢做，这里要当场知道录没录进去
        doctype = f"{side} Invoice"
    want: dict[tuple, list[dict]] = {}
    for one in save:
        want.setdefault((known.get(one["name"]), places.get(one["warehouse"], one["warehouse"]) if kind == "stock" else one["date"]), []).append(one)
    if kind == "stock":  # 同一样货、同一个仓写了几行的并成一行，账本一张盘点单里不收重复的
        lines = [{"item_code": code, "warehouse": place, "qty": float(qty := sum(Decimal(one["qty"]) for one in ones)),
                  "valuation_rate": float(sum(Decimal(one["worth"]) for one in ones) / qty)} for (code, place), ones in want.items()]
    else:
        lines = [{"party": code, "outstanding_amount": float(one["worth"]), "qty": 1, "item_name": "开业前的欠款", "posting_date": when, "due_date": when}
                 for (code, when), ones in want.items() for one in ones]
    for start in range(0, len(lines), size):
        try:
            if kind == "stock":
                names.append((await erp.insert(doctype, {
                    "purpose": "Opening Stock", "company": company, "set_posting_time": 1, "posting_date": day.isoformat(), "posting_time": "00:00:00",
                    "expense_account": account, "items": lines[start:start + size], "docstatus": 1}))["name"])
            else:
                tool = {"doctype": "Opening Invoice Creation Tool", "name": "Opening Invoice Creation Tool", "__islocal": 1, "company": company,
                        "invoice_type": side, "invoices": lines[start:start + size]}
                made = await erp._call_method("run_doc_method", {"docs": json.dumps(tool, ensure_ascii=False), "method": "make_invoices"}) or []
                names += made
                if lost := len(tool["invoices"]) - len(made):  # 官方工具单张录不进不报错，原因只写进错误日志，末行就是那句话
                    try:
                        logs = await _list(erp, "Error Log", ["error"], [["method", "=", "Opening invoice creation failed"]], "creation desc", lost)
                    except LedgerError:  # 错误日志只有系统管理员看得到
                        logs = [{"error": "原因记在错误日志里，请管理员来录一次就能看到"}]
                    notes += [f"账本没收：{why}" for why in dict.fromkeys(refusal_text(str(row["error"]).strip().splitlines()[-1]) for row in logs)]
        except LedgerError as exc:
            notes.append(f"账本没收：{refusal_text(exc)}")
    landed: Counter = Counter()
    if names and kind == "stock":
        for row in await _list(erp, "Stock Ledger Entry", ["item_code", "warehouse", "stock_value_difference"], [["voucher_no", "in", names], ["is_cancelled", "=", 0]]):
            landed[row["item_code"], row["warehouse"]] += Decimal(str(row["stock_value_difference"]))
    elif names:
        for row in await _list(erp, doctype, [party.lower(), "posting_date", "outstanding_amount"], [["name", "in", names], ["docstatus", "=", 1]]):
            landed[row[party.lower()], str(row["posting_date"])] += Decimal(str(row["outstanding_amount"]))
    count = 0
    for key, ones in want.items():
        meant, real = sum(Decimal(one["worth"]) for one in ones), Decimal(landed[key]).quantize(_CENT)
        count += len(ones) if meant == real else 0
        if meant != real:
            notes.append(f"{_at(ones)}：表上 {meant:,.2f}，账上记进 {real:,.2f}，差 {abs(meant - real):,.2f}")
    return {"count": count, "total": f"{sum(landed.values(), Decimal(0)):.2f}", "notes": notes + preview["notes"]}
