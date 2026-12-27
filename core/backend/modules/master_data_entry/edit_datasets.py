"""通用主数据入口登记的更正数据集：物料（新建）、计量单位（改、停用、新增），
往来方（改名、合并、加写法），写法（改指、作废）、联系人、号码（改、停用）。

写法、联系人、号码这一行按负责方同一个取数口读（ERPNext 原生档，编号是那边的），
写也交同一个负责方，读写两头是同一份。

计量单位、物料品目是通用主数据（不分企业）：统一更正入口和页面都按这一份登记，
全部交通用主数据负责方（``backend.modules.master_data``）——新增走 ``stage_entity``（同名在用且属性一致的零写入，
冲突拒收），改走 ``update_entity``，停用走 ``deprecate_entity``，每次都留主数据处理记录。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import is_preview_only
from backend.modules.master_data.public import (
    MasterDataError,
    remember_previewed_row,
    commands,
    installed_master_data_policy,
    SourceRowReader,
    master_source,
    merge_unit_into,
    normalize_identity,
    run_standard_read,
    run_standard_write,
    stage_entity,
    writes,
)
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec, EditDatasetContribution, RowNow, _impact

from .governance import apply_business_party_merge, preview_business_party_merge

_FIELDS = frozenset({"display_name", "dimension", "factor_to_base"})
_MERGE_FIELD = "merge_into"
_LABELS = {"display_name": "名称", "dimension": "量纲", "factor_to_base": "换算系数", "canonical_code": "代码",
           "status": "状态", _MERGE_FIELD: "并进单位"}


async def _edit_unit(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> RowNow | None:
    unknown = set(patch) - _FIELDS - {"status", _MERGE_FIELD}
    if unknown:
        raise BusinessEditError(f"单位不能改这些字段：{sorted(unknown)}")
    if _MERGE_FIELD in patch:
        # 单位合并或挪身份：并进另一个原生单位（编号、老编号、叫法跟过去，用到它的货品和单据都改成那个单位）。
        if len(patch) != 1:
            raise BusinessEditError("单位合并要单独交，不和别的改动一起")
        try:
            await merge_unit_into(db, unit_id=int(row_id), target=str(patch[_MERGE_FIELD] or ""),
                                  reviewer=actor, note=reason)
        except MasterDataError as exc:
            raise BusinessEditError(f"单位合并被主数据拒收：{exc.message}", code=exc.code) from exc
        if is_preview_only():
            return None
        # 写口已按单位名核过：并掉的没了、编号挂到了留下的那个；“并进单位”不是单位档上的栏，回复里给留下的那个的名称。
        row = await run_standard_read(db, lambda connection: writes.entity_row(connection, "unit", row_id))
        return RowNow(int(row_id), {"display_name": row["display_name"]}) if row else None
    status = patch.get("status")
    if status not in (None, "active", "deprecated"):
        raise BusinessEditError("单位状态只能是 使用中 / 停用")
    policy = installed_master_data_policy()

    def work(connection) -> None:
        row = writes.entity_row(connection, "unit", row_id)
        if row is None:
            raise BusinessEditError("单位不存在")
        values = {key: value for key, value in patch.items() if key != "status"}
        if values:
            change = commands.MasterDataChange("update_entity", {"domain": "unit", "entity_id": int(row_id), **values},
                                               actor, reason)
            commands.apply_change(connection, change, policy=policy)
        if status is not None and status != row["status"]:
            if status == "active":
                raise BusinessEditError("停用的单位不能在这里恢复")
            writes.deprecate_entity(connection, domain="unit", entity_id=int(row_id))
            writes.record_governance_action(
                connection, domain="unit", entity_id=int(row_id), label=str(row.get("display_name") or ""),
                source_kind="business_edit", source_field="status", reviewer=actor, review_note=reason,
            )

    try:
        await run_standard_write(db, work)
    except MasterDataError as exc:
        raise BusinessEditError(f"单位更正被主数据拒收：{exc.message}", code=exc.code) from exc


async def _create_unit(db: AsyncSession, values: dict[str, Any], *, reason: str, actor: str) -> int:
    """新增一个规范单位：名称、代码、量纲必填，换算系数可空（不同量纲之间不换算）。"""

    name = " ".join(str(values.get("display_name") or "").split())
    code = " ".join(str(values.get("canonical_code") or "").split())
    dimension = " ".join(str(values.get("dimension") or "").split())
    if not (name and code and dimension):
        raise BusinessEditError("新增单位要填名称、代码、量纲")
    attributes: dict[str, Any] = {"canonicalCode": code, "dimension": dimension}
    if values.get("factor_to_base") not in (None, ""):
        attributes["factorToBase"] = values["factor_to_base"]
    try:
        entity_id, created = await stage_entity(db, domain="unit", canonical_name=name, attributes=attributes,
                                                reviewer=actor, review_note=reason)
    except (MasterDataError, ValueError) as exc:
        raise BusinessEditError(f"新增单位被主数据拒收：{exc}") from exc
    if created:
        # 预演只算不存，账本里还读不到这个单位；不记下来，预览每次都报“写后回读不一致”，单位一直建不了（#5087）。
        remember_previewed_row("measurement_units", entity_id, {
            "id": int(entity_id), "display_name": name, "canonical_code": code, "dimension": dimension,
            "factor_to_base": attributes.get("factorToBase"), "status": "active"})
    return int(entity_id)


_MATERIAL_FIELDS = ("canonical_name", "default_unit", "category")


async def _owner_run(db: AsyncSession, work, *, what: str) -> Any:
    try:
        return await run_standard_write(db, work)
    except MasterDataError as exc:
        raise BusinessEditError(f"{what}更正被主数据拒收：{exc.message}", code=exc.code) from exc


# 往来方、物料、产品的已确认写法（用“、”连起来）：只能加新写法，停用写法改那条写法的状态（master_data_aliases）。
# 三种共用这一份，企业层的产品也用它（#4875：原来往来方那份只在企业层，通用版加不了）。
# 为什么要能加（12-07 #3717、12-09 #3668）：读单照原件写叫法，认名只认名称或已确认写法一字不差，没登记就拦成主数据不唯一。
ALIAS_FIELD = "alias_names"
ALIAS_SEP = "、"


def _alias_names(connection, domain: str, entity_id: int) -> list[str]:
    return [row["alias_name"] for row in master_source(connection).entity_aliases(domain, int(entity_id))
            if row["alias_status"] == "confirmed"]


def alias_values(domain: str):
    async def read(db: AsyncSession, row: dict[str, Any]) -> dict[str, Any]:
        names = await run_standard_read(db, lambda connection: _alias_names(connection, domain, int(row["id"])))
        return {ALIAS_FIELD: ALIAS_SEP.join(names)}

    return read


def _record_aliases(connection, domain: str, entity_id: int, wanted: list[str], *, actor: str, reason: str,
                    apply: bool = True) -> None:
    """``apply=False`` 只让主数据先算一遍（撞了别家的写法照样拒收），不写。"""
    current, policy = _alias_names(connection, domain, entity_id), installed_master_data_policy()
    for name in dict.fromkeys(wanted):
        if name not in current:
            change = commands.MasterDataChange(
                "record_alias", {"domain": domain, "entity_id": int(entity_id), "alias_name": name}, actor, reason)
            (commands.apply_change if apply else commands.plan_change)(connection, change, policy=policy)


async def edit_aliases(db: AsyncSession, domain: str, row_id: int, patch: dict[str, Any], *, reason: str, actor: str,
                       apply: bool = True) -> None:
    if set(patch) != {ALIAS_FIELD}:
        raise BusinessEditError("加写法时不能同时改别的资料，分两次做")

    def work(connection) -> None:
        current = _alias_names(connection, domain, int(row_id))
        existing, text = ALIAS_SEP.join(current), str(patch[ALIAS_FIELD] or "").strip()
        kept = current if text == existing or existing and text.startswith(existing + ALIAS_SEP) else []
        added = [name.strip() for name in text[len(existing) if kept else 0:].split(ALIAS_SEP) if name.strip()]
        if set(current) - {*kept, *added}:
            raise BusinessEditError("这里只能加写法：照读到的现有写法原样写在前面，后接“、新写法”；停用写法改那条写法的状态")
        _record_aliases(connection, domain, int(row_id), added, actor=actor, reason=reason, apply=apply)

    if apply:
        await _owner_run(db, work, what="写法")
    else:
        await run_standard_read(db, work)


async def check_aliases(domain: str, db: AsyncSession, row_id: Any, patch: dict[str, Any]) -> list[Any]:
    """加写法先让主数据算一遍：撞了别家的写法、删了已有写法预览就拦。"""

    try:
        await edit_aliases(db, domain, row_id, patch, actor="preview", reason="preview", apply=False)
    except BusinessEditError as exc:
        return [_impact("block", "party_alias_invalid", str(exc))]
    except MasterDataError as exc:
        return [_impact("block", exc.code, f"写法被主数据拒收：{exc.message}")]
    return [_impact("warn", "party_alias_added", "以后消息里这些写法都认成这一" + ("家" if domain == "party" else "个"))]


async def add_party_alias(db: AsyncSession, *, doctype: str, name: str, wording: str, reason: str, actor: str) -> None:
    """按账本里的客户、供应商档名给那一家登记一种叫法（值班台核清办公文件是哪一家后用）。"""

    def work(connection) -> None:
        party_id = master_source(connection).party_id_of(doctype, name)
        if party_id is None:
            raise BusinessEditError(f"账上没有这一家：{name}")
        _record_aliases(connection, "party", party_id, [wording], actor=actor, reason=reason)

    await _owner_run(db, work, what="写法")


async def _edit_material(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> None:
    await edit_aliases(db, "material", row_id, patch, reason=reason, actor=actor)


# 合并往来方：把这一家并到“接替方”那一家（单据改指、写法联系人搬过去、这一家停用，旧名记成写法）。
MERGE_FIELD = "successor_party_id"
_MERGE_ERRORS = {
    "source and target parties must differ": "不能并到自己",
    "party canonical reference is missing or inactive": "要合并的两家必须都存在且在用",
    "source canonical name is already owned by a third party alias": "这一家的名字已经是第三家的写法，先处理那条写法再合并",
    "party references changed after preview; refresh before applying": "预览后单据有变化，请重新预览",
}


def _merge_refs(row_id: int, patch: dict[str, Any]) -> tuple[str, str]:
    try:
        target = int(patch[MERGE_FIELD])
    except (TypeError, ValueError) as exc:
        raise BusinessEditError("合并到哪一家要填往来方编号") from exc
    return f"party:{int(row_id)}", f"party:{target}"


async def _party_numbers(db: AsyncSession, docs: dict[str, str]) -> set[int]:
    """这几张客户、供应商档现在是哪个往来方编号：没正式编号的按档名算，改了名就变；合并时也可能才发正式号。"""
    return await run_standard_read(db, lambda connection: {
        number for kind, name in docs.items() if (number := master_source(connection).party_id_of(kind, name)) is not None})


async def _merge_party(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> RowNow | None:
    if set(patch) != {MERGE_FIELD}:
        raise BusinessEditError("合并往来方时不能同时改别的资料，分两次做")
    source, target = _merge_refs(row_id, patch)
    try:
        gone, kept = await run_standard_read(db, lambda connection: [
            master_source(connection).party_names(int(ref.removeprefix("party:"))) for ref in (source, target)])
        preview = await preview_business_party_merge(db, source_canonical_ref=source, target_canonical_ref=target)
        await apply_business_party_merge(
            db, source_canonical_ref=source, target_canonical_ref=target, preview_token=preview["previewToken"],
            reviewer=actor, review_note=reason, commit=False,
        )
    except (ValueError, RuntimeError) as exc:
        raise BusinessEditError(f"合并被拒收：{_MERGE_ERRORS.get(str(exc), str(exc))}") from exc
    if is_preview_only():
        return None
    now = await _party_numbers(db, kept)
    if len(now) != 1 or await _party_numbers(db, gone) - now:
        raise MasterDataError("master_data_erpnext_readback_drift", "并掉的那家还在，或留下的那家认不出", committed=True)
    return RowNow(now.pop(), {"canonical_name": preview["targetCanonicalLabel"]})


async def _edit_party(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> RowNow | None:
    if MERGE_FIELD in patch:
        return await _merge_party(db, row_id, patch, reason=reason, actor=actor)
    if ALIAS_FIELD in patch:
        await edit_aliases(db, "party", row_id, patch, reason=reason, actor=actor)
        return
    unknown = set(patch) - {"canonical_name", "legal_name"}
    if unknown:
        raise BusinessEditError(f"往来方只能改简称和全称：{sorted(unknown)}")

    def work(connection) -> dict[str, str]:
        party = writes.entity_row(connection, "party", row_id)
        if party is None:
            raise BusinessEditError("往来方不存在")
        change = commands.MasterDataChange("party_profile", {
            "party_id": int(row_id),
            "canonical_name": patch.get("canonical_name", party["canonical_name"]),
            "legal_name": patch.get("legal_name", party["legal_name"]),
        }, actor, reason)
        docs = master_source(connection).party_names(int(row_id))
        commands.apply_change(connection, change, policy=installed_master_data_policy())
        return docs

    docs = await _owner_run(db, work, what="往来方")
    if is_preview_only() or not patch.get("canonical_name"):
        return None
    now = await _party_numbers(db, dict.fromkeys(docs, patch["canonical_name"]))
    return RowNow(now.pop(), patch) if len(now) == 1 else None


_COUNT_LABELS = {"salesOrders": "销售单", "salesPayments": "收款", "procurements": "采购", "coatingOrders": "镀膜单"}


async def _check_party(db: AsyncSession, row_id: Any, _original: Any, patch: dict[str, Any]) -> list[Any]:
    """合并往来方的预览：先用合并负责方算一遍，把要改指的单据和要搬的资料说清楚；算不过就拦下。"""

    if ALIAS_FIELD in patch:
        return await check_aliases("party", db, row_id, patch)
    if MERGE_FIELD not in patch:
        return []
    if set(patch) != {MERGE_FIELD}:
        return [_impact("block", "party_merge_mixed", "合并往来方时不能同时改别的资料，分两次做")]
    try:
        source, target = _merge_refs(row_id, patch)
        preview = await preview_business_party_merge(db, source_canonical_ref=source,
                                                     target_canonical_ref=target)
    except BusinessEditError as exc:
        return [_impact("block", "party_merge_invalid", str(exc))]
    except ValueError as exc:
        return [_impact("block", "party_merge_refused", _MERGE_ERRORS.get(str(exc), str(exc)))]
    counts = "、".join(f"{_COUNT_LABELS.get(key, key)} {value} 条"
                      for key, value in preview["referenceCounts"].items() if value) or "没有单据"
    moves = f"写法 {preview['aliasCount']} 条、联系人 {len(preview['contactMoves'])} 个"
    roles = "、".join(preview["rolesAdded"])
    return [
        _impact("warn", "party_merge_documents",
                f"“{preview['sourceCanonicalLabel']}”名下的{counts}改指到“{preview['targetCanonicalLabel']}”，金额和数量不变"),
        _impact("warn", "party_merge_master_data",
                f"{moves}搬到“{preview['targetCanonicalLabel']}”" + (f"，补上角色：{roles}" if roles else "")
                + f"；“{preview['sourceCanonicalLabel']}”停用，旧名记成“{preview['targetCanonicalLabel']}”的写法"),
        _impact("warn", "party_merge_irreversible", "合并做完不能在页面上撤回；税号电话留在旧的那家，需要再逐个改归属"),
    ]


async def _create_material(db: AsyncSession, values: dict[str, Any], *, reason: str, actor: str) -> int:
    """新建一个物料品目：已有一模一样、在用的同名物料认作同一个（零写入）；写法相近的已有物料由写入方拒收。"""

    name = str(values.get("canonical_name") or "").strip()
    try:
        entity_id, _created = await stage_entity(
            db, domain="material", canonical_name=name, reviewer=actor, review_note=reason,
            attributes={"defaultUnit": str(values.get("default_unit") or "").strip(),
                        "category": str(values.get("category") or "").strip()},
        )
    except (MasterDataError, ValueError) as exc:
        raise BusinessEditError(f"新建物料被拒收：{exc}", code="material_create_rejected") from exc
    return int(entity_id)


async def _edit_alias(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> RowNow | None:
    unknown = set(patch) - {"alias_status", "entity_id"}
    if unknown:
        raise BusinessEditError(f"写法只能改状态和指向：{sorted(unknown)}")
    policy = installed_master_data_policy()

    def work(connection) -> dict[str, Any] | None:
        row = master_source(connection).alias(int(row_id))
        change = commands.MasterDataChange("correct_alias", {"alias_id": int(row_id), **patch}, actor, reason)
        commands.apply_change(connection, change, policy=policy)
        return row

    row = await _owner_run(db, work, what="写法")
    if row is None or is_preview_only():
        return None
    if patch.get("alias_status") == "deprecated":
        return RowNow()
    if "entity_id" not in patch:
        return None
    # 写法的行号由“种类＋挂在哪一家＋归一写法”算出，改指另一家后跟着变。
    target = patch["entity_id"]

    def moved(connection) -> Any:
        return next((item["id"] for item in master_source(connection).aliases_named(row["entity_type"], row["normalized_alias"])
                     if target in (item["entity_id"], item["entity_key"]) and item["source_scope"] == row["source_scope"]),
                    None)

    new_id = await run_standard_read(db, moved)
    return None if new_id is None else RowNow(new_id, patch)


async def _void_alias(db: AsyncSession, row_id: int, *, reason: str, actor: str) -> None:
    """作废一条写法＝不再认它（从原生档撤掉那一行，处理经过记在那一家的档上）。"""
    await _edit_alias(db, row_id, {"alias_status": "deprecated"}, reason=reason, actor=actor)


async def _edit_contact(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> None:
    unknown = set(patch) - {"contact_name", "contact_role", "status"}
    if unknown:
        raise BusinessEditError(f"联系人只能改姓名、职务和状态：{sorted(unknown)}")

    def work(connection) -> None:
        before = writes.update_contact(connection, int(row_id), **patch)
        writes.record_governance_action(
            connection, domain="party", entity_id=int(before["party_id"]), label={**before, **patch}["contact_name"],
            source_kind="business_edit", source_field="business_contacts", reviewer=actor, review_note=reason,
        )

    await _owner_run(db, work, what="联系人")


async def _edit_identifier(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> RowNow | None:
    unknown = set(patch) - {"party_id", "status"}
    if unknown:
        raise BusinessEditError(f"号码只能改归属和状态：{sorted(unknown)}")

    def work(connection) -> dict[str, Any]:
        before = writes.update_identifier(connection, int(row_id), **patch)
        after = {**before, **patch}
        writes.record_governance_action(
            connection, domain="party", entity_id=int(after["party_id"]), label=after["display_value"],
            source_kind="business_edit", source_field="business_party_identifiers", reviewer=actor, review_note=reason,
        )
        return after

    after = await _owner_run(db, work, what="号码")
    if is_preview_only():
        return None
    if after["status"] != "active":
        return RowNow()
    now = await run_standard_read(db, lambda connection: next(
        (row["id"] for row in master_source(connection).party_identifiers(int(after["party_id"]))
         if all(row[key] == after[key] for key in ("identifier_type", "normalized_value"))), None))
    return None if now is None else RowNow(now, patch)


async def _create_contact(db: AsyncSession, values: dict[str, Any], *, reason: str, actor: str) -> int:
    """给一家往来方加一个联系人；同名的已经在了就认作已有（零写入）。"""

    party_id = int(values.get("party_id") or 0)
    name = " ".join(str(values.get("contact_name") or "").split())
    role = " ".join(str(values.get("contact_role") or "").split())
    if not (party_id and name):
        raise BusinessEditError("加联系人要填往来方编号和姓名")

    def find(connection) -> dict[str, Any] | None:
        wanted = normalize_identity(name)
        return next((row for row in master_source(connection).party_contacts(party_id)
                     if row["normalized_name"] == wanted), None)

    def work(connection) -> None:
        if writes.entity_row(connection, "party", party_id) is None:
            raise BusinessEditError("往来方不存在")
        if find(connection) is not None:
            return
        writes.upsert_contact(connection, party_id=party_id, contact_name=name, contact_role=role)
        writes.record_governance_action(
            connection, domain="party", entity_id=party_id, label=name, source_kind="business_edit",
            source_field="business_contacts", reviewer=actor, review_note=reason,
        )

    await _owner_run(db, work, what="联系人")
    if is_preview_only():
        found = await run_standard_read(db, find)
        if found is not None:
            return int(found["id"])
        remember_previewed_row("business_contacts", -1, {"id": -1, "party_id": party_id, "contact_name": name,
                                                        "contact_role": role, "status": "active"})
        return -1
    found = await run_standard_read(db, find)
    if found is None:
        raise BusinessEditError("联系人写后回读不到")
    return int(found["id"])


_STATUS_LABELS = {"status": "状态"}
_DEPRECATE_HINT = "停用就是把 status 改成 deprecated"


def edit_datasets() -> EditDatasetContribution:
    return EditDatasetContribution(
        module_id="master_data_entry",
        specs=(
            DatasetSpec(
                key="business_parties",
                rows=SourceRowReader(
                    table_name="business_parties", header_name="BusinessParty", read_values=alias_values("party"),
                    field_kinds={"id": "int", "canonical_name": "text", "legal_name": "text", "status": "text",
                                 MERGE_FIELD: "int", "created_at": "datetime", "updated_at": "datetime"},
                ),
                row_prefix="party",
                allowed_fields=frozenset({"canonical_name", "legal_name", MERGE_FIELD, ALIAS_FIELD}),
                field_kinds={"canonical_name": "text", "legal_name": "text", MERGE_FIELD: "int", ALIAS_FIELD: "names"},
                risk_label="改往来方的名称，单据和报表上显示的名字跟着变；旧名记成它的写法。合并时这一家停用。",
                label_zh="往来方",
                field_labels_zh={"canonical_name": "简称", "legal_name": "全称", MERGE_FIELD: "合并到（往来方编号）",
                                 ALIAS_FIELD: "写法"},
                owner_edit=_edit_party, check=_check_party,
                agent_hint=f"合并到另一家 patch {{{MERGE_FIELD}: 那一家的编号}}；加写法 patch {{\"{ALIAS_FIELD}\": 现有写法后接“{ALIAS_SEP}新写法”}}",
                write_permissions=("operations.write",),
            ),
            DatasetSpec(
                key="material_items",
                rows=SourceRowReader(
                    table_name="material_items",
                    header_name="MaterialItem",
                    read_values=alias_values("material"),
                    field_kinds={
                        "id": "int", "canonical_name": "text", "default_unit": "text", "category": "text",
                        "status": "text", "created_at": "datetime", "updated_at": "datetime",
                    },
                ),
                row_prefix="material",
                allowed_fields=frozenset({*_MATERIAL_FIELDS, ALIAS_FIELD}),
                create_fields=frozenset(_MATERIAL_FIELDS),
                required_fields=frozenset({"canonical_name"}),
                field_kinds={"canonical_name": "text", "default_unit": "text", "category": "text", ALIAS_FIELD: "names"},
                risk_label="新建一个物料品目，之后采购、领用里写这个名字就认得它；加写法后消息里这个写法也认成它。",
                label_zh="物料",
                field_labels_zh={"canonical_name": "名称", "default_unit": "默认单位", "category": "分类",
                                 ALIAS_FIELD: "写法"},
                owner_create=_create_material,
                owner_edit=_edit_material,
                agent_hint="新建只在所有者明说要新建这个品目时用；名称照所有者说的写，默认单位写这种东西平常怎么数（如 支、千克）。"
                           f"加写法 patch {{\"{ALIAS_FIELD}\": 现有写法后接“{ALIAS_SEP}新写法”}}（没有写法就直接写新写法）",
                write_permissions=("operations.write",),
            ),
            DatasetSpec(
                key="measurement_units",
                rows=SourceRowReader(
                    table_name="measurement_units",
                    header_name="MeasurementUnit",
                    field_kinds={
                        "id": "int", "display_name": "text", "canonical_code": "text", "dimension": "text",
                        "factor_to_base": "number", "status": "text", "created_at": "datetime", "updated_at": "datetime",
                    },
                ),
                row_prefix="unit",
                allowed_fields=_FIELDS | {"status", "canonical_code", _MERGE_FIELD},
                field_kinds={"display_name": "text", "dimension": "text", "factor_to_base": "number", "status": "text",
                             "canonical_code": "text", _MERGE_FIELD: "text"},
                risk_label="改单位的名称或换算，按这个单位记的数量换算会跟着变；新增的单位以后读单、记账都认得出。",
                label_zh="计量单位",
                field_labels_zh=_LABELS,
                owner_edit=_edit_unit,
                owner_create=_create_unit,
                create_fields=frozenset({"display_name", "canonical_code", "dimension", "factor_to_base"}),
                create_required_fields=frozenset({"display_name", "canonical_code", "dimension"}),
                agent_hint="停用就是把 status 改成 deprecated；新增要填名称、代码、量纲（count 个数、weight 重量、length 长度、package 包装）；"
                           "单位合并或挪身份：patch={\"merge_into\": 并进的原生单位名}（单独交，编号和叫法跟过去）",
                write_permissions=("operations.write",),
            ),
            DatasetSpec(
                key="master_data_aliases",
                rows=SourceRowReader(
                    getter="alias",
                    table_name="master_data_aliases",
                    header_name="MasterDataAlias",
                    field_kinds={
                        "id": "int", "entity_type": "text", "entity_id": "int", "alias_name": "text",
                        "alias_status": "text", "created_at": "datetime", "updated_at": "datetime",
                    },
                ),
                row_prefix="alias",
                allowed_fields=frozenset({"alias_status", "entity_id"}),
                field_kinds={"alias_status": "text", "entity_id": "int"},
                risk_label="改写法的状态或指向，会改变以后消息里这个写法认成谁；作废后这个写法不再认这一家。",
                label_zh="主数据写法",
                field_labels_zh={"alias_status": "状态", "entity_id": "指向", "alias_name": "写法"},
                owner_edit=_edit_alias,
                owner_void=_void_alias,
                agent_hint="不再认这个写法：void=true（expected_original 带看到的 alias_status）；改指另一家：patch={\"entity_id\": 那一家的编号}",
                write_permissions=("operations.write",),
            ),
            DatasetSpec(
                key="business_contacts",
                rows=SourceRowReader(
                    getter="contact",
                    table_name="business_contacts",
                    header_name="BusinessContact",
                    field_kinds={
                        "id": "int", "party_id": "int", "contact_name": "text", "contact_role": "text",
                        "status": "text", "created_at": "datetime", "updated_at": "datetime",
                    },
                ),
                row_prefix="contact",
                allowed_fields=frozenset({"contact_name", "contact_role", "status"}),
                field_kinds={"contact_name": "text", "contact_role": "text", "status": "text", "party_id": "int"},
                risk_label="改往来方联系人。",
                label_zh="往来方联系人",
                field_labels_zh={"contact_name": "姓名", "contact_role": "职务", "party_id": "往来方编号", **_STATUS_LABELS},
                owner_edit=_edit_contact,
                owner_create=_create_contact,
                create_fields=frozenset({"party_id", "contact_name", "contact_role"}),
                create_required_fields=frozenset({"party_id", "contact_name"}),
                agent_hint=_DEPRECATE_HINT + "；加联系人：create=true，patch={\"party_id\": 往来方编号, \"contact_name\": 姓名, \"contact_role\": 职务（可空）}",
                write_permissions=("operations.write",),
            ),
            DatasetSpec(
                key="business_party_identifiers",
                rows=SourceRowReader(
                    getter="identifier",
                    table_name="business_party_identifiers",
                    header_name="BusinessPartyIdentifier",
                    field_kinds={
                        "id": "int", "party_id": "int", "identifier_type": "text", "display_value": "text",
                        "normalized_value": "text", "status": "text", "created_at": "datetime", "updated_at": "datetime",
                    },
                ),
                row_prefix="identifier",
                allowed_fields=frozenset({"party_id", "status"}),
                field_kinds={"party_id": "int", "status": "text"},
                risk_label="改税号、电话归哪个往来方，会改变以后按号码认出的往来方。",
                label_zh="往来方号码",
                field_labels_zh={"party_id": "归属往来方", "display_value": "号码", **_STATUS_LABELS},
                owner_edit=_edit_identifier,
                agent_hint=_DEPRECATE_HINT,
                write_permissions=("operations.write",),
            ),
        ),
    )


__all__ = ["ALIAS_FIELD", "ALIAS_SEP", "add_party_alias", "alias_values", "check_aliases", "edit_aliases", "edit_datasets"]
