"""改 ERPNext 任意单据（数据集 ``erpnext.document``）的站外一层：登记说明，和把站内结果说成人话。

能不能改、怎么改、改前改后、版本冲突、权限、回读都在站内一处算（扩展包 ``bizhub_erp.document_change``，经
``ledger_apply.page_apply``），值班台改单和总管确认卡交同一种写法 ``{"op": "change", "row_key", "patch" | "void"}``。
为什么任意单据都能改（所有者 12-07）：「为什么不把这种权限全部放开给值班台？？  非要碰到事情一点一点补吗？」「好的 就这样做」。
"""

from __future__ import annotations

import re
from typing import Any, Mapping
from uuid import uuid4

from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec

from .erpnext_attachments import SOURCE_MESSAGE_DOCTYPES, SOURCE_MESSAGE_FIELD
from .erpnext_client import ErpClient, LedgerError, LedgerStockShortage, refusal_text

DATASET_KEY = "erpnext.document"
# ERPNext 锁账（会计设置“冻结日期”）拦下改旧单的原话。
_LOCKED = re.compile(r"You are not authorized to add or update entries before ([0-9]{4}-[0-9]{2}-[0-9]{2})")


def plain_refusal(exc: LedgerError) -> str:
    # 只留 ERPNext 给的那句话。ERPNext 自带的拒绝常是英文，
    # 统一入口只放行带中文的原因，所以前面加一句中文、原话照留（如“已开销售单”的英文原话），不吞成一句通用话。
    text = refusal_text(exc)
    if not text:
        return "ERPNext 没有收下这次更正"
    return text if re.search(r"[一-鿿]", text) else f"ERPNext 没有收下这次更正，原话：{text}"


def change_request(steps: list[dict[str, Any]], **more: Any) -> dict[str, Any]:
    """改单口的一份请求，总管卡和值班台都用它。照发货单当场开的应收，表头填什么由企业定（和读单同一份），一起带过去。"""
    from backend.architecture.profile_registry import get_runtime_registry

    registry, terms = get_runtime_registry(), {}
    if any("sales_settlement.invoices" in (module.get("capabilities") or {}).get("provides", []) for module in registry.payload.get("modules", [])):
        terms = dict(registry.resolve_capability("sales_settlement.invoices", "settlement_policy")().delivery_bill_terms)
    return {**more, "actions": [{"op": "change", **step} for step in steps], "bill_terms": terms}


async def page_apply(erp: ErpClient, request: dict[str, Any], *, preview: bool) -> dict[str, Any]:
    """交站内改单口试办（整体回滚）或真办；站内拦下的话说成人话。"""
    try:
        return await erp.page_apply(request, preview=preview)
    except LedgerStockShortage as exc:
        raise BusinessEditError(refusal_text(exc), code="owner_refused") from exc
    except LedgerError as exc:
        if locked := _LOCKED.search(str(exc)):
            raise BusinessEditError(
                f"这张单在锁账日 {locked[1]} 之前，ERPNext 不让改原单（原话：{locked[0]}）。原单不动：影响科目、金额的，"
                "本期记一张调整凭证（更正清单里的“往来与期初调整凭证”，记账日期写今天，备注写冲哪张原单、为什么）；"
                "要不要临时解锁旧账、调整记到哪个科目拿不准的，问所有者一次。不用交开发。", code="period_locked") from exc
        raise BusinessEditError(plain_refusal(exc), code="owner_refused") from exc


