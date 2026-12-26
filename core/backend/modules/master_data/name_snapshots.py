"""已登记名称类型的进程快照（通用机制；企业只交类型登记、目录、策略和数据）。

``NameAliasSnapshot``：按（类型, 用途）保存严格批量投影，只有调用方明确发布才替换，且只认同一数据库身份；
同步读取方拿实时只读视图，查找用格式键。
"""

from __future__ import annotations

from collections.abc import Mapping as _MappingABC
from typing import Any, Iterable, Mapping

from . import lookup
from .matching import normalize_identity
from .policy import MasterDataPolicy


class NameAliasSnapshot:
    def __init__(self) -> None:
        self._published: dict[tuple[str, str], Mapping[str, Any]] = {}
        self._identity: str | None = None

    @staticmethod
    def build(connection, keys: Iterable[tuple[str, str]], policy: MasterDataPolicy) -> dict[tuple[str, str], dict[str, Any]]:
        return {(domain, purpose): dict(lookup.confirmed_alias_map(
                    connection, domain, source_scope={"purpose": purpose}, policy=policy))
                for domain, purpose in keys}

    def publish(self, wordings: Mapping[tuple[str, str], Mapping[str, Any]], identity: str) -> None:
        if self._identity in (None, identity):
            self._published, self._identity = dict(wordings), identity

    def wordings(self, domain: str, purpose: str) -> Mapping[str, Any]:
        return self._published.get((domain, purpose), {})

    def wording(self, domain: str, purpose: str, text: object) -> Any | None:
        return self.wordings(domain, purpose).get(normalize_identity(text))

    def view(self, domain: str, purpose: str) -> "_WordingView":
        return _WordingView(self, domain, purpose)

    def reset(self) -> None:
        self._published, self._identity = {}, None


class _WordingView(_MappingABC):
    """Live read-only view of one type/purpose; lookups use the format key."""

    __slots__ = ("_snapshot", "_domain", "_purpose")

    def __init__(self, snapshot: NameAliasSnapshot, domain: str, purpose: str):
        self._snapshot, self._domain, self._purpose = snapshot, domain, purpose

    def __getitem__(self, key):
        return self._snapshot.wordings(self._domain, self._purpose)[normalize_identity(key)]

    def __iter__(self):
        return iter(self._snapshot.wordings(self._domain, self._purpose))

    def __len__(self) -> int:
        return len(self._snapshot.wordings(self._domain, self._purpose))


__all__ = ["NameAliasSnapshot"]
