"""读单记发票：开出的、收到的都归档，对得上的挂到应收应付；收到的票没有应付时，点一下按票面补记一张。

为什么（#4807 第四步）：销售和发票分家（所有者定），开出的票只做税务归档，挂不上不停；收到的票常常就是唯一的凭据
（买办公用品没有收货单），只归档就会漏记应付，所以挂不上要停下来问。写账全走现成的 ``put_vat_invoice`` 和账本自带的
采购发票，这里只管认、挂、停。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.modules.platform.agent_runtime.public import (
    MASTER_DATA_ROOT_FIELDS, extend_object_schema, record_spec, strict_object_schema,
)
from backend.modules.sales_settlement.public import INVOICE_ORIGINAL_FIELD, INVOICE_STATUS_FIELD, structure_payment_party
from backend.modules.trade_core.public import ROUNDING_TAIL

_CENT, _TEXT, _NUMBER = Decimal("0.01"), {"type": ["string", "null"]}, {"type": ["number", "null"]}

EXPENSE = ":expense:"  # 付费用时当场补记的应付，来源键里带这一段（账本 procurement_money.pay_supplier）
EXPENSE_ACCOUNT_FIELD = {**_TEXT, "description": (  # 收票、付款共用一句
    "是什么费用：在账上科目（Account，root_type=Expense、is_group=0）里选一个最贴切的，写它的 name；买来入库的货、分不出的留空")}

# 人在卡上答的“这张票记到哪”，模型看不到。new_party：点了“建档并记”，供应商刚建。
PAYABLE_CHOICE = {"payable": {"type": ["string", "null"], "enum": ["existing", "new", "new_party", None]}}


@dataclass(frozen=True)
class Side:
    direction: str
    invoice: str
    party_type: str
    role: str
    own: str
    other: str


SIDES = {"issued_invoice": Side("销项", "Sales Invoice", "Customer", "customer", "销售方", "应收"),
         "received_invoice": Side("进项", "Purchase Invoice", "Supplier", "supplier", "购买方", "应付")}


async def invoice_party(db, *, payload: dict[str, Any], source_scope: str) -> dict[str, Any]:
    """认准票上的对方。开出的票认不出客户就停下问；收到的票先归档不问的，认不出供应商也先存，账本按税号、全称再认一遍。
    为什么：票停在外面会漏抵税；存下没认出来的，“取得发票”页和账本自带的“分不下”提醒里都看得见（#5306）。"""
    from backend.modules.master_data.public import TradeMasterDataError
    from backend.modules.platform.agent_runtime.public import owner_threshold

    try:
        return await structure_payment_party(db, payload=payload, source_scope=source_scope)
    except TradeMasterDataError:
        # 选中了档案却停用、查不到的照样停下问：那不是没认出来，先存会照全称另建一家。
        if "supplier_name" not in payload or payload.get("supplier_code") or owner_threshold("procurement_settlement", "ask_unmatched_invoice"):
            raise
        return payload