def _links(steps: list[dict[str, Any]], on_hand: Mapping[int, bool]) -> list[list[int]]:
    """每步写成的单挂到哪几条群消息上。新建的发票、收发货、收付款、库存单由办的人写明照哪条办的，写了哪条只挂哪条；没有就在备注里写“没有消息，凭什么补的”，不挂；
    都没写就停，只有一条也不替他填：程序猜错一条，那条消息自己的那笔就被当成记过，悄悄漏掉（#5224）。别的单照旧挂到 ``on_hand`` 里标真的；
    作废、对冲、拆批、改名合并、建档不是“一张单记下这笔”，不挂（#4606、#5043）。"""
    links = []
    for number, step in enumerate(steps, 1):
        patch = step.get("patch") or {}
        fields = said if isinstance(said := patch.get("fields"), dict) else {}
        asked = not step.get("row_key") and patch.get("doctype") in SOURCE_MESSAGE_DOCTYPES
        letter = str(fields.get(SOURCE_MESSAGE_FIELD) or "")
        if asked and not letter.isdecimal() and not re.search(r"没有消息\W*\w{2}", str(fields.get("instructions" if patch["doctype"] == "Delivery Note" else "remarks") or "")):
            raise BusinessEditError(f"第 {number} 步这张是照哪条群消息办的？在 fields 里写 {SOURCE_MESSAGE_FIELD}：消息号（手上的是 {'、'.join(map(str, on_hand)) or '没有'}）；"
                                    "不是照群消息办的，在备注（remarks，发货单写 instructions）里写“没有消息，凭什么补的”", code="source_message_missing")
        links.append([int(letter)] if letter.isdecimal() else [] if asked or SOURCE_MESSAGE_FIELD in fields or step.get("void") or {"offset", "split_batch", "rename_to", "merge_into"} & {*patch}
                     or patch.get("doctype") in ("Supplier", "Customer", "Item") else [number for number, linked in on_hand.items() if linked])
    return links


def _step_target(step: dict[str, Any], kind: str, name: str) -> bool:
    """同一步可能有多张回执。按原步骤指明的目标认主单，不随评论顺序改变。"""
    patch = step.get("patch") or {}
    if offset := patch.get("offset"):
        return offset["invoice"] == f"{kind}:{name}"
    if split := patch.get("split_batch"):
        return split["new_batch_id"] == name
    original = str(step.get("row_key") or "").removeprefix("erpnext.document:").partition(":")[0].strip()
    return kind == (patch.get("doctype") or original)


async def _link(result: dict[str, Any], receipts: list[tuple[int, str, str]], links: list[list[int]]) -> dict[str, Any]:
    """写成的单挂回群消息（消息口一处写）；改了“来源消息”的，先从原来那条上撤下来。"""
    from backend.modules.platform.source_ingress.public import message_store

    was = [int(row["before"]) for row in result.get("changes") or () if f"（{SOURCE_MESSAGE_FIELD}）" in row["field"] and str(row["before"] or "").isdecimal()]
    if not any(links) and not was:
        return {}
    documents = [(kind, name, links[number - 1]) for number, kind, name in receipts]
    try:
        await message_store.restate_messages(was, replaced=[name for _doctype, name, _numbers in documents])
        await message_store.link_documents(documents)
    except Exception as exc:  # noqa: BLE001 - 单已写成，挂不上照实报
        return {"source_link": {"linked": False, "message": f"单已写成，挂回来源消息没成功：{exc}；不要重写这张单，按程序故障交开发。"}}
    return {"source_link": {"linked": True, "documents": documents}} if any(links) else {}


