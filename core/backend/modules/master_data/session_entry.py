"""业务会话（AsyncSession）里用通用主数据的入口：查找、认名、记住认名、补角色、新建主体，以及跑通用读写的通道。

规则一律取本企业已装的那份（``installed_master_data_policy``），没有企业交规则时用通用默认。

主档在 ERPNext（全量历史站）：读的每一问经取数口按条件问 ERPNext，写收成原生动作一次交 ERPNext 再按名回读；
老库文件不打开、一行不写。没接 ERPNext 或不是全量历史站的部署读写主档一律报错停下（演示包走自己的老表读法）。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, ClassVar, Mapping, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from backend.architecture.profile_registry import RuntimeRegistryError, get_runtime_registry
from backend.architecture.runtime_startup import declared_profile_id
from backend.kernel.runtime.public import EditRowReader, canonical_decimal_text, is_preview_only
from . import commands, lookup, matching, writes
from .erpnext_commands import _WRITER, NativeMasterWriter, readback_targets, required_writer, verify_readback
from .erpnext_source import ErpnextNativeSource, NoMasterTables
from .installed import installed_master_data_policy
from .public import MasterDataError
from .source import _ERP_SOURCE, master_source

T = TypeVar("T")


def _site_capability(symbol: str):
    """全量历史站的判站能力；没装 ERPNext 运维模块的部署（演示、通用包）回 None。"""
    if not declared_profile_id():
        return None
    try:
        return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)
    except RuntimeRegistryError as exc:
        if exc.code != "capability_unavailable":
            raise
        return None


@asynccontextmanager
async def _full_history_erp(symbol: str) -> AsyncIterator[Any]:
    """借出全量历史站的 ERPNext 客户端（``symbol`` 是读或写的判站法）；不是全量历史站一律报错停下。"""
    capability = _site_capability(symbol)
    if capability is None:
        raise MasterDataError("master_data_erpnext_required", "主档在 ERPNext：这个部署没装 ERPNext 运维模块，读写不了主档")
    async with capability() as erp:
        if erp is None:
            raise MasterDataError("master_data_erpnext_required",
                                  "主档在 ERPNext：没配 ERPNext，或库存设置“原生库存账起点”没设（不是全量历史站）")
        yield erp


async def run_standard_write(db: AsyncSession, work: Callable[[Any], T]) -> T:
    """跑一段通用主数据写入（严格判站，读不到开关就停），见 ``_write_natively``，老库一行不写。"""

    async with _full_history_erp("full_history_writer") as erp:
        return await _write_natively(db, erp, work)


async def _write_natively(db: AsyncSession, erp: Any, work: Callable[[Any], T]) -> T:
    """主档写入（拆主档桥第 2 步，所有者 11-27 批）：

    1. 工作线程里跑这段写法：查现状经取数口按条件问 ERPNext，到写的那一步交原生写口（``erpnext_commands``）收成
       原生动作；直接写 SQL 查主档、写任何表一律拒（漏改的地方大声报错，不会悄悄写错）；
    2. 没有动作就是零写入；预演（只预览）时 ERPNext 照做一遍核对、整体回滚；
    3. 否则一次交扩展包主档写口（要么全成要么全不成），再只按名回读这一批动到的那几张档，逐条核对。"""

    from backend.kernel.runtime.public import is_preview_only

    policy = installed_master_data_policy()
    source = ErpnextNativeSource(erp, policy, asyncio.get_running_loop())
    writer = NativeMasterWriter(source, policy)

    def run() -> T:
        connection = NoMasterTables()
        tokens = (_ERP_SOURCE.set(source), _WRITER.set(writer))
        try:
            return work(connection)
        finally:
            _WRITER.reset(tokens[1])
            _ERP_SOURCE.reset(tokens[0])
            connection.close()

    result = await asyncio.to_thread(run)
    if not writer.actions:
        return result
    if is_preview_only():
        await erp.apply(writer.actions, preview=True)
        return result
    response = await erp.apply(writer.actions)
    # 主档刚改过：本进程下一个业务入口重读规格、叫法等词表，不等刷新间隔。
    from backend.kernel.runtime.public import mark_published_snapshots_stale

    mark_published_snapshots_stale()
    checks = readback_targets(writer.actions, response.get("created") or {})

    async def fetch(doctype: str, name: str) -> Any:
        try:
            return await erp.get(doctype, name, live=True)
        except RuntimeError as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise

    docs = await asyncio.gather(*(fetch(doctype, name) for doctype, name in checks))
    if drift := verify_readback(checks, dict(zip(checks, docs, strict=True))):
        raise MasterDataError("master_data_erpnext_readback_drift", "、".join(drift[:10]), committed=True)
    return result


async def merge_unit_into(db: AsyncSession, *, unit_id: int, target: str, reviewer: str, note: str) -> dict[str, Any]:
    """单位合并或挪身份：把主档单位 ``unit_id`` 所在的原生单位并进原生单位 ``target``（见 ``erpnext_unit_merge``）。

    单位就是 ERPNext 原生单位；预演（只预览）时 ERPNext 只算不存。"""

    from .erpnext_unit_merge import merge_unit

    async with _full_history_erp("full_history_writer") as erp:
        return await merge_unit(erp, unit_id=int(unit_id), target_name=target, note=f"{note}（{reviewer}）",
                                preview=is_preview_only())


_ENTITY_TABLES = {"party": "business_parties", "product": "products", "unit": "measurement_units",
                  "spec": "product_specs", "material": "material_items"}


async def entity_record(db: AsyncSession, domain: str, entity_id: int) -> Any:
    """写后从原生档回读，保留更正和单据约定的返回字段。"""

    table = _ENTITY_TABLES[domain]
    previewed = (_PREVIEWED_ROWS.get() or {}).get((table, int(entity_id)))
    if previewed is not None and is_preview_only():
        return SimpleNamespace(**dict(previewed))
    row = await run_standard_read(
        db, lambda connection: master_source(connection).standard_resource(table, int(entity_id)))
    return None if row is None else SimpleNamespace(**dict(row))


async def run_standard_read(db: AsyncSession | None, work: Callable[[Any], T]) -> T:
    """只读地跑一段通用主数据查找：每一问都经取数口直接按条件问 ERPNext（``erpnext_source``，不整份取主档拼内存库），
    这段程序要直接写 SQL 的一律拒绝、改走取数口。"""

    async with _full_history_erp("full_history_reader") as erp:
        source = ErpnextNativeSource(erp, installed_master_data_policy(), asyncio.get_running_loop())
        connection = NoMasterTables()

        def run() -> T:
            token = _ERP_SOURCE.set(source)
            try:
                return work(connection)
            finally:
                _ERP_SOURCE.reset(token)
                connection.close()

        # 通用认名规则是同步的：放到工作线程里跑，它每问一次主档都交回本事件循环去问 ERPNext（见 erpnext_source）。
        return await asyncio.to_thread(run)


def is_safe_unique_party_containment_candidate(raw_text: str, candidate: dict[str, Any]) -> bool:
    """只认有方向、有意义的往来方名称包含（规则见通用 ``lookup.safe_containment``）。"""

    return lookup.safe_containment(installed_master_data_policy(), raw_text, candidate)


async def search_master_data(
    db: AsyncSession,
    *,
    domain: str,
    raw_text: str,
    role: str = "",
    source_scope: str = "",
    identity_values: list[str] | None = None,
    limit: int = 10,
    any_scope: bool = False,
) -> dict[str, Any]:
    return await run_standard_read(
        db,
        lambda connection: lookup.search(
            connection, domain=domain, raw_text=raw_text, role=role, source_scope=source_scope,
            identity_values=identity_values, limit=limit, policy=installed_master_data_policy(), any_scope=any_scope,
        ),
    )


async def resolve(
    db: AsyncSession,
    domain: str,
    text: Any,
    *,
    role: str | Any = None,
    context: Mapping[str, Any] | None = None,
) -> lookup.Resolution:
    """这个写法指的是哪个正式对象：唯一入口，规则见通用 ``lookup.resolve``。不写库。"""

    return await run_standard_read(
        db,
        lambda connection: lookup.resolve(
            connection, domain, text, role=role, context=context, policy=installed_master_data_policy()),
    )


async def party_roles_for_wording(db: AsyncSession, text: Any) -> frozenset[str]:
    """All roles of the one party a wording names; empty when not unique."""

    if not str(text or "").strip():
        return frozenset()
    resolution = await resolve(db, "party", text)
    return frozenset(resolution.roles) if resolution.resolved else frozenset()


async def unique_party_label_with_role(db: AsyncSession, role_key: str) -> str | None:
    """Canonical name of the single active party holding ``role_key``, if unique."""

    labels = await run_standard_read(db, lambda connection: [
        row[0] for row in master_source(connection).active_party_labels_with_role(role_key)
    ])
    return str(labels[0]) if len(set(labels)) == 1 else None


async def party_formal_names_with_role(db: AsyncSession, role_key: str) -> list[str]:
    """Canonical names of every active party holding ``role_key``.

    Read-only counterpart of :func:`unique_party_label_with_role` for callers
    that match stored formal wordings against a role's whole population;
    names come from the formal party rows only, never from the alias tables.
    """

    labels = await run_standard_read(db, lambda connection: [
        row[0] for row in master_source(connection).active_party_labels_with_role(str(role_key or "").strip())
    ])
    return sorted({str(label).strip() for label in labels if str(label).strip()})


async def remember_resolutions(db: AsyncSession, entries: list[Mapping[str, Any]] | None, **_source: Any) -> None:
    """业务写成功后，把错字容忍认到的往来方写法记成叫法（来源记成错字容忍）；撞了别家的只跳过这一条。"""

    policy = installed_master_data_policy()

    def work(connection) -> None:
        native = required_writer()
        for entry in entries or []:
            if str(entry.get("domain") or "") != "party":
                continue
            mark = native.checkpoint()
            try:
                writes.record_alias(connection, domain="party", entity_id=int(entry["entity_id"]),
                                    raw_text=str(entry.get("raw_text") or ""), origin=policy.fuzzy_alias_origin, policy=policy)
            except MasterDataError:
                native.rollback(mark)

    await run_standard_write(db, work)


async def remember_confirmed_alias(
    db: AsyncSession, *, domain: str, raw_text: str, entity_id: int, source_scope: str, **_source: Any,
) -> None:
    """审核里人确认过的写法记成叫法；对象不在用、写法已归别的对象或是本公司名时拒收。"""

    domain = str(domain or "").strip().casefold()
    policy = installed_master_data_policy()

    def remember(connection):
        writes.require_active(connection, domain, int(entity_id), policy=policy)
        return writes.record_alias(connection, domain=domain, entity_id=int(entity_id), raw_text=raw_text,
                                   source_scope=source_scope if domain == "product" else "", policy=policy)

    try:
        await run_standard_write(db, remember)
    except MasterDataError as exc:
        raise ValueError(str(exc)) from exc


async def ensure_party_role(db: AsyncSession, *, party_id: int, role_key: str, **_context: Any) -> bool:
    """给往来方补一个角色；已有就零写入回 False。角色在不在企业登记的范围里由调用方先核。"""

    role_key = str(role_key or "").strip()
    if not role_key:
        raise ValueError("party role key is required")
    return await run_standard_write(
        db, lambda connection: writes.ensure_role(connection, party_id=int(party_id), role_key=role_key))


STAGED_ENTITY_DOMAINS = frozenset({"party", "product", "unit", "material"})


def _camel(column: str) -> str:
    head, *rest = column.split("_")
    return head + "".join(part.title() for part in rest)


async def stage_entity(
    db: AsyncSession, *, domain: str, canonical_name: str, attributes: Mapping[str, Any] | None, reviewer: str,
    review_note: str = "",
) -> tuple[int, bool]:
    """在调用方的事务里新建一个往来方、产品、单位或物料，不提交。

    返回 ``(编号, 是否新建)``：同名、在用且角色（产品、单位、物料是各项属性）一致的已有主体直接返回它的
    编号，什么都不写；新建成功留一条主数据处理记录。``attributes`` 用页面的写法：往来方
    ``roles`` / ``businessRole``（都没给按客户）、``legalName``、``identifiers``（已归一的号码，只用来查重）；产品 ``productFamily``
    和已装规则声明的扩展列（列名的驼峰写法）；单位 ``canonicalCode``（没给用名称）、``dimension``、
    ``factorToBase``；物料 ``defaultUnit``、``defaultUnitId``。
    """

    domain = str(domain or "").strip().casefold()
    name = str(canonical_name or "").strip()
    attrs = dict(attributes or {})
    policy = installed_master_data_policy()
    if domain == "material":
        if not name:
            raise ValueError("canonical name is required")
        unit_id = attrs.get("defaultUnitId")
        default_unit = str(attrs.get("defaultUnit") or "").strip()

        def create_material(connection) -> tuple[int, bool, dict[str, Any] | None]:
            source = master_source(connection)
            names = source.canonical_names("material_items")
            wanted = matching.normalize_identity(name)
            if any(matching.normalize_identity(item) == wanted for item in names):
                same = min((row for row in source.materials() if row["canonical_name"] == name),
                           key=lambda row: int(row["id"]), default=None)
                if same is not None and same["is_active"] and (
                        not default_unit or same["default_unit"] == default_unit):
                    return int(same["id"]), False, None
                raise ValueError("formal master-data entity already exists")
            if unit_id is not None:
                writes.require_active(connection, "unit", int(unit_id))
            native = writes.required_writer()
            stock_uom = native.unit_name(unit_id, default_unit)
            entity_id = native.create_material(canonical_name=name, default_unit=default_unit, default_unit_id=unit_id)
            writes.record_governance_action(
                connection, domain="material", entity_id=entity_id, label=name,
                source_kind="master_data_catalog", source_field="create_entity", reviewer=reviewer, review_note=str(review_note or ""),
            )
            group, _tree = policy.erpnext_item_group(name, stock_uom)
            return int(entity_id), True, {
                "id": int(entity_id), "canonical_name": name, "default_unit": stock_uom,
                "default_unit_id": int(unit_id) if unit_id not in (None, "") else None,
                "category": group or "", "is_active": 1,
            }

        try:
            entity_id, created, previewed = await run_standard_write(db, create_material)
        except MasterDataError as exc:
            raise ValueError(str(exc)) from exc
        if created and previewed is not None:
            remember_previewed_row("material_items", entity_id, previewed)
        return entity_id, created

    values: dict[str, Any] = {"domain": domain, "canonical_name": name}
    if domain == "party":
        values["roles"] = attrs.get("roles") or [attrs.get("businessRole") or "customer"]
        values["legal_name"] = str(attrs.get("legalName") or "").strip()
        values["identity_values"] = [
            item.get("normalizedValue") for item in attrs.get("identifiers") or [] if isinstance(item, Mapping)]
    elif domain == "product":
        values["product_family"] = str(attrs.get("productFamily") or "")
        values["extensions"] = {column: str(attrs.get(_camel(column)) or "")
                                for column in policy.extension_columns.get("products", ())}
    elif domain == "unit":
        values["code"] = str(attrs.get("canonicalCode") or name).strip()
        values["dimension"] = str(attrs.get("dimension") or "").strip()
        if attrs.get("factorToBase") is not None:
            values["factor_to_base"] = canonical_decimal_text(Decimal(str(attrs["factorToBase"])))
    change = commands.MasterDataChange("create_entity", values, reviewer=reviewer, review_note=str(review_note or ""))

    try:
        entity_id, created = await run_standard_write(
            db, lambda connection: commands.apply_change(connection, change, policy=policy))
    except MasterDataError as exc:
        raise ValueError(str(exc)) from exc
    return int(entity_id), created


async def stage_entity_record(
    db: AsyncSession, *, domain: str, canonical_name: str, attributes: Mapping[str, Any] | None,
    reviewer: str = "formal_entity_stage",
) -> tuple[Any, str]:
    """同 ``stage_entity``，回 ``(正式档的标准字段, 名称)``：待审里“新建这一家再记单”用。"""

    entity_id, _created = await stage_entity(
        db, domain=domain, canonical_name=canonical_name, attributes=attributes, reviewer=reviewer)
    return await entity_record(db, domain, entity_id), canonical_name


# 预演新建时外部账本只算不存：负责方把“建出来会是什么样”记在这里，同一次预演里的回读认它（同销售收款的预演回读）。
_PREVIEWED_ROWS: ContextVar[dict[tuple[str, int], dict[str, Any]] | None] = ContextVar("master_data_previewed_rows", default=None)


def remember_previewed_row(table: str, row_id: int, values: Mapping[str, Any]) -> None:
    if is_preview_only():
        _PREVIEWED_ROWS.set({**(_PREVIEWED_ROWS.get() or {}), (table, int(row_id)): dict(values)})


@dataclass(frozen=True)
class SourceRowReader(EditRowReader):
    """统一更正入口读主档的一行：跟主数据负责方同一个取数口（全量历史站是 ERPNext 原生档，编号也是那边的），
    读写两头是同一份。``getter`` 空着按表读主档（往来方、产品、物料）；写法、联系人、号码给取数口按编号读的那一问。
    ``external_ledger``：这类行的负责方一次就写进 ERPNext，写后回读对不上时撤不回（统一更正入口照实说）。"""

    model: type | None = None
    getter: str = ""
    table_name: str | None = field(default=None, kw_only=True)
    header_name: str | None = field(default=None, kw_only=True)
    field_kinds: Mapping[str, str] = field(default_factory=dict, kw_only=True)
    external_ledger: ClassVar[bool] = True

    @property
    def table(self) -> str:
        return self.table_name or super().table

    @property
    def header_model(self) -> str:
        return self.header_name or super().header_model

    def field_kind(self, name: str) -> str:
        if self.model is not None:
            return super().field_kind(name)
        if name not in self.field_kinds:
            raise ValueError(f"editable_row_column_missing:{self.table}.{name}")
        return self.field_kinds[name]

    async def __call__(self, db: Any, row_id: int, *, fresh: bool = False) -> dict[str, Any] | None:
        previewed = (_PREVIEWED_ROWS.get() or {}).get((self.table, int(row_id)))
        if previewed is not None and is_preview_only():
            return dict(previewed)

        def read(connection) -> dict[str, Any] | None:
            source = master_source(connection)
            return getattr(source, self.getter)(int(row_id)) if self.getter else source.entity(self.table, int(row_id))

        values = await run_standard_read(db, read)
        if values is not None and self.read_values is not None:
            values = {**values, **await self.read_values(db, values)}
        return values


__all__ = [
    "SourceRowReader",
    "remember_previewed_row",
    "STAGED_ENTITY_DOMAINS",
    "entity_record",
    "ensure_party_role",
    "is_safe_unique_party_containment_candidate",
    "merge_unit_into",
    "party_formal_names_with_role",
    "party_roles_for_wording",
    "remember_resolutions",
    "resolve",
    "run_standard_read",
    "run_standard_write",
    "search_master_data",
    "stage_entity",
    "unique_party_label_with_role",
]
