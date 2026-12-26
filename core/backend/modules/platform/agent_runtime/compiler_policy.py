"""Assemble compiler symbol slots from the Host's enabled Manifest modules.

The semantic compilers own domain dispatch but no longer hold static imports of
customer-owned symbols.  Each contributing module exposes its functions,
exception classes and constants through a lazy ``agent.compiler_policy.<module_id>``
capability; the assembled slots hold the exact same objects, so compiler
behavior and replay digests are unchanged.

Every slot declares the module that provides it, keyed by that module id's
leaf segment (the role name).  Assembly therefore requires the full slot set
only from the modules this Profile actually enables: a Profile that leaves a
module out still assembles, its slots hold an ``AbsentModuleSlot`` marker, and
any read of one fails closed with that module's own ``*_module_disabled``
business rejection instead of a silent skip or a no-op stub.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from functools import cache
from typing import Any, Awaitable, Callable, NoReturn

from backend.architecture.core_business_operation_gate import (
    module_disabled_codes,
    require_manifest_module_enabled,
)


_CRYSTAL_MATERIALS = "crystal_materials"
_GROWTH = "growth"
_INVENTORY = "inventory_extensions"
_MAIL = "record:po_order"
_MASTER_DATA = "master_data_extensions"
_OFFICE_DAILY = "office_daily"
_PROCESSING = "processing"
_PROCUREMENT = "procurement_extensions"
_PROCUREMENT_SETTLEMENT = "procurement_settlement"
_SALES = "sales_extensions"
_TRADE_ADAPTER = "trade_adapter"


def _module_leaf(module_id: str) -> str:
    """The role name a slot declares: its provider module id's leaf segment."""

    return str(module_id or "").rsplit(".", 1)[-1]


_REJECT = object()


def _slot(module_id: str, *, record_types: frozenset[str] | None = None, absent: Any = _REJECT) -> Any:
    """Declare the module that provides this slot; the default stays absent.

    ``record_types`` declares the only record types the slot applies to, so
    the compiler asks ``for_record`` instead of repeating a type check at each
    call site (and never reads the slot, absent or not, for other types).

    ``absent`` 是每种单据都要过一遍的附加规矩在“没装这个模块”时的取值：没有这家的规矩就是什么都不加。
    只给“附加核对、附加说明”这类用；负责写单、预览、回读的插槽不给，没装照旧拒绝，不静默跳过。
    """

    metadata: dict[str, Any] = {"module_id": module_id}
    if absent is not _REJECT:
        metadata["absent"] = absent
    if record_types is not None:
        metadata["record_types"] = frozenset(record_types)
    return field(default=None, metadata=metadata)


def _no_risks(*_args: Any, **_kwargs: Any) -> list[Any]:
    return []


def _no_refs(*_args: Any, **_kwargs: Any) -> frozenset[str]:
    return frozenset()


def _same_candidate(candidate: Any) -> Any:
    return candidate


def _same_uncertainties(*, candidate: Any, **_kwargs: Any) -> Any:
    return candidate.uncertainties


