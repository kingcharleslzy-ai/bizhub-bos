"""网页、手机投的原件，每次投递眼下是什么结果，只在这里判：投单窗口、首页、工作台、手机都照这里的话显示（#5268）。

为什么放后台：网页原来拿张数和状态字样自己拼，两张不相干的单能拼成“收货和应付都记了”，作废的还写“记好了”，点了不入账的
催人重投。读没读完认消息本身，在等谁认工作台那张报表，记没记上认账本此刻的单，三样都是正本，不另存一份。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json
import re
from typing import Any

from backend.config import settings
from backend.modules.platform.operations.public import (
    ErpClient, LedgerError, document_label, read_attention_board,
)
from backend.modules.platform.source_ingress.public import message_store

# 收货、发货会带着把应付、应收一起记上：两张真有关联才合成一句，应付应收从货单里点过去。
_BOOKED_TOGETHER = {
    "Purchase Receipt": ("Purchase Invoice", "purchase_receipt", "收货和应付都记了"),
    "Delivery Note": ("Sales Invoice", "delivery_note", "发货和应收都记了"),
}
# 单子上哪家、多少钱取哪一栏。没列的（盘点、库存单这类）只说是什么单。
_PARTY_AND_AMOUNT = {
    "Purchase Receipt": ("supplier_name", "grand_total"), "Purchase Invoice": ("supplier_name", "grand_total"),
    "Purchase Order": ("supplier_name", "grand_total"), "Delivery Note": ("customer_name", "grand_total"),
    "Sales Invoice": ("customer_name", "grand_total"), "Sales Order": ("customer_name", "grand_total"),
    "Payment Entry": ("party_name", "paid_amount"), "VAT Invoice": ("party_name", "grand_total"),
    "Subcontracting Receipt": ("supplier_name", "total"), "Subcontracting Order": ("supplier_name", "total"),
    "Journal Entry": (None, "total_debit"),
}
_SUBMITTED = {*_PARTY_AND_AMOUNT, "Stock Entry", "Stock Reconciliation"}
_FIRST = {"ask": 0, "waiting": 1, "failed": 2, "reading": 3, "done": 4, "none": 5}
# 只有还在读的才隔几秒再看；等人定、没读成这些一动就有推送，不空转（#5268）。
AGAIN_READING, AGAIN_CHECKING = 5, 30


def _line(state: str, text: str, *, word: str = "", **extra: Any) -> dict[str, Any]:
    words = {"reading": "正在看", "ask": "有一句要问您", "waiting": "等别人定", "done": "记好了", "none": "不用记", "failed": "没读成"}
    return {"state": state, "word": word or words[state], "text": text, **extra}


async def submission_results(erp: Any, user: str, submissions: list[list[Any]]) -> list[dict[str, Any]]:
    """``submissions``：每次投递一组消息（投得多的分几批收，一批一条）。``erp`` 是投的人本人的登录：哪家、多少钱、能不能答都按他看得到的说。"""
    rows = [row for batches in submissions for row in batches]
    repeats = await _repeats([row.id for row in rows if row.parsed_type == message_store.IGNORE_TYPE and not row.links])
    vouchers = await _vouchers(erp, {pair for row in rows for pair in (*row.links, *repeats.get(row.id, ((), ))[0]) if pair[0] != "Contact"})
    failed = [row.id for row in rows if row.parse_status in message_store._FAILED_STATES and row.status == "Open" and not row.links]
    unfinished = [row for row in rows if _undecided(row)]
    owners = await _owners() if failed or unfinished else set()
    failures, matters, running = await asyncio.gather(
        _failures(failed, user in owners), _matters(user, owners, unfinished), _running(unfinished))
    return [await _result(batches, vouchers, failures, matters, running, repeats) for batches in submissions]


async def _repeats(numbers: list[int]) -> dict[int, tuple[list[tuple[str, str]], str]]:
    """没另外记账的那几张，照读单交回来的说：是账上哪张单，没写是哪张的给它写的理由（#5310）。
    original 那一栏填的是相关的订单、原单，不是这张记成的单，不算。"""
    batches = await message_store._latest_batches(numbers, blobs=("result_json",)) if numbers else {}
    found = {}
    for number, (_member, batch) in batches.items():
        read = ((json.loads(batch.result_json or "{}") or {}).get("inference_tool_trace") or {}).get("simple_reader") or {}
        said = [record for record in read.get("records") or [] if record.get("action") in ("context", "ignore")
                and f"wechat:{number}" in (record.get("source_refs") or ())]
        pairs = dict.fromkeys(tuple(str(ref).split(":", 1)) for record in said
                              for key, ref in (record.get("formal_refs") or {}).items() if key != "original")
        found[number] = [pair for pair in pairs if len(pair) == 2 and pair[0] in _SUBMITTED], "".join(str(record.get("reason_zh") or "") for record in said[:1])
    return found


def _queued(row: Any) -> bool:
    return row.parse_status not in {*message_store._DONE_STATES, *message_store._CLOSED_STATES, *message_store._FAILED_STATES,
                                    *message_store._RECALLED_STATES, "pending_review"}


def _undecided(row: Any) -> bool:
    """读完了、还没个说法的：要去工作台那张报表看在等谁。"""
    return row.parse_status == "pending_review" or (row.parse_status in message_store._DONE_STATES and row.status == "Open")


async def _result(batches, vouchers, failures, matters, running, repeats) -> dict[str, Any]:
    own = {row.id: [vouchers[pair] for pair in row.links if pair in vouchers] for row in batches}
    recorded = list({voucher["document"]: voucher for row in batches for voucher in own[row.id]}.values())
    # 跟着货单一起记上的应付、应收不单列；这一次里没有它的货单，才自己占一行。
    along = {bill for voucher in recorded for bill in voucher["bills"]}
    lines = [voucher["line"] for voucher in recorded if voucher["document"] not in along]
    main = sum(line["state"] == "done" for line in lines)
    received = sum(len(row.source.get("media") or ()) for row in batches)
    queued = [row for row in batches if _queued(row) and row.source.get("media_status") == "ready"]
    readable = not queued or _reader_ready()
    if not readable:
        lines.append(_line("reading", "单子收好了，接上能看图的大模型才会读"))
    elif queued and len(batches) > 1:
        # 没读完的那几批，减掉已经记好的；还在读就至少还有一张。
        left = sum(max(1, len(row.source.get("media") or ()) - len({voucher["document"] for voucher in own[row.id]} - along)) for row in queued)
        lines.append(_line("reading", f"收了 {received} 张，{f'记成 {main} 张单，' if main else ''}还有 {left} 张没读完"))
    elif queued:
        lines.append(_line("reading", await _queue_text(queued[0])))
    for row in batches:
        if row not in queued:
            pairs, why = repeats.get(row.id, ((), ""))
            same = [vouchers[pair] for pair in pairs]
            bills = {bill for voucher in same for bill in voucher["bills"]}
            lines += _batch_line(row, bool(own[row.id]), failures, matters, running,
                                 [voucher["line"] for voucher in same if voucher["document"] not in bills], why)
    if any(line["word"] != "不用记" for line in lines):
        lines = [line for line in lines if line["word"] != "不用记"]
    unique = {(line["state"], line["text"], line.get("name") or line.get("key") or ""): line for line in lines}
    lines = sorted(unique.values(), key=lambda line: _FIRST[line["state"]])
    # 几件原件记成几张单不一定一样多。对不上就说出来，别让人以为漏了。
    short = main and main < received and all(line["state"] == "done" for line in lines)
    note = f"投了 {received} 件，记成 {main} 张单。没单独记的，是同一张单的另一页、跟着货单一起记的发票，或者看着不用记。" if short else ""
    reading = any(line["state"] == "reading" for line in lines)
    first = batches[0]
    return {"receipt": first.id, "communication": first.name, "source": first.source, "received": received,
            "lines": lines, "note": note, "needs_reader": not readable,
            "check_again": AGAIN_READING if queued and readable else AGAIN_CHECKING if reading else None}


def _batch_line(row, recorded: bool, failures, matters, running, same, why) -> list[dict[str, Any]]:
    state = row.parse_status
    if state in message_store._RECALLED_STATES:
        return [_line("none", "已经撤回了", word="已撤回")]
    if row.source.get("media_status") != "ready":
        return [_line("failed", "原件没收齐，请再投一次")]
    if found := matters.get(row.name):
        return found
    if state == "pending_review":
        return [_line("reading", "读完了，还有一处正在核对")]
    if recorded:
        return []
    if state in message_store._FAILED_STATES and row.status == "Open":
        failure = failures.get(row.id) or {}
        reason = str(failure.get("reason") or "").strip().split("\n")[0].rstrip("。.")
        if not re.search(r"[\u4e00-\u9fff]", reason) or re.search(r"[A-Za-z][_:][A-Za-z]", reason):
            reason = "自动读单没通过，还没入账"  # 程序里的报错代号投的人看不懂，原话留在工作台那件里
        return [_line("failed", f"{reason}。拍清楚再投一次，或者到“录入”里自己记", **({"key": failure["key"]} if failure.get("key") else {}))]
    if row.id in running:
        return [_line("reading", "读完了，还有一处正在核对")]
    if same:
        return [{**line, "state": "none", "word": "记过了" if line["state"] == "done" else line["word"],
                 "text": f"这张已经记过：{line['text']}"} for line in same]
    if state == "skipped" or (state == "parsed" and row.parsed_type == message_store.IGNORE_TYPE):
        return [_line("none", f"没另外记：{why}" if why else "看着不是要记的单子。要是单子，拍清楚再投一次")]
    if state == "reviewed" or state in message_store._FAILED_STATES:  # 人看过点了不入账的，不催再投
        return [_line("none", "看过了，定了不入账")]
    return [_line("none", "看过了，没有要另外记的单")]


def _reader_ready() -> bool:
    from backend.modules.platform.agent_runtime.public import generic_reader_ready

    return generic_reader_ready()


async def _queue_text(row) -> str:
    """读单一次一张。只说“没读完”，人不知道是在排队还是坏了，会重复投；告诉他前面还有几张（只给张数，不露别人交的是什么）。"""
    ahead = await message_store.count_messages(groups=[*settings.group_list, message_store.DIRECT_GROUP],
                                               states=["agent_pending"], until=row.occurred_at) if row.occurred_at else 0
    # 读过一回没读成、正等着重来的：照实说，不然人只看见“正在看”，等久了又投一次（#5310）。
    _member, batch = (await message_store._latest_batches([row.id])).get(row.id, (None, None))
    if batch and str(batch.failure_category or "").startswith("model_"):
        return "模型那边没回话，过一会儿会自动再读，不用重投"
    return f"收到了，前面还有 {ahead} 张" if ahead else "收到了，正在看"


async def _failures(numbers: list[int], owner: bool) -> dict[int, dict[str, Any]]:
    """没读成的写明为什么。工作台上点得了“重读”“自己记完了结”的是老板，给他点过去的那件。"""
    from backend.modules.platform.agent_runtime.public import open_wechat_read_failures

    found = await open_wechat_read_failures(numbers) if numbers else {}
    return {number: {**row, "key": f"duty:{row['incident_key']}" if owner else ""} for number, row in found.items()}


async def _owners() -> set[str]:
    ledger = ErpClient.for_reader_records()
    try:
        return {row["name"] for row in await ledger.list("User", fields=["name"], live=True, filters=[
            ["enabled", "=", 1], ["Has Role", "role", "=", settings.erpnext_owner_role]])}
    finally:
        await ledger.close()


async def _running(rows: list[Any]) -> set[int]:
    """读完了但整批还没跑完的：再等等，不说“不用记”。"""
    batches = await message_store._latest_batches([row.id for row in rows]) if rows else {}
    return {number for number, (member, _batch) in batches.items() if member.coverage_status in message_store._SELF_UNRESOLVED_COVERAGE}


async def _matters(user: str, owners: set[str], rows: list[Any]) -> dict[str, list[dict[str, Any]]]:
    """每条消息在工作台上停着的事，说成这个人看得懂的一句：问他的、等别人的、正在核对的。"""
    if not rows:
        return {}
    ledger = ErpClient.for_reader_records()
    try:
        board = await read_attention_board(ledger)
        if board is None:
            return {row.name: [_line("reading", "读完了，在等谁定暂时没读到")] for row in rows}
        items = {item["key"]: item for item in board["items"]}
        found: dict[str, list[dict[str, Any]]] = {}
        for item in items.values():
            if not item.get("tab"):
                continue
            todos = [todo for key in (item["key"], *(item.get("review_sources") or ())) for todo in (items.get(key) or {}).get("rows") or ()
                     if todo.get("status") == "Open"]
            for name in {todo["reference_name"] for todo in todos if todo.get("reference_type") == "Communication"} & {row.name for row in rows}:
                found.setdefault(name, []).append({**item, "holders": {todo["allocated_to"] for todo in todos if todo.get("allocated_to")}})
        others = {person for matters in found.values() for item in matters for person in item["holders"]} - owners - {user}
        named = {row["name"]: row.get("full_name") or row["name"] for row in await ledger.list(
            "User", fields=["name", "full_name"], filters=[["name", "in", sorted(others)]], live=True)} if others else {}
    finally:
        await ledger.close()
    return {name: [_matter(item, user, owners, named) for item in matters] for name, matters in found.items()}


def _matter(item: Mapping[str, Any], user: str, owners: set[str], named: Mapping[str, str]) -> dict[str, Any]:
    tab, work, holders = item["tab"], item.get("work") or {}, item["holders"]
    if tab == "duty":
        return _line("reading", "读完了，还有一处正在核对")
    if tab == "watch":
        return _line("waiting", "先放着了，到了约好的日子再看", word="先放着")
    if tab == "anomaly" and work.get("state") == "dev":
        return _line("waiting", "程序上有个地方要先修好才能记，已经交上去了", word="等修好")
    for_owner = not holders or bool(holders & owners)
    if user in holders or (user in owners and for_owner):
        # 和工作台、总管“等您回”同一句：头一句写的就是要他定什么，来龙去脉点进去看。
        question = re.sub(r"<[^>]+>", "", str((item.get("asking") or {}).get("question") or "")).strip().split("\n")[0]
        return _line("ask", question or "有一处拿不准，请您看一眼", key=item["key"])
    who = "老板" if for_owner else "、".join(named.get(person, person) for person in sorted(holders))
    return _line("waiting", "读完了，有一处要定了才能记", word=f"等{who}定")


async def _vouchers(erp: Any, pairs: set[tuple[str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
    """挂上的每张单照账本此刻的样子说。改过的指到现在有效的那张；哪家、多少钱用本人登录读，看不到的只说办到哪一步。"""
    if not pairs:
        return {}
    ledger = ErpClient.for_reader_records()
    try:
        kinds = sorted({doctype for doctype, _ in pairs})
        found: dict[tuple[str, str], dict[str, Any] | None] = {}
        for part in await asyncio.gather(*(_standing(erp, ledger, kind, {name for doctype, name in pairs if doctype == kind}) for kind in kinds)):
            found |= part
        together = await _together(ledger, {(doctype, row["name"]) for (doctype, _), row in found.items() if row and int(row["docstatus"]) == 1})
    finally:
        await ledger.close()
    result = {}
    for (doctype, original), row in found.items():
        name = str(row["name"]) if row else original
        # 没登记成要提交的单据（档案这类）没有草稿一说。
        state = "gone" if not row else {2: "cancelled", 0: "draft" if doctype in _SUBMITTED else "done"}.get(int(row["docstatus"]), "done")
        bills = together.get((doctype, name), set())
        said = _BOOKED_TOGETHER[doctype][2] if bills else document_label(doctype)
        if doctype == "Payment Entry":
            said = {"Receive": "收款", "Pay": "付款"}.get(row.get("payment_type") if row else None, said)
        if name != original and state != "cancelled":
            said += "，改过的这张才算数" if state == "done" else "，正在改，还没提交"
        party, amount = _PARTY_AND_AMOUNT.get(doctype, (None, None))
        mine = bool(row and row.get("mine"))
        facts = [row.get(party), f"{float(row[amount]):,.2f} 元" if row.get(amount) else ""] if mine else []
        word = {"draft": "还是草稿", "cancelled": "已作废", "gone": "已删掉"}.get(state, "")
        result[(doctype, original)] = {"document": (doctype, name), "bills": bills, "line": _line(
            "done" if state == "done" else "waiting" if state == "draft" else "none",
            " · ".join(filter(None, [*facts, said])), word=word, **({"doctype": doctype, "name": name} if mine else {}))}
    return result


async def _standing(erp: Any, ledger: Any, doctype: str, names: set[str]) -> dict[tuple[str, str], dict[str, Any] | None]:
    """同一种单一次查完：每张单此刻是哪一行；作废的顺着账本自带的修订链走到头；账本里没有了的是 None。
    记账那边的 current_amendment 走到草稿、断头都报错拦下，这里两样都要说得出来，所以不用它。"""
    facts = [*filter(None, _PARTY_AND_AMOUNT.get(doctype, ())), *(["payment_type"] if doctype == "Payment Entry" else [])]

    async def read(field: str, values: set[str]) -> list[dict[str, Any]]:
        # 先用本人登录读，一次带出哪家、多少钱；他看不到的再用读单账号补，只补单号和状态。
        base = list(dict.fromkeys(["name", "docstatus", field]))
        try:
            rows = [{**row, "mine": True} for row in await erp.list(
                doctype, fields=[*base, *facts], filters=[[field, "in", sorted(values)]], live=True)]
        except LedgerError as exc:
            if exc.status_code not in (401, 403):
                raise
            rows = []
        if missing := values - {str(row[field]) for row in rows}:
            rows += await ledger.list(doctype, fields=base, filters=[[field, "in", sorted(missing)]], live=True)
        return rows

    first = {str(row["name"]): row for row in await read("name", names)}
    current = {name: first.get(name) for name in names}
    following = {name for name, row in current.items() if row and int(row["docstatus"]) == 2}
    seen = set(names)
    while following:
        later = [row for row in await read("amended_from", {str(current[name]["name"]) for name in following}) if row["name"] not in seen]
        seen |= {str(row["name"]) for row in later}
        for name in list(following):
            nexts = [row for row in later if row["amended_from"] == current[name]["name"]]
            if nexts:
                current[name] = min(nexts, key=lambda row: int(row["docstatus"]) == 2)
            if not nexts or int(current[name]["docstatus"]) != 2:
                following.discard(name)
    return {(doctype, name): row for name, row in current.items()}


async def _together(ledger: Any, current: set[tuple[str, str]]) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """每张货单真挂着的、此刻有效的应付或应收。"""
    found: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for goods, (bill, link, _said) in _BOOKED_TOGETHER.items():
        names = sorted(name for doctype, name in current if doctype == goods)
        if not names:
            continue
        for row in await ledger.list(bill, live=True, fields=["name", f"`tab{bill} Item`.{link} as goods"], filters=[
                ["docstatus", "=", 1], ["is_return", "=", 0], [f"{bill} Item", link, "in", names]]):
            found.setdefault((goods, row["goods"]), set()).add((bill, row["name"]))
    return found
