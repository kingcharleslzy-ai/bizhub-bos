"""数电票收件预览、补载体与票账配对状态（三方合议 6.1、6.4“流水及税票”）。本人账本会话，只读为主。

为什么这样分：商业发票（Sales/Purchase Invoice）形成应收应付；税票是独立档案（扩展包 VAT Invoice），
按 VAT Invoice Allocation 逐单分配。所以“应收 39”和“未分配税票 0”可以同时成立，两边分别核、分别展示。
- 记税票只由原负责方写：销项交销售结算、进项交采购结算（``put_vat_invoice``，一个事实一个写入点）。
  这里只给出票面事实、红票原票和候选单据，唯一精确匹配也只预选，须本人确认。
- 同一张票已在账上：几份载体只补成私有附件，不再入账；金额不一致进待审，不覆盖已记的票。
"""

from __future__ import annotations

import base64
import json
from decimal import Decimal
from typing import Any

from backend.modules.procurement_settlement.public import ticket_gaps
from backend.modules.platform.operations.public import Carrier, LedgerError, Ticket, active_payers, face_dict, group_tickets, invoice_type_option, read_carrier
from backend.modules.sales_settlement.public import SalesSettlementError, resolve_own_company_identity

DIRECTION_TEXT = {"issued": "销项", "received": "进项"}
INVOICE_DOCTYPE = {"issued": "Sales Invoice", "received": "Purchase Invoice"}
PARTY = {"issued": ("Customer", "customer"), "received": ("Supplier", "supplier")}
OWNER = {"issued": "sales_settlement", "received": "procurement_settlement"}
_CENT = Decimal("0.01")
_MAX_CANDIDATES = 20


