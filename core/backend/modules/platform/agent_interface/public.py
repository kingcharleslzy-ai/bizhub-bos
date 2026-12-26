"""Public Agent-interface discovery surface."""

from backend.architecture.platform_module_public import module_is_enabled as _enabled

MODULE_ID = "platform.agent_interface"


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


def job_factory() -> None:
    return None


_FACT_QUERY_EXPORTS = frozenset({
    "BusinessFactQueryError",
    "list_queryable_facts",
    "run_fact_query",
})


_BOT_CLUSTER_CATALOG_EXPORTS = frozenset({
    "ALLOWED_REALTIME_BOT_TOOLS",
    "BotCatalog",
    "BotCatalogError",
    "BotSpec",
    "GENERIC_PAGE_CALIBER_RULES_ZH",
    "compose_bot_instructions",
    "export_workbuddy_plugin_bundle",
    "export_workbuddy_plugin_zip_bytes",
    "load_bot_catalog",
    "load_site_readonly_context",
    "skill_summaries",
})


_BOT_CLUSTER_TEAM_EXPORTS = frozenset({
    "BotModelConfig",
    "BotRuntimeConfigError",
    "BotTurnContext",
    "TEAM_ID",
    "build_agno_model",
    "build_agno_tools",
    "build_routed_agno_model",
    "build_routed_bot_model",
    "build_supervisor_team",
    "default_session_id",
    "get_supervisor_session",
    "list_supervisor_runs",
    "open_team_db",
    "reset_supervisor_session",
    "resolve_bot_route_configs",
    "resolve_model_config",
    "resolve_user_id",
    "run_readonly_agno_agent",
    "run_supervisor_team_reply",
    "stream_supervisor_agui",
})


_ACP_SLOT_EXPORTS = frozenset({
    "AcpCliDisabledError",
    "AcpCliError",
    "AcpCliProfile",
    "AcpCliSlot",
    "AcpCliTimeoutError",
    "AcpPermissionPolicy",
    "AcpRunResult",
    "PRESET_ACP_PROFILES",
    "acp_slot_status",
    "resolve_acp_profile",
})


_BOT_MCP_HTTP_EXPORTS = frozenset({
    "LoopbackDutyMcpServer",
    "build_duty_desk_inprocess_tools",
    "build_internal_duty_mcp_server",
})


def __getattr__(name: str):
    if name == "bot_cluster_router":
        from .bot_cluster_router import router as bot_cluster_router

        return bot_cluster_router
    if name in _BOT_CLUSTER_CATALOG_EXPORTS:
        from . import bot_cluster_catalog as _bot_cluster_catalog

        return getattr(_bot_cluster_catalog, name)
    if name in _BOT_CLUSTER_TEAM_EXPORTS:
        from . import bot_cluster_team as _bot_cluster_team

        return getattr(_bot_cluster_team, name)
    if name in _ACP_SLOT_EXPORTS:
        from . import acp_cli_slot as _acp_cli_slot

        return getattr(_acp_cli_slot, name)
    if name in _BOT_MCP_HTTP_EXPORTS:
        from . import bot_mcp_http as _bot_mcp_http

        return getattr(_bot_mcp_http, name)
    if name == "McpAnsweredReviewInventory":
        from .mcp_capabilities import McpAnsweredReviewInventory

        return McpAnsweredReviewInventory
    if name in _FACT_QUERY_EXPORTS:
        from . import business_fact_query_service as _business_fact_query_service

        return getattr(_business_fact_query_service, name)
    raise AttributeError(name)


__all__ = [
    "BusinessFactQueryError",
    "list_queryable_facts",
    "run_fact_query",
    "McpAnsweredReviewInventory",
    "MODULE_ID",
    "module_is_enabled",
    "bot_cluster_router",
    *sorted(_BOT_CLUSTER_CATALOG_EXPORTS),
    *sorted(_BOT_CLUSTER_TEAM_EXPORTS),
    *sorted(_ACP_SLOT_EXPORTS),
    *sorted(_BOT_MCP_HTTP_EXPORTS),
]


# Read-only symbols resolvable through "platform.agent_interface.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = (
    "compose_bot_instructions",
    "load_bot_catalog",
    "load_site_readonly_context",
    "run_readonly_agno_agent",
    "run_supervisor_team_reply",
    "skill_summaries",
)
