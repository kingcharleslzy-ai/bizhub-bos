"""台账编号候选：此刻可能合法出现的晶体号/炉号，平台只做一处裁决。

人工员工核对手写编号时看的是"状态"：哪些炉刚提炉待入库、哪些晶体在库
可领、哪些炉此刻在前一道工序。各域 Owner 按消息时间给出这份名单
（``compiler_policy().context_data`` 的 ``*_ledger_identity_candidates`` 槽，
生长、加工各实现一个），并声明名单是否精确到可直接采用（``auto_adopt``）。
名单不下发给模型，只用于事后裁决与推人候选。

裁决规则只有一个入口：读数集合（事实值和原文）与名单求交，
恰一个命中且名单声明 ``auto_adopt`` → 采用；其余（零个或多个命中、名单
不可直接采用）→ 不裁决，照旧推人，风险里附命中号与最接近的至多 3 个候选。
名单取不到时行为与没有名单时相同（推人），从不因名单缺席而写库。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import logging
import re
import unicodedata
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import (
    read_request_scope,
    finite_decimal,
    canonical_crystal_id,
    compact_crystal_text,
    find_crystal_ids,
    is_crystal_id,
    parse_crystal_id,
)
from .business_agent_registry import list_runtime_record_specs
from .compiler_policy import compiler_policy

logger = logging.getLogger(__name__)

LEDGER_IDENTITY_BUNDLE_KEY = "ledger_identity_candidates"
LEDGER_IDENTITY_RELATION = "ledger_identity_candidates"
LEDGER_IDENTITY_SCHEMA_VERSION = "ledger_identity_candidates.v1"
LEDGER_CANDIDATE_UNIQUE_BASIS = "ledger_candidate_unique"
LEDGER_SUGGESTION_LIMIT = 3
LEDGER_AGENTS = frozenset(
    {"growth-image-agent", "processing-chain-agent", "trade-ledger-agent"}
)
_LEDGER_SLOTS = (
    "growth_ledger_identity_candidates",
    "processing_ledger_identity_candidates",
)

def ledger_weight_tolerance_g() -> Decimal:
    """读单认晶体号时“同一块”的称重容差：由企业的库存模块登记；没登记的企业按重量完全相等。"""

    policy = compiler_policy().context_data
    if not policy.provided("ledger_weight_tolerance_g"):
        return Decimal("0")
    provider = policy.ledger_weight_tolerance_g
    return Decimal("0") if provider is None else Decimal(str(provider()))


# ---------------------------------------------------------------------------
# 编号形状
# ---------------------------------------------------------------------------


def normalize_ledger_crystal_id(value: Any) -> str:
    """``K026-0101`` / ``k26 - 101#`` -> ``K26-101``; otherwise the compacted text."""

    return canonical_crystal_id(value, prefix="optional") or re.sub(
        r"[#＃]", "", compact_crystal_text(value)
    )


def _same_batch_number(left: str, right: str) -> bool:
    a = parse_crystal_id(left, prefix="optional")
    b = parse_crystal_id(right, prefix="optional")
    return a is not None and b is not None and (a.batch, a.number) == (b.batch, b.number)


def _edit_distance(left: str, right: str) -> int:
    previous = list(range(len(right) + 1))
    for i, left_char in enumerate(left, start=1):
        current = [i]
        for j, right_char in enumerate(right, start=1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (left_char != right_char),
                )
            )
        previous = current
    return previous[-1]


# ---------------------------------------------------------------------------
# 名单
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LedgerList:
    ids: frozenset[str]
    weights: dict[str, Decimal]
    label: str = ""
    # 由域 Owner 声明：名单是否精确到可直接采用。False 时唯一命中也只作为
    # 推人时附带的候选（加工/库存链名单大，碰巧命中另一个真实号的概率高；
    # 历史回测中的加工切片计数误采用）。
    auto_adopt: bool = False


@dataclass(frozen=True)
class LedgerResolution:
    selected: str | None
    basis: str | None
    candidates: tuple[str, ...]
    readings: tuple[str, ...]


def _ledger_list(item: dict[str, Any]) -> LedgerList:
    if str(item.get("field") or "") == "furnace_nos":
        ids = frozenset(
            str(int(value))
            for value in item.get("ids") or []
            if str(value).strip().isdigit()
        )
    else:
        ids = frozenset(
            normalize_ledger_crystal_id(value)
            for value in item.get("ids") or []
            if str(value or "").strip()
        )
    return LedgerList(
        ids=ids,
        weights={
            normalize_ledger_crystal_id(key): weight
            for key, raw in (item.get("weights") or {}).items()
            if (weight := finite_decimal(raw)) is not None
        },
        label=str(item.get("label") or ""),
        auto_adopt=item.get("auto_adopt") is True,
    )


