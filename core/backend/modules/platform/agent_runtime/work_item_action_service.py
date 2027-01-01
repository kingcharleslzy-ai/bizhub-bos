"""待办处理的唯一入口：网页卡片、微信回复、外部 Agent 转交、总监对话都调这里。

``preview -> apply -> readback``：预览只读、给出这一刻的指纹；执行时必须带回预览指纹，
待办或它背后的正式数据在这期间变了就拒绝。真正写不写库、写什么，由各类待办自己的 Owner 决定：

- 微信待审：所有者点的处理本身就是答复（登录身份 + 预览指纹），走答复执行；
- 邮件待审：邮件审核 Owner（“已读，不用写库”即它的“跳过”终态）；
- 沟通待办（数据已处理完、对方在等回信）：已回复/无需回复由渠道 Owner 记沟通关闭，回读不再待回复；
  “交给值班台”落在大屏那条待回复提醒的观察上；
- 关注事项：关注反馈 Owner；
- 业务异常：“没问题，按原样”“交给值班台”走关注反馈 Owner；要改数由值班台问一句、按所有者的话办；
- 编号待办（ERPNext ToDo）：转为关注（``as_is``）、转为异常（``restore``）、结案走 ``resolve_native_todo``，
  在待办上当场改分类标签并回读，巡检同步不会刷回去；
- 结案（每一行都有）：写原因结掉这一轮，记在工作事项投影的结案记录里，挂着的值班台案件
  一并手动结案；不改业务数据，来源出新版本时这一行重新出现。
"""

from __future__ import annotations

from backend.modules.platform.agent_attention.public import require_mail_channel

import hashlib
import json
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.architecture.profile_registry import get_runtime_registry
from backend.config import settings
from backend.modules.platform.agent_attention.public import (
    attention_policy,
    close_work_item,
    find_work_item_action,
    read_work_queue,
    resolve_native_todo,
    sync_attention_todos,
    watch_until,
    work_item_actions,
)
from .business_agent_wechat_review_experience import is_source_recall_review_payload
from .review_todo_store import ReviewStoreConflict, WechatReview, get_mail_review, get_wechat_review, review_questions

WORK_ITEM_ACTION_SCHEMA_VERSION = "work_item_action.v2"
_AI_PATROL_CAPABILITY = "attention.ai_patrol.platform.message_operations"
_MAX_NOTE_LENGTH = 1000


class WorkItemActionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _ai_patrol(symbol: str) -> Any:
    return get_runtime_registry().resolve_capability(_AI_PATROL_CAPABILITY, symbol)


def _digest(content: Any, length: int = 32) -> str:
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:length]


def _item_id(item_key: str, prefix: str) -> int:
    raw = item_key[len(prefix):]
    if not raw.isdigit() or int(raw) <= 0:
        raise WorkItemActionError("work_item_key_invalid", f"待办编号不对：{item_key}")
    return int(raw)


# 卡上能当场改的栏（往来方、原单、金额、日期、流水号、备注；收发货、订单、退货、折让按行改货品、数量、单位、单价）。别的读错了不在卡上改，不入账后重发原件。
# 值是（页面上的填法，这栏空着时照哪一栏显示）。
_ENTRY_FIELDS = {"own_name": ("text", ""), "customer_name": ("Customer", "payer_name"), "supplier_name": ("Supplier", "payee_name"),
                 "invoice_number": ("text", ""), "invoice_type": ("select", ""), "original_invoice_number": ("text", ""),
                 "original": ("text", ""), "tracking_no": ("text", ""), "amount": ("number", ""), "payment_method": ("select", ""), "payment_date": ("date", "business_date"), "invoice_date": ("date", "business_date"), "business_date": ("date", ""), "due_date": ("date", ""),
                 "net_total": ("number", ""), "tax_amount": ("number", ""), "grand_total": ("number", ""), "payable": ("select", ""), "expense_account": ("Account", ""),
                 "goods_received": ("select", ""), "billed": ("select", ""), "allowance_total": ("number", ""), "received_amount": ("number", ""), "paid_by": ("text", ""), "reference_no": ("text", ""), "voucher": ("text", ""), "notes": ("text", "")}
_ENTRY_OPTIONS = {"goods_received": (("yes", "到了，还能卖"), ("damaged", "到了，坏了不能卖"), ("no", "还没到")),
                  "payable": (("existing", "挂到已有的应付"), ("new", "按票面补记一张应付")), "kind": (("goods", "货，要管库存"), ("service", "人工、运费这类，不管库存"))}
_ENTRY_LINE_FIELDS = {"qty": ("数量", "number"), "uom": ("单位", "text"), "rate": ("单价", "number"),
                      "due_date": ("交期", "date"), "rejected_qty": ("拒收数量", "number"), "allowance_rate": ("每件让多少", "number")}
# 每种单的“原单”是账上哪种单、卡上怎么问。
_ENTRY_ORIGINALS = {"delivery": ("Sales Order", "订单（没有就空着）"), "purchase_receipt": ("Purchase Order", "订单（没有就空着）"),
                    "sales_order": ("Sales Order", "要改的订单（新订单就空着）"), "purchase_order": ("Purchase Order", "要改的订单（新订单就空着）"),
                    "sales_return": ("Delivery Note", "原来哪张发货单"), "allowance": ("Sales Invoice", "减哪张应收")}


