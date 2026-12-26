"""开发机上的运维工具转到线上执行：经 SSH 交给线上后台常驻的工具服务（``tool_service``），只依赖标准库。

查现在的账不走这里：开发会话、值班台、读单、总监都用 ERPNext 官方查账工具。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from typing import Any

from backend.kernel.runtime.public import site_config_value

# 读线上走哪台机、哪个后端目录由部署配置给出，代码里没有任何客户的默认值。
LIVE_READ_SSH_HOST_ENV = "BIZHUB_LIVE_READ_SSH_HOST"
LIVE_READ_BACKEND_ROOT_ENV = "BIZHUB_LIVE_READ_BACKEND_ROOT"


class BizhubMcpError(ValueError):
    """User-facing tool error with a stable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"error": self.code, "message": self.message}


def live_read_target() -> tuple[str, str]:
    """(SSH host, backend root) of this deployment's live relay; stop when unset."""

    host = os.environ.get(LIVE_READ_SSH_HOST_ENV, "").strip() or str(site_config_value("live_ssh_host")).strip()
    root = os.environ.get(LIVE_READ_BACKEND_ROOT_ENV, "").strip() or str(site_config_value("deploy_root"))
    root = root.strip().rstrip("/")
    if not host or not root:
        raise BizhubMcpError(
            "live_read_not_configured",
            "本部署未配置线上读取：站点配置里没有 live_ssh_host 和 deploy_root（环境变量 "
            f"{LIVE_READ_SSH_HOST_ENV}、{LIVE_READ_BACKEND_ROOT_ENV} 可覆盖），不连任何线上机器。",
        )
    return host, root


def truncate(text: str, limit: int = 2000) -> str:
    text = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s]+", r"\1[redacted]", text)
    text = re.sub(r"(?i)((?:api[_-]?key|token|secret|cookie|password)\s*[:=]\s*)[^\s]+", r"\1[redacted]", text)
    return text if len(text) <= limit else f"{text[:limit]}... [truncated {len(text) - limit} chars]"


def relay_live_tool(tool: str, arguments: dict[str, Any], *, timeout_seconds: int = 900) -> dict[str, Any]:
    """在线上机跑一个工具的唯一入口。常驻服务没在跑（后台重启那几秒）就照实报错，不另起整套程序兜底。"""

    from .tool_service_client import CLIENT_SOURCE

    host, root = live_read_target()
    request = json.dumps({"v": 2, "tool": tool, "arguments": arguments}, ensure_ascii=False, default=str)
    done = subprocess.run(
        ["ssh", host, f"python3 -c {shlex.quote(CLIENT_SOURCE)} "
                      f"{shlex.quote(f'{root}/runtime/duty-board.sock')} {shlex.quote(request)}"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_seconds,
    )
    if done.returncode == 3:
        raise BizhubMcpError("live_tool_service_unavailable", "线上后台的工具服务没在跑（多半正在重启），过一会再试")
    try:
        if done.returncode != 0:
            raise ValueError(done.stderr or done.stdout)
        reply = json.loads(done.stdout)
        if reply.get("unserved"):
            raise BizhubMcpError("live_tool_not_registered", f"线上没有登记这项工具：{tool}")
        if reply.get("returncode") not in (0, 2):
            raise ValueError(reply.get("stderr") or reply.get("stdout"))
        payload = json.loads(reply["stdout"])
    except BizhubMcpError:
        raise
    except (ValueError, KeyError, AttributeError) as exc:
        raise BizhubMcpError("live_tool_failed", truncate(str(exc) or "线上工具没有返回结果")) from exc
    if reply["returncode"] == 2:
        raise BizhubMcpError(str(payload.get("error") or "live_tool_failed"), truncate(str(payload.get("message") or payload)))
    return payload
