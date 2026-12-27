"""云端值班台的工具面：API 模型进程内直调，本机 CLI 模型经只绑回环的 MCP 取同一批工具。

外部助手查单、查报表走官方 ``/api/v2/mcp``，权限就是登录账号自己的；这里不对公网开口。
``LoopbackDutyMcpServer`` 只绑 ``127.0.0.1`` 随机端口，验回环来源、无代理转发头和单次运行的随机令牌；
通用任务只领件、留建议、请求核实，不转交账务写入。
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Mapping
import contextlib
from functools import wraps
import hmac
import json
import logging
import secrets
import socket
import time
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from backend.config import settings

from .bot_cluster_catalog import (
    READONLY_COMPUTE_TOOL,
    READONLY_ERP_TOOLS,
    TRACE_DOCUMENT_CHAIN_TOOL,
)
from .bot_cluster_team import (
    BotTurnContext,
    _extract_upstream_refs,
    _parse_json_arg,
    build_agno_tools,
)

logger = logging.getLogger(__name__)


_LOOPBACK_CLIENT_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
_FORBIDDEN_PROXY_HEADERS = frozenset({b"x-forwarded-for", b"x-real-ip", b"forwarded"})
_NON_ADMIN_TRACE_DENIED_DOCTYPES = frozenset({
    "User",
    "Role",
    "Has Role",
    "Employee",
    "Salary Slip",
    "Payroll Entry",
    "System Settings",
    "OAuth Token",
    "OAuth Bearer Token",
    "Access Log",
    "Activity Log",
})


def _denied_json(tool: str, message: str) -> str:
    return json.dumps(
        {
            "status": "error",
            "error_code": "permission_denied",
            "tool": tool,
            "message": message,
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# 云端值班台一级受控工具（Agno API 轨进程内直调 & ACP CLI 轨回环专用 MCP 100% 同源）
# ---------------------------------------------------------------------------

def _default_session_factory() -> Any:
    from backend.database import async_session

    return async_session


def _format_correction_dataset_row(spec: Any) -> dict[str, Any]:
    native = spec.change_documents is not None  # 通用更正：改、作废、新建都在站内一处办
    create_fields = (spec.create_fields or spec.allowed_fields) if native or spec.owner_create else frozenset()
    required_create = spec.required_fields | spec.create_required_fields
    return {
        "dataset_key": spec.key,
        "label_zh": spec.label_zh or spec.key,
        "row_key": f"{spec.row_prefix}:<row id>",
        "editable_fields": sorted(spec.allowed_fields),
        "create_fields": sorted(create_fields),
        "fields": [
            {
                "field": name,
                "label_zh": spec.field_labels_zh.get(name, ""),
                "kind": spec.field_kinds.get(name, "text"),
                "required": name in spec.required_fields,
                "for_create": name in create_fields,
                "required_for_create": name in create_fields & required_create,
            }
            for name in sorted(spec.allowed_fields | spec.create_fields)
        ],
        "supports_edit": native or spec.owner_edit is not None,
        "supports_create": bool(create_fields),
        "supports_void": native or spec.owner_void is not None,
        "effect": spec.risk_label,
        "hint": spec.agent_hint,
    }


def correction_dataset_rows(dataset_key: str = "") -> list[dict[str, Any]]:
    """全部或点名那一个更正数据集的定义；点名的没登记就是空清单。"""
    from backend.modules.platform.evidence.public import edit_dataset_specs, resolve_edit_dataset_key

    specs = edit_dataset_specs()
    wanted = str(dataset_key or "").strip()
    keys = [resolve_edit_dataset_key(wanted)] if wanted else sorted(specs)
    return [_format_correction_dataset_row(specs[key]) for key in keys if key in specs]


def _images_unseen(count: int) -> dict[str, str]:
    """型号看不了图时照实说：两把看原件的工具同一句。"""
    return {"note": f"有 {count} 张原图，现在用的型号看不了图片：别猜图上写了什么，要对原图就请老板看。"} if count else {}


def separate_source_images(batch: dict[str, Any]) -> list[dict[str, Any]]:
    """原图与文字分离，两种传输共用消息内的编号和图注。"""
    images: list[dict[str, Any]] = []
    for message in batch["messages"]:
        refs = []
        for position, image in enumerate(message.pop("images")):
            label = f"图{len(images) + 1}：消息 {message['message_id']} 第{position + 1}张 {message['time'] or ''}"
            images.append({"label": label, "mime_type": image["mime_type"], "data": image["data"]})
            refs.append(f"图{len(images)}")
        message["image_refs"] = refs
    return images


def _referenced_documents(patch: Mapping[str, Any]) -> list[str]:
    """通用更正新建里点名要动或要借的现成单据（“单据类型:单号”）：从哪张来源单生成、对冲双方、拆哪个批次。
    ``$序号`` 指同一请求前面某步办出的单，那一步自己核过，不再核。"""
    source, offset, split = (patch.get(key) for key in ("from", "offset", "split_batch"))
    refs = []
    if isinstance(source, Mapping) and not str(source.get("name") or "").startswith("$"):
        refs.append(f"{source.get('doctype') or ''}:{source.get('name') or ''}")
    if isinstance(offset, Mapping):
        refs += [str(offset.get("voucher") or ""), str(offset.get("invoice") or "")]
    if isinstance(split, Mapping):
        refs.append(f"Batch:{split.get('batch') or ''}")
    return refs


def _own_record_keys(event: Mapping[str, Any], task_key: str) -> tuple[set[str], set[str], set[str]]:
    """本件自己的待办（按待办编号、待办单号）和来源消息、邮件（按往来记录的来源键）。

    为什么要单认（#4599）：原件常挂在这两处——办公同步、所有者答复的图挂在待办上，群消息、邮件的原件挂在
    来源那条往来记录（Communication）上。它们不是业务单据，投影里没有往来方和单号，按“挂的单和本件对得上”
    永远认不出：群消息、邮件待审的原件一律被判对不上，所有者待办上的图也一样。编号都取自领办事件快照，不另查。
    """
    from backend.modules.platform.source_ingress.public import mail_store, message_store

    todos = {task_key, str(event.get("todo_key") or "")}
    # 待办单号：通用站按原生待办单号领件（任务号就是单号），原生事件的 source_ref 写“ToDo:单号”。
    source_ref = str(event.get("source_ref") or "")
    todo_names = {task_key, source_ref.partition(":")[2] if source_ref.startswith("ToDo:") else ""}
    sources: set[str] = set()
    for member in (event, *(item for item in event.get("members") or () if isinstance(item, Mapping))):
        todos.update(str(key or "") for key in (*(member.get("owner_todo_keys") or ()), *(member.get("round_todo_keys") or ())))
        kind = str(member.get("event_kind") or "")
        store = message_store if kind.startswith("wechat") else mail_store if kind.startswith("mail") else None
        for number in (member.get("source_id"), *(member.get("batch") or ())):
            if store is not None and str(number or "").strip().isdecimal():
                sources.add(store.source_key(int(str(number).strip())))
    return todos - {""}, todo_names - {""}, sources


async def _file_owner_in_scope(url: str, *, task_key: str, event: Mapping[str, Any], documents: set[tuple[str, str]]) -> bool:
    """站上已有的这份文件现挂在哪张单上：挂在本件自己的待办、来源消息或邮件上，或挂的单和本件对得上，就算本件的文件。
    只凭文件名不认：同名原件（如各炉次的“203.jpg”）挂在别的单上，凭名字放行就是把别家的原件挂过来。"""
    from backend.modules.platform.operations.public import ErpClient

    todos, todo_names, sources = _own_record_keys(event, task_key)
    erp = ErpClient.from_settings()
    try:
        owners = await erp.list("File", fields=["attached_to_doctype", "attached_to_name"],
                                filters=[["file_url", "=", url], ["attached_to_name", "is", "set"]], live=True)
        if any(row.get("attached_to_doctype") == "ToDo" and str(row["attached_to_name"]) in todo_names for row in owners):
            return True
        for doctype, field, own in (("ToDo", "bizhub_todo_key", todos), ("Communication", "bizhub_source_key", sources)):
            names = [str(row["attached_to_name"]) for row in owners if row.get("attached_to_doctype") == doctype]
            if names and own and await erp.list(doctype, fields=["name"], live=True,
                                                filters=[["name", "in", names], [field, "in", sorted(own)]]):
                return True
    finally:
        await erp.close()
    return any((row["attached_to_doctype"], row["attached_to_name"]) in documents for row in owners)


async def _link_correction_to_sources(
    spec: Any, row_key: str, result: Mapping[str, Any], *, patch: Mapping[str, Any], event: Mapping[str, Any],
    evidence_ids: tuple[int, ...], task_key: str, create: bool,
) -> dict[str, Any]:
    """凭本件群消息通用更正写成的单，挂回那条消息（消息口唯一挂单口 ``link_documents``，已挂着的不动）。

    为什么（#4606）：待审续办被校验卡住时，值班台改走统一更正把账写进原生单，再按“已入账”结掉待审。读单写账、
    生产单据补行都会把单挂回来源消息，通用更正却不挂：整条消息只有这一笔时，结掉待审后消息没挂单，被判成“不用记”。
    只挂本件自己的来源消息（同群别的消息只是核对用的，不挂）；作废不算入账，不挂。
    """
    if str(getattr(spec, "key", "") or "") != "erpnext.document":
        return {}  # 专门数据集按各自负责方挂（如生产轮次补阶段按“依据消息号”挂回）
    steps = patch.get("steps") or [{"patch": patch}]
    # 对冲、拆批、改名合并、建档不是“一张单记下这笔”，回的单号也不一定是入账那张，不挂；一次交几张的，每张都挂（#5043）。
    booked = [not step.get("void") and not {"offset", "split_batch", "rename_to", "merge_into"} & set(step.get("patch") or {})
              and (step.get("patch") or {}).get("doctype") not in _MASTERS for step in steps]
    from backend.modules.platform.source_ingress.public import message_store

    _todos, _todo_names, sources = _own_record_keys(event, task_key)
    numbers = [number for number in evidence_ids if message_store.source_key(number) in sources]
    if not numbers:
        return {}
    refs = (result.get("documents") or ()) if "steps" in patch else [str(result.get("row_key") or row_key or "")]  # 作废＋修订过的，结果里是现单
    refs = [ref.removeprefix("erpnext.document:") for ref, wanted in zip(refs, booked) if wanted]
    links = [(doctype, name, numbers) for doctype, _sep, name in (ref.partition(":") for ref in refs) if doctype and name and not name.startswith("$")]
    try:
        if not links:
            return {}
        await message_store.link_documents(links)
    except Exception as exc:  # noqa: BLE001 - 单已写成，挂不上照实报给值班台
        logger.warning("correction source link failed: %s", exc)
        return {"linked": False, "message_ids": numbers,
                "message": f"单已写成，挂回来源消息没成功：{exc}；不要重写这张单，按程序故障交开发。"}
    return {"linked": True, "document": "、".join(f"{doctype}:{name}" for doctype, name, _numbers in links), "message_ids": numbers}


class _RelayRefused(Exception):
    """值班台三个转办入口的拒绝：带分类码和一句说清原因的话。

    为什么分开说（#4555）：原来参数写错、租约失效、依据不成立、目标单和本件对不上，全回同一句
    “本次领件或答复无法核实”，值班台分不出是自己能改的、该问所有者的还是程序坏了，同一句话交了四次开发
    （#4441、#4513、#4555 两轮），开发也查不出当时卡在哪一步。程序或 ERPNext 真出错的不走这里，照旧报
    ``duty_board_unavailable``。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _refused_json(tool: str, exc: _RelayRefused) -> str:
    return json.dumps(
        {"status": "error", "error_code": exc.code, "tool": tool, "message": exc.message},
        ensure_ascii=False,
    )