def invoice_record_specs() -> tuple[Any, ...]:
    """读单看到的两种发票。"""
    from backend.modules.platform.operations.public import INVOICE_TYPES

    def spec(record_type: str, description: str, extra: dict[str, Any], owner_only: dict[str, Any]):
        side = SIDES[record_type]
        other = "购买方" if side.own == "销售方" else "销售方"

        def enrich(_spec, schema):  # 认人写回的编号，和人在卡上选的那一栏；模型看不到
            extend_object_schema(schema, {**MASTER_DATA_ROOT_FIELDS, **owner_only})
            schema["required"] = [name for name in schema["required"] if name not in ("original", "invoice_status", "invoice_date", "notes")]  # 早先停下来的卡没有这几栏，照样点得了
            return schema

        return record_spec(
            record_type, agents=("generic-reader", "trade-ledger-agent"), owner=record_type, effect="write", compiler=record_type, context=(),
            identity=("invoice_number",), description=description, answerable_relation_fields=tuple(owner_only), owner_schema_enricher=enrich, owner_master_data=invoice_party,
            facts=strict_object_schema({
                "own_name": {**_TEXT, "description": f"票上{side.own}的名称，照票面写（应当是本公司）；数电发票购买方在左、销售方在右，别对调"},
                "own_tax_id": {**_TEXT, "description": f"票上{side.own}的税号"},
                f"{side.role}_name": {**_TEXT, "description": f"票上{other}的名称，照票面写"},
                f"{side.role}_code": {**_TEXT, "description": f"对方在账上的档名（{side.party_type} 的 name），先按税号、再按名称查到才写，认不出留空"},
                f"{side.role}_tax_id": {**_TEXT, "description": f"票上{other}的税号"},
                "invoice_date": {**_TEXT, "description": "开票日期，照票面写成 YYYY-MM-DD"},
                "invoice_number": {**_TEXT, "description": "发票号码，照票面逐位写，数电发票是 20 位，连着的 0 别漏，看不清的别补；旧式纸票只写发票号码，不带发票代码"},
                "invoice_type": {**_TEXT, "enum": [*sorted(INVOICE_TYPES), None], "description": "票种"},
                "invoice_status": INVOICE_STATUS_FIELD,
                "net_total": {**_NUMBER, "description": "合计的不含税金额；红字票写负数"},
                "tax_amount": {**_NUMBER, "description": "合计的税额；免税、不征税写 0，红字票写负数"},
                "grand_total": {**_NUMBER, "description": "价税合计（小写）；红字票写负数"},
                "original_invoice_number": {**_TEXT, "description": "红字票上写的被红冲的蓝字发票号码；蓝字票留空"},
                **extra,
                "face_lines": {"type": "array", "description": "票面货品行，照票面逐行写", "items": strict_object_schema({
                    "name": _TEXT, "spec": _TEXT, "unit": _TEXT, "quantity": _NUMBER,
                    "amount": {**_NUMBER, "description": "这一行的不含税金额"}, "tax_amount": _NUMBER})},
                "notes": {**_TEXT, "description": "票面备注照抄；对到哪几张单，凭什么认的也写在这里"},
            }))

    return (
        spec("issued_invoice", "开出去的发票；销售方是本公司，只归档、对应收，不当销售单", {"original": INVOICE_ORIGINAL_FIELD}, {}),
        spec("received_invoice", "收到的发票；购买方是本公司，挂到应付上", {
            "expense_account": EXPENSE_ACCOUNT_FIELD},
             PAYABLE_CHOICE),
    )


def _money(payload: dict[str, Any], name: str) -> Decimal | None:
    try:
        return None if payload.get(name) in (None, "") else Decimal(str(payload[name])).quantize(_CENT)
    except InvalidOperation:
        return None


def _day(payload: dict[str, Any]) -> str:
    """开票日照票面，不是收到票那天；没读出来就停下问。早先停下的卡这一天写在 ``business_date``。"""
    return str(payload.get("invoice_date") or payload.get("business_date") or "")[:10]


async def ticket_gaps(erp, doctype: str, company: str, *, party: str = "") -> list[dict[str, Any]]:
    """要开票的应收（应付），从早到晚，各带还差多少票（``left``，配满是 0）。认法在账本一处，和按先后挂票同一份；“收票”页和读单共用。"""
    rows = await erp.read_method_get("bizhub_erp.money_common.vat_gaps", doctype=doctype, company=company, party=party)
    return [{**row, "left": Decimal(str(row["left"])).quantize(_CENT)} for row in rows or ()]


def matching(rows: list[dict[str, Any]], total: Decimal) -> list[dict[str, Any]]:
    """正好等于票额的一张，或从早到晚头几张加起来正好；没有就是空的。"""
    if one := next((row for row in rows if abs(row["left"] - total) <= ROUNDING_TAIL), None):
        return [one]
    return next((rows[:count] for count in range(2, len(rows) + 1)
                 if abs(sum(row["left"] for row in rows[:count]) - total) <= ROUNDING_TAIL), [])


