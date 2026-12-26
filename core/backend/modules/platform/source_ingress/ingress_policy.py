"""Assemble ingress symbol slots from the Host's enabled Manifest modules.

The message parser, the WeChat workbench projection and the WeCom supervisor bot
are ``platform.source_ingress`` code: they dispatch ingress traffic but own no
customer business rule, so they must not import customer modules.  Each enabled
module contributes its own appliers and source configuration through the
lazy ``source_ingress.ingress_policy.<module_id>`` capability; the platform shell
rejects conflicting providers and requires a slot only when its entrypoint runs.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields
from typing import Any, Awaitable, Callable

_PERSON_ACTING: ContextVar[bool] = ContextVar("intake_person_acting", default=False)


@contextmanager
def intake_as_person():
    """人在待办上点处理时，取原件、改收件状态用他本人的账号，看不看得到、改不改得了由账本按本人权限判。

    为什么：通用版网页自己那把收件钥匙只看得到网页投的单，群里来的消息一条也看不到，点“入账”会报找不到来源消息。"""
    token = _PERSON_ACTING.set(True)
    try:
        yield
    finally:
        _PERSON_ACTING.reset(token)


def ingress_client(client):
    from backend.config import settings
    if settings.generic_runtime and not _PERSON_ACTING.get():
        token = settings.erpnext_ingress_api_token.strip()
        if (not token or not settings.erpnext_ingress_user or settings.erpnext_ingress_user in {"Administrator", "Guest"}
                or token.split(":")[0] in {t.strip().split(":")[0] for t in (
                    settings.erpnext_api_token, settings.erpnext_reader_agent_api_token,
                    settings.erpnext_director_agent_api_token, settings.erpnext_duty_task_api_token)}):
            raise PermissionError("请配置独立收件身份")
        return client(base_url=settings.erpnext_base_url, site=settings.erpnext_site, token=token)
    return client.from_settings()


@dataclass(frozen=True)
class IngressPolicy:
    """Optional capabilities; require a provider only at the consuming entrypoint."""

    # 看板日报
    build_supervisor_daily_report: Callable[..., Awaitable[Any]] | None = None
    # 人工改过生长日报后留纠错样本
    record_growth_correction_sample: Callable[..., Awaitable[Any]] | None = None
    # 审后要收尾关联来源的单据类型（调用时取）、群名单与收尾函数
    linked_context_draft_types: Callable[[], Any] | None = None
    linked_context_groups: Any = None
    finalize_review_linked_context: Callable[..., Awaitable[Any]] | None = None

    def require(self, slot: str) -> Any:
        value = getattr(self, slot)
        if value is None:
            raise ValueError(f"ingress_policy_slot_missing:{slot}")
        return value


@dataclass(frozen=True)
class IngressPolicyContribution:
    module_id: str
    ingress: IngressPolicy = IngressPolicy()


def assemble_ingress_policy(registry: Any) -> IngressPolicy:
    """Merge enabled contributions, rejecting wrong providers and duplicates."""

    merged: dict[str, Any] = {}
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"source_ingress.ingress_policy.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(
            capability, "ingress_policy_contribution"
        )()
        if (
            not isinstance(contribution, IngressPolicyContribution)
            or contribution.module_id != module_id
        ):
            raise ValueError(f"ingress_policy_provider_mismatch:{module_id}")
        for slot in fields(IngressPolicy):
            value = getattr(contribution.ingress, slot.name)
            if value is None:
                continue
            if slot.name in merged:
                raise ValueError(f"ingress_policy_slot_duplicate:{slot.name}")
            merged[slot.name] = value
    return IngressPolicy(**merged)


_INGRESS_POLICY: IngressPolicy | None = None
_INGRESS_HOST: Any = None


def ingress_policy() -> IngressPolicy:
    global _INGRESS_POLICY, _INGRESS_HOST
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    host = installed_agent_host()
    if _INGRESS_POLICY is None or _INGRESS_HOST is not host:
        _INGRESS_POLICY = assemble_ingress_policy(host.registry)
        _INGRESS_HOST = host
    return _INGRESS_POLICY


def reset_ingress_policy_cache() -> None:
    global _INGRESS_POLICY, _INGRESS_HOST
    _INGRESS_POLICY = None
    _INGRESS_HOST = None
