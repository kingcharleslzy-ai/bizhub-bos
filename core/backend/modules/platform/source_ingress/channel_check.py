"""填好编号和密钥当场问平台：认不认、还差哪一步。只用各家官方接口里不用另开权限就能问的那几个。

和会话存档的 ``wecom_archive_receiver.check_archive`` 同一个回法：(编号和密钥认不认, 还差哪一步)；网络不通抛 ``RuntimeError``。
企业微信机器人没有能单独问的接口，只能连上才知道，由收件工人去连。
"""

from __future__ import annotations

from typing import Any

import httpx

_FEISHU = "https://open.feishu.cn/open-apis"
# 收单要的几样权限：官方名字，和飞书后台“权限管理”里写的叫法。认其中任意一个就够（范围更大的那个也算开了）。
_FEISHU_SCOPES = {
    "获取群组中所有消息": {"im:message.group_msg"},
    "读取用户发给机器人的单聊消息": {"im:message.p2p_msg:readonly", "im:message.p2p_msg"},
    "获取单聊、群组消息": {"im:message:readonly", "im:message", "im:message.history:readonly"},
}


async def check(channel: str, app_id: str, secret: str) -> tuple[bool, str]:
    asker = {"feishu": _feishu, "dingtalk": _dingtalk}.get(channel)
    if asker is None:
        return True, ""
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            return await asker(client, app_id, secret)
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError(f"连不上{'飞书' if channel == 'feishu' else '钉钉'}，先看服务器的外网") from exc


async def _feishu(client: httpx.AsyncClient, app_id: str, secret: str) -> tuple[bool, str]:
    answer = (await client.post(f"{_FEISHU}/auth/v3/tenant_access_token/internal",
                                json={"app_id": app_id, "app_secret": secret})).json()
    if answer.get("code") != 0:
        return False, "飞书不认这个编号和密钥，两样要从同一个应用的“凭证与基础信息”页复制"
    headers = {"Authorization": f"Bearer {answer['tenant_access_token']}"}
    bot: dict[str, Any] = (await client.get(f"{_FEISHU}/bot/v3/info", headers=headers)).json()
    if bot.get("code") != 0:
        return True, "应用里还没加“机器人”，或者加了还没发布。到“添加应用能力”加上机器人，再到“版本管理与发布”发布"
    if (status := (bot.get("bot") or {}).get("activate_status")) not in (None, 2):
        return True, ("公司里把这个应用停用了，请飞书管理员在“管理后台 → 应用管理”里打开" if status == 1
                      else "应用还没发布，或者还在等管理员同意。到“版本管理与发布”看一眼")
    scopes = (await client.get(f"{_FEISHU}/application/v6/scopes", headers=headers)).json()
    if scopes.get("code") == 0:
        granted = {row.get("scope_name") for row in (scopes.get("data") or {}).get("scopes") or [] if row.get("grant_status") == 1}
        if lacking := [label for label, names in _FEISHU_SCOPES.items() if not names & granted]:
            return True, f"少开了权限：{'、'.join(lacking)}。到“权限管理”补上，再发布一个新版本才算数"
    return True, ""


async def _dingtalk(client: httpx.AsyncClient, app_id: str, secret: str) -> tuple[bool, str]:
    response = await client.post("https://api.dingtalk.com/v1.0/oauth2/accessToken", json={"appKey": app_id, "appSecret": secret})
    if response.status_code >= 500:
        raise httpx.HTTPError("钉钉接口报错")
    if response.status_code != 200 or not response.json().get("accessToken"):
        return False, "钉钉不认这个编号和密钥，两样要从同一个应用的“凭证与基础信息”页复制"
    return True, ""