def ledger_from_tool_bundle(
    tool_bundle: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(tool_bundle, dict):
        return None
    ledger = tool_bundle.get(LEDGER_IDENTITY_BUNDLE_KEY)
    return ledger if isinstance(ledger, dict) else None


# ---------------------------------------------------------------------------
# 唯一裁决
# ---------------------------------------------------------------------------


def _complete_prefix(reading: str, ids: frozenset[str]) -> str:
    """无 K/L 前缀的读数（``29-309``）只在名单里同批次同序号唯一时补全。"""

    parsed = parse_crystal_id(reading, prefix="optional")
    if parsed is None or parsed.prefix:
        return reading
    matches = {
        value
        for value in ids
        if is_crystal_id(value) and _same_batch_number(value, reading)
    }
    return next(iter(matches)) if len(matches) == 1 else reading


def _nearest(readings: list[str], ids: frozenset[str]) -> list[str]:
    ranked = sorted(
        (min(_edit_distance(value, candidate) for value in readings), candidate)
        for candidate in ids
    )
    return [
        candidate
        for distance, candidate in ranked[:LEDGER_SUGGESTION_LIMIT]
        if distance <= 2
    ]


def resolve_ledger_crystal_id(
    readings: list[Any] | tuple[Any, ...],
    ledger_list: LedgerList | None,
    *,
    entry_weight: Any = None,
) -> LedgerResolution:
    """读数集合与状态名单求交的唯一裁决（见模块说明）。

    多个读数命中时，只有条目自身重量唯一匹配一个命中号（在企业登记的称重容差内）才采用。
    """

    if ledger_list is None:
        return LedgerResolution(None, None, (), ())
    normalized: list[str] = []
    for value in readings:
        text = normalize_ledger_crystal_id(value)
        if text:
            text = _complete_prefix(text, ledger_list.ids)
            if text not in normalized:
                normalized.append(text)
    if not normalized:
        return LedgerResolution(None, None, (), ())
    hits = [value for value in normalized if value in ledger_list.ids]
    selected = hits[0] if len(hits) == 1 else None
    expected = finite_decimal(entry_weight)
    if len(hits) > 1 and expected is not None:
        tolerance = ledger_weight_tolerance_g()
        weight_hits = [
            value
            for value in hits
            if value in ledger_list.weights
            and abs(ledger_list.weights[value] - expected) <= tolerance
        ]
        selected = weight_hits[0] if len(weight_hits) == 1 else None
    candidates = tuple(
        dict.fromkeys([*hits, *_nearest(normalized, ledger_list.ids)])
    )[: len(hits) + LEDGER_SUGGESTION_LIMIT]
    if selected is None or not ledger_list.auto_adopt:
        return LedgerResolution(None, None, candidates, tuple(normalized))
    return LedgerResolution(
        selected, LEDGER_CANDIDATE_UNIQUE_BASIS, candidates, tuple(normalized)
    )


# ---------------------------------------------------------------------------
# 编译期：名单切片随候选的 formal_context 走（只含与读数相关的号）
# ---------------------------------------------------------------------------


def crystal_id_readings(
    facts: dict[str, Any],
    field_evidence: list[dict[str, Any]] | None,
) -> list[str]:
    """候选里出现的全部晶体号读数：事实值 + 证据原文里的编号片段。"""

    values: list[str] = []
    for collection in ("entries", "items"):
        for item in facts.get(collection) or []:
            if isinstance(item, dict) and str(item.get("crystal_id") or "").strip():
                values.append(str(item["crystal_id"]))
    for item in field_evidence or []:
        if not isinstance(item, dict) or not str(item.get("field") or "").endswith(
            "crystal_id"
        ):
            continue
        text = unicodedata.normalize("NFKC", str(item.get("raw_value") or ""))
        values.extend(find_crystal_ids(text, prefix="optional", suffixed="skip"))
    return values


def ledger_candidate_trace(
    ledger: dict[str, Any] | None,
    *,
    record_type: str,
    readings: list[Any],
) -> dict[str, Any] | None:
    """为一个候选切出与其读数相关的名单片段，作为服务端 formal_context 行。

    只保留两次编辑以内或同批次同序号（补 K/L 前缀）的号，避免把整份台账
    写进每条命令；切片同时是审计证据。
    """

    item = next(
        (
            value
            for value in (ledger or {}).get("lists") or []
            if isinstance(value, dict)
            and str(value.get("record_type") or "") == record_type
            and str(value.get("field") or "") == "crystal_id"
        ),
        None,
    )
    values = [
        normalize_ledger_crystal_id(value)
        for value in readings
        if str(value or "").strip()
    ]
    if item is None or not values:
        return None
    ledger_list = _ledger_list(item)

    def related(candidate: str) -> bool:
        return any(
            _edit_distance(candidate, value) <= 2
            or _same_batch_number(candidate, value)
            for value in values
        )

    sliced = sorted(value for value in ledger_list.ids if related(value))
    return {
        "trace_ref": f"ledger:{record_type}",
        "rows": [
            {
                "relation_type": LEDGER_IDENTITY_RELATION,
                "record_type": record_type,
                "as_of": (ledger or {}).get("as_of"),
                "label": ledger_list.label,
                "auto_adopt": ledger_list.auto_adopt,
                "ids": sliced,
                "weights": {
                    key: str(value)
                    for key, value in ledger_list.weights.items()
                    if key in sliced
                },
            }
        ],
    }


def ledger_from_formal_context(
    formal_context: list[dict[str, Any]],
) -> LedgerList | None:
    for trace in formal_context or []:
        if not isinstance(trace, dict):
            continue
        for row in trace.get("rows") or []:
            if (
                isinstance(row, dict)
                and row.get("relation_type") == LEDGER_IDENTITY_RELATION
            ):
                return _ledger_list({**row, "field": "crystal_id"})
    return None


# ---------------------------------------------------------------------------
# 读取（Owner 槽）
# ---------------------------------------------------------------------------


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value or "")).replace(tzinfo=None)
    except ValueError:
        return None


