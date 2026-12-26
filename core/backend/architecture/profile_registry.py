"""The process's declared Runtime Registry."""

from __future__ import annotations

from backend.kernel.profile_registry import RuntimeRegistry, RuntimeRegistryError, registered_business_facts


def get_runtime_registry() -> RuntimeRegistry:
    """Read the entrypoint's declared Registry; never select a customer here."""
    from .runtime_startup import _get_declared_registry

    return _get_declared_registry()


__all__ = ["RuntimeRegistry", "RuntimeRegistryError", "get_runtime_registry", "registered_business_facts"]
