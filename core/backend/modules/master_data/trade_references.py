"""单据认主档：读单选定的档名、答复给的编号或原文名称 → 唯一一张正式主档。

各企业共用；认不出、认出多个、角色对不上都报 ``TradeMasterDataError``，由读单或待审单交人。
名称归一、错字容忍和角色叫法取本企业已装的主数据规则。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import MASTER_DATA_AUTO_ALIASES_KEY, TradeMasterDataError

from . import lookup
from .installed import installed_master_data_policy
from .public import master_source, selected_master_records
from .session_entry import resolve, run_standard_read


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


_MASTER_DATA_RISK_FIELDS = {
    "party": "customer_name",
    "product": "product_name",
    "spec": "spec",
    "unit": "unit",
    "material": "item_name",
}


@dataclass(frozen=True)
class FormalReference:
    entity_id: int
    label: str
    source: str
    attributes: dict[str, Any]


_ENTITY_TABLES = {"party": "business_parties", "product": "products", "spec": "product_specs",
                  "unit": "measurement_units", "material": "material_items"}


async def master_row(db: AsyncSession, domain: str, entity_id: int) -> dict[str, Any] | None:
    """续办和历史单据带来的编号，经主档取数口核对原生档。"""
    row = await run_standard_read(
        db, lambda connection: master_source(connection).standard_resource(_ENTITY_TABLES[domain], int(entity_id)))
    return None if row is None else dict(row)


async def chosen_party(db: AsyncSession, code: Any, *, doctype: str = "Customer",
                        field: str = "customer_code") -> dict[str, Any] | None:
    """读单选定的客户、供应商（ERPNext 档名）的往来方记录；没选的给空，照旧按名字认（#4070）。"""
    code = _text(code)
    if not code:
        return None
    chosen = await selected_master_records(db, doctype, code, "party")
    if not chosen.get("party"):
        label = "客户" if doctype == "Customer" else "供应商"
        raise TradeMasterDataError(
            f"{label}档名 {code} 在 ERPNext {label}里没有，请重新查 {doctype} 选定",
            risk_code="master_data_ambiguous", field=field,
        )
    return chosen["party"]


async def assert_explicit_reference(
    db: AsyncSession,
    *,
    domain: str,
    entity_id: int,
    role: str = "",
    selected: dict[str, Any] | None = None,
) -> FormalReference:
    if domain not in _ENTITY_TABLES:
        raise TradeMasterDataError(f"unsupported trade master-data domain: {domain}")
    if domain == "party":
        # 一批多行可能跨过客户停用。每行以同一问的当前档核状态、名称和角色，不能复用批首状态。
        def read_party(connection):
            source = master_source(connection)
            current = source.entity("business_parties", entity_id)
            return current, not role or source.party_role(entity_id, role) is not None

        row, has_role = await run_standard_read(db, read_party)
    else:
        row = selected if selected is not None and selected["id"] == entity_id else await master_row(db, domain, entity_id)
    active = row is not None and (bool(row.get("is_active")) if domain == "material" else row.get("status") == "active")
    if not active:
        label = {"party": "正式主体", "product": "正式产品", "spec": "正式规格", "unit": "正式单位", "material": "正式物料"}[domain]
        raise TradeMasterDataError(f"{domain}:{entity_id} 不是有效{label}")
    if domain == "party":
        if not has_role:
            raise TradeMasterDataError(f"party:{entity_id} 不具备 {role} 角色")
        return FormalReference(entity_id, row["canonical_name"], "explicit_id", {"role": role})
    if domain == "product":
        return FormalReference(entity_id, row["canonical_name"], "explicit_id",
                               {"family": row.get("product_family"), "crystalType": row.get("crystal_type")})
    if domain == "spec":
        return FormalReference(entity_id, row["canonical_name"], "explicit_id",
                               {"familyKey": row.get("family_key"), "productId": row.get("product_id")})
    if domain == "unit":
        return FormalReference(entity_id, row["canonical_code"], "explicit_id", {"dimension": row.get("dimension")})
    return FormalReference(entity_id, row["canonical_name"], "explicit_id",
                           {"category": row.get("category"), "defaultUnit": row.get("default_unit")})