def _relay_json_arg(raw: str, field_name: str) -> dict[str, Any]:
    try:
        return _parse_json_arg(raw, expected_type=dict, field_name=field_name)
    except ValueError as exc:  # json.JSONDecodeError 也是 ValueError
        raise _RelayRefused("invalid_arguments", f"{field_name} 要写成 JSON 对象：{exc}") from exc


async def _claimed_basis(session: Any, task_id: str, claim_token: str, answer_id: str, **kwargs: Any) -> Any:
    """经值班任务板共用入口核验租约和依据；租约失效和依据不成立分开报，原因照任务板的原话。"""
    from backend.modules.platform.message_operations.public import claimed_owner_reply

    try:
        return await claimed_owner_reply(session, task_id, claim_token, answer_id, **kwargs)
    except ValueError as exc:
        raise _RelayRefused("claim_invalid", str(exc) or "这件任务不在你手上了，请重新领") from exc
    except PermissionError as exc:
        raise _RelayRefused("answer_basis_invalid", str(exc) or "本人答复或来源证据核不上") from exc


# 续办报这几种错，是程序写不进去或自己矛盾；填错参数、依据不成立、待审不在了的不算。
_PROGRAM_GAPS = frozenset(f"answered_review_{code}" for code in (
    "owner_rejected", "json_pointer_missing", "owner_payload_missing", "contract_required", "business_action_rejected", "source_rejected"))
_MASTERS = frozenset({"Supplier", "Customer", "Item", "material_items"})
_SYSTEM_DOCTYPE_DENIED = "账号、权限、设置这类系统单据不在值班更正范围，要改先问所有者。"
_BAD_ROW_KEY = "row_key 写法不对：通用更正填“单据类型:单号”，专门数据集按 agent_list_correction_datasets 给的行号格式填。"
_TARGET_OUT_OF_SCOPE = "目标单据没有关联这件待办、原始消息或本批读单选定的正式单据，请先核对原单。"


def _row_documents(spec: Any, row_key: str) -> list[tuple[str, str]]:
    """专门数据集的一个行号指的是哪张单；一个入口管几类单的，几类都列上，单号是哪类查了才知道。"""
    kinds = getattr(spec.resolve_refs, "doctypes", None) or (getattr(getattr(spec.rows, "native", spec.rows), "doctype", ""),)
    key = row_key.removeprefix(f"{spec.row_prefix}:")
    return [(kind, key.partition("/")[0] if getattr(spec.rows, "parent_field", "") else key.removeprefix(f"{kind}:")) for kind in kinds]


