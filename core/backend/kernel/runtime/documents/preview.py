"""“只预览”标记：预演一次写入时打开，外部账本（如 ERPNext）的写入看到它就只算不存。

本地写入靠保存点回滚就能撤掉，外部账本回滚不了，所以要在写之前就知道这是预演。
"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator, Iterator

_PREVIEW_ONLY: ContextVar[bool] = ContextVar("bizhub_preview_only", default=False)
_READ_REQUEST: ContextVar[dict[str, Any] | None] = ContextVar("bizhub_read_request_cache", default=None)
_LEDGER_ROUND: ContextVar[dict[str, dict[Any, str]] | None] = ContextVar("bizhub_ledger_read_round", default=None)
_CURRENT_NAMES: ContextVar[bool] = ContextVar("bizhub_current_names", default=False)


@contextmanager
def preview_only() -> Iterator[None]:
    token = _PREVIEW_ONLY.set(True)
    try:
        yield
    finally:
        _PREVIEW_ONLY.reset(token)


def is_preview_only() -> bool:
    return _PREVIEW_ONLY.get()


@contextmanager
def current_names() -> Iterator[None]:
    """“现单号”标记：这段里给的外部账本单号都是从账本现选的（页面、总监卡片），原样用，
    不按换号前存下的原单号再翻（外部账本的原单号读法看到它就照原号用）。"""
    token = _CURRENT_NAMES.set(True)
    try:
        yield
    finally:
        _CURRENT_NAMES.reset(token)


def is_current_names() -> bool:
    return _CURRENT_NAMES.get()


@asynccontextmanager
async def read_request_scope(*, follow_external: bool = False) -> AsyncIterator[None]:
    """只读范围（网页查看请求 GET/HEAD、后台快照重算这类）：给各模块一份这次共用的读缓存（同一份读数只取一次）。
    结束即丢，不跨请求；范围里要写的模块自己负责在写时作废它那一份。已经在只读范围里就沿用外面那一份。

    ``follow_external``：这次读不能比外部账本此刻落后（比如读单认刚入库的晶体）——在缓存里记 ``follow_external_reads``，
    各外部账本的只读副本在这次范围里第一次被读之前，先向它那边跟一次改动，不按平时的间隔省掉。"""
    outer = _READ_REQUEST.get()
    if outer is not None:
        if follow_external:
            outer["follow_external_reads"] = True
        yield
        return
    token = _READ_REQUEST.set({"follow_external_reads": True} if follow_external else {})
    try:
        yield
    finally:
        _READ_REQUEST.reset(token)


def read_request_cache() -> dict[str, Any] | None:
    return _READ_REQUEST.get()


@asynccontextmanager
async def own_read_request_scope() -> AsyncIterator[None]:
    """后台补算用自己的一份只读范围：不沿用发起它的那次请求（请求结束后那份就不该再用）。"""
    token = _READ_REQUEST.set({})
    try:
        yield
    finally:
        _READ_REQUEST.reset(token)


@asynccontextmanager
async def ledger_read_round() -> AsyncIterator[None]:
    """办一张单里的一步（整理、预演、写账前最后核对、写入）：外部账本上一模一样的读只问一次。

    为什么：十几行的单子逐行核对，同一份目录、余额会反复问几十遍，单子越长越慢（#5201）。
    每一步都从空白现取，不沿用外面或前一步的；发出一次写就全部作废；这一步办完就丢，还没停的后台活也用不到。"""
    memo: dict[str, dict[Any, str]] = {"seen": {}}
    token = _LEDGER_ROUND.set(memo)
    try:
        yield
    finally:
        _LEDGER_ROUND.reset(token)
        memo.clear()


@asynccontextmanager
async def past_ledger_read_round() -> AsyncIterator[None]:
    """这段里的读直接问账本，不用本步记住的。

    凡是读来放进进程里、后面的单还要用的（副本、词表、阈值、退货案、炉子对照），取数那一段都要套上：
    不套，本步的旧数会被当成刚取的新数留下，后面的单一直错（#5201 复审）。"""
    token = _LEDGER_ROUND.set(None)
    try:
        yield
    finally:
        _LEDGER_ROUND.reset(token)


def ledger_round_reads() -> dict[Any, str] | None:
    return (_LEDGER_ROUND.get() or {}).get("seen")


def forget_ledger_round_reads() -> None:
    if memo := _LEDGER_ROUND.get():
        memo["seen"] = {}  # 换一本新的：写之前发出、写之后才回来的读只会落进旧的那本


__all__ = ["current_names", "forget_ledger_round_reads", "is_current_names", "is_preview_only", "ledger_read_round",
           "ledger_round_reads", "own_read_request_scope", "past_ledger_read_round", "preview_only", "read_request_cache",
           "read_request_scope"]
