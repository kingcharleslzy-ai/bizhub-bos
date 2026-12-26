from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date
from json import JSONDecodeError

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from backend.config import settings
from backend.routers.auth import permits_target, require_auth
from .erpnext_client import LedgerError, LedgerUnavailable, refusal_text
from backend.schemas.supervisor import (
    SupervisorAlertsOut,
    SupervisorTodayBriefOut,
    SupervisorWechatBootstrapOut,
    SupervisorWechatEventsOut,
)
from . import agent_team_service, web_keys
from .supervisor_service import (
    get_supervisor_alerts_payload,
)
from .supervisor_wechat_event_service import (
    count_wechat_events,
    get_wechat_bootstrap_payload,
    list_wechat_events,
)

router = APIRouter(prefix="/api/supervisor", tags=["supervisor"])


@router.get("/today-brief", response_model=SupervisorTodayBriefOut)
async def get_supervisor_today_brief(day: date | None = Query(default=None, alias="date")):
    from .morning_brief import today_brief

    return await today_brief(day)


@router.get("/alerts", response_model=SupervisorAlertsOut)
async def get_supervisor_alerts():
    payload = await get_supervisor_alerts_payload()
    return SupervisorAlertsOut(**payload)


# 智能助手页：读口对已登录的管理账号开放；改主备模型、手动测速只认所有者账号（只读账号在路由依赖里已被挡）。
class AgentRouteVersion(BaseModel):
    expected_digest: str = Field(pattern="^[a-f0-9]{64}$")


class AgentRouteIn(AgentRouteVersion):
    primary_model: str = Field(min_length=1, max_length=80)
    fallback_model: str | None = Field(default=None, max_length=80)
    # 思考等级：按所选模型实际支持档位（none/low/medium/high/xhigh/max）；不带这一项就保留原来定的。
    reasoning_effort: str | None = Field(default=None, max_length=12)


def _require_owner(claims: dict[str, object]) -> str:
    if claims.get("role") != "admin" or claims.get("read_only") is True:
        raise HTTPException(status_code=403, detail="只有所有者账号能改模型调度")
    return str(claims.get("account_name") or claims.get("erpnext_user") or "所有者")


@router.get("/agent-team")
async def get_agent_team():
    return await agent_team_service.agent_team_overview()


@router.get("/agent-team/board")
async def get_agent_team_board(claims: dict[str, object] = Depends(require_auth)):
    """总管任务板（读单员、值班台各一行），团队页和总管问答同一口径；只给有处理待办权限的人。"""
    return await agent_team_service.team_job_board(None, claims)


@router.get("/agent-team/activity")
async def get_agent_team_activity():
    return agent_team_service.agent_activity()


@router.get("/agent-team/channels")
async def get_agent_team_channels():
    return await agent_team_service.channel_status()


@router.post("/agent-team/channels/probe")
async def probe_agent_team_channels(claims: dict[str, object] = Depends(require_auth)):
    _require_owner(claims)
    return await agent_team_service.channel_status(force=True)


@router.get("/agent-team/agents/{agent_id}")
async def get_agent_team_agent(agent_id: str):
    try:
        return await agent_team_service.agent_profile(agent_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="没有这位助手") from exc


@router.post("/agent-team/agents/{agent_id}/route")
async def post_agent_team_route(agent_id: str, data: AgentRouteIn, claims: dict[str, object] = Depends(require_auth)):
    actor = _require_owner(claims)
    if not await permits_target(claims, "Company", settings.erpnext_company, "write"):
        raise HTTPException(status_code=403, detail="无权配置本公司的助手")
    try:
        effort = {"reasoning_effort": data.reasoning_effort} if "reasoning_effort" in data.model_fields_set else {}
        return await agent_team_service.save_agent_route(
            agent_id, expected_digest=data.expected_digest, primary_model=data.primary_model, fallback_model=data.fallback_model, actor=actor, **effort)
    except agent_team_service.routing.AgentRouteError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/agent-team/agents/{agent_id}/route/reset")
async def reset_agent_team_route(agent_id: str, data: AgentRouteVersion, claims: dict[str, object] = Depends(require_auth)):
    _require_owner(claims)
    if not await permits_target(claims, "Company", settings.erpnext_company, "write"):
        raise HTTPException(status_code=403, detail="无权配置本公司的助手")
    try:
        return await agent_team_service.reset_agent_route(agent_id, expected_digest=data.expected_digest)
    except agent_team_service.routing.AgentRouteError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# 设置页填钥匙（所有者 12-24 定：加密存在账本里，见 saved_keys）。请求体自己读、不用数据模型：
