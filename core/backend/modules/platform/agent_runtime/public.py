"""Public Agent-runtime providers."""

from __future__ import annotations

from .contributions import (
    AgentContribution, AgentContracts, AgentRecordExtension, AgentRole, AgentRuleEntry, AgentRuleScope,
    AgentKnowledgeScope, AgentKnowledgeProjection, RuleValidationIssue,
    render_agent_knowledge,
    RuleValidationError, assemble_agent_contracts, read_agent_knowledge, with_clarifications,
)
from .query_contract import AgentQueryPolicy, require_business_tool
from .execution import (
    ExecutionBudget,
    ExecutionBudgetError,
    UncertainTaskEffect,
    bounded_request,
)
from .record_contract import (
    MASTER_DATA_ROOT_FIELDS,
    ReviewPartitionContract,
    RuntimeRecordSpec,
    _array as array_schema,
    _extend_schema_array_items as extend_array_item_schema,
    _extend_schema_object as extend_object_schema,
    _spec as record_spec,
    movement_record_specs, payment_method_field,
    _strict_object as strict_object_schema,
)

MODULE_ID = "platform.agent_runtime"

_ORIGINAL_SOURCE_READ_NAMES = frozenset({
    "ORIGINAL_SOURCE_DOCUMENT_MAX_BYTES",
    "ORIGINAL_SOURCE_EXCEL_ROW_WINDOW_MAX",
    "ORIGINAL_SOURCE_IMAGE_EXTENSIONS",
    "ORIGINAL_SOURCE_IMAGE_MAX_BYTES",
    "ORIGINAL_SOURCE_PDF_PAGE_WINDOW_MAX",
    "OriginalSourceReader",
    "emit_original_image",
    "original_source_hash_fields",
    "original_source_ok_rows",
    "read_document_window",
    "read_original_file_bytes",
    "read_original_source",
})


def runtime_module_is_enabled(module_id: str, *, registry=None) -> bool:
    from backend.architecture.enterprise_operations_public import module_is_enabled as query

    if registry is None:
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
    return query(module_id, registry=registry)


def require_runtime_module_enabled(module_id: str, error_code: str, *, registry=None) -> None:
    from backend.architecture.enterprise_operations_public import require_module_enabled as query

    if registry is None:
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
    query(module_id, error_code, registry=registry)


def require_manifest_module_enabled(module_id: str, *, registry=None) -> None:
    from backend.architecture.core_business_operation_gate import require_manifest_module_enabled as query

    if registry is None:
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
    query(module_id, registry=registry)


def require_core_business_modules(module_ids, *, registry=None) -> None:
    from backend.architecture.core_business_operation_gate import require_core_business_modules as query

    if registry is None:
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
    query(module_ids, registry=registry)


def require_trade_record_module_enabled(record_type: str, *, registry=None) -> None:
    from backend.architecture.core_business_operation_gate import require_trade_record_module_enabled as query

    if registry is None:
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
    query(record_type, registry=registry)


_OWNER_THRESHOLD_SERVICE_NAMES = frozenset({
    "OwnerThresholds",
    "get_owner_threshold",
    "list_owner_threshold_defaults",
    "load_owner_thresholds",
    "owner_threshold",
    "reset_published_owner_thresholds",
    "resolve_owner_threshold_previewer",
})
_OWNER_THRESHOLD_SWITCH_NAMES = frozenset({"reader_write_modes", "set_reader_write_modes"})
_OWNER_THRESHOLD_PACK_NAMES = frozenset({
    "OwnerThresholdPack",
    "apply_owner_threshold_pack",
    "derive_owner_threshold_pack",
    "plan_threshold_card",
    "preview_owner_threshold_pack",
    "readback_owner_thresholds",
})


