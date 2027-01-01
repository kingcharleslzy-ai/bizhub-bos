"""ERPNext-native session compatibility shell (legacy business SQLite retired)."""

from __future__ import annotations

from typing import Any, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .kernel.runtime.public import Base, CommittedRevisionSession

engine = None

# 老业务 SQLite 已退役：现役业务读写全走 ERPNext 原生单据与只读查账口。
# 保留未绑定引擎的 AsyncSession 工厂，兼容仍接收 db: AsyncSession 的既有协调器签名。
async_session = async_sessionmaker(
    engine,
    class_=AsyncSession,
    sync_session_class=CommittedRevisionSession,
    expire_on_commit=False,
)


async def reuse_until_written(db: AsyncSession, key: Any, compute: Callable[[], Any]) -> Any:
    return await compute()


async def get_db():
    """FastAPI dependency — yields an unbound async session placeholder."""
    async with async_session() as session:
        yield session


__all__ = [
    "Base",
    "async_session",
    "engine",
    "get_db",
    "reuse_until_written",
]
