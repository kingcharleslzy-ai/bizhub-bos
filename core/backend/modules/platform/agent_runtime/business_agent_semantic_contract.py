"""Lightweight semantic candidate contract for the four Business Agents.

The model describes business meaning with generic typed facts.  The service
projects compatible facts into an existing business record, while the full
source remains durable in its SourceCluster.  An unfamiliar field name or a
harmless value-shape drift is therefore not a technical failure: missing
write-critical facts are handled later as a business Review at the Owner
boundary.  The model never chooses an action, Review or writer.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import re
from typing import Any, Iterable

from jsonschema import Draft202012Validator

from .business_agent_registry import (
    PRIMARY_CANDIDATE_SCHEMA_VERSION,
    RuntimeRecordSpec,
    get_runtime_record_spec,
)


SEMANTIC_CANDIDATE_VERSION = PRIMARY_CANDIDATE_SCHEMA_VERSION
SEMANTIC_RUNTIME_VERSION = "business_agent_semantic_runtime.v1"
CONTEXT_GROUP_ROLES = (
    "primary_fact",
    "supporting_evidence",
    "related_fact",
    "follow_up_confirmation",
    "correction",
    "superseded_source",
)
EFFECT_COVERAGE_AGENT_NAMES = frozenset(
    {"processing-chain-agent", "trade-ledger-agent"}
)
FIELD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
COLLECTION_FIELD_PATH_RE = re.compile(
    r"^(?P<collection>[A-Za-z_][A-Za-z0-9_]*)\[\]\."
    r"(?P<field>[A-Za-z_][A-Za-z0-9_]*)$"
)
SERVER_ONLY_RECORD_TYPES = frozenset(
    {"source_correction_relation", "source_effect_review"}
)
# Contract fields retired from the model contract whose values may still sit in
# historical replay payloads (stored cluster results, answered Review owner
# payloads).  Historical replay read entries strip them before the payload
# re-enters contract validation, so replaying a legacy row keeps its decision.
# Retire this list once no live row still carries any of these keys.
# page_coverage：生长整页三块覆盖声明，生长改简单读法后退役（11-30）。
RETIRED_REPLAY_FACT_FIELDS = frozenset({"estimated_return_after_days", "page_coverage"})


def strip_retired_replay_fact_fields(node: Any) -> Any:
    """Deep-copy one replay payload without the retired contract fields.

    Read-side shim only: new observations never carry these keys because the
    contract no longer declares them, and stripped legacy values were all-null
    rules text, so dropping them cannot change a replayed decision.
    """

    if isinstance(node, dict):
        return {
            key: strip_retired_replay_fact_fields(value)
            for key, value in node.items()
            if key not in RETIRED_REPLAY_FACT_FIELDS
        }
    if isinstance(node, list):
        return [strip_retired_replay_fact_fields(value) for value in node]
    return node


class SemanticCandidateContractError(ValueError):
    """A technical candidate/shape failure; never a business Review."""

    def __init__(
        self,
        message: str,
        *,
        source_refs: Iterable[str] = (),
        retryable: bool = True,
        detail_zh: str = "",
    ) -> None:
        super().__init__(message)
        self.source_refs = tuple(
            dict.fromkeys(str(item) for item in source_refs if str(item))
        )
        self.retryable = retryable
        # 哪里不对的中文明细（原因码在 message 里不变）：读单交单时退回模型改用（#3668）。
        self.detail_zh = detail_zh


@dataclass(frozen=True)
class MaterializedSemanticCandidate:
    candidate_ref: str
    record_type: str
    business_purpose: str
    source_refs: tuple[str, ...]
    facts: dict[str, Any]
    field_evidence: tuple[dict[str, Any], ...]
    context_trace_refs: tuple[str, ...]
    uncertainties: tuple[dict[str, Any], ...]
    # 模型选定的正式对象：(事实路径, “领域:编号”)，编译时核对后落到同一行的编号字段。
    formal_refs: tuple[tuple[str, str], ...] = ()


def _empty_value(schema: dict[str, Any]) -> Any:
    schema_type = schema.get("type")
    if schema_type == "object":
        return {
            key: _empty_value(value)
            for key, value in (schema.get("properties") or {}).items()
        }
    if schema_type == "array":
        return []
    return None


def _coerce_fact_value(
    value: Any,
    field_schema: dict[str, Any],
) -> Any:
    """Apply only lossless, schema-directed shape coercions.

    This is deliberately small.  It accepts ordinary model variations such as
    ``"12"`` for an integer or one scalar for a list, but it never guesses a
    business enum, relation, unit or database target.
    """

    validator = Draft202012Validator(field_schema)
    if not list(validator.iter_errors(value)):
        return deepcopy(value)

    raw_types = field_schema.get("type")
    accepted_types = set(
        raw_types if isinstance(raw_types, list) else [raw_types]
    )
    candidate = value
    if "array" in accepted_types and not isinstance(value, (list, tuple)):
        candidate = [value]
    elif "string" in accepted_types and not isinstance(
        value, (dict, list, tuple, bool)
    ):
        candidate = str(value).strip()
    elif "integer" in accepted_types:
        text = str(value or "").strip().replace(",", "")
        if re.fullmatch(r"[+-]?\d+(?:\.0+)?", text):
            candidate = int(float(text))
    elif "number" in accepted_types:
        text = str(value or "").strip().replace(",", "")
        if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", text):
            candidate = float(text)
    elif "boolean" in accepted_types:
        normalized = str(value or "").strip().casefold()
        if normalized in {"true", "yes", "1", "是", "有"}:
            candidate = True
        elif normalized in {"false", "no", "0", "否", "无"}:
            candidate = False

    if "array" in accepted_types and isinstance(candidate, (list, tuple)):
        item_schema = field_schema.get("items")
        if isinstance(item_schema, dict):
            coerced_items = [
                _coerce_fact_value(item, item_schema) for item in candidate
            ]
            if all(
                not list(
                    Draft202012Validator(item_schema).iter_errors(item)
                )
                for item in coerced_items
            ):
                candidate = coerced_items

    if list(validator.iter_errors(candidate)):
        return value
    return deepcopy(candidate)


def _field_allowed_text(field_schema: dict[str, Any]) -> str:
    """Compact contract text for feedback: the legal enum or the legal types."""

    enum = field_schema.get("enum")
    if enum is not None:
        return "enum=" + "|".join(
            "null" if item is None else str(item) for item in enum
        )
    raw_type = field_schema.get("type")
    types = tuple(
        str(item) for item in (raw_type if isinstance(raw_type, list) else [raw_type])
        if item
    )
    if not types:
        return "type=any"
    text = "type=" + "|".join(types)
    if "array" in types:
        # An illegal list is usually one bad element: name the element
        # contract (its enum or type) so the model knows what each item
        # must satisfy without dumping the full schema.
        items = field_schema.get("items")
        if isinstance(items, dict) and items.get("type") != "object":
            item_enum = items.get("enum")
            if item_enum is not None:
                text += "; items=enum:" + "|".join(
                    "null" if value is None else str(value) for value in item_enum
                )
            else:
                raw_item_type = items.get("type")
                item_types = "|".join(
                    str(item)
                    for item in (
                        raw_item_type if isinstance(raw_item_type, list) else [raw_item_type]
                    )
                    if item
                )
                if item_types:
                    text += "; items=" + item_types
    return text


def _bounded_rejected_value(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 160 else text[:157] + "..."


def _validate_field_name(value: Any) -> str:
    field = str(value or "").strip()
    if not FIELD_NAME_RE.fullmatch(field):
        raise SemanticCandidateContractError(
            f"semantic_fact_field_invalid:{field}"
        )
    return field


# 明细行上除业务栏外的两样：行号、模型核到的正式对象。
ROW_META_KEYS = frozenset({"item_ref", "formal_refs"})


def is_row_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and isinstance(value[0], dict)


def candidate_rows(facts: dict[str, Any], collection: str | None = None) -> list[tuple[str, dict[str, Any]]]:
    """候选里的明细行（栏名, 行），按交上来的顺序。"""
    return [(name, row) for name, value in facts.items() if collection in (None, name) and is_row_list(value) for row in value]


def _object_collections(spec: RuntimeRecordSpec) -> dict[str, dict[str, Any]]:
    output: dict[str, dict[str, Any]] = {}
    for name, schema in (spec.facts_schema.get("properties") or {}).items():
        if (
            isinstance(schema, dict)
            and schema.get("type") == "array"
            and isinstance(schema.get("items"), dict)
            and schema["items"].get("type") == "object"
        ):
            output[str(name)] = schema
    return output


def _fill_row(
    target: dict[str, Any], values: dict[str, Any], *, schema: dict[str, Any], label: str, error_scope: str,
) -> None:
    """按登记的栏逐个落值；没登记的栏、转不成合法值的都明确报错，不悄悄丢。"""

    properties = schema.get("properties") or {}
    for field, raw in values.items():
        field_schema = properties.get(field)
        if not isinstance(field_schema, dict):
            raise SemanticCandidateContractError(
                f"semantic_fact_unmapped:{label}.{field}; "
                "map to an existing business field; supplementary information may use "
                "the existing notes field with its original name, value and source evidence; "
                "do not hide unmapped quantities, amounts, quality or inventory effects in notes"
            )
        value = _coerce_fact_value(raw, field_schema)
        if list(Draft202012Validator(field_schema).iter_errors(value)):
            raise SemanticCandidateContractError(
                f"semantic_fact_value_contract_invalid:{error_scope}.{field}; "
                f"rejected={_bounded_rejected_value(value)}; "
                f"allowed={_field_allowed_text(field_schema)}; "
                "该取值在无损类型转换和域正规化后仍不合法：请按原文改用列出的合法值"
                "（null 表示可留空）；原文无法支持任何合法值时保留证据并对该字段提出 "
                "uncertainty，不要为通过契约猜测取值"
            )
        target[field] = value


def _materialize_facts(
    *, spec: RuntimeRecordSpec, values: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, tuple[str, int]], tuple[dict[str, Any], ...], tuple[tuple[str, str], ...]]:
    facts = _empty_value(spec.facts_schema)
    collections = _object_collections(spec)
    _fill_row(facts, {field: value for field, value in values.items() if not is_row_list(value)},
              schema=spec.facts_schema, label=spec.record_type, error_scope=spec.record_type)
    item_index: dict[str, tuple[str, int]] = {}
    unplaced: list[dict[str, Any]] = []
    formal_refs: list[tuple[str, str]] = []
    for name, source_row in candidate_rows(values):
        if name not in collections:
            # 换过单据类型的明细：新类型只有一种明细就落进去，否则留疑问。
            if len(collections) != 1:
                unplaced.append({
                    "field": name, "kind": "other", "source_refs": [],
                    "detail": "模型行集合无法唯一对应现有正式业务明细；已保留原始来源并停止该行自动写入。",
                })
                continue
            name = next(iter(collections))
        row_schema = collections[name]["items"]
        row, index = _empty_value(row_schema), len(facts[name])
        _fill_row(row, {field: value for field, value in source_row.items() if field not in ROW_META_KEYS},
                  schema=row_schema, label=f"{spec.record_type}:{name}", error_scope=f"{spec.record_type}:{name}[{index}]")
        formal_refs.extend((f"{name}[{index}].{field}", ref) for field, ref in (source_row.get("formal_refs") or {}).items()
                           if field in source_row)
        facts[name].append(row)
        item_index[source_row["item_ref"]] = (name, index)
    if errors := list(Draft202012Validator(spec.facts_schema).iter_errors(facts)):
        raise SemanticCandidateContractError(f"semantic_typed_facts_invalid:{spec.record_type}:{errors[0].message}")
    return facts, item_index, tuple(unplaced), tuple(formal_refs)


def _materialize_evidence(
    *,
    spec: RuntimeRecordSpec,
    evidence_rows: list[dict[str, Any]],
    item_index: dict[str, tuple[str, int]],
) -> tuple[dict[str, Any], ...]:
    root_properties = spec.facts_schema.get("properties") or {}
    collections = _object_collections(spec)
    output: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in evidence_rows:
        source_ref = str(item.get("source_ref") or "").strip()
        try:
            field = _validate_field_name(item.get("field"))
        except SemanticCandidateContractError:
            continue
        item_ref = str(item.get("item_ref") or "").strip()
        if item_ref:
            if item_ref not in item_index:
                if field in root_properties and field not in collections:
                    field_path = field
                    item_position = None
                else:
                    continue
            else:
                collection, index = item_index[item_ref]
                row_schema = collections[collection]["items"]
                if field in (row_schema.get("properties") or {}):
                    field_path = f"{collection}[].{field}"
                    item_position = index
                elif field in root_properties and field not in collections:
                    # A value can be a registered batch/root fact while its
                    # visible proof sits in one concrete table row.
                    field_path = field
                    item_position = None
                else:
                    continue
        else:
            collection_matches = [
                collection
                for collection, collection_schema in collections.items()
                if field
                in (
                    collection_schema["items"].get("properties") or {}
                )
            ]
            if field in root_properties and field not in collections:
                field_path = field
                item_position = None
            elif len(collection_matches) == 1:
                # Some source evidence describes an aggregate/table region
                # rather than one specific row. Preserve that evidence at the
                # collection field path without inventing an item attribution.
                field_path = f"{collection_matches[0]}[].{field}"
                if field_path in spec.identity_fields and not (
                    spec.record_type == "sales_batch"
                    and field_path == "entries[].quantity"
                ):
                    continue
                item_position = None
            else:
                continue
        observation = {
            "source_ref": source_ref,
            "field": field_path,
            "item_index": item_position,
            "item_ref": item.get("item_ref"),
            "raw_value": item.get("raw_text"),
            "visible_text": item.get("visible_text"),
            "page_role": item.get("page_role") or item.get("medium"),
            "region": item.get("region"),
            "readability": item.get("readability"),
            "medium": item.get("medium"),
            "value_role": item.get("value_role"),
            "observed_numbers": list(item.get("observed_numbers") or []),
            "scope": item.get("scope"),
            "row_completeness": item.get("row_completeness"),
            "hand_marked": item.get("hand_marked"),
            "document_role": item.get("document_role"),
        }
        # Only identical materialized observations are redundant. Structured
        # roles, scope and marks must survive independently of array order.
        key = json.dumps(observation, sort_keys=True, ensure_ascii=False)
        if key in seen:
            continue
        seen.add(key)
        output.append(observation)
    return tuple(output)


def _materialize_uncertainties(
    *,
    spec: RuntimeRecordSpec,
    uncertainty_rows: list[dict[str, Any]],
    item_index: dict[str, tuple[str, int]],
) -> tuple[dict[str, Any], ...]:
    root_properties = spec.facts_schema.get("properties") or {}
    collections = _object_collections(spec)
    output: list[dict[str, Any]] = []
    for raw in uncertainty_rows:
        item = deepcopy(raw)
        item_ref = str(item.get("item_ref") or "").strip()
        raw_field = str(item.get("field") or "").strip()
        collection_path = COLLECTION_FIELD_PATH_RE.fullmatch(raw_field)
        if collection_path is not None and not item_ref:
            collection = collection_path.group("collection")
            field = collection_path.group("field")
            collection_schema = collections.get(collection)
            if (
                collection_schema is None
                or field
                not in (
                    collection_schema["items"].get("properties") or {}
                )
            ):
                item["field"] = raw_field
                item.pop("item_ref", None)
                output.append(item)
                continue
            # The prompt glossary exposes registered paths as
            # ``items[].field``.  Real models can reasonably echo that exact
            # aggregate path when the uncertainty applies to a whole table
            # column rather than one invented row.  Accept only a registered
            # collection/field pair and keep the canonical path unchanged.
            item["field"] = raw_field
            item.pop("item_ref", None)
            output.append(item)
            continue
        try:
            field = _validate_field_name(raw_field)
        except SemanticCandidateContractError:
            item["field"] = raw_field or "unmapped_source_fact"
            item.pop("item_ref", None)
            output.append(item)
            continue
        if item_ref:
            if item_ref not in item_index:
                matching_items = [
                    (collection, index)
                    for collection, index in item_index.values()
                    if field
                    in (
                        collections[collection]["items"].get("properties")
                        or {}
                    )
                ]
                if len(matching_items) != 1:
                    item["field"] = raw_field
                    item.pop("item_ref", None)
                    output.append(item)
                    continue
                collection, index = matching_items[0]
                item["field"] = f"{collection}[{index}].{field}"
                item.pop("item_ref", None)
                output.append(item)
                continue
            collection, index = item_index[item_ref]
            item["field"] = f"{collection}[{index}].{field}"
        else:
            collection_matches = [
                collection
                for collection, collection_schema in collections.items()
                if field
                in (
                    collection_schema["items"].get("properties") or {}
                )
            ]
            if field in collections:
                # A model may explicitly state that an entire registered row
                # collection is missing or unreadable. Preserve that bounded
                # uncertainty as the collection path instead of requiring an
                # invented item_ref merely to pass the contract.
                item["field"] = field
            elif field in root_properties:
                item["field"] = field
            elif len(collection_matches) == 1:
                item["field"] = f"{collection_matches[0]}[].{field}"
            else:
                item["field"] = raw_field
        item.pop("item_ref", None)
        output.append(item)
    return tuple(output)


def check_source_coverage(payload: dict[str, Any], *, allowed_source_refs: Iterable[str]) -> None:
    """本批每条来源恰好有一行交代，不多不少。"""

    listed = [str(item.get("source_ref") or "") for item in payload.get("source_coverage") or []]
    if duplicate := next((ref for ref in listed if listed.count(ref) > 1), None):
        raise SemanticCandidateContractError(f"semantic_source_coverage_duplicate:{duplicate}", source_refs=(duplicate,))
    expected = {str(ref) for ref in allowed_source_refs}
    missing, extra = sorted(expected - set(listed)), sorted(set(listed) - expected)
    if missing or extra:
        raise SemanticCandidateContractError(
            f"semantic_source_coverage_mismatch:missing={','.join(missing)};extra={','.join(extra)}",
            source_refs=(*missing, *extra),
        )


def materialize_semantic_candidate(
    raw: dict[str, Any], *, agent_name: str, allowed_source_refs: Iterable[str],
) -> MaterializedSemanticCandidate:
    candidate_ref = str(raw.get("candidate_ref") or "").strip()
    if not candidate_ref:
        raise SemanticCandidateContractError("semantic_candidate_ref_invalid:")
    record_type = str(raw.get("record_type") or "").strip()
    spec = get_runtime_record_spec(record_type, agent_name=agent_name)
    if spec is None:
        raise SemanticCandidateContractError(f"semantic_record_type_not_registered:{agent_name}:{record_type}")
    source_refs = tuple(dict.fromkeys(str(item).strip() for item in raw.get("source_refs") or [] if str(item).strip()))
    if not source_refs:
        raise SemanticCandidateContractError(f"semantic_candidate_sources_empty:{candidate_ref}")
    if out_of_scope := sorted(set(source_refs) - {str(ref) for ref in allowed_source_refs}):
        raise SemanticCandidateContractError(
            f"semantic_candidate_sources_out_of_scope:{candidate_ref}", source_refs=out_of_scope)
    values = raw.get("facts") or {}
    if (
        agent_name == "trade-ledger-agent"
        and record_type == "ignore"
        and any(item.get("field") == "business_direction" and item.get("kind") == "relation_ambiguous"
                for item in raw.get("uncertainties") or [])
    ):
        # 类型没定之前 ignore 没有业务行可填：只留方向疑问，不再造一条谁也答不了的缺行疑问。
        values = {field: value for field, value in values.items() if not is_row_list(value)}
    facts, item_index, unplaced, formal_refs = _materialize_facts(spec=spec, values=values)
    return MaterializedSemanticCandidate(
        candidate_ref=candidate_ref,
        record_type=record_type,
        business_purpose=str(raw.get("business_purpose") or "").strip(),
        source_refs=source_refs,
        facts=facts,
        field_evidence=_materialize_evidence(
            spec=spec, evidence_rows=list(raw.get("evidence") or []), item_index=item_index),
        context_trace_refs=(),
        uncertainties=(
            *_materialize_uncertainties(
                spec=spec, uncertainty_rows=list(raw.get("uncertainties") or []), item_index=item_index),
            *({**item, "source_refs": list(source_refs)} for item in unplaced),
        ),
        formal_refs=formal_refs,
    )