def _nothing(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _nothing_async(*_args: Any, **_kwargs: Any) -> None:
    return None


def _spec_as_written(value: Any) -> str | None:
    """没登记规格叫法的企业：规格照原件写的比（和 ``sales_settlement.policy`` 的取值一样）。

    为什么：同一张单还没办完又投一次，比对两张是不是同一张时要看规格；没有取值就整条读不成（12-24 样板机，发票投了两次）。"""
    return str(value or "").strip() or None


def _master_data(symbol: str) -> Callable[..., Any]:
    """通用主数据自己的做法：企业没交自己的写法时，查找、认名、建档都用它。"""

    def call(*args: Any, **kwargs: Any) -> Any:
        from .agent_host import installed_agent_host

        return installed_agent_host().registry.resolve_capability("master-data.identity", symbol)(*args, **kwargs)

    return call


def _agent_master_data_domains() -> dict[str, tuple[str, ...]]:
    from .business_agent_registry import agent_master_data_domains

    return agent_master_data_domains()


@dataclass(frozen=True)
class AbsentModuleSlot:
    """A slot whose providing module is not enabled in this Profile."""

    module_id: str
    group: str
    slot: str
    registry: Any = field(repr=False)

    def reject(self) -> NoReturn:
        require_manifest_module_enabled(
            _absent_module_id(self.module_id, registry=self.registry), registry=self.registry,
        )
        raise ValueError(f"compiler_policy_slot_missing:{self.group}.{self.slot}")


def _absent_module_id(slot_role: str, *, registry: Any) -> str:
    """Resolve a slot role back to its full module id for the disabled gate.

    Slots key providers by leaf segment; the fail-closed rejection needs the
    full id ``module_disabled_codes`` declares.  An unknown or ambiguous leaf
    falls back to the role itself, which still rejects (unsupported module).
    """

    matches = [
        module_id
        for module_id in module_disabled_codes(registry=registry)
        if _module_leaf(module_id) == slot_role
    ]
    if len(matches) == 1:
        return matches[0]
    return slot_role


@cache
def _declared_record_types(group: type) -> dict[str, frozenset[str]]:
    return {item.name: item.metadata["record_types"] for item in fields(group) if "record_types" in item.metadata}


class _PolicyGroup:
    """Reject every read of a slot whose providing module is not enabled."""

    __slots__ = ()

    def __getattribute__(self, name: str) -> Any:
        value = object.__getattribute__(self, name)
        if type(value) is AbsentModuleSlot:
            value.reject()
        return value

    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"

    def provided(self, name: str) -> bool:
        """Whether this slot's providing module is enabled (reading an absent slot rejects)."""

        return type(object.__getattribute__(self, name)) is not AbsentModuleSlot

    def for_record(self, name: str, record_type: Any) -> Any:
        """The slot when it applies to ``record_type``, else ``None``."""

        declared = _declared_record_types(type(self)).get(name)
        if declared is not None and str(record_type or "") not in declared:
            return None
        return getattr(self, name)


@dataclass(frozen=True, repr=False)
class TypedCompilePolicy(_PolicyGroup):
    procurement_invoice_required_route: Callable[..., Any] | None = _slot(_PROCUREMENT)
    procurement_invoice_classification_choices_zh: str | None = _slot(_PROCUREMENT)
    procurement_batch_evidence_fields: Callable[..., Any] | None = _slot(_PROCUREMENT)
    procurement_payment_evidence_fields: Callable[..., Any] | None = _slot(_PROCUREMENT_SETTLEMENT)
    canonicalize_spec_text: Callable[..., Any] | None = _slot(_MASTER_DATA, absent=_spec_as_written)
    standard_spec_family_members: Any = _slot(_MASTER_DATA)
    spec_literal_text: Callable[..., Any] | None = _slot(_MASTER_DATA)
    is_safe_unique_party_containment_candidate: Callable[..., Any] | None = _slot(
        _MASTER_DATA, absent=_master_data("is_safe_unique_party_containment_candidate")
    )
    normalize_finished_product_quality: Callable[..., Any] | None = _slot(_PROCESSING)
    parse_slice_quality_notes: Callable[..., Any] | None = _slot(_PROCESSING)
    FinishedProductQualityError: type[Exception] | None = _slot(_PROCESSING)
    published_quality_aliases: Callable[..., Any] | None = _slot(_PROCESSING)
    customer_activity_window_days: Callable[..., Any] | None = _slot(_PROCESSING)
    scope_processing_review_evidence: Callable[..., Any] | None = _slot(_PROCESSING)
    # 人工编辑器交来的器具出入库事件负载补齐成负责方要的形状（方向、加工方、默认加工方式）。
    project_human_warehouse_event_payload: Callable[..., Any] | None = _slot(_INVENTORY)
    fill_warehouse_event_formal_semantic: Callable[..., Any] | None = _slot(_INVENTORY)
    warehouse_event_formal_link_summary: Callable[..., Any] | None = _slot(_INVENTORY)
    mail_evidence_missing_fields: Callable[..., Any] | None = _slot(_MAIL)
    resolve_mail_return_disposition: Callable[..., Any] | None = _slot(_MAIL)
    apply_sales_formal_identities: Callable[..., Any] | None = _slot(_SALES)
    sales_document_closure_risks: Callable[..., Any] | None = _slot(_SALES)
    slice_return_batch_context_attempted: Callable[..., Any] | None = _slot(
        _SALES
    )
    normalize_growth_worksheet_kind: Callable[..., Any] | None = _slot(_GROWTH)
    normalize_sales_treatment_state: Callable[..., Any] | None = _slot(_MASTER_DATA)
    normalize_human_sales_states: Callable[..., Any] | None = _slot(_MASTER_DATA)
    default_vat_rate: Callable[..., Any] | None = _slot(_SALES)


@dataclass(frozen=True, repr=False)
class DeterministicContextPolicy(_PolicyGroup):
    MAX_CONTEXT_QUERIES_PER_CALL: int | None = _slot(_TRADE_ADAPTER)
    execute_business_agent_context_tool: Callable[..., Awaitable[Any]] | None = _slot(
        _TRADE_ADAPTER
    )
    extract_trade_formal_identifiers: Callable[..., Any] | None = _slot(_MASTER_DATA)


@dataclass(frozen=True, repr=False)
class ContextDataPolicy(_PolicyGroup):
    AGENT_MASTER_DATA_DOMAINS: Any = _slot(_MASTER_DATA, absent=_agent_master_data_domains)
    search_master_data: Callable[..., Awaitable[Any]] | None = _slot(
        _MASTER_DATA, absent=_master_data("search_master_data")
    )
    # 读单窗口随来源下发的已登记规格家族叫法与成员；没登记的企业不下发。
    load_party_alias_canonical_map: Callable[..., Awaitable[Any]] | None = _slot(
        _MASTER_DATA, absent=_master_data("load_party_alias_canonical_map")
    )
    get_growth_dashboard_recent_lift_reference: Callable[..., Awaitable[Any]] | None = (
        _slot(_GROWTH)
    )
    growth_ledger_identity_candidates: Callable[..., Awaitable[Any]] | None = _slot(
        _GROWTH
    )
    processing_ledger_identity_candidates: Callable[..., Awaitable[Any]] | None = (
        _slot(_PROCESSING)
    )
    # 读单上下文：加工正式关系候选、晶体号负责人匹配；平台只给有界参数和总行数预算。
    processing_work_candidates: Callable[..., Awaitable[Any]] | None = _slot(_PROCESSING)
    crystal_owner_matches: Callable[..., Awaitable[Any]] | None = _slot(_INVENTORY)
    growth_lift_candidates: Callable[..., Awaitable[Any]] | None = _slot(
        _GROWTH, record_types=frozenset({"growth_crystal_prep"}),
    )
    # 读单上下文：贵金属器具入出库事件、镀膜外发单正式关系候选；平台只给有界参数和总行数预算。
    # 器具出入库事件的正式关系：关系类型名（模型工具里用的那个）和候选读取，都由登记方给。
    warehouse_event_relation_type: str | None = _slot(_INVENTORY)
    warehouse_event_candidates: Callable[..., Awaitable[Any]] | None = _slot(_INVENTORY)
    warehouse_event_context_queries: Callable[..., Any] | None = _slot(_INVENTORY)
    coating_order_candidates: Callable[..., Awaitable[Any]] | None = _slot(_CRYSTAL_MATERIALS)
    # 企业在通用销售、采购关系候选上登记的扩展（扩展列与解释）；没登记的企业只读标准列。
    sales_relation_extension: Any = _slot(_SALES)
    # 读单认晶体号时“同一块”的称重容差（克）；没登记的企业按重量完全相等。
    ledger_weight_tolerance_g: Callable[[], Any] | None = _slot(_INVENTORY)
    resolve_master_data: Callable[..., Awaitable[Any]] | None = _slot(_MASTER_DATA, absent=_master_data("resolve"))
    remember_master_data_resolutions: Callable[..., Awaitable[Any]] | None = _slot(
        _MASTER_DATA, absent=_master_data("remember_resolutions")
    )


@dataclass(frozen=True, repr=False)
class SemanticCompilePolicy(_PolicyGroup):
    same_batch_relation_dependencies: Callable[..., Any] | None = _slot(_SALES)
    same_batch_fee_dependencies: Callable[..., Any] | None = _slot(_PROCUREMENT)
    # 收到的发票只留参考、不记账时，留给人看的理由。
    procurement_invoice_context_reason_zh: str | None = _slot(_PROCUREMENT)
    prepare_office_daily_semantic_payload: Callable[..., Any] | None = _slot(_OFFICE_DAILY)
    _normalize_office_daily_semantics: Callable[..., Any] | None = _slot(_OFFICE_DAILY)
    _normalize_material_inventory_semantics: Callable[..., Any] | None = _slot(_INVENTORY)
    source_time_rules: tuple[Any, ...] | None = _slot(_TRADE_ADAPTER, absent=())
    _normalize_explicit_semantic_identifiers: Callable[..., Any] | None = _slot(_MASTER_DATA)
    normalize_processing_quality_and_expand: Callable[..., Any] | None = _slot(_PROCESSING)
    normalize_growth_stage_entries: Callable[..., Any] | None = _slot(_GROWTH)
    remap_growth_owner_risk_fields: Callable[..., Any] | None = _slot(_GROWTH)
    payload_after_nonblocking_secondary_stage_risks: Callable[..., Any] | None = _slot(
        _GROWTH
    )
    processing_source_identifier_risks: Callable[..., Any] | None = _slot(_PROCESSING, absent=_no_risks)
    PROCESSING_COMPILER_KEYS: Any = _slot(_PROCESSING, absent=frozenset())
    _processing_source_spec_risks: Callable[..., Any] | None = _slot(_PROCESSING, absent=_no_risks)
    _processing_uncertainties_after_unique_text_normalization: (
        Callable[..., Any] | None
    ) = _slot(_PROCESSING, absent=_same_uncertainties)
    apply_processing_default_report_scope: Callable[..., Any] | None = _slot(_PROCESSING)
    normalize_processing_candidate_counts_and_units: Callable[..., Any] | None = _slot(_PROCESSING)
    apply_processing_seed_cut_text_rules: Callable[..., Any] | None = _slot(_PROCESSING)
    normalize_crystal_movement_business_purpose: Callable[..., Any] | None = _slot(
        _INVENTORY
    )
    normalize_crystal_movement_payload_semantics: Callable[..., Any] | None = _slot(
        _INVENTORY
    )
    _normalize_warehouse_event_semantic_enums: Callable[..., Any] | None = _slot(_INVENTORY)
    _warehouse_event_return_weight_uncertainties_after_complete_links: (
        Callable[..., Any] | None
    ) = _slot(_INVENTORY, absent=_same_uncertainties)
    _fold_warehouse_event_shipment_context_candidates: Callable[..., Any] | None = _slot(
        _INVENTORY
    )
    read_document_routing: Callable[..., Any] | None = _slot(_INVENTORY)
    project_warehouse_event_direction_preset: Callable[..., Any] | None = _slot(_INVENTORY)
    compile_warehouse_event_detail_supplements: Callable[..., Awaitable[Any]] | None = _slot(
        _INVENTORY
    )
    _customer_order_uncertainties_after_context_closure: Callable[..., Any] | None = _slot(
        _PROCUREMENT, absent=_same_uncertainties
    )
    _procurement_payment_uncertainties_without_purchase_relation_questions: (
        Callable[..., Any] | None
    ) = _slot(_PROCUREMENT_SETTLEMENT)
    _normalize_procurement_semantic_enums: Callable[..., Any] | None = _slot(_PROCUREMENT)
    _normalize_procurement_contract_receipt_uncertainty: Callable[..., Any] | None = _slot(
        _PROCUREMENT
    )
    _normalize_procurement_payment_semantic_enums: Callable[..., Any] | None = _slot(
        _PROCUREMENT
    )
    invoice_direction_risks: Callable[..., Any] | None = _slot(_PROCUREMENT, absent=_no_risks)
    normalize_mail_schedule_review_context: Callable[..., Any] | None = _slot(_MAIL)
    normalize_materialized_mail_context_uncertainties: Callable[..., Any] | None = _slot(
        _MAIL, absent=_same_candidate
    )
    _enrich_mail_po_candidates_from_source_documents: Callable[..., Any] | None = _slot(
        _MAIL
    )
    _normalize_outgoing_mail_thread_context: Callable[..., Any] | None = _slot(
        _MAIL
    )
    _normalize_sales_semantic_enums: Callable[..., Any] | None = _slot(_SALES)
    standard_spec_family_key: Callable[..., Any] | None = _slot(_MASTER_DATA)
    matched_unique_formal_customer: Callable[..., Any] | None = _slot(_MASTER_DATA)
    uncertainties_after_unique_formal_relation: Callable[..., Any] | None = _slot(
        _MASTER_DATA, absent=_same_uncertainties
    )
    unique_formal_relation_closed_fields: Callable[..., Any] | None = _slot(_MASTER_DATA)
    relation_identifier_label_zh: Callable[..., Any] | None = _slot(_MASTER_DATA)
    apply_relation_first_resolution: Callable[..., Any] | None = _slot(_MASTER_DATA)
    DOCUMENT_ROUTING_TABLE: Any = _slot(_MASTER_DATA)
    DOCUMENT_ROUTING_PROJECTORS: Any = _slot(_MASTER_DATA)
    DOCUMENT_ROUTING_COUNTERPARTY_FIELDS: Any = _slot(_MASTER_DATA)
    prepare_return_payload: Callable[..., Any] | None = _slot(_CRYSTAL_MATERIALS)


@dataclass(frozen=True, repr=False)
class AgentServicesPolicy(_PolicyGroup):
    """Slots the agent-runtime service shells read outside the compilers proper."""

    remember_management_confirmed_alias: Callable[..., Awaitable[Any]] | None = _slot(
        _MASTER_DATA, absent=_master_data("remember_confirmed_alias")
    )
    unit_code: Callable[..., Any] | None = _slot(_MASTER_DATA, absent=_nothing)
    # (类型, 用途, 叫法) → 已登记受控值代码或 None；由启用的主数据模块按本企业已确认关系提供。
    name_wording: Callable[..., Any] | None = _slot(_MASTER_DATA, absent=_nothing)
    stage_master_data_entity: Callable[..., Awaitable[Any]] | None = _slot(
        _MASTER_DATA, absent=_master_data("stage_entity_record")
    )
    ensure_party_role: Callable[..., Awaitable[Any]] | None = _slot(
        _MASTER_DATA, absent=_master_data("ensure_party_role")
    )
    processing_source_crystal_ids: Callable[..., Any] | None = _slot(_PROCESSING)
    finished_product_quality_totals: Callable[..., Any] | None = _slot(_PROCESSING)
    obsolete_inspected_return_candidate_refs: Callable[..., Any] | None = _slot(_CRYSTAL_MATERIALS, absent=_no_refs)
    is_coating_outbound_text: Callable[..., Any] | None = _slot(_CRYSTAL_MATERIALS)
    is_coating_return_event: Callable[..., Any] | None = _slot(_CRYSTAL_MATERIALS)
    procurement_amount_candidates: Callable[..., Any] | None = _slot(_PROCUREMENT)
    build_invoice_agent_match_plan: Callable[..., Any] | None = _slot(_PROCUREMENT)
    LOGISTICS_REQUIREMENTS: Any = _slot(_SALES)
    resolve_descriptive_customer: Callable[..., Awaitable[Any]] | None = _slot(_SALES)
    # ``(agent_name, record_type, field_path)`` triples whose Review field has a
    # formal resolution path even though the field is not a leaf of the record's
    # own facts schema.  The platform only membership-tests this set.
    owner_answerable_review_field_overrides: Any = _slot(_TRADE_ADAPTER, absent=frozenset())


@dataclass(frozen=True, repr=False)
class OwnerPolicy(_PolicyGroup):
    """Slots the single-owner boundary calls to preview/apply/read back facts."""

    normalize_owner_command_write_time: Callable[..., Awaitable[None]] | None = _slot("agent_assembly")
    read_prior_stock_documents: Callable[..., Awaitable[list[str]]] | None = _slot("agent_assembly")
    readback_sales_batch_pricing: Callable[..., Awaitable[Any]] | None = _slot(_SALES)
    COATING_RETURN_FINISHED_SOURCE_KIND: str | None = _slot(_CRYSTAL_MATERIALS)
    EXTERNAL_PURCHASE_FINISHED_SOURCE_KIND: str | None = _slot(_PROCESSING)
    coating_return_outcome_quantities: Callable[..., Any] | None = _slot(
        _CRYSTAL_MATERIALS
    )
    apply_coating_outbound_payload: Callable[..., Awaitable[Any]] | None = _slot(
        _CRYSTAL_MATERIALS
    )
    coating_return_relation_risk: Callable[..., Any] | None = _slot(_CRYSTAL_MATERIALS, absent=_nothing)
    readback_coating_return_outcome_totals: (
        Callable[..., Awaitable[Any]] | None
    ) = _slot(_CRYSTAL_MATERIALS)
    apply_growth_message_to_business_tables: Callable[..., Awaitable[Any]] | None = _slot(
        _GROWTH
    )
    apply_growth_crystal_prep_message_to_inventory: (
        Callable[..., Awaitable[Any]] | None
    ) = _slot(_GROWTH)
    preview_growth_crystal_prep_message_to_inventory: (
        Callable[..., Awaitable[Any]] | None
    ) = _slot(_GROWTH)
    find_growth_stage_conflicts: Callable[..., Any] | None = _slot(_GROWTH)
    growth_stage_duplicate_conflicts: Callable[..., Any] | None = _slot(_GROWTH)
    growth_import_owner_risk: Callable[..., Any] | None = _slot(_GROWTH)
    partition_growth_owner_preview: Callable[..., Awaitable[Any]] | None = _slot(_GROWTH)
    growth_review_timeline_override: Callable[..., Any] | None = _slot(_GROWTH)
    validate_growth_owner_command_readonly: (
        Callable[..., Awaitable[Any]] | None
    ) = _slot(_GROWTH)
    # 器具出入库事件（登记方声明哪几种记录是这类事件）：写入被内核拦下时 → 带最接近正式单据逐件差额的审核风险。
    warehouse_event_record_types: Any = _slot(_INVENTORY)
    warehouse_event_apply_error_risk: Callable[..., Awaitable[Any]] | None = _slot(_INVENTORY, absent=_nothing_async)
    TRADE_ADAPTER_RECORD_TYPES: Any = _slot(_TRADE_ADAPTER, absent=frozenset())
    apply_trade_record: Callable[..., Awaitable[Any]] | None = _slot(
        _TRADE_ADAPTER
    )
    preview_trade_record: Callable[..., Awaitable[Any]] | None = _slot(
        _TRADE_ADAPTER
    )
    apply_mail_evidence_link: Callable[..., Awaitable[Any]] | None = _slot(_MAIL)
    preview_mail_evidence_link: Callable[..., Awaitable[Any]] | None = _slot(_MAIL)
    spec_text_variants: Callable[..., Any] | None = _slot(_MASTER_DATA)
    structure_trade_record_payload: Callable[..., Awaitable[Any]] | None = _slot(
        _MASTER_DATA
    )
    MaterialInventoryEventError: type[Exception] | None = _slot(_INVENTORY)
    submit_material_move: Callable[..., Awaitable[Any]] | None = _slot(_INVENTORY)
    material_message_source: Callable[..., Any] | None = _slot(_INVENTORY)
    preview_warehouse_event_payload: Callable[..., Awaitable[Any]] | None = _slot(
        _INVENTORY
    )
    readback_warehouse_event_payload: Callable[..., Awaitable[Any]] | None = _slot(
        _INVENTORY
    )
    preview_office_daily_report_payload: Callable[..., Awaitable[Any]] | None = _slot(
        _OFFICE_DAILY
    )
    processing_chain_record_types: Any = _slot(_PROCESSING)
    apply_processing_chain_result: Callable[..., Awaitable[Any]] | None = _slot(
        _PROCESSING
    )
    preview_processing_chain_result: Callable[..., Awaitable[Any]] | None = _slot(
        _PROCESSING
    )
    processing_event_package_spec_conflict: Callable[..., Awaitable[Any]] | None = _slot(
        _PROCESSING, absent=_nothing_async
    )
    processing_pickup_requirement_risk: Callable[..., Any] | None = _slot(_PROCESSING, absent=_nothing)
    processing_slice_count_error_risk: Callable[..., Any] | None = _slot(_PROCESSING, absent=_nothing)
    processing_correction_override: Callable[..., Any] | None = _slot(_PROCESSING)
    processing_pickup_confirmed_crystal_ids: Callable[..., Any] | None = _slot(_PROCESSING)
    partition_processing_owner_preview: Callable[..., Awaitable[Any]] | None = _slot(_PROCESSING, absent=None)
    match_recorded_processing_task: Callable[..., Awaitable[Any]] | None = _slot(_PROCESSING)
    processing_source_row_keys: Callable[..., Any] | None = _slot(_PROCESSING)
    normalize_low_risk_processing_tasks: Callable[..., Awaitable[Any]] | None = (
        _slot(_PROCESSING)
    )
    readback_finished_product_quality_totals: (
        Callable[..., Awaitable[Any]] | None
    ) = _slot(_PROCESSING)
    SalesReturnCaseError: type[Exception] | None = _slot(_SALES)
    apply_sales_return_case_source_link: Callable[..., Awaitable[Any]] | None = _slot(
        _SALES
    )
    apply_return_case_evidence: Callable[..., Awaitable[Any]] | None = _slot(_SALES)
    preview_sales_return_case_source_link: Callable[..., Awaitable[Any]] | None = _slot(
        _SALES
    )
    preview_return_case_evidence: Callable[..., Awaitable[Any]] | None = _slot(_SALES)
    mail_business_note_return_case_id: Callable[..., Any] | None = _slot(_SALES)
    preview_mail_business_note_source_link: Callable[..., Awaitable[Any]] | None = (
        _slot(_SALES)
    )
    apply_procurement_payment_evidence_payload: (
        Callable[..., Awaitable[Any]] | None
    ) = _slot(_PROCUREMENT_SETTLEMENT)
    preview_procurement_invoice_payload: Callable[..., Awaitable[Any]] | None = _slot(
        _PROCUREMENT
    )
    preview_procurement_payment_evidence_payload: (
        Callable[..., Awaitable[Any]] | None
    ) = _slot(_PROCUREMENT_SETTLEMENT)
    normalize_material_command: Callable[..., Awaitable[Any]] | None = _slot(
        _INVENTORY
    )
    normalize_warehouse_event_command: Callable[..., Awaitable[Any]] | None = _slot(
        _INVENTORY
    )


@dataclass(frozen=True)
class SemanticPreparation:
    """One customer's fixed preparation stages and independent checkpoint path."""

    prepare_payload: Callable[..., tuple[dict[str, Any], dict[str, Any] | None]]
    prepare_candidates: Callable[..., tuple[list[dict[str, Any]], list[Any]]]
    prepare_checkpoint_payload: Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class AnsweredReviewAction:
    arguments_schema: dict[str, Any]
    prepare: Callable[..., dict[str, Any]]
    legacy_flag: bool = False


@dataclass(frozen=True)
class CompilerPolicyContribution:
    module_id: str
    typed: TypedCompilePolicy = TypedCompilePolicy()
    deterministic: DeterministicContextPolicy = DeterministicContextPolicy()
    context_data: ContextDataPolicy = ContextDataPolicy()
    semantic: SemanticCompilePolicy = SemanticCompilePolicy()
    services: AgentServicesPolicy = AgentServicesPolicy()
    owner: OwnerPolicy = OwnerPolicy()
    answered_review_actions: dict[str, dict[str, AnsweredReviewAction]] = field(default_factory=dict)
    formal_fact_types_by_record_type: dict[str, frozenset[str]] = field(default_factory=dict)
    preparation: SemanticPreparation | None = None
    compile_owner_payload: Callable[..., None] | None = None


@dataclass(frozen=True)
class CompilerPolicy:
    spec_only: bool
    typed: TypedCompilePolicy
    deterministic: DeterministicContextPolicy
    context_data: ContextDataPolicy
    semantic: SemanticCompilePolicy
    services: AgentServicesPolicy
    owner: OwnerPolicy
    answered_review_actions: dict[tuple[str, str], dict[str, AnsweredReviewAction]] = field(default_factory=dict)
    formal_fact_types_by_record_type: dict[str, frozenset[str]] = field(default_factory=dict)
    preparation: SemanticPreparation | None = None
    compile_owner_payload: Callable[..., None] | None = None


_POLICY_GROUP_TYPES = {
    "typed": TypedCompilePolicy,
    "deterministic": DeterministicContextPolicy,
    "context_data": ContextDataPolicy,
    "semantic": SemanticCompilePolicy,
    "services": AgentServicesPolicy,
    "owner": OwnerPolicy,
}


def _slot_provider(group: str, slot: Any, *, mail_provider: str) -> str:
    module_id = str(slot.metadata.get("module_id") or "")
    if not module_id:
        raise ValueError(f"compiler_policy_slot_unowned:{group}.{slot.name}")
    if module_id == _MAIL:
        return mail_provider
    return _module_leaf(module_id)


def assemble_compiler_policy(registry: Any) -> CompilerPolicy:
    """Merge contributions; every enabled provider fills exactly its own slots."""

    merged: dict[str, dict[str, Any]] = {group: {} for group in _POLICY_GROUP_TYPES}
    preparation = None
    compile_owner_payload = None
    mail_owners = [
        _module_leaf(module["module_id"])
        for module in registry.payload.get("modules", [])
        if any(row["record_type"] == "po_order" for row in (module.get("ownership") or {}).get("record_types", []))
    ]
    if len(mail_owners) > 1:
        raise ValueError("compiler_policy_mail_owner_ambiguous")
    mail_provider = next(iter(mail_owners), _MAIL)
    enabled_providers: set[str] = set()
    answered_review_actions: dict[tuple[str, str], dict[str, AnsweredReviewAction]] = {}
    formal_fact_types: dict[str, set[str]] = {}
    from .contributions import agent_provider_modules

    for module in agent_provider_modules(registry):
        module_id = module["module_id"]
        capability = f"agent.compiler_policy.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(
            capability, "compiler_policy_contribution"
        )()
        if (
            not isinstance(contribution, CompilerPolicyContribution)
            or contribution.module_id != module_id
        ):
            raise ValueError(f"compiler_policy_provider_mismatch:{module_id}")
        enabled_providers.add(module_id)
        if contribution.answered_review_actions:
            owned_records = {
                row["record_type"]: row for row in (module.get("ownership") or {}).get("record_types", [])
            }
            for record_type, actions in contribution.answered_review_actions.items():
                claim = owned_records.get(record_type) or {}
                owner = claim.get("canonical_writer") or claim.get("owner_ref")
                if not owner:
                    raise ValueError(f"answered_review_actions_foreign_owner:{module_id}:{record_type}")
                answered_review_actions[owner, record_type] = dict(actions)
        if contribution.formal_fact_types_by_record_type:
            for record_type, fact_types in contribution.formal_fact_types_by_record_type.items():
                formal_fact_types.setdefault(str(record_type), set()).update(
                    str(item) for item in fact_types if str(item)
                )
        if contribution.compile_owner_payload is not None:
            if not callable(contribution.compile_owner_payload):
                raise ValueError(f"compiler_policy_compile_owner_payload_invalid:{module_id}")
            if compile_owner_payload is not None:
                raise ValueError("compiler_policy_compile_owner_payload_duplicate")
            compile_owner_payload = contribution.compile_owner_payload
        if contribution.preparation is not None:
            if not isinstance(contribution.preparation, SemanticPreparation) or not all(
                callable(getattr(contribution.preparation, member.name))
                # Optional stages default to None.
                or (member.default is None and getattr(contribution.preparation, member.name) is None)
                for member in fields(SemanticPreparation)
            ):
                raise ValueError(f"compiler_policy_preparation_invalid:{module_id}")
            if preparation is not None:
                raise ValueError("compiler_policy_preparation_duplicate")
            preparation = contribution.preparation
        for group, group_type in _POLICY_GROUP_TYPES.items():
            contributed = getattr(contribution, group)
            for slot in fields(group_type):
                value = getattr(contributed, slot.name)
                if value is None:
                    continue
                if _slot_provider(group, slot, mail_provider=mail_provider) != _module_leaf(module_id):
                    raise ValueError(
                        f"compiler_policy_slot_foreign:{group}.{slot.name}:{module_id}"
                    )
                merged[group][slot.name] = value
    enabled_provider_leaves = {_module_leaf(mid) for mid in enabled_providers}
    assembled = {}
    for group, group_type in _POLICY_GROUP_TYPES.items():
        values: dict[str, Any] = {}
        for slot in fields(group_type):
            provider = _slot_provider(group, slot, mail_provider=mail_provider)
            value = merged[group].get(slot.name)
            if value is None:
                if provider in enabled_provider_leaves:
                    raise ValueError(
                        f"compiler_policy_slot_missing:{group}.{slot.name}"
                    )
                value = slot.metadata["absent"] if "absent" in slot.metadata else AbsentModuleSlot(
                    module_id=provider, group=group, slot=slot.name, registry=registry,
                )
            values[slot.name] = value
        assembled[group] = group_type(**values)
    return CompilerPolicy(
        spec_only="platform.agent_runtime" in enabled_providers,
        **assembled, preparation=preparation, compile_owner_payload=compile_owner_payload,
        answered_review_actions=answered_review_actions,
        formal_fact_types_by_record_type={
            key: frozenset(values) for key, values in formal_fact_types.items()
        },
    )