def _payable(payload: dict[str, Any], *, company: str, entity: str, supplier: str, number: str, day: str, total: Decimal, account: str, message_id: int) -> dict[str, Any]:
    """按票面补记的应付：账本自带的采购发票，每行只写品名和费用科目，不动库存。跟着存票那一次一起提交。"""
    from backend.modules.trade_core.public import digest_json

    key = "bos:invoice:" + digest_json([company, supplier, number])
    lines = [(line, amount + (_money(line, "tax_amount") or 0)) for line in payload.get("face_lines") or []
             if (amount := _money(line, "amount")) is not None]
    if sum(value for _, value in lines) != total or any(value <= 0 for _, value in lines):  # 逐行加不回合计（折扣行、没读全）：记成一行，钱以合计为准
        lines = [((payload.get("face_lines") or [{}])[0], total)]
    return {"doctype": "Purchase Invoice", "note": f"按发票 {number} 补记，没有收货单", "doc": {
        "bizhub_source_key": key, "bizhub_source_message": str(message_id), "posting_date": day, "set_posting_time": 1,
        "company": company, "payer_entity": entity, "supplier": supplier, "bill_no": number, "bill_date": day, "due_date": None,
        "allocate_advances_automatically": 1, "items": [{
            "item_name": str(line.get("name") or f"发票 {number}")[:140], "qty": 1, "uom": "Nos", "conversion_factor": 1, "rate": float(value),
            "expense_account": account, "description": " ".join(str(line[key]) for key in ("name", "spec", "quantity", "unit") if line.get(key)) or f"发票 {number}",
        } for line, value in lines]}}


def _face(payload: dict[str, Any]) -> tuple[str, str, dict[str, Decimal]]:
    """票面自己说得通：号码、日期、三个金额都有，不含税加税额等于价税合计。三个数只读出两个的减出第三个；只读出一个就停下问，不拿税率倒推。"""
    from backend.kernel.runtime.public import canonical_invoice_number
    from backend.modules.platform.operations.public import invoice_type_text
    from backend.modules.trade_core.public import NeedsAnswer

    number = canonical_invoice_number(payload.get("invoice_number"))
    net, tax, total = (_money(payload, name) for name in ("net_total", "tax_amount", "grand_total"))
    if (net, tax, total).count(None) == 1:
        net, tax, total = total - tax if net is None else net, total - net if tax is None else tax, net + tax if total is None else total
    if missing := [(label, field) for label, field, value in (
            ("发票号", "invoice_number", number), ("开票日期", "invoice_date", _day(payload)), ("价税合计", "grand_total", total),
            ("税额", "tax_amount", tax), ("不含税金额", "net_total", net)) if value in (None, "")]:
        raise NeedsAnswer(f"票上的{'、'.join(label for label, _ in missing)}没读出来，照原件填上再入账", field=missing[0][1])
    # 为什么（#4795 真模型重试）：20 位的号少读一个 0 也照样记了，同一张票再发就认不出来，票号也对不上税务局。
    # 带 identity 就只问人、不回给读单，免得它补一位凑够 20 位；点“按原样入账”不放行，票种读错的在卡上改票种。
    kind = invoice_type_text(payload.get("invoice_type"))
    # 只拦认出是数电发票的：没写票种的、老纸票（发票代码拼在号前正好 18 位）、纸质机票火车票照收，境外票、财政票据的长号也照收。
    if kind.startswith("数电发票") and not (number.isdigit() and len(number) == 20):
        raise NeedsAnswer(f"发票号 {number} 是 {len(number)} 位，数电发票的号固定是 20 位数字，像是读错了。对着原件把发票号改对再入账；"
                          "不是数电发票的，把下面的票种改对", identity={"doctype": "VAT Invoice", "invoice_number": number, "defaults": {"/invoice_type": kind or None}})
    if net + tax != total or not total:
        raise NeedsAnswer(f"票面金额对不上：不含税 {net:,} 加税额 {tax:,} 是 {net + tax:,}，价税合计却是 {total:,}。照原件改对再入账",
                          code="source_text_conflict", field="grand_total")
    original = canonical_invoice_number(payload.get("original_invoice_number")) if total < 0 else ""
    return number, original, {"net_total": net, "tax_amount": tax, "grand_total": total}