async def resolve_reference(
    db: AsyncSession,
    *,
    payload: dict[str, Any],
    domain: str,
    raw_text: str,
    explicit_id: Any = None,
    selected: dict[str, Any] | None = None,
    role: str = "",
    source_scope: str = "",
    required: bool = True,
    risk_field: str | None = None,
    identity_values: list[Any] | None = None,
) -> FormalReference | None:
    owner_field = risk_field or _MASTER_DATA_RISK_FIELDS.get(domain)
    identity_values = [value for value in identity_values or [] if _text(value)]
    if selected is not None and explicit_id in (None, ""):
        explicit_id = selected["id"]
    if explicit_id not in (None, ""):
        try:
            entity_id = int(explicit_id)
        except (TypeError, ValueError) as exc:
            raise TradeMasterDataError(f"{domain} 正式 ID 非法") from exc
        return await assert_explicit_reference(db, domain=domain, entity_id=entity_id, role=role, selected=selected)

    raw_text = _text(raw_text)
    if not raw_text and not identity_values:
        if required:
            raise TradeMasterDataError(
                f"缺少 {domain} 原文，无法建立正式引用",
                risk_code="master_data_ambiguous",
                field=owner_field,
            )
        return None
    resolution = await resolve(
        db,
        domain,
        raw_text,
        role=role or None,
        context={"source_scope": source_scope, "identity_values": identity_values},
    )
    entity_ids = set(resolution.candidate_ids)
    if len(entity_ids) > 1:
        raise TradeMasterDataError(
            (
                f"{domain} 原文“{raw_text}”与收货电话认出的正式主体不一致"
                if resolution.method == "phone_name_conflict"
                else f"{domain} 原文“{raw_text}”命中多个正式对象"
            ),
            risk_code="master_data_ambiguous",
            field=owner_field,
        )
    if (
        required
        and domain == "party"
        and role
        and not entity_ids
        and resolution.status == "new"
    ):
        # A formal contact never closes a party reference, but it does tell
        # which formal party the wording names when that party lacks the role.
        resolution = await resolve(
            db,
            domain,
            raw_text,
            role=role,
            context={
                "source_scope": source_scope,
                "allow_contact": True,
                "identity_values": identity_values,
            },
        )
        if resolution.status != "role_missing":
            resolution = lookup.Resolution(status="new", domain=domain, raw_text=raw_text)
        entity_ids = set(resolution.candidate_ids)
    if len(entity_ids) == 1:
        entity_id = next(iter(entity_ids))
        if resolution.status == "role_missing" and resolution.entity_id == entity_id:
            if not required:
                return None
            # 名字就是某个正式主体，只是角色对不上：把真实身份告诉模型，
            # 让它按该主体的实际角色重新判断业务类型，而不是当成陌生名字。
            role_labels = installed_master_data_policy().role_labels_zh
            raise TradeMasterDataError(
                f"party 原文“{raw_text}”是正式主体“{resolution.label}”的名称、已确认别名或正式联系人，"
                f"但该主体没有 {role_labels.get(role, role)} 角色（现有角色："
                f"{'、'.join(role_labels.get(item, item) for item in resolution.roles) or '无'}）；"
                "请按该主体的实际角色重新核对业务类型",
                risk_code="master_data_ambiguous",
                field=owner_field,
            )
        if resolution.entity_id == entity_id:
            note_auto_alias(payload, resolution)
        return await assert_explicit_reference(
            db,
            domain=domain,
            entity_id=entity_id,
            role=role,
        )
    if required:
        raise TradeMasterDataError(
            f"{domain} 原文“{raw_text}”尚未闭合到正式主数据",
            risk_code="master_data_ambiguous",
            field=owner_field,
        )
    return None


def note_auto_alias(payload: Any, resolution: lookup.Resolution) -> None:
    """Carry a near-name resolution to the Owner that remembers it after writing."""

    entry = resolution.remember_entry()
    if entry is None or not isinstance(payload, dict):
        return
    entries = payload.setdefault(MASTER_DATA_AUTO_ALIASES_KEY, [])
    if isinstance(entries, list) and entry not in entries:
        entries.append(entry)


__all__ = [
    "FormalReference", "MASTER_DATA_AUTO_ALIASES_KEY", "TradeMasterDataError", "assert_explicit_reference",
    "chosen_party", "master_row", "note_auto_alias", "resolve_reference",
]
