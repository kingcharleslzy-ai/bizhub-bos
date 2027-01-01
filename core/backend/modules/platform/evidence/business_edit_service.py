"""已入账数据的统一更正入口：登记、预览、执行、回读。

ERPNext 单据的通用更正（``erpnext.document``）整件交站内办（``change_documents``）。其余是模块登记的专门数据集：
这里读原值、核原值没变、让负责方只试不存一遍、出预览指纹；执行时指纹对得上才交负责方写，写完按字段回读。
怎么写、能不能写由负责方和 ERPNext 定，这里不直接改正式行。编辑人和原因必填（D6，不需二审）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, DecimalException
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from backend.architecture.profile_registry import get_runtime_registry
from backend.kernel.runtime.public import acting_sources, canonical_decimal_text, current_names, preview_only
from backend.schemas.source_trace import BusinessEditImpactOut

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DatasetSpec:
    key: str
    # 这类行的只读投影（``EditRowReader``，模型留在登记它的 Owner）：平台只拿表名和字段值。
    rows: Any
    row_prefix: str
    allowed_fields: frozenset[str]
    risk_label: str
    required_fields: frozenset[str] = frozenset()
    requires_content_digest: bool = False
    # 数据集与补丁字段的展示名（由提供方模块登记）。
    label_zh: str = ""
    field_labels_zh: Mapping[str, str] = MappingProxyType({})
    # 由业务提供方复用正式 Owner/record 字段声明；每个可编辑字段须明确声明（含 text），缺声明时阻断。
    field_kinds: Mapping[str, str] = MappingProxyType({})
    # 逐行补丁：值是“原单行号 → 新值”的映射，原值比较和回读只核对这次指定的行。
    patch_mapping_fields: frozenset[str] = frozenset()
    # 逐行补丁的另一种写法：值是“只列要改的那几行”的行清单，{栏: 每行里指行号的键}；回读只核对列了的行、列了的栏。
    patch_row_fields: Mapping[str, str] = MappingProxyType({})
    # 保存交负责方更正，它自己写改前改后留痕：``async (db, row_id, patch, *, reason, actor)``。
    owner_edit: Callable[..., Awaitable[BusinessEditImpactOut | RowNow | None]] | None = None
    # 交给 Owner 更正的数据要作废时，同样交给它自己作废并留痕：``async (db, row_id, *, reason, actor)``；
    # None 表示这类数据的负责方还不支持作废，预览阶段就拦住。
    owner_void: Callable[..., Awaitable[None]] | None = None
    # 外部逐步保存的负责方可证明同一份请求已生效，供原值检查识别重交。
    owner_replay: Callable[..., Awaitable[bool]] | None = None
    # 负责方保留作废行但从可编辑行里隐藏时，用正式行状态区分作废和不存在。
    row_is_voided: Callable[..., Awaitable[bool]] | None = None
    # 所有者口述、没有来源消息的一笔新业务（如没在群里发的现金收款）：交 Owner 走页面录入的同一入口新建，
    # 按 ``allowed_fields`` / ``field_kinds`` / ``required_fields`` 核对，返回新行号：
    # ``async (db, values, *, reason, actor) -> int``。只登记它、不登记更正的数据集不能改已有行。
    owner_create: Callable[..., Awaitable[int]] | None = None
    # 页面编辑这个数据集要有的写权限（登记在数据集上，入口按它校验，不另抄一份）。
    write_permissions: tuple[str, ...] = ()
    # 给总监 Agent 出改记录确认卡时附在数据集名后的一句用法（如合并怎么填），工具说明从这里生成。
    agent_hint: str = ""
    # 交 ``owner_create`` 新建时能填的列；空表示按 ``allowed_fields``。
    create_fields: frozenset[str] = frozenset()
    # 新建时必须给的（负责方为这种行声明的 ``create_required``），清单如实显示。
    create_required_fields: frozenset[str] = frozenset()
    # 行号是通用单据行引用（字符串，如记在外部账本里的单据行），不是表里的整数行号；这类数据集只走
    # ``owner_edit``／``owner_void``／``owner_create``。
    ref_rows: bool = False
    # 调用方只拿得到外部账本的号时（如页面上的 ERPNext 收款单号、客户名）：由登记它的负责方把行号和字段值
    # 按来源对回自己的号，``async (db, row_id, values) -> (row_id, values)``；自己的号原样返回。
    resolve_refs: Callable[..., Awaitable[tuple[str, dict[str, Any]]]] | None = None
    # 多行原值按子栏类型比；按行号给单值的映射可用 "*" 声明值类型。未声明的子栏按文本比。
    row_field_kinds: Mapping[str, Mapping[str, str]] = MappingProxyType({})
    # 预览时负责方要先说清的影响、要先拦下的情形：``async (db, row_id, original, patch) -> [影响]``。
    check: Callable[..., Awaitable[list[BusinessEditImpactOut]]] | None = None
    # 这个字段单独提交时，预览的分项摘要随确认凭据带回，由负责方在同一事务内再核。
    owner_checked_field: str = ""
    # 预览、判断、写入、回读都在站内一处办的（通用更正）：只交“哪张单、改成什么”和署名，
    # ``async (steps, *, actor, reason, expect) -> dict``；不带 ``expect`` 是预览。
    change_documents: Callable[..., Awaitable[dict[str, Any]]] | None = None
    # 专用表单保留原值核对和字段翻译，改什么、连带改谁由同一份站内预览确认。
    document_type: str = ""
    document_patch: Callable[..., Awaitable[dict[str, Any]]] | None = None
    after_change: Callable[..., Awaitable[None]] | None = None
    document_void: bool = False

    @property
    def comparison_kinds(self) -> dict[str, str | Mapping[str, str]]:
        return {**self.field_kinds, **self.row_field_kinds}


@dataclass(frozen=True)
class RowNow:
    """``owner_edit`` 办完、原来的行号就认不到了时返回它：现在的行号，和按现在那一行该核对的栏；行号空着＝这一行已经撤掉。

    为什么要有：税号的号由“归哪一家”算出，没正式编号的往来方由档名算出，改归属、改名、合并以后原号就没了；
    照原号去读必然读不到，写对了也报“写后回读不一致”（12-27 合并两家往来方，两步都这样）。"""

    row_id: int | str | None = None
    fields: Mapping[str, Any] = MappingProxyType({})


@dataclass(frozen=True)
class EditDatasetContribution:
    module_id: str
    specs: tuple[DatasetSpec, ...] = ()
    field_validators: tuple[tuple[str, Callable[[Any], Any]], ...] = ()


def assemble_edit_datasets(
    registry: Any,
) -> tuple[dict[str, DatasetSpec], dict[str, Callable[[Any], Any]]]:
    """Resolve edit-dataset providers through this Registry, rejecting duplicates."""
    specs: dict[str, DatasetSpec] = {}
    validators: dict[str, Callable[[Any], Any]] = {}
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"business.edit_datasets.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, "edit_datasets")()
        if not isinstance(contribution, EditDatasetContribution) or contribution.module_id != module_id:
            raise ValueError(f"edit_dataset_provider_mismatch:{module_id}")
        for spec in contribution.specs:
            if spec.key in specs:
                raise ValueError(f"edit_dataset_duplicate:{spec.key}")
            specs[spec.key] = spec
        for field_name, validator in contribution.field_validators:
            if field_name in validators:
                raise ValueError(f"edit_field_validator_duplicate:{field_name}")
            validators[field_name] = validator
    return specs, validators


def create_only_dataset(spec: DatasetSpec) -> bool:
    """只登记了新建的数据集（如口述补记）：已有的行走它自己的更正入口。登记了作废的（如挂接，作废＝撤）不算。"""
    return not spec.document_type and spec.owner_create is not None and spec.owner_edit is None and spec.owner_void is None


_EDIT_DATASETS: tuple[dict[str, DatasetSpec], dict[str, Callable[[Any], Any]]] | None = None


def _edit_datasets() -> tuple[dict[str, DatasetSpec], dict[str, Callable[[Any], Any]]]:
    global _EDIT_DATASETS
    if _EDIT_DATASETS is None:
        _EDIT_DATASETS = assemble_edit_datasets(get_runtime_registry())
    return _EDIT_DATASETS


def edit_dataset_specs() -> dict[str, DatasetSpec]:
    return _edit_datasets()[0]


def edit_field_validators() -> dict[str, Callable[[Any], Any]]:
    return _edit_datasets()[1]


def resolve_edit_dataset_key(dataset_key: str) -> str:
    """数据集键；也认表名：只有一个能改这张表的数据集时就是它（Agent 不用先背数据集清单）。"""

    specs = edit_dataset_specs()
    key = str(dataset_key or "").strip()
    if key in specs:
        return key
    matches = [spec.key for spec in specs.values() if getattr(spec.rows, "table", "") == key and not create_only_dataset(spec)]
    return matches[0] if len(matches) == 1 else key


def _dataset(dataset_key: str) -> DatasetSpec:
    """登记的数据集；不是数据集的说清往哪改（同表有几种改法时列出来）。"""

    specs = edit_dataset_specs()
    key = resolve_edit_dataset_key(dataset_key)
    if key in specs:
        return specs[key]
    same_table = sorted(spec.key for spec in specs.values() if getattr(spec.rows, "table", "") == key)
    raise BusinessEditError(
        f"{key} 有几种改法，按要改的内容选一个数据集：{'、'.join(same_table)}" if len(same_table) > 1 else
        f"{key} 不是登记的数据集：ERPNext 单据用通用更正 erpnext.document（行号“单据类型:单号”）；"
        "运行记录、缓存、认证数据不在这里改", code="dataset_not_supported")


class BusinessEditError(ValueError):
    """A business-edit rejection; ``code`` names the blocking impact code."""

    def __init__(self, message: str, *, code: str = "invalid_value") -> None:
        super().__init__(message)
        self.code = code


def _mismatch(detail: str) -> BusinessEditError:
    return BusinessEditError(f"写后回读不一致（{detail}）：请打开原单看修改记录和评论核对，不要重写",
                             code="owner_relay_readback_mismatch")


async def _owner(run: Callable[[], Awaitable[Any]]) -> Any:
    """交负责方办（试办、真办一样）：它不收的回大白话；它说已写进账本、只是回读对不上的照实说，不当拒收。"""

    try:
        return await run()
    except Exception as exc:
        seen: BaseException | None = exc
        while seen is not None:
            if getattr(seen, "committed", False) is True:
                raise _mismatch(str(getattr(seen, "message", None) or seen)) from exc
            seen = seen.__cause__
        if not _is_refusal(exc):
            raise
        raise BusinessEditError(_refusal_reason(exc), code=str(getattr(exc, "code", "") or "owner_refused")[:80]) from exc


def _is_refusal(exc: BaseException) -> bool:
    """负责方或外部账本“不收”这次写入（重试也一样）：值不对、单据内核拦下、外部账本拒收。
    外部账本的拒收按它自报的 ``retryable=False`` 认（连不上、暂缺这类会恢复的不算，照常往上抛）。"""

    from backend.kernel.runtime.public import DocumentKernelError

    return isinstance(exc, (ValueError, DocumentKernelError)) or getattr(exc, "retryable", None) is False


# 内部编码、单据身份（review_required、bizhub:sales_orders:1166、bos:sales_payment:src:page%3A…）：小写字母打头、带下划线或冒号。
_INTERNAL_TOKEN = re.compile(r"(?<![\w%./:-])[a-z][\w%./-]*[_:][\w%./:-]*", re.ASCII)


def _refusal_reason(exc: BaseException) -> str:
    """拒绝原因给人看的那一句，统一更正入口返回原因只走这里：单据内核的拒绝取它的说明，内部编码、单据身份去掉；
    剩下没有一句中文的给一句通用话。完整原因只进日志。"""

    logger.info("business edit refused: %r (cause %r)", exc, exc.__cause__)
    text = ""
    seen: BaseException | None = exc
    while seen is not None:
        detail = getattr(seen, "detail", None)
        if isinstance(detail, str) and detail.strip() and getattr(seen, "code", None) is not None:
            text = detail
            break
        seen = seen.__cause__
    text = _INTERNAL_TOKEN.sub("", text or str(exc))
    text = re.sub(r"\s{2,}", " ", re.sub(r"(?<=[：:，,；;])\s*[：:，,；;]+", "", text)).strip(" ：:，,；;")
    return text if re.search(r"[一-鿿]", text) else "被负责方拦下了，没有写入"


def row_key_for(spec: DatasetSpec, row_id: int | str) -> str:
    return f"{spec.row_prefix}:{row_id}"


def _row_id(spec: DatasetSpec, row_key: str) -> int | str:
    text = str(row_key or "").strip().removeprefix(f"{spec.row_prefix}:")
    try:
        row_id = text if spec.ref_rows else int(text)
    except ValueError:
        row_id = ""
    if row_id == "":
        raise BusinessEditError("行号格式不正确", code="invalid_row_key")
    return row_id


async def _own_refs(db: AsyncSession, spec: DatasetSpec, row_key: str,
                    values: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """把外部账本的号对回负责方自己的号（登记了 ``resolve_refs`` 才做）；认不出就拦，不猜。
    给的号按换站前存下的原单号认；调用方声明都是现单号（``current_names``）时原样用。"""

    if spec.resolve_refs is None:
        return row_key, dict(values)
    row_id = str(row_key or "").strip().removeprefix(f"{spec.row_prefix}:")
    try:
        resolved, values = await spec.resolve_refs(db, row_id, dict(values))
    except ValueError as exc:
        raise BusinessEditError(f"认不出这个号：{exc}", code="external_ref_unresolved") from exc
    return (row_key_for(spec, resolved) if row_id and resolved != row_id else row_key), values


def _jsonable(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return value


async def _row_values(db: AsyncSession, spec: DatasetSpec, row_id: int | str, *, fresh: bool = False) -> dict[str, Any] | None:
    values = await spec.rows(db, row_id, fresh=fresh)
    return None if values is None else {key: _jsonable(value) for key, value in values.items()}


def _normalize_value(field: str, value: Any, kind: str | None) -> Any:
    if value == "":
        return None
    if kind not in {"bool", "date", "int", "names", "number", "text"}:
        raise BusinessEditError(f"{field} 未声明有效字段类型", code="field_type_missing")
    if kind == "bool":
        text = str(value).strip().lower()
        if text not in {"true", "1", "yes", "y", "false", "0", "no", "n"}:
            raise BusinessEditError(f"{field} 只能是 true/false")
        return text in {"true", "1", "yes", "y"}
    if value is None:
        return None
    text = str(value).strip()
    if kind == "date":
        try:
            return datetime.strptime(text, "%Y-%m-%d").date().isoformat()
        except ValueError:
            raise BusinessEditError(f"{field} 不是有效日期") from None
    if kind in {"int", "number"}:
        exact = canonical_decimal_text(text) if len(text) <= 64 else None
        if exact is None:
            raise BusinessEditError(f"{field} 不是有效数字")
        if exact.startswith("-"):
            raise BusinessEditError(f"{field} 不能为负数")
        if kind == "number":
            return exact
        if "." in exact:
            raise BusinessEditError(f"{field} 必须是整数")
        return int(exact)
    validator = edit_field_validators().get(field)
    return validator(value) if validator is not None else text


def _impact(level: str, code: str, message: str) -> BusinessEditImpactOut:
    return BusinessEditImpactOut(level=level, code=code, message=message)


def _label(spec: DatasetSpec, field: str) -> str:
    return spec.field_labels_zh.get(field) or field


def _validate_patch(spec: DatasetSpec, patch: Mapping[str, Any], original: Mapping[str, Any], *,
                    allowed: frozenset[str], required: frozenset[str]) -> tuple[dict[str, Any], list[BusinessEditImpactOut]]:
    if not patch:
        return {}, [_impact("block", "empty_patch", "没有可保存的修改内容")]
    impacts: list[BusinessEditImpactOut] = []
    normalized: dict[str, Any] = {}
    for field, value in patch.items():
        if field not in allowed:
            impacts.append(_impact("block", "field_not_allowed", f"{_label(spec, field)} 不允许在这里修改"))
            continue
        try:
            normalized[field] = _normalize_value(field, value, spec.field_kinds.get(field))
        except BusinessEditError as exc:
            impacts.append(_impact("block", exc.code, str(exc)))
    merged = {**original, **normalized}
    impacts += [_impact("block", "required_missing", f"{_label(spec, field)} 保存后不能为空")
                for field in required if merged.get(field) in (None, "", [])]
    if normalized:
        impacts.append(_impact("warn", "linked_views", spec.risk_label))
    return normalized, impacts


def _seen_row_value(value: Any, kind: str | Mapping[str, str] | None) -> Any:
    if isinstance(value, list):
        return [_seen_row_value(item, kind) for item in value]
    if isinstance(value, Mapping):
        columns = kind if isinstance(kind, Mapping) else {}
        result = {}
        for key, item in value.items():
            column_kind = columns.get(key, columns.get("*"))
            if column_kind == "input":
                # 只在请求里用的栏（如按业务身份补建货品的 item_kind/item_key、首次入账单价）：
                # 负责方用完就落成别的栏，单据上读不回原样，回读核对不比它，否则写对了也报“写后回读不一致”。
                continue
            seen = _seen_row_value(item, column_kind)
            if seen is not None:
                result[str(key)] = seen
        return result
    if value in ("", None):
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip()
    if kind not in ("number", "int"):
        return text
    return canonical_decimal_text(text, notation="normalized") or text


def _seen_value(kind: str | Mapping[str, str] | None, value: Any) -> Any:
    """原值核对按字段声明的类型比：只有数字、日期做语义归一，时间与文本逐字比。

    多行栏（一列表的行，如票面货品行、收款分配）按栏名比每行内容，不管一行里各栏的先后：
    入口读库给的和回读交出去的栏序不同，同样的内容不能判成“被改过”。
    """

    value = _jsonable(value)
    if (kind == "text" or isinstance(kind, Mapping)) and isinstance(value, str) and value.strip()[:1] in {"[", "{"}:
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, (list, dict)):
        return json.dumps(_seen_row_value(value, kind), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if value in ("", None):
        return None
    text = str(value).strip()
    if kind in ("int", "number"):
        try:
            return Decimal(text).normalize()
        except (DecimalException, ValueError):
            return text
    if kind == "names":
        # 用“、”连起来的几个写法比有哪些，不比先后：读回来按编号排，新加的排在中间也算写对了（#4875 误报“写后回读不一致”）。
        return tuple(sorted({name.strip() for name in text.split("、")}))
    if kind == "date":
        return text[:10]
    if kind == "bool":
        return text.lower() in {"true", "1", "yes", "y"}
    return text


def _check_seen(spec: DatasetSpec, fields: Any, current: Mapping[str, Any], seen: Mapping[str, Any]) -> None:
    """调用方看到的原值和现在的逐栏比：缺栏、已经被改过都拦，不静默覆盖别人刚改的值。``fields``：这次要改的补丁。"""

    if set(fields) - set(seen):
        raise BusinessEditError("每个要改的字段都要带上修改前看到的原值", code="original_missing")
    if spec.requires_content_digest and (not current.get("content_digest")
                                         or current["content_digest"] != seen.get("content_digest")):
        raise BusinessEditError("配置已变化，请重新预览", code="stale_config")
    if stale := _different(spec, fields, current, seen):
        raise BusinessEditError(f"记录已经被改过（{'、'.join(_label(spec, field) for field in stale)}），请刷新看最新值后再改",
                                code="original_stale")


def _different(spec: DatasetSpec, fields: Mapping[str, Any], left: Mapping[str, Any], right: Mapping[str, Any]) -> list[str]:
    kinds = spec.comparison_kinds
    return sorted(field for field in fields
                  if _seen_value(kinds.get(field), _patch_field_value(spec, field, left, fields))
                  != _seen_value(kinds.get(field), _patch_field_value(spec, field, right, fields)))


def _patch_field_value(spec: DatasetSpec, field: str, values: Mapping[str, Any], patch: Mapping[str, Any]) -> Any:
    value = values.get(field)
    if field in spec.patch_mapping_fields and isinstance(value, Mapping) and isinstance(patch.get(field), Mapping):
        return {key: value.get(key) for key in sorted(patch[field])}
    if field in spec.patch_row_fields:
        key = spec.patch_row_fields[field]
        rows, wanted = (json.loads(item) if isinstance(item, str) and item.strip()[:1] == "[" else item
                        for item in (value, patch.get(field)))
        if isinstance(rows, list) and isinstance(wanted, list):
            # 只列要改的那几行：按行号挑出这几行、只留列了的栏，跟这次要写的同样形状再比。
            # 看到的原值常照通用更正把行号写成 row、照账本写成 name，也认：不认就成了“记录已经被改过”，越改越偏（#5043）。
            lines = [(row.get(key) or row.get("row") or row.get("name"), row) for row in rows if isinstance(row, Mapping)]
            by_key = {str(line): {**row, key: line} for line, row in lines}
            return [{name: (by_key.get(str(row.get(key))) or {}).get(name) for name in row}
                    if isinstance(row, Mapping) else row for row in wanted]
    return value


async def _rehearse(run: Callable[[], Awaitable[Any]]) -> list[BusinessEditImpactOut]:
    """让负责方按“只试不存”真走一遍：账本只算不存。不收就拦在预览，原因给大白话。"""

    try:
        with preview_only():
            impact = await _owner(run)
    except BusinessEditError as exc:
        return [_impact("block", exc.code, f"被负责方拦下：{exc}")]
    return [impact] if isinstance(impact, BusinessEditImpactOut) else []


OWNER_AGENT_EDITOR_PREFIX = "owner_via_agent"
_RELAY_AGENT_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
OWNER_RELAY_MAX_QUOTE_LENGTH = 1000


def owner_relay_identity(*, relay_agent: str, owner_quote: str) -> tuple[str, str]:
    """转交所有者原话的统一核对：Agent 名要简短规范，原话不能为空且不超过 1000 字。"""

    agent = str(relay_agent or "").strip().lower()
    if not _RELAY_AGENT_RE.match(agent):
        raise BusinessEditError("relay_agent 需要是简短的 Agent 名（如 claude_code、codex、zcode）", code="owner_relay_agent_invalid")
    quote = str(owner_quote or "").strip()
    if not quote or len(quote) > OWNER_RELAY_MAX_QUOTE_LENGTH:
        raise BusinessEditError("转交更正必须附上所有者原话（不超过 1000 字）", code="owner_relay_quote_invalid")
    return agent, quote


EVIDENCE_AGENT_EDITOR_PREFIX = "agent_by_evidence"
REQUEST_AGENT_EDITOR_PREFIX = "agent_by_request"
OWNER_REQUESTER = "owner"
_REQUESTER_MAX_LENGTH = 40


class VerifiedMessageIds(tuple):
    """仅内部领件入口核过的不可变消息号。外部工具传入的普通列表仍逐条查证。"""


def _evidence_ids(values: Any, field: str) -> list[int]:
    raw = values if isinstance(values, (list, tuple)) else ()
    try:
        return sorted({int(value) for value in raw if not isinstance(value, bool)})
    except (TypeError, ValueError):
        raise BusinessEditError(f"{field} 要是编号", code="evidence_message_invalid") from None


def _ref_note(spec: DatasetSpec, given: str, resolved: str) -> dict[str, Any]:
    """给的单号和认到的现单号不一样时，结果里带一句“原单号 X，现为 Y”（一样就不带）。"""

    old, new = (str(value).removeprefix(f"{spec.row_prefix}:") for value in (given, resolved))
    return {"current_ref": {"given": old, "current": new, "note": f"原单号 {old}，现为 {new}"}} if old != new else {}


async def relay_attribution(
    db: AsyncSession | None, *, relay_agent: str, owner_quote: str, evidence_message_ids: Any, action: str,
    evidence_mail_ids: Any = None, requested_by: str | None = None,
) -> tuple[str, str]:
    """转交的依据与署名，按调用方明说的来源写，不默认算所有者的话。

    所有经外部会话的写入（更正、作废、补记、给消息补记、待办转交）都在这里署名，各工具不自己拼。

    三种依据：值班自己重看的来源（群消息、邮件，``owner_quote`` 写一句核对结论）；
    ``requested_by="owner"``：所有者原话；其余 ``requested_by`` 写提单方（如“读方收口会话”“总管”），
    ``owner_quote`` 写那张单子的内容，署成“提单方的单子，由某会话执行”。没带来源也没说谁提的就拒收。

    返回 (编辑人, 原因)。来源消息、来源邮件都必须真实存在（邮件按邮件档案的编号认），凭据写进原因留痕。
    """

    agent, quote = owner_relay_identity(relay_agent=relay_agent, owner_quote=owner_quote)
    ids = _evidence_ids(evidence_message_ids, "evidence_message_ids")
    mail_ids = _evidence_ids(evidence_mail_ids, "evidence_mail_ids")
    if not ids and not mail_ids and not isinstance(evidence_message_ids, VerifiedMessageIds):
        requester = str(requested_by or "").strip()
        if not requester or len(requester) > _REQUESTER_MAX_LENGTH:
            raise BusinessEditError(
                f"要写明这笔{action}是谁提的：所有者原话填 requested_by=owner，会话或值班的单子填提单方（不超过 40 字），"
                "凭来源核对的带来源消息号或邮件号", code="owner_relay_requester_missing")
        if requester.lower() == OWNER_REQUESTER:
            return f"{OWNER_AGENT_EDITOR_PREFIX}:{agent}", f"所有者经 {agent} 会话{action}，原话：{quote}"
        return f"{REQUEST_AGENT_EDITOR_PREFIX}:{agent}", f"{requester}的单子，由 {agent} 会话执行{action}：{quote}"
    basis = []
    if ids:
        if not isinstance(evidence_message_ids, VerifiedMessageIds):
            # 消息口：来源模块依赖证据层，不能反过来直接引用，经来源模块登记的组合能力取（同 source_trace_service）。
            message_store = get_runtime_registry().resolve_capability("platform.source_ingress.composition", "message_store")
            found = set(await message_store.get_messages(ids))
            missing = [value for value in ids if value not in found]
            if missing:
                raise BusinessEditError(f"来源消息不存在：{missing}", code="evidence_message_missing")
        basis.append(f"来源消息 {','.join(map(str, ids))}")
    if mail_ids:
        mail_store = get_runtime_registry().resolve_capability("platform.source_ingress.composition", "mail_store")
        found = set(await mail_store.get_mails(mail_ids, with_body=False))
        missing = [value for value in mail_ids if value not in found]
        if missing:
            raise BusinessEditError(f"来源邮件不存在：{missing}", code="evidence_mail_missing")
        basis.append(f"来源邮件 {','.join(map(str, mail_ids))}")
    return (f"{EVIDENCE_AGENT_EDITOR_PREFIX}:{agent}", f"{agent} 凭{'、'.join(basis) or '税票原件'} 核对后{action}：{quote}")


def _fingerprint(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:32]


def _confirm(expected: str | None, actual: str) -> None:
    if str(expected or "").strip() != actual:
        raise BusinessEditError("预览已经变化或没有先预览，请重新预览后再执行", code="owner_relay_preview_mismatch")


async def _relay_edit(
    db: AsyncSession, spec: DatasetSpec, *, row_key: str, patch: dict[str, Any], seen: dict[str, Any], void: bool,
    editor: str, reason: str, apply: bool, expected_preview_hash: str | None,
) -> dict[str, Any]:
    """改或作废已有的一行：核原值 → 负责方试办 → 指纹 → 真办 → 按这次改的字段回读。"""

    given = row_key
    row_key, patch = await _own_refs(db, spec, row_key, patch)
    row_id = _row_id(spec, row_key)
    if void and patch:
        raise BusinessEditError("作废不能同时改字段", code="void_with_patch")
    if void and not seen:
        raise BusinessEditError("作废要带上所有者看到的原值", code="original_missing")
    if create_only_dataset(spec):
        raise BusinessEditError(f"{spec.label_zh or spec.key}这里只能补记新的，已有的走它自己的更正入口", code="create_only_dataset")
    if void and not (spec.owner_void or spec.document_void) or not void and not (spec.owner_edit or spec.document_type):
        raise BusinessEditError(f"这类数据的负责方不支持{'作废' if void else '更正'}，请走它自己的业务入口",
                                code="void_not_supported" if void else "row_without_document")
    original = await _row_values(db, spec, row_id)
    if original is None and void and apply and spec.document_void and expected_preview_hash:
        # 读取器只列有效单。旧确认重交让站内按原单和确认凭据认回，不能把已废报成丢单。
        return await _dataset("erpnext.document").change_documents(
            [{"row_key": f"{spec.document_type}:{row_id}", "void": True}],
            actor=editor, reason=reason, expect=expected_preview_hash, on_hand={})
    if original is None:
        if spec.row_is_voided and await spec.row_is_voided(db, row_id):
            raise BusinessEditError("这条已作废，不再写入", code="row_voided")
        raise BusinessEditError("找不到这条业务行", code="row_missing")

    normalized: dict[str, Any] = {}
    impacts = [_impact("info", "owner_void", "作废交给这类数据的负责方处理，并留一条处理记录（作废前的值、编辑人、原因）")]
    if not void:
        normalized, impacts = _validate_patch(spec, patch, original, allowed=spec.allowed_fields, required=spec.required_fields)
    fields = seen if void else {**patch, **normalized}
    ref = _ref_note(spec, given, row_key)

    def readback_of(values: Mapping[str, Any], wanted: Mapping[str, Any]) -> dict[str, Any]:
        return {field: _jsonable(_patch_field_value(spec, field, values, wanted)) for field in sorted(wanted)}

    try:
        _check_seen(spec, fields, original, seen)
    except BusinessEditError as exc:
        # 同一份更正重送：负责方认得出已经办过，且现在的值就是要的样子，只回读不再写。
        if not (apply and exc.code == "original_stale" and spec.owner_replay and normalized and expected_preview_hash
                and await spec.owner_replay(db, row_id, normalized, reason=reason, actor=editor)
                and not _different(spec, normalized, original, normalized)):
            raise
        return {**ref, "mode": "apply", "row_key": row_key, "replayed": True, "readback": readback_of(original, normalized),
                "readback_verified": True}

    if spec.document_type:
        if block := next((item for item in impacts if item.level == "block"), None):
            raise BusinessEditError(block.message, code=block.code)
        values = await spec.document_patch(row_id, normalized) if spec.document_patch else normalized
        step = {"row_key": f"{spec.document_type}:{row_id}", **({"void": True} if void else {"patch": values})}
        result = await _dataset("erpnext.document").change_documents(
            [step], actor=editor, reason=reason, expect=expected_preview_hash if apply else "", on_hand={})
        if apply and spec.after_change:
            await spec.after_change(db, row_id, normalized)
        return {**ref, **result}

    async def run(why: str, actor: str, **extra: Any) -> Any:
        if void:
            return await spec.owner_void(db, row_id, reason=why, actor=actor)
        return await spec.owner_edit(db, row_id, dict(normalized), reason=why, actor=actor, **extra)

    confirmed = apply and set(normalized) == {spec.owner_checked_field} and "." in (expected_preview_hash or "")
    if confirmed:
        try:
            normalized["_owner_expect"] = json.loads(base64.urlsafe_b64decode(expected_preview_hash.split(".", 1)[1]))
            if not isinstance(normalized["_owner_expect"], dict):
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise BusinessEditError("确认凭据无效，请重新预览") from exc
    elif normalized and spec.check:
        impacts += await spec.check(db, row_id, original, normalized)
    from backend.modules.platform.operations.public import document_changes

    # 主档合并由负责方核对整组合并对象的版本，执行时不重复试办。
    with nullcontext([]) if "_owner_expect" in normalized else document_changes() as plans:
        if not confirmed and not any(item.level == "block" for item in impacts):
            impacts += await _rehearse(lambda: run("preview", editor))  # 谁办的照实带：老板定过的数，凭原件改在预览就拦下
    block = next((item for item in impacts if item.level == "block"), None)
    kinds = spec.comparison_kinds
    preview_hash = _fingerprint({
        "dataset_key": spec.key, "row_key": row_key, "void": void, "normalized_patch": normalized, "document_changes": plans,
        # 按字段类型归一：同一个数读成 100 或 100.0000000000 不算预览变了。
        "original": {field: str(_seen_value(kinds.get(field), _patch_field_value(spec, field, original, fields))) for field in fields},
        "impacts": [] if "_owner_expect" in normalized else [(item.level, item.code) for item in impacts],
    })
    if "_owner_expect" in normalized and not block:
        stamp = json.dumps(normalized["_owner_expect"], sort_keys=True).encode()
        preview_hash += "." + base64.urlsafe_b64encode(stamp).decode()
    if not apply:
        normalized.pop("_owner_expect", None)
        return {**ref, "mode": "preview", "preview_hash": preview_hash, "preview": {
            "dataset_key": spec.key, "row_key": row_key, "can_apply": block is None,
            "impacts": [item.model_dump() for item in impacts], "normalized_patch": normalized, "original_row": original, "document_changes": plans}}
    if block is not None:
        raise BusinessEditError(block.message, code=block.code)
    _confirm(expected_preview_hash, preview_hash)
    _check_seen(spec, fields, await _row_values(db, spec, row_id, fresh=True) or {}, seen)  # 试办这几秒里没被别人改过
    with nullcontext() if confirmed else document_changes(plans):
        done = await _owner(lambda: run(reason, editor, **({"expected_digest": seen["content_digest"]}
                                                          if spec.requires_content_digest and not void else {})))
    now = done if isinstance(done, RowNow) and not void else None
    if void or now and now.row_id is None:
        await db.commit()
        return {**ref, "mode": "apply", "row_key": row_key, "readback": {"voided": True}, "readback_verified": True}
    # 作废＋修订过一次，这一行的号跟着变：照同一个翻号认到现在的号再比。
    read_key, expected = ((row_key_for(spec, now.row_id), dict(now.fields)) if now
                          else await _own_refs(db, spec, row_key, normalized))
    persisted = await _row_values(db, spec, _row_id(spec, read_key), fresh=True)
    if persisted is None or (wrong := _different(spec, expected, persisted, expected)):
        raise _mismatch("目标行不存在" if persisted is None else "、".join(_label(spec, field) for field in wrong))
    await db.commit()
    return {**_ref_note(spec, given, read_key), "mode": "apply", "row_key": read_key,
            "readback": readback_of(persisted, expected), "readback_verified": True}


def _supplied_rows(value: Any, supplied: Any) -> Any:
    """新建的明细行只核交了的栏：账本会给每行补行号、单价，整行去比会把写对的单报成“回读不一致”。行数不同照样算不一致。"""

    if not (isinstance(value, list) and isinstance(supplied, list) and len(value) == len(supplied)):
        return value
    return [{key: row.get(key) for key in given} if isinstance(row, Mapping) and isinstance(given, Mapping) else row
            for row, given in zip(value, supplied)]


async def _relay_create(
    db: AsyncSession, spec: DatasetSpec, *, values: dict[str, Any], editor: str, reason: str, apply: bool,
    expected_preview_hash: str | None,
) -> dict[str, Any]:
    """补记一笔：交负责方走页面录入的同一入口新建；预览先试建一遍，建完按给的字段回读。"""

    if spec.owner_create is None:
        raise BusinessEditError(f"{spec.key} 不支持补记新的", code="create_not_supported")
    _row, values = await _own_refs(db, spec, "", values)
    fields = spec.create_fields or spec.allowed_fields
    # 负责方开新单写不进去的列：明确拒收，不静默丢。
    if later := sorted(set(values) & (spec.allowed_fields - fields)):
        raise BusinessEditError(f"{'、'.join(_label(spec, field) for field in later)}新建时写不进去，新建后再按“改”写",
                                code="create_field_not_writable")
    normalized, impacts = _validate_patch(spec, values, {}, allowed=fields,
                                          required=(spec.required_fields | spec.create_required_fields) & fields
                                          if spec.create_fields else spec.required_fields)
    if block := next((item for item in impacts if item.level == "block"), None):
        raise BusinessEditError(block.message, code=block.code)
    kinds = spec.comparison_kinds

    async def create(why: str, actor: str) -> tuple[Any, dict[str, Any]]:
        row_id = await _owner(lambda: spec.owner_create(db, dict(normalized), reason=why, actor=actor))
        persisted = await _row_values(db, spec, row_id) or {}
        wrong = sorted(field for field, value in normalized.items()
                       if _seen_value(kinds.get(field), _supplied_rows(persisted.get(field), value))
                       != _seen_value(kinds.get(field), value))
        if not persisted or wrong:
            raise _mismatch("、".join(_label(spec, field) for field in wrong) or "新行不存在")
        return row_id, {field: persisted.get(field) for field in sorted(normalized)}

    with preview_only():
        _row_ref, readback = await create("preview", "preview")
    preview_hash = _fingerprint({"dataset_key": spec.key, "create": normalized, "readback": readback})
    if not apply:
        return {"mode": "preview", "create": True, "normalized_values": normalized, "readback": readback,
                "preview_hash": preview_hash, "audit": {"editor": editor, "reason": reason}}
    _confirm(expected_preview_hash, preview_hash)
    row_id, readback = await create(reason, editor)
    await db.commit()
    return {"mode": "apply", "create": True, "row_key": row_key_for(spec, row_id), "readback": readback, "readback_verified": True}


async def run_owner_correction_relay(
    session_factory: Any,
    *,
    dataset_key: str,
    row_key: str = "",
    patch: dict[str, Any] | None = None,
    expected_original: dict[str, Any] | None = None,
    owner_quote: str,
    relay_agent: str = "",
    relay_session_ref: str | None = None,
    owner_words: str = "", tax_invoice=None,
    mode: str = "preview",
    expected_preview_hash: str | None = None,
    void: bool = False,
    create: bool = False,
    use_current_names: bool = False,
    evidence_message_ids: list[int] | VerifiedMessageIds | None = None,
    evidence_mail_ids: list[int] | None = None,
    requested_by: str | None = None,
    same_matter: str = "",
    on_hand: Mapping[int, bool] = MappingProxyType({}),
) -> dict[str, Any]:
    """改、作废、补记已入账数据的唯一入口（外部工具与云端值班台共用）：先署名，再预览或执行。

    执行必须带预览给的 ``preview_hash``：原值、要改的内容、影响任何一样变了就拒收。
    ``owner_words``：老板那句话的评论号，跟在署名后面，账本把修改记录指到这条留言（``document_change.said_by``）。
    ``same_matter``：分几次办的同一件事，写头一次办完回的 ``row_key``，公司动态合成一条（只有通用更正认）。
    ``on_hand``：这件手上的群消息，新建时没写照哪条办的就列给他看；真的＝没有“来源消息”栏的单也挂到它上，同群别的消息只是核对用的，不挂（只有通用更正认）。
    ``use_current_names``：给的单号是从现站读的，原样用；不给按换站前的原单号认（值班续办老单）。
    """

    if mode not in {"preview", "apply"}:
        raise BusinessEditError("mode must be preview or apply", code="mode_invalid")
    apply = mode == "apply"
    if apply and not str(expected_preview_hash or "").strip():
        raise BusinessEditError("run mode=preview first and pass its preview_hash as expected_preview_hash", code="preview_required")
    spec = _dataset(dataset_key)
    patch, row_key = dict(patch or {}), str(row_key or "")
    editor, basis = await relay_attribution(
        None, relay_agent=relay_agent, owner_quote=owner_quote, evidence_message_ids=evidence_message_ids,
        action="补记" if create else "作废" if void else "更正", evidence_mail_ids=evidence_mail_ids, requested_by=requested_by)
    editor = f"{editor}:{owner_words}" if owner_words else editor
    session_note = str(relay_session_ref or "").strip()[:160]
    reason = f"{basis}；会话 {session_note}" if session_note else basis
    if tax_invoice and spec.change_documents is None:
        raise BusinessEditError("凭税票补记用 erpnext.document，几步一起交 steps", code="owner_refused")
    if spec.change_documents is not None:
        change = {"void": True} if void else {"patch": patch}
        steps = patch["steps"] if create and set(patch) == {"steps"} else [change if create else {"row_key": row_key, **change}]
        # 单据时间线是给老板看的，只写为什么；谁代办、凭哪几条来源、哪个会话随署名交过去，记在账本自带的修改记录里（#4863）。
        said = ("看了原件" if editor.startswith(EVIDENCE_AGENT_EDITOR_PREFIX)
                else "老板说" if str(requested_by).strip().lower() == OWNER_REQUESTER else f"{str(requested_by).strip()}提的")
        with acting_sources([*(f"wechat:{number}" for number in evidence_message_ids or ()), *(f"mail:{number}" for number in evidence_mail_ids or ())]):
            return await spec.change_documents(steps, tax_invoice=tax_invoice, actor=f"{editor}；{reason}", reason=f"{said}：{owner_quote.strip()}",
                                               expect=str(expected_preview_hash) if apply else "", matter=same_matter,
                                               on_hand={**dict.fromkeys(evidence_message_ids or (), False), **on_hand})
    if not patch and not void:
        raise BusinessEditError("更正内容不能为空", code="owner_relay_patch_empty")
    with current_names() if use_current_names else nullcontext():
        async with session_factory() as session:
            common = {"editor": editor, "reason": reason, "apply": apply, "expected_preview_hash": expected_preview_hash}
            if create:
                return await _relay_create(session, spec, values=patch, **common)
            return await _relay_edit(session, spec, row_key=row_key, patch=patch, seen=dict(expected_original or {}),
                                     void=void, **common)
