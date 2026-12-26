"""业务入口的模块开关：负责模块没启用就拒绝。

模块号、``disabled_error_code`` 和归属的 record_type 都从启动时读进来的模块清单取，这里不留第二份名单。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from backend.architecture.enterprise_operations_public import require_module_enabled


class CoreBusinessOwnershipRegistryError(RuntimeError):
    """Fail-closed: a record_type did not resolve to exactly one owning module."""


def module_disabled_codes(*, registry: Any) -> dict[str, str]:
    """``module_id -> activation.disabled_error_code`` from the manifests."""

    return {
        module["module_id"]: module["activation"]["disabled_error_code"]
        for module in registry.payload["modules"]
        if (module.get("activation") or {}).get("disabled_error_code")
    }


def require_manifest_module_enabled(module_id: str, *, registry: Any) -> None:
    """Reject with the module's own declared disabled code when it is absent."""

    error_code = module_disabled_codes(registry=registry).get(module_id)
    if error_code is None:
        raise ValueError(f"unsupported_core_business_module:{module_id}")
    require_module_enabled(module_id, error_code, registry=registry)


def require_core_business_modules(module_ids: Iterable[str], *, registry: Any) -> None:
    for module_id in sorted(set(module_ids)):
        require_manifest_module_enabled(module_id, registry=registry)


def require_trade_record_module_enabled(record_type: str, *, registry: Any) -> None:
    owners = {
        module["module_id"]
        for module in registry.payload["modules"]
        for row in (module.get("ownership") or {}).get("record_types") or []
        if row.get("record_type") == str(record_type or "").strip()
    }
    if len(owners) > 1:
        raise CoreBusinessOwnershipRegistryError(f"{record_type}: declared by {sorted(owners)} (expected exactly 1)")
    for module_id in owners:
        require_manifest_module_enabled(module_id, registry=registry)


__all__ = [
    "CoreBusinessOwnershipRegistryError",
    "module_disabled_codes",
    "require_core_business_modules",
    "require_manifest_module_enabled",
    "require_trade_record_module_enabled",
]
