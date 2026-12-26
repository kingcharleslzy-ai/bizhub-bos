"""运维工具在线上的执行端：常驻后台进程里开一个只给本机同一用户用的套接字，开发机经 SSH 直接问它。

每次一个请求（一行 JSON），回一行 ``{"v": 2, "returncode": ..., "stdout": ...}``；没登记的工具回 ``unserved``。
不为每次调用新起整套程序（150～250 MB、导入一遍后端）。权限边界是“能 SSH 登进线上机的这个用户”：
套接字文件只有本用户可读写，不开网络端口、不另设口令。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.config import settings

logger = logging.getLogger(__name__)

_MAX_REQUEST_BYTES = 4 * 1024 * 1024


def socket_path() -> Path:
    return Path(str(settings.duty_board_socket_path))


def _record_call(tool: str, arguments: dict[str, Any], outcome: str) -> None:
    """记一行谁调了什么（只记参数名，不记内容），退役哪个工具、排查谁改了账都看它。"""
    from backend.kernel.runtime.public import repository_root, stable_runtime_data_root

    root = Path(os.environ.get("BIZHUB_DATA_DIR") or stable_runtime_data_root(
        repo_root=repository_root(), live_media_cache_root=settings.live_media_cache_root))
    row = {"time": datetime.now(UTC).isoformat(), "tool": tool, "action": arguments.get("action") or arguments.get("mode"),
           "arguments": sorted(arguments), "outcome": outcome}
    try:
        with open(root / "mcp-tool-calls.jsonl", "a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        logger.warning("tool call record failed: %s", tool, exc_info=True)


def _run_tool(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """在线程里另开事件循环跑（个别负责方会占住线程，不能卡住后台）。业务上不能这样办的回退出码 2。"""

    from backend.modules.platform.operations.public import report_program_error_soon

    from .operator_tools import operator_tools, run_operator_tool

    if tool not in operator_tools():
        return {"v": 2, "unserved": True}
    code, payload, outcome = 0, None, "ok"
    try:
        payload = asyncio.run(run_operator_tool(tool, arguments))
    except (ValueError, PermissionError) as exc:
        code, outcome = 2, str(getattr(exc, "code", "") or type(exc).__name__)
        payload = {"error": outcome, "message": str(exc)}
    except Exception as exc:
        # 程序本身的错：报成“程序报错”异常进值班台，再照实回给调用方。
        outcome = type(exc).__name__
        report_program_error_soon(f"工具 {tool}", exc)
        raise
    finally:
        _record_call(tool, arguments, outcome)
    return {"v": 2, "returncode": code, "stdout": json.dumps(payload, ensure_ascii=False, default=str)}


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        request = json.loads(await reader.readline() or b"{}")
        arguments = request.get("arguments")
        if request.get("v") != 2 or not isinstance(arguments, dict):
            reply = {"v": 2, "unserved": True}
        else:
            reply = await asyncio.to_thread(_run_tool, str(request.get("tool") or ""), arguments)
    except Exception as exc:  # noqa: BLE001 - 一次请求出错只回给调用方，服务照常接下一个
        logger.exception("duty desk tool service request failed")
        reply = {"v": 2, "returncode": 1, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}"[:2000]}
    try:
        writer.write(json.dumps(reply, ensure_ascii=False, default=str).encode() + b"\n")
        await writer.drain()
    finally:
        writer.close()


async def duty_board_service_job() -> None:
    """后台任务：在本机套接字上接值班台的工具调用，直到进程退出。"""

    path = socket_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(_handle, path=str(path), limit=_MAX_REQUEST_BYTES)
    os.chmod(path, 0o600)
    logger.info("duty desk tool service listening on %s", path)
    try:
        async with server:
            await server.serve_forever()
    finally:
        path.unlink(missing_ok=True)


__all__ = ["duty_board_service_job", "socket_path"]
