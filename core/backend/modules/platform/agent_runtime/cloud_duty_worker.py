"""云端值班台的定时循环：隔一会儿（默认 15 秒）看一眼任务板，有活就领一件、办一件，办完就结束。企业站和通用版走同一条（#5043）。

- 用什么来办是一个设定（``BIZHUB_DUTY_DESK_TRACK``）：``agno_api`` 直接问在线模型（默认）；``acp_cli`` 用包月的外部助手，
  它坏了、没接上工具，同一轮换在线模型接着办。两边的手册、工具、规矩是同一份。
- 外部助手在零源码零密钥的隔离目录里跑，只拿得到本机回环口上的值班工具（一次性令牌），不能执行命令、写文件、改代码。
- 出什么故障都隔几分钟再试，最长隔 8 分钟，不停死；为什么停着写进状态文件和账本里的心跳，页面和健康巡检照着报。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shlex
import time
from typing import Any

from backend.architecture.profile_registry import get_runtime_registry
from backend.config import settings
from backend.kernel.runtime.public import acting_agent

from .agent_activity import working
from .agent_model_routing import model_spec, record_usage
from .handbook import bookkeeping_rules, handbook_page

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[4]

_AUTH_EXPIRED_RE = re.compile(
    r"http\s*401\b|\b401\s+unauthori[sz]ed|invalid[_\s-]?api[_\s-]?key|"
    r"token[\s_-]*(?:is[\s_-]*)?expired|device[\s_-]*auth[\s_-]*(?:expired|failed|required)|"
    r"not[\s_-]+logged[\s_-]+in|login[\s_-]+required|"
    r"auth(?:entication)?[\s_-]*(?:failed|expired|unavailable)|session[\s_-]+expired|re-?authenticate",
    re.IGNORECASE,
)

_PROMPT = "请领取一件待办，查清并办完。"
_EXTERNAL_RETRY_SECONDS = 1800
_EXTERNAL = {"retry_at": 0.0}  # 外部助手坏了以后半小时内直接用在线模型，不让每一件都先白等它一遍；只在内存里，重启就再试
_BEAT: dict[str, Any] = {"at": 0.0, "said": None}  # 上次往账本记心跳的时刻和说的话；只在内存里，重启先记一次


class ModelUnavailable(RuntimeError):
    """大模型那头没办成（钥匙被拒、没余额、连不上），跟手上这件事无关。"""


def is_cloud_duty_desk_enabled() -> bool:
    """云端值班台总开关（默认 False，确保不与本机定时值班抢单）。"""
    return bool(settings.cloud_duty_desk_enabled)


def is_auth_expired_error(text: str | Exception) -> bool:
    """识别模型或外部 CLI 登录/授权失效错误，用于及时触发健康告警。"""
    return bool(_AUTH_EXPIRED_RE.search(str(text or "")))


def cloud_duty_status_file(status_path: str | Path | None = None) -> Path:
    raw = str(status_path or settings.cloud_duty_status_path or "state/cloud_duty_worker_status.json").strip()
    return Path(raw).expanduser()


def read_cloud_duty_status(status_path: str | Path | None = None) -> dict[str, Any]:
    """只读读取云端值班台最近一次探活与运行状态 JSON（实时同步当前开关状态，防关停后旧文件误报）。"""
    enabled_now = is_cloud_duty_desk_enabled()
    path = cloud_duty_status_file(status_path)
    if not path.is_file():
        return {
            "enabled": enabled_now,
            "track": str(settings.duty_desk_track or "agno_api"),
            "status": "disabled" if not enabled_now else "never_run",
            "consecutive_failures": 0,
            "auth_expired": False,
        }
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return {
                **loaded,
                "config_enabled": enabled_now,
                "enabled": bool(loaded.get("enabled")) and enabled_now if status_path is None else bool(loaded.get("enabled")),
            }
    except (OSError, ValueError):
        pass
    return {
        "enabled": enabled_now,
        "track": str(settings.duty_desk_track or "agno_api"),
        "status": "unreadable",
        "consecutive_failures": 0,
        "auth_expired": False,
    }


def _write_cloud_duty_status(payload: Mapping[str, Any], *, status_path: str | Path | None = None) -> Path:
    path = cloud_duty_status_file(status_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def _enterprise_page(name: str) -> Path | None:
    """现装企业自己写的那一页（从企业模块目录算起），没写就是空。"""
    profile_id = str(settings.runtime_profile_id or "").strip()
    page = _REPO_ROOT / "backend" / "modules" / "customer" / profile_id / name
    return page if profile_id and page.is_file() else None


def prepare_cloud_duty_sandbox(workspace_dir: str | Path | None = None) -> Path:
    """外部助手的隔离工作目录（零源码、零密钥，必须位于仓库与部署根之外）。"""
    raw_dir = str(workspace_dir or settings.cloud_duty_workspace_dir or "/tmp/bizhub-cloud-duty-sandbox").strip()
    sandbox = Path(raw_dir).expanduser().resolve()
    # 安全防线：严禁把隔离目录放在代码仓或部署根之内（防止向上一级读到 live.env / AGENTS.md / 后端源码）。
    roots = [_REPO_ROOT, *([Path(raw).expanduser().resolve()] if (raw := str(settings.deploy_root or "").strip()) else [])]
    if any(sandbox.is_relative_to(root) for root in roots) or (sandbox / "backend").is_dir() or (sandbox / ".git").exists():
        raise ValueError(f"cloud duty sandbox must be outside source repository and deploy_root: {sandbox}")
    sandbox.mkdir(parents=True, exist_ok=True, mode=0o700)
    return sandbox


def duty_handbook() -> dict[str, str]:
    """值班台照着办的手册（各家同一份）和本企业补充的规则，“定制 → 规则”也读这两份原文。"""
    own = _enterprise_page("agent_assembly/config/duty_desk.md")
    return {"值班手册": handbook_page(Path(__file__).with_name("duty_page.md")), "本企业值班规则": handbook_page(own) if own else ""}


def _resolve_capability(capability: str, symbol: str) -> Any:
    return get_runtime_registry().resolve_capability(capability, symbol)


async def _duty_instructions() -> str:
    # 两条轨道共用手册和老板写在账本里的规矩，只拼在这一处：以前规矩只接在直接问模型那条轨，走外部助手的公司一条都看不到。
    from .erpnext_read_tools import company_rules

    common = _enterprise_page("simple_reader_common.md")
    parts = [f"## {title}\n{text}" for title, text in duty_handbook().items() if text]
    # 怎么记账跟读单员看同一页：以前值班台没有这页，同一条规矩要在手册里另抄一遍，两边各改各的（#4956）。
    parts.append(
        "## 怎么记账（读单员照的也是这份）\n核对、更正、续办都按这个判。里面讲怎么交单、填哪一栏的是说给读单员的；"
        "跟上面手册说的不一样，照手册。\n" + bookkeeping_rules(*([common] if common else []), intro=False)
    )
    return "\n\n".join(parts) + await company_rules("duty-desk")


async def _run_agno_api_track(*, agno_runner_fn: Callable[..., Awaitable[str]] | None = None, **sources: Any) -> dict[str, Any]:
    """在线模型：Agno Agent ＋ 主备路由 ＋ 进程内直调值班工具。"""
    instructions = await _duty_instructions()
    build_tools = _resolve_capability("platform.agent_interface.composition", "build_duty_desk_inprocess_tools")
    resolve_routes = _resolve_capability("platform.agent_interface.composition", "resolve_bot_route_configs")
    primary_cfg, fallback_cfg = resolve_routes("duty-desk")
    if fallback_cfg and not model_spec(fallback_cfg.model).vision:
        fallback_cfg = None  # 以前选过看不了图的备用：不用它，免得它看着“图”瞎猜
    tools = build_tools(see_images=model_spec(primary_cfg.model).vision, **sources)

    if agno_runner_fn is not None:
        text = await agno_runner_fn(instructions=instructions, prompt=_PROMPT, tools=tools)
        return {"track": "agno_api", "output_excerpt": str(text or "")[:1000]}

    from agno.agent import Agent

    build_routed_model = _resolve_capability("platform.agent_interface.composition", "build_routed_agno_model")
    model = build_routed_model(
        agent_id="duty-desk",
        agent_label="云端值班台",
        primary_config=primary_cfg,
        fallback_config=fallback_cfg,
        track_activity=True,
    )
    agent = Agent(
        name="cloud-duty-desk",
        model=model,
        instructions=instructions,
        tools=tools,
        markdown=False,
        telemetry=False,  # 和总管一样，不把用量发给组件厂商
    )
    response = await asyncio.wait_for(
        agent.arun(_PROMPT),
        timeout=float(settings.cloud_duty_timeout_seconds),
    )
    content = str(getattr(response, "content", "") or "")
    # 厂商报错时 Agno 不抛异常，只把这轮标成失败；当成“办完没进展”会把手上这件白白记三次、换了钥匙也不再办。
    if getattr(response, "status", None) == "ERROR":
        raise ModelUnavailable(content[:300])
    return {
        "track": "agno_api",
        "model": primary_cfg.model,
        "provider": primary_cfg.provider,
        "output_excerpt": content[:1000],
    }


async def _run_acp_cli_track(*, sandbox_dir: Path, acp_slot_factory: Callable[..., Any] | None = None, **sources: Any) -> dict[str, Any]:
    """外部助手：隔离目录 ＋ 本机回环口上一次性令牌的值班工具，没有别的工具。"""
    LoopbackDutyMcpServer = _resolve_capability("platform.agent_interface.composition", "LoopbackDutyMcpServer")
    AcpCliSlot = _resolve_capability("platform.agent_interface.composition", "AcpCliSlot")
    AcpPermissionPolicy = _resolve_capability("platform.agent_interface.composition", "AcpPermissionPolicy")
    resolve_acp_profile = _resolve_capability("platform.agent_interface.composition", "resolve_acp_profile")

    raw_args = shlex.split(str(settings.cloud_duty_acp_args or "").strip())
    profile = resolve_acp_profile(
        str(settings.cloud_duty_acp_command or "codex-acp").strip(),
        args=tuple(raw_args),
        timeout_seconds=float(settings.cloud_duty_acp_timeout_seconds),
        enabled=True,
    )
    instructions = await _duty_instructions()
    async with LoopbackDutyMcpServer(**sources) as loopback_mcp:
        from acp.schema import HttpHeader, HttpMcpServer

        server = "bizhub-duty-internal"
        policy = AcpPermissionPolicy(allow_readonly=False, allowed_tool_prefixes=(),
                                     allowed_exact_tools=loopback_mcp.tool_names, allowed_mcp_servers=frozenset({server}))
        slot = acp_slot_factory(profile=profile, permission_policy=policy) if acp_slot_factory else AcpCliSlot(
            profile, permission_policy=policy
        )
        started = time.monotonic()
        run_res = None
        try:
            async with working("duty-desk", "正在办一件待办", ()):
                run_res = await slot.run_prompt(
                    f"{instructions}\n\n{_PROMPT}以上已附完整手册，不要再读文件或运行命令。工具由 {server} 提供，参数以当前工具声明为准。",
                    cwd=sandbox_dir,
                    mcp_servers=[HttpMcpServer(name=server, url=loopback_mcp.url, headers=[
                        HttpHeader(name="Authorization", value=f"Bearer {loopback_mcp.token}")])],
                )
        finally:
            # 直接问模型那条路每次请求自己记用量；外部工具在自己进程里问，由这里照它报的数记一轮，没办成也记。
            await asyncio.to_thread(
                record_usage, "duty-desk", getattr(run_res, "model", "") or Path(profile.command).name, run=True,
                ok=getattr(run_res, "stop_reason", "") == "end_turn", fallback=False,
                requests=getattr(run_res, "requests", 1), input_tokens=getattr(run_res, "input_tokens", 0),
                output_tokens=getattr(run_res, "output_tokens", 0),
                elapsed_ms=int((time.monotonic() - started) * 1000), ref=getattr(run_res, "session_id", ""),
            )
        output_text = str(getattr(run_res, "output_text", "") or "")
        stop_reason = str(getattr(run_res, "stop_reason", "end_turn") or "end_turn")
        if is_auth_expired_error(output_text) and stop_reason != "end_turn":
            raise RuntimeError(f"acp_cli_auth_expired: {output_text[:300]}")
        if stop_reason != "end_turn":
            raise RuntimeError(f"ACP duty turn ended early: {stop_reason}")
        return {
            "track": "acp_cli",
            "command": profile.command,
            "stop_reason": stop_reason,
            "output_excerpt": output_text[:1000],
        }


def _key_mark() -> list[Any]:
    """网页上填的几把钥匙是哪天存的：换过就不等退避，马上再试。"""
    return [row["saved_at"] for key in ("kimi", "deepseek", "other") if (row := settings.ledger_key(key))]


def _board_fault(exc: Exception) -> tuple[str, str]:
    """任务板读不了、领不了：是账号少权限，还是账本这会儿不通。老客户升级前只有“任务服务”一个角色，领件那句留言写不进去。"""
    if isinstance(exc, PermissionError) or getattr(exc, "status_code", None) in (401, 403):
        return f"值班台的账号少了记账权限，再跑一次升级就补上：{str(exc)[:300]}", "task_permission"
    return f"任务板读不到：{str(exc)[:400]}", "probe_failed"


async def run_cloud_duty_cycle_once(
    *,
    force_enabled: bool = False,
    track_override: str | None = None,
    workspace_dir: str | Path | None = None,
    status_path: str | Path | None = None,
    session_factory: Any | None = None,
    duty_board_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    erp_read_fn: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    readonly_sql_fn: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    fact_query_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    agno_runner_fn: Callable[..., Awaitable[str]] | None = None,
    acp_slot_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """看一眼任务板，有活就办一件。关着时什么都不做。

    办没办出结果只认账本里的留言，这里不另数；没收尾就结束的，当场替它放下，不占着半小时。"""
    track = str(track_override or settings.duty_desk_track or "agno_api").strip().lower()
    if not (force_enabled or is_cloud_duty_desk_enabled()):
        return {"status": "disabled", "enabled": False, "track": track, "model_invoked": False}
    if track not in {"agno_api", "acp_cli"}:
        raise ValueError(f"unsupported duty_desk_track: {track!r}")

    from backend.database import async_session
    from .agent_model_routing import channel_configured, channel_of, effective_route, model_ready
    from .group_agent_runtime_service import read_duty_control, record_duty_desk_consumer_heartbeat

    sf = session_factory or async_session
    board = duty_board_fn or _resolve_capability("platform.message_operations.composition", "call_duty_board")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state = read_cloud_duty_status(status_path)
    state.update(enabled=True, track=track, model_invoked=False)
    resting = time.monotonic() < _EXTERNAL["retry_at"]  # 外部助手刚坏过，还没到再试它的时候
    state["auth_expired"] = bool(state.get("auth_expired")) and resting

    async def save(status: str, reason: str = "", category: str = "") -> dict[str, Any]:
        failed = status == "error"
        state.update(status=status, last_probe_at=now, last_error=reason or None, failure_category=category or None,
                     consecutive_failures=int(state.get("consecutive_failures") or 0) + 1 if failed else 0,
                     **{"last_failed_at" if failed else "last_success_at": now})
        _write_cloud_duty_status(state, status_path=status_path)
        said = (failed, category, reason)
        if said == _BEAT["said"] and time.monotonic() - _BEAT["at"] < 120:
            return dict(state)  # 情况没变，2 分钟内不重记：账本里那条一改，开着的手机页就跟着重读待办
        try:
            async with sf() as db:
                await record_duty_desk_consumer_heartbeat(db, succeeded=not failed, failure_category=category or None, error=reason)
            _BEAT.update(at=time.monotonic(), said=said)
        except Exception:  # noqa: BLE001  心跳记不上不挡办事，账本不通下一轮自己会报
            logger.warning("duty desk heartbeat skipped", exc_info=True)
        return dict(state)

    with acting_agent("duty_desk"):  # 改账、查范围都用值班台自己的账号
        ready = model_ready("duty-desk")
        if track == "agno_api" and not ready:
            primary = effective_route("duty-desk")["primary_model"]
            if primary and channel_configured(channel_of(primary)):
                return await save("error", "选的模型看不了图，值班台核不了原件，请换一个能看图的", "no_vision")
            return await save("error", "等填大模型钥匙", "no_model_key")
        try:
            # 每次领新件前核暂停开关：暂停只停领新件，不删任务、不杀进程；读不到开关按读不到任务板报。
            control = await read_duty_control()
            if control["state"] == "paused":
                return await save("paused", f"已暂停领新件（{control.get('signer') or '签发人未记'}）")
            async with sf() as db:
                preview = await board(db, action="next", preview=True)
                if preview["status"] == "empty" and preview.get("cleanup_pending"):
                    await board(db, action="next", sweep=True)  # 只收尾、不领件，用不着起模型
            if preview["status"] not in ("empty", "preview"):
                raise RuntimeError("；".join(preview.get("source_errors") or ()) or f"duty board {preview['status']}")
        except Exception as exc:  # noqa: BLE001
            logger.warning("duty desk probe failed", exc_info=True)
            return await save("error", *_board_fault(exc))
        if preview["status"] == "empty":
            return await save("idle")

        state.update(status="running", model_invoked=True, last_probe_at=now, last_run_at=now, last_success_at=now, assignment=None)
        _write_cloud_duty_status(state, status_path=status_path)
        claim: dict[str, Any] = {}
        ended = touched = False
        refused: list[Exception] = []

        async def bound(db: Any, *, action: str, **args: Any) -> dict[str, Any]:
            """一轮只领一件；收了尾这轮就不再写，免得它接着去动别的。"""
            nonlocal ended, touched
            touched = True
            if ended:
                raise ValueError("这一轮已经收尾了，直接结束，不用再调")
            if action == "next":
                if not claim:
                    try:
                        taken = await board(db, action="next")
                    except Exception as exc:
                        refused.append(exc)  # 领不了是账本不让，不是这轮没事做：照实报，隔久一点再试，别每轮白问模型
                        raise
                    if taken["status"] != "claimed":
                        ended = True
                        return taken
                    claim.update(taken)
                    state["assignment"] = [taken["task_id"]]
                    _write_cloud_duty_status(state, status_path=status_path)
                return dict(claim)
            if not claim or (args.get("task_id"), args.get("claim_token")) != (claim["task_id"], claim["claim_token"]):
                raise ValueError("只能办本轮领到的这一件，task_id 和 claim_token 照领到的填")
            result = await board(db, action=action, **args)
            ended = result.get("status") in {"released", "waiting_owner", "finished", "requeued"}
            return result

        sources = {"session_factory": sf, "duty_board_fn": bound, "erp_read_fn": erp_read_fn,
                   "readonly_sql_fn": readonly_sql_fn, "fact_query_fn": fact_query_fn}
        external = track == "acp_cli" and not (resting and ready)
        fault: BaseException | None = None
        reason = category = ""
        for name in [*(["acp_cli"] if external else []), *(["agno_api"] if ready else [])]:
            claim.clear()
            ended = touched = False
            fault, slow = None, False
            try:
                if name == "acp_cli":
                    detail = await _run_acp_cli_track(sandbox_dir=prepare_cloud_duty_sandbox(workspace_dir),
                                                      acp_slot_factory=acp_slot_factory, **sources)
                    if not touched:  # 有的外部助手会不声不响地不接工具：有活却一次任务板都没碰，当它没接上
                        raise ModelUnavailable("外部助手没接上值班工具")
                else:
                    detail = await _run_agno_api_track(agno_runner_fn=agno_runner_fn, **sources)
                    if not touched:  # 应声了却没来领，也算办过一次，不然会一直白问
                        async with sf() as db:
                            await bound(db, action="next")
                state["last_outcome"] = detail
            except Exception as exc:  # noqa: BLE001
                slow = isinstance(exc, TimeoutError) or isinstance(exc.__cause__, TimeoutError)  # 太慢没办完，算办过一次，不算断线
                fault = None if slow else exc
                logger.warning("duty desk run on %s failed", name, exc_info=True)
            finally:
                if claim and not ended:
                    try:
                        async with sf() as db:
                            await board(db, action="note", release=True, down=fault is not None,
                                        task_id=claim["task_id"], claim_token=claim["claim_token"])
                    except Exception:  # noqa: BLE001  刚被老板收回或关掉的，本来就不用放
                        logger.info("duty desk release skipped", exc_info=True)
            if fault is None:
                if name == "acp_cli":
                    _EXTERNAL["retry_at"], state["auth_expired"] = 0.0, False
                break
            expired = is_auth_expired_error(fault)
            reason = str(fault)[:400]
            category = (("cli_auth_expired" if name == "acp_cli" else "api_auth_expired") if expired
                        else "model_unavailable" if isinstance(fault, ModelUnavailable) and name == "agno_api" else f"{name}_failed")
            if name == "acp_cli":
                _EXTERNAL["retry_at"], state["auth_expired"] = time.monotonic() + _EXTERNAL_RETRY_SECONDS, expired
        if refused and not claim:
            return await save("error", *_board_fault(refused[-1]))
        if fault is not None:
            return await save("error", reason, category)
        if category:
            return await save("ok", f"外部助手没办成，这一轮换在线模型办的：{reason}", category)
        return await save("ok", "" if ended else "这一轮没办出结果，先放下了")


async def cloud_duty_desk_worker_loop() -> None:
    """常驻循环：办完一件或看过一眼就歇一会儿（默认 15 秒）再看；出了故障隔久一点再试，最长 8 分钟，不停死。

    为什么：以前连错三次就停在那，毛病修好、升过级也起不来，网页上又没有地方重置（#4795）。领不到件就轮不到问大模型，一直试不花钱。"""
    from .source_lifecycle import _DRAIN

    while True:
        interval = max(15, int(settings.cloud_duty_interval_seconds or 15))
        if not is_cloud_duty_desk_enabled():
            await asyncio.sleep(interval)
            continue
        # 同进程共用读单的停机计数。发布时不接新一轮，等正在办理的这轮回读完。
        if _DRAIN["requested"]:
            raise asyncio.CancelledError("source_drain_requested")
        _DRAIN["active"] += 1
        failures, mark = 0, _key_mark()
        try:
            failures = int((await run_cloud_duty_cycle_once()).get("consecutive_failures") or 0)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            failures = 3
            logger.exception("cloud_duty_desk cycle failed unexpectedly")
        finally:
            _DRAIN["active"] -= 1
        again = time.monotonic() + (max(interval, 60 * 2 ** min(failures, 3)) if failures else interval)
        while time.monotonic() < again and not _DRAIN["requested"] and _key_mark() == mark:
            await asyncio.sleep(min(15, interval))


__all__ = [
    "cloud_duty_desk_worker_loop",
    "cloud_duty_status_file",
    "is_auth_expired_error",
    "is_cloud_duty_desk_enabled",
    "prepare_cloud_duty_sandbox",
    "read_cloud_duty_status",
    "run_cloud_duty_cycle_once",
]