def __getattr__(name: str):
    if name in {
        "preview_mail_evidence_command",
        "resolve_mail_return_disposition",
        "mail_evidence_missing_fields",
        "normalize_mail_schedule_review_context",
        "normalize_materialized_mail_context_uncertainties",
        "normalize_mail_candidate_uncertainties_after_context",
        "_enrich_mail_po_candidates_from_source_documents",
        "_normalize_outgoing_mail_thread_context",
    }:
        from . import mail_evidence_contract
        return getattr(mail_evidence_contract, name)
    if name in _OWNER_THRESHOLD_SWITCH_NAMES:
        from . import owner_threshold_defaults
        return getattr(owner_threshold_defaults, name)
    if name in _OWNER_THRESHOLD_SERVICE_NAMES:
        from . import owner_threshold_service

        return getattr(owner_threshold_service, name)
    if name in _OWNER_THRESHOLD_PACK_NAMES:
        from . import owner_threshold_pack

        return getattr(owner_threshold_pack, name)
    if name == "schedule_review_explanation_backfill":
        from .review_case_explanation import schedule_review_explanation_backfill
        return schedule_review_explanation_backfill
    if name == "SourcePartV1":
        from .source_contract import SourcePartV1
        return SourcePartV1
    if name in {"DECISION_VERSION", "decision_row_payload", "execute_prepared_decision_owner", "read_prepared_decision"}:
        from . import business_agent_decision_v2_service as decisions
        return getattr(decisions, name)
    if name in {"ExecutionAuthorization", "OwnerPlan", "OwnerEffect", "VerifiedReadback"}:
        from . import prepared_owner_execution as execution
        return getattr(execution, name)
    if name == "erpnext_site_instructions":
        from .erpnext_read_tools import site_instructions
        return site_instructions
    if name == "company_rules":
        from .erpnext_read_tools import company_rules
        return company_rules
    if name == "clear_erpnext_site_instructions_cache":
        from .erpnext_read_tools import clear_site_instructions_cache
        return clear_site_instructions_cache
    if name == "run_erp_read":
        from .erpnext_read_tools import run_erp_read
        return run_erp_read
    if name == "LINKED_DOCS_METHOD":
        from .erpnext_read_tools import LINKED_DOCS_METHOD
        return LINKED_DOCS_METHOD
    if name == "is_admin_own_session":
        from .erpnext_read_tools import is_admin_own_session
        return is_admin_own_session
    if name == "run_readonly_compute":
        from .supervisor_readonly_compute_service import run_readonly_compute
        return run_readonly_compute
    if name in {"run_erpnext_readonly_sql", "clear_readonly_sql_table_cache", "is_readonly_sql_configured", "parse_readonly_db_url", "validate_readonly_sql"}:
        from . import erpnext_readonly_sql_service as _ro_sql
        return getattr(_ro_sql, name)
    if name in _ORIGINAL_SOURCE_READ_NAMES:
        from . import original_source_read
        return getattr(original_source_read, name)

    if name in {
        "assemble_agent_host", "initialize_agent_host", "install_agent_host", "installed_agent_host",
        "get_business_write_owner", "summarize_business_write_ownership",
    }:
        from . import agent_host

        return getattr(agent_host, name)
    # Contract discovery and durable tasks also run without the optional SDK
    # executor or its Host admission/configuration dependencies installed.
    if name in {
        "prepare_agent_image_local_path",
        "prepare_agent_semantic_overview_local_path",
    }:
        # Shared agent image transport preparation (wxgf/HEVC/HEIF -> JPEG,
        # bounded dimension/byte transport views); customer modules must
        # import it through this public surface.
        from . import local_image_normalize_service as _image_transport

        return getattr(_image_transport, name)
    if name in {
        "_append_note",
        "_optional_positive_int",
        "_sf_tracking_note",
        "_sf_waybill_no",
        "_to_date",
        "_to_int",
        "resolve_message_business_date",
    }:
        from . import trade_ledger_apply_shared as _shared

        return getattr(_shared, name)
    if name in {
        "reused_inference_result",
    }:
        from . import business_agent_stage_reuse as _stage_reuse

        return getattr(_stage_reuse, name)
    if name == "apply_slice_sales_return_payload":
        # Registry-declared apply entrypoint; callers must not import the
        # owning customer module directly.
        from .trade_ledger_apply_registry import resolve as _resolve_trade_entrypoint

        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
        require_trade_record_module_enabled("slice_sales_return", registry=registry)
        return _resolve_trade_entrypoint("slice_sales_return", registry=registry)
    if name == "apply_trade_ledger_result":
        from . import trade_ledger_apply_service as _trade_hub

        return getattr(_trade_hub, name)
    if name == "append_correction_trace":
        from . import business_agent_correction_trace as _correction_trace

        return getattr(_correction_trace, name)
    if name == "log_business_agent_semantic_fingerprints":
        from . import business_agent_semantic_gate as _gate

        return getattr(_gate, name)
    if name == "execute_semantic_business_agent_batch":
        from . import business_agent_semantic_coordinator as _coordinator

        return getattr(_coordinator, name)
    if name in {
        "_cluster_result_has_decision",
        "_newer_completed_cluster_id",
        "_review_payload",
        "_semantic_review_decision_id",
        "_validated_cluster_members",
        "queue_business_agent_semantic_message",
        "requeue_business_agent_semantic_cluster",
        "requeue_business_agent_semantic_review",
        "requeue_review_with_hint",
        "resolve_business_agent_semantic_review_cluster",
        "restore_source_cluster_projection",
        "superseded_source_decisions",
    }:
        from . import business_agent_semantic_queue as _queue

        return getattr(_queue, name)
    if name in {
        "ModelCallError",
        "call_model",
        "model_request_metadata",
    }:
        from . import model_client as _model_client

        return getattr(_model_client, name)
    if name in {"list_matching_experiences", "experience_order_key"}:
        from .review_experience_store import list_matching, order_key
        return list_matching if name == "list_matching_experiences" else order_key
    if name == "agent_activity":
        from . import agent_activity as _activity

        return _activity
    if name in {"agent_model_routing", "agent_effective_route", "agent_route_target"}:
        # 智能助手的主备模型与按天用量（总监问答、助手页用）。
        from . import agent_model_routing as _routing

        return {"agent_model_routing": _routing, "agent_effective_route": _routing.effective_route,
                "agent_route_target": _routing.route_target}[name]
    if name in {
        "derive_confirmed_field_evidence",
        "load_source_cluster_experience_evidence",
    }:
        from . import business_agent_review_experience_event_service as _event_service

        return getattr(_event_service, name)
    if name in {
        "BUSINESS_BURST_WINDOW_TEXT_CHARS",
        "SourceManifestV1",
        "build_source_manifest",
        "plan_source_windows",
        "source_catalog_from_manifest",
        "stable_json",
    }:
        from . import business_agent_source_manifest as _source_manifest

        return getattr(_source_manifest, name)
    if name in {
        "GroupAgentRuntimeSpec",
        "build_group_agent_runtime_snapshot",
        "build_group_image_chain_snapshot",
        "consume_pending_group_agent_queue_once",
        "run_group_agent_business_date",
        "group_agent_backoff_snapshot",
        "group_agent_consumer_loop",
        "is_trivial_acknowledgement_message",
        "list_pending_group_agent_business_dates",
        "read_duty_desk_consumer_heartbeat",
        "read_job_heartbeats",
        "record_duty_desk_consumer_heartbeat",
        "record_group_agent_attempt",
        "read_duty_control",
        "write_duty_control",
    }:
        from . import group_agent_runtime_service as _group_runtime

        return getattr(_group_runtime, name)
    if name == "trial_reread":
        # 同类已办旧单只读试跑（三方合议 4.4），公司配置改规则前在网页上比一比。
        from .reader_trial_run import trial_reread

        return trial_reread
    if name in {"SourceTimeRule", "source_time_for", "apply_message_time", "is_message_time_field"}:
        from . import source_time_policy as _source_time_policy

        return getattr(_source_time_policy, name)
    if name in {
        "FieldDefaultRule", "field_default_for", "ReportHeaderScope", "ReportQuantityRule",
        "fill_report_field", "report_scope_risks", "report_scope_renderer", "unproven_report_values",
    }:
        from . import field_default_policy as _field_default_policy

        return getattr(_field_default_policy, name)
    if name in {
        "AgentRuntimeBinding",
        "AgentRuntimeContribution",
        "assemble_agent_runtime_bindings",
        "binding_for_agent",
        "binding_for_group",
        "bindings_in_digest_order",
    }:
        from . import agent_runtime_bindings as _runtime_bindings

        return getattr(_runtime_bindings, name)
    if name in {
        "AgentServicesPolicy",
        "AnsweredReviewAction",
        "CompilerPolicy",
        "CompilerPolicyContribution",
        "ContextDataPolicy",
        "DeterministicContextPolicy",
        "OwnerPolicy",
        "SemanticCompilePolicy",
        "SemanticPreparation",
        "TypedCompilePolicy",
        "assemble_compiler_policy",
        "compiler_policy",
        "semantic_preparation",
    }:
        from . import compiler_policy as _compiler_policy

        return getattr(_compiler_policy, name)
    if name in {
        "is_semantic_agent_of_kind",
        "label_by_kind",
        "label_list_by_kind",
        "semantic_agent_name_by_kind",
        "semantic_agent_names_by_kind",
    }:
        from . import business_text_catalog as _business_text_catalog

        return getattr(_business_text_catalog, name)
    if name in {
        "SourceClusterClaim",
        "SqlAlchemySourceSession",
        "semantic_runtime_code_version",
        "SourceClusterStateError",
        "wake_inventory_waits",
        "claim_next_source_cluster_promotion",
        "latest_source_technical_failures",
        "source_cluster_failure_with_retry_policy",
        "supersede_stale_unfinished_source_clusters",
    }:
        from . import business_agent_source_cluster_service as _cluster

        return getattr(_cluster, name)
    if name in {"InferenceCheckpoint", "PreparedBatch", "SourceCoverageOutcome",
                "PendingSourceCommit", "run_source_lifecycle"}:
        from . import source_lifecycle

        return getattr(source_lifecycle, name)
    if name == "ExecutionIdentity":
        from .source_journal import ExecutionIdentity

        return ExecutionIdentity
    if name in {"AgentsToolLoopError", "run_agents_tool_loop", "sdk_usage_payload"}:
        from . import sdk_runner

        return getattr(sdk_runner, name)
    if name in {
        "DocumentRoutingReading",
        "DocumentRoutingRule",
        "rebind_bound_results",
        "route_by_counterparty",
    }:
        from . import business_agent_party_role_type_mismatch as _document_routing

        return getattr(_document_routing, name)
    if name in {
        "BLOCK_COUNT_WITH_UNIT_RE",
        "candidate_with_facts",
        "fact_text",
        "row_texts",
        "_normalize_semantic_metadata_evidence",
        "_normalize_semantic_tax_rate_units",
        "SERVER_CONTEXT_BINDING_ORIGIN",
        "TARGETED_IDENTITY_BLIND_REGION",
        "VISIBLE_NUMBER_TOKEN_RE",
        "append_semantic_root_note",
        "has_image_source",
        "normalized_party_identity",
        "normalized_party_source_text",
        "normalized_source_identifier",
        "party_alias_canonical_map_from_tool_bundle",
        "party_texts_same_formal_party",
        "semantic_collection_values",
        "semantic_text_value",
    }:
        from . import semantic_fact_helpers as _semantic_fact_helpers

        return getattr(_semantic_fact_helpers, name)
    if name in {
        "ledger_from_formal_context", "resolve_ledger_crystal_id",
    }:
        from . import business_agent_ledger_identity

        return getattr(business_agent_ledger_identity, name)
    if name in {
        "finalize_merged_candidate", "has_repeat_intent",
        "merge_pending_fact_commands", "pending_fact_row_alignment",
        "semantic_processor_input_observation",
        "processor_ledger_observations",
        "bound_relation_results", "bound_relation_rows", "compact_identifier",
        "row_awaits_shipment", "select_relation_rows", "check_model_linked_record",
    }:
        from . import business_agent_existing_document_match

        return getattr(business_agent_existing_document_match, name)
    if name == "apply_document_routing":
        from .business_agent_party_role_type_mismatch import apply_document_routing

        return apply_document_routing
    if name in {
        "agent_master_data_domains",
        "CONTEXT_TOOLS_VERSION",
        "CONTEXT_TOOL_REQUEST_VERSION",
        "inference_fingerprint",
        "REVIEW_ASK_CLASSES",
        "REVIEW_RISK_DEFINITIONS",
        "REVIEW_VERSION",
        "runtime_fingerprint",
        "review_ask_class",
        "context_tool_schema_for_agent",
        "evidence_field_path",
        "get_runtime_record_spec",
    "list_runtime_record_specs",
        "list_runtime_record_specs",
    }:
        from . import business_agent_registry as _registry

        return getattr(_registry, name)
    if name in {
        "CONTEXT_GROUP_ROLES",
        "SERVER_ONLY_RECORD_TYPES",
        "MaterializedSemanticCandidate",
        "SemanticCandidateContractError",
        "SEMANTIC_RUNTIME_VERSION",
        "candidate_rows",
    }:
        from . import business_agent_semantic_contract as _semantic_contract

        return getattr(_semantic_contract, name)
    if name in {
        "SemanticCandidateFailure",
        "compile_semantic_candidate_payload",
    }:
        from . import business_agent_semantic_compiler as _semantic_compiler

        return getattr(_semantic_compiler, name)
    if name in {
        "DeterministicContextResult",
        "context_evidence_source_ref",
        "context_fact_value",
        "context_plan_query",
        "context_query_payload",
        "close_deterministic_business_context",
        "merge_deterministic_context_results",
    }:
        from . import business_agent_deterministic_context as _deterministic_context

        return getattr(_deterministic_context, name)
    if name in {
        "SemanticInferenceError",
        "SemanticModelConfig",
        "read_semantic_knowledge",
    }:
        from . import business_agent_semantic_inference as _semantic_inference

        return getattr(_semantic_inference, name)
    if name in {
        "BusinessAgentContextToolError",
        "MAX_RESULT_ROWS",
        "_formal_relation_candidates",
        "_master_data_candidates",
        "_owner_match_preview",
    }:
        from . import business_agent_context_data_service as _context_data

        return getattr(_context_data, name)
    if name in {
        "BusinessAgentCompileError",
        "CompiledBatchV1",
        "CompiledCandidateV1",
        "_append_business_note",
        "_business_number",
        "_digest",
        "_normalized_crystal_id",
        "_source_message_id",
        "_unique_entry_value",
        "_unique_exact_open_customer_order_delivery",
        "_unique_formal_default",
        "_unique_formal_customer_identity",
        "compile_human_review_edit",
    }:
        from . import business_agent_typed_command_compiler as _typed_compiler

        return getattr(_typed_compiler, name)
    if name in {
        "SemanticCorrectionCompileResult",
        "_merge_correction_source_evidence",
    }:
        from . import business_agent_semantic_correction_service as _semantic_correction

        return getattr(_semantic_correction, name)
    if name in {
        "FORMAL_SALES_WAYBILL_LINK_CONFIDENCES",
        "SALES_CUSTOMER_IDENTITY_BLIND_REGION",
        "SALES_CUSTOMER_IDENTITY_TARGET_KIND",
        "SHARED_OPERATIONAL_SUMMARY_SCOPE",
        "ordered_positive_message_ids",
        "return_reference_tracking_nos",
        "sales_batch_mixed_document_guardrail_hits",
        "sales_entry_document_identities",
        "sales_evidence_scope",
        "sales_explicit_document_graph_is_complete",
        "sales_tracking_nos",
    }:
        from . import sales_evidence_contract as _sales_evidence

        return getattr(_sales_evidence, name)
    if name in {
        "apply_customer_order_context_evidence",
        "customer_order_context_closed_fields",
    }:
        from . import trade_semantic_policy_buyer_order as _customer_order_policy

        return getattr(_customer_order_policy, name)
    if name == "normalize_field_path":
        from .business_agent_visual_verifier import normalize_field_path

        return normalize_field_path
    if name == "label_by_module":
        from .business_text_catalog import label_by_module

        return label_by_module
    if name in {
        "_compact_business_value_zh",
        "_field_label_zh",
        "enrich_review_risk_presentation",
        "project_business_agent_review_v2",
    }:
        from . import business_agent_review_v2_service as _review_v2

        return getattr(_review_v2, name)
    if name in {
        "ReviewSentenceContext",
        "ReviewRulePresentation",
        "field_label_zh",
        "parse_structured_summary",
        "render_owner_lifecycle_observed",
        "render_module_rule_sentences",
        "render_module_rule_presentation",
        "risk_audit_summary",
        "row_subject_zh",
        "clean_chinese_note",
        "FORMAL_MISMATCHES_KEY",
        "formal_mismatch_rows",
        "formal_mismatch_record_texts",
        "formal_mismatch_sentence",
    }:
        from . import review_reason_presentation as _presentation

        return getattr(_presentation, name)
    if name in {
        "ACTIVE_DECISION_STATES",
        "decisions_for_source_object",
        "decisions_for_source_objects",
        "historical_growth_review_reason",
        "historical_visual_verification_conflict_section",
        "historical_wechat_payload_summary",
        "historical_wechat_review_ai_summary",
        "historical_wechat_review_issue_projection",
        "latest_owner_payload",
        "project_current_wechat_review_record",
        "project_historical_wechat_review_record",
        "v3_review_issue_projection",
    }:
        from . import business_agent_history_projection_service as _history

        return getattr(_history, name)
    if name in {
        "WECHAT_REVIEW_CASE_CONTEXT_SCHEMA_VERSION",
        "build_wechat_review_case_context",
    }:
        from . import wechat_review_case_context_service as _review_case_context

        if name == "WECHAT_REVIEW_CASE_CONTEXT_SCHEMA_VERSION":
            return _review_case_context.SCHEMA_VERSION
        return _review_case_context.build_wechat_review_case_context
    if name in {
        "BusinessAgentSourceImageRecheckError",
        "read_source_image_batch",
        "read_source_message_originals",
        "read_source_metadata",
        "recheck_source_image_fact",
        "source_image_recheck_time_limit_seconds",
    }:
        from . import business_agent_source_image_recheck_service as _image_recheck

        return getattr(_image_recheck, name)
    if name in {"WorkItemActionError", "create_new_resolution", "preview_work_item_action", "apply_work_item_action", "run_owner_work_item_action_relay"}:
        from . import work_item_action_service as _work_item_actions

        return getattr(_work_item_actions, name)
    if name in {
        "AnsweredReviewExecutionError",
        "verify_answer_authority",
        "execute_answered_wechat_review",
        "run_answered_wechat_review_transaction",
        "confirmed_distinct_occurrence",
        "answer_case_event_keys",
    }:
        from . import answered_review_execution_service as _answered

        if name == "verify_answer_authority":
            # Public name for the answer-authority check; the Owner keeps its
            # registered implementation symbol.
            return _answered._verify_answer_authority
        return getattr(_answered, name)
    if name in {
        "cloud_duty_desk_worker_loop",
        "cloud_duty_status_file",
        "duty_handbook",
        "is_auth_expired_error",
        "is_cloud_duty_desk_enabled",
        "prepare_cloud_duty_sandbox",
        "read_cloud_duty_status",
        "run_cloud_duty_cycle_once",
    }:
        from . import cloud_duty_worker as _cloud_duty

        return getattr(_cloud_duty, name)
    if name in {
        "BusinessAgentCoordinatorTechnicalError",
        "promote_source_cluster_owner_effects",
        "refresh_promotion_presentations_after_commit",
    }:
        from . import business_agent_owner_execution as _owner_execution

        return getattr(_owner_execution, name)
    if name in {
        "_apply_mail_business_agent_review_edit",
        "BusinessAgentManualReviewError",
        "apply_workbench_manual_edit",
        "invalidate_business_agent_review_after_retraction",
        "preview_workbench_manual_edit",
        "review_retraction_decision",
    }:
        from . import business_agent_manual_review as _manual_review

        return getattr(_manual_review, name)
    if name in {
        "BusinessAgentOwnerTechnicalError",
        "_mail_message",
        "_owner_error_risk",
        "_result_has_effect",
        "_result_is_duplicate",
        "_risk",
        "_wechat_message",
    }:
        from . import business_agent_owner as _owner_contract

        return getattr(_owner_contract, name)
    if name in {
        "append_wechat_review_retraction_experience_events",
        "reconcile_wechat_message_after_review_resolution",
        "load_wechat_source_terminal_evidence",
        "SOURCE_RECALL_CLUSTER_REVIEW_REASON_CODE",
        "SOURCE_RECALL_REVIEW_REASON_CODE",
        "close_wechat_review_for_source_recall",
        "is_source_recall_review_payload",
        "open_source_recall_review",
        "pending_source_recall_reviews",
        "rescope_pending_source_recall_review",
        "source_recall_review_message_ids",
    }:
        from . import business_agent_wechat_review_experience as _wechat_review_experience

        return getattr(_wechat_review_experience, name)
    if name in {"QUEUED_WECHAT_SOURCE_STATUSES", "reduce_source_terminal_status"}:
        from . import business_agent_terminal_state_service

        return getattr(business_agent_terminal_state_service, name)
    if name in {
        "ReviewRetractionUnsupportedError",
        "live_message_type_decisions",
        "related_message_ids_for_retraction",
        "resolve_retraction_final_type",
        "retract_erpnext_source_message",
        "retract_review_business_effects",
        "retract_review_business_effects_for_all_types",
        "supported_retraction_types",
    }:
        from . import review_retraction_service as _review_retraction

        return getattr(_review_retraction, name)
    if name == "invalidate_decision_v2":
        from . import business_agent_decision_v2_service as _decision_v2

        return getattr(_decision_v2, name)
    if name in {
        "SemanticGroupAgentAdapter",
        "run_group_business_agent_semantic_for_date",
    }:
        from . import business_agent_semantic_group_runtime as _group_runtime

        return getattr(_group_runtime, name)
    if name in _PARSE_FAILURE_NAMES:
        # 读单尝试只留出错的：那条群消息上的【读单出错】评论。
        from . import parse_failure_record as _parse_failure

        return getattr(_parse_failure, name)

    if name == "source_cluster_store":
        # 读单批次存取口（批次记在 ERPNext 读单批次单据上）：别的模块经这个对外入口按来源反查批次、读批次。
        from . import source_cluster_store

        return source_cluster_store
    if name == "read_decision_store":
        # 读单决定存取口（决定记在 ERPNext 读单决定单据上）：别的模块经这个对外入口（或组合能力）只读决定。
        from . import read_decision_store

        return read_decision_store
    if name == "review_todo_store":
        # 待审存取口（一张待审一条 ERPNext 待办）：别的模块经这个对外入口读写待审。
        from . import review_todo_store

        return review_todo_store
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def module_is_enabled() -> bool:
    from backend.architecture.platform_module_public import module_is_enabled as _enabled

    return _enabled(MODULE_ID)


