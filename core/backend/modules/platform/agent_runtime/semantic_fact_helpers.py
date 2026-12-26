"""Shared semantic fact payload helpers used by semantic compilers and policies.

自 refactor-backlog compiler 拆分 ③ 自客户模块 semantic_normalization 同名
helper 原样下沉（函数体逐字不变，仅去前导下划线改为公开名）。平台层共享
helper：不含客户名、客户路径或客户规则；不得反向导入客户模块或总 compiler。
"""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import re
from typing import Any
import unicodedata

from .business_agent_registry import get_runtime_record_spec
from .business_agent_semantic_contract import _materialize_facts, _object_collections, candidate_rows

SERVER_CONTEXT_BINDING_ORIGIN = "server_deterministic"

__all__ = [
    "BLOCK_COUNT_WITH_UNIT_RE",
    "MASTER_DATA_NAME_FIELD_DOMAINS",
    "MASTER_ID_FIELD_NAME_FIELDS",
    "PARTY_NAME_FIELD_ROLES",
    "PARTY_ROLE_BY_FIELD_TOKEN",
    "SERVER_CONTEXT_BINDING_ORIGIN",
    "TARGETED_IDENTITY_BLIND_REGION",
    "VISIBLE_NUMBER_TOKEN_RE",
    "append_semantic_root_note",
    "candidate_with_facts",
    "fact_text",
    "row_texts",
    "bind_model_formal_refs",
    "has_image_source",
    "normalized_party_identity",
    "normalized_party_source_text",
    "normalized_source_identifier",
    "party_alias_canonical_map_from_tool_bundle",
    "party_texts_same_formal_party",
    "semantic_collection_values",
    "semantic_text_value",
]


# The one field-name table for master-data name fields: the trading role a
# party name field names, or "" when the field names a party without a
# trading role (logistics, money flow, issuing never make a buyer or seller).
PARTY_NAME_FIELD_ROLES: dict[str, str] = {
    **dict.fromkeys(
        ("customer_name", "customer_legal_name", "buyer_name", "buyer_legal_name"),
        "customer",
    ),
    **dict.fromkeys(
        ("supplier", "supplier_name", "supplier_legal_name", "seller_name", "seller_legal_name"),
        "supplier",
    ),
    # 外发加工单的 vendor 是加工方（与 vendor_party_id 按 processor 解析一致）。
    **dict.fromkeys(("processor_name", "vendor_name"), "processor"),
    **dict.fromkeys(
        (
            "company_name",
            "consignee_name",
            "consignor_name",
            "issuer_legal_name",
            "legal_name",
            "party_name",
            "payee_name",
            "payer_name",
            "recipient_company",
            "recipient_name",
            "shipper_name",
        ),
        "",
    ),
}
MASTER_DATA_NAME_FIELD_DOMAINS: dict[str, str] = {
    **dict.fromkeys(PARTY_NAME_FIELD_ROLES, "party"),
    **dict.fromkeys(("spec", "target_spec_text"), "spec"),
    **dict.fromkeys(("unit", "quantity_unit"), "unit"),
}
# ``customer_party_id`` / ``vendor_party_id`` -> role, from the same table.
PARTY_ROLE_BY_FIELD_TOKEN: dict[str, str] = {
    field.split("_", 1)[0]: role
    for field, role in PARTY_NAME_FIELD_ROLES.items()
    if role
}
# 正式编号字段 <- 同一行里写它名称的字段：模型选定的正式对象、人工答复补的编号都按这张表落位。
MASTER_ID_FIELD_NAME_FIELDS: dict[tuple[str, str], tuple[str, ...]] = {
    ("party", "customer_party_id"): ("customer_name",),
    ("party", "supplier_party_id"): ("supplier_name", "supplier"),
    ("party", "processor_party_id"): ("processor_name",),
    ("party", "vendor_party_id"): ("vendor_name",),
    ("product", "product_id"): ("product_name", "item_name"),
    ("spec", "product_spec_id"): ("spec",),
    ("unit", "quantity_unit_id"): ("unit",),
    ("material", "material_item_id"): ("item_name",),
    ("platinum_event_item", "platinum_event_item_id"): ("item_code",),
}
MODEL_FORMAL_REF_RE = re.compile(r"^(?P<domain>[a-z_]+):(?P<id>\d+)$")
_ROW_FIELD_PATH_RE = re.compile(r"(\w+)\[(\d+)\]\.(\w+)")


