"""Public Agent-attention module surface."""


MODULE_ID = "platform.agent_attention"


def module_is_enabled() -> bool:
    from backend.architecture.platform_module_public import module_is_enabled as _enabled

    return _enabled(MODULE_ID)


from .business_fact_readers import (
    FACT_DISPLAY_MAX_ROWS,
    FACT_MAX_ROWS,
    fact_payload,
    read_company_work_items,
    read_current_attention,
)


async def read_native_attention(**kwargs):
    from .native_todo_reader import read_native_attention as read

    return await read(**kwargs)


def watch_until(rule_id="", start=None):
    from .native_todo_reader import watch_until as until

    return until(rule_id, start)


async def resolve_native_todo(key, **kwargs):
    from .native_todo_reader import resolve_native_todo as resolve

    return await resolve(key, **kwargs)


async def read_work_queue(db, **kwargs):
    from .work_queue_projection import read_work_queue as _read

    return await _read(db, **kwargs)


_ATTENTION_POLICY_EXPORTS = frozenset({
    "AttentionModule",
    "AttentionRule",
    "rule_catalog",
    "AttentionPolicy",
    "AttentionPolicyContribution",
    "NativeTodoProjection",
    "ModuleVocabulary",
    "NavBadgePolicy",
    "require_mail_channel",
    "assemble_attention_policy",
    "assemble_native_todo_kinds",
    "attention_policy",
    "check_attention_registry_install",
    "install_attention_registry",
    "attention_rules",
    "attention_runtime_registry",
    "sync_attention_todos",
})


_READ_SCOPE_EXPORTS = frozenset({
    "allowed_read_modules", "business_history_session", "full_read_modules",
    "get_business_history_session", "runtime_modules", "uses_local_business_history",
})


_NOTIFICATION_POLICY_EXPORTS = frozenset({
    "assemble_urgent_business_anomaly_types",
    "urgent_business_anomaly_types",
})


_WORK_QUEUE_PROJECTION_EXPORTS = frozenset({
    "close_work_item",
    "dev_handoff_label",
    "read_resident_comments",
    "read_legacy_resident_feedback",
    "read_resident_case",
    "ResidentCommentsUnavailable",
})


_ATTENTION_OCCURRENCE_STATE_EXPORTS = frozenset({
    "attention_membership_modules",
    "build_attention_nav_counts",
})


_DASHBOARD_SNAPSHOT_STORE_EXPORTS = frozenset({
    "ComputePayload",
    "require_dashboard_snapshot_row",
    "snapshot_is_stale",
    "snapshot_refresh_loop",
})


_COMMUNICATION_FOLLOWUP_EXPORTS = frozenset({
    "COMMUNICATION_CLOSED_MARKER",
    "MailReplyTracking",
    "close_mail_communication_followup",
    "mail_communication_followups",
    "mail_reply_required_ids",
})


_WORK_ITEM_ACTION_EXPORTS = frozenset({
    "DUTY_CONTROL_ITEM_KEY",
    "find_work_item_action",
    "work_item_actions",
    "work_item_target",
})


_ATTENTION_OCCURRENCE_EXPORTS = frozenset({
    "LAYER_BUSINESS_ANOMALY",
    "attention_layer",
    "attention_type",
    "normalize_attention_occurrence",
})


_RULE_CATALOG_EXPORTS = frozenset({
    "SEVERITY_RANK",
    "anomaly_type_label_zh",
    "group_attention_items",
    "module_hosted_by",
    "module_label",
    "module_route",
    "rule_labels_by_type",
})


_DASHBOARD_ANOMALY_PROJECTION_EXPORTS = frozenset({
    "ModuleAnomalyHistoryItem",
    "build_dashboard_anomaly_summary",
    "fold_anomaly_modules",
    "get_module_anomaly_history",
})


def __getattr__(name: str):
    if name in _DASHBOARD_ANOMALY_PROJECTION_EXPORTS:
        from . import dashboard_anomaly_projection as _dashboard_anomaly_projection

        return getattr(_dashboard_anomaly_projection, name)
    if name in _RULE_CATALOG_EXPORTS:
        from . import attention_rule_catalog as _attention_rule_catalog

        return getattr(_attention_rule_catalog, name)
    if name in _ATTENTION_POLICY_EXPORTS:
        from . import attention_policy as _attention_policy

        return getattr(_attention_policy, name)
    if name in _READ_SCOPE_EXPORTS:
        from . import read_scope as _read_scope

        return getattr(_read_scope, name)
    if name in _NOTIFICATION_POLICY_EXPORTS:
        from . import notification_policy_service as _notification_policy_service

        return getattr(_notification_policy_service, name)
    if name == "NativeAttentionUnavailable":
        from .native_todo_reader import NativeAttentionUnavailable

        return NativeAttentionUnavailable
    if name in _WORK_QUEUE_PROJECTION_EXPORTS:
        from . import work_queue_projection as _work_queue_projection

        return getattr(_work_queue_projection, name)
    if name in _ATTENTION_OCCURRENCE_EXPORTS:
        from . import attention_occurrence_service as _attention_occurrence_service

        return getattr(_attention_occurrence_service, name)
    if name in _ATTENTION_OCCURRENCE_STATE_EXPORTS:
        from . import attention_occurrence_state_service as _attention_occurrence_state_service

        return getattr(_attention_occurrence_state_service, name)
    if name in _WORK_ITEM_ACTION_EXPORTS:
        from . import work_item_actions as _work_item_actions

        return getattr(_work_item_actions, name)
    if name in _COMMUNICATION_FOLLOWUP_EXPORTS:
        from . import communication_followups as _communication_followups

        return getattr(_communication_followups, name)
    if name in _DASHBOARD_SNAPSHOT_STORE_EXPORTS:
        from . import dashboard_snapshot_store as _dashboard_snapshot_store

        return getattr(_dashboard_snapshot_store, name)
    raise AttributeError(name)


__all__ = [
    "AttentionPolicy",
    "AttentionPolicyContribution",
    "NativeTodoProjection",
    "MODULE_ID",
    "ModuleVocabulary",
    "NavBadgePolicy",
    "assemble_attention_policy",
    "assemble_native_todo_kinds",
    "attention_policy",
    "dev_handoff_label",
    "NativeAttentionUnavailable",
    "read_native_attention",
    "resolve_native_todo",
    "watch_until",
    "read_work_queue",
    "module_is_enabled",
    "check_attention_registry_install",
    "install_attention_registry",
    "attention_rules",
    "attention_runtime_registry",
    "sync_attention_todos",
    "assemble_urgent_business_anomaly_types",
    "urgent_business_anomaly_types",
    "LAYER_BUSINESS_ANOMALY",
    "attention_layer",
    "attention_type",
    "normalize_attention_occurrence"
]
__all__.extend(sorted(_READ_SCOPE_EXPORTS))
__all__.extend(sorted(_ATTENTION_OCCURRENCE_STATE_EXPORTS))
__all__.extend(sorted(_DASHBOARD_SNAPSHOT_STORE_EXPORTS))
__all__.extend(sorted(_COMMUNICATION_FOLLOWUP_EXPORTS))
__all__.extend(sorted(_WORK_ITEM_ACTION_EXPORTS))
__all__.extend(sorted(_RULE_CATALOG_EXPORTS))
__all__.extend(sorted(_DASHBOARD_ANOMALY_PROJECTION_EXPORTS))


# Read-only symbols resolvable through "platform.agent_attention.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ("read_native_attention",)
