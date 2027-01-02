"""Fill missing identifiers on one submitted ERPNext sales delivery."""

import re
from unicodedata import normalize

from backend.kernel.runtime.public import find_waybills, fold_waybill_text
from backend.modules.inventory.public.erpnext import DELIVERY_LOGISTICS_PREFIX, delivery_instructions, waybill_numbers
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec
from backend.modules.platform.operations.public import ErpClient, LedgerError, resolve_prior_name

from .erpnext_ledger import Ledger

DOCTYPE = "Delivery Note"
SHIPMENT_NO = "bizhub_customer_shipment_no"
REQUIREMENT = "logistics_requirement"
ORDER_LINES = "order_lines"
LABELS = {"po_no": "客户订单号", "lr_no": "运单号", SHIPMENT_NO: "明细行客户发货编号", REQUIREMENT: "物流要求",
          ORDER_LINES: "补挂订单行"}
FIELDS = dict.fromkeys(LABELS, "text")
# 自提、别家快递、免快递：发货单自带没有专门一栏，记在自带“说明”栏末尾一行“物流要求：自提”
# （通用默认不含具体快递公司名，企业可在结算策略里追加如“不走顺丰”及对应代码映射）。
DEFAULT_NO_WAYBILL_REQUIREMENTS = ("自提", "别家快递", "无需快递单号")
DEFAULT_REQUIREMENT_LABELS = {"pickup": "自提", "other_carrier": "别家快递"}


def _delivery_logistics_policy():
    from .policy import settlement_policy

    try:
        return settlement_policy()
    except Exception:
        return None


def no_waybill_requirements() -> tuple[str, ...]:
    policy = _delivery_logistics_policy()
    configured = tuple(getattr(policy, "no_waybill_requirements", ()) or ()) if policy is not None else ()
    return configured or DEFAULT_NO_WAYBILL_REQUIREMENTS


def requirement_labels() -> dict[str, str]:
    policy = _delivery_logistics_policy()
    configured = dict(getattr(policy, "no_waybill_requirement_labels", None) or {}) if policy is not None else {}
    return configured or dict(DEFAULT_REQUIREMENT_LABELS)


def delivery_logistics_requirement(instructions) -> str:
    """发货单说明栏里记的免运单物流要求；没记返回空。"""
    last_line = next((line for line in reversed(str(instructions or "").splitlines()) if line.strip()), "")
    requirement = last_line.removeprefix(DELIVERY_LOGISTICS_PREFIX)
    if requirement != last_line and requirement in no_waybill_requirements():
        return requirement
    return ""


def delivery_note_needs_no_waybill(note) -> bool:
    """这张发货单本来就不该有运单号：记了承运方（别家快递），或说明栏记了配置的免运单物流要求。"""
    return bool(note.get("transporter") or delivery_logistics_requirement(note.get("instructions")))


# 快递单号记在哪一栏：发货单自带一栏，库存单是扩展包加的一栏。
WAYBILL_FIELDS = {DOCTYPE: "lr_no", "Stock Entry": "bizhub_stock_waybill"}


def _waybills(value):
    """一段文字里的快递单号。空格两边都够 8 位才算两个号，不够的是一个号中间排了空格（没有短过 8 位的快递单号）；横杠是号的一部分，照写。
    为什么：整串去掉空格横杠，两个号会粘成一个不存在的号（#5041 审查）。"""
    numbers = []
    for part in re.split(r"[,，;；、/\r\n]+", normalize("NFKC", str(value or "")).upper()):
        words, known = part.split(), find_waybills(part)
        if fold_waybill_text("".join(known)) != fold_waybill_text(part) and all(len(word) >= 8 for word in words):
            known = words
        numbers += known or ["".join(words)]
    return list(dict.fromkeys(filter(None, numbers)))


