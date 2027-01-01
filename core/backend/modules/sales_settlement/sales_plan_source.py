"""销售计划＝ERPNext 原生销售订单：微信、邮件等渠道共用一套（拿掉老库第 1 块，11-29）。

客户订单不论从哪个渠道来，都直接记成原生 ``Sales Order``，不再先记一张本地计划单：

- 怎么认单、写账、改行、关单都在共用的订单入口（``trade_core.record_movement``），这里只把计划行翻给它。
- 写了客户订单号的：一个客户一个订单号一张订单，一条计划是这张订单的一行，行按“订单行 + 交货批次”认。
- 没写订单号的（微信下单群这类）：一条消息一张订单。
- 计划的来源（来源种类:来源编号）记在订单行的“来源明细键”（``bizhub_line_key``）上：一条微信消息是 ``msg:<消息号>``，
  一封邮件订单的一个交货批次是 ``mail:<邮件号>:<订单行>:<批次>``。同来源再送零写入；写了订单号的，内容变了改原来那行，没写的停下来问；
  另一个来源带来同一订单行同一批次的，是补充证据（数量相同）或转人工。
- 已发、剩余用订单自带的已发量（发货单行挂订单行，``so_detail``），不另记关联。

写入、查找、读计划行都走这里，不按某一种渠道写死。
"""

from __future__ import annotations

from decimal import Decimal
from functools import partial
from typing import Any, Iterable, Mapping
from urllib.parse import unquote

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import PAGE_LINES_KEY, SourceKey, record_canonical

from .erpnext_ledger import LedgerError
from .policy import settlement_policy

LINE_FIELD = "bizhub_line_key"
# 计划行来源的种类（订单行来源明细键以它开头才是计划来源；整库搬迁带过来的键如 ``business_documents:…`` 不算）。
PLAN_SOURCE_KINDS = frozenset({"msg", "mail"})
# 计划行的可选字段：渠道给了才写（不写空值）。
#   order_line    订单行号：一张订单有几行（几种品项）时的行
#   batch_no      交货批次号：一行分几批交；订单号 + 订单行 + 批次号认一条计划
#   ordered_at    下单时间（渠道收到订单的时间）
PLAN_OPTIONAL_FIELDS = ("order_line", "batch_no", "ordered_at", "item_code")


def _iso(value: Any) -> str | None:
    return record_canonical("date", value)


