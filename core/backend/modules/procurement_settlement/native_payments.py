"""读单记收款、付款，两头同一个入口：认往来方和本公司、核日期、流水号和付款方式，直接交给账本；
记过没有、挂到哪张由账本一处认（扩展包 ``money_common.put_payment``）。

为什么（#5281 第三段）：外面这一层原来收、付各写一份，币种、流水号、日期、停下来怎么问都不一样，修一头漏一头。"""

from __future__ import annotations

import re
from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from typing import Any

from backend.modules.sales_settlement.public import Ledger as SalesLedger, sales_money, structure_payment_party

from . import procurement_money
from .erpnext_ledger import Ledger


def _source(record_type: str, message_id: Any, number: str) -> str:
    """来源键：一条消息记几笔的各带自己的流水号。"""
    from backend.kernel.runtime.public import source_document_ref

    return source_document_ref("sales_payment" if record_type == "sales_payment" else "procurement_payment", "msg", f"{int(message_id)}:{number}" if number else str(int(message_id)))


async def payment_source_day(db, *, record_type: str, payload: dict[str, Any], message_id: Any) -> date | None:
    """没写日期的收付款，这条消息早先记过的就沿用记的那天，重读才认得回同一笔。
    往来方、金额不一样的不是这一笔：一条消息两笔都没写日期，以前第二笔整笔拦下（#4985）。"""
    from backend.kernel.runtime.public import canonical_bank_reference, finite_decimal
    from backend.modules.trade_core.public import ledger_party

    role = "customer" if record_type == "sales_payment" else "supplier"
    ledger = (SalesLedger if role == "customer" else Ledger).open()
    try:
        row = await ledger.current("Payment Entry", _source(record_type, message_id, canonical_bank_reference(payload.get("reference_no"))))
        doc = row and await ledger.erp.get("Payment Entry", row["name"])
    finally:
        await ledger.close()
    same = doc and finite_decimal(doc["paid_amount"]) == finite_decimal(payload.get("amount")) and (
        not payload.get(f"{role}_party_id") or doc["party"] == await ledger_party(db, payload, role))
    return date.fromisoformat(str(doc["posting_date"])[:10]) if same else None


def _prior_payment(payload, together, *, number, stated_day, mode):
    # 订单、发票等 original 只决定挂哪张，不能证明今天又付过。只有指明收付款单才交给原单认领（#5281）。
    unclear = (payload.get("paid_earlier") is None and not number and not stated_day and mode == "现金"
               and not together["rows"][together["index"]].get("formal_refs") and not together.get("payment_entry"))
    return unclear, unclear or (payload.get("paid_earlier") is True and not number)


async def _prior_question(book, request, party, *, paying):
    """只在说的是以前的钱或现金日期不明时列出旧款和退货，交给经办人辨认。
    ``distinct_from`` 是答过不是哪几张，摆出来的都答过了也照记。看的是答没答过这几张，不看谁点的：他点的可能是“建客户”“用微信付的”，
    早先那笔定金没给他看过（完工单写“已收定金 1000”，1000 记了两遍，#5072）。同一张单上另一笔（这次新付的）已记过，也不等于以前付的那笔记过。
    原来预收够这个数就自己认成旧款、不记也不说；认错了就是漏记一笔真钱，没人知道（所有者 12-27：哪张单跟哪件事有关，程序不判）。
    为什么：有张装箱单的“已预付”其实是退货抵的，被按消息日又记成一笔收款，这家全年收款多出一截（12-24，#4869）；付款那边十天前付过的定金又记一遍（#5161）。"""
    role, word, doctype, there = await book.erp.payment_history(party, company=book.config.company, paying=paying)
    if {*there} <= {*request["distinct_from"]}:
        return None
    sheets = await book.erp.list("File", live=True, order_by="creation desc", limit_page_length=1, fields=["file_name"], filters=[
        ["attached_to_doctype", "=", role], ["attached_to_name", "=", party], ["file_name", "like", "%对账%"]])
    return {"status": "ask", "kind": "alike", "names": [*there], "doctype": doctype, "other": True, "numbered": False,
        "answers": {**{f"就是 {name}（{said}）：不入账": {"disposition": "ignore_source"} for name, said in there.items()},
                    f"都不是，是另{word}的一笔：照记": {"occurrence_decision": "distinct"}},
        "fact": f"这笔 {float(request['amount']):,.2f} 元没写哪天{'付的' if paying else '到账'}，先不新记{word}款。账上{party}有：{'、'.join(there.values())}；"
                f"最近一份对账表：{sheets[0]['file_name'] if sheets else ('供应商' if paying else '客户') + '档案里没存'}。",
        "then": f"请核这笔是哪次付的，还是退货抵的：是就点“不入账”；确实是一笔还没记过的{word}款，再点“按原样入账”。"}


