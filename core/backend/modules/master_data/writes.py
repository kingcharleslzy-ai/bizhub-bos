"""主数据标准表的写入原语：只在调用方的事务里写，不提交、不留痕。

每个函数都是“同样的事做第二次零变化”：已存在且一样就返回 ``noop``。留痕（处理记录）
由上层命令统一写。客户特有的规则经 :class:`MasterDataPolicy` 进来。

查现状一律经取数口（``master_source``）；到写的那一步交原生写口（``erpnext_commands``，直接生成
ERPNext 原生动作）。老库表一行不写：不在原生写口里跑（没经 ``run_standard_write``）就报错停下。
"""

from __future__ import annotations

from typing import Any, Iterable

from .contracts import storage_timestamp
from .erpnext_commands import MANAGEMENT_REVIEW_ORIGIN, required_writer
from .matching import normalize_identity
from .name_types import catalog_rows, scope_key, scopes_overlap, target_key
from .policy import DEFAULT_POLICY, MasterDataPolicy
from .public import MasterDataError
from .source import master_source

_ENTITY_TABLES = {"party": "business_parties", "product": "products", "unit": "measurement_units"}


def entity_row(connection: Any, domain: str, entity_id: int | str, *,
               policy: MasterDataPolicy = DEFAULT_POLICY) -> dict[str, Any] | None:
    if domain in policy.name_types:
        declaration = policy.name_types[domain]
        key = target_key(entity_id)
        return next((row for row in catalog_rows(connection, domain, declaration) if row["id"] == key), None)
    table = _ENTITY_TABLES.get(domain)
    if table is None:
        if domain in policy.extra_entity_rows:
            return policy.extra_entity_rows[domain](connection, int(entity_id))
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    return master_source(connection).entity(table, int(entity_id))


def require_active(connection: Any, domain: str, entity_id: int | str, *,
                   policy: MasterDataPolicy = DEFAULT_POLICY) -> dict[str, Any]:
    row = entity_row(connection, domain, entity_id, policy=policy)
    if row is None:
        raise MasterDataError("master_data_resource_missing", f"{domain}:{entity_id}")
    if row["status"] != "active":
        raise MasterDataError("master_data_resource_inactive", f"{domain}:{entity_id}")
    return row


def require_alias_identity(connection: Any, entity_type: str, entity_id: int | str, normalized: str,
                           *, exclude_alias_id: int | None = None, source_scope: str = "",
                           policy: MasterDataPolicy = DEFAULT_POLICY) -> list[dict[str, Any]]:
    rows = master_source(connection).aliases_named(entity_type, normalized)
    declaration = policy.name_types.get(entity_type)
    if declaration:
        require_active(connection, entity_type, entity_id, policy=policy)
        scope = scope_key(source_scope, declaration)
        for other in catalog_rows(connection, entity_type, declaration):
            if other["status"] == "active" and other["id"] != entity_id and policy.normalize_alias(entity_type, other["canonical_name"]) == normalized:
                raise MasterDataError("master_data_alias_owned_by_other", f"{entity_type}:{normalized}")
        rows = [row for row in rows if scopes_overlap(row["source_scope"], scope)]
    others = [row for row in rows if row["id"] != exclude_alias_id and row["alias_status"] == "confirmed"
              and (row["entity_id"] if row["entity_id"] is not None else row["entity_key"]) != entity_id]
    if others:
        raise MasterDataError("master_data_alias_owned_by_other", f"{entity_type}:{normalized}")
    return rows