def _repeated_payment(risks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """只剩“像是已记过的那一笔（那一张）”这一条时，回它的身份（往来方、日期、金额、已记的单号）。
    别的疑点这一栏可能只是一个字（没写是货款还是费用的写着 unknown），不当身份：以前当成身份去读，整张卡打不开、点不了入账（样板机 12-26）。"""
    seen = risks[0].get("observed_value") if len(risks) == 1 else None
    identity = seen.get("occurrence_identity") if isinstance(seen, dict) else None
    # 查账前同批几笔还分不清，只有本次的行，没有账本单据可排除。另一笔改好后，
    # 原卡按原样重核归属和回执；查到旧单再问，不能把这次点击当成“另一笔”（#5281）。
    if (isinstance(identity, dict) and identity.keys() == {"rows", "distinct_from"}
            and identity["rows"] and identity["distinct_from"] == []):
        return None
    return identity


def _statement_fields(command, field, originals):
    from .original_source_read import statement_parts

    payload = command["payload"]
    selected = payload.get(field) or []
    # 序号按原批的附件顺序，不按能打开几份重新排。同名同页也能分清。
    order = {f["part_ref"]: i for i, (_, _, f) in enumerate(statement_parts(command), 1)}
    choices = {}
    for ref, (name, sheets) in originals.items():
        label = f"第 {order[ref]} 份 · {name}"
        if field == "source_sheets":
            for sheet in sheets:
                choices[ref, sheet] = f"{label} · {sheet}"
        else:
            choices[ref, None] = f"{label} · {'、'.join(sheets)}"
    for row in selected:
        ref = row["part_ref"] if isinstance(row, dict) else row
        prefix = f"第 {order[ref]} 份 · " if ref in order else ""
        if isinstance(row, dict):
            choices.setdefault((ref, row["sheet"]), f"{prefix}原页未找到 · {row['sheet']}")
        elif not ref.startswith(("File:", "Communication:")):
            choices.setdefault((ref, None), prefix + "原表未找到")
    return [{"path": f"/{field}/{_digest(choice)}", "label": label, "type": "select",
             "choice": choice, "value": "核对" if choice in selected else "不核", "options": [{"value": v, "label": v} for v in ("核对", "不核")]}
            for (ref, sheet), label in choices.items() for choice in [{"part_ref": ref, "sheet": sheet} if sheet else ref]] + [
        {"path": f"/lines/{i}/{key}", "label": f"第 {i+1} 行抄录{label}", "type": "number", "value": line.get(key)}
        for i, line in enumerate(payload.get("lines") or []) for key, label in (("amount", "金额"), ("paid", "收付款"))
        if line.get(key) is not None or line.get("amount") is None and line.get("paid") is None]


def _apply_obstacle(repeated, risks):
    """快捷按钮与执行时用同一条限制，旧应付是哪一笔不替人选（#5278）。"""
    from .answered_review_execution_service import permits_distinct

    if (repeated or {}).get("billed"):
        return "先在“先记的那一笔”里选是哪一笔，再入账；这里没有这一栏的，交值班台选"
    if repeated and not permits_distinct(risks[0]["observed_value"]):
        return "这次不能另记一笔，请先核对原单、改对后再办"
    return None


async def _review_entry(db: AsyncSession, review: WechatReview) -> dict[str, Any] | None:
    """这张停下来的单给点的人看：缺什么、读到了什么（能改的几栏）、账上有没有这家。

    待审存取用的是读单账号，所以先用点的人本人的账号核他看得到这条待办：没派给他、也没有待办权限的点不了。"""
    from .answered_review_execution_service import _answered_review_payload_schema
    from .business_agent_registry import get_runtime_record_spec
    from .compiler_policy import compiler_policy
    from .review_reason_presentation import field_label_zh
    from .semantic_fact_helpers import MASTER_ID_FIELD_NAME_FIELDS, PARTY_ROLE_BY_FIELD_TOKEN

    stored = json.loads(review.suggested_data_json or "{}")
    recalled = is_source_recall_review_payload(stored)
    payload = (stored.get("editable_owner_command") or {}).get("payload") or {}
    record_type = str(stored.get("record_type") or review.suggested_type or "")
    spec = get_runtime_record_spec(record_type)
    reconciliation = spec and spec.effect == "context" and spec.owner_case_context_reader and not recalled
    risks = stored.get("risks") or []
    messages = sorted({int(value) for value in payload.get("source_message_ids") or []} - {int(review.wechat_message_id)})
    field = risks[0].get("field") if len(risks) == 1 else None
    choice = risks[0].get("observed_value") if field in ("bank_account", "tax_category") else None
    if not settings.generic_runtime and not reconciliation and not choice:
        return None
    known = {} if recalled else _answered_review_payload_schema(record_type)["properties"]
    columns = ((known.get("lines") or {}).get("items") or {}).get("properties", {})
    goods, creatable = record_type in _ENTRY_ORIGINALS and "item_name" in columns, "rate" in columns  # 退货、折让的货账上一定有，不建新的
    unknown, reasons = [], []
    operations = get_runtime_registry().resolve_capability
    erp = operations("platform.operations.composition", "ErpClient").from_settings()
    try:
        if await erp.get("ToDo", review.name) is None:
            raise WorkItemActionError("work_item_not_open", "这条待办已经不在了，请刷新")
        if isinstance(choice, dict) and choice.get("owner_answers"):
            path = f"/{field}"
            options = [{"value": answer["field_updates"][path], "label": label} for label, answer in choice["owner_answers"].items()]
            return {"fields": [{"path": path, "label": choice["say"], "type": "select", "options": options, "value": None}],
                    "unknown": [], "reasons": [], "messages": messages}
        statement = []
        if reconciliation and (command := stored.get("editable_owner_command")):
            from backend.modules.platform.evidence.public import read_source_file
            from .original_source_read import statement_choice, statement_originals

            originals = {}
            async for file, raw in statement_originals(erp, command):
                try:
                    sheets = read_source_file(raw, filename=file["filename"])[1]["sheets"]
                except ValueError:
                    continue
                originals[file["part_ref"]] = file["filename"], [s["name"] for s in sheets]
            statement = _statement_fields(command, statement_choice(known), originals)
        for index, line in enumerate(payload.get("lines") or [] if goods and creatable else []):
            name = line.get("item_name") or line.get("item_code")
            if not line.get("line") and name and not (await operations("entry.manual-drafts", "match_master")(
                    erp, "Item", line.get("item_code") or name)).get("exact"):
                unknown.append({"kind": "item", "label": "新货品的名称", "name": name, "name_path": f"/lines/{index}/item_name"})
        modes = await operations("platform.operations.composition", "enabled_payment_modes")() if "payment_method" in known else []
    except operations("platform.operations.composition", "LedgerError") as exc:
        raise WorkItemActionError("work_item_not_yours", "这条待办没派给你，请派给你的人或管理员来点") from exc
    finally:
        await erp.close()
    if recalled:  # 撤回复核没有要入账的：写清哪张单还在账上，要作废就在卡上当场作废，看过就收
        return {"fields": [], "unknown": [], "reasons": review_questions(stored) or [stored["_review_reason"]], "nothing_to_record": True, "documents": stored.get("documents") or []}
    # 只核对不记账的（对账单）：核过的只剩归档，没核成的（没认出是哪一家）改好再核一遍。
    confirm = ("再核一遍" if (payload.get("owner_context") or {}).get("recheck") else "归档") if reconciliation else None
    parties = [name for name in ("customer_name", "supplier_name") if payload.get(name)]
    asked = _repeated_payment(stored.get("risks") or []) or {}
    chosen = payload.get("billed")  # 选过又没记成的，那一栏还在，还能改
    defaults, options = asked.get("defaults") or {}, {**_ENTRY_OPTIONS, "billed": tuple((asked.get("billed") or {chosen: chosen, "keep": "是另外一笔"}).items())}
    priced = next((seen for risk in stored.get("risks") or [] if isinstance(seen := risk.get("observed_value"), dict) and seen.get("asks")), {})  # 合计对不上，问每行实际多少钱（#5273）
    options["expense_account"] = [(name, name) for risk in stored.get("risks") or [] if isinstance(seen := risk.get("observed_value"), dict) for name in seen.get("accounts") or ()]  # 付开账前的欠款只列能记的那几个，不和费用混在一起（#5342）
    fields = [{"path": f"/{name}", "label": "订单号" if name == "voucher" and "action" in known else field_label_zh(name, record_type=record_type), "type": kind,
               "value": (operations("platform.operations.composition", "payment_mode_name")(payload.get(name)) if name == "payment_method" else payload.get(name)) or payload.get(fallback),
               **({"code_path": f"/{name.removesuffix('_name')}_code"} if name.endswith("_name") else {}),
               **({"code_path": f"/{name}", "company": settings.erpnext_company} if kind == "Account" else {}),
               **({"options": [{"value": value, "label": label} for value, label in options.get(name) or [(row, row) for row in (modes if name == "payment_method" else known[name].get("enum") or ()) if row]]} if kind == "select" else {})}
              for name, (kind, fallback) in {**_ENTRY_FIELDS, **({"expense_account": ("select", "")} if options["expense_account"] else {})}.items() if name in known
              and not (name in ("received_amount", "payment_method", "reference_no") and "received_amount" in known and not payload.get("received_amount") or name == "paid_by" and not payload.get(name))
              and not (name == "business_date" and "payment_date" in known or name == "original" and goods or name in ("billed", "invoice_type") and f"/{name}" not in defaults and not (name == "billed" and chosen))
              and (confirm is None or confirm == "再核一遍" and kind in ("Customer", "Supplier") and name in (parties or (name,)))]
    if goods:
        back = payload.get("not_receipt") == "return_to_supplier"  # 退给供应商的，原单是收货单，没有收货单的是应付：照单号填
        kind, label = ("text", "退的是哪张收货单（没有收货单的写应付单号）") if back else _ENTRY_ORIGINALS[record_type]
        fields.insert(1, {"path": "/original", "value": payload.get("original"), "type": kind, "label": label, **({} if back else {"code_path": "/original"})})
    for path in priced.get("asks") or ["/paper_total"] * (payload.get("paper_total") is not None and any(risk.get("code") == "source_text_conflict" for risk in stored.get("risks") or [])):  # 原件两处合计打架的，合计也摆一格能改
        *line, name = path.strip("/").split("/")
        fields.append({"path": path, "label": (f"第 {int(line[1]) + 1} 行" if line else "") + field_label_zh(name, record_type=record_type), "type": "number", "sums": "part" if line else "total",
                       "value": (payload["lines"][int(line[1])] if line else payload).get(name)})
    unmoved = [index for risk in stored.get("risks") or [] if isinstance(risk.get("observed_value"), dict) for index in risk["observed_value"].get("unmoved") or ()]
    for index, line in enumerate(payload.get("lines") or []):
        if goods:
            fields.append({"path": f"/lines/{index}/item_name", "code_path": f"/lines/{index}/item_code", "label": f"第 {index + 1} 行货品",
                           "value": line.get("item_name") or line.get("item_code"), "type": "Item"})
        # 新货、当成人工的、库存不够又从来没进过库的，摆出来看一眼、能改；平常的货不多摆一栏。
        if "kind" in columns and (line.get("kind") == "service" or index in unmoved or any(row["name_path"] == f"/lines/{index}/item_name" for row in unknown)):
            fields.append({"path": f"/lines/{index}/kind", "label": f"第 {index + 1} 行算哪种", "value": line.get("kind"), "type": "select", "options": [{"value": value, "label": label} for value, label in _ENTRY_OPTIONS["kind"]]})
        fields += [{"path": f"/lines/{index}/{name}", "label": f"第 {index + 1} 行{label}", "value": line.get(name), "type": kind}
                   for name, (label, kind) in _ENTRY_LINE_FIELDS.items()
                   if name in columns and (line.get(name) is not None or goods and name in ("qty", "uom", "rate", "allowance_rate"))]
    fields += [{"path": path, "code_path": path, "label": f"第 {index + 1} 行{label}", "value": line.get(name),
                "type": "Warehouse", "company": settings.erpnext_company}
               for index, line in enumerate(payload.get("lines") or [])
               for name, label, told in (("warehouse", "仓库", "warehouse"), ("rejected_warehouse", "不良品仓", "rejected_qty")) if line.get(told)
               for path in (f"/lines/{index}/{name}",)]
    # 这家在不在账上，和货品一样自己查：读单先开口问“是不是新客户”的没带“认不出这家”那条，卡上只出“按原样入账”，
    # 点过一次才冒出“建档并记”，值班台叫人点的按钮找不到（#4795，12-26）。
    risks = [{"code": "master_data_ambiguous", "field": name} for name in parties if confirm is None and not payload.get(f"{name.removesuffix('_name')}_code")
             and all(risk.get("field") != name for risk in stored.get("risks") or [])] + (stored.get("risks") or [])
    for risk in risks:
        if isinstance(risk.get("observed_value"), dict) and risk["observed_value"].get("say"):
            reasons.extend(review_questions(stored, [risk]))
            continue
        if not goods and risk.get("field") in ("original", "lines") and risk.get("code") == "source_required_field_missing":
            reasons.append("没认出这张单对的是哪张原单，在下面填上原单号再入账。")
            continue
        id_field, party_field = next(((key, names[0]) for (domain, key), names in MASTER_ID_FIELD_NAME_FIELDS.items()
                                      if domain == "party" and names[0] == risk.get("field")), ("", ""))
        name = str(payload.get(party_field) or payload.get(_ENTRY_FIELDS.get(party_field, ("", ""))[1]) or "").strip()
        if risk.get("code") == "master_data_ambiguous" and name and not payload.get(id_field):
            label = field_label_zh(party_field, record_type=record_type)
            found = await compiler_policy().context_data.resolve_master_data(
                db, "party", name, role=PARTY_ROLE_BY_FIELD_TOKEN[party_field.split("_", 1)[0]])
            if found.status == "resolved" and len(risks) > 1:
                continue
            if found.status in ("new", "role_missing"):
                unknown.insert(0, {"kind": "party", "label": f"新{label}的名称", "name": name, "name_path": f"/{party_field}", "id_path": f"/{id_field}"})
            reasons.append({
                "new": f"账上没有供应商“{name}”，也就没有它的应付。只有这张票、没有别的单（比如买办公用品），点“建档并记这张单”，建好就按票面补记一张应付；"
                       "是送来的货，先把送货单发进来记完，再来点。" if "payable" in known else
                       f"账上没有{label}“{name}”。新{label}就点“建档并记这张单”；已经有的，把名字改成账上那个再入账。",
                "role_missing": f"“{name}”账上有，但还不是{label}。确实是{label}就点“建档并记这张单”；认错了就把名字改对再入账。",
                "ambiguous": f"账上有好几家对得上{label}“{name}”，把名字改成账上那一家的全名再入账；是另一家新的，先在账上建好它。",
                "resolved": f"{label}“{name}”账上已经有了，可以直接入账。",
                "invalid": f"“{name}”是本公司自己的名字，把{label}改成对方的名字再入账。",
            }.get(found.status, f"{label}“{name}”在账上停用了，先启用它再入账，或者改成别的名字。"))
            continue
        reasons.extend(review_questions(stored, None if risks == stored.get("risks") and len(risks) == 1 else [risk]))
    if not reconciliation and asked and not asked.get("billed"):
        confirm = "按原样入账（另记）" if not _apply_obstacle(asked, stored["risks"]) else "核对改正后再办"
    # 文字和照片常分几条发，卡上只带着打头那一条：其余的也摆出来，点的人才对得了原图。
    return {"fields": statement + fields, "unknown": unknown, "confirm": confirm, "reasons": list(dict.fromkeys(filter(None, reasons))),
            **({"originals": [ref[5:] for ref in payload.get("attachment_refs") or [] if ref.startswith("File:")]} if reconciliation else {}),
            # 卡上问的那句，点入账就算照着答了：改了别的栏再点，也带上这个答案，不再问一遍。
            "defaults": defaults, "answers": {said: answer["field_updates"] for said, answer in priced.get("owner_answers", {}).items()} if priced else None, "others": bool(priced) and len(stored.get("risks") or []) > 1,
            **({"nothing_to_record": True} if record_type == "ignore" else {}),  # 认不出、不归这里记的：没有能入账的东西
            "messages": messages}


def _entry_resolution(entry: dict[str, Any], action_id: str, edits: dict[str, Any], *, original_refs=()) -> dict[str, Any]:
    """按点的处理拼答复。换了往来方名字，原来认的编号和档名一起清掉，否则还按旧的那家记。"""
    # 点了“建档并记”：没从账上另挑的都建。往来方走共用的建档，货品打个勾，由写账口和这张单一次办成。
    picked = {row["path"] for row in entry["fields"] if edits.get(row.get("code_path"))}
    creating = [row for row in entry.get("unknown") or [] if action_id == "create_party" and row["name_path"] not in picked]
    updates = {**(entry.get("defaults") or {}), **{row["name_path"]: row["name"] for row in creating}, **edits}
    sheets = [row for row in entry["fields"] if "choice" in row]
    if any(row["path"] in updates for row in sheets):
        path = sheets[0]["path"].rsplit("/", 1)[0]
        updates[path] = [row["choice"] for row in sheets if updates.pop(row["path"], row["value"]) == "核对"]
        if path == "/attachment_refs":
            updates[path].extend(ref for ref in original_refs if ref.startswith(("File:", "Communication:")))
    for row in creating:
        if row["kind"] == "item":
            stem = row["name_path"].removesuffix("item_name")
            updates.update({f"{stem}item_code": None, f"{stem}new_item": True})
    # 换了订单或货品，原来认的订单行一起清掉，由写账口按新的重认。
    for stem in [row["path"].removesuffix("item_name") for row in entry["fields"] if row["path"].endswith("/item_name")]:
        if "/original" in updates or f"{stem}item_code" in updates:
            # 上回点过“建档并记”没记成的，这回挑了账上已有的，就不再当新货去建（不去掉这个勾，永远报“已经存在”，#5072）。
            updates = {f"{stem}line": None, **({f"{stem}new_item": False} if updates.get(f"{stem}item_code") else {}), **updates}
    for name_path in [path for path in updates if path in ("/customer_name", "/supplier_name")]:
        stem = name_path.removesuffix("_name")
        updates = {f"{stem}_code": None, f"{stem}_party_id": None, **updates}
    if party := next((row for row in creating if row["kind"] == "party"), None):
        if any(row["path"] == "/payable" for row in entry["fields"]):  # 新供应商账上不会有应付，卡上已写明建好就补记；钱付给了它的分公司的，记票那头会再问一句
            updates.setdefault("/payable", "new_party")
        return {"field_updates": updates, "master_data": [
            {"domain": "party", "canonical_name": updates[party["name_path"]], "bind_paths": [party["id_path"]]}]}
    return {"field_updates": updates, **({} if entry.get("others") else {"confirm_as_is": True})}  # 问每行多少钱的卡上还有别的疑点：只答这一问，别的留着


async def create_new_resolution(db: AsyncSession, review_id: int, edits: dict[str, Any]) -> dict[str, Any]:
    """老板对值班台说了“是新的”：照他自己点“建档并记这张单”拼答复，两处同一套；上一趟已经建好的，这趟就照原样记（#4795）。"""
    review = (await _wechat_item(db, f"review:wechat:{review_id}"))["_review"]
    return {"disposition": "apply", **_entry_resolution(await _review_entry(db, review), "create_party", edits)}


async def _expense_claim(item: dict[str, Any], step: str, **given: Any) -> Any:
    """员工报销那条待办：卡上问什么、批准怎么记账都由录入模块办，用点的人（值班台转老板的话时是值班台）自己的账号。"""
    resolve = get_runtime_registry().resolve_capability
    erp = resolve("platform.operations.composition", "ErpClient").from_settings()
    try:
        return await resolve("entry.manual-drafts", step)(erp, company=settings.erpnext_company, todo=await erp.get("ToDo", _todo_name(item), live=True), **given)
    finally:
        await erp.close()


async def _wechat_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    review_id = _item_id(item_key, "review:wechat:")
    review = await get_wechat_review(review_id)
    if review is None or review.review_status != "pending":
        # 自己收掉的说清为什么：前一页和后来那页合成一张记了，点的人要知道记成了哪张（#5267）。
        why = json.loads(review.final_data_json or "{}").get("reason") if review is not None and str(review.reviewer or "").startswith("ai-duty-desk:source-evidence:") else ""
        raise WorkItemActionError("work_item_not_open", f"这条已经收掉了：{why}。请刷新" if why else "这条待审已经处理过了，请刷新")
    return {
        "kind": "review",
        "item_key": item_key,
        "entry": await _review_entry(db, review),
        "state_version": f"{review.id}:{review.review_status}:{_digest(review.suggested_data_json or '')}",
        "_review": review,
        "_event_key": f"wechat-review:{review_id}",
    }


async def _mail_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    if attention_policy().mail_channel is None:
        raise WorkItemActionError("work_item_owner_missing", "本企业没有邮件功能")
    message_key, separator, requested_round = item_key.removeprefix("review:mail:").partition(":")
    message_id = _item_id(message_key, "")
    message = next(iter(await require_mail_channel().read_messages(db, message_ids=[message_id])), None)
    open_statuses = set(attention_policy().open_mail_review_statuses or ())
    if message is None or message.review_status not in open_statuses:
        raise WorkItemActionError("work_item_not_open", "这封邮件已经处理过了，请刷新")
    updated = message.updated_at.isoformat() if message.updated_at else ""
    # 这一轮 = 这封邮件最新一份还在待审的代理审核单（与“要你处理”那一行同一口径）。
    rounds = await require_mail_channel().read_reviews(
        db, message_ids=[message_id], source="agent", statuses=["needs_review"], limit=10_000)
    review_round = rounds[0].id if rounds else None
    if separator and _item_id(requested_round, "") != review_round:
        raise WorkItemActionError("work_item_not_open", "这张邮件待审已变更，请刷新")
    return {
        "kind": "review",
        "item_key": item_key,
        "source_identity": {"review_round": review_round},
        "state_version": f"{message.id}:{message.review_status}:{review_round}:{updated}",
        "_message_id": int(message.id),
        "_event_key": f"mail-review:{message_id}:{review_round or message.review_status}",
    }


async def _anomaly_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    queue = await read_work_queue(db, item_key=item_key)
    item = next((row for row in queue.get("items") or []
                 if row.get("item_key") == item_key and row.get("kind") == "anomaly"), None)
    if item is None or item.get("lifecycle_status") == "resolved":
        raise WorkItemActionError("work_item_not_open", "这条异常已经不在了，请刷新")
    return {
        **item,
        "state_version": _digest([item_key, item.get("source_updated_at"), item.get("answer_binding")]),
    }


async def _duty_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    """值班台正在问的那一行（现读任务板）；所有者已回话或值班台不再等，就不能再答。"""
    queue = await read_work_queue(db, item_key=item_key)
    item = next((row for row in queue.get("items") or []
                 if row.get("item_key") == item_key and row.get("duty_question")), None)
    if item is None:
        raise WorkItemActionError("work_item_not_open", "值班台已经不在等这个回答了，请刷新")
    return {**item, "state_version": _digest([item_key, item["duty_question"]])}


async def _open_followup_ids(db: AsyncSession, channel: str) -> set[int]:
    """渠道 Owner 现在算作待回复的那几封（与计数、大屏同一份），直接读正式来源，不读快照。"""

    followups = attention_policy().communication_followups
    if followups is None:
        raise WorkItemActionError("work_item_owner_missing", "这个渠道没有启用")
    return {int(row["source_id"]) for row in await followups(db) if str(row["channel"]) == channel}


async def _followup_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    _, channel, raw_id = (item_key.split(":", 2) + ["", ""])[:3]
    source_id = _item_id(raw_id, "")
    queue = await read_work_queue(db, item_key=item_key)
    item = next((row for row in queue.get("items") or [] if row.get("item_key") == item_key), None)
    if item is None or source_id not in await _open_followup_ids(db, channel):
        raise WorkItemActionError("work_item_not_open", "这条已经不用回复了，请刷新")
    return {**item, "state_version": _digest([item_key, item.get("source_updated_at")]),
            "_channel": channel, "_source_id": source_id}


async def _duty_control_item() -> dict[str, Any]:
    """值班开关这一“件”：现读开关；读不到不出卡（调度那头读不到同样按暂停处理）。"""
    from backend.modules.platform.agent_attention.public import DUTY_CONTROL_ITEM_KEY
    from .group_agent_runtime_service import read_duty_control

    try:
        control = await read_duty_control()
    except Exception as exc:  # noqa: BLE001
        raise WorkItemActionError("work_item_owner_missing", "值班开关现在读不到，没法暂停或恢复") from exc
    return {"kind": "control", "item_key": DUTY_CONTROL_ITEM_KEY, "control_state": control["state"],
            "state_version": control["version"], "_control": control}


async def _resolve_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    key = str(item_key or "").strip()
    if key.startswith("control:"):
        from backend.modules.platform.agent_attention.public import DUTY_CONTROL_ITEM_KEY

        if key != DUTY_CONTROL_ITEM_KEY:
            raise WorkItemActionError("work_item_kind_unsupported", "这类待办还不能在这里处理")
        return await _duty_control_item()
    if ":erpnext:" in key:
        queue = await read_work_queue(db, item_key=key)
        item = next(iter(queue["items"]), None)
        if item is None or not (item.get("source_identity") or {}).get("todo_key"):
            raise WorkItemActionError("work_item_not_open", "这条待办已经不在了，请刷新")
        if ":expense-claim:entry:" in key:
            item["entry"] = await _expense_claim(item, "claim_card")
        return {**item, "state_version": _digest([key, item["source_updated_at"], item["source_identity"]])}
    if key.startswith("reply:"):
        return await _followup_item(db, key)
    if key.startswith("review:wechat:"):
        return await _wechat_item(db, key)
    if key.startswith("review:mail:"):
        return await _mail_item(db, key)
    if key.startswith("anomaly:"):
        return await _anomaly_item(db, key)
    read_failed = settings.generic_runtime and key.startswith("duty:incident:wechat:")
    if key.startswith("duty:duty:") or read_failed:
        queue = await read_work_queue(db, item_key=key)
        item = next((row for row in queue["items"] if row["item_key"] == key and row["kind"] == "duty"), None)
        if item is None and read_failed:
            raise WorkItemActionError("work_item_not_open", "这条已经处理过了，请刷新")
        if item is not None and read_failed:
            untaken = bool(item["source_identity"].get("untaken"))  # 没有原件的重读不了，只有看过
            item["entry"] = {"fields": [], "unknown": [], "reasons": [], "read_failed": not untaken, "nothing_to_record": untaken}
        if item is not None:
            return {**item, "state_version": _digest(item["source_identity"])}
    raise WorkItemActionError("work_item_kind_unsupported", "这类待办还不能在这里处理")


def _todo_name(item: dict[str, Any]) -> str | None:
    """这件事在账本上是哪条待办（待审、编号待办各记在一处）；值班开关这类没有。"""
    review = item.get("_review")
    return review.name if review is not None else ((item.get("retained_context") or {}).get("evidence") or {}).get("todo")


def _clean_note(note: str | None) -> str:
    text = str(note or "").strip()
    if len(text) > _MAX_NOTE_LENGTH:
        raise WorkItemActionError("work_item_note_too_long", "补充的话太长了")
    return text


def _preview_hash(item: dict[str, Any], action_id: str, note: str, edits: dict[str, Any]) -> str:
    return _digest({"item_key": item["item_key"], "action_id": action_id, "state_version": item["state_version"],
                    "note": note, **({"edits": edits} if edits else {})})


# 沟通待办的两个处理：点了就由渠道 Owner 记沟通关闭。
_FOLLOWUP_OUTCOMES = frozenset({"replied", "not_needed"})


async def _prepare(db: AsyncSession, *, item_key: str, action_id: str, note: str | None,
                   edits: dict[str, Any] | None = None, expected_modified: str | None = None) -> dict[str, Any]:
    item = await (_duty_item(db, item_key) if action_id == "answer_duty" else _resolve_item(db, item_key))
    spec = find_work_item_action(item, action_id)
    if spec is None or spec["kind"] == "client":
        raise WorkItemActionError("work_item_action_unavailable", "这条待办现在不能这样处理")
    clean_note = _clean_note(note)
    if spec.get("needs_note") and not clean_note:
        raise WorkItemActionError("work_item_note_required", "请补一句话")
    changes = ([{"label": "回复对方", "before": "待回复", "after": spec["label"]}]
               if spec["target"] == "communication_followup" and action_id in _FOLLOWUP_OUTCOMES else [])
    if action_id == "rerun_hint":
        changes = _rerun_changes(item)
    elif action_id in ("pause_duty", "resume_duty"):
        changes = await _control_changes(db, item, action_id)
    edits = dict(edits or {})
    if spec["target"] == "native_todo" and action_id == "as_is" and edits.keys() == {"watch_until"}:
        # 补录原答复不能从今天重新多等一轮。期限和原话一起进预览指纹，不能在执行时改掉。
        try:
            until = date.fromisoformat(str(edits["watch_until"])).isoformat()
        except ValueError as exc:
            raise WorkItemActionError("work_item_edit_invalid", "请填最晚等待日，格式为年-月-日") from exc
        today = datetime.now(ZoneInfo(settings.business_timezone)).date()
        if until != edits["watch_until"] or not today.isoformat() < until <= watch_until():
            raise WorkItemActionError("work_item_edit_invalid", "最晚等待日要在今天以后，不能超过约定的关注天数")
        changes.append({"label": "最晚等到", "before": item["source_identity"].get("date") or "", "after": until})
    elif edits:
        labels = {row["path"]: row for row in (item.get("entry") or {}).get("fields") or []}
        codes = {row.get("code_path") for row in labels.values() if row["path"] in edits}  # 从账上挑的那家，名字和档名一起交
        if action_id not in ("edit", "create_party") or not edits.keys() <= labels.keys() | codes:
            raise WorkItemActionError("work_item_edit_invalid", "这几栏不能在这里改，请刷新后再试")
        changes += [{"label": labels[path]["label"], "before": labels[path]["value"], "after": value} for path, value in edits.items() if path in labels]
    prepared = {"item": item, "spec": spec, "note": clean_note, "changes": changes, "edits": edits,
                "preview_hash": _preview_hash(item, action_id, clean_note, edits)}
    # 网页开表单传空版本，只读问题；确认卡直接预览（None）或看过问题再点才试办。
    if (spec["target"] == "wechat_review" and expected_modified != ""
            and action_id in ("apply_as_is", "edit", "create_party", "ignore_source")):
        from backend.kernel.runtime.public import preview_only
        from .answered_review_execution_service import AnsweredReviewExecutionError

        try:
            with preview_only():
                trial = await _apply_wechat(db, prepared=prepared, actor="owner", relay=None, preview_only=True)
        except AnsweredReviewExecutionError as exc:
            raise WorkItemActionError(exc.code, exc.message) from exc
        except ReviewStoreConflict as exc:
            raise WorkItemActionError("work_item_preview_mismatch", str(exc)) from exc
        if "document_changes" in trial:
            prepared["document_changes"] = trial["document_changes"]
            prepared["preview_hash"] = _digest([prepared["preview_hash"], trial["document_changes"]])
    return prepared


def _rerun_changes(item: dict[str, Any]) -> list[dict[str, str]]:
    """带提示重读的确认卡：先核有原件，再写清会发生什么（拒绝无原件）。"""
    review = item.get("_review")
    source = (int(review.wechat_message_id) if review is not None and review.wechat_message_id
              else item.get("_message_id"))
    if not source:
        raise WorkItemActionError("work_item_source_missing", "这一件没有原件可重读")
    return [{"label": "重读", "before": "待审", "after": "交值班台，让员工带这句提示重读这一件（约 1 次模型调用）"},
            {"label": "结果", "before": "", "after": "只出待你确认的新候选，不直接改账"}]


async def _control_changes(db: AsyncSession, item: dict[str, Any], action_id: str) -> list[dict[str, str]]:
    pause = action_id == "pause_duty"
    control = item["_control"]
    by = f"（{control['signer']} 暂停）" if control.get("signer") and control["state"] == "paused" else ""
    return [{"label": "值班", "before": ("已暂停领新件" + by) if control["state"] == "paused" else "照常领件",
             "after": "暂停领新件，手上这件照常收尾" if pause else "按原有授权恢复领件"}]


async def preview_work_item_action(
    db: AsyncSession, *, item_key: str, action_id: str, note: str | None = None, edits: dict[str, Any] | None = None,
    expected_modified: str | None = None,
) -> dict[str, Any]:
    """只读：这条待办现在能不能做这个处理、做了会怎样，以及执行时要带回的指纹。"""

    prepared = await _prepare(db, item_key=item_key, action_id=action_id, note=note, edits=edits, expected_modified=expected_modified)
    item = prepared["item"]
    # 两端共用已有卡片预览。无可编辑栏的也必须以本人权限读到这张待审，才返回问题。
    if not item.get("entry") and action_id in ("ignore_source", "acknowledge") and (
            item.get("_review") or (item.get("source_identity") or {}).get("review_round")):
        review = item.get("_review") or await get_mail_review(item["source_identity"]["review_round"])
        operations = get_runtime_registry().resolve_capability
        erp = operations("platform.operations.composition", "ErpClient").from_settings()
        try:
            if not review or not await erp.get("ToDo", review.name):
                raise WorkItemActionError("work_item_not_open", "这张待审已经处理过了，请刷新")
            stored = json.loads(review.payload_json or "{}")
            risks = stored.get("risks") or []
            blocked = item.get("_review") and _apply_obstacle(_repeated_payment(risks), risks)
            keys = (action_id,) if blocked else ("apply_as_is", action_id)
            item["entry"] = {"fields": [], "unknown": [], "reasons": review_questions(stored),
                             "quick": [spec for spec in work_item_actions(item) if spec["action_id"] in keys]}
        except operations("platform.operations.composition", "LedgerError") as exc:
            raise WorkItemActionError("work_item_not_yours", "这条待办没派给你，请派给你的人或管理员来点") from exc
        finally:
            await erp.close()
    return _action_preview(prepared, expected_modified)


def _action_preview(prepared: dict[str, Any], expected_modified: str | None) -> dict[str, Any]:
    spec, item = prepared["spec"], prepared["item"]
    entry, fingerprint = item.get("entry"), prepared["preview_hash"]
    linked = (item.get("retained_context") or {}).get("evidence") or {}
    about = item.get("reason" if linked.get("name") and item.get("subject_label") == linked["name"] else "title") or ""
    # 确认卡展示预览后再点。工作台先点再自动预览，必须对上点的人看到的原待审（#5281）。
    # 打开表单也借“不入账”读问题。没带原版本只给读，旧页面不能把新问题的指纹直接交去执行。
    if spec["target"] == "wechat_review" and spec["action_id"] not in ("handoff", "rerun_hint"):
        review = item["_review"]
        if entry:
            entry = {**entry, "modified": review.modified}
        if expected_modified is None:  # 直接展示预览的确认卡，只沿用本人可见的提问
            about = "\n".join((entry or {}).get("reasons") or []) or about
        elif not expected_modified and spec["action_id"] == "ignore_source" and entry:
            fingerprint = None
        elif not expected_modified or expected_modified != review.modified:
            raise WorkItemActionError("work_item_preview_mismatch", "这张单的提问已更新，请看过再答")
    return {
        "schema_version": WORK_ITEM_ACTION_SCHEMA_VERSION,
        "item_key": item["item_key"],
        "about": about,
        "action": {key: spec[key] for key in ("action_id", "label", "kind", "writes", "target")},
        "changes": prepared["changes"] + [cell for plan in prepared.get("document_changes", ()) for cell in plan["changes"]],
        **({"todo": _todo_name(item)} if settings.generic_runtime else {}),
        **({"entry": entry} if entry else {}),
        "preview_hash": fingerprint,
    }


def _answer_text(spec: dict[str, Any], note: str) -> str:
    return f"{spec['label']}：{note}" if note else spec["label"]


async def _join_recorded(repeated: dict[str, Any], review: WechatReview) -> None:
    """不入账不等于认下错号。只把本笔的原件挂到此刻按同一入口仍能核对的唯一原单。"""
    recorded, rows, where = repeated.get("recorded") or [], repeated.get("rows") or [], repeated.get("where")
    if len(recorded) != 1 or len(rows) != 1 or not where:
        return
    resolve = get_runtime_registry().resolve_capability
    store = resolve("platform.source_ingress.composition", "message_store")
    doctype, row = repeated.get("doctype"), rows[0]
    numbers = sorted({int(number) for number in row.get("messages") or ()})
    if not doctype or not numbers or int(review.wechat_message_id) not in numbers:
        return
    # 不入账不是挂图授权。旧卡或换过原单、对象、范围、版本的，只把图留在原消息。
    check = repeated.get("check") or {}
    query, seen = check.get("request") or {}, check.get("result") or {}
    if (not seen.get("scope") or seen.get("names") != recorded or seen.get("kind") not in ("alike", "paper")
            or seen.get("doctype") != doctype or query.get("doctype") != doctype):
        return
    prior = query["rows"][query.get("index") or 0]
    if row["party"] != prior["party"] or set(map(str, numbers)) != set(map(str, prior.get("messages") or ())):
        return
    erp = resolve("platform.operations.composition", "ErpClient").from_settings()
    try:
        doc = await erp.get(doctype, recorded[0], live=True)
        if not doc or doc["docstatus"] != 1 or any(doc.get(key) != value for key, value in where.items()):
            return
        if row["party"] not in (doc.get("customer"), doc.get("supplier"), doc.get("party")):
            return
        if not (await erp.read_method("bizhub_erp.same_one.look", payload=json.dumps({"check": [check]})))["valid"]:
            return
        for source in (await store.get_messages(numbers)).values():
            if (source.source or {}).get("media"):
                await store.attach_receipt(erp, source, doctype, recorded[0])
    finally:
        await erp.close()
    await store.link_documents([(doctype, recorded[0], numbers)])


async def _apply_wechat(
    db: AsyncSession, *, prepared: dict[str, Any], actor: str, relay: dict[str, Any] | None, preview_only: bool = False,
) -> dict[str, Any]:
    from .answered_review_execution_service import execute_answered_wechat_review
    from .original_source_read import load_source_message
    from .business_agent_owner_execution import refresh_promotion_presentations_after_commit

    item, spec, note = prepared["item"], prepared["spec"], prepared["note"]
    review: WechatReview = item["_review"]
    answer_text = _answer_text(spec, note)
    # 所有者点的处理本身就是答复。
    answer_id = f"work-item:{prepared['preview_hash'][:24]}"
    owner_action = {"actor": actor, "preview_hash": prepared["preview_hash"], "modified": review.modified}
    if relay:
        answer_text = f"{answer_text}（{relay['basis']}）"
    resolution: dict[str, Any] = {"record_type": str(review.suggested_type or "")}
    stored = json.loads(review.suggested_data_json or "{}")
    repeated = _repeated_payment(stored.get("risks") or [])
    if spec["action_id"] == "apply_as_is":
        if obstacle := _apply_obstacle(repeated, stored.get("risks")):
            raise WorkItemActionError("entry_incomplete", obstacle)
        resolution.update(disposition="apply", **({"occurrence_decision": "distinct"} if repeated else {"confirm_as_is": True}))
    elif spec["action_id"] in ("edit", "create_party"):
        refs = ((stored.get("editable_owner_command") or {}).get("payload") or {}).get("attachment_refs") or []
        resolution.update(disposition="apply", **_entry_resolution(item["entry"], spec["action_id"], prepared["edits"], original_refs=refs))
        answer_text = "；".join([answer_text, *(f"{row['label']}改成 {row['after']}" for row in prepared["changes"])])
    elif (repeated or {}).get("fills"):  # 点“不入账”就是认下“是同一张”：货不再记，那张上缺的照问话里写的补上
        resolution.update(disposition="apply", occurrence_decision="same")
    elif preview_only:
        return {}  # 打开表单也走“不入账”，没有要补的就不试办。
    else:
        resolution.update(disposition="ignore_source")
    if "document_changes" in prepared:
        resolution["document_changes"] = prepared["document_changes"]
    result = await execute_answered_wechat_review(
        db, event_key=item["_event_key"], review_id=int(review.id),
        source_message_id=int(review.wechat_message_id), answer_id=answer_id,
        answer_text=answer_text, resolution=resolution, owner_action=owner_action, preview_only=preview_only,
    )
    if preview_only:
        return result
    await db.commit()
    if resolution["disposition"] == "ignore_source" and repeated:
        await _join_recorded(repeated, review)
    await sync_attention_todos(db, record_type=resolution["record_type"])
    message = await load_source_message(db, int(review.wechat_message_id))
    if message is not None:
        await refresh_promotion_presentations_after_commit(db, source_ids=(int(message.id),))
    return {
        "status": result.get("status"),
        "answer_id": answer_id,
        # 没记上的，缺什么在这里说。
        **({"reasons": review_questions(stored, result.get("risks") or [])} if result.get("status") in ("still_blocked", "partial_resolution_recorded") else {}),
        "readback": {
            "review_status": result.get("review_status"),
            "formal_readback_verified": result.get("formal_readback_verified"),
        },
        "owner_result": result,
    }


async def _apply_mail(
    db: AsyncSession, *, prepared: dict[str, Any], actor: str, relay: dict[str, Any] | None,
) -> dict[str, Any]:
    item, note, spec = prepared["item"], prepared["note"], prepared["spec"]
    settle = attention_policy().settle_mail_review
    if settle is None:
        raise WorkItemActionError("work_item_owner_missing", "邮件模块没有启用")
    apply = spec["action_id"] == "apply_as_is"
    notes = note or ("所有者确认按原样入账" if apply else "所有者已读，不用写库")
    if relay:
        notes = f"{notes}（{relay['basis']}）"
    result = await settle(db, message_id=item["_message_id"], review_status="approved" if apply else "skipped",
                          actor=actor, notes=notes)
    message = next(iter(await require_mail_channel().read_messages(db, message_ids=[item["_message_id"]])), None)
    status = message.review_status if message is not None else None
    verified = status in ({"approved", "applied"} if apply else {"skipped"})
    return {"status": "applied" if verified else "still_blocked",
            "readback": {"review_status": status, "verified": verified}, "owner_result": result}


async def _apply_followup(
    db: AsyncSession, *, prepared: dict[str, Any], actor: str, source: str, relay: dict[str, Any] | None,
) -> dict[str, Any]:
    item, spec, note = (prepared[key] for key in ("item", "spec", "note"))
    quote = f"（{relay['basis']}）" if relay else ""
    result = await attention_policy().close_communication_followup(
        db, channel=item["_channel"], source_id=item["_source_id"], outcome=spec["action_id"], actor=actor,
        notes=f"所有者在待办卡片上选：{spec['label']}{quote}",
    )
    closed = item["_source_id"] not in await _open_followup_ids(db, item["_channel"])
    return {"status": "applied" if closed else "still_blocked", "changes": prepared["changes"],
            "readback": {"closed": closed, "verified": closed}, "owner_result": result}


async def _apply_native_todo(db, *, prepared, actor, source, relay):
    item, spec, note = (prepared[key] for key in ("item", "spec", "note"))
    # 关注原因直接展示给人，转交依据只留在待办时间线上。其余动作沿用原有留痕。
    attribution = ""
    if relay:
        if spec["action_id"] == "as_is":
            attribution = relay["basis"]
        else:
            note += f"（{relay['basis']}）"
    identity = item["source_identity"]
    if spec["action_id"] == "handoff":
        recorded = await _ai_patrol("record_owner_words")(
            db, event_key=item["subject_keys"][0], words=note, channel=source, actor=actor,
            item_key=item["item_key"], owner_relay=relay, decision_id=prepared["preview_hash"],
        )
        return {"status": "handed_off", "readback": {"owner_words": recorded}}
    outcome = {"as_is": "watch", "restore": "restore"}.get(spec["action_id"], "close")
    if spec["action_id"] == "edit":  # 批准报销：建职工、记账、关待办一次办完，哪步不成都退回；账早就记过的，下面只关待办
        if not (booked := await _expense_claim(item, 'settle_claim', card=item['entry'], edits=prepared['edits'], note=note)):
            return {"status": "applied", "readback": {"verified": True, "formal_readback_verified": True}}
        note = f"已批准，记在 {booked}{note}"
    elif spec["action_id"] == "ignore_source":
        note = f"不同意，没有记账{note}"
    if outcome == "restore" and not note:
        # 转为异常原因可不写，但待办下要留一句痕（扩展包记成“转为异常：<原因>”）。
        note = "所有者点的，没写原因"
    try:
        readback = await resolve_native_todo(identity["todo_key"], outcome=outcome, note=note,
                                             until=prepared["edits"].get("watch_until"), attribution=attribution,
                                             opened_at=identity["opened_at"], modified=item["source_updated_at"])
    except ValueError as exc:
        raise WorkItemActionError("work_item_not_open", str(exc)) from exc
    return {"status": "applied" if readback["verified"] else "still_blocked", "readback": {**readback, "formal_readback_verified": readback["verified"]}}


async def _apply_close(
    db: AsyncSession, *, prepared: dict[str, Any], actor: str, relay: dict[str, Any] | None,
) -> dict[str, Any]:
    item, note = prepared["item"], prepared["note"]
    if relay:
        note = f"{note}（{relay['basis']}）"
    queue = await read_work_queue(db, item_key=item["item_key"])
    row = next((entry for entry in queue.get("items") or [] if entry.get("item_key") == item["item_key"]), None)
    if row is None:
        raise WorkItemActionError("work_item_not_open", "这件事已经不在了，请刷新")
    await close_work_item(db, item=row, note=note, actor=actor)
    await db.commit()
    after = await read_work_queue(db, item_key=item["item_key"])
    gone = not any(entry.get("item_key") == item["item_key"] for entry in after.get("items") or [])
    return {"status": "applied", "readback": {"closed": gone, "verified": gone}}


async def _apply_duty_control(*, prepared: dict[str, Any]) -> dict[str, Any]:
    """暂停或恢复：用点的人本人的登录写，签发人就是他；开关在预演之后变过就拒绝（写入时再核一次版本）。"""
    from .group_agent_runtime_service import write_duty_control

    pause = prepared["spec"]["action_id"] == "pause_duty"
    try:
        saved = await write_duty_control(state="paused" if pause else "running", reason=prepared["note"],
                                         expected_version=prepared["item"]["state_version"])
    except PermissionError as exc:
        raise WorkItemActionError("work_item_not_yours", str(exc)) from exc
    except ValueError as exc:
        raise WorkItemActionError("work_item_preview_mismatch", str(exc)) from exc
    return {"status": "applied", "readback": {"control": saved, "verified": True}}


async def apply_work_item_action(
    db: AsyncSession,
    *,
    item_key: str,
    action_id: str,
    expected_preview_hash: str,
    actor: str,
    source: str,
    note: str | None = None,
    edits: dict[str, Any] | None = None,
    relay: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """执行一条待办处理：必须带回预览指纹；转交（``relay``）时记下 Agent 名和所有者原话。

    转交的署名与统一更正入口同一处（``relay_attribution``）。待办处理是所有者的处理（答复、交值班台的话
    进“所有者的话”收件箱），只收调用方明说是所有者为这件事说的原话（``requested_by="owner"``）；
    别人的单子、拿通用规矩办某一件的，走统一更正入口或值班台，不在这里转交。
    """

    if relay:
        from backend.modules.platform.evidence.public import (
            OWNER_AGENT_EDITOR_PREFIX, BusinessEditError, relay_attribution,
        )

        try:
            editor, basis = await relay_attribution(
                db, relay_agent=str(relay.get("agent") or ""), owner_quote=str(relay.get("owner_quote") or ""),
                evidence_message_ids=None, action="转交", requested_by=relay.get("requested_by"))
        except BusinessEditError as exc:
            raise WorkItemActionError("work_item_relay_invalid", str(exc)) from exc
        if not editor.startswith(f"{OWNER_AGENT_EDITOR_PREFIX}:"):
            raise WorkItemActionError(
                "work_item_relay_not_owner",
                "待办处理只转交所有者为这件事说的原话（requested_by=owner）；别人的单子或套用通用规矩的，"
                "走统一更正入口或值班台")
        relay = {**relay, "agent": editor.split(":", 1)[1], "basis": basis}
        actor = editor
        source = OWNER_AGENT_EDITOR_PREFIX
    prepared = await _prepare(db, item_key=item_key, action_id=action_id, note=note, edits=edits)
    if str(expected_preview_hash or "").strip() != prepared["preview_hash"]:
        raise WorkItemActionError("work_item_preview_mismatch", "这条待办刚变过，请刷新后再处理")
    target = prepared["spec"]["target"]
    if (target == "duty_control" or action_id == "rerun_hint") and relay is None:
        # 暂停/恢复值班、带提示重读是本人确认的提议：页面上只认本人登录会话，接口钥匙不能替所有者点确认。
        from backend.routers.auth import current_request_is_personal_session

        if not current_request_is_personal_session():
            raise WorkItemActionError("work_item_needs_session", "请本人登录后在页面上确认")
    if target == "duty_control":
        result = await _apply_duty_control(prepared=prepared)
    elif action_id == "rerun_hint":
        item = prepared["item"]
        try:
            recorded = await _ai_patrol("record_owner_words")(
                db, event_key=item["_event_key"], channel=source, actor=actor, item_key=item_key, owner_relay=relay,
                words=f"请带这句提示重读这一件，只出待确认的新候选，不直接改账：{prepared['note']}"
                      + (f"（{relay['basis']}）" if relay else ""),
                decision_id=prepared["preview_hash"], request="rerun_hint",
            )
        except ValueError as exc:
            raise WorkItemActionError("work_item_rerun_pending", str(exc)) from exc
        result = {"status": "handed_off", "readback": {"owner_words": recorded}}
    elif target == "native_todo" and action_id != "answer_duty":
        result = await _apply_native_todo(db, prepared=prepared, actor=actor, source=source, relay=relay)
    elif prepared["spec"]["action_id"] == "close":
        result = await _apply_close(db, prepared=prepared, actor=actor, relay=relay)
    elif action_id == "answer_duty" or (action_id == "handoff" and target in {"duty_task", "wechat_review", "mail_review"}):
        # 所有者回值班台的那句话，原话进“所有者的话”收件箱，挂到值班台问的那件事上。
        item = prepared["item"]
        event_key = ((item.get("duty_question") or {}).get("event_key") or item.get("_event_key")
                     or item["source_identity"]["duty_event_key"])
        recorded = await _ai_patrol("record_owner_words")(
            db, event_key=event_key, channel=source, actor=actor,
            item_key=item_key, owner_relay=relay, decision_id=prepared["preview_hash"],
            words=prepared["note"] + (f"（{relay['basis']}）"
                                      if relay else ""),
        )
        result = {"status": "handed_off", "readback": {"owner_words": recorded}}
    elif target == "duty_task":
        try:
            settled = await _ai_patrol("settle_read_failure")(
                db, message_id=int(prepared["item"]["source_identity"]["source_id"]), reread=action_id == "reread", actor=actor)
        except ValueError as exc:
            raise WorkItemActionError("work_item_not_open", str(exc)) from exc
        result = {"status": "applied", "readback": {"formal_readback_verified": settled}}
    elif target == "wechat_review":
        result = await _apply_wechat(db, prepared=prepared, actor=actor, relay=relay)
    elif target == "mail_review":
        result = await _apply_mail(db, prepared=prepared, actor=actor, relay=relay)
    elif target == "communication_followup":
        result = await _apply_followup(db, prepared=prepared, actor=actor, source=source, relay=relay)
    else:
        raise WorkItemActionError("work_item_kind_unsupported", "这类待办需要从负责方入口处理")
    # 本进程刚办完一条：给人看的队列和消息列表下次现算，不再先给办之前那份。
    from backend.kernel.runtime.public import forget_snapshots

    forget_snapshots()
    spec = prepared["spec"]
    return {
        "schema_version": WORK_ITEM_ACTION_SCHEMA_VERSION,
        "item_key": item_key,
        "action": {key: spec[key] for key in ("action_id", "label", "kind", "writes", "target")},
        "actor": actor,
        "source": source,
        # 网页据此判断工作队列快照是否已按这次处理重算（快照生成时间晚于它）。
        "applied_at": datetime.now(timezone.utc).isoformat(),
        **result,
    }


async def run_owner_work_item_action_relay(
    session_factory: Any,
    *,
    item_key: str,
    action_id: str,
    note: Any = None,
    mode: str = "preview",
    owner_quote: str,
    relay_agent: str,
    relay_session_ref: str | None = None,
    expected_preview_hash: str | None = None,
    requested_by: str | None = None,
    edits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """待办处理转交的事务编排入口（MCP 与云端值班台进程内直调共用）。"""

    if mode not in {"preview", "apply"}:
        raise WorkItemActionError("mode_invalid", "mode must be preview or apply")
    if not str(owner_quote or "").strip() or not str(relay_agent or "").strip():
        raise WorkItemActionError(
            "quote_missing",
            "owner_quote and relay_agent must name the owner's own words and this agent",
        )
    if mode == "apply" and not str(expected_preview_hash or "").strip():
        raise WorkItemActionError(
            "preview_required",
            "run mode=preview first and pass its preview_hash as expected_preview_hash",
        )
    # 转关注时预览、执行都用同一句原话，不能让补充说明或署名替代它。
    if action_id == "as_is" and item_key.startswith(("anomaly:erpnext:", "attention:erpnext:")):
        note = owner_quote
    relay = {
        "agent": str(relay_agent or ""),
        "owner_quote": str(owner_quote or ""),
        "session_ref": str(relay_session_ref or "") or None,
        "requested_by": str(requested_by or "") or None,
    }
    async with session_factory() as session:
        try:
            if mode == "preview":
                result = await preview_work_item_action(
                    session,
                    item_key=str(item_key or ""),
                    action_id=str(action_id or ""),
                    note=note, edits=edits,
                )
                await session.rollback()
            else:
                result = await apply_work_item_action(
                    session,
                    item_key=str(item_key or ""),
                    action_id=str(action_id or ""),
                    note=note, edits=edits,
                    expected_preview_hash=str(expected_preview_hash or ""),
                    actor="owner_via_agent",
                    source="owner_via_agent",
                    relay=relay,
                )
        except WorkItemActionError:
            await session.rollback()
            raise
        except (ValueError, LookupError, RuntimeError) as exc:
            await session.rollback()
            raise WorkItemActionError("rejected", str(exc)) from exc
    return result
