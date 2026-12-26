"""老板自己加的助手：单子在账本里（官方助手单），干活的还是总管那一套（#4835）。

同一套只读工具、同一张改账确认卡、同一家模型服务，换一份“管什么”、一个型号，按“谁能找它”把关。
能不能找由账本判（``bizhub_erp.assistants``），这里只把总管换成那一位。
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
from typing import Any, Mapping

from fastapi import HTTPException

from .bot_cluster_catalog import (
    PREVIEW_CUSTOMIZE_TOOL,
    PREVIEW_EDIT_TOOL,
    PREVIEW_THRESHOLD_TOOL,
    PREVIEW_WORK_ITEM_TOOL,
    BotCatalog,
    load_bot_catalog,
)

_ONLY_READS = "你只查账、回答。要记账、改账、办待办，请对方去找总管，或到对应页面上改。"


async def find(claims: Mapping[str, Any], name: str) -> dict[str, Any]:
    """这个人要找的那位；停了、删了、没勾他岗位的都算找不到（账本照单子上的岗位判）。"""
    from backend.routers.auth import verified_session_client

    try:
        erp = await verified_session_client(claims, read_only=True)
        try:
            rows = await erp.read_method_get("bizhub_erp.assistants.mine")
        finally:
            await erp.close()
    except PermissionError as exc:
        raise HTTPException(403, "请用本人账号登录后再找这位助手") from exc
    row = next((row for row in rows or [] if row["name"] == name and row["enabled"]), None)
    if row is None:
        raise HTTPException(403, f"「{name}」停用了，或者老板没勾你的岗位")
    model_choice(row)
    return row


def catalog_for(assistant: Mapping[str, Any]) -> BotCatalog:
    """总管那份说明书不动，换名字，末尾接上老板写的“管什么”；老板选了只查账就不给出卡的工具。"""
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    leader = load_bot_catalog().leader()
    name = assistant["name"]
    tools = leader.tool_surface if assistant["can_change"] else tuple(
        tool for tool in leader.tool_surface if tool not in {PREVIEW_CUSTOMIZE_TOOL, PREVIEW_EDIT_TOOL, PREVIEW_WORK_ITEM_TOOL, PREVIEW_THRESHOLD_TOOL})
    duty = f"""

<assistant>
这次来答话的不是总管，是老板另加的助手「{name}」。老板写的“管什么”：
{assistant["instructions"]}

- 公司规矩和上面的查账边界在前，“管什么”在后。两边说的不一样，照公司规矩和查账边界办，并告诉对方是哪条规矩。
- “管什么”写得少，就只当它是看账的重点，不替老板补规矩、补数字、放宽权限。{"" if assistant["can_change"] else chr(10) + "- " + _ONLY_READS}
</assistant>"""
    # 楼里亮哪间、用量记谁头上都跟着编号走；说明书和手册仍按总管那份取（skill_name）。
    spec = replace(leader, id=routing.ASSISTANT_ID + name, name_zh=name, description_zh=f"老板另加的助手：{name}", tool_surface=tools,
                   skill_body=leader.skill_body + duty)
    return BotCatalog(bots={spec.id: spec}, default_bot_id=spec.id, source_root=leader.source_dir.parent)


def window(assistant: Mapping[str, Any]) -> str:
    """每个人和每位助手各一条对话。按建单时刻认，改名不丢；删了重建同名的，是新的一条。"""
    return "assistant-" + hashlib.sha256(assistant["creation"].encode()).hexdigest()[:16]


def model_choice(assistant: Mapping[str, Any]) -> tuple[str, str] | None:
    """它用的型号；跟全公司一样的回 None，走总管现在的主备。没接通就说人话，不悄悄换一家。"""
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    model = str(assistant["model_id"] or "").partition("/")[2]
    if not model:
        return None
    if not routing.channel_configured(routing.channel_of(model)):
        raise HTTPException(503, f"「{assistant['name']}」用的 {routing.model_spec(model).label} 还没接通。"
                                 "请老板到“定制 → 连接器”填好钥匙，或者给它换一个模型。")
    return model, str(routing.effective_route("supervisor").get("reasoning_effort") or "")