# 模型校验失败的回包会把提交的内容原样带回来。
async def _require_key_owner(claims: dict[str, object]) -> str:
    actor = _require_owner(claims)
    if not await permits_target(claims, "Company", settings.erpnext_company, "write"):
        raise HTTPException(status_code=403, detail="只有管理员能填钥匙")
    return actor


@asynccontextmanager
async def _key_ledger(claims: dict[str, object]):
    """填钥匙、停用都用管理员本人登录的会话写账本：账本不许他改就存不进，改动记在他名下。"""
    from backend.modules.platform.source_ingress.public import channel_scan
    from backend.routers.auth import verified_session_client

    try:
        erp = await verified_session_client(claims)
        try:
            yield erp
        finally:
            await erp.close()
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except channel_scan.Stopped as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="没看懂提交的内容，请重填" if isinstance(exc, JSONDecodeError) else str(exc)) from None
    except LedgerError as exc:
        denied = exc.status_code in (401, 403)
        raise HTTPException(status_code=403 if denied else 409, detail="你的账号在账本里不能改钥匙，请让系统管理员来填" if denied
                            else f"账本没收下：{refusal_text(exc)}") from None
    except LedgerUnavailable:
        raise HTTPException(status_code=503, detail="账本暂时连不上，存没存上还不知道。请过一会儿打开这一页看状态") from None


@router.get("/keys")
async def get_web_keys(claims: dict[str, object] = Depends(require_auth)):
    await _require_key_owner(claims)
    return {"keys": web_keys.list_keys()}


@router.post("/keys/{key}")
async def post_web_key(key: str, request: Request, claims: dict[str, object] = Depends(require_auth)):
    actor = await _require_key_owner(claims)
    async with _key_ledger(claims) as erp:
        return {"message": await web_keys.save_key(key, await request.json(), erp=erp, actor=actor)}


@router.post("/keys/{key}/remove")
async def remove_web_key(key: str, claims: dict[str, object] = Depends(require_auth)):
    await _require_key_owner(claims)
    async with _key_ledger(claims) as erp:
        return {"message": await web_keys.remove_key(key, erp=erp)}


@router.post("/keys/{key}/test")
async def test_web_key(key: str, name: str = Query(default="", max_length=140), claims: dict[str, object] = Depends(require_auth)):
    """连接器页“试一下”：拿存着的钥匙重新问一遍平台。``name`` 只有邮箱用，是哪一个邮箱。"""
    await _require_key_owner(claims)
    async with _key_ledger(claims) as erp:
        return {"message": await web_keys.test_key(key, name, erp=erp)}


@router.post("/keys/{key}/scan")
async def start_web_key_scan(key: str, claims: dict[str, object] = Depends(require_auth)):
    """扫码建机器人：向平台要一张码。"""
    await _require_key_owner(claims)
    async with _key_ledger(claims):
        return {"url": await web_keys.start_scan(key)}


@router.post("/keys/{key}/scan/done")
async def finish_web_key_scan(key: str, claims: dict[str, object] = Depends(require_auth)):
    """页面每隔几秒问一次扫完没有；扫完了当场验过存进账本，回包里不带钥匙。"""
    actor = await _require_key_owner(claims)
    async with _key_ledger(claims) as erp:
        return {"message": await web_keys.finish_scan(key, erp=erp, actor=actor)}


class KeyModelIn(BaseModel):
    model: str = Field(min_length=1, max_length=80)


@router.post("/keys/{key}/model")
async def post_web_key_model(key: str, data: KeyModelIn, claims: dict[str, object] = Depends(require_auth)):
    await _require_key_owner(claims)
    async with _key_ledger(claims) as erp:
        return {"message": await web_keys.choose_model(key, data.model, erp=erp)}


@router.post("/keys/wecom_archive/prepare")
async def prepare_wecom_archive(claims: dict[str, object] = Depends(require_auth)):
    """接会话存档第一步：回服务器地址和公钥，由管理员登记到企业微信后台。私钥存在账本里，不给人看。"""
    await _require_key_owner(claims)
    async with _key_ledger(claims) as erp:
        return await web_keys.prepare_archive(erp=erp)


class IntakeGroupIn(BaseModel):
    channel: str = Field(min_length=1, max_length=40)
    group: str = Field(min_length=1, max_length=200)
    enabled: bool
    name: str = Field(default="", max_length=140)


@router.post("/intake-groups")
async def post_intake_group(data: IntakeGroupIn, claims: dict[str, object] = Depends(require_auth)):
    """勾上或去掉一个群的收件，下一条消息就按新的办。"""
    from backend.modules.platform.source_ingress.public import intake_groups

    actor = await _require_key_owner(claims)
    try:
        intake_groups.set_group(data.channel, data.group, enabled=data.enabled, name=data.name, actor=actor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True}