def _positive(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _plan_line(payload: Mapping[str, Any]) -> dict[str, Any]:
    """一条计划行（交期、客户、货品、数量、单位、订单号和可选字段）。原单没写交期时按企业规则补，补不出沿用下单日。"""

    order_date = _iso(payload.get("business_date"))
    due = _iso(payload.get("requested_delivery_date"))
    note = None
    date_fields = {}
    if not due:
        ordered_at = payload.get("ordered_at")
        default_due, note = settlement_policy().default_plan_delivery_date(ordered_at) if ordered_at else (None, None)
        due = _iso(default_due) or order_date
        if due and order_date and order_date < due:
            date_fields["order_date"] = order_date
        note = note or "原计划交期未记，原生必填交期沿用下单日"
    line = {
        **date_fields,
        **({"delivery_date_note": note} if note else {}),
        "business_date": due,
        "customer_party_id": _positive(payload.get("customer_party_id")),
        "customer_name": str(payload.get("customer_name") or "").strip() or None,
        "product_name": str(payload.get("product_name") or "").strip() or None,
        "spec_hint": str(payload.get("spec_hint") or "").strip() or None,
        "planned_quantity": record_canonical(
            "number",
            payload.get("ordered_quantity_num") or payload.get("quantity_num")
            or payload.get("planned_quantity") or payload.get("quantity"),
        ),
        "planned_unit": str(payload.get("quantity_unit") or payload.get("unit") or payload.get("planned_unit") or "").strip()
        or None,
        "order_no": str(payload.get("order_no") or "").strip() or None,
        "unit_price": record_canonical("number", payload.get("unit_price") or 0),
    }
    for key in PLAN_OPTIONAL_FIELDS:
        value = str(payload.get(key) or "").strip()
        if value:
            line[key] = value
    return line


async def _normalized_lines(source: SourceKey, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """一条来源的计划行：一页多行（邮件订单一封多批）每行带自己的来源明细键；没写交期又没下单时间的按来源消息时间补。"""

    from backend.modules.platform.source_ingress.public import message_store

    raw = [{**payload, **line} for line in (payload.get(PAGE_LINES_KEY) or [payload])]
    head = str(source.ref).split(":", 1)[0]
    if source.kind == "msg" and head.isdigit() and any(
            not _iso(line.get("requested_delivery_date")) and not line.get("ordered_at") for line in raw):
        message = await message_store.get_message(int(head))
        if message is not None and message.wechat_timestamp is not None:
            for line in raw:
                if not _iso(line.get("requested_delivery_date")) and not line.get("ordered_at"):
                    line["ordered_at"] = message.wechat_timestamp
    lines = [_plan_line(line) for line in raw]
    paged = bool(payload.get(PAGE_LINES_KEY))
    for index, line in enumerate(lines):
        line["line_source"] = (f"{source.kind}:{source.ref}:{line.get('order_line') or index + 1}:{line.get('batch_no') or 'line'}"
                               if paged else f"{source.kind}:{source.ref}")
    return lines


def _problem(lines: list[dict[str, Any]]) -> str | None:
    seen = set()
    party = lines[0].get("customer_party_id") if lines else None
    for line in lines:
        if line.get("customer_party_id") != party or not line.get("business_date") \
                or Decimal(str(line.get("planned_quantity") or 0)) < 0:
            return "sales_plan_line_invalid"
        identity = (line.get("order_no"), line.get("order_line"), line.get("batch_no"))
        if identity in seen:
            return "sales_plan_duplicate_line"
        seen.add(identity)
    return None if lines else "sales_plan_line_invalid"


def _identity_key(order_line: Any, batch_no: Any) -> tuple[str, str]:
    return str(order_line or "").strip(), str(batch_no or "").strip()


async def apply_sales_plan(
    db: AsyncSession,
    *,
    source: SourceKey,
    payload: Mapping[str, Any],
    message: Any = None,
    supplement_of: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """一条计划记成原生销售订单，写账走共用的订单入口（``record_movement``）；同来源重放零写入。

    订单号 + 订单行 + 批次号认一条计划：另一个来源（如客户改版后重发的订单）带来同一条计划时，读单模型看过
    同订单号下已有的计划、判定“这就是那张的补充证据”传 ``supplement_of``（订单号）：只核对那张订单还在、订单号、
    数量对得上，零写入；没这样判的转人工。``message``：群消息来的带上那条消息，邮件来的没有。原生订单拦下（订单行对不上
    库存货品这类）不抛出，回 ``error`` 和 ``risk_code``，交调用方转人工。"""

    try:
        return await _apply(db, source=source, payload=dict(payload or {}), supplement_of=supplement_of, message=message, dry_run=dry_run)
    except LedgerError as exc:
        return {"created": 0, "skipped": 1, "status": "blocked", "error": str(exc),
                "risk_code": getattr(exc, "risk_code", None) or "source_required_field_missing",
                "error_field": getattr(exc, "field", None) or "entries", "source": source.text()}


def _review(code: str, source: SourceKey, order: str | None = None) -> dict[str, Any]:
    return {"created": 0, "skipped": 1, "status": "review", "error": code, "source": source.text(),
            **({"erp_doctype": "Sales Order", "erp_docname": order} if order else {})}


async def _apply(db, *, source: SourceKey, payload: dict[str, Any], supplement_of: str | None, message: Any, dry_run: bool) -> dict[str, Any]:
    """计划行翻成共用订单入口认的样子。写了客户订单号、账上已有那张的，只交新来的和变了的行，改原来那张；其余新记一张。
    认单、写账、改行、关单都在共用入口，这里只按“订单行 + 批次”认出哪几行是这次的。一行没变的也走一遍：
    上回记完单、图和消息还没挂上就断了的，由共用入口补挂；记成哪张也由它回。"""

    from backend.modules.trade_core.public import record_movement

    from .erpnext_ledger import Ledger
    from .ledger_documents import party_name

    if not str(payload.get("order_no") or "").strip():
        # 各渠道订单号的字段名不同（微信读单写 customer_order_no）。
        channel_order_no = str(payload.get("customer_order_no") or "").strip()
        if channel_order_no:
            payload["order_no"] = channel_order_no
    lines = await _normalized_lines(source, payload)
    if problem := _problem(lines):
        return _review(problem, source)
    if lines[0].get("customer_party_id") is None:
        # 原生订单要有客户：客户还没认出来的不记，交值班台认客户。
        return _review("sales_plan_customer_unresolved", source)
    party_id, asks, decision, result = int(lines[0]["customer_party_id"]), [], "same_source", {}
    ledger = Ledger.open()
    try:
        if supplement_of is not None:
            if refused := await _supplement(ledger, source, [line for line in lines if line.get("order_no")], str(supplement_of)):
                return refused
            decision, asks, lines = "supplement", [(None, str(supplement_of), None, [])], []
        customer = await party_name(db, party_id, payload.get("customer_name"))
        for order_no in dict.fromkeys(line.get("order_no") for line in lines):
            group = [line for line in lines if line.get("order_no") == order_no]
            order = await _order_on_book(ledger, customer, order_no) if order_no else None
            on_book = {_identity_key(item.get("bizhub_customer_order_line"), item.get("bizhub_customer_delivery_batch")): item
                       for item in (order or {}).get("items") or ()}
            wanted = []
            for line in group:
                item = on_book.get(_identity_key(line.get("order_line"), line.get("batch_no")))
                owner = _plan_source_of(item)
                if owner and owner != line["line_source"]:
                    return _review("sales_plan_order_batch_taken", source, order["name"])
                # 发过货的行由发货单记已发（少发结清、按实发改过的行），计划再送一遍不改；没变的不动，数量 0 的是这一批不要了。
                if item is not None and (Decimal(str(item.get("delivered_qty") or 0)) > 0 or _same_line(item, line)):
                    continue
                if item is not None or Decimal(str(line.get("planned_quantity") or 0)) > 0:
                    wanted.append((line, item))
            rows, hint, original = await _order_lines(db, ledger, wanted), None, (order or {}).get("name")
            if not order_no and (own := await _own_order(ledger, customer, group, rows)):
                # 发过货的不再改（发货时会照实发改行），认回那张；没发的给共用入口提个醒，变没变由它比。
                hint, original, rows = (None, own["name"], []) if own["per_delivered"] else (own["name"], None, rows)
            if rows or original:
                asks.append((order_no, original, hint, rows))
    finally:
        await ledger.close()
    # 微信订单没写下单日的，读单已补成发来那天，分不出是谁写的：等于发来那天的一律当没写，晚于最早交期时由共用入口取交期，不问（#5281）。
    ordered = _iso(payload.get("business_date"))
    if ordered and message.wechat_timestamp and ordered == message.wechat_timestamp.date().isoformat():
        ordered = None
    for order_no, original, hint, wanted in asks:
        result = await record_movement(record_type="sales_order", message=message, db=db, dry_run=dry_run, batch={
            "record_type": "customer_order", "own": [{"doc": hint} if hint else {}], "index": 0, "shape": partial(_said_order, message)}, payload={
            "customer_party_id": party_id, "customer_code": customer, "voucher": order_no if wanted else None,
            "business_date": ordered, "sent_on": next((line.get("ordered_at") for line in lines), None),
            "source_message_ids": payload.get("source_message_ids"), "earlier_pages": payload.get("earlier_pages"),
            **({"original": original, "action": "change"} if original else {}), "lines": wanted,
            "remarks": "；".join(dict.fromkeys(line["delivery_date_note"] for line in lines if line.get("delivery_date_note"))) or None})
        if result.get("error"):
            field = {None: "entries", "lines": "entries", "original": "entries", "voucher": "customer_order_no"}
            return {**result, "skipped": 1, "status": "blocked", "source": source.text(), "error_field": field.get(result.get("error_field"), result.get("error_field"))}
        if not result.get("deduplicated"):
            decision = "amend" if original else "new"
    return {**{key: result[key] for key in ("erp_doctype", "erp_docname", "evidence") if result.get(key)}, "created": int(decision == "new"), "updated": int(decision == "amend"), "skipped": int(decision in ("same_source", "supplement")),
            "status": "applied", "decision": decision, "source": source.text()}


def _plan_source_of(item: Mapping[str, Any] | None) -> str:
    """订单行上记的计划来源（``msg:…``、``mail:…``）；没记的、整库搬迁带的别的键都当来源不明。"""

    key = str((item or {}).get(LINE_FIELD) or "")
    return key if key.partition(":")[0] in PLAN_SOURCE_KINDS else ""


def _same_line(item: Mapping[str, Any], line: Mapping[str, Any]) -> bool:
    return (str(item.get("delivery_date") or "") == str(line.get("business_date") or "")
            and Decimal(str(item.get("qty") or 0)) == Decimal(str(line.get("planned_quantity") or 0))
            and Decimal(str(item.get("rate") or 0)) == Decimal(str(line.get("unit_price") or 0)))


async def _supplement(ledger, source: SourceKey, lines: list[dict[str, Any]], order_name: str) -> dict[str, Any] | None:
    """模型指的那张订单：还开着、订单号对得上、同订单行同批次数量相同，才算它的补充证据（订单一个数不动，只挂图和消息）。对得上回空。"""

    try:
        doc = await ledger.erp.get("Sales Order", order_name)
    except Exception:  # noqa: BLE001 - 订单不在（或读不到）一律当模型指错，转人工
        doc = None
    if doc is None or int(doc.get("docstatus") or 0) != 1 or doc.get("status") == "Closed":
        return _review("sales_plan_supplement_target_missing", source, order_name)
    for line in lines:
        if str(doc.get("po_no") or "") != str(line.get("order_no") or ""):
            return _review("sales_plan_supplement_order_no_mismatch", source, order_name)
        item = next((row for row in doc["items"] if _identity_key(row.get("bizhub_customer_order_line"),
                     row.get("bizhub_customer_delivery_batch")) == _identity_key(line.get("order_line"), line.get("batch_no"))
                     ), None)
        if item is None or Decimal(str(item.get("qty") or 0)) != Decimal(str(line.get("planned_quantity") or 0)):
            return _review("sales_plan_supplement_quantity_mismatch", source, order_name)
    if not lines:
        return _review("sales_plan_supplement_order_no_mismatch", source, order_name)
    return None


def _said_order(message: Any, said: Mapping[str, Any]) -> list[dict[str, Any]]:
    """同一条消息另一份读数里报的那张订单，照账本认单的样子。"""
    return [{"party": said.get("customer_canonical_name") or said.get("customer_name") or "", "number": said.get("customer_order_no") or said.get("order_no"),
             "day": str(said.get("business_date") or message.wechat_timestamp.date())[:10], "goods": [
                 {"item_code": entry.get("item_code") or entry.get("product_name") or entry.get("item_name"), "qty": str(entry.get("quantity") or entry.get("weight_g") or 0), "rejected_qty": "0"}
                 for entry in said.get("entries") or ()]}]


async def _order_on_book(ledger, customer: str, order_no: str) -> dict[str, Any] | None:
    """这家客户这个订单号、有效的那张订单。"""
    found = await ledger.erp.list("Sales Order", fields=["name"], live=True, order_by="creation asc", filters=[
        ["company", "=", ledger.config.company], ["docstatus", "=", 1], ["customer", "=", customer], ["po_no", "=", order_no]])
    return await ledger.erp.get("Sales Order", found[-1]["name"], live=True) if found else None


async def _own_order(ledger, customer: str, group: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """没写订单号的：这条消息自己记下、也是这几样货的那张。订单上没有“来源消息”一栏，按行上的来源明细键找；一条消息记了好几张同样货的，分不出是哪张，不猜。"""
    child = "`tabSales Order Item`"
    found: dict[str, dict[str, Any]] = {}
    for row in await ledger.erp.list("Sales Order", fields=["name", "per_delivered", f"{child}.item_code as item_code"], live=True, filters=[
            ["company", "=", ledger.config.company], ["docstatus", "=", 1], ["customer", "=", customer],
            ["Sales Order Item", LINE_FIELD, "in", [line["line_source"] for line in group]]]):
        found.setdefault(row["name"], {**row, "codes": set()})["codes"].add(row["item_code"])
    same = [order for order in found.values() if order["codes"] == {row["item_code"] for row in rows}]
    return same[0] if len(same) == 1 else None


async def _order_lines(db, ledger, wanted) -> list[dict[str, Any]]:
    """计划行 → 订单行：读单选定了货品的核在不在用，和企业发货记库存用的是不是同一件；没选的由企业按库存货品给。

    不按品名、规格文字另算编码：货品改过名就是一个不存在的号（663.1，#4063）。两边不一致的不猜哪边对，发货会挂不上这一行，交人核对。"""

    rows = []
    for line, item in wanted:
        row = {"qty": line.get("planned_quantity"), "rate": line.get("unit_price"), "due_date": line["business_date"], "source": line["line_source"],
               "order_line": line.get("order_line"), "delivery_batch": line.get("batch_no"), "spec": line.get("spec_hint"),
               "item_name": line.get("product_name") or line.get("spec_hint")}
        if item is not None:
            rows.append({**row, "line": item["name"]})
            continue
        code, stock = str(line.get("item_code") or "").strip(), await settlement_policy().plan_order_item(db, line)
        if code:
            found = next(iter(await ledger.erp.list("Item", fields=["name", "item_name", "stock_uom", "disabled", "is_stock_item"], filters=[["name", "=", code]], live=True)), {})
            if not found or int(found.get("disabled") or 0) or not int(found.get("is_stock_item") or 0):
                raise LedgerError(f"订单行选的货品 {code} 在 ERPNext 里没有、已停用或不是库存货品，请选库存里在用的那一件")
            if stock and stock["item_code"] != code:
                raise LedgerError(f"订单行选的货品 {code} 和发货记库存用的 {stock['item_code']}（{stock.get('item_name') or ''}）"
                                  "不是同一件，发货挂不上这一行，请核对选哪一件")
            stock = {"item_code": code, "item_name": found.get("item_name") or code, "uom": "块" if str(line.get("planned_unit") or "").strip() == "块" else found["stock_uom"]}
        if not stock:
            raise LedgerError("订单行没对上库存货品，不能按品名另建货品：" + " · ".join(filter(None, (line.get("product_name") or "未标货品", line.get("spec_hint")))))
        rows.append({**row, "item_code": stock["item_code"], "item_name": stock["item_name"], "uom": stock["uom"]})
    return rows


# ------------------------------------------------------------------ 读计划行（只读 ERPNext）


def _order_source(identity: str) -> tuple[str, str] | None:
    """没写订单号的计划订单：身份就是计划的来源（微信消息认作老消息行，其余是 ``…:sales_plan:src:<来源>``）。"""

    from backend.kernel.runtime.public import legacy_row_ref

    message_prefix = legacy_row_ref("wechat_messages", 0)[:-1]
    if identity.startswith(message_prefix) and identity[len(message_prefix):].isdigit():
        return "msg", identity[len(message_prefix):]
    marker = ":sales_plan:src:"
    if marker in identity:
        kind, _, ref = unquote(identity.split(marker, 1)[1]).partition(":")
        return kind, ref
    return None


async def load_sales_plan_lines(
    db: AsyncSession,
    *,
    party_ids: Iterable[int] | None = None,
    source_kinds: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """有效计划（原生销售订单）的当前行：订单号、订单行、批次、计划量、单位、交期、已发、来源，可按客户、来源种类过滤。

    ``document_id`` 是订单号（ERPNext 单号），``line_ref`` 是订单行；关了的订单不算有效计划。"""

    from .erpnext_ledger import Ledger, identity_of
    from .ledger_documents import party_name
    from .plan_orders import ORDER_NAMESPACE

    wanted_parties = None if party_ids is None else sorted({int(value) for value in party_ids})
    names = None
    if wanted_parties is not None:
        names = {await party_name(db, party_id): party_id for party_id in wanted_parties}
        if not names:
            return []
    kinds = None if source_kinds is None else set(source_kinds)
    ledger = Ledger.open()
    child = "`tabSales Order Item`"
    try:
        filters = [["company", "=", ledger.config.company], ["docstatus", "=", 1], ["status", "!=", "Closed"]]
        if names is not None:
            filters.append(["customer", "in", sorted(names)])
        rows = await ledger.erp.list("Sales Order", fields=[
            "name", "customer", "po_no", "status", "transaction_date", "bizhub_source_key", "bizhub_order_sources",
            *(f"{child}.{field} as {field}" for field in (
                "item_code", "item_name", "description", "uom", "qty", "delivered_qty", "delivery_date", "rate",
                "bizhub_customer_order_line", "bizhub_customer_delivery_batch", LINE_FIELD)),
            f"{child}.name as detail_name"], filters=filters, order_by="name asc")
    finally:
        await ledger.close()
    output: list[dict[str, Any]] = []
    for row in rows:
        if not row.get("detail_name"):
            continue
        identity = identity_of(str(row.get("bizhub_source_key") or ""))
        own = _order_source(identity)
        line_key = _plan_source_of(row)
        if not line_key and not identity.startswith(ORDER_NAMESPACE + ":") and own is None:
            continue
        if line_key:
            kind, _, ref = line_key.partition(":")
        else:
            # 本改动以前建的订单行没记来源明细键：没订单号的按订单身份认来源，按订单号的来源不明（只认订单号）。
            kind, ref = own or ("", "")
        if kinds is not None and kind not in kinds:
            continue
        product, _, spec = str(row.get("description") or "").partition(" · ")
        output.append({
            "document_id": row["name"], "line_ref": row["detail_name"], "order_no": str(row.get("po_no") or "") or None,
            "order_line": str(row.get("bizhub_customer_order_line") or "") or None,
            "batch_no": str(row.get("bizhub_customer_delivery_batch") or "") or None,
            "customer_name": row["customer"],
            "customer_party_id": (names or {}).get(row["customer"]),
            "item_code": row["item_code"], "product_name": row.get("item_name") or product or None,
            "spec_hint": spec.split("；", 1)[0] or None,
            "planned_quantity": str(row["qty"]), "planned_unit": row["uom"],
            "unit_price": row.get("rate"),
            "delivered_quantity": str(row.get("delivered_qty") or 0),
            "business_date": str(row.get("delivery_date") or "") or None,
            "ordered_at": str(row.get("transaction_date") or "") or None,
            "order_status": row.get("status"), "source_kind": kind, "source_ref": ref,
            # 订单上记的下单来源，历史订单靠已登记的邮件来源键关联原邮件。
            "order_sources": [value for value in str(row.get("bizhub_order_sources") or "").splitlines() if value],
        })
    return output


__all__ = [
    "LINE_FIELD",
    "apply_sales_plan",
    "load_sales_plan_lines",
]