def bind_model_formal_refs(
    payload: dict[str, Any], formal_refs: Any, *, tool_bundle: dict[str, Any] | None,
    owner_schema: dict[str, Any], source_refs: Any, formal_context: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """核对模型选的批次、炉次确在这条来源查到的关联候选里，再填入同一行的关联栏；不在就留疑问。"""

    offered = [
        (item, result)
        for result in (tool_bundle or {}).get("results") or []
        if isinstance(result, dict) and result.get("capability") == "find_owner_linkage_candidates"
        and result.get("source_ref") in source_refs
        for row in result.get("rows") or [] if isinstance(row, dict)
        for nested in (row.get("matches", {}).get("crystal") or {}).values() if isinstance(nested, list)
        for item in nested if isinstance(item, dict) and item.get("formal_ref")
    ]
    uncertainties: list[dict[str, Any]] = []
    for path, reference in formal_refs:
        collection, index, source_field = _ROW_FIELD_PATH_RE.fullmatch(path).groups()
        rows = payload.get(collection) or []
        row = rows[int(index)] if int(index) < len(rows) else {}
        relation_field, _, relation_name = reference.partition(":")
        properties = ((owner_schema.get("properties") or {}).get(collection) or {}).get("items", {}).get("properties") or {}
        source_value = normalized_source_identifier(row.get(source_field))
        matched = next((result for item, result in offered
                        if source_value and item["formal_ref"] == reference
                        and normalized_source_identifier(item.get(source_field)) == source_value), None)
        if matched is not None and (properties.get(relation_field) or {}).get("x-bizhub-formal-ref") == source_field:
            row[relation_field] = relation_name
            if matched not in formal_context:
                formal_context.append(matched)
            continue
        uncertainties.append({
            "kind": "relation_ambiguous", "field": path, "item_ref": None,
            "source_refs": list(source_refs), "observed_value": {"formal_ref": reference},
            "detail": f"选的正式对象 {reference} 不在这条来源查到的候选里，或这一项没有对应的正式编号，请确认是哪一个。",
        })
    return uncertainties


def has_image_source(source: dict[str, Any]) -> bool:
    return bool(source.get("image_local_path") or source.get("image_paths"))


def semantic_collection_values(candidate: dict[str, Any], collection: str) -> list[dict[str, Any]]:
    """某一种明细按正式格式补空、转型后的行。"""
    spec = get_runtime_record_spec(str(candidate.get("record_type") or ""))
    if spec is None or collection not in _object_collections(spec):
        return []
    rows = (candidate.get("facts") or {}).get(collection) or []
    return _materialize_facts(spec=spec, values={collection: rows})[0][collection]


def normalized_party_identity(value: Any) -> str:
    return re.sub(
        r"[\s()（）·,，.。]+",
        "",
        unicodedata.normalize("NFKC", str(value or "")).casefold(),
    )


def normalized_party_source_text(value: Any) -> str:
    return re.sub(
        r"\s+",
        "",
        unicodedata.normalize("NFKC", str(value or "")).casefold(),
    )


def party_texts_same_formal_party(
    primary: Any,
    blind: Any,
    alias_canonical_map: dict[str, int] | None,
) -> bool | None:
    """Fold two party wordings to party ids through the confirmed wording map.

    Returns ``True`` when both wordings name one formal party (equal party
    id) and ``False`` when they name two different parties.  ``None`` means
    at least one wording is unknown to the formal tables, so the caller keeps
    its own comparison instead of guessing.
    """

    if not alias_canonical_map:
        return None
    primary_party = alias_canonical_map.get(normalized_party_source_text(primary))
    blind_party = alias_canonical_map.get(normalized_party_source_text(blind))
    if primary_party is None or blind_party is None:
        return None
    return primary_party == blind_party


def party_alias_canonical_map_from_tool_bundle(
    tool_bundle: dict[str, Any] | None,
) -> dict[str, int] | None:
    """Read the server-loaded alias fold attached to one tool bundle."""

    if not isinstance(tool_bundle, dict):
        return None
    mapping = tool_bundle.get("party_alias_canonical_map")
    return mapping if isinstance(mapping, dict) else None


def normalized_source_identifier(value: Any) -> str:
    return "".join(str(value or "").strip().upper().split()).replace("#", "")


def fact_text(facts: dict[str, Any], field: str) -> str:
    """这一栏写的文字；没写、写空或不是文字都算没有。"""
    value = facts.get(field)
    return value.strip() if isinstance(value, str) else ""


def row_texts(facts: dict[str, Any]) -> list[str]:
    """单头或一行各栏写的文字，按交上来的顺序；多值栏逐个取，不含下面的明细行。"""
    return [item.strip() for field, value in facts.items() if field != "item_ref"
            for item in (value if isinstance(value, list) else [value]) if isinstance(item, str) and item.strip()]


def append_semantic_root_note(candidate: dict[str, Any], note: str) -> None:
    facts = candidate.setdefault("facts", {})
    if "notes" not in facts:
        facts["notes"] = note
        return
    current = facts["notes"]
    if isinstance(current, (bool, int, float)):
        return  # 备注栏交了非文字的值，不借补备注把它洗成文字。
    values = [*(current if isinstance(current, list) else [current]), note]
    facts["notes"] = "；".join(dict.fromkeys(text for value in values if (text := str(value or "").strip())))


BLOCK_COUNT_WITH_UNIT_RE = re.compile(r"(?<!\d)(\d+)\s*块(?![A-Za-z])")

TARGETED_IDENTITY_BLIND_REGION = "server_targeted_identity_blind_read"

VISIBLE_NUMBER_TOKEN_RE = re.compile(
    r"(?<![\d.])([0-9]+(?:[.,][0-9]+)?)(?![\d.])"
)


def semantic_text_value(facts: dict[str, Any], field: str) -> str:
    return str(facts.get(field) or "").strip()


def candidate_with_facts(candidate: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    """换一份 facts；挂在已不在的行上的证据、疑问一起去掉。"""
    item_refs = {"", *(row["item_ref"] for _, row in candidate_rows(facts))}
    output = deepcopy({**candidate, "facts": facts})
    for field in ("evidence", "uncertainties"):
        output[field] = [item for item in output.get(field) or [] if str(item.get("item_ref") or "") in item_refs]
    return output


def _normalize_semantic_metadata_evidence(
    candidate: dict[str, Any],
) -> None:
    """Keep candidate-level classification evidence in a registered fact.

    ``business_purpose`` belongs to the lightweight candidate envelope, not
    to an Owner facts schema.  Terra can still point at source text that
    explains that classification.  When the selected record type has the
    canonical root ``notes`` fact, preserve the visible text there and retarget
    the evidence path.  Record types without that explicit fact continue to
    fail closed instead of gaining an invented writer field.
    """

    spec = get_runtime_record_spec(str(candidate.get("record_type") or ""))
    root_properties = (
        spec.facts_schema.get("properties") or {}
        if spec is not None
        else {}
    )
    if "notes" not in root_properties:
        return
    for evidence in candidate.get("evidence") or []:
        if (
            not isinstance(evidence, dict)
            or evidence.get("field") != "business_purpose"
            or str(evidence.get("item_ref") or "").strip()
        ):
            continue
        visible_text = str(
            evidence.get("visible_text")
            or evidence.get("raw_text")
            or ""
        ).strip()
        if visible_text:
            append_semantic_root_note(candidate, visible_text)
        evidence["field"] = "notes"

# 税率的正式口径：0 到 1 的小数。下面的归一化按它收，读单交命令时也照它核（同一处说法）。
TAX_RATE_FIELD = "tax_rate"
TAX_RATE_FORMAT_ZH = "税率写成 0 到 1 的小数（13% 写 0.13）"


def tax_rate_format_issues(facts: Any, path: str = "") -> list[str]:
    """交上来的 facts 里，没带单位、却不在 0 到 1 之间的税率（到归一化那一步会被拦下转人工）。"""
    found: list[str] = []
    if isinstance(facts, dict):
        for key, value in facts.items():
            where = f"{path}/{key}" if path else str(key)
            if key == TAX_RATE_FIELD and isinstance(value, (int, float)) and not isinstance(value, bool) \
                    and not Decimal("0") < Decimal(str(value)) <= Decimal("1"):
                found.append(f"字段 {where} 是 {value}：{TAX_RATE_FORMAT_ZH}")
            else:
                found.extend(tax_rate_format_issues(value, where))
    elif isinstance(facts, list):
        for index, value in enumerate(facts):
            found.extend(tax_rate_format_issues(value, f"{path}/{index}"))
    return found


def _normalize_semantic_tax_rate_units(candidate: dict[str, Any]) -> None:
    """税率只收 0 到 1 的小数；别的写法置空并留疑问，不猜是不是百分数。"""

    facts = candidate.get("facts") or {}
    uncertainties = candidate.setdefault("uncertainties", [])
    for item_ref, row in [(None, facts), *((row["item_ref"], row) for _, row in candidate_rows(facts))]:
        value = row.get(TAX_RATE_FIELD)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        if Decimal("0") < Decimal(str(value)) <= Decimal("1"):
            row[TAX_RATE_FIELD] = float(value)
            continue
        row[TAX_RATE_FIELD] = None
        if not any(item.get("field") == TAX_RATE_FIELD and str(item.get("item_ref") or "") == str(item_ref or "")
                   for item in uncertainties):
            uncertainties.append({
                "field": TAX_RATE_FIELD, "item_ref": item_ref, "kind": "other",
                "detail": f"税率 {value} 无法安全归一化到 0 到 1 的正式小数口径。",
                "source_refs": list(candidate.get("source_refs") or []),
            })
