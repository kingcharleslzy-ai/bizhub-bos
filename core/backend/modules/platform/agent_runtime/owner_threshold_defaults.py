"""每种单“读完直接记，还是先给人点一下”的开关，存在业务阈值表里（1 先点、0 直接记）。“定制 → 规则”最上面那块拨的就是它。

为什么默认直接记：所有者 12-24 定，认得清的单直接记，缺东西、认不准、像重复的停下来问；老板能一次全拨成先给他看，也能按哪种单分开拨。
以后新加的种类也照这个默认，不逐种写。企业自己的读单岗同样能拨（所有者 12-24 点头的定制样图，议题 #4834），没拨过就和以前一样。
"""

from __future__ import annotations

from typing import Any, Mapping

from backend.config import settings

PREFIX = "confirm_first:"
# 读单账号在账本里没有记账角色（老公司没补上、有人去掉了）时给人看的话：停下来的卡和设置页用同一句。
NO_WRITE_RIGHT = ("自动读单的账号没有记账权限。要让它自己记，请管理员到账本的“用户”里打开“自动读单”（邮箱是 bizhub-reader 开头）那个账号，"
                  "把会计、销售、采购、库存用户和 BizHub Ledger Writer 这几个角色勾上。")


def _switchable():
    """能拨的种类：要写账、停下来有东西可点的。只归档不记账的（业务备忘、办公日报）不列。"""
    from .agent_host import installed_agent_host

    return [spec for spec in installed_agent_host().record_specs
            if spec.effect == "write" and "confirm_before_write" in spec.review_risks]


def _name(spec: Any) -> str:
    return spec.prompt_description_zh.partition("；")[0].rstrip("。")


def OWNER_THRESHOLD_DEFAULTS() -> dict[str, dict[str, Any]]:
    from backend.modules.platform.agent_attention.public import attention_rules

    source = "platform/agent_runtime/owner_threshold_defaults.py"
    # 30 天：所有者 12-31 定“先放着”的默认 30 天再看一次；值班台等外面补来的也最多等这么久。
    return {"watch_days": {"value": 30, "unit": "天", "source": source, "note": "关注最多放几天，到期没等来就重新核"},
            **{f"watch_days:{rule_id}": {"value": rule.watch_days, "unit": "天", "source": source, "note": f"“{rule.label_zh}”最多等几天，没好就转异常"}
               for rule_id, rule in attention_rules().items() if rule.watch_days}, **{f"{PREFIX}{spec.record_type}": {
        "value": 0, "unit": "（1 先给人点一下，0 直接记）", "source": source,
        "note": f"{_name(spec)}：读完怎么记",
    } for spec in _switchable()}}


def confirms_first(record_type: str) -> bool:
    from .owner_threshold_service import get_owner_threshold

    return bool(get_owner_threshold("agent_runtime", f"{PREFIX}{record_type}", 0))


async def _reader_cannot_write() -> bool:
    """读单账号进不了写账口（老公司没补上角色、有人去掉了）：由账本判，空跑一次就知道。"""
    from backend.architecture.profile_registry import get_runtime_registry

    operations = get_runtime_registry().resolve_capability
    ledger_error = operations("platform.operations.composition", "LedgerError")
    erp = operations("platform.operations.composition", "ErpClient").for_reader_records()
    try:
        await erp.apply([], preview=True)
    except ledger_error as exc:
        if exc.status_code == 403:
            return True
    finally:
        await erp.close()
    return False


async def reader_write_modes() -> dict[str, Any]:
    """每种单现在怎么记。``blocked`` 是读单账号根本记不进账时照实说的那句（开关写着直接记，单子却全停着，#4795 第 14 条）；
    ``note`` 是存开关的那张笔记，“改过什么”照它读官方改动记录。"""
    from .owner_threshold_service import load_owner_thresholds, threshold_note_row

    specs = _switchable()
    if not specs:
        return {"modes": [], "blocked": "", "note": ""}
    await load_owner_thresholds(None)
    return {"modes": [{"record_type": spec.record_type, "label": _name(spec), "direct": not confirms_first(spec.record_type)}
                      for spec in specs],
            "blocked": NO_WRITE_RIGHT if settings.generic_runtime and await _reader_cannot_write() else "",
            "note": (await threshold_note_row() or {}).get("name", "")}


async def set_reader_write_modes(modes: Mapping[str, bool], *, actor: str) -> None:
    """一次拨几种或全部，一次存完：分开存，中间断了就一半一半。"""
    from .owner_threshold_pack import edit_thresholds

    if not modes or set(modes) - {spec.record_type for spec in _switchable()}:
        raise ValueError("没有这种单")
    # 记账权限由账本判：读单账号进不了写账口的，开了只会每张都记失败，所以当场说清、不让开。
    if any(modes.values()) and settings.generic_runtime and await _reader_cannot_write():
        raise ValueError(NO_WRITE_RIGHT)
    await edit_thresholds({f"agent_runtime/{PREFIX}{kind}": 0 if direct else 1 for kind, direct in modes.items()},
                          reason="单子认出来以后怎么记", actor=actor)
