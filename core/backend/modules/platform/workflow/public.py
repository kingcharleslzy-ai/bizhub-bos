"""Public workflow activation surface."""

MODULE_ID = "platform.workflow"


def module_is_enabled() -> bool:
    from backend.architecture.platform_module_public import module_is_enabled as _enabled

    return _enabled(MODULE_ID)


def job_factory() -> None:
    return None


def __getattr__(name: str):
    if name in {"abandon_stale_workflow_runs", "list_workflow_runs"}:
        from . import workflow_ledger_service as _workflow_ledger_service

        return getattr(_workflow_ledger_service, name)
    raise AttributeError(name)


def task_store():
    from . import tasks

    return tasks


__all__ = [
    "MODULE_ID", "module_is_enabled", "task_store", "abandon_stale_workflow_runs", "list_workflow_runs",
]


# Read-only symbols resolvable through "platform.workflow.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()