def compiler_policy() -> CompilerPolicy:
    """The installed Host's assembled compiler policy slots."""

    from .agent_host import installed_agent_host

    return installed_agent_host().compiler_policy


def same_batch_dependencies(compiled: Any) -> dict[str, tuple[str, ...]]:
    """同批里要等别的命令先写完才认得出原单的：{命令: 要等的命令}。交单试核对跳过它们，正式写账排在后面并重查一次。"""

    semantic = compiler_policy().semantic
    kinds = {candidate.record_type for candidate in compiled.candidates}
    return {
        **(semantic.same_batch_relation_dependencies(compiled) if "sales_batch" in kinds else {}),
        **same_batch_fees({"candidate_ref": item.candidate_ref, "record_type": item.record_type,
                           "source_refs": item.source_refs, "facts": item.command.get("payload") or {}}
                          for item in compiled.candidates),
    }


def same_batch_fees(records: Any) -> dict[str, tuple[str, ...]]:
    """同批外发带的加工费：{费用记录: 外发记录}。它是外发的附属：等外发先写，也不和外发争来源的主件。"""

    records = [{**item, "source_refs": item.get("source_refs") or (), "facts": item.get("facts") or {}} for item in records]
    if not any(item.get("record_type") == "procurement_batch" for item in records):
        return {}
    return compiler_policy().semantic.same_batch_fee_dependencies(records)