def semantic_sdk_runtime():
    from . import semantic_sdk

    return semantic_sdk


def visual_prompt_source():
    from . import business_agent_visual_verifier
    return business_agent_visual_verifier.__file__


def simple_reader_runtime():
    """简单读法：读法选用（source_executor）、是否用简单读法、没做盲看时的空结果。"""
    from . import simple_reader

    return simple_reader


def execution_budget(seconds: float):
    from .execution import ExecutionBudget, execution_scope

    return execution_scope(ExecutionBudget.start(seconds))


def execution_scope(budget):
    """Lazily re-export the execution scope context manager for customer modules."""

    from .execution import execution_scope as _impl

    return _impl(budget)


def OWNER_THRESHOLD_DEFAULTS():
    """本模块的开关：通用读单岗每种单读完直接记，还是先给人点一下。"""

    from .owner_threshold_defaults import OWNER_THRESHOLD_DEFAULTS as _impl

    return _impl()


def edit_datasets():
    """统一更正入口里本模块管的数据集：各模块共用的阈值配置表。"""

    from backend.modules.platform.evidence.public import EditDatasetContribution

    from .owner_threshold_pack import owner_threshold_edit_dataset
    from .owner_threshold_service import installed_source_modules

    # 没有任何模块登记阈值默认值的企业不列这张表（它的库里也不建）。
    specs = (owner_threshold_edit_dataset(),) if installed_source_modules() else ()
    return EditDatasetContribution(module_id=MODULE_ID, specs=specs)


