"""Small stable contracts shared by master-data consumers."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime


PRODUCT_PURPOSE = "product"
NATIVE_ID_FLOOR = 1 << 52


def native_id(*parts: str) -> int:
    """没有持久编号的档和子表行，给现役正整数回执保留 JSON 安全整数的上半区。"""
    digest = hashlib.sha256("\0".join(parts).encode()).hexdigest()[:13]
    return NATIVE_ID_FLOOR + int(digest, 16)


def is_native_id(value: object) -> bool:
    """按原生档名给的编号（上半段），不是原生计数器发的正式编号，不能写进编号栏。"""
    try:
        return int(value or 0) >= NATIVE_ID_FLOOR
    except (TypeError, ValueError):
        return False


def storage_timestamp() -> str:
    """标准表时间列的写法：无时区 UTC、空格分隔、固定六位微秒（与客户库现有行一致）。"""

    return datetime.now(UTC).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")


def is_master_data_ref(value: object) -> bool:
    """往来方、产品、单位的引用必须是正整数编号。"""

    return isinstance(value, int) and not isinstance(value, bool) and value > 0