def _money(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(_CENT)


async def _list(erp, doctype: str, fields: list[str], filters: list) -> list[dict]:
    """本人会话直接问账本（live），不走进程共享的只读副本，免得不同权限的人互相命中缓存。"""
    return await erp.list(doctype, fields=fields, filters=filters, live=True)


async def own_identity(erp):
    tax_ids = {r["name"]: r.get("tax_id") for r in await _list(erp, "Company", ["name", "tax_id"], [])}
    rows = await _list(erp, "Payer Entity", ["name", "tax_id"], [["disabled", "=", 0]])
    return active_payers(rows, tax_ids)


async def _recorded(erp, company: str, direction: str, number: str, entity: str) -> list[dict]:
    return await _list(erp, "VAT Invoice", ["name", "invoice_no", "posting_date", "net_total", "tax_amount",
                                             "grand_total", "unallocated_amount", "party", "party_tax_id",
                                             "invoice_status"],
                       [["company", "=", company], ["payer_entity", "=", entity], ["direction", "=", DIRECTION_TEXT[direction]],
                        ["invoice_no", "=", number], ["docstatus", "=", 1]])


async def _candidates(erp, company: str, direction: str, counterparty_tax_id: str, total: Decimal) -> dict:
    """对方按税号认往来方；列该方要开票、本位币、正负与票面一致、还没配满税票的发票，剩余等于票额且唯一的才预选。"""
    party_type, _ = PARTY[direction]
    parties = [row["name"] for row in await _list(erp, party_type, ["name"], [["tax_id", "=", counterparty_tax_id]])]
    if len(parties) != 1:
        return {"party": None, "parties": parties, "candidates": [], "preselected": None,
                "reason": "对方税号在往来方里找不到" if not parties else "同一税号对应几家往来方，请本人选"}
    rows = [{"name": row["name"], "posting_date": str(row.get("posting_date") or "")[:10],
             "grand_total": str(_money(row.get("grand_total"))), "unmatched": str(row["left"])}
            for row in await ticket_gaps(erp, INVOICE_DOCTYPE[direction], company, party=parties[0]) if row["left"] * total > 0]
    exact = [row["name"] for row in rows if Decimal(row["unmatched"]) == total]
    return {"party": parties[0], "parties": parties, "candidates": rows[:_MAX_CANDIDATES],
            "preselected": exact[0] if len(exact) == 1 else None,
            "reason": "唯一精确匹配，仅预选，须本人确认后分配" if len(exact) == 1 else "没有唯一精确匹配，请本人选单据和金额"}


def _owner_facts(ticket: Ticket, own_name: str) -> dict:
    face = ticket.face
    return {"invoice_number": face.number, "invoice_date": face.date, "direction": ticket.direction,
            "own_company_name": own_name, "seller_name": face.seller_name, "seller_tax_id": face.seller_tax_id,
            "buyer_name": face.buyer_name, "buyer_tax_id": face.buyer_tax_id, "net_total": str(face.net),
            "tax_amount": str(face.tax), "grand_total": str(face.total), "invoice_type": face.invoice_type,
            "original_number": face.original_number}


async def intake_preview(erp, *, company: str, files: list[tuple[str, bytes]]) -> dict:
    """读一批原件：按票归并、核账上现状、红票找原票、列候选。全程只读。"""
    own_tax_id = await own_identity(erp)
    carriers = [read_carrier(name, content) for name, content in files]
    tickets, leftovers, duplicates = group_tickets(carriers, own_tax_id)
    out = []
    for ticket in tickets:
        entry = {"number": ticket.number, "direction": ticket.direction, "status": ticket.status,
                 "reason": ticket.reason, "face": face_dict(ticket.face),
                 "carriers": [carrier.summary() for carrier in ticket.carriers]}
        if ticket.status == "ready":
            own_name = own_tax_id[ticket.face.seller_tax_id if ticket.direction == "issued" else ticket.face.buyer_tax_id]["name"]
            entry.update(await _ledger_state(erp, company, ticket, own_name), entity=own_name)
        out.append(entry)
    return {"company": company, "tickets": out, "needs_supplement": [c.summary() for c in leftovers],
            "duplicate_files": [c.summary() for c in duplicates],
            "verified": False, "note": "未做验签，扫码结果不作官方验真"}


_SPENT = {"已作废", "已红冲-全额"}


async def _same_party(erp, row: dict, direction: str, counterparty: str) -> bool:
    """账上这张票的对方是不是收到的票上那家：有税号比税号；没写税号就按税号认往来方再比，认不出不算一致。"""
    recorded = str(row.get("party_tax_id") or "").strip().upper()
    if recorded:
        return recorded == counterparty
    party_type, _ = PARTY[direction]
    parties = [p["name"] for p in await _list(erp, party_type, ["name"], [["tax_id", "=", counterparty]])]
    return bool(row.get("party")) and parties == [row.get("party")]


async def _same_ticket(erp, row: dict, face, direction: str, counterparty: str) -> bool:
    """账上这张和收到的是同一张票：日期、对方、未税、税额、价税合计逐项一致。"""
    return (str(row.get("posting_date") or "")[:10] == face.date
            and (_money(row.get("net_total")), _money(row.get("tax_amount")), _money(row.get("grand_total")))
            == (face.net, face.tax, face.total)
            and await _same_party(erp, row, direction, counterparty))


async def _ledger_state(erp, company: str, ticket: Ticket, own_name: str) -> dict:
    face = ticket.face
    counterparty = face.buyer_tax_id if ticket.direction == "issued" else face.seller_tax_id
    recorded = await _recorded(erp, company, ticket.direction, face.number, own_name)
    if len(recorded) > 1:
        return {"status": "ledger_conflict", "reason": "账上同号有几张有效税票，请会计核", "vat_invoices":
                [row["name"] for row in recorded]}
    if recorded:
        row = recorded[0]
        same = await _same_ticket(erp, row, face, ticket.direction, counterparty)
        return {"status": "recorded" if same else "ledger_conflict", "vat_invoice": row["name"],
                "reason": "已在账上，只补载体，不重复入账" if same else "与账上已记的日期、对方或金额不一致，进待审，不覆盖已记的票"}
    state: dict[str, Any] = {"status": "to_record", "owner": OWNER[ticket.direction],
                             "facts": _owner_facts(ticket, own_name),
                             "reason": f"交{'销售' if ticket.direction == 'issued' else '采购'}结算负责方记税票"}
    if face.is_red:
        if not face.original_number:
            return {**state, "status": "original_missing", "reason": "红票没有写原蓝票号，请补原票"}
        original = await _recorded(erp, company, ticket.direction, face.original_number, own_name)
        if len(original) != 1:
            return {**state, "status": "original_missing", "reason": "红票冲的原蓝票不在账上，先记原票"}
        blue = original[0]
        if (_money(blue.get("grand_total")) <= 0 or blue.get("invoice_status") in _SPENT
                or not await _same_party(erp, blue, ticket.direction, counterparty)
                or -face.total > _money(blue.get("grand_total"))):
            return {**state, "status": "original_mismatch",
                    "reason": "红票写的原票不是同一对方的有效蓝票，或红冲额超过原票，请会计核"}
        state["return_against"] = blue["name"]
    state["allocation"] = await _candidates(erp, company, ticket.direction, counterparty, face.total)
    return state


async def attach_carriers_apply(erp, *, vat_invoice: str, files: list[tuple[str, bytes]]) -> dict:
    for name, data in files:
        if booked := await record_original(erp, name, data, preview=False, original_for=vat_invoice):
            attached = [name] if booked[0]["status"] == "applied" else []
            return {"vat_invoice": vat_invoice, "attached": attached, "already_attached": [n for n, _ in files if n not in attached]}
    raise ValueError("原票或主体已变，请重新预览")


async def record_original(erp, name: str, content: bytes, *, since: str = "", preview: bool, original_for="") -> list[dict]:
    """办公文件里的发票原件，直接按票面记，记票的还是那一个写口；已经记过的也交给它比票面，对不上由它派待审、不改原票。为什么：一件事可以有几个来源，
    谁先到谁先入账，不等税票导入（所有者 12-27）。本公司在哪边就记哪边，自家两个主体互开的两边各记一张。票面读不准、不是本公司的、红字没写原票号的
    回空，我方名称和税号都印着却对不上的报错，都交人看；``since`` 以前开的老票只作历史，不补记。"""
    carrier = read_carrier(name, content)
    face, sides, booked = carrier.face, [], []
    if face is None or carrier.source == "pdf_text" or face.is_red and not face.original_number:
        return []
    for direction, own, other, money in (("received", "buyer", "seller", "procurement_money"), ("issued", "seller", "buyer", "sales_money")):
        if original_for:
            if row := (await own_identity(erp)).get(getattr(face, f"{own}_tax_id")):
                sides.append((row["name"], DIRECTION_TEXT[direction], other, money))
            continue
        ours = set()
        for printed in filter(None, (getattr(face, f"{own}_name"), getattr(face, f"{own}_tax_id"))):
            try:
                ours.add((await resolve_own_company_identity(printed))[0])
            except SalesSettlementError:
                ours.add("")
        if len(ours) > 1:
            raise ValueError("票面上我方的名称和税号对不上，没有记")
        if any(ours):
            sides.append((*ours, DIRECTION_TEXT[direction], other, money))
    for entity, direction, other, money in sides:
        found = await _list(erp, "VAT Invoice", ["name"], [["payer_entity", "=", entity], ["direction", "=", direction],
                                                          ["invoice_no", "=", face.number], ["docstatus", "=", 1]])
        if original_for and (not found or found[0]["name"] != original_for) or not found and face.date < since:
            continue
        if preview:
            booked += found or [{"name": f"{entity}{direction}票 {face.number}"}]
            continue
        body = {"invoice_no": face.number, "payer_entity": entity, "posting_date": face.date, "party_name": getattr(face, f"{other}_name"),
                "party_tax_id": getattr(face, f"{other}_tax_id"), "net_total": str(face.net), "tax_amount": str(face.tax),
                "grand_total": str(face.total), "invoice_type": invoice_type_option(face.invoice_type), "basis": "按办公文件里的发票原件记",
                **({"archive_import": True} if found else {"invoice_status": "正常", "auto_allocate": True,
                   **({"return_against": face.original_number} if face.is_red else {})})}
        if original_for:
            body.pop("invoice_type")
            body.update(original_for=original_for, attachments=["original"], files={"original": {"file_name": name, "content": base64.b64encode(content).decode()}})
        try:
            booked.append(await erp.call(f"bizhub_erp.{money}.put_vat_invoice", payload=json.dumps(body, ensure_ascii=False)))
        except LedgerError as exc:
            raise ValueError(f"这张发票没记上：{exc}") from exc
    return booked


async def tax_match_status(erp, *, company: str, direction: str) -> dict:
    """票账配对三类：有票无账（有效税票还有未分配额）、有账未配票（要开票的发票还差税票）、已全额分配。
    应收应付余额按往来科目币种分别合计，不与税票互相推断。本人权限直读。"""
    if direction not in DIRECTION_TEXT:
        raise ValueError("方向只认 issued 或 received")
    doctype = INVOICE_DOCTYPE[direction]
    vats = await _list(erp, "VAT Invoice", ["name", "invoice_no", "grand_total", "unallocated_amount", "invoice_status"],
                       [["company", "=", company], ["direction", "=", DIRECTION_TEXT[direction]], ["docstatus", "=", 1]])
    needs = await ticket_gaps(erp, doctype, company)
    party = "customer_name" if direction == "issued" else "supplier_name"
    balances = await _list(erp, doctype, ["name", "posting_date", party, "outstanding_amount", "party_account_currency"],
                           [["company", "=", company], ["docstatus", "=", 1]])
    ticket_only = [{"vat_invoice": row["name"], "invoice_no": row["invoice_no"],
                    "unallocated": str(_money(row.get("unallocated_amount")))}
                   for row in vats if _money(row.get("unallocated_amount")) and row.get("invoice_status") != "已作废"]
    said = {row["name"]: f"{row.get('posting_date') or ''} · {row.get(party) or ''}" for row in balances}  # 页面写哪天、哪一家，不写内部单号
    invoice_only = [{"invoice": row["name"], "label": said.get(row["name"], ""), "currency": row.get("currency"), "unmatched": str(row["left"])} for row in needs if row["left"]]
    outstanding: dict[str, Decimal] = {}
    for row in balances:
        key = str(row.get("party_account_currency") or "")
        outstanding[key] = outstanding.get(key, Decimal(0)) + _money(row.get("outstanding_amount"))
    unmatched: dict[str, Decimal] = {}
    for row in invoice_only:
        unmatched[str(row["currency"] or "")] = unmatched.get(str(row["currency"] or ""), Decimal(0)) + Decimal(row["unmatched"])
    return {"direction": direction, "ticket_without_invoice": ticket_only, "invoice_without_ticket": invoice_only,
            "fully_allocated_invoices": len(needs) - len(invoice_only),
            "unallocated_ticket_total": str(sum((Decimal(r["unallocated"]) for r in ticket_only), Decimal(0))),
            "unmatched_invoice_total_by_currency": {k: str(v) for k, v in unmatched.items()},
            "party_outstanding_by_currency": {k: str(v) for k, v in outstanding.items()}}


__all__ = ["Carrier", "attach_carriers_apply", "intake_preview", "own_identity", "record_original", "tax_match_status"]
