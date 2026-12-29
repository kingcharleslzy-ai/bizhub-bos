"""Public operations providers."""

from backend.architecture.platform_module_public import module_is_enabled as _enabled
# 业务时区常量的正本在 ops_health_contract；直接从那里交出，不借道外部采集壳（12-08 #3895 收拢时间出口时
# 壳里不再用它，借道的导出跟着断了，电费采集和加工关注导入失败）。
from .ops_health_contract import BUSINESS_TZ, SyncSchedule, sync_freshness

MODULE_ID = "platform.operations"


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


async def supervisor_health_job() -> None:
    from .supervisor_service import supervisor_health_loop

    await supervisor_health_loop()


def job_factory() -> None:
    return None


_EXTERNAL_SYNC_PROVIDER_EXPORTS = frozenset({
    "ExternalSyncContext",
    "ExternalSyncContribution",
    "ExternalSyncSource",
    "assemble_external_sync_sources",
    "external_sync_sources",
})


# Generic external-sync helpers the per-source providers reuse unchanged.
_EXTERNAL_SYNC_SHELL_EXPORTS = frozenset({
    "MAC_STATE_ROOT",
    "OK_STATUSES",
    "_browser_tab_detail",
    "_confirmed_failure",
    "_first_existing",
    "_iso",
    "_latest_file_time",
    "_parse_datetime",
    "_safe_int",
    "_safe_stat_mtime",
    "_source_status",
    "build_external_sync_status_payload",
    "external_sync_needs_human_count",
})


_SUPERVISOR_POLICY_EXPORTS = frozenset({
    "SupervisorPolicy",
    "SupervisorPolicyContribution",
    "assemble_supervisor_policy",
    "supervisor_policy",
})


# Declared providers of ``operations.worktool_send.platform.operations`` and
# ``operations.supervisor_chat.platform.operations``: the message-operations and
# ingress shells resolve them through the Profile Registry instead of importing
# the operations shell.
_WORKTOOL_SEND_EXPORTS = frozenset({
    "send_and_record_worktool_text",
})


_SUPERVISOR_CHAT_EXPORTS = frozenset({
    "run_supervisor_chat",
})


# Supervisor shell helpers the dashboard briefs and health checks reuse unchanged.
_SUPERVISOR_SERVICE_EXPORTS = frozenset({
    "get_supervisor_alerts_payload",
})

_PUBLIC_SCRUB_EXPORTS = frozenset({
    "findings",
    "private_terms",
    "redact_text",
    "scrub_support_bundle",
})

# 上传表格读成文字行（资金明细、期初资料共用）；期初开箱进度与六类期初官方工具预览续办（合议 6.4）。
_TABULAR_EXPORTS = frozenset({"SUMMARY_ROW", "TableRejected", "is_formula", "read_table"})
# 数电票原件的纯解析（不碰账本）：和表格读取一样放在底层共用，财务凭证收票和员工录入预填都从这里读（事项 #225）。
_EINVOICE_EXPORTS = frozenset({"Carrier", "CarrierRejected", "InvoiceFace", "Ticket", "face_dict", "group_tickets",
                               "read_carrier"})
_OPENING_SETUP_EXPORTS = frozenset({"opening_setup", "opening_import"})

_AGENT_TEAM_EXPORTS = frozenset({
    "channel_status",
    "team_job_board",
    "usage_report",
})


# The shared company activity projection and the Profile registration types.
_CONTROL_ROOM_EXPORTS = frozenset({
    "CONTROL_ROOM_ACTIVITY_SNAPSHOT_KEY",
    "ControlRoomPolicy",
    "anomaly_display_summary",
    "build_director_brief_context",
    "compute_control_room_activity",
    "control_room_metric",
    "control_room_module",
    "erpnext_change_marker",
    "fmt_money",
    "fmt_number",
    "get_control_room",
    "get_control_room_module_origin",
    "spec_facts",
    "spec_summary",
    "to_int",
    "to_number",
})
_DIRECTOR_BRIEF_EXPORTS = frozenset({
    "DirectorBriefPolicy",
    "build_company_operations_context",
    "director_brief_refresh_loop",
    "director_context_hash",
    "get_cached_director_summary",
    "normalize_director_agent_payload",
    "refresh_director_brief_once",
})
_MORNING_BRIEF_EXPORTS = frozenset({
    "IndustryNewsProfile",
    "MorningBriefPolicy",
    "WeatherSnapshot",
    "build_generic_morning_brief",
    "build_morning_brief",
    "format_morning_brief",
    "format_owner_decisions",
    "owner_facing_text",
    "read_due_deliveries",
})
_DAILY_REPORT_EXPORTS = frozenset({
    "DEFAULT_REPORT_TITLE",
    "DailyReportPolicy",
    "DailyReportSections",
    "SupervisorDailyReport",
    "build_daily_report",
    "fmt_report_int",
    "format_daily_report",
    "report_read_status",
    "safe_report_read",
})
_COMPANY_ACTIVITY_EXPORTS = frozenset({
    "LOCAL_ZONE",
    "read_company_activity",
    "read_today_company_plans",
})


