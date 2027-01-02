"""收件、外发、插件的开关，存在一份文件里；值从这里读，改也只从这里改。

插件由各自的应用登记在 ``skills/*/connectors.json``（账本和页面读的是同一份），开关键是 ``ext:<插件>``，没记过就是开；
登记里写了 ``starts_off`` 的没记过就是关，老板在插件页点开才有。
关掉＝采集不再跑、识单不再读、页面和助手收起；数据不动，再打开照旧。
为什么不用账本自带的行业模块清单（Domain Settings）：左边菜单不认它；它收岗位是把每个人身上的岗位删掉，再打开不会还。
"""

from __future__ import annotations

from functools import lru_cache
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from backend.config import settings
from backend.kernel.runtime.business_year import business_iso
from backend.timeutils import utc_now

STATE_VERSION = 2

# 主动外发开关（早晚报、告警、异常）已迁进 ERPNext Notification（#5517）；这里只管收件与插件开关。
_RETIRED_OUTBOUND_KEYS = frozenset({"runtime_alert_enabled", "daily_brief_push_enabled", "wechat_push_enabled", "pwa_push_enabled"})
INBOUND_SWITCH_KEYS = ("wecom_intake", "feishu_intake", "dingtalk_intake", "imap_intake", "wecom_archive_intake",
                       "office_folder_sync")
SWITCH_KEYS = INBOUND_SWITCH_KEYS


def _state_path() -> Path:
    return Path(settings.ai_patrol_push_state_path).expanduser()


def _default_switch_value(key: str) -> bool:
    from backend.modules.platform.source_ingress.public import message_store

    return {
        "wecom_intake": bool(settings.wecom_intake_enabled),
        "feishu_intake": bool(settings.feishu_intake_enabled),
        "dingtalk_intake": bool(settings.dingtalk_intake_enabled),
        "imap_intake": message_store.mail_intake_configured(),
    }.get(key, True)


def fresh_push_state() -> dict[str, Any]:
    return {"version": STATE_VERSION, **{k: _default_switch_value(k) for k in SWITCH_KEYS}, "external_connectors": {}}


def _raw_state() -> dict[str, Any]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_ai_patrol_push_state() -> dict[str, Any]:
    data, state = _raw_state(), fresh_push_state()
    for k, v in data.items():
        if k not in state and k not in _RETIRED_OUTBOUND_KEYS and k not in ("updated_by", "updated_at", "version", "external_connectors"):
            state[k] = v
    for k in SWITCH_KEYS:
        if isinstance(data.get(k), bool):
            state[k] = data[k]
    if isinstance(data.get("external_connectors"), dict):
        state["external_connectors"] = {str(k): bool(v) for k, v in data["external_connectors"].items() if isinstance(v, bool)}
    for k in ("updated_by", "updated_at"):
        if data.get(k) is not None:
            state[k] = data[k]
    # 存的是世界时、不带时区；两处开关页都从这里取，统一带上 +08:00 再交出去，不然页面少 8 小时。
    state["updated_at"] = business_iso(state.get("updated_at"), naive="utc")
    return state


def plugins() -> tuple[dict[str, Any], ...]:
    """装着的插件：``block`` 是 plugin 的带一个连接器，pack 的只有页面和助手。

    ``starts_off`` 的只给通用版：定制版的网页没有它管的那几块，摆出来也点不动什么。"""
    return tuple(one for one in registered() if one["block"] in {"plugin", "pack"} and (settings.generic_runtime or not one.get("starts_off")))


@lru_cache(maxsize=1)
def registered() -> tuple[dict[str, Any], ...]:
    """各应用登记的连接、插件、办事卡，一样不漏。"""
    apps = Path(__file__).resolve().parents[4] / "erpnext_apps"
    return tuple(one for path in sorted(apps.glob("*/skills/*/connectors.json")) for one in json.loads(path.read_text(encoding="utf-8"))["connectors"])


def closed_by_plugins(part: str) -> frozenset[str]:
    """关掉的插件带来的页面（``pages``，按业务块）或助手（``agents``）。"""
    state = load_ai_patrol_push_state()
    return frozenset(name for one in plugins() if not connector_switch_enabled(f"ext:{one['key']}", state) for name in one.get(part, ()))


def connector_switch_enabled(key: str, state: dict[str, Any] | None = None) -> bool:
    current = state if state is not None else load_ai_patrol_push_state()
    if key.startswith("ext:"):
        name = key[4:].strip()
        return bool((current.get("external_connectors") or {}).get(name, not any(one["key"] == name and one.get("starts_off") for one in plugins())))
    if key not in SWITCH_KEYS:
        raise ValueError(f"unknown switch key: {key}")
    return bool(current[key])


def set_connector_switch(*, key: str, enabled: bool, actor: str) -> dict[str, Any]:
    state = load_ai_patrol_push_state()
    if key.startswith("ext:"):
        ext_key = key[4:].strip()
        if ext_key not in {one["key"] for one in plugins()}:
            raise ValueError(f"unknown external connector switch key: {key}")
        state["external_connectors"] = {**(state.get("external_connectors") or {}), ext_key: bool(enabled)}
    elif key in SWITCH_KEYS:
        state[key] = bool(enabled)
    else:
        raise ValueError(f"unknown switch key: {key}")
    state.update(version=STATE_VERSION, updated_by=str(actor or "").strip()[:80] or "management_user", updated_at=business_iso(utc_now(), naive="utc"))
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(path)
    os.chmod(path, 0o600)
    return state


if __name__ == "__main__":  # 定时采集开跑前问一句（deploy/systemd 里的 ExecCondition）
    print("on" if connector_switch_enabled(sys.argv[1]) else "off")