async def change_documents(steps: list[dict[str, Any]], *, actor: str, reason: str, on_hand: Mapping[int, bool], expect: str = "", matter: str = "", tax_invoice=None) -> dict[str, Any]:
    """值班台改单：不带 ``expect`` 是预览，带上预览给的指纹才真办；同一指纹再交一次站内认作已办过。"""
    links = _links(steps, on_hand)
    erp = ErpClient.from_settings()
    try:
        result = await page_apply(erp, change_request(
            steps, key=expect or uuid4().hex, expect=expect, tax_invoice=tax_invoice, actor=actor, reason=reason, matter=matter), preview=not expect)
    finally:
        await erp.close()
    done = result.get("status") == "already_done"
    shown = {"changes": result.get("changes") or [], **({"message": "账上已经是要的样子，没有再改"} if done else {})}
    if not expect:
        # 新建的单号预览时还没有（试办的单已撤回），只报改前改后。
        return {"mode": "preview", "status": result.get("status"), "preview_hash": result.get("expect") or "", **shown}
    # plan 的第 N 项就是第 N 步的目标，附带单和重送的每条评论都由 bills 明指原步骤。主单和挂件共用这份对应关系。
    receipts, targets = [], set()
    for index, row in enumerate(result.get("documents") or (), 1):
        number, kind, name = row.get("bills", index), row["doctype"], row["name"]
        receipt = (number, kind, name)
        receipts.append(receipt)
        if _step_target(steps[number - 1], kind, name):
            targets.add(receipt)
    receipts.sort(key=lambda item: (item[0], item not in targets))
    main = [f"{kind}:{name}" for number, kind, name in targets if number == len(steps)]
    return {"mode": "apply", "status": result.get("status"), "replayed": done,
            "documents": [f"{kind}:{name}" for _, kind, name in receipts],
            "row_key": main[0] if len(main) == 1 else "", "readback_verified": True, **shown, **await _link(result, receipts, links)}