class ReaderWriteModesIn(BaseModel):
    modes: dict[str, bool] = Field(min_length=1, max_length=60)  # 哪种单 → 直接记（真）还是先给人点（假）


@router.get("/reader-write-modes")
async def get_reader_write_modes(claims: dict[str, object] = Depends(require_auth)):
    from backend.modules.platform.agent_runtime.public import reader_write_modes

    await _require_key_owner(claims)
    return await reader_write_modes()


@router.post("/reader-write-modes")
async def post_reader_write_modes(data: ReaderWriteModesIn, claims: dict[str, object] = Depends(require_auth)):
    """这种单读完直接记，还是先给人点一下；下一批读单就按新的办，已经停下来的照旧等人点。"""
    from backend.modules.platform.agent_runtime.public import set_reader_write_modes

    actor = await _require_key_owner(claims)
    try:
        await set_reader_write_modes(data.modes, actor=actor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True}


class TrialRunIn(BaseModel):
    message_ids: list[int] = Field(min_length=1, max_length=10)  # 点名最多 5 件，点头时连同群带上的 5 件一起送回
    instructions: str = Field(default="", max_length=2000)
    confirm_token: str = Field(default="", max_length=64)
    sample: int = Field(default=3, ge=0, le=5)


# 真重读一件就要几分钟，几件挨着读，网关 5 分钟就断：放在后台跑，没跑完先回“正在算”，网页原样再问就接着等同一趟。
# 网页就一个进程，正在跑、还没取走的放内存里（和扫码建机器人同一个做法）。
_trials: dict[str, asyncio.Task] = {}


@router.post("/company-settings/trial-run")
async def trial_run_company_settings(data: TrialRunIn, claims: dict[str, object] = Depends(require_auth)):
    """同类已办旧单只读试跑：不给候选说明就按存下的读数核，给了就先报额度、点头才真重读；什么都不写。"""
    from backend.kernel.runtime.public import SnapshotPreparing
    from backend.modules.platform.agent_runtime.public import trial_reread
    from backend.modules.platform.source_ingress.public import intake_as_person

    actor = _require_owner(claims)

    from backend.routers.auth import verified_session_client

    async def can_read(message) -> bool:
        return bool(message.name) and await permits_target(claims, "Communication", message.name, "read")

    async def open_erp():
        # 本人登录会话（接口钥匙不行）；读单试跑的取数全走这条，权限按本人。
        return await verified_session_client(claims)

    if claims.get("credential_kind") != "session":
        raise HTTPException(status_code=403, detail="请本人登录后试跑")

    async def run():
        with intake_as_person():  # 网页自己那把收件钥匙看不到群里来的消息
            return await trial_reread(message_ids=data.message_ids, actor=actor, can_read=can_read, open_erp=open_erp,
                                      instructions=data.instructions, confirm_token=data.confirm_token, sample=data.sample)

    key = f"{actor} {data.model_dump_json()}"
    if not (task := _trials.get(key)):
        task = _trials[key] = asyncio.create_task(run())
        # 十分钟没人来取就丢：隔久了主档早改过，不能拿旧结果当这次的。
        task.add_done_callback(lambda done: done.get_loop().call_later(600, lambda: _trials.get(key) is done and _trials.pop(key)))
    if not (await asyncio.wait({task}, timeout=25))[0]:
        raise SnapshotPreparing("试跑")
    _trials.pop(key, None)
    try:
        return task.result()
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/wechat", response_model=SupervisorWechatBootstrapOut)
async def get_supervisor_wechat():
    payload = await get_wechat_bootstrap_payload()
    return SupervisorWechatBootstrapOut(**payload)


@router.get("/wechat/events", response_model=SupervisorWechatEventsOut)
async def get_supervisor_wechat_events(
    before_id: str | None = Query(default=None, max_length=140),
    limit: int = Query(default=50, ge=1, le=100),
    event_type: str | None = Query(default=None),
    recipient_name: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    date: str | None = Query(default=None),
):
    events, next_before_id = await list_wechat_events(
        before_id=before_id,
        limit=limit,
        event_type=event_type,
        recipient_name=recipient_name,
        severity=severity,
        date_text=date,
    )
    total = await count_wechat_events(
        event_type=event_type, recipient_name=recipient_name, severity=severity, date_text=date
    )
    return SupervisorWechatEventsOut(events=events, next_before_id=next_before_id, total=total)