async def late_waybill_actions(rows, *, tracking_no, logistics_requirement):
    """后到的快递单号，或后到的消息里写的自提、走别家快递，补到已经记好的那几张单（``rows``：单据类型＋原单）上：只补空栏，不覆盖。
    回（要写的动作, 为什么没补）；两样都空就是早已补过或本来不用补。没补的原因由调用方决定问人还是照旧报缺号。
    为什么：同一票货先报装箱单、后发下单截图，原单当时没号，后到的号没人写回，还反过来报缺单号（#4791）；写着自提的也一样（#4861）。
    原来两家各写一份，“自提”只补了一家（#5041）。"""
    numbers = _waybills(tracking_no)
    wanted = {fold_waybill_text(number) for number in numbers}  # 比的时候不看空格和横杠：以前记的写法不一定一样
    # 没有单号才看物流要求；它只记在发货单的说明栏。
    requirement = "" if numbers else requirement_labels().get(str(logistics_requirement or ""), "")
    if kept := list(dict.fromkeys(number for doctype, row in rows for number in _waybills(row.get(WAYBILL_FIELDS[doctype])))):
        same = numbers and wanted <= {fold_waybill_text(number) for number in kept}
        return [], "" if same else f"已经有快递单号 {'、'.join(kept)}"

    def whose(doctype, row):
        return doctype, bool(row.get("is_return")), row.get("supplier" if doctype == "Stock Entry" else "customer") or None

    # 一个包裹装几张单的货很平常：同一家的同类单上有这个号照补，记在别家、别种单（收货、退货）上才停。
    ours = {seat for doctype, row in rows if (seat := whose(doctype, row))[-1]}
    books = ErpClient.for_reader_records()  # 点确认的人不一定看得到库存单、收货单，号记没记过要查全
    for doctype, field in (*WAYBILL_FIELDS.items(), ("Purchase Receipt", "lr_no")) if numbers else ():
        party = {DOCTYPE: ("customer", "is_return"), "Stock Entry": ("supplier",)}.get(doctype, ())
        for row in await books.list(doctype, fields=["name", field, *party], filters=[["docstatus", "=", 1]], live=True,
                                    or_filters=[[field, "like", f"%{'%'.join(number)}%"] for number in sorted(wanted)]):
            if wanted & {fold_waybill_text(number) for number in _waybills(row[field])} and whose(doctype, row) not in ours:
                return [], f"这个快递单号已经记在 {row['name']} 上"
    actions, written = [], ", ".join(numbers)
    for doctype, row in rows:
        if numbers:
            values, note = {WAYBILL_FIELDS[doctype]: written}, f"后到的快递单补运单号 {written}"
        elif requirement and doctype == DOCTYPE and not delivery_note_needs_no_waybill(row):
            values, note = {"instructions": delivery_instructions(row.get("instructions"), requirement)}, f"后到的消息补物流要求 {requirement}"
        else:
            continue
        actions.append({"op": "change", "doctype": doctype, "name": row["name"], "expected_modified": row["modified"], "values": values, "note": note})
    return actions, ""


async def fill_missing_waybill(*, tracking_no, record_type, documents, logistics_requirement=None):
    """只当补充凭据的消息（快递单、写着自提的装箱单）：补到读单核到的原单和同一条来源记的那几张上。
    核到的单据须是同一种业务、出自同一条来源，防止退货的运单写进原发货单；补不了的不动，缺号照旧报。"""
    erp = ErpClient.from_settings()
    try:
        sources = set()
        for doctype in WAYBILL_FIELDS:
            if names := [name for kind, name in documents if kind == doctype]:
                found = await erp.list(doctype, fields=["bizhub_source"], filters=[["name", "in", names]], live=True)
                sources.update(row["bizhub_source"] for row in found if str(row.get("bizhub_source") or "").startswith(f"{record_type}:"))
        if len(sources) != 1:
            return
        rows = [(doctype, row) for doctype, field in WAYBILL_FIELDS.items() for row in await erp.list(
            doctype, fields=["name", "modified", field, *(("instructions", "transporter", "customer", "is_return") if doctype == DOCTYPE else ("supplier",))],
            filters=[["docstatus", "=", 1], ["bizhub_source", "=", *sources]], live=True)]
        actions, _kept = await late_waybill_actions(rows, tracking_no=tracking_no, logistics_requirement=logistics_requirement)
        if actions:
            await erp.apply(actions)
    finally:
        await erp.close()


def normalize_logistics_requirement(value):
    text = str(value or "").strip()
    allowed = no_waybill_requirements()
    if text not in allowed:
        raise BusinessEditError("物流要求请填 " + "、".join(allowed))
    return text


def normalize_shipment_numbers(value):
    if not isinstance(value, dict) or not value or any(
        not isinstance(line, str) or not line.strip() or not isinstance(number, str) or not number.strip()
        for line, number in value.items()
    ):
        raise BusinessEditError("请逐行填写原发货明细行号和要补的客户发货编号")
    numbers = {line.strip(): number.strip() for line, number in value.items()}
    if len(numbers) != len(value):
        raise BusinessEditError("同一个发货明细行号只能填一次")
    return dict(sorted(numbers.items()))


def normalize_order_lines(value):
    if not isinstance(value, dict) or not value or any(
        not isinstance(line, str) or not line.strip() or not isinstance(detail, str) or not detail.strip()
        for line, detail in value.items()
    ):
        raise BusinessEditError("请逐行填写原发货明细行号和要补挂的订单明细行号")
    lines = {line.strip(): detail.strip() for line, detail in value.items()}
    if len(lines) != len(value):
        raise BusinessEditError("同一个发货明细行号只能填一次")
    return dict(sorted(lines.items()))