# ERPNext 正式账本共用的来源键能力。
_ERPNEXT_SHADOW_EXPORTS = frozenset({"fresh_key", "fingerprint", "source_key"})


_ERPNEXT_CLIENT_EXPORTS = frozenset({
    "read_attention_board", "read_numbered_todos", "apply_numbered_todo_resolution",
    "erpnext_token", "AgentLedgerKeyMissing",
    "ErpClient", "document_label", "call_ledger_method", "refusal_text", "LedgerUnavailable", "LedgerError", "LedgerBusinessRuleRejected",
    "LedgerCancellationPermissionDenied",
    "LedgerFutureNegative", "LedgerStockShortage", "LedgerQuestion", "_server_message", "_TRANSIENT_STATUS",
    "digest", "base_key", "identity_of", "legacy_row_of", "source_key_patterns", "MIGRATION_KEY_PREFIX", "clock_text", "native_history_from", "full_history_reader", "full_history_writer",
    "entity_dimension", "entity_of", "UNSPECIFIED_ENTITY",
    "payment_mode_name", "enabled_payment_modes", "chosen_payment_mode", "unverified_mode_note",
    "payment_together", "recorded_question", "book_payment",
    "item_group_for", "item_group_tree_actions", "expire_item_price_action", "free_line_fields",
    "native_revision_actions",
    "current_amendment", "current_amendment_lines", "with_amendments", "prior_name_target", "prior_line_target", "resolve_prior_name", "resolve_prior_reference", "remap_prior_names",
})

# 写入日期：各企业、各单据共用。
_WRITE_TIME_EXPORTS = frozenset({
    "business_write_now", "document_write_date", "materialize_write_date", "message_write_date",
    "owner_write_date", "resolve_write_time", "restore_owner_command_write_date", "write_date_input",
})

# 账本单据挂来源原图（A2）：记账客户端带图。
_ERPNEXT_ATTACHMENT_EXPORTS = frozenset({
    "MAX_FILE_BYTES", "MAX_REQUEST_BYTES",
    "CLASSIFICATION_FIELDS", "CLASSIFICATION_FILTERS", "PRODUCTION_DOCUMENTS", "apply_attachment_classifications",
    "attachment_classification", "classify_existing_attachments",
    "link_mail_communication", "with_source_attachments", "without_declared_sources", "finish_source_attachments", "source_refs",
    "SourceRefs", "load_files", "with_source_messages", "source_attachment_payload",
    "SOURCE_MESSAGE_DOCTYPES", "SOURCE_MESSAGE_FIELD", "read_source_message_documents", "document_message_ids", "message_ids",
})

# 已提交单据补搬栏位：相关一次性搬迁回填模块已封存清退。

# 增值税发票（扩展包单据）的账本口径：销售、采购结算负责方写，税票负责方和读口共用。
_ERPNEXT_VAT_EXPORTS = frozenset({
    "DOCTYPE", "DIRECTION", "REFERENCE_DOCTYPE", "PARTY_TYPE", "invoice_key", "vat_invoice_identity",
    "signed_amount", "vat_invoice_doc", "current_vat_invoice", "vat_invoice_actions", "allocation_index", "printed_face_lines",
    "with_tax_fields", "invoice_type_text", "invoice_type_option", "INVOICE_TYPES",
    "invoice_status_option",
    "invoice_status_text",
})


_ERPNEXT_TABLE_DISPLAY_EXPORTS = frozenset({
    "FRAPPE_SKELETON_FIELDS",
    "SOURCE_KEY",
    "apply_table_display",
    "erp_source",
    "field_labels",
    "table_display",
})