def ledger_as_of(
    source_catalog: dict[str, dict[str, Any]] | None,
    semantic_payload: dict[str, Any] | None = None,
) -> date | None:
    """时间口径：窗口最早来源的微信消息时间；无消息时间时用业务日期。"""

    times: list[datetime] = []
    for entry in (source_catalog or {}).values():
        if not isinstance(entry, dict):
            continue
        context = entry.get("context") if isinstance(entry.get("context"), dict) else {}
        timestamp = _parse_time(
            entry.get("wechat_timestamp")
            or context.get("wechat_timestamp")
            or entry.get("occurred_at")
        )
        if timestamp is not None:
            times.append(timestamp)
    if times:
        return min(times).date()
    try:
        return date.fromisoformat(
            str((semantic_payload or {}).get("business_date") or "")[:10]
        )
    except ValueError:
        return None


async def load_ledger_identity_candidates(
    db: AsyncSession,
    *,
    agent_name: str,
    source_catalog: dict[str, dict[str, Any]] | None,
    semantic_payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """按消息时间向各域 Owner 取状态名单；取不到返回 ``None``（行为同今天）。"""

    if agent_name not in LEDGER_AGENTS:
        return None
    as_of = ledger_as_of(source_catalog, semantic_payload)
    if as_of is None:
        return None
    record_types = tuple(
        sorted(
            spec.record_type
            for spec in list_runtime_record_specs()
            if agent_name in spec.agents
        )
    )
    policy = compiler_policy().context_data
    lists: list[dict[str, Any]] = []
    # 名单只是证据（不自动采用），整块按一次只读算：几份名单共用同一次读到的单据正文、
    # 毛坯流水和账本只读副本（内核“同一次只读里只算一次”），不再各自把整本账重读一遍。
    # 副本在这次读之前先跟一次账本（follow_external）：刚入库几秒的晶体也在名单里，和原来每次现拉一样新。
    async with read_request_scope(follow_external=True):
        for slot in _LEDGER_SLOTS:
            try:
                provider = getattr(policy, slot)
            except Exception:
                # 提供名单的模块未在本 Profile 启用。
                continue
            if provider is None:
                continue
            try:
                result = await provider(db, as_of=as_of, record_types=record_types)
            except Exception as exc:  # 名单只是证据，取不到时照旧推人
                logger.warning(
                    "ledger_identity_candidates_unavailable slot=%s error=%s",
                    slot,
                    exc,
                )
                continue
            lists.extend(
                item for item in (result or {}).get("lists") or [] if isinstance(item, dict)
            )
    if not lists:
        return None
    return {
        "schema_version": LEDGER_IDENTITY_SCHEMA_VERSION,
        "as_of": as_of.isoformat(),
        "lists": lists,
    }
