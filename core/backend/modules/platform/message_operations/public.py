"""Public message-operations router provider."""

from backend.architecture.platform_module_public import module_is_enabled as _enabled

MODULE_ID = "platform.message_operations"


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


def job_factory() -> None:
    return None


# Declared provider of ``attention.ai_patrol.platform.message_operations``: the
# owner-words inbox, resolved through the Profile Registry instead of importing this shell.
_AI_PATROL_EXPORTS = frozenset({
    "AI_PATROL_SCOPE",
    "OWNER_WORDS_FEEDBACK_TYPE",
    "lookup_owner_words",
    "read_owner_words",
    "record_owner_words",
})


# 消息平台摘要（微信+邮件合成），企业的快照清单与异常汇总读这里。
_MESSAGE_PLATFORM_EXPORTS = frozenset({
    "MESSAGE_PLATFORM_RULE_ROWS",
    "MESSAGE_SUMMARY_SNAPSHOT_KEY",
    "compute_message_summary_snapshot",
    "get_message_platform_summary",
    "read_message_platform_summary",
})


def __getattr__(name: str):
    # The router stays lazy so importing this public surface does not pull the
    # whole message-platform router graph into every consumer.
    if name == "message_platform_router":
        from backend.routers.message_platform import router as message_platform_router

        return message_platform_router
    if name in {
        "add_note",
        "claimed_owner_reply",
        "call_duty_board",
        "duty_board_open_tasks",
        "duty_board_finished_tasks",
        "settle_read_failure",
        "card_answers",
        "may_open_separately",
        "open_wechat_reviews",
        "require_recorded",
    }:
        # 值班任务板：MCP 值班台面的 duty_board 工具、待办清单的等回答问题读这里。
        from . import duty_board as _duty_board

        return {
            "add_note": _duty_board.add_note,
            "claimed_owner_reply": _duty_board.claimed_owner_reply,
            "call_duty_board": _duty_board.call_duty_board,
            "duty_board_open_tasks": _duty_board.open_tasks,
            "duty_board_finished_tasks": _duty_board.finished_tasks,
            "settle_read_failure": _duty_board.settle_read_failure,
            "card_answers": _duty_board.card_answers,
            "may_open_separately": _duty_board.may_open_separately,
            "open_wechat_reviews": _duty_board.open_wechat_reviews,
            "require_recorded": _duty_board.require_recorded,
        }[name]
    if name in _AI_PATROL_EXPORTS:
        from . import ai_patrol_service as _ai_patrol_service

        return getattr(_ai_patrol_service, name)
    if name in _MESSAGE_PLATFORM_EXPORTS:
        from . import message_platform_service as _message_platform_service

        return getattr(_message_platform_service, name)
    if name in {"INBOUND_SWITCH_KEYS", "OUTBOUND_SWITCH_KEYS", "SWITCH_KEYS", "connector_switch_enabled",
                "closed_by_plugins", "load_ai_patrol_push_state", "plugins", "registered", "set_connector_switch"}:
        from . import ai_patrol_push_switch as _switch

        return getattr(_switch, name)
    if name == "plain":
        from .duty_todo_store import plain

        return plain
    if name == "submission_results":
        from .submission_results import submission_results

        return submission_results
    raise AttributeError(name)


def edit_datasets():
    """统一更正入口里本模块管的数据集：重开关注（原生关注待办改回打开并留评论）；值班台兜底用的通用更正
    （任意 ERPNext 单据改栏位、作废重做、作废，所有者 12-07 定，写法在平台运维层 ``erpnext_document_dataset``）。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.modules.platform.evidence.public import EditDatasetContribution

    from .attention_reopen import attention_reopen_dataset

    registry = get_runtime_registry()
    generic, validators = registry.resolve_capability(
        "platform.operations.composition", "erpnext_document_dataset")()
    return EditDatasetContribution(module_id=MODULE_ID, specs=(attention_reopen_dataset(), generic),
                                   field_validators=validators)


__all__ = ["MODULE_ID", "edit_datasets", "message_platform_router", "module_is_enabled"]
__all__.extend([
    "call_duty_board",
    "duty_board_open_tasks",
    "add_note",
    "claimed_owner_reply",
    "duty_board_finished_tasks",
    "settle_read_failure",
])
__all__.extend(sorted(_AI_PATROL_EXPORTS))
__all__.extend(sorted(_MESSAGE_PLATFORM_EXPORTS))

# Read-only symbols resolvable through "platform.message_operations.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()


def attention_policy_contribution():
    """本模块在关注链上登记的东西（``attention.policy.platform.message_operations``）。"""
    from .attention_policy import attention_policy_contribution as provide

    return provide()


__all__.append("attention_policy_contribution")


def task_client():
    from .duty_todo_store import _ledger
    return _ledger()


def duty_user():
    from .duty_todo_store import service_user
    return service_user()


__all__ += ["task_client", "duty_user"]