async def record_payment(*, record_type: str, payload: dict[str, Any], message: Any, db: Any = None,
                         source_kind: str = "", human_confirmed: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """一笔收款或付款。每一处停下来都说清哪里不对、怎么改。``human_confirmed``：人答过的才认“个人代付”，读图时不能自己认。
    没流水号的转账、承兑和付款一样，先记、备注写明没核实：所有者 12-07、12-10 定，没凭据的收付款照记。
    账本暂时连不上不在这里接，照读单现成的等待重试走、整笔不记。"""
    from backend.kernel.runtime.public import DocumentKernelError, canonical_bank_reference, canonical_decimal_text, finite_decimal, preview_only
    from backend.modules.platform.agent_runtime.public import owner_threshold, require_trade_record_module_enabled
    from backend.modules.platform.operations.public import (
        LedgerError, chosen_payment_mode, message_write_date, payment_mode_name, payment_together, recorded_question, unverified_mode_note, write_date_input)
    from backend.modules.platform.source_ingress.public import message_store
    from backend.modules.trade_core.public import NeedsAnswer, refused

    from .native_invoices import expense_account, own_entity
    from .policy import procurement_settlement_policy

    require_trade_record_module_enabled(record_type)
    receive = record_type == "sales_payment"
    role, act, ours, open_ledger = ("customer", "收", "payee_name", SalesLedger) if receive else ("supplier", "付", "payer_name", Ledger)
    result, field, ledger = {"type": record_type, "created": 0, **({"dry_run": True} if dry_run else {})}, "amount", open_ledger.open()
    try:
        amount, currency = finite_decimal(payload.get("amount")), "".join(str(payload.get("currency") or "").split()).upper()
        if amount is None or not 0 < amount < 10**12:  # 大到账本存不下的多半是把流水号读成了金额
            raise NeedsAnswer(f"这笔{act}款的金额没读对，照原件填上再入账", code="numeric_closure_failed")
        if currency not in ("", "CNY", "RMB", "人民币", "人民币元", "元", "¥", "￥"):
            field = "currency"
            raise NeedsAnswer(f"这笔{act}款写的是 {currency}，账上只记人民币。币种读错了就改对；真是外币的，换成人民币的数再入账", code="numeric_closure_failed")
        field, stated, behalf = ours, str(payload.get(ours) or "").strip(), str(payload.get("paid_on_behalf_of") or "").strip()
        if behalf and not (human_confirmed and stated):
            raise NeedsAnswer("个人替公司付的要人说过才算，还要写上是谁付的。原件上没有人这么说，“替哪家公司付”就空着")
        field, number = "reference_no", canonical_bank_reference(payload.get("reference_no"))
        await structure_payment_party(db, payload=payload, source_scope=str(message.group_name or ""))
        # 写前核过主档状态和角色，直接用这次核到的账本档名。
        party = payload[f"{role}_canonical_name"]
        # 没写付款方式的先看客户档：勾了“现结”的就是现金，不留空、不问。为什么：现结客户的一笔现金记进了银行户，挂了八天（12-18，#5041）。
        # 更正已记的那笔不套（``payment_entry``）：这次没写，照旧用原来那笔的方式，不把核实过的转账改成现金。
        stated_day, _ = write_date_input(payload, "payment_date")
        day = await message_write_date(db, payload, message, "sales_payment" if receive else "procurement_payment", field="payment_date", aliases=("business_date",))
        together = await payment_together(message, record_type=record_type, role=role, original=payload.get("original"), own={
            "party": party, "amount": str(amount), "day": day.isoformat(), "number": number})
        # 微信、支付宝的付款页不印付款方：没印就按账本这家公司认，以前停在“付款方看不清”，点入账也过不去（#4795）。收款按回单认户，更正不补默认主体。
        entity = "" if not stated and (receive or "payment_entry" in together) else await own_entity(ledger.erp, behalf or stated or ledger.config.company, field=ours, **(
            {"what": f"回单上的{act}款方"} if stated else {"what": "回单上没写是谁付的，按账本的公司名认，", "code": "source_required_field_missing"}))
        said = payment_mode_name(payload.get("payment_method"))
        account_no = str(payload.get("payee_account_no") or "").strip() if receive else ""
        bank = payload.get("bank_account")
        in_cash = receive and not (said or account_no or bank or number) and "payment_entry" not in together and await ledger.settles_in_cash(party)
        # 换图跨日时，程序补的消息日不能证明今天又付了一笔。没说清的现金凭据先让原来的查账入口摆出这家的旧款（#5281）。
        row = together["rows"][together["index"]]
        method = "现金" if in_cash else said
        unclear_cash, look_first = _prior_payment(payload, together, number=number, stated_day=stated_day, mode=method)
        mode = await chosen_payment_mode(method, ask_unstated=bool(owner_threshold("procurement_settlement", "ask_unstated_payment_method")) and not look_first)
        if number and mode not in ("", "现金") and len(re.sub(r"[^0-9A-Z]", "", number)) < 6:
            raise NeedsAnswer(f"流水号“{number}”太短，认不出是哪一笔。照原件改对；凭证上没有流水号就空着")
        numbers = list(dict.fromkeys(int(value) for value in (message.id, *(payload.get("source_message_ids") or ()), *(payload.get("linked_context_message_ids") or ())) if str(value).strip().isdigit()))
        if missing := {*numbers} - {*await message_store.get_messages(numbers)}:
            raise NeedsAnswer(f"来源消息 {'、'.join(map(str, sorted(missing)))} 找不到了，先没记")
        expense, notes = None, str(payload.get("notes") or "").strip()
        before = payload.get("business_classification") == "opening_debt" and not receive
        if before or payload.get("business_classification") == "expense":  # 写明是费用的：没有应付可挂时账本当场记成费用，科目在这里先定好（#5047）；付开账前的欠款同一条路，记到权益科目（#5342）
            account = await expense_account(ledger.erp, ledger.config.company, payload.get("expense_account"), before=before)
            field = field if account else "expense_account"  # 有应付可挂的用不着科目；真要另记一笔费用时，账本才停下来请人选
            expense = {"account": account, "item_name": str(payload.get("item_name") or "").strip() or ("以前的欠款" if before else "经营费用"), **({"opening": True} if before else {})}
        field = "original" if payload.get("original") else field  # 说了付的是哪张、账上对不上的，改的是“原单号”
        request = {
            **({"payee_account_no": account_no} if account_no else {}), **({"bank_account": bank} if bank else {}),
            role: party, "posting_date": day.isoformat(), "amount": str(amount), "mode_of_payment": mode, "reference_no": number, "entity": entity,
            "source_key": _source(record_type, message.id, number), "source_message": str(int(message.id)), "days": 3, **together,
            # 没说付的是哪张：按单据日期从早到晚挂、备注写明，挂不下的留作预收预付（所有者 11-19）。
            "auto_allocate": True, "expense": expense, "evidence_message_ids": numbers, "basis": "；".join(filter(None, (
                f"{stated}个人代付" if behalf else "", notes, "现结客户，按现金记" if in_cash else "",
                procurement_settlement_policy().cash_payment_note if mode == "现金" and not receive else "", unverified_mode_note(mode, notes, together)))),
        }
        write = sales_money.receive_payment if receive else procurement_money.pay_supplier
        question = await _prior_question(ledger, request, party, paying=not receive) if look_first else None
        # 有旧款待认时只预览，已认出重送或有更具体的冲突时，照账本回执办理。
        with preview_only() if dry_run or question else nullcontext():
            seen = await write(request, db=db)
        if question and seen.get("status") not in ("already_done", "ask"):
            seen = question
        if seen.get("status") == "choose_bank":
            raise NeedsAnswer.choose_bank(party, amount, seen["banks"], receive=receive)
        field = "amount"
        if seen.get("status") == "ask":
            if unclear_cash:  # 没有旧款指向，不能让系统拿“以前已付”的快捷答复替人选。
                seen.pop("answers", None)
            # 查旧款也会列退货抵款。凭据回挂只能按当时列出的单据类型和范围重核，发票没有收付方向栏（#5281）。
            where = {"company": ledger.config.company}
            if seen.get("doctype") == ("Sales Invoice" if receive else "Purchase Invoice"):
                where["is_return"] = 1
            else:
                where.update(party_type=role.title(), payment_type="Receive" if receive else "Pay")
            asked = recorded_question(seen, amount=canonical_decimal_text(Decimal(str(amount))), rows=[row], where=where)
            raise NeedsAnswer(asked.pop("say"), code="formal_relation_ambiguous", identity=asked.pop("occurrence_identity"), **asked)
        name, done = seen.get("name"), seen.get("status") == "already_done"
        if done and receive and entity and (was := (await ledger.erp.get("Payment Entry", name, live=True)).get("payer_entity") or "") != entity:
            # 只改收款主体不算重复：静默当成记过，钱就一直挂在旧银行户上。
            field = ours
            raise NeedsAnswer(f"这笔收款已经记过（{name}），当时记的是“{was or '没写'}”收的，这次写的是“{entity}”。真收错了主体，用更正把收款主体和银行户头一起改；没错就把“我方收款主体”改回去", code="source_text_conflict")
    except (TypeError, ValueError, DocumentKernelError, LedgerError) as exc:
        return refused(result, exc, field=field)
    finally:
        await ledger.close()
    return {**result, "payment_ref": name, "created": int(not done), "deduplicated": done, "evidence_message_ids": numbers}
