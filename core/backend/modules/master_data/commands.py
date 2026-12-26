"""主数据的人工处理：先算出要做的几步，再写进 ERPNext，写完由写口按档名读回核对。

``plan_change`` 只读现状，算出要做的几步（零步表示已经是这个样子）；``apply_change`` 算完接着写，留一条处理记录。
同样的处理做第二次重新算出来零步，不写也不再留痕。

支持的处理：新建往来方 / 产品 / 单位，改往来方资料（改名、全称、别名、联系人、号码），改产品 / 单位，记住一个写法，
更正一个写法（改指、停用）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from . import lookup, writes
from .contracts import storage_timestamp
from .erpnext_commands import MANAGEMENT_REVIEW_ORIGIN, required_writer
from .matching import normalize_identity
from .name_types import target_key
from .policy import DEFAULT_POLICY, MasterDataPolicy
from .public import MasterDataError
from .source import master_source


@dataclass(frozen=True)
class MasterDataChange:
    kind: str
    values: Mapping[str, Any]
    reviewer: str
    review_note: str = ""


def _text(values: Mapping[str, Any], key: str, limit: int) -> str:
    return " ".join(str(values.get(key) or "").split())[:limit]


# ---------------------------------------------------------------- planners


def _plan_create(connection: Any, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    values = change.values
    domain = str(values.get("domain") or "").strip().casefold()
    name = _text(values, "canonical_name", 200)
    if domain not in {"party", "product", "unit"}:
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    if not name:
        raise MasterDataError("master_data_identity_invalid", "canonical name is required")
    if domain == "party":
        roles = list(dict.fromkeys(str(item).strip() for item in values.get("roles") or [] if str(item).strip()))
        if not roles:
            raise MasterDataError("master_data_role_required", name)
        legal = _text(values, "legal_name", 240)
        existing = [(row["id"], row["canonical_name"], row["status"]) for row in master_source(connection).parties()]
        same = sorted(int(row[0]) for row in existing if row[1] == name)
        if same:
            # 已有同名、在用的往来方且角色齐全：这次新建零变化。已停用的同名往来方照旧拒收。
            have = {row[0] for row in master_source(connection).party_role_keys(same[0])}
            if set(roles) <= have and next(row[2] for row in existing if int(row[0]) == same[0]) == "active":
                return {"ops": [], "entity": {"domain": "party", "id": same[0]}}
            raise MasterDataError("master_data_catalog_conflict", f"party:{name}")
        if any(normalize_identity(row[1]) == normalize_identity(name) for row in existing):
            raise MasterDataError("master_data_catalog_conflict", f"party:{name}")
        # identity_values：调用方已经归一好的号码（只用来查是不是已有的往来方）。
        identity_values = [str(item) for item in values.get("identity_values") or [] if str(item or "").strip()]
        for wording in dict.fromkeys(item for item in (name, legal) if item):
            found = lookup.resolve(connection, "party", wording, context={"identity_values": identity_values},
                                   policy=policy)
            if found.status not in {"new", "invalid"}:
                refs = [found.entity_id] if found.entity_id is not None else list(found.candidate_ids)
                raise MasterDataError("master_data_party_exists", f"reuse party:{refs} ({found.status}/{found.method})")
        return {"ops": [{"op": "create_party", "canonical_name": name, "legal_name": legal, "roles": roles}],
                "entity": {"domain": "party", "id": None}}
    if domain == "product":
        family = _text(values, "product_family", 80)
        extensions = writes.extension_values("products", values.get("extensions"), policy)
        rows = [dict(row) for row in master_source(connection).products()]
        same = [row for row in rows if row["canonical_name"] == name]
        if same and (same[0]["product_family"], same[0]["status"]) == (family, "active") and all(
                same[0][key] == value for key, value in extensions.items()):
            return {"ops": [], "entity": {"domain": "product", "id": int(same[0]["id"])}}
        if same or any(normalize_identity(row["canonical_name"]) == normalize_identity(name) for row in rows):
            raise MasterDataError("master_data_catalog_conflict", f"product:{name}")
        return {"ops": [{"op": "create_product", "canonical_name": name, "product_family": family,
                         "extensions": extensions}], "entity": {"domain": "product", "id": None}}
    code = _text(values, "code", 40)
    dimension = _text(values, "dimension", 40)
    if not code or not dimension:
        raise MasterDataError("master_data_identity_invalid", "unit requires code and dimension")
    factor = values.get("factor_to_base")
    factor_text = None if factor in (None, "") else str(factor)
    rows = [(row["id"], row["canonical_code"], row["display_name"], row["dimension"], row["factor_to_base"], row["status"])
            for row in master_source(connection).units()]
    same = [row for row in rows if row[1] == code]
    if same and (same[0][2], same[0][3], None if same[0][4] is None else str(same[0][4]), same[0][5]) == (
            name, dimension, factor_text, "active"):
        return {"ops": [], "entity": {"domain": "unit", "id": int(same[0][0])}}
    if same or any(row[1].casefold() == code.casefold() or normalize_identity(row[2]) == normalize_identity(name)
                   for row in rows):
        raise MasterDataError("master_data_catalog_conflict", f"unit:{code}")
    return {"ops": [{"op": "create_unit", "code": code, "display_name": name, "dimension": dimension,
                     "factor_to_base": factor_text}], "entity": {"domain": "unit", "id": None}}


def _plan_party_profile(connection: Any, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    """改往来方的简称、全称：旧简称和全称记成它的写法。"""

    party_id = int(change.values.get("party_id") or 0)
    party = writes.require_active(connection, "party", party_id)
    source = master_source(connection)
    canonical, legal = _text(change.values, "canonical_name", 200), _text(change.values, "legal_name", 240)
    if not canonical:
        raise MasterDataError("master_data_identity_invalid", "canonical name is required")
    wordings = {str(party["canonical_name"])} if canonical != party["canonical_name"] else set()
    if legal and legal != canonical:
        wordings.add(legal)
    wanted = {normalize_identity(item) for item in (canonical, legal) if item}
    for other in source.active_party_names():
        if int(other["id"]) != party_id and wanted & {
                normalize_identity(item) for item in (other["canonical_name"], other["legal_name"]) if item}:
            raise MasterDataError("master_data_catalog_conflict", "requested party name is owned by another active party")
    writes.party_alias_identity(connection, party_id=party_id, raw_text=canonical, canonical_name=canonical, policy=policy)
    ops: list[dict[str, Any]] = []
    if (party["canonical_name"], party["legal_name"]) != (canonical, legal):
        ops.append({"op": "update_party_names", "party_id": party_id, "canonical_name": canonical, "legal_name": legal})
    ops += [{"op": "remove_alias", "alias_id": int(row["id"])} for row in source.entity_aliases("party", party_id)
            if row["alias_status"] == "confirmed" and normalize_identity(row["alias_name"]) == normalize_identity(canonical)]
    for wording in sorted(wordings):
        if writes.party_alias_identity(connection, party_id=party_id, raw_text=wording, canonical_name=canonical,
                                       policy=policy)["action"] == "create_identity":
            ops.append({"op": "record_alias", "domain": "party", "raw_text": wording, "entity_id": party_id})
    return {"ops": ops, "entity": {"domain": "party", "id": party_id}, "label": canonical}


def _plan_update_entity(connection: Any, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    values = change.values
    domain = str(values.get("domain") or "")
    entity_id = int(values.get("entity_id") or 0)
    if domain not in {"product", "unit"}:
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    row = writes.require_active(connection, domain, entity_id)
    table = "products" if domain == "product" else "measurement_units"
    fields = {"product": ("canonical_name", "product_family"),
              "unit": ("display_name", "dimension", "factor_to_base")}[domain] + tuple(policy.extension_columns.get(table, ()))
    unknown = set(values) - {"domain", "entity_id", *fields}
    if unknown:
        raise MasterDataError("master_data_attribute_unknown", f"{domain}:{sorted(unknown)}")
    # 换算系数空着是“不换算”（None）；文字栏给了 None（统一更正入口清空一栏）就是清空成空字符串，不当成“None”这几个字。
    patch = {key: (None if values[key] in (None, "") and key == "factor_to_base" else str(values[key] or "").strip())
             for key in fields if key in values}
    current = {key: (None if row[key] is None else str(row[key])) for key in fields}
    patch = {key: value for key, value in patch.items() if value != current[key] and (value, current[key]) != ("", None)}
    name_key = fields[0]
    if not patch:
        return {"ops": [], "entity": {"domain": domain, "id": entity_id}}
    if name_key in patch:
        if not patch[name_key]:
            raise MasterDataError("master_data_identity_invalid", f"{domain} name is required")
        others = master_source(connection).products() if domain == "product" else master_source(connection).units()
        for other in others:
            if int(other["id"]) == entity_id:
                continue
            if normalize_identity(other[name_key]) == normalize_identity(patch[name_key]):
                raise MasterDataError("master_data_catalog_conflict", f"{domain}:{patch[name_key]}")
    ops: list[dict[str, Any]] = [{"op": "update_entity", "domain": domain, "entity_id": entity_id, "patch": patch}]
    if name_key in patch:
        # 改成的新名字原来记成了它的写法（比如改名再改回）：新名字已是正式名称，删掉那条写法；旧名字记成写法。
        ops += [{"op": "remove_alias", "alias_id": int(alias["id"])}
                for alias in master_source(connection).entity_aliases(domain, entity_id)
                if alias["alias_status"] == "confirmed"
                and normalize_identity(alias["alias_name"]) == normalize_identity(patch[name_key])]
        ops.append({"op": "record_alias", "domain": domain, "raw_text": str(row[name_key]), "entity_id": entity_id})
    return {"ops": ops, "entity": {"domain": domain, "id": entity_id},
            "label": patch.get("canonical_name", current.get("canonical_name"))}


def _plan_alias(connection: Any, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    values = change.values
    domain = str(values.get("domain") or "").strip().casefold()
    entity_id, raw_text = int(values.get("entity_id") or 0), _text(values, "alias_name", 240)
    decision = writes.remember_decision(connection, domain=domain, raw_text=raw_text, entity_id=entity_id, policy=policy)
    return {"ops": [] if decision == "noop" else [{"op": "record_alias", "domain": domain, "raw_text": raw_text,
                                                   "entity_id": entity_id}],
            "entity": {"domain": domain, "id": entity_id}}


def _plan_alias_correction(connection: Any, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    """改指一条写法，或不再认它（停用、有歧义都是从原生档撤掉那一行）。"""

    values = change.values
    alias_id = int(values.get("alias_id") or 0)
    row = master_source(connection).alias(alias_id)
    if row is None:
        raise MasterDataError("master_data_alias_missing", str(alias_id))
    domain, status = row["entity_type"], str(values.get("alias_status") or "confirmed")
    if status not in {"confirmed", "ambiguous", "deprecated"}:
        raise MasterDataError("master_data_alias_status_invalid", status)
    current = row["entity_id"] if row["entity_id"] is not None else row["entity_key"]
    target = values.get("entity_id", current)
    target = target_key(target) if domain in policy.name_types else int(target)
    entity = {"domain": domain, "id": target}
    if status != "confirmed":
        return {"ops": [{"op": "remove_alias", "alias_id": alias_id, "status": status}], "entity": entity,
                "label": row["alias_name"]}
    writes.require_active(connection, domain, target, policy=policy)
    if domain == "party" and policy.own_company_label(row["alias_name"]) is not None:
        raise MasterDataError("master_data_alias_names_own_company", row["alias_name"])
    writes.require_alias_identity(connection, domain, target, row["normalized_alias"], exclude_alias_id=alias_id,
                                  source_scope=row["source_scope"], policy=policy)
    return {"ops": [] if target == current else [{"op": "move_alias", "alias_id": alias_id, "entity_id": target}],
            "entity": entity, "label": row["alias_name"]}


_PLANNERS: dict[str, Callable[[Any, MasterDataChange, MasterDataPolicy], dict[str, Any]]] = {
    "create_entity": _plan_create,
    "party_profile": _plan_party_profile,
    "update_entity": _plan_update_entity,
    "record_alias": _plan_alias,
    "correct_alias": _plan_alias_correction,
}
_SOURCE_KIND = {
    "create_entity": "master_data_catalog",
    "party_profile": "business_parties",
    "update_entity": "master_data_catalog",
    "record_alias": "master_data_aliases",
    "correct_alias": "business_edit",
}


def plan_change(connection: Any, change: MasterDataChange, *, policy: MasterDataPolicy = DEFAULT_POLICY) -> dict[str, Any]:
    """只算不写：这次处理要做的几步（``ops``）和对象（``entity``）；不合规矩的在这里拒收。"""

    planner = _PLANNERS.get(change.kind)
    if planner is None:
        raise MasterDataError("master_data_change_kind_invalid", change.kind)
    if not change.reviewer.strip():
        raise MasterDataError("master_data_reviewer_required", change.kind)
    return planner(connection, change, policy)


def _execute(connection: Any, plan: Mapping[str, Any], policy: MasterDataPolicy) -> int | str | None:
    entity_id = plan["entity"]["id"]
    for op in plan["ops"]:
        kind = op["op"]
        if kind == "create_party":
            entity_id = writes.create_party(connection, canonical_name=op["canonical_name"], legal_name=op["legal_name"],
                                            roles=op["roles"])
        elif kind == "create_product":
            entity_id = writes.create_product(connection, canonical_name=op["canonical_name"],
                                              product_family=op["product_family"], extensions=op["extensions"], policy=policy)
        elif kind == "create_unit":
            entity_id = writes.create_unit(connection, code=op["code"], display_name=op["display_name"],
                                           dimension=op["dimension"], factor_to_base=op["factor_to_base"])
        elif kind == "update_party_names":
            writes.update_party_names(connection, party_id=op["party_id"], canonical_name=op["canonical_name"],
                                      legal_name=op["legal_name"])
        elif kind == "update_entity":
            writes.update_entity(connection, domain=op["domain"], entity_id=op["entity_id"], patch=op["patch"], policy=policy)
        elif kind == "remove_alias":
            writes.remove_alias(connection, op["alias_id"], op.get("status", "deprecated"))
        elif kind == "move_alias":
            writes.move_alias(connection, op["alias_id"], op["entity_id"])
        else:
            # 按计划直接记叫法（计划已按此刻的 ERPNext 核过身份；同批改名后的档按新名挂）。
            required_writer().record_alias(
                domain=op["domain"], entity_id=op["entity_id"], alias_name=str(op["raw_text"])[:240],
                normalized=policy.normalize_alias(op["domain"], op["raw_text"]), origin=MANAGEMENT_REVIEW_ORIGIN,
                confirmed_at=storage_timestamp())
    return entity_id


def apply_change(connection: Any, change: MasterDataChange, *, policy: MasterDataPolicy = DEFAULT_POLICY) -> tuple[Any, bool]:
    """算完接着写，返回（对象编号, 是否真写了）。写进去的由写口按档名读回逐条核（见 ``session_entry.run_standard_write``）。"""

    plan = plan_change(connection, change, policy=policy)
    native = required_writer()
    mark = native.checkpoint()
    entity_id = _execute(connection, plan, policy)
    if not native.wrote_since(mark):
        return entity_id, False  # 本来就是这个样子：零写入、不留处理记录
    writes.record_governance_action(
        connection, domain=plan["entity"]["domain"], entity_id=entity_id,
        label=str(plan.get("label") or change.values.get("canonical_name") or ""), source_kind=_SOURCE_KIND[change.kind],
        source_field="master_data_aliases" if change.kind == "correct_alias" else change.kind,
        reviewer=change.reviewer, review_note=change.review_note)
    return entity_id, True


__all__ = ["MasterDataChange", "apply_change", "plan_change"]