def __getattr__(name: str):
    if name in {"erpnext_document_dataset", "page_apply"}:
        from . import erpnext_document_dataset as _document_dataset

        return getattr(_document_dataset, name)
    if name in {
        "COMMON_DOCTYPES",
        "manual_rules_for",
        "preview_threshold_impact",
    }:
        from . import erpnext_agent_map as _erpnext_agent_map

        return getattr(_erpnext_agent_map, name)

    if name in {"CustomizeRefused", "catalog_hint", "plan_customize_card"}:
        from . import customize_catalog as _customize_catalog

        return getattr(_customize_catalog, name)
    if name in _ERPNEXT_CLIENT_EXPORTS:
        from . import erpnext_client

        return getattr(erpnext_client, name)
    if name in _WRITE_TIME_EXPORTS:
        from . import business_write_time

        return getattr(business_write_time, name)
    if name in _ERPNEXT_ATTACHMENT_EXPORTS:
        from . import erpnext_attachments

        return getattr(erpnext_attachments, name)
    if name in _ERPNEXT_VAT_EXPORTS:
        from . import erpnext_vat_invoice

        return getattr(erpnext_vat_invoice, name)
    if name in _ERPNEXT_SHADOW_EXPORTS:
        from . import erpnext_client

        return getattr(erpnext_client, name)
    if name in {"supervisor_lookup_iso", "trim_supervisor_text"}:
        from . import supervisor_service

        return getattr(supervisor_service, {"supervisor_lookup_iso": "_iso", "trim_supervisor_text": "_trim_text"}[name])
    if name in _WORKTOOL_SEND_EXPORTS:
        from . import supervisor_worktool_send_service as _supervisor_worktool_send_service

        return getattr(_supervisor_worktool_send_service, name)
    if name in _SUPERVISOR_CHAT_EXPORTS or name in _SUPERVISOR_SERVICE_EXPORTS:
        from . import supervisor_service as _supervisor_service

        return getattr(_supervisor_service, name)
    if name in _PUBLIC_SCRUB_EXPORTS:
        from . import public_scrub as _public_scrub

        return getattr(_public_scrub, name)
    if name in _TABULAR_EXPORTS:
        from . import tabular_files as _tabular_files

        return getattr(_tabular_files, name)
    if name in _EINVOICE_EXPORTS:
        from . import einvoice_carriers as _einvoice_carriers

        return getattr(_einvoice_carriers, name)
    if name in _OPENING_SETUP_EXPORTS:
        from . import opening_import as _opening_import, opening_setup as _opening_setup

        return _opening_import if name == "opening_import" else _opening_setup
    if name == "TEAM_POSTS":
        from .team_accounts import POSTS

        return POSTS
    if name in _AGENT_TEAM_EXPORTS:
        from . import agent_team_service as _agent_team_service

        return getattr(_agent_team_service, name)
    # Routers stay lazy so importing the public surface does not load the
    # whole ops/supervisor router graph (and its optional dependencies).
    if name == "ops_router":
        from backend.routers.ops import router as ops_router

        return ops_router
    if name == "supervisor_router":
        from .supervisor_router import router as supervisor_router

        return supervisor_router
    if name == "view_catalog_router":
        from .view_catalog_router import router as view_catalog_router

        return view_catalog_router
    if name == "attention_view_router":
        from .attention_view_router import router as attention_view_router

        return attention_view_router
    if name == "company_operations_router":
        from .attention_view_router import company_operations_router

        return company_operations_router
    if name in _CONTROL_ROOM_EXPORTS:
        from . import control_room as _control_room

        return getattr(_control_room, name)
    if name in _DIRECTOR_BRIEF_EXPORTS:
        from . import director_brief as _director_brief

        return getattr(_director_brief, name)
    if name in _MORNING_BRIEF_EXPORTS:
        from . import morning_brief as _morning_brief

        return getattr(_morning_brief, name)
    if name in _DAILY_REPORT_EXPORTS:
        from . import daily_report as _daily_report

        return getattr(_daily_report, name)
    if name in _COMPANY_ACTIVITY_EXPORTS:
        from . import company_activity_projection as _company_activity_projection

        return getattr(_company_activity_projection, name)
    if name == "voice_asr_router":
        from .voice_asr_router import router as voice_asr_router

        return voice_asr_router
    if name in _EXTERNAL_SYNC_PROVIDER_EXPORTS:
        from . import external_sync_providers as _external_sync_providers

        return getattr(_external_sync_providers, name)
    if name in _EXTERNAL_SYNC_SHELL_EXPORTS:
        from . import external_sync_service as _external_sync_service

        return getattr(_external_sync_service, name)
    if name in _SUPERVISOR_POLICY_EXPORTS:
        from . import supervisor_policy as _supervisor_policy

        return getattr(_supervisor_policy, name)
    if name in _ERPNEXT_TABLE_DISPLAY_EXPORTS:
        from . import erpnext_table_display as _erpnext_table_display

        return getattr(_erpnext_table_display, name)
    if name in {
        "active_erpnext_headers",
        "extract_custom_glossary",
        "load_column_dictionary",
        "load_session_catalog_projection",
        "load_view_catalog",
        "project_view_catalog",
        "read_session_profile_pack",
        "resolve_view_source",
        "view_visible",
    }:
        from . import view_catalog_router as _view_catalog_router

        return getattr(_view_catalog_router, name)
    raise AttributeError(name)


