"""Assemble group-agent runtime bindings from the Host's enabled Manifest modules.

Contract assembly must stay import-light, so a module's running agents
(specs, adapters, queue entrypoints) are contributed through a separate lazy
``agent.runtime.<module_id>`` capability resolved only on first dispatch.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentRuntimeBinding:
    agent_name: str
    runtime_spec: Any
    adapter: Any
    resolve_business_date: Callable[[Any], str | None]
    queue_text: Callable[..., Awaitable[Any]]
    digest_order: int
    draft_record_types: frozenset[str] = frozenset()
    finalize_review_linked_context: Callable[..., Awaitable[Any]] | None = None
    start_delay_seconds: int = 0  # 几位同在一个进程，错开几秒起，免得扎堆
    require_enabled: Callable[[], None] = lambda: None  # 先查模块开没开，关着就不入队、不起循环


@dataclass(frozen=True)
class AgentRuntimeContribution:
    module_id: str
    bindings: tuple[AgentRuntimeBinding, ...]


def assemble_agent_runtime_bindings(registry: Any) -> dict[str, AgentRuntimeBinding]:
    """Resolve group-agent runtime bindings, rejecting duplicate dispatch keys."""
    bindings: dict[str, AgentRuntimeBinding] = {}
    groups: dict[str, str] = {}
    from .contributions import agent_provider_modules

    for module in agent_provider_modules(registry):
        module_id = module["module_id"]
        capability = f"agent.runtime.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, "agent_runtime_bindings")()
        if (
            not isinstance(contribution, AgentRuntimeContribution)
            or contribution.module_id != module_id
        ):
            raise ValueError(f"agent_runtime_provider_mismatch:{module_id}")
        for binding in contribution.bindings:
            if binding.agent_name in bindings:
                raise ValueError(f"agent_runtime_duplicate:{binding.agent_name}")
            for group_name in binding.runtime_spec.group_names:
                if group_name in groups:
                    raise ValueError(f"agent_runtime_group_duplicate:{group_name}")
                groups[group_name] = binding.agent_name
            bindings[binding.agent_name] = binding
    return bindings


_BINDINGS_HOST: Any = None
_BINDINGS_FOR_HOST: dict[str, AgentRuntimeBinding] | None = None


def agent_runtime_bindings() -> dict[str, AgentRuntimeBinding]:
    """Resolve group-agent bindings from the installed Host's Registry, lazily.

    Binding providers import the running agents' adapters and queue entrypoints,
    so they resolve on first dispatch instead of at Host installation — a
    single-role worker process still imports only its own role's modules.  The
    cache follows the installed Host: a different Host means a different
    process, never a hot switch.
    """

    global _BINDINGS_HOST, _BINDINGS_FOR_HOST
    from .agent_host import installed_agent_host

    host = installed_agent_host()
    if _BINDINGS_FOR_HOST is None or _BINDINGS_HOST is not host:
        _BINDINGS_FOR_HOST = assemble_agent_runtime_bindings(host.registry)
        _BINDINGS_HOST = host
    return _BINDINGS_FOR_HOST


def binding_for_group(group_name: str) -> AgentRuntimeBinding | None:
    for binding in agent_runtime_bindings().values():
        if group_name in binding.runtime_spec.group_names:
            return binding
    return None


def binding_for_agent(agent_name: str) -> AgentRuntimeBinding | None:
    return agent_runtime_bindings().get(agent_name)


def bindings_in_digest_order() -> list[AgentRuntimeBinding]:
    return sorted(
        agent_runtime_bindings().values(),
        key=lambda binding: (binding.digest_order, binding.agent_name),
    )


# 选模型和接口格式也按这个名字找（agent_model_routing）。只在这里定义一次：写成两个名字，就会拿别家的接口格式去发。
GENERIC_READER = "generic-reader"


def intake_shift(
    *, name: str, agent_name: str, group_names: tuple[str, ...], queue_tag: str, interval_seconds: int, quiet_seconds: int,
    cluster_gap_seconds: int, digest_order: int, queue_reason: str, role: str | None = None, start_delay_seconds: int = 0,
    require_enabled: Callable[[], None] = lambda: None,
    finalize_review_linked_context: Callable[..., Awaitable[Any]] | None = None, **spec_options: Any,
) -> AgentRuntimeBinding:
    """一位读单员的收件班次。各家、各岗只填这张表，入队、取件、归批、循环都是同一套程序（#4956：以前每位各抄一份约两百行）。"""
    import asyncio
    from .business_agent_semantic_group_runtime import SemanticGroupAgentAdapter
    from .group_agent_runtime_service import SEMANTIC_GROUP_AGENT_OWNER, GroupAgentRuntimeSpec

    spec = GroupAgentRuntimeSpec(
        name=name, label=agent_name, owner=SEMANTIC_GROUP_AGENT_OWNER, group_names=group_names, queue_parsed_type=queue_tag,
        pending_parse_status="agent_pending", consumer_interval_seconds=interval_seconds, consumer_lock=asyncio.Lock(),
        queue_quiet_seconds=quiet_seconds, **spec_options)

    def business_date(message) -> str | None:
        return message.wechat_timestamp.date().isoformat() if message.wechat_timestamp else None

    adapter = SemanticGroupAgentAdapter(agent_name, role or name, spec, business_date, cluster_gap_seconds)

    async def queue_text(*, message, db):
        from .business_agent_semantic_queue import queue_business_agent_semantic_message

        require_enabled()
        if spec.readable is not None and not (message.group_name in group_names and spec.readable(message)):
            raise PermissionError("来源未绑定到本岗位")
        return await queue_business_agent_semantic_message(
            message=message, db=db, adapter=adapter, image_format=None, image_tier=None, queue_reason=queue_reason)

    return AgentRuntimeBinding(
        agent_name=agent_name, runtime_spec=spec, adapter=adapter, resolve_business_date=business_date,
        queue_text=queue_text, digest_order=digest_order,
        finalize_review_linked_context=finalize_review_linked_context, start_delay_seconds=start_delay_seconds,
        require_enabled=require_enabled)


