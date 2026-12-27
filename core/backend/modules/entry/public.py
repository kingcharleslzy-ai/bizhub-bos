"""Public activation gate for the generic manual-entry module (事项 #220)."""

from __future__ import annotations

from importlib import import_module

from backend.modules.platform.agent_runtime.public import runtime_module_is_enabled as _module_is_enabled

MODULE_ID = "entry"


def module_is_enabled(*, registry=None) -> bool:
    """模块装没装（构建时）；站点开没开员工录入另看 ``settings.manual_entry_enabled``（企业档案默认关）。"""
    return _module_is_enabled(MODULE_ID, registry=registry)


def __getattr__(name):
    # 读单记发货、收货时用录入页同一套：官方取价、认货品；员工报销那条待办卡上问什么、批准怎么记（用到才载）。
    if home := {"item_details": "service", "match_master": "prefill", "claim_card": "expense", "settle_claim": "expense",
                "PrefillRefused": "prefill", "read_list": "prefill"}.get(name):
        return getattr(import_module(f".{home}", __package__), name)
    raise AttributeError(name)


__all__ = ["MODULE_ID", "PrefillRefused", "claim_card", "item_details", "match_master", "module_is_enabled", "read_list", "settle_claim"]
