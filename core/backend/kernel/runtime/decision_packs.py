"""决定包先推导和预演，再逐份执行。失败就停，已办的份数随结果返回，已提交的外部请求不能靠本地回滚撤销。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any


async def run_decision_pack(
    *,
    name: str,
    mode: str,
    derive: Callable[[Any], Awaitable[Any]],
    preview: Callable[[Any, Any], Awaitable[dict[str, Any]]],
    apply: Callable[[Any, Any], Awaitable[dict[str, Any]]],
    split: Callable[[Any], Sequence[Any]] | None = None,
    session_factory: Callable[[], AbstractAsyncContextManager] | None = None,
) -> tuple[dict[str, Any], Any]:
    """返回（结果, 推导出的包）。``mode`` 是 ``preview`` 或 ``apply``（读回各脚本自己办）。"""

    if session_factory is None:
        from backend.database import async_session

        session_factory = async_session

    async with session_factory() as db:
        pack = await derive(db)
        checked = await preview(db, pack)
        if db is not None:
            await db.rollback()
    if mode == "preview":
        return {**checked, "pack": name}, pack
    if checked.get("status") != "ready":
        return {**checked, "pack": name, "applied": False, "error": f"{name}_pack_blocked_by_driver"}, pack

    # 拆出来一项都没有（已经办完）也照整包交一次，由负责方自己回“没有要办的”。
    parts = (list(split(pack)) if split is not None else []) or [pack]
    done: list[dict[str, Any]] = []
    for part in parts:
        async with session_factory() as db:
            result = await apply(db, part)
            if not result.get("applied"):
                if db is not None:
                    await db.rollback()
                stopped = {**result, "pack": name, "applied": False}
                if done:
                    # 前面几份已经提交：不是“什么都没落”，照实说办到了第几份。
                    stopped.update(partially_applied=True, applied_parts=len(done), parts=len(parts))
                return stopped, pack
            if db is not None:
                await db.commit()
        done.append(result)
    if len(done) == 1:
        return {**done[0], "pack": name}, pack
    merged: dict[str, Any] = {**done[-1], "pack": name, "applied": True, "parts": len(done)}
    written = [item.get("written") for item in done]
    if all(isinstance(value, int) for value in written):
        merged["written"] = sum(written)
    return merged, pack


__all__ = ["run_decision_pack"]