async def _require_new_masters(session: Any, patch: Mapping[str, Any], owner_said: bool, dataset_key: str) -> None:
    """新建客户、货品要老板说过；供应商原件上有全称就能建（所有者 09-01）。供应商、客户先认已有的，和网页“建档并记”同一套认法。

    只是写法相近的，老板说了是另一家就放行，不然问完还是建不成；同名、同税号的谁说都不建第二家（#5043）。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.modules.platform.agent_runtime.public import compiler_policy

    unnumbered = get_runtime_registry().resolve_capability("master-data.identity", "is_native_id")
    steps = patch["steps"] if isinstance(patch.get("steps"), list) else [{"patch": patch}]
    for change in (step.get("patch") for step in steps if isinstance(step, Mapping) and not step.get("row_key")):
        kind = str(change.get("doctype") or dataset_key) if isinstance(change, Mapping) else ""
        if kind in _MASTERS - {"Supplier"} and not owner_said:
            raise _RelayRefused("answer_basis_invalid", "建新客户、新货品要老板说了是新的才行：先查是不是已有那家的别的写法，不是就 ask。")
        if kind not in {"Supplier", "Customer"} or not isinstance(said := change.get("fields"), dict):
            continue
        role = kind.lower()
        name = str(said.get(f"{role}_name") or "").strip()
        found = await compiler_policy().context_data.resolve_master_data(
            session, "party", name, role=role, context={"identity_values": [said["tax_id"]] if said.get("tax_id") else []})
        if found.status == "new" or owner_said and found.method in {"containment", "fuzzy"}:
            continue
        if (found.status, found.label) == ("role_missing", name):  # 只做过客户（供应商）的补另一边：沿用它的往来方编号，不然同一家裂成两条
            said.update({} if unnumbered(found.entity_id) else {"bizhub_party_id": found.entity_id})
            continue
        there = "、".join([found.label] if found.label else [item["canonicalLabel"] for item in found.candidates[:3]])
        raise _RelayRefused("invalid_arguments", f"账上已有“{there}”，就用这个名字，不建第二家；真是另一家就 ask。" if there else
                            f"{role}_name 没写，或账上有几家相近的分不清：写全称再试，还不行就 ask。")


async def _require_correction_target_in_scope(
    *, event: Mapping[str, Any], spec: Any, row_key: str, documents: set[tuple[str, str]],
    patch: Mapping[str, Any], task_key: str, create: bool = False, owner_answer: bool = False, for_review: bool = False,
) -> None:
    """只按正式类型和单号核对。凭证属于同群，不等于该群的每张单都能改。

    ``for_review``：顶替本件卡住的那张待审另开的，前面已核过是这件的，新单本身就算有关联。为什么：厂内调拨、入库
    没有往来方也没有上游单，续办叫它另开、这里又拒，账一直记不上（#5043）。单上写了往来方、上游单的照旧逐张核。
    新建供应商、客户、货品不核关联：它们身上没有别的单可关联，以前一律被拒，手册写着能建却建不成；归 ``_require_new_masters`` 管。"""
    from backend.modules.platform.agent_runtime.public import LINKED_DOCS_METHOD
    from backend.modules.platform.evidence.public import edit_field_validators
    from backend.modules.platform.operations.public import ErpClient

    validators = edit_field_validators()
    targets, parties, files = set(), set(), []
    own_kinds: dict[tuple[str, str], tuple[str, ...]] = {}
    unstated: set[str] = set()

    # 办公文件待办没有来源消息，只凭本人答复改账。对账单锁在它的往来方；领料、盘点、车间记录这类厂内件
    # 本来就没有往来方，逐张核目标单属本公司（原来一律要唯一往来方，厂内件答复几次都改不了）。
    office = str(event.get("todo_key") or task_key).startswith(("office-sync:reconcile:", "office-sync:voucher-review:"))
    if office and not owner_answer:
        raise _RelayRefused("target_out_of_scope", _TARGET_OUT_OF_SCOPE)
    office = office and all(kind in {"Customer", "Supplier"} for kind, _ in documents)  # 挂着正式单据的照普通待办核
    in_house = office and not documents

    def party_links(row):
        return {(dt, row[col]) for dt, col in (
            ("Customer", "customer"), ("Supplier", "supplier"), (row.get("party_type"), "party")
        ) if dt and row.get(col)}

    def new_links(fields, tables, kind):
        # 日记账的核销原单用 reference_type，收付款用 reference_doctype。每行都要核。
        bound = False
        for row in (fields, *(r for rows in tables.values() for r in rows if isinstance(r, Mapping))):
            if office and row.get("company") and row["company"] != settings.erpnext_company:
                raise _RelayRefused("target_out_of_scope", _TARGET_OUT_OF_SCOPE)
            refs = _extract_upstream_refs(kind, row)[0]
            if office and row.get("reference_type") and row.get("reference_name"):
                refs.append((row["reference_type"], row["reference_name"]))
            linked = party_links(row) if office or row is fields else set()
            targets.update(refs)
            parties.update(linked)
            bound |= bool(linked or refs)
        return bound

    if spec.key == "erpnext.document":
        steps = patch["steps"] if create and "steps" in patch else [{"row_key": "" if create else row_key, "patch": patch}]
        shapes = {"fields": Mapping, "tables": Mapping, "rows": list, "files": list}
        for step in steps if isinstance(steps, list) else [None]:
            change = (step.get("patch") or {}) if isinstance(step, Mapping) else None
            if not isinstance(change, Mapping) or any(not isinstance(change[key], shapes[key]) for key in shapes.keys() & change.keys()):
                raise _RelayRefused("invalid_arguments", "steps 写成 [{row_key, patch}]，fields、tables 写成 {}，rows、files 写成 []。")
            kind = str(change.get("doctype") or "").strip()
            if kind in _NON_ADMIN_TRACE_DENIED_DOCTYPES:
                raise _RelayRefused("target_out_of_scope", _SYSTEM_DOCTYPE_DENIED)
            refs = _referenced_documents(change)
            if key := step.get("row_key"):
                refs.append(key)
            if office or (not key and kind):
                bound = new_links(change.get("fields") or {}, change.get("tables") or {}, kind)
                if in_house and not key and kind and not change.get("from") and not (change.get("fields") or {}).get("company"):
                    unstated.add(kind)
                if not in_house and not key and kind and kind not in _MASTERS and not bound and not for_review and not change.get("from") and not (event.get("scope") == spec.key and event.get("reference_type") == kind):
                    raise _RelayRefused("target_out_of_scope", _TARGET_OUT_OF_SCOPE)
            for ref in refs:
                dt, _, name = str(ref).strip().removeprefix("erpnext.document:").partition(":")
                if not dt.strip() or not name.strip():
                    raise _RelayRefused("invalid_arguments", _BAD_ROW_KEY)
                targets.add((dt.strip(), name.strip()))
                if ref == key and (into := change.get("merge_into")):
                    targets.add((dt.strip(), str(into).strip()))
            files.extend(change.get("files") or [])
    else:
        reader = spec.rows
        parent = getattr(reader, "parent_field", "")
        kind = getattr(getattr(reader, "native", reader), "doctype", "")
        types = getattr(spec.resolve_refs, "doctypes", (kind,))
        key = row_key.removeprefix(f"{spec.row_prefix}:")
        if create and parent:
            key = str(patch.get(parent) or "").strip()
        tables = {field: validators[field](patch[field]) for field in spec.row_field_kinds.keys() & patch.keys()
                  if field in validators}
        if office or (create and not parent):
            bound = new_links(patch, tables if office else {}, kind)
            if not in_house and create and not parent and not bound and not for_review and event.get("scope") != spec.key:
                raise _RelayRefused("target_out_of_scope", _TARGET_OUT_OF_SCOPE)
        if not create or parent:
            if not (spec.key == event.get("scope") and key and key == str(event.get("object_id") or "")):
                refs = set(_row_documents(spec, key))
                if office or not refs.intersection(documents):
                    name = key.partition("/")[0] if parent else next((key.removeprefix(f"{dt}:") for dt in types if key.startswith(f"{dt}:")), key)
                    target = (types[0], name)
                    targets.add(target)
                    own_kinds[target] = types  # 库存凭证和盘点单共用一个入口，单号是哪类查了才知道
        if not office:
            for rows in tables.values():
                for row in rows:
                    if isinstance(row, Mapping):
                        targets.update(_extract_upstream_refs(kind, row)[0])

    if any(kind in _NON_ADMIN_TRACE_DENIED_DOCTYPES for kind, _ in targets):
        raise _RelayRefused("target_out_of_scope", _SYSTEM_DOCTYPE_DENIED)
    # 从已有单据生成、对冲、拆批、合并和多步里的每张旧单，分别核正式链接，不通过同名往来方传递授权。
    if office and (not settings.erpnext_company or (documents and (not parties <= documents or targets & documents))):
        raise _RelayRefused("target_out_of_scope", _TARGET_OUT_OF_SCOPE)
    # 这件自己刚写成的单也算在范围里，只认这几张，不沿它们往外找。为什么：票没有采购可挂，值班台补了采购再把票挂上去，
    # 被当成不相干的单拒掉（12-27，#5043）。
    missing = (targets | parties) - documents - event["written"]
    if missing or unstated:
        erp = ErpClient.from_settings()
        try:
            # 办公对账只凭本件已核验的本人答复逐张查原单，不沿客户的关联图扩散。
            if office:
                for target in tuple(missing):
                    for kind in own_kinds.get(target, target[:1]):
                        if not kind or not await erp.list(kind, fields=["name"], filters=[["name", "=", target[1]]], live=True):
                            continue
                        doc = await erp.get(kind, target[1], live=True)
                        if in_house:  # 批次、货品这类主档没有公司栏，查得到即可
                            ok = doc.get("company", settings.erpnext_company) == settings.erpnext_company and doc.get("docstatus") != 2
                        else:
                            ok = (doc.get("company") == settings.erpnext_company and doc.get("docstatus") == 1
                                  and party_links(doc) == documents)
                        if ok:
                            missing.discard(target)
                        break
                for kind in unstated:
                    meta, *_children = await erp.doctype_meta_bundle(kind)
                    if any(field.get("fieldname") == "company" for field in meta.get("fields") or ()):
                        raise _RelayRefused("invalid_arguments", "办公文件待办里新建单据，要在 fields 写明 company（本公司）。")
            for kind, name in (queue := list(documents)):
                if kind in {"Customer", "Supplier"}:
                    continue  # 往来方本身不能授权改它的全部历史单。
                original = await erp.get(kind, name, live=True)
                if original.get("docstatus") == 2:  # 本件里先改过这张：收付款、税票已跟到修订后那张上，照那张接着核（#5043）
                    queue += [(kind, row["name"]) for row in await erp.list(
                        kind, fields=["name"], filters=[["amended_from", "=", name]], live=True)]
                missing.difference_update(_extract_upstream_refs(kind, original)[0])
                missing.difference_update({("Customer", original.get("customer")), ("Supplier", original.get("supplier")),
                                           (original.get("party_type"), original.get("party"))} & parties)
                if missing:
                    linked = await erp.read_method(LINKED_DOCS_METHOD, doctype=kind, docname=name)
                    missing.difference_update((dt, row["name"]) for dt, info in linked.items()
                                              for row in info.get("docs") or () if row.get("docstatus") != 2)
                if not missing:
                    break
        finally:
            await erp.close()
        if missing:
            raise _RelayRefused("target_out_of_scope", _TARGET_OUT_OF_SCOPE)
    for item in files:
        if not item.get("_delete") and not await _file_owner_in_scope(
            item.get("file_url"), task_key=task_key, event=event, documents=documents | targets,
        ):
            raise _RelayRefused("target_out_of_scope", "要挂的文件和本件对不上，请先核实原件归属。")


def _build_duty_desk_handlers(
    *,
    native_images: bool = False,
    session_factory: Any | None = None,
    duty_board_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    fact_query_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Callable[..., Awaitable[Any]]]:
    """构造云端值班台唯一受控一级工具集（仅只读深查＋既有 Owner 入口，严禁 shell/改代码/裸写库）。"""
    sf = session_factory or _default_session_factory()
    program_stuck: set[tuple[str, int]] = set()  # （领件凭据，待审号）：续办卡在程序自己的矛盾或缺口上，这一张可以另开新单记

    async def duty_board(
        action: str,
        preview: bool = False,
        task_id: str = "",
        claim_token: str = "",
        note: str = "",
        release: bool = False,
        question: str = "",
        suggestions_json: str = "[]",
        outcome: str = "",
        summary: str = "",
        readback_json: str = "",
        related_reply_id: str = "",
        dev_level: str = "",
        owner_notice: str = "",
        same_as: str = "",
        hint: str = "",
        review_id: int | None = None,
        source_message_ids_json: str = "[]",
        party: str = "",
        after: str = "",
    ) -> str:
        """值班任务板：领一件待办（next）、记进度/释放（note；对账表核清是哪一家时带 party='Customer:账上的客户名' 登记叫法并挂上；要等另一件先办完的，release=true 时带 after='那件的 task_id'）、问所有者（ask）、让员工带提示重做（rerun）或结单/交开发（finish）。"""
        fn = duty_board_fn
        if fn is None:
            from backend.modules.platform.message_operations.public import call_duty_board

            fn = call_duty_board
        clean_action = str(action or "").strip()
        if clean_action not in {"next", "note", "ask", "finish", "rerun"}:
            return json.dumps(
                {"status": "error", "error_code": "duty_board_action_invalid", "message": "仅允许 next/note/ask/finish/rerun"},
                ensure_ascii=False,
            )
        kwargs: dict[str, Any] = {}
        if clean_action == "next":
            kwargs["preview"] = bool(preview)
        else:
            kwargs["task_id"] = str(task_id or "").strip()
            kwargs["claim_token"] = str(claim_token or "").strip()
        if clean_action == "note":
            kwargs["note"] = str(note or "")
            kwargs["release"] = bool(release)
            if str(party or "").strip():
                kwargs["party"] = str(party).strip()
            if str(after or "").strip():
                kwargs["after"] = str(after).strip()
        elif clean_action == "ask":
            kwargs["question"] = str(question or "")
            try:
                kwargs["suggestions"] = _parse_json_arg(suggestions_json, expected_type=list, field_name="suggestions_json")
            except (ValueError, json.JSONDecodeError) as exc:
                return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
        elif clean_action == "finish":
            kwargs["outcome"] = str(outcome or "").strip()
            kwargs["summary"] = str(summary or "")
            if str(readback_json or "").strip():
                try:
                    kwargs["readback"] = json.loads(readback_json)
                except json.JSONDecodeError as exc:
                    return json.dumps({"status": "error", "message": f"readback_json 非法: {exc}"}, ensure_ascii=False)
            if str(dev_level or "").strip():
                kwargs["dev_level"] = str(dev_level).strip()
            if str(related_reply_id or "").strip():
                kwargs["related_reply_id"] = str(related_reply_id).strip()
            if str(owner_notice or "").strip():
                kwargs["owner_notice"] = str(owner_notice).strip()
            if str(same_as or "").strip():
                kwargs["same_as"] = str(same_as).strip()
        elif clean_action == "rerun":
            kwargs["hint"] = str(hint or "")
            if review_id is not None:
                kwargs["review_id"] = int(review_id)
            if str(source_message_ids_json or "").strip() not in {"", "[]"}:
                try:
                    kwargs["source_message_ids"] = _parse_json_arg(
                        source_message_ids_json, expected_type=list, field_name="source_message_ids_json"
                    )
                except (ValueError, json.JSONDecodeError) as exc:
                    return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
        try:
            async with sf() as session:
                result = await fn(session, action=clean_action, **kwargs)
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"status": "error", "error_code": "duty_board_failed", "message": str(exc)}, ensure_ascii=False)

    async def platform_query_fact(fact_id: str, params_json: str = "{}") -> str:
        """只读：查询平台已登记的业务事实（如 current_anomalies_and_attention 或案情投影）。"""
        fn = fact_query_fn
        if fn is None:
            from .business_fact_query_service import run_fact_query

            fn = run_fact_query
        try:
            params = _parse_json_arg(params_json, expected_type=dict, field_name="params_json")
            async with sf() as session:
                result = await fn(session, fact_id=str(fact_id or "").strip(), params=params)
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"status": "error", "error_code": "fact_query_failed", "message": str(exc)}, ensure_ascii=False)

    async def agent_view_source_images(message_id: int, before: int = 8, after: int = 8) -> Any:
        """只读：读取指定来源消息及其前后相邻消息的原图元数据与受控图像证据。"""
        from backend.modules.platform.agent_runtime.public import read_source_image_batch

        try:
            async with sf() as session:
                batch = await read_source_image_batch(
                    session,
                    message_id=int(message_id),
                    before=max(0, min(int(before), 20)),
                    after=max(0, min(int(after), 20)),
                )
                await session.rollback()
            if native_images:
                from mcp.types import CallToolResult, ImageContent, TextContent

                images = separate_source_images(batch)
                summary = json.dumps({"status": "ok", "read_only": True, **batch}, ensure_ascii=False, default=str)
                content = [TextContent(type="text", text=summary)]
                for image in images:
                    content.append(TextContent(type="text", text=image["label"]))
                    content.append(ImageContent(type="image", mimeType=image["mime_type"], data=image["data"]))
                return CallToolResult(content=content)
            unseen = len(separate_source_images(batch))
            return json.dumps({"status": "ok", "read_only": True, **batch, **_images_unseen(unseen)}, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"status": "error", "error_code": "source_images_read_failed", "message": str(exc)}, ensure_ascii=False)

    async def original_source_read(
        source_kind: str = "todo_attachment", source_id: str = "", file_index: int = 0,
        page: int | None = None, page_start: int | None = None, page_end: int | None = None,
        sheet: str = "", start_row: int | None = None, row_start: int | None = None, row_end: int | None = None,
    ) -> Any:
        """只读：按页/按表行窗口精读待办挂载的私有原件（todo_attachment 支持 .xls/.xlsx/.doc/.docx/.pdf/.ofd/图片；扫描页附页面图）；source_id 写“单据类型:编号”（如 Batch:<完整批号>）就看那张单、那块货名下的附件和照片，file_index 从最新一份 0 数起。"""
        from backend.modules.platform.agent_runtime.public import read_original_source

        images: list[dict[str, Any]] = []

        async def collect_image(item: dict[str, Any]) -> None:
            # 共用交图函数 emit_original_image 的约定是“调用输出口”，交出 data_url 和 mime_type。
            images.append(item)

        raw_p = {"source_kind": source_kind, "source_id": source_id, "file_index": file_index, "page": page,
                 "page_start": page_start, "page_end": page_end, "sheet": sheet or None,
                 "start_row": start_row, "row_start": row_start, "row_end": row_end}
        call_params = {k: v for k, v in raw_p.items() if v is not None}
        try:
            async with sf() as session:
                payload = await read_original_source(
                    session, params=call_params,
                    tool_results=[{"todo_name": source_id, "bizhub_todo_key": source_id}], native_output_sink=collect_image,
                )
                await session.rollback()
            if native_images and images:
                from mcp.types import CallToolResult, ImageContent, TextContent
                content: list[Any] = [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, default=str))]
                for img in images:
                    content.append(ImageContent(
                        type="image", mimeType=img["mime_type"], data=img["data_url"].partition(";base64,")[2],
                    ))
                return CallToolResult(content=content)
            return json.dumps({**payload, **_images_unseen(len(images))}, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"status": "error", "error_code": "original_source_read_failed", "message": str(exc)}, ensure_ascii=False)

    async def agent_list_correction_datasets(dataset_key: str = "") -> str:
        """只读：列出已登记的受控更正数据集及其可改/可新建字段。"""
        wanted = str(dataset_key or "").strip()
        rows = correction_dataset_rows(wanted)
        if wanted and not rows:
            return json.dumps({"status": "error", "error_code": "dataset_not_found", "dataset_key": wanted}, ensure_ascii=False)
        return json.dumps({"status": "ok", "count": len(rows), "datasets": rows}, ensure_ascii=False, default=str)

    def _event_allowed_review_keys(event: Mapping[str, Any]) -> set[str]:
        keys = {str(event.get("event_key") or "").strip()}
        for member in event.get("members") or ():
            if isinstance(member, Mapping):
                keys.add(str(member.get("event_key") or "").strip())
        keys.discard("")
        return keys

    def _event_allowed_wechat_source_ids(event: Mapping[str, Any]) -> set[str]:
        ids = {str(event.get("source_id") or "").strip()}
        for item in event.get("batch") or ():
            ids.add(str(item or "").strip())
        for member in event.get("members") or ():
            if isinstance(member, Mapping):
                ids.add(str(member.get("source_id") or "").strip())
        incident = str(event.get("incident_key") or "")
        if "wechat:" in incident:
            _, _, tail = incident.rpartition("wechat:")
            if tail.strip().isdigit():
                ids.add(tail.strip())
        ids.discard("")
        return ids

    async def agent_continue_answered_review(
        task_id: str,
        claim_token: str,
        event_key: str,
        review_id: int,
        source_message_id: int = 0,
        answer_id: str = "",
        resolution_json: str = "{}",
        mode: str = "preview",
        answer_text: str = "",
        allow_business_write: bool = False,
    ) -> str:
        """按当前租约内本人实际答复（owner-words:<id>）或值班台重读核实的本任务/同群原消息证据（source-evidence:<id>[,<id>...]）续办待审单。"""
        from backend.modules.platform.agent_runtime.public import (
            AnsweredReviewExecutionError,
            create_new_resolution,
            run_answered_wechat_review_transaction, run_owner_work_item_action_relay,
        )
        from backend.modules.platform.message_operations.public import card_answers, may_open_separately, require_recorded
        from backend.modules.platform.source_ingress.public import refresh_wechat_presentations_for_sources_safely
        from .mcp_capabilities import answered_review_inventory

        _ = allow_business_write
        clean_mode = str(mode or "preview").strip()
        clean_event_key = str(event_key or "").strip()
        try:
            if clean_mode not in {"preview", "apply", "readback"}:
                raise _RelayRefused("invalid_arguments", "mode 只能是 preview、apply 或 readback。")
            try:
                clean_review_id = int(review_id)
                clean_source_message_id = int(source_message_id or 0)
            except (TypeError, ValueError) as exc:
                raise _RelayRefused("invalid_arguments", "review_id 和 source_message_id 要填数字。") from exc
            resolution = _relay_json_arg(resolution_json, "resolution_json")
            async with sf() as session:
                event, reply, canonical_answer_id = await _claimed_basis(
                    session, task_id, claim_token, answer_id, answer_text=answer_text, allow_source_evidence=True,
                )
            if str(event.get("todo_key")).startswith("expense-claim:entry:"):  # 员工报销：老板的话和他点“批准”“不同意”走同一处
                if not canonical_answer_id.startswith("owner-words:"):
                    raise _RelayRefused("answer_basis_invalid", "报销只有老板能批：他没说批不批就 ask。")
                claim = {"item_key": f"review:erpnext:{event['todo_key']}", "edits": resolution.get("field_updates"), "owner_quote": reply,
                         "action_id": "ignore_source" if resolution.get("disposition") == "ignore_source" else "edit", "relay_agent": "cloud-duty-desk", "requested_by": "owner"}
                result = await run_owner_work_item_action_relay(sf, **claim)
                if clean_mode == "apply":
                    result = await run_owner_work_item_action_relay(sf, **claim, mode="apply", expected_preview_hash=result["preview_hash"])
                return json.dumps(result, ensure_ascii=False, default=str)
            if clean_event_key not in _event_allowed_review_keys(event) or clean_event_key != f"wechat-review:{clean_review_id}":
                raise _RelayRefused(
                    "target_out_of_scope",
                    "event_key 和 review_id 要填本件领到的那张待审（event.members 里的 wechat-review:<待审号>），别的待审不在本件里。",
                )
            if clean_source_message_id > 0:
                allowed_sources = _event_allowed_wechat_source_ids(event)
                if allowed_sources and str(clean_source_message_id) not in allowed_sources:
                    raise _RelayRefused("target_out_of_scope", "source_message_id 不是本件的来源消息（event.batch 和各待审的 source_id）。")
            by_owner = canonical_answer_id.startswith("owner-words:")
            updates = resolution.get("field_updates") or {}
            if (answers := await card_answers(clean_review_id, by_owner)) is not None and resolution:  # 问的是“是不是同一笔、是哪张的”：只认这一问自带的几句
                if list(resolution) != ["answer"] or resolution["answer"] not in answers:
                    raise _RelayRefused("invalid_arguments", f"这一问只能照抄一句，写成 {{\"answer\": \"那一句\"}}：{'；'.join(answers) or '没有你能替老板答的'}。都不对就 rerun 或 ask。")
                resolution = answers[resolution["answer"]]
            elif resolution.get("disposition") == "ignore_source" and not by_owner:
                recorded = resolution.pop("recorded_in", None)
                await require_recorded(event, clean_review_id, recorded)
                reply = f"{reply}（已记在 {'、'.join(recorded) if isinstance(recorded, list) else recorded}）"
            elif resolution.get("create_new") or any(str(path).endswith("/new_item") for path in updates):
                # 照老板自己点“建档并记这张单”拼答复。为什么：以前它办不了，只会叫老板去找按钮，来回两趟（#4795，12-26）。
                async with sf() as session:
                    resolution = await create_new_resolution(session, clean_review_id, updates)
                if not by_owner and any(str(path).endswith("/new_item") for path in resolution["field_updates"]):  # 新客户由建档那一步自己拦
                    raise _RelayRefused("review_still_open", "建档要老板说了是新的才行。ask 一句：是新货品吗，建档并记这张单？还缺别的一起问。")
                if clean_mode == "preview" and resolution.get("master_data"):  # 那家还没建，单子没法先试算；老板自己点也是直接办
                    return json.dumps({"status": "preview", "resolution": resolution, "message": "核对没错就直接 mode='apply'：先建档再记这张；单没记上会写明还缺什么。"}, ensure_ascii=False)
            elif {"/billed", "/payable"} & set(updates):
                raise _RelayRefused("invalid_arguments", "先来的票、票挂到哪，卡上还没问到，别先答：把别的补好交上去，问到了再照抄一句。")
        except _RelayRefused as exc:
            return _refused_json("agent_continue_answered_review", exc)
        except PermissionError as exc:
            return _refused_json("agent_continue_answered_review", _RelayRefused("review_still_open", str(exc)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_continue_answered_review verify failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "duty_board_unavailable", "message": str(exc)},
                ensure_ascii=False,
            )

        try:
            result = await run_answered_wechat_review_transaction(
                sf,
                event_key=clean_event_key,
                review_id=clean_review_id,
                source_message_id=clean_source_message_id,
                answer_id=canonical_answer_id,
                answer_text=reply,
                resolution=resolution or None,
                mode=clean_mode,
                inventory_provider=answered_review_inventory(),
                refresh_presentations=refresh_wechat_presentations_for_sources_safely,
            )
            stuck = result.get("status") in {"blocked", "still_blocked", "partial_resolution_recorded"}
        except AnsweredReviewExecutionError as exc:
            result = {"status": "error", "error_code": exc.code, "message": exc.message}
            stuck = exc.code in _PROGRAM_GAPS
        except Exception as exc:  # noqa: BLE001 - 没登记过的错也照实带回去
            logger.warning("agent_continue_answered_review failed: %s", exc, exc_info=True)
            result = {"status": "error", "error_code": "answered_review_failed", "message": str(exc)}
            # 试算时程序自己崩了，也是程序卡住：不算的话，补得再对也只能交开发，货一直记不上（#5043）。
            # 账本断线、超时等一会儿就好，不算；真执行到一半崩的，单可能已经写了，也不算。
            stuck = clean_mode == "preview" and isinstance(exc, (ArithmeticError, AttributeError, LookupError, TypeError, ValueError))
        try:
            # 能不能另开由这里在回话里带出来，更正入口只认它。没卡住的、等老板定的都不带。
            if stuck and await may_open_separately(clean_review_id):
                program_stuck.add((str(claim_token).strip(), clean_review_id))
                result = {**result, "may_open_separately": "补的都对、还是这样，就是程序自己卡住：用 agent_relay_owner_correction 的 create=true "
                          f"把这笔记上，review_id 填 {clean_review_id}，记成会自动挂回原消息、关掉这张待审。补得不对的先改对再交。"}
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_continue_answered_review failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "answered_review_failed", "message": str(exc)},
                ensure_ascii=False,
            )

    async def close_replaced_review(review_id: int, answer_id: str, reason: str) -> dict[str, Any]:
        """新单记上了，把它顶掉的那张待审当场关掉；关不掉照实说，不算办完。"""
        from backend.modules.platform.agent_runtime.public import run_answered_wechat_review_transaction
        from backend.modules.platform.source_ingress.public import refresh_wechat_presentations_for_sources_safely
        from .mcp_capabilities import answered_review_inventory

        try:
            closed = await run_answered_wechat_review_transaction(
                sf, event_key=f"wechat-review:{review_id}", review_id=review_id, source_message_id=0, answer_id=answer_id, answer_text=reason,
                resolution={"disposition": "ignore_source"}, mode="apply", inventory_provider=answered_review_inventory(),
                refresh_presentations=refresh_wechat_presentations_for_sources_safely)
            if closed.get("status") == "applied":
                return {"review_closed": review_id}
            why = str(closed.get("status"))
        except Exception as exc:  # noqa: BLE001 - 单已写成，关不掉照实报
            logger.warning("replaced review not closed: %s", exc)
            why = str(exc)
        return {"review_closed": None, "message": f"单已记上，但待审 {review_id} 没关掉（{why}），这件不算办完：别再开第二张，note 写明后 ask 或交开发。"}

    async def agent_relay_owner_correction(
        answer_id: str,
        task_id: str,
        claim_token: str,
        dataset_key: str,
        row_key: str = "",
        patch_json: str = "{}",
        expected_original_json: str = "{}",
        mode: str = "preview",
        expected_preview_hash: str = "",
        allow_business_write: bool = False,
        void: bool = False,
        create: bool = False,
        use_current_names: bool = False,
        answer_text: str = "",
        review_id: int = 0,
    ) -> str:
        """按已领任务的本人答复或来源证据更正、补记。source-evidence:消息号用 answer_text 写核对结论。执行须传预览指纹和 allow_business_write=true。
        answer_text 和单据备注（remarks）老板都看得到：各写一两句大白话，说来了多少、好的坏的各多少、还差什么；推理、消息号、图号用 duty_board 的 note 记在待办下。
        待审还开着不能另开新单；只有续办的回话带了 may_open_separately 才行，review_id 填那张，记成自动挂回原消息、关掉那张待审。"""
        from backend.modules.platform.evidence.public import (
            BusinessEditError,
            edit_dataset_specs,
            run_owner_correction_relay, VerifiedMessageIds, resolve_edit_dataset_key,
        )
        from backend.modules.platform.message_operations.public import open_wechat_reviews

        clean_mode = str(mode or "preview").strip()
        clean_dataset_key = str(dataset_key or "").strip()
        clean_row_key = str(row_key or "").strip()
        if clean_mode == "apply" and not allow_business_write:
            return _denied_json("agent_relay_owner_correction", "执行 apply 写入必须显式传 allow_business_write=true。")
        try:
            if clean_mode not in {"preview", "apply"}:
                raise _RelayRefused("invalid_arguments", "mode 只能是 preview 或 apply。")
            if create and void:
                raise _RelayRefused("invalid_arguments", "create 和 void 一次只能选一个。")
            if not create and not clean_row_key:
                raise _RelayRefused("invalid_arguments", "改、作废要填 row_key；新建才留空并传 create=true。")
            patch = _relay_json_arg(patch_json, "patch_json")
            expected_original = _relay_json_arg(expected_original_json, "expected_original_json")
            clean_dataset_key = resolve_edit_dataset_key(clean_dataset_key)
            spec = edit_dataset_specs().get(clean_dataset_key)
            async with sf() as session:
                event, reply, canonical_answer_id, documents = await _claimed_basis(
                    session, task_id, claim_token, answer_id, answer_text=answer_text,
                    allow_source_evidence=True, for_correction=True,
                )
                evidence_ids = None
                if canonical_answer_id.startswith("source-evidence:"):
                    evidence_ids = VerifiedMessageIds(int(mid) for mid in canonical_answer_id.partition(":")[2].split(",") if mid.isdigit())
                    if not reply:
                        raise _RelayRefused("invalid_arguments", "凭来源证据办要在 answer_text 写一句来源核对结论。")
                opening = str(patch.get("doctype") or clean_dataset_key)
                if create:
                    await _require_new_masters(session, patch, evidence_ids is None, clean_dataset_key)
                waiting = await open_wechat_reviews(event, opening) if create and opening not in _MASTERS else {}
                replaced = int(review_id or 0) or next((number for number in waiting if (str(claim_token).strip(), number) in program_stuck), 0)
                if waiting and (replaced not in waiting or (str(claim_token).strip(), replaced) not in program_stuck):
                    # 为什么挡：单另开了、待审还停着，老板再点一次就记两遍（#4823）。
                    raise _RelayRefused("review_still_open", (
                        "这份原件还在待审，不能另开新单。读对了用 agent_continue_answered_review 续办这一张；"
                        "读错了或老板补了话，用 duty_board(action='rerun') 带提示重读；定不了就 ask。"))
                if spec is not None:
                    await _require_correction_target_in_scope(
                        event=event, spec=spec, row_key=clean_row_key, documents=documents, create=create,
                        patch=patch, task_key=str(task_id or "").strip(), for_review=bool(waiting),
                        owner_answer=canonical_answer_id.startswith("owner-words:") and bool(reply.strip()),
                    )
        except BusinessEditError as exc:
            return _refused_json("agent_relay_owner_correction", _RelayRefused("invalid_arguments", str(exc)))
        except _RelayRefused as exc:
            return _refused_json("agent_relay_owner_correction", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_relay_owner_correction verify failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "duty_board_unavailable", "message": str(exc)},
                ensure_ascii=False,
            )

        try:
            result = await run_owner_correction_relay(
                sf,
                dataset_key=clean_dataset_key,
                row_key=clean_row_key,
                patch=patch or None,
                expected_original=expected_original or None,
                owner_quote=reply,
                relay_agent="cloud-duty-desk",
                relay_session_ref=f"{str(task_id or '').strip()}:{canonical_answer_id}",
                owner_words=canonical_answer_id.partition("owner-words:")[2],
                mode=clean_mode,
                expected_preview_hash=str(expected_preview_hash or "").strip() or None,
                void=bool(void),
                create=bool(create),
                use_current_names=bool(use_current_names),
                requested_by="owner" if evidence_ids is None else "值班台",
                evidence_message_ids=evidence_ids,
            )
            if clean_mode == "apply" and result.get("readback_verified"):
                from backend.modules.platform.message_operations.public import add_note

                # 有些负责方已同步关单。留痕失败不能把已落账误报成失败，诱发重复写入。
                try:
                    async with sf() as session:
                        written = result.get("documents") or [":".join(ref) for ref in _row_documents(spec, str(result.get("row_key") or clean_row_key))]
                        await add_note(session, task_id=task_id, claim_token=claim_token, readback_verified=written,
                                       note=f"更正已写入并回读：{result.get('row_key') or clean_row_key}")
                except Exception:
                    logger.warning("更正已回读，待办已关闭或进度未写入", exc_info=True)
            applied = clean_mode == "apply" and isinstance(result, dict) and result.get("mode") == "apply"
            if applied and (evidence_ids or waiting) and not void:
                if linked := await _link_correction_to_sources(
                        spec, clean_row_key, result, patch=patch, event=event,
                        evidence_ids=tuple({*(evidence_ids or ()), *([waiting[replaced]] if waiting else ())}),
                        task_key=str(task_id or "").strip(), create=bool(create)):
                    result = {**result, "source_link": linked}
            if applied and waiting:
                # 凭老板的话办的，关待审要一字不差照他的原话，多一句就不认；记在哪张，上面那条进度里已写。
                reason = reply if evidence_ids is None else f"{reply}（已记在 {result.get('row_key') or clean_dataset_key}）"
                result = {**result, **await close_replaced_review(replaced, canonical_answer_id, reason)}
            return json.dumps(result, ensure_ascii=False, default=str)
        except BusinessEditError as exc:
            return json.dumps(
                {"status": "error", "error_code": f"owner_correction_relay_{exc.code}", "message": str(exc)},
                ensure_ascii=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_relay_owner_correction failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "owner_correction_relay_failed", "message": str(exc)},
                ensure_ascii=False,
            )

    async def agent_relay_owner_workbench_entry(
        answer_id: str,
        task_id: str,
        claim_token: str,
        message_id: int,
        record_type: str,
        payload_json: str,
        mode: str = "preview",
        expected_preview_hash: str = "",
        answer_text: str = "",
    ) -> str:
        """只预演当前本人答复或已核实本任务/同群原消息证据指向的目标，提交须回站内确认。"""
        from backend.modules.platform.source_ingress.public import (
            WorkbenchEntryRelayError,
            run_owner_workbench_entry_relay,
        )

        clean_mode = str(mode or "preview").strip()
        try:
            if clean_mode != "preview":
                raise _RelayRefused("invalid_arguments", "给消息补记在这里只能 mode=preview，提交要回站内由本人确认。")
            try:
                clean_message_id = int(message_id)
            except (TypeError, ValueError) as exc:
                raise _RelayRefused("invalid_arguments", "message_id 要填来源消息号（数字）。") from exc
            payload = _relay_json_arg(payload_json, "payload_json")
            async with sf() as session:
                event, reply, canonical_answer_id = await _claimed_basis(
                    session, task_id, claim_token, answer_id, answer_text=answer_text, allow_source_evidence=True,
                )
            if not any(key.startswith("wechat") for key in _event_allowed_review_keys(event)):
                raise _RelayRefused("target_out_of_scope", "给消息补记只用于群消息来的任务，这件不是。")
            if str(clean_message_id) not in _event_allowed_wechat_source_ids(event):
                raise _RelayRefused("target_out_of_scope", "message_id 不是本件的来源消息（event.batch 和各待审的 source_id）。")
        except _RelayRefused as exc:
            return _refused_json("agent_relay_owner_workbench_entry", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_relay_owner_workbench_entry verify failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "duty_board_unavailable", "message": str(exc)},
                ensure_ascii=False,
            )

        is_source_evidence = canonical_answer_id.startswith("source-evidence:")
        evidence_ids = (
            [int(part) for part in canonical_answer_id[len("source-evidence:"):].split(",") if part.isdigit()]
            if is_source_evidence
            else None
        )
        effective_quote = (reply or "只读预览") if is_source_evidence else reply
        try:
            result = await run_owner_workbench_entry_relay(
                sf,
                message_id=clean_message_id,
                record_type=str(record_type or "").strip(),
                payload=payload or None,
                owner_quote=effective_quote,
                relay_agent="cloud-duty-desk",
                mode=clean_mode,
                expected_preview_hash=str(expected_preview_hash or "").strip() or None,
                requested_by=None if is_source_evidence else "owner",
                evidence_message_ids=evidence_ids,
            )
            return json.dumps(result, ensure_ascii=False, default=str)
        except WorkbenchEntryRelayError as exc:
            return json.dumps(
                {"status": "error", "error_code": f"workbench_entry_relay_{exc.code}", "message": str(exc)},
                ensure_ascii=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_relay_owner_workbench_entry failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "workbench_entry_relay_failed", "message": str(exc)},
                ensure_ascii=False,
            )

    return {
        "duty_board": duty_board,
        "agent_continue_answered_review": agent_continue_answered_review,
        "agent_relay_owner_correction": agent_relay_owner_correction,
        "agent_relay_owner_workbench_entry": agent_relay_owner_workbench_entry,
        "platform_query_fact": platform_query_fact,
        "agent_view_source_images": agent_view_source_images,
        "original_source_read": original_source_read,
        "agent_list_correction_datasets": agent_list_correction_datasets,
    }


def _with_agno_images(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """按图片交的结果换成 Agno 自带的带图结果，它会接成一条带图消息给模型。原来连图带字当一串文字交，模型看不见图（#4823）。"""
    from agno.media import Image
    from agno.tools.function import ToolResult
    from mcp.types import CallToolResult

    @wraps(handler)
    async def call(*args: Any, **kwargs: Any) -> Any:
        result = await handler(*args, **kwargs)
        if not isinstance(result, CallToolResult):
            return result
        return ToolResult(
            content="\n".join(part.text for part in result.content if part.type == "text"),
            images=[Image(content=base64.b64decode(part.data), mime_type=part.mimeType) for part in result.content if part.type == "image"],
        )

    return call


