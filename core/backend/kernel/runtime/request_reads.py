"""读数的三件小事：同时来的同一份只算一次、一次只读请求里只算一次、两个慢页面先给最近算好的一份。

账本数据本身不在这里存：页面直读 ERPNext，变没变听官方 Socket.IO 通知（``platform.operations.erpnext_change_marker``）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timezone
from time import monotonic
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .documents.preview import own_read_request_scope, read_request_cache
from .shared_cache import drop_shared_cache, read_shared_cache, write_shared_cache

logger = logging.getLogger(__name__)


def note_computed_at(computed_at: str | datetime | None) -> None:
    """这次请求用到的算出结果里最早那份的计算时刻（UTC），网页中间层放进响应头，页面显示“算于几点几分”。
    存着的快照传它的生成时刻（不带时区的按 UTC）。"""

    if not computed_at:
        return
    if isinstance(computed_at, datetime):
        moment = computed_at if computed_at.tzinfo else computed_at.replace(tzinfo=timezone.utc)
        computed_at = moment.astimezone(timezone.utc).isoformat(timespec="seconds")
    cache = read_request_cache()
    if cache is not None and (not cache.get("computed_at") or computed_at < cache["computed_at"]):
        cache["computed_at"] = computed_at


# ---------------------------------------------------------------- 同一次只读里只算一次（请求结束就丢）

def read_memo(name: str) -> dict[Any, Any] | None:
    """这次只读范围里名叫 ``name`` 的备忘（不在只读范围里返回 None，调用方现算）。"""

    cache = read_request_cache()
    return cache.setdefault(("read_memo", name), {}) if cache is not None else None


async def once_per_read(name: str, key: Any, compute: Callable[[], Awaitable[Any]]) -> Any:
    memo = read_memo(name)
    if memo is None:
        return await compute()
    if key not in memo:
        memo[key] = await compute()
    return deepcopy(memo[key])


class SharedCompute:
    """同时来的同一份只算一次，算完即忘。计算不借发起方的会话：发起方走了也算完，等着的人照样拿到。"""

    def __init__(self) -> None:
        self._running: dict[tuple[Any, ...], asyncio.Task[Any]] = {}
        # 作废就前进：调用方把它放进键或存结果前比对，作废之前开始的计算不再当新的用。
        self.generation = 0

    def running(self, key: tuple[Any, ...]) -> bool:
        return (*key, id(asyncio.get_running_loop())) in self._running

    def start(self, key: tuple[Any, ...], compute: Callable[[], Awaitable[Any]]) -> asyncio.Task[Any]:
        loop = asyncio.get_running_loop()
        key = (*key, id(loop))
        task = self._running.get(key)
        if task is None:
            task = self._running[key] = loop.create_task(compute())
            task.add_done_callback(lambda _done: self._running.pop(key, None))
        return task

    async def run(self, key: tuple[Any, ...], compute: Callable[[], Awaitable[Any]]) -> Any:
        return deepcopy(await asyncio.shield(self.start(key, compute)))

    def clear(self) -> None:
        self.generation += 1


# ---------------------------------------------------------------- 待办队列、控制室：先给最近一份，后台补算
# 只有这两个读口用：现算一份要几秒到十几秒（12-22 正式站一天的记录里最慢 10.9 秒），每次现算会把常开的电脑端和大屏卡住。
# 口径（所有者 11-16 统一、12-05 同意大屏可晚一两分钟）：先给最近算好的一份；ERPNext 有变动、有人看且离上次算超过
# 半分钟就后台补一次；本进程刚办完事调 forget_snapshots()，下次现算；页面显示“算于几点几分”。
REFRESH_SECONDS = 30
# 变动标记没动也最多隔这么久补一次，免得标记没覆盖到的来源（本机状态文件之类）一直不换。
UNCHANGED_REFRESH_SECONDS = 300
# 每份同时存进进程共用缓存，重启后先给它、后台马上补（#3693：发版重启后原来要等 5～14 秒）；再旧的不用，照旧现算。
PERSISTED_MAX_AGE_SECONDS = 15 * 60
MAX_SNAPSHOTS = 256
_PREFIX = "read_summary."


@dataclass
class _Snapshot:
    started: float
    started_at: str
    value: Any
    marker: Any


_SNAPSHOTS: dict[tuple[Any, ...], _Snapshot] = {}
_COMPUTES = SharedCompute()


def _stable(value: Any) -> Any:
    """键换成跨进程不变的样子：集合的遍历次序每个进程不同，按内容排序。"""

    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"snapshot key part is not persistable: {type(value).__name__}")


def _disk_key(logical: tuple[Any, ...]) -> str:
    text = json.dumps(logical, ensure_ascii=False, default=_stable)
    return f"{_PREFIX}{logical[0]}.{hashlib.sha256(text.encode('utf-8')).hexdigest()[:32]}"


def _load_persisted(logical: tuple[Any, ...], value_type: Any) -> _Snapshot | None:
    stored = read_shared_cache(_disk_key(logical))
    if stored is None:
        return None
    payload, written_at = stored
    if not 0 <= (datetime.now(timezone.utc) - written_at).total_seconds() <= PERSISTED_MAX_AGE_SECONDS:
        return None
    try:
        value, started_at = value_type.model_validate(payload["value"]), str(payload["started_at"])
    except (KeyError, TypeError, ValueError):
        # 发版改了结果的样子：旧的那份对不上新程序，照旧现算。
        logger.info("persisted snapshot no longer fits, recomputing: %s", logical[0])
        return None
    return _Snapshot(monotonic() - UNCHANGED_REFRESH_SECONDS - 1, started_at, value, None)


async def _compute(logical: tuple[Any, ...], compute: Callable[[AsyncSession], Awaitable[Any]], marker: Any) -> _Snapshot:
    """在自己的只读范围里算一份：不沿用发起它的那次请求，发起的页面走了也算完。"""

    from pydantic_core import to_jsonable_python

    started, generation = monotonic(), _COMPUTES.generation
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    async with AsyncSession(expire_on_commit=False) as session, own_read_request_scope():
        value = await compute(session)
        started_at = min(started_at, (read_request_cache() or {}).get("computed_at") or started_at)
    snapshot = _Snapshot(started, started_at, value, marker)
    if generation != _COMPUTES.generation:
        return snapshot
    fresh_key = logical not in _SNAPSHOTS
    _SNAPSHOTS[logical] = snapshot
    if len(_SNAPSHOTS) > MAX_SNAPSHOTS:
        _SNAPSHOTS.pop(min(_SNAPSHOTS, key=lambda item: _SNAPSHOTS[item].started))
    try:
        write_shared_cache(_disk_key(logical), {"started_at": started_at, "value": to_jsonable_python(value)})
        if fresh_key:
            # 换了日期、参数、换了人的旧键不会再被读到：磁盘和内存一样只留最近这么多份。
            drop_shared_cache(_PREFIX, keep=MAX_SNAPSHOTS)
    except (OSError, ValueError):
        # 落盘只为重启后先有一份可给；写不成不影响这次读。
        logger.warning("snapshot persist failed: %s", logical[0], exc_info=True)
    return snapshot


def _log_failure(task: asyncio.Task[Any]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("snapshot background refresh failed", exc_info=task.exception())


async def read_snapshot(name: str, key: tuple[Any, ...], compute: Callable[[AsyncSession], Awaitable[Any]], *,
                        value_type: Any, marker: Any) -> Any:
    """``key`` 要含影响结果的一切（参数、本人、权限范围），只放跨进程不变的值；``compute(session)`` 只读；
    ``marker`` 是 ERPNext 单据变动标记，还没连上给 None（按间隔补）。"""

    logical = (name, *key)
    snapshot = _SNAPSHOTS.get(logical)
    if snapshot is None and (snapshot := _load_persisted(logical, value_type)) is not None:
        _SNAPSHOTS[logical] = snapshot
    # 作废（forget_snapshots）之前就开始的那次计算不合用，键里带作废次数。
    running_key = (*logical, _COMPUTES.generation)
    if snapshot is None:
        snapshot = await _COMPUTES.run(running_key, lambda: _compute(logical, compute, marker))
    else:
        age = monotonic() - snapshot.started
        due = age > REFRESH_SECONDS and (marker is None or marker != snapshot.marker or age > UNCHANGED_REFRESH_SECONDS)
        if due and not _COMPUTES.running(running_key):
            _COMPUTES.start(running_key, lambda: _compute(logical, compute, marker)).add_done_callback(_log_failure)
    note_computed_at(snapshot.started_at)
    return deepcopy(snapshot.value)


def forget_snapshots() -> None:
    """本进程刚办完事：下次现算，不再先给旧的；落盘的一起删，否则紧接着重启会先给办事之前的数。"""

    _COMPUTES.clear()
    _SNAPSHOTS.clear()
    drop_shared_cache(_PREFIX)


__all__ = ["SharedCompute", "forget_snapshots", "note_computed_at", "once_per_read", "read_memo", "read_snapshot"]
