"""已答复待审里“按答复盘点切片库存”这一步由企业模块提供（capability ``agent.interface.mcp.<module_id>``）。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from backend.modules.platform.agent_runtime.public import installed_agent_host


@dataclass(frozen=True)
class McpAnsweredReviewInventory:
    """Answered-review inventory stocktake writer contributed by one customer module."""

    apply_stocktake: Callable[..., Awaitable[Any]]
    error_type: type[Exception]


def answered_review_inventory() -> McpAnsweredReviewInventory | None:
    """本站启用模块里唯一的提供方；没有就是 None，登记了两家就停。"""
    registry = installed_agent_host().registry
    capabilities = [
        capability for module in registry.payload.get("modules", [])
        if (capability := f"agent.interface.mcp.{module['module_id']}")
        in (module.get("capabilities") or {}).get("provides", [])
    ]
    if len(capabilities) > 1:
        raise ValueError(f"mcp_interface_slot_duplicate:{capabilities}")
    return registry.resolve_capability(capabilities[0], "mcp_interface_contribution")() if capabilities else None