async def intake_loop(binding: AgentRuntimeBinding) -> None:
    """企业读单员的常驻循环：模块关着不起；岗位被插件关掉时不读、单子留着；顺带补待审说明。"""
    from functools import partial
    from backend.database import async_session
    from .business_agent_semantic_gate import log_business_agent_semantic_fingerprints
    from .group_agent_runtime_service import consume_pending_group_agent_queue_once, group_agent_consumer_loop

    binding.require_enabled()
    spec = binding.runtime_spec
    log_business_agent_semantic_fingerprints(role=spec.name, logger=logger)
    await group_agent_consumer_loop(
        label=spec.label, interval_seconds=spec.consumer_interval_seconds, initial_delay_seconds=binding.start_delay_seconds,
        consume_once=partial(consume_pending_group_agent_queue_once, adapter=binding.adapter, session_factory=async_session),
        logger=logger, review_agent_name=binding.agent_name)


def generic_reader_binding() -> AgentRuntimeBinding:
    from backend.config import settings
    from .original_source_read import source_message_store

    groups = tuple(settings.group_list)
    if source_message_store().intake_sources():
        # 直投、原生收信和三家长连接渠道共用同一收件组，都交这一个岗位。
        groups += (source_message_store().DIRECT_GROUP,)

    def readable(message) -> bool:
        """这一轮能不能读：原件收齐了、发件人认得、来自本公司现在启用的渠道。不符的留在队里，不挡别的单。"""
        store, source = source_message_store(), message.source or {}
        if not store.ready_for_reader(message):
            return False
        channels = store.intake_sources() | (frozenset({"wechat"}) if settings.group_list else frozenset())
        if (store.verified_sender(message.sender) and source.get("channel", "wechat") in channels
                and (not source or (source.get("tenant"), source.get("connection"))
                     == (settings.erpnext_company, settings.erpnext_site))):
            return True
        logger.warning("收件 %s 不是本公司现在启用的渠道收的，先不读", message.id)
        return False

    return intake_shift(
        name=GENERIC_READER, agent_name=GENERIC_READER, role="generic", group_names=groups, queue_tag="generic_reader",
        interval_seconds=settings.generic_reader_consumer_interval_seconds, quiet_seconds=settings.generic_reader_queue_quiet_seconds,
        private_quiet_seconds=settings.generic_reader_private_quiet_seconds, cluster_gap_seconds=settings.generic_reader_cluster_gap_seconds,
        digest_order=1, queue_reason="generic_source", readable=readable, max_lanes=settings.generic_reader_max_lanes)


async def generic_reader_once():
    import time
    from backend.database import async_session
    from .business_agent_semantic_group_runtime import ORIGINALS_DIR
    from .group_agent_runtime_service import consume_pending_group_agent_queue_once, record_duty_desk_consumer_heartbeat
    from .public import generic_reader_ready
    from .original_source_read import source_message_store
    from .owner_threshold_service import load_owner_thresholds

    binding = binding_for_agent(GENERIC_READER)
    if not binding or not binding.runtime_spec.group_names or not generic_reader_ready():
        return {"status": "disabled", "message": "待启用读单"}
    outcome = {}
    try:
        await source_message_store().verify_ingress_user()
        await load_owner_thresholds(None)  # 老板在网页上拨的“直接记／先点一下”，这一轮就按新的办
        outcome = await consume_pending_group_agent_queue_once(adapter=binding.adapter, session_factory=async_session)
        return outcome
    finally:
        # 原件只为读单取到本机，读完清掉；留十分钟，免得清掉网页那边点重读时刚取的。还有道在读就留两小时，别抽走它手上的。
        keep_seconds = 7200 if binding.runtime_spec.lanes else 600
        for path in ORIGINALS_DIR.glob("*"):
            if path.stat().st_mtime < time.time() - keep_seconds:
                path.unlink(missing_ok=True)
        if outcome.get("status") != "skipped_locked":
            ok = outcome.get("status") == "ok"
            await record_duty_desk_consumer_heartbeat(None, job="generic_reader", succeeded=ok,
                failure_category=None if ok else outcome.get("failure_category") or "reader_failed")


async def generic_reader_loop() -> None:
    import asyncio
    from .group_agent_runtime_service import group_agent_consumer_loop
    spec = binding_for_agent(GENERIC_READER).runtime_spec
    try:
        await group_agent_consumer_loop(label=spec.label, interval_seconds=spec.consumer_interval_seconds,
                                        initial_delay_seconds=0, consume_once=generic_reader_once, logger=logger)
    finally:  # 停的时候各道一起收
        lanes = list(spec.lanes.values())
        for lane in lanes:
            lane.cancel()
        await asyncio.gather(*lanes, return_exceptions=True)