def erpnext_document_dataset() -> tuple[DatasetSpec, tuple[tuple[str, Any], ...]]:
    """改单清单里的登记说明；真办走 ``change_documents``。"""

    spec = DatasetSpec(
        key=DATASET_KEY, rows=None, row_prefix=DATASET_KEY, ref_rows=True, change_documents=change_documents,
        allowed_fields=frozenset({"fields", "rows", "status", "docstatus", "rename_to", "merge_into", "files"}),
        create_fields=frozenset({"doctype", "fields", "tables", "submit", "from", "only", "offset", "split_batch", "steps"}),
        field_labels_zh={"fields": "表头栏", "rows": "明细行", "status": "关闭／重新打开", "docstatus": "提交草稿单",
                         "rename_to": "改名为（新单号）", "merge_into": "并入（已有的单号）", "files": "附件（挂上／解绑）",
                         "from": "从来源单生成（新建）", "offset": "往来对冲", "split_batch": "拆批次", "steps": "几步一次办",
                         "doctype": "单据类型（新建）", "tables": "明细表（新建）", "submit": "建完即提交（新建）", "only": "只记货、不开账（新建）"},
        label_zh="任意 ERPNext 单据（通用更正）", write_permissions=("operations.write",),
        risk_label=("在 ERPNext 原单上改：提交后可改栏原地保存；已提交销售/采购订单仅改明细自动走原生更新明细（不作废下游单）；"
                    "已提交收付款单仅改核销行自动走无损对账（不作废收付款单）；其余已提交单同一事务原生作废＋修订并自动克隆批次包；"
                    "未提交单与草稿原地保存（支持补行/删行/提交，废除草稿走自带的丢弃，单子留着不做物理删除）。"
                    "改前整份备份成原单附件，改完同一事务回读并核总账借贷，对不上整笔撤回；原单和新单时间线留一句为什么、改了什么。"),
        agent_hint=("专门数据集办不了时用这一份，任何合法单据都能改。行号写“单据类型:单号”（如 Payment Entry:ACC-PAY-YYYY-NNNNN），"
                    "先用 erpnext 查账工具 get_document 看原单。fields 写 {栏名: 新值}，rows 写 [{row: 原单明细行号(name), 栏名: 新值}]；"
                    "预览列出每栏改前改后，先核对改前是不是你看到的值，再带 preview_hash 执行。日期写 YYYY-MM-DD，日期时间写 YYYY-MM-DD HH:MM:SS，勾选写 1/0，数字栏清零写 0。"
                    "补明细行：rows 里加 {row: \"+子表栏#1\", 栏名: 值}（草稿、非提交单、提交后可改子表、已提交修订与双边订单均支持）。"
                    "删明细行：rows 里加 {row: 原单明细行号, _delete: true}，预览会列出删的是哪一行。"
                    "已提交 Sales Order / Purchase Order 仅改 items（数量/单价/交期/单位/说明或增删未履约行）自动走原生 update_child_qty_rate 不作废下游单。"
                    "已提交 Payment Entry 仅改 references 核销行自动走无损对账不作废原单；改 mode_of_payment 须同时传匹配的 paid_from/paid_to。"
                    "草稿单提交入账：patch 只写 {docstatus: 1}。"
                    "void=true：已提交单原生作废；草稿走自带的丢弃（单子留着、状态成已作废）；生产轮次改成它自己的“已弃用”状态；别的资料没有作废，改它自己的停用栏。"
                    "原生关闭／重开（Sales Order / Delivery Note / Purchase Order / Purchase Receipt / Subcontracting Order / Material Request / Work Order）："
                    "patch 只写 {status: Closed} 或 {status: Open}（Material Request、Work Order 关闭对应 Stopped）。"
                    "新建（create=true，不写 row_key）：doctype、fields、可选 tables、可选 submit=false（留草稿，默认 true 建完即提）。"
                    "发货单、收货单提交时应收、应付跟着当场开好，不另写开票那步；价没定、只收货的加 only: \"goods\"。"
                    "收发货、发票、收付款、库存单，每一步都要在 fields 写 bizhub_source_message：照哪条群消息办的写消息号，写哪条只挂哪条；不是照群消息办的不写这一栏，"
                    "在 remarks（发货单 instructions）里写“没有消息，凭什么补的”。挂错了直接改旧单这一栏：写对的消息号，或写空。"
                    "改名（批号写错、客户或供应商改名等，ERPNext 自带改名，所有用到它的单据包括已提交的一起改，数量金额不动）："
                    "patch 只写 {rename_to: 新单号}；重复的客户、供应商并成一个："
                    "patch 只写 {merge_into: 保留的单号}；批次、货品不合并。"
                    "挂附件：patch 只写 {files: [{file_url: 站上已有文件地址}]}；"
                    "解绑：{files: [{file_url, _delete: true}]}（只解挂接，原件不删）。"
                    "从来源单生成（订单开发货单或开票、发货单开票或退货、开票退货、采购订单收货或开票、应付单收货、收货开票或退货、"
                    "采购开票退货、物料需求下采购单或库存单、报价转订单，以及从订单或发票生成收付款单）："
                    "create=true，patch {doctype: 要生成的单据类型, from: {doctype: 来源单据类型, name: 来源单号}, 可选 fields 改表头, "
                    "可选 tables {子表栏: [{row: 来源明细行号, 栏: 值} 或 {row: 来源明细行号, _delete: true}]}}，关联栏官方带全。"
                    "往来对冲（收付款单、日记账或红字票冲一张发票）：create=true，patch 只写 "
                    "{offset: {voucher: \"单据类型:单号\", invoice: \"Sales Invoice 或 Purchase Invoice:单号\", amount: 金额}}。"
                    "拆批次：create=true，patch 只写 {split_batch: {batch, warehouse, qty, new_batch_id}}。"
                    "几张单按顺序一次办（同一事务，任一步不成整笔撤回，最多 6 步）：create=true，patch 只写 "
                    "{steps: [{row_key, patch} 改单 | {row_key, void: true} 作废 | {patch} 新建、对冲、拆批]}，"
                    "后面新建步的 from.name 可写 \"$序号\" 指前面某步修订出或新建的单。"
                    "Company、Account、GL/Stock/Payment Ledger Entry、Repost Item Valuation、ToDo、核心权限/工作流/邮件模块及内部加密配置 Note 禁止修改；"
                    "Notification 仅允许修改 enabled 与 days_in_advance。"),
    )
    return spec, ()


__all__ = ["DATASET_KEY", "change_documents", "change_request", "erpnext_document_dataset", "page_apply"]