def record_alias(connection: Any, *, domain: str, entity_id: int, raw_text: str, origin: str = MANAGEMENT_REVIEW_ORIGIN,
                 source_scope: str = "", policy: MasterDataPolicy = DEFAULT_POLICY) -> int | None:
    """记住一个已确认的写法。已经是它的正式名或写法时零变化，返回 None；指向别人、是本公司名称时拒收。"""

    raw_text = str(raw_text or "").strip()[:240]
    if remember_decision(connection, domain=domain, raw_text=raw_text, entity_id=entity_id, policy=policy) == "noop":
        return None
    return required_writer().record_alias(
        domain=domain, entity_id=int(entity_id), alias_name=raw_text, normalized=policy.normalize_alias(domain, raw_text),
        origin=origin, source_scope=source_scope, confirmed_at=storage_timestamp())


def remove_alias(connection: Any, alias_id: int, status: str = "deprecated") -> None:
    """一条写法不再认：叫法只有“已确认”一种（有就是确认了），停用或有歧义就从原生档撤掉那一行。"""

    row = master_source(connection).alias(int(alias_id))
    if row is not None:
        required_writer().remove_alias(row, note=(f"叫法“{row['alias_name']}”改成有歧义，不再认这一家" if status == "ambiguous" else ""))


def move_alias(connection: Any, alias_id: int, entity_id: int | str) -> None:
    """一条别名改指另一个对象（合并、目录收口时用）。"""

    native = required_writer()
    row = master_source(connection).alias(int(alias_id))
    if row is None:
        raise MasterDataError("master_data_alias_missing", str(alias_id))
    native.move_alias(row, entity_id)


def party_wording_free(connection: Any, *, party_id: int, alias_name: str,
                       policy: MasterDataPolicy = DEFAULT_POLICY) -> tuple[str, list[dict[str, Any]]]:
    """这个写法能不能当往来方 ``party_id`` 的叫法：不是本公司名、不是别家的正式名／全称（已并进本方的旧名除外）、
    不是别家已确认的叫法。返回归一写法和本方已有的同写法叫法。"""

    if policy.own_company_label(alias_name) is not None:
        raise MasterDataError("master_data_alias_names_own_company", alias_name)
    normalized = normalize_identity(alias_name)
    if not normalized:
        raise MasterDataError("master_data_alias_text_required", "party")
    for other in master_source(connection).parties():
        if int(other["id"]) == int(party_id):
            continue
        names = {normalize_identity(value) for value in (other["canonical_name"], other["legal_name"]) if str(value or "").strip()}
        if normalized not in names:
            continue
        redirect = other["status"] == "deprecated" and other["successor_party_id"] is not None and int(
            other["successor_party_id"]) == int(party_id)
        if not redirect:
            raise MasterDataError("master_data_alias_is_other_canonical", alias_name)
    rows = [row for row in master_source(connection).aliases_named("party", normalized) if row["alias_status"] == "confirmed"]
    if any(int(row["entity_id"]) != int(party_id) for row in rows):
        raise MasterDataError("master_data_alias_owned_by_other", alias_name)
    return normalized, rows


