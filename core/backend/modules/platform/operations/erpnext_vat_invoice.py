"""增值税发票（ERPNext 单据 ``VAT Invoice``，扩展包 bizhub_erp）后台这边共用的部分：读单读出的票面怎么交给账本、票种和状态怎么说、
读口怎么汇总已开票金额。写只有账本里那一个写口（``bizhub_erp.money_common._put_vat_invoice``），这里不拼单据。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping

DOCTYPE = "VAT Invoice"
DIRECTION = {"issued": "销项", "received": "进项"}


def printed_face_lines(entries: Any) -> list[dict[str, str]] | None:
    """读单读出的票面货品行 → 记票时交给账本的票面 ``face_lines``：品名、规格、数量和单位（读出了克重就用克重）、
    未税金额、税额。读单结果（``entries``）和邮件发票（``line_items``）两种写法都认；货品和克重由账本按企业参数认，
    认不出整张不写。没读出票面行返回 None（改票时账本照原票带）。"""

    rows = []
    for entry in entries or ():
        if not isinstance(entry, Mapping):
            continue
        weight = entry.get("weight_g")
        quantity, unit = (weight, "g") if weight not in (None, "") else (entry.get("quantity"), entry.get("unit"))
        amount = entry.get("line_amount", entry.get("amount"))
        rows.append({"name": str(entry.get("item_name") or entry.get("name") or entry.get("product_name") or "").strip(),
                     "spec": str(entry.get("spec") or ""), "unit": str(unit or ""),
                     "quantity": "" if quantity in (None, "") else str(quantity),
                     "amount": "" if amount in (None, "") else str(amount),
                     "tax_amount": "" if entry.get("tax_amount") in (None, "") else str(entry["tax_amount"])})
    return rows or None


# 增值税发票“票种”“票的状态”的统一说法：写进账本前一律换成这几个中文，扩展包里两栏是同一组下拉选项。
# 税局导出和票面本来就是中文，只有票面抬头那种写法要换。空着的（邮件、人工确认的票没写）保持空。
INVOICE_TYPE_TEXT = {
    "电子发票（增值税专用发票）": "数电发票（增值税专用发票）",
    "电子发票（普通发票）": "数电发票（普通发票）",
}


def invoice_type_text(value: Any) -> str:
    text = str(value or "").strip()
    return INVOICE_TYPE_TEXT.get(text, text)


# 账本里两栏的全部可选值（和扩展包 vat_invoice.json 的下拉选项一一对应，按税局官方票种和全量发票查询的四种状态列）。
INVOICE_TYPES = frozenset({
    "数电发票（增值税专用发票）", "数电发票（普通发票）", "数电发票（航空运输电子客票行程单）", "数电发票（铁路电子客票）",
    "数电发票（机动车销售统一发票）", "数电发票（二手车销售统一发票）",
    "数电纸质发票（增值税专用发票）", "数电纸质发票（普通发票）", "数电纸质发票（机动车销售统一发票）", "数电纸质发票（二手车销售统一发票）",
    "增值税专用发票", "增值税普通发票", "增值税电子专用发票", "增值税电子普通发票", "增值税普通发票（卷票）",
    "增值税电子普通发票（通行费）", "机动车销售统一发票", "二手车销售统一发票",
})
INVOICE_STATUSES = frozenset({"正常", "已作废", "已红冲-全额", "已红冲-部分"})


def _ledger_option(text: str, allowed: frozenset[str]) -> str:
    """写进账本的那一栏：对照表认得的说法照写；认不得的留空照常写入（钱和票照常进账）。"""

    return text if text in allowed else ""


def invoice_type_option(value: Any) -> str:
    return _ledger_option(invoice_type_text(value), INVOICE_TYPES)


def invoice_status_option(value: Any) -> str:
    return _ledger_option(str(value or "").strip(), INVOICE_STATUSES)


async def allocation_index(erp: Any, reference_doctype: str) -> dict[str, dict[str, Any]]:
    """各张销售单（或采购应付单）开了哪几张增值税发票、合计分到多少：一次读全部有效增值税发票的分配行。
    读口给老页面的“税票号”“已开票金额”都从这里来（原来记在销售单、应付单自己的两栏上，已停用）。"""

    rows = await erp.list(DOCTYPE, fields=[
        "name", "invoice_no", "`tabVAT Invoice Allocation`.reference_doctype as reference_doctype",
        "`tabVAT Invoice Allocation`.reference_name as reference_name",
        "`tabVAT Invoice Allocation`.allocated_amount as allocated_amount"], filters=[["docstatus", "=", 1]])
    index: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("reference_doctype") != reference_doctype or not row.get("reference_name"):
            continue
        entry = index.setdefault(str(row["reference_name"]), {"numbers": [], "amount": Decimal(0), "vat_invoices": []})
        if row["invoice_no"] not in entry["numbers"]:
            entry["numbers"].append(str(row["invoice_no"]))
        if row["name"] not in entry["vat_invoices"]:
            entry["vat_invoices"].append(str(row["name"]))
        entry["amount"] += Decimal(str(row.get("allocated_amount") or 0))
    return index


def with_tax_fields(row: Mapping[str, Any], index: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """读口给老页面的格式：单子上的“税票号”（逗号分隔）“已开票金额”改从增值税发票的分配来，字段名不变。"""

    entry = index.get(str(row.get("name") or ""))
    return {**row, "bizhub_tax_invoice_no": ",".join(entry["numbers"]) if entry else "",
            "bizhub_invoiced_amount": float(entry["amount"]) if entry else 0.0}