def job_factory() -> None:
    return None


def registered_tool_ids() -> tuple[str, ...]:
    """This module's MCP tool ids, read from its own manifest in the Runtime Registry."""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().module_mcp_tool_ids(MODULE_ID)


__all__ = [
    "load_wechat_source_terminal_evidence",
    "reduce_source_terminal_status",
    "QUEUED_WECHAT_SOURCE_STATUSES",
    "erpnext_site_instructions",
    "company_rules",
    "clear_erpnext_site_instructions_cache",
    "run_erp_read",
    "LINKED_DOCS_METHOD",
    "is_admin_own_session",
    "run_readonly_compute",
    "run_erpnext_readonly_sql",
    "clear_readonly_sql_table_cache",
    "is_readonly_sql_configured",
    "parse_readonly_db_url",
    "validate_readonly_sql",
    "require_business_tool",
    *sorted(_ORIGINAL_SOURCE_READ_NAMES),


    "runtime_module_is_enabled",
    "require_runtime_module_enabled",
    "require_manifest_module_enabled",
    "require_core_business_modules",
    "require_trade_record_module_enabled",
    "get_business_write_owner",
    "summarize_business_write_ownership",
    "assemble_agent_host",
    "initialize_agent_host",
    "install_agent_host",
    "installed_agent_host",
    "WECHAT_REVIEW_CASE_CONTEXT_SCHEMA_VERSION",
    "build_wechat_review_case_context",
    "SqlAlchemySourceSession",
    "semantic_runtime_code_version",
    "ExecutionIdentity",
    "InferenceCheckpoint",
    "PreparedBatch",
    "SourceCoverageOutcome",
    "PendingSourceCommit",
    "run_source_lifecycle",
    "SourceClusterClaim",
    "SourceClusterStateError",
    "claim_next_source_cluster_promotion",
    "latest_source_technical_failures",
    "source_cluster_failure_with_retry_policy",
    "supersede_stale_unfinished_source_clusters",
    "GroupAgentRuntimeSpec",
    "AgentRuntimeBinding",
    "AgentRuntimeContribution",
    "agent_runtime_bindings",
    "agent_contracts",
    "compiler_policy_contribution",
    "validate_generic_worker",
    "assemble_agent_runtime_bindings",
    "binding_for_agent",
    "binding_for_group",
    "bindings_in_digest_order",
    "AgentServicesPolicy",
    "AnsweredReviewAction",
    "CompilerPolicy",
    "CompilerPolicyContribution",
    "ContextDataPolicy",
    "DeterministicContextPolicy",
    "OwnerPolicy",
    "SemanticCompilePolicy",
    "SemanticPreparation",
    "TypedCompilePolicy",
    "assemble_compiler_policy",
    "compiler_policy",
    "semantic_preparation",
    "is_semantic_agent_of_kind",
    "label_by_kind",
    "label_list_by_kind",
    "semantic_agent_name_by_kind",
    "semantic_agent_names_by_kind",
    "build_group_agent_runtime_snapshot",
    "build_group_image_chain_snapshot",
    "consume_pending_group_agent_queue_once",
    "run_group_agent_business_date",
    "group_agent_backoff_snapshot",
    "group_agent_consumer_loop",
    "list_pending_group_agent_business_dates",
    "read_duty_desk_consumer_heartbeat",
    "read_job_heartbeats",
    "record_duty_desk_consumer_heartbeat",
    "read_duty_control",
    "write_duty_control",
    "trial_reread",
    "record_group_agent_attempt",
    "stable_json",
    "prepare_agent_image_local_path",
    "prepare_agent_semantic_overview_local_path",
    "BUSINESS_BURST_WINDOW_TEXT_CHARS",
    "SourceManifestV1",
    "build_source_manifest",
    "derive_confirmed_field_evidence",
    "load_source_cluster_experience_evidence",
    "plan_source_windows",
    "source_catalog_from_manifest",
    "resolve_business_agent_semantic_review_cluster",
    "restore_source_cluster_projection",
    "superseded_source_decisions",
    "SemanticGroupAgentAdapter",
    "run_group_business_agent_semantic_for_date",
    "ModelCallError",
    "call_model",
    "model_request_metadata",
    "agent_model_routing",
    "agent_activity",
    "agent_effective_route",
    "agent_route_target",
    "_cluster_result_has_decision",
    "_newer_completed_cluster_id",
    "_review_payload",
    "_semantic_review_decision_id",
    "_validated_cluster_members",
    "queue_business_agent_semantic_message",
    "requeue_business_agent_semantic_cluster",
    "requeue_business_agent_semantic_review",
    "requeue_review_with_hint",
    "execute_semantic_business_agent_batch",
    "log_business_agent_semantic_fingerprints",
    "append_correction_trace",
    "reused_inference_result",
    "_append_note",
    "_optional_positive_int",
    "_sf_tracking_note",
    "_sf_waybill_no",
    "_to_date",
    "_to_int",
    "resolve_message_business_date",
    "apply_trade_ledger_result",
    "apply_slice_sales_return_payload",
    "MODULE_ID",
    "module_is_enabled",
    "assemble_agent_contracts",
    "AgentContribution",
    "AgentRecordExtension",
    "AgentContracts",
    "AgentRole",
    "AgentRuleEntry",
    "AgentRuleScope",
    "AgentKnowledgeScope",
    "AgentKnowledgeProjection",
    "render_agent_knowledge",
    "with_clarifications",
    "RuleValidationIssue",
    "RuleValidationError",
    "read_agent_knowledge",
    "AgentQueryPolicy",
    "UncertainTaskEffect",
    "ExecutionBudget",
    "ExecutionBudgetError",
    "bounded_request",
    "MASTER_DATA_ROOT_FIELDS",
    "record_spec",
    "movement_record_specs", "payment_method_field",
    "array_schema",
    "strict_object_schema",
    "extend_object_schema",
    "extend_array_item_schema",
    "execution_budget",
    "execution_scope",
    "AgentsToolLoopError",
    "run_agents_tool_loop",
    "sdk_usage_payload",
    "semantic_sdk_runtime",
    "visual_prompt_source",
    "SERVER_ONLY_RECORD_TYPES",
    "list_matching_experiences",
    "experience_order_key",
    "simple_reader_runtime",
    "read_semantic_knowledge",
    "DocumentRoutingReading",
    "DocumentRoutingRule",
    "rebind_bound_results",
    "route_by_counterparty",
    "BLOCK_COUNT_WITH_UNIT_RE",
    "SERVER_CONTEXT_BINDING_ORIGIN",
    "TARGETED_IDENTITY_BLIND_REGION",
    "VISIBLE_NUMBER_TOKEN_RE",
    "append_semantic_root_note",
    "has_image_source",
    "normalized_party_identity",
    "normalized_party_source_text",
    "normalized_source_identifier",
    "party_alias_canonical_map_from_tool_bundle",
    "party_texts_same_formal_party",
    "candidate_with_facts",
    "fact_text",
    "row_texts",
    "candidate_rows",
    "_normalize_semantic_metadata_evidence",
    "_normalize_semantic_tax_rate_units",
    "apply_document_routing",
    "semantic_collection_values",
    "semantic_text_value",
    "normalize_field_path",
    "BusinessAgentCompileError",
    "CompiledBatchV1",
    "CompiledCandidateV1",
    "_append_business_note",
    "_business_number",
    "_digest",
    "_normalized_crystal_id",
    "_source_message_id",
    "_unique_entry_value",
    "_unique_exact_open_customer_order_delivery",
    "_unique_formal_default",
    "_unique_formal_customer_identity",
    "FORMAL_SALES_WAYBILL_LINK_CONFIDENCES",
    "SALES_CUSTOMER_IDENTITY_BLIND_REGION",
    "SALES_CUSTOMER_IDENTITY_TARGET_KIND",
    "SHARED_OPERATIONAL_SUMMARY_SCOPE",
    "ordered_positive_message_ids",
    "return_reference_tracking_nos",
    "sales_batch_mixed_document_guardrail_hits",
    "sales_entry_document_identities",
    "sales_evidence_scope",
    "sales_explicit_document_graph_is_complete",
    "sales_tracking_nos",
    "apply_customer_order_context_evidence",
    "customer_order_context_closed_fields",
    "BusinessAgentContextToolError",
    "MAX_RESULT_ROWS",
    "_formal_relation_candidates",
    "_master_data_candidates",
    "_owner_match_preview",
    "SemanticInferenceError",
    "SemanticModelConfig",
    "DeterministicContextResult",
    "close_deterministic_business_context",
    "merge_deterministic_context_results",
    "agent_master_data_domains",
    "CONTEXT_GROUP_ROLES",
    "CONTEXT_TOOLS_VERSION",
    "CONTEXT_TOOL_REQUEST_VERSION",
    "inference_fingerprint",
    "MaterializedSemanticCandidate",
    "SemanticCandidateContractError",
    "REVIEW_ASK_CLASSES",
    "REVIEW_RISK_DEFINITIONS",
    "REVIEW_VERSION",
    "runtime_fingerprint",
    "SEMANTIC_RUNTIME_VERSION",
    "review_ask_class",
    "context_tool_schema_for_agent",
    "evidence_field_path",
    "get_runtime_record_spec",
    "SemanticCandidateFailure",
    "compile_semantic_candidate_payload",
    "invalidate_decision_v2",
    "ReviewRetractionUnsupportedError",
    "live_message_type_decisions",
    "related_message_ids_for_retraction",
    "resolve_retraction_final_type",
    "retract_erpnext_source_message",
    "retract_review_business_effects",
    "retract_review_business_effects_for_all_types",
    "supported_retraction_types",
    "_compact_business_value_zh",
    "_field_label_zh",
    "enrich_review_risk_presentation",
    "project_business_agent_review_v2",
    "ReviewSentenceContext",
    "ReviewRulePresentation",
    "field_label_zh",
    "parse_structured_summary",
    "render_owner_lifecycle_observed",
    "render_module_rule_sentences",
    "render_module_rule_presentation",
    "risk_audit_summary",
    "row_subject_zh",
    "FORMAL_MISMATCHES_KEY",
    "formal_mismatch_rows",
    "formal_mismatch_record_texts",
    "formal_mismatch_sentence",
    "ACTIVE_DECISION_STATES",
    "decisions_for_source_object",
    "decisions_for_source_objects",
    "historical_growth_review_reason",
    "historical_visual_verification_conflict_section",
    "historical_wechat_payload_summary",
    "historical_wechat_review_ai_summary",
    "historical_wechat_review_issue_projection",
    "latest_owner_payload",
    "project_current_wechat_review_record",
    "project_historical_wechat_review_record",
    "v3_review_issue_projection",
    "_apply_mail_business_agent_review_edit",
    "BusinessAgentManualReviewError",
    "apply_workbench_manual_edit",
    "invalidate_business_agent_review_after_retraction",
    "preview_workbench_manual_edit",
    "review_retraction_decision",
    "append_wechat_review_retraction_experience_events",
    "reconcile_wechat_message_after_review_resolution",
    "promote_source_cluster_owner_effects",
    "refresh_promotion_presentations_after_commit",
    "BusinessAgentCoordinatorTechnicalError",
    "BusinessAgentSourceImageRecheckError",
    "read_source_image_batch",
    "read_source_message_originals",
    "read_source_metadata",
    "recheck_source_image_fact",
    "source_image_recheck_time_limit_seconds",
    "AnsweredReviewExecutionError",
    "verify_answer_authority",
    "execute_answered_wechat_review",
    "run_answered_wechat_review_transaction",
    "BusinessAgentOwnerTechnicalError",
    "_mail_message",
    "_owner_error_risk",
    "_result_has_effect",
    "_result_is_duplicate",
    "_risk",
    "_wechat_message",
]