def party_alias_identity(
    connection: Any,
    *,
    party_id: int,
    raw_text: str,
    canonical_name: str | None = None,
    policy: MasterDataPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """一个往来方写法的唯一结论：正式名与别名共用一个身份空间。

    来源范围只是出处，不能为同一个往来方再造一行；已停用且明确合并到本方的旧名可以
    转指本方，其余撞到别的往来方一律拒收。
    """

    party = require_active(connection, "party", party_id)
    alias_name = str(raw_text or "").strip()[:200]
    normalized, rows = party_wording_free(connection, party_id=party_id, alias_name=alias_name, policy=policy)
    canonical = str(canonical_name if canonical_name is not None else party["canonical_name"]).strip()
    if normalized == normalize_identity(canonical):
        return {"action": "canonical_identity_noop", "party_id": int(party_id), "normalized_alias": normalized, "alias_id": None}
    if rows:
        return {"action": "existing_identity_noop", "party_id": int(party_id), "normalized_alias": normalized,
                "alias_id": int(rows[0]["id"])}
    return {"action": "create_identity", "party_id": int(party_id), "normalized_alias": normalized, "alias_id": None}


def remember_decision(connection: Any, *, domain: str, raw_text: str, entity_id: int,
                      policy: MasterDataPolicy = DEFAULT_POLICY) -> str:
    """只读：记住这个写法是零变化（``noop``）还是要新记（``create``）；指向别人时拒收。"""

    if domain not in _ENTITY_TABLES and domain not in policy.extra_alias_entity_types:
        raise MasterDataError("master_data_alias_entity_type_invalid", domain)
    if not raw_text:
        raise MasterDataError("master_data_alias_text_required", domain)
    if domain in _ENTITY_TABLES:
        require_active(connection, domain, entity_id)
    if domain == "party":
        identity = party_alias_identity(connection, party_id=entity_id, raw_text=raw_text, policy=policy)
        return "create" if identity["action"] == "create_identity" else "noop"
    rows = require_alias_identity(connection, domain, entity_id, policy.normalize_alias(domain, raw_text), policy=policy)
    return "noop" if rows else "create"


def ensure_role(connection: Any, *, party_id: int, role_key: str) -> bool:
    """往来方角色的唯一写入原语：已有返回 False，新增返回 True。"""

    role_key = str(role_key or "").strip()
    if not role_key:
        raise MasterDataError("master_data_role_required", str(party_id))
    if master_source(connection).party_role(int(party_id), role_key) is not None:
        return False
    required_writer().ensure_role(int(party_id), role_key)
    return True


def upsert_contact(connection: Any, *, party_id: int, contact_name: str, contact_role: str = "") -> str:
    name = str(contact_name or "").strip()[:120]
    if not name:
        raise MasterDataError("master_data_contact_name_required", str(party_id))
    normalized = normalize_identity(name)
    role = str(contact_role or "").strip()[:80]
    row = next((item for item in master_source(connection).party_contacts(int(party_id))
                if item["normalized_name"] == normalized), None)
    native = required_writer()
    if row is None:
        native.insert_contact(int(party_id), name, normalized, role)
        return "insert"
    if (row["contact_name"], row["contact_role"], row["status"]) == (name, role, "active"):
        return "noop"
    native.update_contact(row, name=name, role=role, status="active")
    return "update"


_STATUSES = ("active", "deprecated")


_UNCHANGED: Any = object()


def update_contact(
    connection: Any, contact_id: int, *, contact_name: Any = _UNCHANGED, contact_role: Any = _UNCHANGED,
    status: Any = _UNCHANGED,
) -> dict[str, Any]:
    """改一个联系人的姓名、职务或停用；返回改前的样子。同名联系人在同一往来方下只有一个。

    没给的栏不动；给了空值（None 或空字符串，统一更正入口清空一栏就是 None）就是清空这一栏。"""

    row = master_source(connection).contact(int(contact_id))
    if row is None:
        raise MasterDataError("master_data_contact_missing", str(contact_id))
    name = row["contact_name"] if contact_name is _UNCHANGED else str(contact_name or "").strip()[:120]
    if not name:
        raise MasterDataError("master_data_contact_name_required", str(row["party_id"]))
    role = row["contact_role"] if contact_role is _UNCHANGED else str(contact_role or "").strip()[:80]
    new_status = row["status"] if status is _UNCHANGED else str(status or "")
    if new_status not in _STATUSES:
        raise MasterDataError("master_data_status_invalid", new_status)
    normalized = normalize_identity(name)
    if normalized != row["normalized_name"] and any(
            item["normalized_name"] == normalized and int(item["id"]) != int(contact_id)
            for item in master_source(connection).party_contacts(int(row["party_id"]))):
        raise MasterDataError("master_data_contact_exists", name)
    if (name, role, new_status) != (row["contact_name"], row["contact_role"], row["status"]):
        required_writer().update_contact(row, name=name, role=role, status=new_status)
    return row


def update_identifier(
    connection: Any, identifier_id: int, *, party_id: Any = None, status: Any = None,
) -> dict[str, Any]:
    """把一个号码改归另一个往来方，或停用 / 恢复它；返回改前的样子。"""

    row = master_source(connection).identifier(int(identifier_id))
    if row is None:
        raise MasterDataError("master_data_identifier_missing", str(identifier_id))
    owner = int(row["party_id"]) if party_id is None else int(party_id)
    new_status = row["status"] if status is None else str(status)
    if new_status not in _STATUSES:
        raise MasterDataError("master_data_status_invalid", new_status)
    if owner != int(row["party_id"]):
        require_active(connection, "party", owner)
    if (owner, new_status) != (int(row["party_id"]), row["status"]):
        native = required_writer()
        if row["status"] == "active":
            native.retire_identifier(row)
        if new_status == "active":
            native.upsert_identifier(owner, row["identifier_type"], row["display_value"], row["normalized_value"])
    return row


def extension_values(table: str, extensions: Any, policy: MasterDataPolicy = DEFAULT_POLICY) -> dict[str, Any]:
    """客户扩展列的取值：只收策略里为这张表声明过的列。"""

    values = dict(extensions or {})
    unknown = set(values) - set(policy.extension_columns.get(table, ()))
    if unknown:
        raise MasterDataError("master_data_attribute_unknown", f"{table}:{sorted(unknown)}")
    return values


def create_product(
    connection: Any, *, canonical_name: str, product_family: str = "", extensions: Any = None,
    policy: MasterDataPolicy = DEFAULT_POLICY,
) -> int:
    extra = extension_values("products", extensions, policy)
    return required_writer().create_product(canonical_name=canonical_name, product_family=product_family, extensions=extra)


def create_unit(
    connection: Any, *, code: str, display_name: str, dimension: str, factor_to_base: Any = None,
) -> int:
    return required_writer().create_unit(code=code, display_name=display_name, dimension=dimension, factor_to_base=factor_to_base)


_UPDATABLE_FIELDS = {"product": ("canonical_name", "product_family"), "unit": ("display_name", "dimension", "factor_to_base")}


def update_entity(
    connection: Any, *, domain: str, entity_id: int, patch: Any, policy: MasterDataPolicy = DEFAULT_POLICY,
) -> str:
    """改产品 / 单位的资料列（含客户扩展列）；一样就零变化。"""

    fields = _UPDATABLE_FIELDS.get(domain)
    if fields is None:
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    table = _ENTITY_TABLES[domain]
    values = dict(patch or {})
    extension_values(table, {key: value for key, value in values.items() if key not in fields}, policy)
    if "factor_to_base" in values and values["factor_to_base"] not in (None, ""):
        values["factor_to_base"] = str(values["factor_to_base"])
    row = entity_row(connection, domain, entity_id)
    if row is None:
        raise MasterDataError("master_data_resource_missing", f"{domain}:{entity_id}")
    changed = {key: value for key, value in values.items()
               if (None if row[key] is None else str(row[key])) != (None if value is None else str(value))}
    if not changed:
        return "noop"
    native = required_writer()
    (native.update_product if domain == "product" else native.update_unit)(int(entity_id), row, changed)
    return "update"


def deprecate_entity(connection: Any, *, domain: str, entity_id: int) -> str:
    """停用一个产品 / 单位（往来方的停用走合并）。"""

    if domain not in _UPDATABLE_FIELDS:
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    row = entity_row(connection, domain, entity_id)
    if row is None:
        raise MasterDataError("master_data_resource_missing", f"{domain}:{entity_id}")
    if row["status"] == "deprecated":
        return "noop"
    required_writer().deprecate(domain, int(entity_id), row)
    return "update"


def create_party(
    connection: Any, *, canonical_name: str, legal_name: str = "", roles: Iterable[str] = (),
) -> int:
    return required_writer().create_party(canonical_name=canonical_name, legal_name=legal_name, roles=roles)


def update_party_names(connection: Any, *, party_id: int, canonical_name: str, legal_name: str) -> str:
    row = require_active(connection, "party", party_id)
    if (row["canonical_name"], row["legal_name"]) == (canonical_name, legal_name):
        return "noop"
    required_writer().update_party_names(int(party_id), row, canonical_name=canonical_name, legal_name=legal_name)
    return "update"


def merge_party_plan(
    connection: Any, *, source_party_id: int, target_party_id: int, remember_source_as_alias: bool,
) -> dict[str, Any]:
    """只读：往来方合并在主数据里要做的几件事（别名、联系人、角色）。"""

    source = require_active(connection, "party", source_party_id)
    target = require_active(connection, "party", target_party_id)
    if int(source["id"]) == int(target["id"]):
        raise MasterDataError("master_data_merge_same_party", str(source_party_id))
    normalized_source = normalize_identity(source["canonical_name"])
    if remember_source_as_alias and any(
        row["alias_status"] == "confirmed" and int(row["entity_id"]) not in (int(source["id"]), int(target["id"]))
        for row in master_source(connection).aliases_named("party", normalized_source)
    ):
        raise MasterDataError("master_data_alias_owned_by_other", "source name is a third party's alias")
    source_of = master_source(connection)
    target_contacts = {row["normalized_name"] for row in source_of.party_contacts(int(target["id"]))}
    contact_moves = [
        {"id": int(row["id"]), "normalized_name": row["normalized_name"],
         "action": "deprecate_duplicate" if row["normalized_name"] in target_contacts else "move"}
        for row in source_of.party_contacts(int(source["id"]))
    ]
    alias_moves = [
        {"id": int(row["id"]), "action": "deprecate" if (not remember_source_as_alias
                                                         and row["normalized_alias"] == normalized_source) else "move"}
        for row in source_of.entity_aliases("party", int(source["id"]))
    ]
    source_roles = sorted(row[0] for row in source_of.party_role_keys(int(source["id"])))
    target_roles = {row[0] for row in source_of.party_role_keys(int(target["id"]))}
    return {
        "source": {"id": int(source["id"]), "canonical_name": source["canonical_name"]},
        "target": {"id": int(target["id"]), "canonical_name": target["canonical_name"]},
        "remember_source_as_alias": bool(remember_source_as_alias),
        "alias_moves": alias_moves,
        "contact_moves": contact_moves,
        "roles_added": [role for role in source_roles if role not in target_roles],
    }


def merge_party_master_data(connection: Any, plan: dict[str, Any]) -> None:
    """按合并计划改主数据（ERPNext 原生合并）：别名、联系人改到新往来方，补角色，旧往来方停用并指向新的；
    要记住旧名时把旧正式名记成新往来方的别名。号码留在旧往来方。"""

    required_writer().merge_party(plan)


def record_governance_action(connection: Any, *, domain: str, entity_id: int | str, label: str, source_kind: str,
                             source_field: str, reviewer: str, review_note: str = "") -> None:
    """一次主数据处理的经过：在那张原生档的时间线上记一条评论（改了什么、谁、为什么）。"""

    required_writer().governance(domain=domain, entity_id=entity_id, label=label, source_kind=source_kind,
                                 source_field=source_field, reviewer=reviewer, review_note=review_note)


__all__ = [
    "create_party",
    "create_product",
    "create_unit",
    "deprecate_entity",
    "ensure_role",
    "entity_row",
    "extension_values",
    "merge_party_master_data",
    "merge_party_plan",
    "move_alias",
    "party_alias_identity",
    "party_wording_free",
    "record_alias",
    "record_governance_action",
    "remember_decision",
    "remove_alias",
    "require_active",
    "require_alias_identity",
    "required_writer",
    "update_contact",
    "update_entity",
    "update_identifier",
    "update_party_names",
    "upsert_contact",
]