def normalize_waybill(value):
    if not isinstance(value, str) or not (numbers := waybill_numbers(value)):
        raise BusinessEditError("请填写要补的运单号")
    return ", ".join(numbers)


async def _delivery_note(ledger, ref):
    name = await resolve_prior_name(ledger.erp, DOCTYPE, str(ref))
    try:
        doc = await ledger.erp.get(DOCTYPE, name, live=True)
    except LedgerError as exc:
        if exc.status_code == 404:
            return None
        raise
    if (doc.get("name") == name and doc.get("doctype") == DOCTYPE and doc.get("docstatus") == 1
            and not doc.get("is_return") and doc.get("company") == ledger.config.company):
        return doc
    return None


def _values(doc):
    return {"po_no": str(doc.get("po_no") or "").strip(),
            "lr_no": ", ".join(waybill_numbers(doc.get("lr_no"))),
            SHIPMENT_NO: {line["name"]: str(line.get(SHIPMENT_NO) or "").strip() for line in doc.get("items", ())},
            REQUIREMENT: delivery_logistics_requirement(doc.get("instructions")),
            ORDER_LINES: {line["name"]: str(line.get("so_detail") or "").strip() for line in doc.get("items", ())}}


class DeliveryNoteReader:
    doctype = DOCTYPE
    header_model = None
    table = "erp_delivery_note"

    async def __call__(self, db, ref, *, fresh=False):
        ledger = Ledger.open()
        try:
            doc = await _delivery_note(ledger, ref)
            return _values(doc) if doc is not None else None
        finally:
            await ledger.close()


def _needs_fill(current, wanted, label):
    if not wanted:
        raise BusinessEditError(f"请填写要补的{label}")
    if current and current != wanted:
        raise BusinessEditError(f"{label}已记为 {current}，和这次的 {wanted} 不同，请交人核对",
                                code="delivery_note_identifier_conflict")
    return not current


def _changes(doc, patch):
    current = _values(doc)
    headers = {}
    lines = {}
    for field, wanted in patch.items():
        if field == ORDER_LINES:
            continue  # 补挂订单行由扩展包在同一事务里核对和执行，见 _link_order_lines
        if field == REQUIREMENT:
            wanted = normalize_logistics_requirement(wanted)
            if wanted == "无需快递单号" and current["lr_no"]:
                raise BusinessEditError("原发货单已有快递单号，请核对交付方式")
            if _needs_fill(current[field], wanted, LABELS[field]):
                headers["instructions"] = delivery_instructions(doc.get("instructions"), wanted)
            continue
        if field != SHIPMENT_NO:
            if _needs_fill(current[field], wanted, LABELS[field]):
                headers[field] = wanted
            continue
        if not wanted:
            raise BusinessEditError("请填写要补的明细行客户发货编号")
        for line, number in wanted.items():
            if line not in current[SHIPMENT_NO]:
                raise BusinessEditError(f"发货单 {doc['name']} 找不到明细行 {line}，请核对原单和行号",
                                        code="delivery_note_line_missing")
            if _needs_fill(current[SHIPMENT_NO][line], number, f"明细行 {line} 的客户发货编号"):
                lines[line] = number
    return headers, lines


def _order_lines_at_target(doc, patch):
    current = _values(doc)[ORDER_LINES]
    return all(current.get(line) == detail for line, detail in normalize_order_lines(patch[ORDER_LINES]).items())


def _at_target(doc, patch):
    try:
        return not any(_changes(doc, patch)) and (ORDER_LINES not in patch or _order_lines_at_target(doc, patch))
    except BusinessEditError:
        return False


async def _delivery_patch(ref, patch):
    ledger = Ledger.open()
    try:
        doc = await _delivery_note(ledger, ref)
        if doc is None:
            raise BusinessEditError("找不到这张有效的销售发货单，请核对单号和单据状态")
        headers, lines = _changes(doc, patch)
        return {"fields": headers, "rows": [{"row": name, SHIPMENT_NO: value} for name, value in lines.items()],
                **({ORDER_LINES: normalize_order_lines(patch[ORDER_LINES])} if ORDER_LINES in patch else {})}
    finally:
        await ledger.close()


async def _after_delivery(db, ref, patch):
    if ORDER_LINES in patch:
        from backend.modules.inventory.public.erpnext import sync_inventory_review_todos

        await sync_inventory_review_todos(db, module="sales")


async def _replay(db, ref, patch, *, reason, actor):
    ledger = Ledger.open()
    try:
        doc = await _delivery_note(ledger, ref)
        return doc is not None and bool(patch) and _at_target(doc, patch)
    finally:
        await ledger.close()


