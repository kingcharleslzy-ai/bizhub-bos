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
from backend.modules.sales_settlement.public import INVOICE_ORIGINAL_FIELD
from backend.modules.trade_core.public import ROUNDING_TAIL

_CENT, _TEXT, _NUMBER = Decimal("0.01"), {"type": ["string", "null"]}, {"type": ["number", "null"]}

EXPENSE = ":expense:"  # 付费用时当场补记的应付，来源键里带这一段（账本 procurement_money.pay_supplier）
EXPENSE_ACCOUNT_FIELD = {**_TEXT, "description": (  # 收票、付款共用一句
    "是什么费用：在账上科目（Account，root_type=Expense、is_group=0）里选一个最贴切的，写它的 name；买来入库的货、分不出的留空")}


@dataclass(frozen=True)
class Side:
    direction: str
    invoice: str
    party_type: str
    role: str
    allocation: str
    own: str
    other: str


SIDES = {"issued_invoice": Side("销项", "Sales Invoice", "Customer", "customer", "sales_invoice", "销售方", "应收"),
         "received_invoice": Side("进项", "Purchase Invoice", "Supplier", "supplier", "purchase_invoice", "购买方", "应付")}


def invoice_record_specs(party_hook) -> tuple[Any, ...]:
    """读单看到的两种发票。只有通用读单岗用；企业自己的发票登记照旧。"""
    from backend.modules.platform.operations.public import INVOICE_TYPES

    def spec(record_type: str, description: str, extra: dict[str, Any], owner_only: dict[str, Any]):
        side = SIDES[record_type]
        other = "购买方" if side.own == "销售方" else "销售方"

        def enrich(_spec, schema):  # 认人写回的编号，和人在卡上选的那一栏；模型看不到
            extend_object_schema(schema, {**MASTER_DATA_ROOT_FIELDS, **owner_only})
            schema["required"] = [name for name in schema["required"] if name != "original"]  # 早先停下来的卡没有这一栏，照样点得了
            return schema

        return record_spec(
            record_type, agents=("generic-reader",), owner=record_type, effect="write", compiler=record_type, context=(),
            identity=("invoice_number",), description=description, answerable_relation_fields=tuple(owner_only), owner_schema_enricher=enrich, owner_master_data=party_hook,
            facts=strict_object_schema({
                "own_name": {**_TEXT, "description": f"票上{side.own}的名称，照票面写（应当是本公司）"},
                "own_tax_id": {**_TEXT, "description": f"票上{side.own}的税号"},
                f"{side.role}_name": {**_TEXT, "description": f"票上{other}的名称，照票面写"},
                f"{side.role}_code": {**_TEXT, "description": f"对方在账上的档名（{side.party_type} 的 name），先按税号、再按名称查到才写，认不出留空"},
                f"{side.role}_tax_id": {**_TEXT, "description": f"票上{other}的税号"},
                "business_date": {**_TEXT, "description": "开票日期，写成 YYYY-MM-DD"},
                "invoice_number": {**_TEXT, "description": "发票号码，照票面逐位写，数电发票是 20 位，连着的 0 别漏，看不清的别补；旧式纸票只写发票号码，不带发票代码"},
                "invoice_type": {**_TEXT, "enum": [*sorted(INVOICE_TYPES), None], "description": "票种"},
                "net_total": {**_NUMBER, "description": "合计的不含税金额；红字票写负数"},
                "tax_amount": {**_NUMBER, "description": "合计的税额；免税、不征税写 0，红字票写负数"},
                "grand_total": {**_NUMBER, "description": "价税合计（小写）；红字票写负数"},
                "original_invoice_number": {**_TEXT, "description": "红字票上写的被红冲的蓝字发票号码；蓝字票留空"},
                **extra,
                "face_lines": {"type": "array", "description": "票面货品行，照票面逐行写", "items": strict_object_schema({
                    "name": _TEXT, "spec": _TEXT, "unit": _TEXT, "quantity": _NUMBER,
                    "amount": {**_NUMBER, "description": "这一行的不含税金额"}, "tax_amount": _NUMBER})},
            }))

    return (
        spec("issued_invoice", "开出去的发票；销售方是本公司，只归档、对应收，不当销售单", {"original": INVOICE_ORIGINAL_FIELD}, {}),
        spec("received_invoice", "收到的发票；购买方是本公司，挂到应付上", {
            "expense_account": EXPENSE_ACCOUNT_FIELD},
             {"payable": {"type": ["string", "null"], "enum": ["existing", "new", "new_party", None]}}),  # new_party：点了“建档并记”，供应商刚建
    )


