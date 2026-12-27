"""扫码建机器人：向平台要一张码，管理员用手机扫完确认，平台直接把编号和密钥给回来，不用人抄。

接口都是官方工具自己在用的：飞书用官方 Python 包的 ``register_app``，钉钉照官方 dingtalk-openclaw-connector，企业微信照官方 wecom-cli。
“来源”报我们自己的名字，不冒充别家。钉钉对没登记过的来源走它的默认页，公司可能要先在开发者后台放开“其他渠道”。
扫到一半的只放在内存里（网页就一个进程）；编号和密钥由调用方照手工填的一样验过再存，这里不存、不记日志。
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

_SOURCE = "BizHub"
_VALID_SECONDS = {"wecom": 300, "feishu": 1800, "dingtalk": 1800}  # 企业微信官方工具等五分钟；另两家的码能用一小时以上，半小时没扫就换
_DINGTALK = "https://oapi.dingtalk.com/app/registration"
_WECOM = "https://work.weixin.qq.com/ai/qc"

# 企业微信问“扫完没有”的凭证写在网址里，拿着它就能取到密钥，别让请求日志记下来。
logging.getLogger("httpx").addFilter(lambda record: _WECOM not in record.getMessage())

Show = Callable[[str], None]


class Stopped(RuntimeError):
    """这张码用不成了，原因给人看。``status`` 给页面分辨：410 过期（页面自己换一张）、422 这家公司不让扫码建
    （页面退回“自己建”）、400 别的。"""

    def __init__(self, text: str, status: int = 400) -> None:
        super().__init__(text)
        self.status = status


_running: dict[str, asyncio.Task[list[str]]] = {}


async def start(channel: str) -> str:
    """要一张新码，回码里的网址；同一家上一张没扫的作废。"""
    forget(channel)
    address: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(asyncio.wait_for(_FLOWS[channel](lambda url: address.done() or address.set_result(url)), _VALID_SECONDS[channel]))
    _running[channel] = task
    await asyncio.wait({address, task}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
    if not address.done():
        result(channel)  # 平台说了原因的，照说
        forget(channel)
        raise Stopped("平台没给码。先看服务器能不能上网，再取一次；还不行就用“自己建”")
    return address.result()


def result(channel: str) -> list[str] | None:
    """扫完了回 [编号, 密钥]，还没扫完回 None。"""
    task = _running.get(channel)
    if task is None:
        raise Stopped("这张码作废了，请再取一张", 410)
    if not task.done():
        return None
    try:
        return task.result()
    except (asyncio.CancelledError, TimeoutError):
        raise Stopped("这张码过期了，请再取一张", 410) from None
    except Stopped:
        raise
    except Exception as exc:  # 飞书官方包用自己的一套错误；别的多是网断了
        code = str(getattr(exc, "code", ""))
        raise {"access_denied": Stopped("手机上点了拒绝，没有建。要建就再取一张码"), "expired_token": Stopped("这张码过期了，请再取一张", 410)}.get(
            code, Stopped("没等到平台回话，请再取一张码；还不行就用“自己建”")) from None


def forget(channel: str) -> None:
    if task := _running.pop(channel, None):
        task.cancel()


async def _feishu(show: Show) -> list[str]:
    lark = await asyncio.to_thread(importlib.import_module, "lark_oapi")  # 这个包大，第一次要好几秒，别卡住别人
    got = await lark.aregister_app(
        on_qr_code=lambda info: show(info["url"]), source=_SOURCE, create_only=True,
        app_preset={"name": "收单助手", "desc": "群里发的单子自动读"},
        addons={"scopes": {"tenant": ["im:message.group_msg", "im:message.p2p_msg:readonly", "im:message:readonly", "im:chat:readonly"]},
                "events": {"items": {"tenant": ["im.message.receive_v1", "im.message.recalled_v1"]}}})
    return [got["client_id"], got["client_secret"]]


async def _dingtalk(show: Show) -> list[str]:
    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
        async def ask(step: str, body: dict[str, str]) -> dict[str, Any]:
            answer = (await client.post(f"{_DINGTALK}/{step}", json=body)).json()
            if answer.get("errcode"):
                raise _dingtalk_refused(answer.get("errmsg"))
            return answer

        begun = await ask("begin", {"nonce": (await ask("init", {"source": _SOURCE}))["nonce"]})
        show(begun["verification_uri_complete"])
        failed = 0
        while failed < 5:  # 官方工具也这样：报一次失败先不当真，连着报才算
            await asyncio.sleep(max(int(begun.get("interval") or 0), 2))
            try:
                polled = await _patient(ask("poll", {"device_code": begun["device_code"]}))
            except Stopped as exc:
                if exc.status == 422:
                    raise
                polled = {}
            if polled.get("status") == "SUCCESS":
                return [polled["client_id"], polled["client_secret"]]
            failed = failed + 1 if polled.get("status") in {"FAIL", "EXPIRED"} else 0
        if polled["status"] == "EXPIRED":
            raise Stopped("这张码过期了，请再取一张", 410)
        raise _dingtalk_refused(polled.get("fail_reason"))


def _dingtalk_refused(reason: Any) -> Stopped:
    """钉钉只认登记过的来源；没登记的，它会说“当前组织无法使用此接入方”。"""
    if "接入方" in str(reason):
        return Stopped("钉钉不让这家公司用扫码建。请照“自己建”的步骤做，一样能接上", 422)
    return Stopped(f"钉钉没让建：{str(reason or '没说原因')[:100]}")


async def _wecom(show: Show) -> list[str]:
    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
        begun = (await client.get(f"{_WECOM}/generate", params={"source": _SOURCE, "plat": 0})).json()["data"]
        show(begun["auth_url"])
        while True:
            await asyncio.sleep(3)
            polled = (await _patient(_json(client.get(f"{_WECOM}/query_result", params={"scode": begun["scode"]})))).get("data") or {}
            if polled.get("status") == "success":
                return [polled["bot_info"]["botid"], polled["bot_info"]["secret"]]


async def _json(request: Awaitable[httpx.Response]) -> dict[str, Any]:
    return (await request).json()


async def _patient(asked: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    """等人扫的这几分钟里，偶尔一次没连上不算数，接着等。"""
    try:
        return await asked
    except (httpx.HTTPError, ValueError):
        return {}


_FLOWS: dict[str, Callable[[Show], Awaitable[list[str]]]] = {"feishu": _feishu, "dingtalk": _dingtalk, "wecom": _wecom}