def delivery_note_dataset():
    reader = DeliveryNoteReader()
    return DatasetSpec(
        key="sales_money.delivery_note", rows=reader, row_prefix=reader.table, ref_rows=True,
        allowed_fields=frozenset(FIELDS), field_kinds=FIELDS, field_labels_zh=LABELS,
        patch_mapping_fields=frozenset({SHIPMENT_NO, ORDER_LINES}), document_type=DOCTYPE, document_patch=_delivery_patch,
        after_change=_after_delivery, owner_replay=_replay,
        label_zh="已提交的销售发货单", write_permissions=("sales.write",),
        risk_label="只补原发货单的空号、物流要求和漏挂的订单行，已有不同的交人核对。物流按发货单运单号关联现有运单记录。"
                   "补挂订单行不动库存和金额，已开的销售单同行一起补挂，订单已发、开票进度和状态按原生重算。",
        agent_hint="行号填 ERPNext 发货单号。客户发货编号按当前账本的原发货单明细行号逐行填，只列要补的行。"
                   "物流要求可填 " + "、".join(no_waybill_requirements()) + "。"
                   "补挂订单行 order_lines 按“原发货明细行号: 订单明细行号”逐行填（都是 ERPNext 明细行 name），"
                   "只补没挂的；同客户、同货品、订单有效才挂，已开销售单的不用先作废。挂上后在客户少发容差内的少发，"
                   "再用 erpnext.document（Sales Order:<单号>）把订单行数量改成实发结清。",
    )


# A native draft can survive an unsuccessful submit from Desk. Its name and the
# two previewed document versions bind the correction to the reviewed shipment.
CONFIRMATION = "separate_delivery_confirmation"
RECEIPT_PREFIX = "独立发货确认 "


def normalize_delivery_confirmation(value):
    common = {"original", "original_modified", "draft_modified"}
    if (not isinstance(value, dict) or set(value) - common not in ({"po_no"}, {"lr_no"})
            or not common <= value.keys()
            or not all(isinstance(v, str) and v.strip() for v in value.values())):
        raise BusinessEditError("请填写原发货单、原单和草稿的更新时间，以及第二笔的客户订单号或运单号")
    return {k: v.strip() for k, v in value.items()}


class SeparateDeliveryReader:
    doctype = DOCTYPE
    header_model = None
    table = "erp_separate_delivery"

    async def __call__(self, db, ref, *, fresh=False):
        import json

        ledger = Ledger.open()
        try:
            try:
                doc = await ledger.erp.get(DOCTYPE, ref, live=True)
            except LedgerError as exc:
                if exc.status_code == 404:
                    return None
                raise
            if doc.get("company") != ledger.config.company or doc.get("is_return") or doc["docstatus"] == 2:
                return None
            confirmation = None
            if doc["docstatus"] == 1:
                writer = await ledger.erp.read_method_get("frappe.auth.get_logged_user")
                comments = await ledger.erp.list("Comment", fields=["subject"], filters=[
                    ["reference_doctype", "=", DOCTYPE], ["reference_name", "=", ref],
                    ["owner", "=", writer], ["comment_type", "=", "Comment"],
                    ["subject", "like", RECEIPT_PREFIX + "%"],
                ], live=True)
                if len(comments) != 1:
                    return None
                confirmation = json.loads(comments[0]["subject"].removeprefix(RECEIPT_PREFIX))
            return {CONFIRMATION: confirmation, "modified": doc["modified"],
                    "po_no": doc.get("po_no"), "lr_no": doc.get("lr_no")}
        finally:
            await ledger.close()


async def _after_confirmation(db, ref, patch):
    if not await _confirmed_delivery(db, ref, patch):
        raise BusinessEditError("独立发货提交后，原单或确认依据回读不一致，请核对单据")


async def _confirmed_delivery(db, ref, patch, **_):
    row = await SeparateDeliveryReader()(db, ref, fresh=True)
    return bool(row and row[CONFIRMATION] and row[CONFIRMATION] == patch.get(CONFIRMATION))


def separate_delivery_dataset():
    reader = SeparateDeliveryReader()
    return DatasetSpec(
        key="sales_money.separate_delivery", rows=reader, row_prefix=reader.table, ref_rows=True,
        allowed_fields=frozenset({CONFIRMATION}), field_kinds={CONFIRMATION: "text"},
        field_labels_zh={CONFIRMATION: "第二笔独立发货依据"}, document_type=DOCTYPE, after_change=_after_confirmation,
        owner_replay=_confirmed_delivery, label_zh="确认同日同量的第二笔发货", write_permissions=("sales.write",),
        risk_label="确认后提交这张草稿并独立出库。",
        agent_hint="先从第二笔订单或运单保存原生发货草稿，行号填草稿单号。独立依据填 original 原发货单、"
                   "original_modified 和 draft_modified 两张单的更新时间，以及草稿的 po_no 客户订单号或 lr_no 运单号。",
    )