def _money(payload: dict[str, Any], name: str) -> Decimal | None:
    try:
        return None if payload.get(name) in (None, "") else Decimal(str(payload[name])).quantize(_CENT)
    except InvalidOperation:
        return None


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


def spread(rows: list[dict[str, Any]], total: Decimal) -> list[tuple[str, Decimal]]:
    """从早到晚挂，挂满票额为止；每张不超过它还差的数。"""
    out, rest = [], abs(total)
    for row in rows:
        if take := min(abs(row["left"]), rest):
            out.append((row["name"], take))
            rest -= take
    return out


def _payable(payload: dict[str, Any], *, company: str, supplier: str, number: str, total: Decimal, account: str) -> dict[str, Any]:
    """按票面补记的应付：账本自带的采购发票，每行只写品名和费用科目，不动库存。"""
    lines = [(line, amount + (_money(line, "tax_amount") or 0)) for line in payload.get("face_lines") or []
             if (amount := _money(line, "amount")) is not None]
    if sum(value for _, value in lines) != total or any(value <= 0 for _, value in lines):  # 逐行加不回合计（折扣行、没读全）：记成一行，钱以合计为准
        lines = [((payload.get("face_lines") or [{}])[0], total)]
    return {"doctype": "Purchase Invoice", "doc": {
        "company": company, "supplier": supplier, "bill_no": number, "bill_date": str(payload["business_date"])[:10], "due_date": None,
        "allocate_advances_automatically": 1, "items": [{
            "item_name": str(line.get("name") or f"发票 {number}")[:140], "qty": 1, "uom": "Nos", "conversion_factor": 1, "rate": float(value),
            "expense_account": account, "description": " ".join(str(line[key]) for key in ("name", "spec", "quantity", "unit") if line.get(key)) or f"发票 {number}",
        } for line, value in lines]}}


def _face(payload: dict[str, Any], side: Side) -> tuple[str, Decimal]:
    """票面自己说得通：号码、日期、三个金额都有，不含税加税额等于价税合计。"""
    from backend.kernel.runtime.public import canonical_invoice_number
    from backend.modules.trade_core.public import NeedsAnswer

    number = canonical_invoice_number(payload.get("invoice_number"))
    net, tax, total = (_money(payload, name) for name in ("net_total", "tax_amount", "grand_total"))
    if missing := [label for label, value in (("发票号", number), ("开票日期", payload.get("business_date")), ("不含税金额", net),
                                              ("税额", tax), ("价税合计", total)) if value in (None, "")]:
        raise NeedsAnswer(f"票上的{'、'.join(missing)}没读出来，照原件填上再入账")
    # 为什么（#4795 真模型重试）：20 位的号少读一个 0 也照样记了，同一张票再发就认不出来，票号也对不上税务局。
    # 带 identity 就只问人、不回给读单，免得它补一位凑够 20 位；点“按原样入账”不放行，票种读错的在卡上改票种。
    kind = str(payload.get("invoice_type") or "")
    # 没认出票种的只拦 18～22 位纯数字（明显是这种号读漏、读多），境外票、财政票据的长号照收。
    if (kind.startswith("数电发票") or not kind and number.isdigit() and 18 <= len(number) <= 22) and not (number.isdigit() and len(number) == 20):
        raise NeedsAnswer(f"发票号 {number} 是 {len(number)} 位，数电发票的号固定是 20 位数字，像是读错了。对着原件把发票号改对再入账；"
                          "不是数电发票的，把下面的票种改对", identity={"doctype": "VAT Invoice", "invoice_number": number, "defaults": {"/invoice_type": kind or None}})
    if net + tax != total or not total:
        raise NeedsAnswer(f"票面金额对不上：不含税 {net:,} 加税额 {tax:,} 是 {net + tax:,}，价税合计却是 {total:,}。照原件改对再入账",
                          code="source_text_conflict")
    if total < 0 and not payload.get("original_invoice_number"):
        raise NeedsAnswer("这是红字票，没写冲的是哪张蓝字发票。照原件填上原发票号再入账")
    return number, total