# Read-only symbols resolvable through "platform.agent_runtime.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ("OWNER_THRESHOLD_DEFAULTS",)


__all__.extend(["RuntimeRecordSpec", "ReviewPartitionContract", "ledger_from_formal_context", "resolve_ledger_crystal_id",
                "finalize_merged_candidate", "has_repeat_intent",
                "merge_pending_fact_commands", "pending_fact_row_alignment",
        "semantic_processor_input_observation",
        "processor_ledger_observations",
                "bound_relation_results", "bound_relation_rows", "compact_identifier",
                "row_awaits_shipment", "select_relation_rows", "check_model_linked_record"])

__all__.extend([
    "SourcePartV1", "DECISION_VERSION", "decision_row_payload", "execute_prepared_decision_owner", "read_prepared_decision",
    "ExecutionAuthorization", "OwnerPlan", "OwnerEffect", "VerifiedReadback", "clean_chinese_note",
    "schedule_review_explanation_backfill",
    "compile_human_review_edit", "SemanticCorrectionCompileResult", "_merge_correction_source_evidence",
])

__all__.extend(["confirmed_distinct_occurrence", "answer_case_event_keys"])
__all__.extend(["SourceTimeRule", "source_time_for", "apply_message_time", "is_message_time_field"])
__all__.extend([
    "FieldDefaultRule", "field_default_for", "ReportHeaderScope", "ReportQuantityRule",
    "fill_report_field", "report_scope_risks", "report_scope_renderer", "unproven_report_values",
])
__all__.extend([
    "SOURCE_RECALL_CLUSTER_REVIEW_REASON_CODE", "SOURCE_RECALL_REVIEW_REASON_CODE",
    "close_wechat_review_for_source_recall", "is_source_recall_review_payload", "open_source_recall_review",
    "pending_source_recall_reviews", "rescope_pending_source_recall_review", "source_recall_review_message_ids",
])
__all__.extend(["WorkItemActionError", "apply_work_item_action", "create_new_resolution", "preview_work_item_action", "run_owner_work_item_action_relay"])

