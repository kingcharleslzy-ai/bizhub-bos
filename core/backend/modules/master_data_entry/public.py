"""Public policy port and activation gate for the generic master-data entry module."""

from __future__ import annotations

from backend.modules.platform.agent_runtime.public import runtime_module_is_enabled as _module_is_enabled

from .policy import MasterDataEntryPolicy

MODULE_ID = "master_data_entry"

_GOVERNANCE_EXPORTS = frozenset({
    "apply_business_party_merge",
    "preview_business_party_merge",
})


_ALIAS_EXPORTS = frozenset({"ALIAS_FIELD", "ALIAS_SEP", "add_party_alias", "alias_values", "check_aliases", "edit_aliases"})


def module_is_enabled(*, registry=None) -> bool:
    return _module_is_enabled(MODULE_ID, registry=registry)


def edit_datasets():
    """通用更正数据集（往来方、物料、计量单位等），经能力 ``business.edit_datasets.master_data_entry`` 取。"""
    from .edit_datasets import edit_datasets as provide

    return provide()


def __getattr__(name: str):
    if name in _ALIAS_EXPORTS:
        from . import edit_datasets as datasets

        return getattr(datasets, name)
    if name in _GOVERNANCE_EXPORTS:
        from . import governance

        return getattr(governance, name)
    raise AttributeError(name)


__all__ = [
    "MasterDataEntryPolicy",
    "edit_datasets",
    "module_is_enabled",
    *sorted(_GOVERNANCE_EXPORTS),
    *sorted(_ALIAS_EXPORTS),
]


# Read-only symbols resolvable through "master_data_entry.read"; writer functions never enter.
__read_api__: tuple[str, ...] = (
    "preview_business_party_merge",
)