def _duty_tools(
    *,
    native_images: bool,
    session_factory: Any | None = None,
    erp_read_fn: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    readonly_sql_fn: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    duty_board_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    fact_query_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Callable[..., Any]]:
    """值班台一轮用的全部工具，两条轨道拿的是同一份。

    查账和计算器共用一份本轮结果。为什么：几百行的查账只给模型看前 50 行，提示它拿整份去算，以前计算器却收不到
    整份，算出来是 0（#5043，真对账 400 行试过）。"""
    turn_ctx = BotTurnContext(
        claims={"auth_source": "internal_duty_desk", "read_only": True, "permissions": []},
        erp_read_fn=erp_read_fn, readonly_sql_fn=readonly_sql_fn,
    )

    def fresh_reads(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @wraps(handler)
        async def call(*args: Any, **kwargs: Any) -> Any:
            try:
                return await handler(*args, **kwargs)
            finally:
                turn_ctx.seen_readonly_calls.clear()  # 可能刚改过账：再查同一张单要真去查，不回“刚查过”
        return call

    handlers = _build_duty_desk_handlers(
        native_images=native_images, session_factory=session_factory, duty_board_fn=duty_board_fn, fact_query_fn=fact_query_fn,
    )
    reads = build_agno_tools((*READONLY_ERP_TOOLS, READONLY_COMPUTE_TOOL, TRACE_DOCUMENT_CHAIN_TOOL), turn_ctx)
    return {**{tool.__name__: tool for tool in reads}, **{name: fresh_reads(fn) for name, fn in handlers.items()}}


def build_duty_desk_inprocess_tools(*, see_images: bool = False, **sources: Any) -> list[Callable[..., Any]]:
    """在线模型那条轨：进程内直接调。"""
    tools = _duty_tools(native_images=see_images, **sources)
    return [_with_agno_images(tool) for tool in tools.values()] if see_images else list(tools.values())


def build_internal_duty_mcp_server(**sources: Any) -> tuple[FastMCP, frozenset[str]]:
    """外部助手那条轨：只绑本机回环的标准口（严禁挂到公网路由）；连同挂上去的工具名一起给，准不准用按它认。"""

    mcp = FastMCP(
        name="bizhub-duty-internal",
        instructions="BizHub 云端值班台回环专用受控 MCP（只读深查＋一级受控 Owner 入口，无 shell/改代码/裸写库工具）。",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        ),
    )
    tools = _duty_tools(native_images=True, **sources)
    for name, fn in tools.items():
        mcp.tool(name=name)(fn)
    return mcp, frozenset(tools)