async def _about_goods(message_id: int, ticket: str) -> bool:
    """这条消息不是送票来的，说的是票以外的事：没带图、没带文件，或者先前停下问的是到货、付款这些。票本来就是它送来的不算。这条消息读不到的也算，宁可多问一句。"""
    from backend.modules.platform.agent_runtime.public import review_todo_store
    from backend.modules.platform.source_ingress.public import message_store

    said = await message_store.get_message(message_id, with_links=True)
    if said and ("VAT Invoice", ticket) in said.links:
        return False
    return not said or not (said.media or said.image_paths or said.source.get("media")) or any(
        review.suggested_type not in SIDES for review in await review_todo_store.list_reviews("wechat", source_ids=[str(message_id)]))


async def record_invoice(*, record_type: str, payload: dict[str, Any], message: Any = None, db: Any = None,
                         source_kind: str = "", dry_run: bool = False) -> dict[str, Any]:
    """一张发票：核票面和本公司 → 认同一张 → 挂应收应付 → 归档。每一处停下来都说清哪里不对、点哪个。
    邮件来的没有群消息，``message`` 空着。

    收到的票对不上应付，停下问还是先归档，看 ``ask_unmatched_invoice``（业务阈值表，规则页能改）：先归档的由账本按先后挂、备注写明。
    没认出往来方的一律先归档，账本按税号、全称认，没有就按全称建档。为什么：票先存下、对不上再补挂不误事，停在外面会漏抵税（#5290）。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.config import settings
    from backend.modules.master_data.public import default_normalize_name
    from backend.modules.platform.agent_runtime.public import distinct_answers, owner_threshold
    from backend.modules.platform.operations.public import (
        LedgerError, call_ledger_method, invoice_status_option, invoice_type_option, link_source_messages, printed_face_lines)
    from backend.modules.trade_core.public import AS_ASKED, NOT_BOOKED, NeedsAnswer, filled, ledger_party, refused

    from .erpnext_ledger import Ledger
    from .ledger_documents import supplement_ledger_purchase

    resolve = get_runtime_registry().resolve_capability
    side, company = SIDES[record_type], settings.erpnext_company
    result = {"type": record_type, "created": 0, "erp_doctype": "VAT Invoice", **({"dry_run": True} if dry_run else {})}
    numbers = sorted({*((int(message.id),) if message else ()), *(int(value) for value in payload.get("source_message_ids") or [])})
    erp, name, bill, recorded, told = resolve("platform.operations.composition", "ErpClient").from_settings(), "", None, None, ""
    # 人工更正指明了改哪张的，就改那张：票号读错改正时按新号查不到它，会另开一张。
    amends = str(payload.get("amends_ledger_document") or "")
    correction, write = bool(amends), f"bizhub_erp.{'sales' if side.role == 'customer' else 'procurement'}_money.put_vat_invoice"

    async def confirmed(identity: dict[str, Any]) -> bool:
        return identity in await distinct_answers(record_type, int(message.id))

    try:
        number, reversed_no, face = _face(payload)
        total, money = face["grand_total"], {field: str(value) for field, value in face.items()}
        entity = await own_entity(erp, payload.get("own_name"), payload.get("own_tax_id"), what=f"票上的{side.own}")
        party = await ledger_party(db, payload, side.role) if payload.get(f"{side.role}_party_id") else ""
        day = _day(payload)
        who = party or str(payload.get(f"{side.role}_name") or "").strip()  # 没认出是哪家的比票面名字：旧式纸票本会撞号，不比就把别家的票当成已记过
        scope = [["payer_entity", "=", entity], ["direction", "=", side.direction]]
        found = [] if amends else await erp.list("VAT Invoice", live=True, fields=["name", "posting_date", "party", "party_name", "net_total", "tax_amount", "grand_total", "unallocated_amount", "invoice_status", "invoice_type", "return_against"],
                                                filters=[*scope, ["invoice_no", "=", number], ["docstatus", "=", 1]])
        if total < 0 and found:
            # 重送可能只改标签或补原件，根本不走新票保存。先核票面号对应的生效蓝票就是原关联，修订换过单号也不能猜。
            linked = found[0].get("return_against")
            blues = await erp.list("VAT Invoice", live=True, fields=["name", "invoice_no", "docstatus", "invoice_status"],
                                   filters=[*scope, ["is_return", "=", 0]], or_filters=[["invoice_no", "=", reversed_no], ["name", "=", linked or ""]])
            matches = [row["name"] for row in blues if row["invoice_no"] == reversed_no and row["docstatus"] == 1 and row["invoice_status"] != "已作废"]
            if len(found) != 1 or not reversed_no or matches != [linked]:
                old = next((row["invoice_no"] for row in blues if row["name"] == linked), None)
                if old and old == reversed_no:
                    raise NeedsAnswer(f"红票 {number} 账上挂的蓝票号也是 {old}，但无法确认原单仍是唯一有效的一张。请核对原蓝票是否作废、修订或有重号", field="original_invoice_number")
                why = ("没写原蓝票号" if not reversed_no else f"原蓝票号 {reversed_no} 账上没有有效蓝票" if not matches else
                       f"原蓝票号 {reversed_no} 跟已挂的原单不是同一张" if len(matches) == len(found) == 1 and old else "无法唯一确认原蓝票")
                raise NeedsAnswer(f"红票 {number} 这次{why}。{f'账上挂的蓝票号是 {old}。' if old else ''}请对照原件核实原蓝票号再送", field="original_invoice_number")
        elif total < 0 and not reversed_no:
            raise NeedsAnswer("这是红字票，没写冲的是哪张蓝字发票。照原件填上原发票号再入账", field="original_invoice_number")
        if recorded := next(iter(found), None):
            name, named = recorded["name"], lambda key: default_normalize_name("party", recorded.get(key)) == default_normalize_name("party", who)
            differs = [f"{label}已记 {was}、这次 {now}" for label, was, now in (
                ("开票日期", str(recorded["posting_date"])[:10], day), *([("对方", recorded.get("party" if party else "party_name") or "没写", who)]
                                                                      if who and not named("party") and (party or not named("party_name")) else []),
                *((label, _money(recorded, field) or Decimal(0), face[field]) for label, field in (
                    ("不含税金额", "net_total"), ("税额", "tax_amount"), ("价税合计", "grand_total")))) if was != now]
            if differs and not message:  # 邮件没有地方答这一问：照旧以已记的为准，哪里不一样由账本写进那张票的时间线
                recorded = None
            elif differs:
                identity = {"doctype": "VAT Invoice", "recorded": [name], "differs": differs}
                if not await confirmed(identity):
                    raise NeedsAnswer(f"发票号 {number} 已经记过，这次不一样：{'；'.join(differs)}。以已记的为准，点“不入账”；要照这次的改，点“按原样入账”，挂多了的跟着放开。"
                                      "是两张不同的票（旧式纸票不同票本会撞号），把发票代码加在发票号前面再入账",
                                      code="duplicate_identity_conflict", identity=identity, answers={"以已记的为准，这张不入账": NOT_BOOKED},
                                      owner_answers={f"照这次的改掉已记的 {name}": AS_ASKED})
                recorded, correction = None, True
        labels = {"invoice_status": invoice_status_option(payload.get("invoice_status")), "invoice_type": invoice_type_option(payload.get("invoice_type"))}
        if recorded and (labels := {key: value for key, value in labels.items() if value not in ("", "正常", recorded.get(key))}):
            # 记过的票后来作废、红冲了，或者票种这次才看清：只改原来那张上的这两栏，挂好的不动。写“正常”的不往回改，那是作废以前的图。
            result["updated"] = 1  # 不说“改了”，预演就当成记过、什么都没变，后面真写那一步不会来
            await call_ledger_method(Ledger.open, write, {
                "invoice_no": number, "payer_entity": entity, "posting_date": day, "party": recorded["party"], "party_name": recorded["party_name"], **money, **labels,
                "basis": payload.get("notes") or f"又发来一张，{'、'.join(labels.values())}"}, preview=dry_run, db=db)
        # 票登记过不等于应付记过：后来说货到了、照那张票记，票早登记了就当成不用记，待审跟着关掉，欠款没人知道（#5281）。
        # 一点没挂过应付的，照新票那样找应付、问一句；登记时按先后挂掉一部分的，也停下问；这条消息就是送票来的，照旧不问。
        left = _money(recorded, "unallocated_amount") or Decimal(0) if recorded else Decimal(0)
        unbilled = bool(message and side.role == "supplier" and total > 0 and left > 0
                        and (labels.get("invoice_status") or recorded.get("invoice_status") or "正常") == "正常" and await _about_goods(int(message.id), name))
        if unbilled and left != total:
            raise NeedsAnswer(f"发票 {number} 登记过，已经挂了别的应付，还剩 {left:,} 元没挂。这批货的应付还没记的，先到“收票”页把这张票挂错的撤下来，再点“按原样入账”；没有要记的，点“不入账”",
                              code="formal_state_conflict", field="payable", identity={"doctype": "VAT Invoice", "recorded": [name], "left": str(left)},
                              answers={"只是又提到这张票，没有要记的": NOT_BOOKED})
        if unbilled and not (party := party or recorded["party"]):
            raise NeedsAnswer(f"发票 {number} 登记过，它的应付还没记，票上的供应商也没认出来。选好是哪一家再入账", field="supplier_name")
        if not recorded or unbilled:
            picked = []
            status = invoice_status_option(payload.get("invoice_status")) or ("" if correction else "正常")  # 票面没写状态就是正常；改票没写的沿用原票
            # 由账本挂的：开出去的蓝字票只挂到已有的销售单，认出来的只挂那几张，一张都认不出的按先后（#5178）；收到的先归档不问的也一样。
            # 哪家客户都一样挂：12-03 停过一次、12-08 定过按月对总数的不挂，所有者 12-28 都改了口，别再改回去。
            by_ledger = not correction and not unbilled and total > 0 and (side.role == "customer" or not party or status not in ("正常", "")
                                                          or not owner_threshold("procurement_settlement", "ask_unmatched_invoice"))
            if party and not correction and not by_ledger:
                rows = [row for row in await ticket_gaps(erp, side.invoice, company, party=party) if row["left"] * total > 0]
                picked = matching(rows, total)
            if not picked and not correction and not by_ledger and side.role == "supplier" and total > 0:
                account = await expense_account(erp, company, payload.get("expense_account"))
                # 付款时已经按付款记过费用的：票多半就是它的，差几毛、一张票对几笔付款，默认都挂上去，不另补一张，免得一笔费用记两遍（#5047）。
                booked_paid = lambda row: EXPENSE in str(row.get("bizhub_source_key") or "")
                rows.sort(key=lambda row: not booked_paid(row))
                choice = payload.get("payable")
                if choice in (None, "", "new_party"):
                    fresh = choice == "new_party" and not rows
                    paid, over = [row for row in rows if booked_paid(row)], total - sum(row["left"] for row in rows)
                    enough = bool(paid) or over <= 0
                    listed = "、".join(f"{row['name']}（{'付款时记的费用，' if row in paid else ''}还差票 {row['left']:,}）" for row in rows[:6]) + ("等" if len(rows) > 6 else "")
                    # 收款的和开票的不是同一个名字（顺丰分公司收几笔、总公司合开一张）：按票面补记前先把别家对得上金额的那几笔摆出来。
                    others: dict[str, list[dict[str, Any]]] = {}
                    for row in () if paid else await ticket_gaps(erp, side.invoice, company):
                        if booked_paid(row) and row["supplier"] != party:
                            others.setdefault(row["supplier"], []).append(row)
                    twins = {seller: hit for seller, group in others.items()
                             if (hit := matching(group, total) or [row for row in group if abs(row["left"] - total) < 1])}
                    twin = "、".join(f"{row['name']}（付给 {seller}，{row['left']:,}）" for seller, hit in twins.items() for row in hit)
                    # 开票的头一次见、刚建了档的也要过这一问：没问就补记，付给分公司那几笔的费用会再记一遍（样板机 12-27，两笔快递 202 元）。
                    choice = "existing" if enough else "new"
                    identity = {"doctype": "Purchase Invoice", "party": party, "invoice_number": number, "open": [row["name"] for row in rows],
                                "defaults": {"/payable": choice}, **({"twin": twin} if twin else {})}
                    if not (fresh and not twins or await confirmed(identity)):
                        raise NeedsAnswer("".join((
                            f"发票 {number} 早登记过，它的应付还没记。" if unbilled else "", f"这张票 {total:,} 元，" + (f"{party} 还没配票的应付是 {listed}，没有正好对得上的。" if rows else f"{party} 没有还没配票的应付。"),
                            f"付款时已经记过差不多的费用：{twin}，是它的票，就把供应商换成那一家再入账，不要另记。" if twin else "",
                            f"票比付款时记的多 {over:,} 元，挂上以后，多的那部分是另外买的，要另记一笔。" if paid and over >= 1 else "",
                            "就是这几张的，点“按原样入账”，从早到晚挂上去；是另外买的，把“这张票记到哪”选成“按票面补记一张应付”再入账。" if enough else
                            "货还没记的，先把送货单发进来，记完再点这张；没有别的单（比如买办公用品），" + ("" if account else "没认出是哪种费用，先选好费用科目，再") + "点“按原样入账”，按票面补记一张应付" + (f"，费用记到“{account}”，不对就在下面换一个。" if account else "。")
                            + ("有几张就是这张票的，把“这张票记到哪”选成“挂到已有的应付”再入账。" if rows else ""))),
                            code="formal_state_conflict", field="payable", identity=identity, answers={
                                # 值班台只能照抄一句：没有这句，它照着点就成了另补一张，快递费记两遍（顺丰：钱付给分公司，票是总公司开的）。
                                **{f"就是付给 {seller} 那几笔的票：供应商换成这一家，挂上去": filled(
                                    supplier_name=seller, supplier_code=seller, supplier_party_id=None, payable="existing") for seller in twins},
                                **({"就是这几张应付的票：从早到晚挂上去": filled(payable="existing")} if rows else {}),
                                "没有别的单（如办公用品）：按票面补记一张应付": filled(payable="new"),
                                **({"只是又提到这张票，没有要记的": NOT_BOOKED} if unbilled else {})})
                if choice == "existing" and not rows:
                    raise NeedsAnswer(f"{party} 没有还没配票的应付，挂不上。先把送货单发进来记上，再来点", field="payable")
                if choice == "new" and not account:
                    raise NeedsAnswer("没认出是哪种费用，选好费用科目再入账", field="expense_account")
                if choice == "existing":
                    picked = rows
                else:
                    bill = _payable(payload, company=company, entity=entity, supplier=party, number=number, day=day, total=total, account=account, message_id=int(message.id))
            # 只交候选单号和选好的顺序，账本保存时才按当时的余量分。
            hang = {"payable": bill} if bill else {"original": [row["name"] for row in picked]}
            receipt = await call_ledger_method(Ledger.open, "bizhub_erp.procurement_money.set_vat_allocations", {
                "vat_invoice": name, "basis": payload.get("notes") or "票先登记，应付后记", **hang, "evidence_message_ids": numbers}, preview=dry_run, db=db) if unbilled else await call_ledger_method(Ledger.open, write, {
                "invoice_no": number, "payer_entity": entity, "posting_date": day, "party": party, "party_name": payload.get(f"{side.role}_name"),
                "party_tax_id": payload.get(f"{side.role}_tax_id"), "invoice_type": invoice_type_option(payload.get("invoice_type")), "invoice_status": status, **money,
                "basis": payload.get("notes") or "读单记入", "correction": correction, "amends": amends, "face_lines": printed_face_lines(payload.get("face_lines")),
                **({"return_against": reversed_no} if total < 0 else {}),
                **({"original": payload.get("original"), "auto_allocate": True} if by_ledger else {} if correction and not bill else hang),
                "evidence_message_ids": numbers}, preview=dry_run, db=db)
            hung = receipt.get("hung") or (receipt.get("summary") if unbilled else "")
            told = f"发票 {number}，{total:,} 元，" + (f"按票面补记一张应付，费用记到“{account}”，不对就在下面换一个" if bill else hung or f"没有对得上的{side.other}，只归档")
            name = receipt.get("name") or name
            recorded = receipt["status"] == "already_done" or receipt.get("kept_recorded")
        elif not dry_run:  # 早就记过的：原件补挂上，单挂回这条消息，别的不动
            for one in numbers:
                await supplement_ledger_purchase(db, [("VAT Invoice", name)], message_id=one, note="")
            await link_source_messages([("vat", "VAT Invoice", numbers)], {"vat": name})
    except (PermissionError, ValueError, LedgerError) as exc:
        return refused(result, exc, field="invoice_number")
    finally:
        await erp.close()
    return {**result, "created": int(not recorded), "deduplicated": bool(recorded), "erp_docname": name or None,
            **({"observed_value": {"say": f"读好了，还没记。{told}。对着原图看一眼：对就按原样入账，不对就改了再入账。"}} if dry_run and not recorded else {})}


async def own_entity(erp, name: Any, tax_id: Any = "", *, what: str, field: str = "own_name", code: str = "business_direction_conflict") -> str:
    """票上、回单上写的本公司，是账上登记的哪一家；都不是就停下来，说清登记的有哪几家。"""
    from backend.modules.sales_settlement.public import SalesSettlementError, resolve_own_company_identity
    from backend.modules.trade_core.public import NeedsAnswer

    try:
        return (await resolve_own_company_identity(name, tax_id))[0]
    except SalesSettlementError as exc:
        ours = "、".join(row["name"] for row in await erp.list("Payer Entity", fields=["name"], order_by="name asc", live=True))
        raise NeedsAnswer(f"{what}是“{name or '没读出来'}”，不是本公司（账上登记的是 {ours}）。名字读错了，改对再入账；"
                          "是别家的，点“不入账”；本公司另有这个名字，请管理员在账本的“付款主体”里加上它，再来点", code=code, field=field) from exc


async def expense_account(erp, company: str, wanted: str | None, *, before: bool = False) -> str:
    """补记应付记到哪个费用科目：选的那个在账上、是本公司的费用明细科目就用它，不然回空，由调用处停下来让人选。
    不拿公司的默认科目顶：那是给货品兜底的销货成本，办公、快递会悄悄混进成本、毛利就不准（#5344）。
    ``before``：付开账前的欠款，只记科目分类是“储备和盈余”的权益科目，分不准就问：实收资本、本年利润也是权益，记进去就改了注册资本、今年利润（#5342）。"""
    from backend.modules.trade_core.public import NeedsAnswer

    kept = [row["name"] for row in await erp.list("Account", fields=["name"], live=True, filters=[
        ["account_category", "=", "Reserves and Surplus"] if before else ["name", "=", wanted],
        ["company", "=", company], ["root_type", "=", "Equity" if before else "Expense"], ["is_group", "=", 0], ["disabled", "=", 0]])] if wanted or before else []
    if before and wanted not in kept:
        raise NeedsAnswer("付的是开账前的欠款，要记到未分配利润。" + ("在“费用科目”里选对再入账" if kept else "请管理员在科目表把它的“科目分类”选成 Reserves and Surplus，再来点"),
                          field="expense_account", accounts=kept)
    return wanted if wanted in kept else ""