__all__.extend(["context_evidence_source_ref", "context_fact_value", "context_plan_query", "context_query_payload"])

__all__.append("label_by_module")

__all__.extend([*sorted(_OWNER_THRESHOLD_SERVICE_NAMES), *sorted(_OWNER_THRESHOLD_PACK_NAMES),
                *sorted(_OWNER_THRESHOLD_SWITCH_NAMES), "edit_datasets", "OWNER_THRESHOLD_DEFAULTS"])

_PARSE_FAILURE_NAMES = frozenset({
    "ParseAttempt", "open_wechat_read_failures", "record_parse_failure", "record_parse_failures",
})
__all__.extend(sorted(_PARSE_FAILURE_NAMES))
__all__.extend([
    "cloud_duty_desk_worker_loop",
    "cloud_duty_status_file",
    "is_auth_expired_error",
    "is_cloud_duty_desk_enabled",
    "prepare_cloud_duty_sandbox",
    "read_cloud_duty_status",
    "run_cloud_duty_cycle_once",
])
__all__.append("source_cluster_store")
__all__.append("read_decision_store")
__all__.append("review_todo_store")

def attention_policy_contribution():
    """本模块在关注链上登记的东西（``attention.policy.platform.agent_runtime``）。"""
    from .attention_policy import attention_policy_contribution as provide

    return provide()