__all__ = [
    "BUSINESS_TZ",
    "erpnext_document_dataset",
    "COMMON_DOCTYPES",
    "manual_rules_for",
    "preview_threshold_impact",
    "CustomizeRefused",
    "catalog_hint",
    "plan_customize_card",
    "attention_view_router",
    "company_operations_router",
    "ExternalSyncContext",
    "ExternalSyncContribution",
    "ExternalSyncSource",
    "MODULE_ID",
    "SupervisorPolicy",
    "SupervisorPolicyContribution",
    "SyncSchedule",
    "assemble_external_sync_sources",
    "assemble_supervisor_policy",
    "external_sync_sources",
    "active_erpnext_headers",
    "extract_custom_glossary",
    "load_column_dictionary",
    "load_session_catalog_projection",
    "load_view_catalog",
    "project_view_catalog",
    "read_session_profile_pack",
    "resolve_view_source",
    "view_visible",
    "module_is_enabled",
    "ops_router",
    "supervisor_health_job",
    "supervisor_policy",
    "supervisor_router",
    "sync_freshness",
    "view_catalog_router",
    "voice_asr_router",
]
__all__.extend(sorted(_EXTERNAL_SYNC_SHELL_EXPORTS))
__all__.extend(sorted(_WORKTOOL_SEND_EXPORTS))
__all__.extend(sorted(_SUPERVISOR_CHAT_EXPORTS))
__all__.extend(sorted(_SUPERVISOR_SERVICE_EXPORTS))
__all__.extend(sorted(_PUBLIC_SCRUB_EXPORTS))
__all__.extend(sorted(_AGENT_TEAM_EXPORTS))
__all__.extend(sorted(_TABULAR_EXPORTS))
__all__.extend(sorted(_EINVOICE_EXPORTS))
__all__.extend(sorted(_OPENING_SETUP_EXPORTS))
__all__.extend(sorted(_COMPANY_ACTIVITY_EXPORTS))
__all__.extend(sorted(_MORNING_BRIEF_EXPORTS))
__all__.extend(sorted(_DIRECTOR_BRIEF_EXPORTS))
__all__.extend(sorted(_CONTROL_ROOM_EXPORTS))
__all__.extend(sorted(_DAILY_REPORT_EXPORTS))


# Read-only symbols resolvable through "platform.operations.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ("full_history_reader", "read_source_message_documents")

__all__.extend(["supervisor_lookup_iso", "trim_supervisor_text"])

__all__.extend(sorted(_ERPNEXT_SHADOW_EXPORTS))

__all__.extend(sorted(_ERPNEXT_CLIENT_EXPORTS))
__all__.extend(sorted(_WRITE_TIME_EXPORTS))
__all__.extend(sorted(_ERPNEXT_TABLE_DISPLAY_EXPORTS))
__all__.extend(sorted(_ERPNEXT_ATTACHMENT_EXPORTS))


def attention_policy_contribution():
    """本模块在关注链上登记的东西（``attention.policy.platform.operations``）：系统自己出问题的几类异常和关注。"""
    from .system_issues import attention_policy_contribution as provide

    return provide()


async def report_program_error(where, exc):
    """没接住的程序错误报成“程序报错”异常（见 ``system_issues``）。"""
    from .system_issues import report_program_error as report

    return await report(where, exc)


def is_program_error(exc):
    from .system_issues import is_program_error as check

    return check(exc)


def report_program_error_soon(where, exc):
    from .system_issues import report_program_error_soon as report

    report(where, exc)


__all__.extend(["attention_policy_contribution", "is_program_error", "report_program_error", "report_program_error_soon"])
