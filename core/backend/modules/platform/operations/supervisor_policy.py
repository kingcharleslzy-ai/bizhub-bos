"""Assemble the on-duty supervisor policy slots only from enabled Manifest modules.

``platform.operations`` must not import customer modules: each enabled module
offers its own readers and builders through ``operations.supervisor_policy.<module_id>``;
this file only assembles exactly one provider per named slot and fails closed otherwise.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any


@dataclass
class SupervisorPolicy:
    """Selected business readers; absent modules add nothing."""

    build_growth_daily_image_digest: Any = None
    build_supervisor_daily_report: Any = None
    morning_brief_policy: Any = None
    build_supervisor_morning_brief: Any = None
    build_morning_attendance_brief_result: Any = None
    attendance_module_is_enabled: Any = None


@dataclass
class SupervisorPolicyContribution(SupervisorPolicy):
    module_id: str = ""


def assemble_supervisor_policy(registry: Any) -> SupervisorPolicy:
    """Resolve supervisor-policy providers through this Registry, fail-closed."""

    policy = SupervisorPolicy()
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"operations.supervisor_policy.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, "supervisor_policy_contribution")()
        if not isinstance(contribution, SupervisorPolicyContribution) or contribution.module_id != module_id:
            raise ValueError(f"supervisor_policy_provider_mismatch:{module_id}")
        for slot in fields(SupervisorPolicy):
            value = getattr(contribution, slot.name)
            if value is None:
                continue
            if getattr(policy, slot.name) is not None:
                raise ValueError(f"supervisor_policy_slot_duplicate:{slot.name}")
            setattr(policy, slot.name, value)
    return policy


_SUPERVISOR_POLICY: SupervisorPolicy | None = None
_SUPERVISOR_HOST: Any = None


def supervisor_policy() -> SupervisorPolicy:
    global _SUPERVISOR_POLICY, _SUPERVISOR_HOST
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    host = installed_agent_host()
    if _SUPERVISOR_POLICY is None or _SUPERVISOR_HOST is not host:
        _SUPERVISOR_POLICY = assemble_supervisor_policy(host.registry)
        _SUPERVISOR_HOST = host
    return _SUPERVISOR_POLICY
