"""Runtime lifecycle primitives shared by the web and worker processes."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from .architecture.profile_registry import get_runtime_registry


logger = logging.getLogger(__name__)
# 网页和后台任务都从这里起。httpx 每查一次账本记一行，占了日志八成多，留 7 天的日志只剩 20 小时；
# 只记警告以上，账本没办成的由 erpnext_client 自己记一行。
logging.getLogger("httpx").setLevel(logging.WARNING)


async def ensure_live_database_ready() -> None:
    """Legacy business SQLite is retired; live runtime reads and writes ERPNext directly."""
    return None


async def dispose_live_database() -> None:
    """No local business SQLite engine is held open in ERPNext-native runtime."""
    return None


def run_profile_startup_hooks(background_tasks: dict[str, asyncio.Task]) -> None:
    registry = get_runtime_registry()
    for binding in registry.startup_hook_bindings():
        hook = registry.resolve_symbol(binding["factory"])
        task = hook()
        if isinstance(task, asyncio.Task):
            background_tasks[binding["hook_id"]] = task


async def stop_live_background_tasks(tasks: dict[str, asyncio.Task]) -> None:
    for task in tasks.values():
        task.cancel()
    for task in tasks.values():
        with contextlib.suppress(asyncio.CancelledError):
            await task