async def record_invoice(*, record_type: str, payload: dict[str, Any], message: Any, db: Any = None,
                         source_kind: str = "", dry_run: bool = False) -> dict[str, Any]:
    """一张发票：核票面和本公司 → 认同一张 → 挂应收应付 → 归档。每一处停下来都说清哪里不对、点哪个。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.config import settings
    from backend.modules.platform.agent_runtime.public import distinct_answers
    from backend.modules.platform.operations.public import LedgerError, call_ledger_method, invoice_type_option, printed_face_lines
    from backend.modules.sales_settlement.public import SalesSettlementError, resolve_own_company_identity
    from backend.modules.trade_core.public import AS_ASKED, NOT_BOOKED, NeedsAnswer, book, digest_json, filled, ledger_party, refused

    from .erpnext_ledger import Ledger

    resolve = get_runtime_registry().resolve_capability
    store, side, company = resolve("platform.source_ingress.composition", "message_store"), SIDES[record_type], settings.erpnext_company
    result = {"type": record_type, "created": 0, "erp_doctype": "VAT Invoice", **({"dry_run": True} if dry_run else {})}
    numbers = sorted({int(message.id), *(int(value) for value in payload.get("source_message_ids") or [])})
    erp, name, new, booked, recorded, recorded_party, correction, told = resolve("platform.operations.composition", "ErpClient").from_settings(), "", False, {}, None, None, False, ""

    async def confirmed(identity: dict[str, Any]) -> bool:
        return identity in await distinct_answers(record_type, int(message.id))

    async def archived(number: str) -> list[dict[str, Any]]:
        return await erp.list("VAT Invoice", live=True, fields=["name", "posting_date", "party", "net_total", "tax_amount", "grand_total"], filters=[
            ["payer_entity", "=", entity], ["direction", "=", side.direction], ["invoice_no", "=", number], ["docstatus", "=", 1]])

    try:
        number, total = _face(payload, side)
        try:
            entity, _ = await resolve_own_company_identity(payload.get("own_name"), payload.get("own_tax_id"))
        except SalesSettlementError as exc:
            ours = "、".join(row["name"] for row in await erp.list("Payer Entity", fields=["name"], order_by="name asc", live=True))
            raise NeedsAnswer(f"票上的{side.own}是“{payload.get('own_name') or '没读出来'}”，不是本公司（账上登记的是 {ours}）。名字读错了，改对再入账；"
                              "是别家的票，点“不入账”；本公司另有这个名字，请管理员在账本的“付款主体”里加上它，再来点",
                              code="business_direction_conflict") from exc
        party = await ledger_party(db, payload, side.role)
        money = {field: str(_money(payload, field)) for field in ("net_total", "tax_amount", "grand_total")}
        day = str(payload["business_date"])[:10]
        if recorded := next(iter(await archived(number)), None):
            name, recorded_party = recorded["name"], recorded.get("party")
            differs = [f"{label}已记 {was}、这次 {now}" for label, was, now in (
                ("开票日期", str(recorded["posting_date"])[:10], day), ("对方", recorded.get("party") or "没写", party),
                *((label, _money(recorded, field) or Decimal(0), Decimal(money[field])) for label, field in (
                    ("不含税金额", "net_total"), ("税额", "tax_amount"), ("价税合计", "grand_total")))) if was != now]
            if differs:
                identity = {"doctype": "VAT Invoice", "recorded": [name], "differs": differs}
                if not await confirmed(identity):
                    raise NeedsAnswer(f"发票号 {number} 已经记过，这次不一样：{'；'.join(differs)}。以已记的为准，点“不入账”；要照这次的改，点“按原样入账”，挂多了的跟着放开。"
                                      "是两张不同的票（旧式纸票不同票本会撞号），把发票代码加在发票号前面再入账",
                                      code="duplicate_identity_conflict", identity=identity, answers={"以已记的为准，这张不入账": NOT_BOOKED},
                                      owner_answers={f"照这次的改掉已记的 {name}": AS_ASKED})
                recorded, correction = None, True
        if payload.get("original_invoice_number") and total < 0 and not await archived(str(payload["original_invoice_number"]).strip()):
            raise NeedsAnswer(f"红字票冲的原票 {payload['original_invoice_number']} 账上没有。先把那张蓝字发票发进来，记完再点这张；号码读错了就改对")
        if not recorded:
            allocations: list[tuple[str, Decimal]] = []
            sold = side.role == "customer" and total > 0 and not correction  # 开出去的蓝字票都由账本挂：认出来的只挂那几张，一张都认不出的按先后（#5178）
            if not correction and not sold:
                rows = [row for row in await ticket_gaps(erp, side.invoice, company, party=party) if row["left"] * total > 0]
                allocations = spread(matching(rows, total), total)
            if not allocations and not correction and side.role == "supplier" and total > 0:
                account, account_said = await _expense_account(erp, company, payload.get("expense_account"))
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
                            f"这张票 {total:,} 元，" + (f"{party} 还没配票的应付是 {listed}，没有正好对得上的。" if rows else f"{party} 没有还没配票的应付。"),
                            f"付款时已经记过差不多的费用：{twin}，是它的票，就把供应商换成那一家再入账，不要另记。" if twin else "",
                            f"票比付款时记的多 {over:,} 元，挂上以后，多的那部分是另外买的，要另记一笔。" if paid and over >= 1 else "",
                            "就是这几张的，点“按原样入账”，从早到晚挂上去；是另外买的，把“这张票记到哪”选成“按票面补记一张应付”再入账。" if enough else
                            f"货还没记的，先把送货单发进来，记完再点这张；没有别的单（比如买办公用品），点“按原样入账”，按票面补记一张应付，{account_said}。"
                            + ("有几张就是这张票的，把“这张票记到哪”选成“挂到已有的应付”再入账。" if rows else ""))),
                            code="formal_state_conflict", identity=identity, answers={
                                # 值班台只能照抄一句：没有这句，它照着点就成了另补一张，快递费记两遍（顺丰：钱付给分公司，票是总公司开的）。
                                **{f"就是付给 {seller} 那几笔的票：供应商换成这一家，挂上去": filled(
                                    supplier_name=seller, supplier_code=seller, supplier_party_id=None, payable="existing") for seller in twins},
                                **({"就是这几张应付的票：从早到晚挂上去": filled(payable="existing")} if rows else {}),
                                "没有别的单（如办公用品）：按票面补记一张应付": filled(payable="new")})
                if choice == "existing" and not rows:
                    raise NeedsAnswer(f"{party} 没有还没配票的应付，挂不上。先把送货单发进来记上，再来点")
                if choice == "existing":
                    allocations = spread(rows, total)
                else:
                    booked = await book(erp, None, target="", key="bos:invoice:" + digest_json([company, party, number]), message_id=int(message.id), day=day, masters=[], preview=dry_run,
                                        note=f"按发票 {number} 补记，没有收货单", money=_payable(payload, company=company, supplier=party, number=number, total=total, account=account))
                    new, allocations = True, [] if dry_run else [(booked["Purchase Invoice"], total)]
            write, receipt = f"bizhub_erp.{'sales' if side.role == 'customer' else 'procurement'}_money.", None
            if correction:  # 改小了、换了对方：账本改票时照带原来挂的，会超过票面，先把挂多的放开
                hung = [{"name": row["reference_name"], "left": Decimal(str(row["allocated_amount"]))}
                        for row in (await erp.get("VAT Invoice", name, live=True)).get("allocations") or []]
                kept = spread(hung, total) if recorded_party == party and all(row["left"] * total > 0 for row in hung) else []
                if sum(value for _, value in kept) != sum(abs(row["left"]) for row in hung):
                    freed = await call_ledger_method(Ledger.open, write + "set_vat_allocations", {
                        "vat_invoice": name, "basis": f"发票 {number} 照后来这份改，先放开挂多的",
                        "allocations": [{side.allocation: row, "amount": float(amount)} for row, amount in kept]}, preview=dry_run, db=db)
                    receipt = freed if dry_run else None  # 试算时还没真放开，改票那步放到真记时核
            receipt = receipt or await call_ledger_method(Ledger.open, write + "put_vat_invoice", {
                "invoice_no": number, "payer_entity": entity, "posting_date": day, "party": party, "party_name": payload.get(f"{side.role}_name"),
                "party_tax_id": payload.get(f"{side.role}_tax_id"), "invoice_type": invoice_type_option(payload.get("invoice_type")), "invoice_status": "正常", **money,
                "basis": "读单记入", "correction": correction, "face_lines": printed_face_lines(payload.get("face_lines")),
                **({"return_against": str(payload["original_invoice_number"]).strip()} if total < 0 else {}),
                **({"original": payload.get("original"), "auto_allocate": True} if sold else {} if correction else {"allocations": [{side.allocation: row, "amount": float(amount)} for row, amount in allocations]}),
            }, preview=dry_run, db=db)
            hung = receipt.get("hung") or allocations and f"挂到 {'、'.join(row for row, _ in allocations)} 上"
            told = f"发票 {number}，{total:,} 元，" + (f"按票面补记一张应付，{account_said}" if new else hung or f"没有对得上的{side.other}，只归档")
            name = receipt.get("name") or name
        if name and not dry_run:
            for source in (await store.get_messages(numbers)).values():
                if (source.source or {}).get("media"):
                    await store.attach_receipt(erp, source, "VAT Invoice", name)
    except (PermissionError, ValueError, LedgerError) as exc:
        return refused(result, exc, field="invoice_number")
    finally:
        await erp.close()
    if name and not dry_run:
        await store.link_documents([(doctype, document, numbers) for doctype, document in {"VAT Invoice": name, **booked}.items()])
    return {**result, "created": int(not recorded), "deduplicated": bool(recorded), "erp_docname": name or None,
            **({"observed_value": {"say": f"读好了，还没记。{told}。对着原图看一眼：对就按原样入账，不对就改了再入账。"}} if dry_run and not recorded else {})}


async def _expense_account(erp, company: str, wanted: str | None) -> tuple[str, str]:
    """补记应付记到哪个费用科目：选的那个在账上、是本公司的费用明细科目就用它，不然用公司的默认费用科目。"""
    from backend.modules.trade_core.public import NeedsAnswer

    if wanted and await erp.list("Account", fields=["name"], live=True, filters=[
            ["name", "=", wanted], ["company", "=", company], ["root_type", "=", "Expense"], ["is_group", "=", 0], ["disabled", "=", 0]]):
        return wanted, f"费用记到“{wanted}”，不对就在下面换一个"
    default = (await erp.get("Company", company, live=True)).get("default_expense_account")
    if not default:
        raise NeedsAnswer("要记这笔费用，还缺费用科目，在下面选一个再入账")
    return default, f"没看出是哪种费用，先记到“{default}”，可以在下面换一个"