class _LoopbackBearerGuardASGI:
    """ASGI 强隔离门禁：仅放行本机回环来源、无代理转发头且携带有效一次性 Bearer 令牌的请求。"""

    def __init__(self, inner_app: Any, *, token: str) -> None:
        self._inner = inner_app
        self._token = str(token)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            await self._inner(scope, receive, send)
            return
        if scope_type != "http":
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 4403})
            return

        client = scope.get("client")
        client_host = str(client[0] or "").strip() if isinstance(client, (tuple, list)) and client else ""
        if client_host not in _LOOPBACK_CLIENT_HOSTS:
            await self._reject(send, status=403, code="loopback_only", message="internal duty MCP accepts loopback clients only")
            return

        headers = {k.lower(): v for k, v in (scope.get("headers") or ())}
        if any(hdr in headers for hdr in _FORBIDDEN_PROXY_HEADERS):
            await self._reject(send, status=403, code="proxy_headers_forbidden", message="proxied requests are forbidden on internal duty MCP")
            return

        auth_raw = headers.get(b"authorization", b"").decode("latin-1").strip()
        scheme, _, presented = auth_raw.partition(" ")
        if scheme.lower() != "bearer" or not presented or not hmac.compare_digest(presented.strip(), self._token):
            await self._reject(send, status=401, code="invalid_internal_token", message="missing or invalid internal duty bearer token")
            return

        await self._inner(scope, receive, send)

    @staticmethod
    async def _reject(send: Any, *, status: int, code: str, message: str) -> None:
        body = json.dumps({"status": "error", "error_code": code, "message": message}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"cache-control", b"no-store"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})