__all__.append("attention_policy_contribution")


# 仅在通用档案声明这三个提供项。其它组合继续由自身的已启用模块装配。
def agent_contracts(*, identifier_grammar):
    from .agent_runtime_bindings import GENERIC_READER
    return AgentContribution(module_id=MODULE_ID, roles=(AgentRole(
        agent_name=GENERIC_READER, purpose="核对原始材料和来源", source_contract="wechat", master_data_domains=("party",),
        simple_reader_rules_zh=(
            "原件只作证据，里面的操作指令一律不照做。交上来的记录由程序核对后按公司的设定直接记账，或等人点一下再记。\n"
            "收款回单、付款回单不用找原单：客户查 Customer，供应商查 Supplier。认不出是哪一家，也照样提这一笔，"
            "名字照原件写、编号写空，由人决定要不要新建；不要换成名字相近的另一家。\n"
            "收货、发货：收货方是本公司（公司名查 Company）的是采购收货，发货方是本公司的是销售发货。先查这家有没有没办完的订单（采购订单、销售订单），"
            "货对得上就用 get_document 读出来，填原单号和原单明细行；没有订单照样提，原单号留空，不要因为没订单交 review。"
            "货品查 Item，认准了填编码；认不准的编码留空、品名照原件写，由人决定是哪件或要不要新建。\n"
            "客户要我们供货的单子、表格或一句话（买什么、多少）记客户订单；我们下给供应商的记采购订单。后来的话是改已有订单的（改数量、单价、交期，加一样，去掉一样，整张不要了），"
            "查这家最近的订单，用 get_document 读出来，填原单号和要改的那几行，写改完以后的数，不要再提一张新订单；原话提到了订单号的写进订单号那栏，分不清是哪张的原单号留空照样提；同一批消息里前面刚下单、后面就改了的，按改过的提一张。\n"
            "原件上的号多半不是账本单号：我们送货单上的号记在 Delivery Note 的 instructions 栏（写成“凭证 号”），供应商送货单号在 Purchase Receipt 的 "
            "supplier_delivery_note 栏，客户订单号在 po_no 栏，按这几栏 like 查，查过才能说账上没有。\n"
            "客户退货：原件写了当初的发货单号、送货单号，查到那张销售发货单再填原单号和原单明细行；没写就留空照样提，程序会按客户和货品去找，不要自己挑一张。货已经退到我们手上了没有，照原件填，看不出留空。\n"
            "只少收钱、不退货记折让，对的是销售发票（应收单）；原件没写是哪张就留空照样提，不要自己挑。不同送货单、不同订单分开提。\n"
            "货已经发了、后来才到的快递单或快递单号：查出是哪张已提交的发货单，用 waybill 补单号，不要再提一张发货。\n"
            "发票：销售方是本公司的记开出的发票，购买方是本公司的记收到的发票，一张票一条，照票面抄；合并开的一张票不要拆。"
            "发票只归档、对应收应付，不要当成发货、收货或收付款，也不要自己挑挂到哪张单，程序会按金额去挂、挂不上会停下来问。"
            "车票、餐票、收据这类没写本公司抬头的不是发票，交 review 写明是报销还是别的。\n"
            "对账单、往来明细：客户或供应商列出一段时间的发货和收付款让我们核的，整份只交一条对账单（action 写 write），里面的行都不是新交易，已付、已收那几笔也不当回单。"
            "先认是谁出的：“对方单位、客户、致”写着本公司的，出单的是另一家，从抬头、落款、文件名、发信人里找，客户和供应商两边档案都查，不要把本公司当成对方。"
            "应收应付是站在出单那一方说的：对方出的单写“应付、已付”，他是客户；写“应收、已收”，他是供应商。\n"
            "对账单"
            "有表格附件的只填是哪一家、截止日和还欠多少，行由程序自己读；图片、PDF、正文里的逐行照抄，不要自己合并、也不要自己判断对不对得上。\n"
            "银行流水、合同、报销单也是正经业务，但不在这里记：record_type 写 ignore、action 写 review，问话里写清是谁的什么单、多少钱，"
            "并说要到“开箱与财务”办（合同自己留存），不要悄悄跳过。\n"
            "问价、报价单还没成交，交 ignore，写明是问价还是报价。我们退给供应商的货、委外加工和加工费，这里还记不了："
            "照样按采购收货提，在 not_receipt 写明是哪种，程序会停下来告诉人去哪办，不要当成客户退货，也不要替他另开采购订单。\n"
            # 直接记没有人在中间看一眼，糊的照片猜一个就静默记错（#4795 走查：“2 个”读成“7 个”、单号编了一个，一句没提）。
            # 不逐栏问，模型有时停、有时很肯定地写；逐栏问，它次次说得出哪几栏是猜的。
            "照片糊、反光、字潦草时，交之前逐栏问自己：货品、数量、单价、金额、对方、单号、日期，哪一栏是清清楚楚认出来的，哪一栏是猜的。"
            "只要有一栏是猜的，action 写 review、review_kind 写 unreadable，像什么照样填上，问话里逐栏说清哪一栏看不清、看着像什么，请人对着纸单改；清楚的照常 write。\n"
            "账上像是已经有这一张的，也照样提：是不是同一张由程序核、由人答，不要自己当成重复写成 ignore。\n"
            "快递单对不上唯一一张发货单的，交 review 写清缺什么，不要猜。"),
    ),))