def semantic_preparation() -> SemanticPreparation:
    """Require the selected Host's preparation provider, without a default."""

    preparation = compiler_policy().preparation
    if preparation is None:
        raise ValueError("compiler_policy_semantic_preparation_missing")
    return preparation


def warehouse_event_record_types() -> frozenset[str]:
    """登记方声明的器具出入库事件记录类型；提供模块没开（通用档案）就是空集，不读空插槽。"""

    owner = compiler_policy().owner
    if not owner.provided("warehouse_event_record_types"):
        return frozenset()
    return frozenset(owner.warehouse_event_record_types or ())


def generic_compiler_policy(module_id: str) -> CompilerPolicyContribution:
    """通用岗位只转交已装规格。预处理不能补猜业务事实或产生写权。"""
    from copy import deepcopy
    from .business_agent_registry import get_runtime_record_spec, owner_payload_schema_for_record

    def checkpoint(semantic_payload, *, agent_name, source_catalog, window_result=False):
        from .agent_runtime_bindings import GENERIC_READER
        if agent_name != GENERIC_READER or not source_catalog:
            raise ValueError("未启用收件岗位或缺少原始来源")
        return deepcopy(semantic_payload)

    def prepare_payload(*, agent_name, semantic_payload, source_catalog, tool_bundle, **_):
        return checkpoint(semantic_payload, agent_name=agent_name, source_catalog=source_catalog), tool_bundle

    def prepare_candidates(*, semantic_payload, agent_name, **_):
        candidates = list(semantic_payload.get("candidates") or [])
        for candidate in candidates:
            if not isinstance(candidate, dict) or get_runtime_record_spec(
                candidate.get("record_type"), agent_name=agent_name
            ) is None:
                raise ValueError("该岗位没有对应记录规格")
        return candidates, []

    def materialize(*, spec, payload, source_refs, source_catalog, **_):
        from .agent_host import get_business_write_owner
        from .agent_runtime_bindings import GENERIC_READER
        if (spec is not get_runtime_record_spec(spec.record_type, agent_name=GENERIC_READER)
                or not source_refs or not set(source_refs) <= source_catalog.keys()):
            raise ValueError("未绑定原始来源或规格")
        if spec.effect == "write":
            owner = get_business_write_owner(spec.owner_record_type or "")
            if not owner or owner.canonical_writer != spec.canonical_owner or not spec.owner_preview:
                raise ValueError("未启用负责方预览")
        # 与后续 OwnerCommand 校验和预览同源，绝不执行载荷中传入的方法。
        allowed = owner_payload_schema_for_record(spec.record_type)["properties"]
        if set(payload) - set(allowed):
            raise ValueError("存在未登记的业务栏位")

    return CompilerPolicyContribution(
        module_id=module_id, compile_owner_payload=materialize,
        preparation=SemanticPreparation(prepare_payload, prepare_candidates, checkpoint),
    )