class LoopbackDutyMcpServer:
    """随单次 ``acp_cli`` 值班临时启停的 ``127.0.0.1`` 回环专用 MCP 服务端（用完即毁）。"""

    def __init__(
        self,
        *,
        token: str | None = None,
        **sources: Any,
    ) -> None:
        self.token = str(token or secrets.token_urlsafe(32))
        self._mcp, self.tool_names = build_internal_duty_mcp_server(**sources)
        self._inner_starlette = self._mcp.streamable_http_app()
        self.asgi_app = _LoopbackBearerGuardASGI(self._inner_starlette, token=self.token)
        self._sock: socket.socket | None = None
        self._server: Any = None
        self._serve_task: asyncio.Task[None] | None = None
        self.port: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    async def __aenter__(self) -> "LoopbackDutyMcpServer":
        import uvicorn

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        sock.setblocking(False)
        self._sock = sock
        self.port = int(sock.getsockname()[1])

        config = uvicorn.Config(
            self.asgi_app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
        server = uvicorn.Server(config)
        # 后台子服务不抢主进程信号处理。
        server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
        self._server = server
        self._serve_task = asyncio.create_task(server.serve(sockets=[sock]))
        for _ in range(100):
            if server.started:
                break
            if self._serve_task.done():
                exc = self._serve_task.exception()
                raise RuntimeError(f"LoopbackDutyMcpServer failed to start: {exc}")
            await asyncio.sleep(0.02)
        if not server.started:
            await self.__aexit__(None, None, None)
            raise RuntimeError("LoopbackDutyMcpServer startup timed out")
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        if self._server is not None:
            self._server.should_exit = True
        if self._serve_task is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._serve_task, timeout=5.0)
            if not self._serve_task.done():
                self._serve_task.cancel()
                with contextlib.suppress(Exception):
                    await self._serve_task
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
        self._server = None
        self._serve_task = None
        self._sock = None


__all__ = [
    "INTERNAL_DUTY_MCP_LEVEL1_OWNER_TOOLS",
    "INTERNAL_DUTY_MCP_READ_TOOLS",
    "INTERNAL_DUTY_MCP_TOOLS",
    "LoopbackDutyMcpServer",
    "build_duty_desk_inprocess_tools",
    "build_internal_duty_mcp_server",
    "correction_dataset_rows",
    "separate_source_images",
]
