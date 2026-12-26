"""各渠道的群：见过哪些、收不收。飞书、钉钉、企微机器人、微信群（会话存档）只在这一处判断。

为什么没勾的群也登记：平台大多不给“机器人在哪些群”的清单，老板得先看见才勾得到；没勾的只记群名、谁、几点，不留内容。
为什么默认不收：把机器人拉进群的人，不一定想让系统读整个群（#4804：每群一个开关，默认不收）。
服务器配置里点了名的照旧优先，网页上只显示、不改。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from backend.config import settings

logger = logging.getLogger(__name__)

GROUPS_FILE = "intake-groups.json"


def names(value: str) -> frozenset[str]:
    return frozenset(item.strip() for item in str(value or "").split(",") if item.strip())


def _path() -> Path:
    return Path(settings.deploy_path("data", GROUPS_FILE))


def _load() -> dict[str, dict[str, dict[str, Any]]]:
    path = _path()
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


@contextmanager
def _edit() -> Iterator[dict[str, dict[str, dict[str, Any]]]]:
    """网页和收件工人是两个进程，都会改这份文件：锁着读、改、换名。文件读不懂就报错，不当成空的盖掉已勾的群。"""
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(path.with_suffix(".lock"), timeout=5):
        groups = _load()
        yield groups
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(groups, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        temporary.replace(path)


def _on_server(channel: str) -> frozenset[str]:
    return names({"feishu": settings.feishu_intake_chats, "dingtalk": settings.dingtalk_intake_conversations,
                  "wecom": settings.wecom_intake_chats}.get(channel, ""))


def seen(channel: str, conversation: str, *, name: str = "", sender: str = "", at: datetime | None = None) -> bool:
    """登记“这个群刚有人发过”，回这个群收不收。名单一时写不进（盘满、锁忙）不丢已勾的群，照上次存下的开关办。"""
    row: dict[str, Any] = {}
    try:
        with _edit() as groups:
            row = groups.setdefault(channel, {}).setdefault(conversation, {})
            row.update({key: value for key, value in (("name", name[:140]), ("sender", sender[:140])) if value},
                       at=(at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds"))
    except (OSError, ValueError, Timeout):
        logger.warning("intake group list not written", exc_info=True)
        try:
            row = (_load().get(channel) or {}).get(conversation) or {}
        except (OSError, ValueError):
            row = {}
    return conversation in _on_server(channel) or row.get("on") is True


def title(channel: str, conversation: str) -> str:
    """这个群在页面上叫什么；名单读不出或平台没给名字就回空。"""
    return next((row["name"] for row in listing(channel) if row["id"] == conversation), "")


def listing(channel: str) -> list[dict[str, Any]]:
    """给页面看的群，最近有人发过的排前面。平台不给群名的，用老板勾选时自己起的名。"""
    server = _on_server(channel)
    try:
        rows = _load().get(channel) or {}
    except (OSError, ValueError):
        rows = {}
    return sorted(({"id": key, "name": row.get("label") or row.get("name") or "", "sender": row.get("sender") or "",
                    "at": row.get("at"), "on_server": key in server, "enabled": key in server or row.get("on") is True}
                   for key, row in {**{key: {} for key in server}, **rows}.items()),
                  key=lambda row: str(row["at"] or ""), reverse=True)


def set_group(channel: str, conversation: str, *, enabled: bool, name: str, actor: str) -> None:
    """勾上或去掉一个群，下一条消息就按新的办。只认系统见过的群；不能改的抛 ``ValueError``，原因可直接给人看。"""
    if conversation in _on_server(channel):
        raise ValueError("这个群写在服务器配置里，要在服务器上改")
    with _edit() as groups:
        row = (groups.get(channel) or {}).get(conversation)
        if row is None:
            raise ValueError("还没见过这个群，请先在群里发一句")
        if name.strip():
            row["label"] = name.strip()[:140]
        if enabled and not (row.get("label") or row.get("name")):
            raise ValueError("平台没给这个群的名字，请起个名")
        row.update(on=enabled, by=actor, changed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