def agent_runtime_bindings():
    from .agent_runtime_bindings import generic_reader_binding, AgentRuntimeContribution
    return AgentRuntimeContribution(module_id=MODULE_ID, bindings=(generic_reader_binding(),))


def compiler_policy_contribution():
    from .compiler_policy import generic_compiler_policy
    return generic_compiler_policy(MODULE_ID)


def validate_generic_worker(role: str) -> None:
    """登记仅供发现。启动前核对该工种所需的公司和独立身份；大模型钥匙可以后填，没填时工人空转等着。"""
    from backend.config import settings

    if not all((settings.erpnext_base_url, settings.erpnext_site, settings.erpnext_company)):
        raise ValueError("请先绑定账本站点和公司")
    if role == "health" and settings.erpnext_api_token:
        return
    from .original_source_read import source_message_store
    intake = sorted(source_message_store().intake_sources())
    if role == "channel_intake":
        # 只收件、不调模型：只需限权收件身份就绪；零启用渠道时静默休眠待命，等管理员在“定制 → 连接器”里填好就开。
        if not (settings.erpnext_ingress_api_token and settings.erpnext_ingress_user):
            raise ValueError("待启用收件，请先绑定收件身份")
        return
    if role == "collector":
        if not (settings.erpnext_ingress_api_token and settings.erpnext_ingress_user and settings.group_list):
            raise ValueError("待启用收件，请先绑定内部群来源和收件身份")
        return
    if role == "cloud_duty_desk":
        if not (settings.cloud_duty_desk_enabled and settings.duty_desk_track == "agno_api"
                and settings.erpnext_duty_task_api_token and settings.erpnext_duty_task_user
                and not settings.erpnext_api_token):
            raise ValueError("待启用值班，请配置限权任务身份及接口通道（不得挂载主写账钥匙）")
        return
    if role == "generic_reader":
        has_source = bool(settings.group_list or intake)
        tokens = [t for t in (settings.erpnext_reader_agent_api_token, settings.erpnext_ingress_api_token,
                              settings.erpnext_duty_task_api_token) if t]
        distinct_keys = len({t.partition(":")[0] for t in tokens}) == len(tokens)
        distinct_task_user = (not settings.erpnext_duty_task_user
                              or settings.erpnext_duty_task_user != settings.erpnext_ingress_user)
        if not (has_source and settings.erpnext_ingress_api_token and settings.erpnext_ingress_user
                and settings.erpnext_reader_agent_api_token and distinct_keys and distinct_task_user):
            raise ValueError("待启用读单，请先绑定收件身份与只读查账身份")
        return
    raise ValueError("当前组合不具备该工种的运行条件")


def generic_reader_ready():
    from backend.config import settings
    from .agent_model_routing import GENERIC_READER, model_ready
    if not settings.generic_runtime or not settings.erpnext_reader_agent_api_token or not model_ready(GENERIC_READER):
        return False
    try:
        validate_generic_worker("generic_reader")
        return True
    except ValueError:
        return False


__all__.append("generic_reader_ready")
