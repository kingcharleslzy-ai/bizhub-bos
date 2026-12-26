"""已启用模块声明名称类型；只描述目录，不携带客户匹配算法。"""

from dataclasses import dataclass
import json
from typing import Mapping

from .source import master_source


@dataclass(frozen=True)
class NameType:
    owner: str
    table: str = "master_data_name_values"
    scope_dimensions: tuple[str, ...] = ("source", "purpose")


NAME_TYPES = {
    "location": NameType("inventory", "locations"),
    "name_group": NameType("master_data"),
}


def scope_key(scope: object, declaration: NameType) -> str:
    """新类型范围必须是登记维度组成的对象；旧五域的来源文字不在此改义。"""
    if scope in (None, ""):
        return ""
    if isinstance(scope, str):
        scope = json.loads(scope)
    if not isinstance(scope, Mapping) or set(scope) - set(declaration.scope_dimensions):
        raise ValueError("unregistered name scope dimension")
    if any(not isinstance(v, str) or not v.strip() for v in scope.values()):
        raise ValueError("name scope values must be nonempty strings")
    return json.dumps(dict(scope), ensure_ascii=False, sort_keys=True, separators=(",", ":")) if scope else ""


def scopes_overlap(first: str, second: str) -> bool:
    left, right = json.loads(first or "{}"), json.loads(second or "{}")
    return all(left[key] == right[key] for key in left.keys() & right.keys())


def scope_matches(stored: str, requested: str) -> bool:
    left, right = json.loads(stored or "{}"), json.loads(requested or "{}")
    return all(right.get(key) == value for key, value in left.items())


def target_key(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > 240:
        raise ValueError("name identity must be a nonempty stable text key")
    return value


def catalog_rows(connection, domain: str, declaration: NameType) -> list[dict]:
    return [{"id": row[0], "canonical_name": str(row[1]), "status": row[2]}
            for row in master_source(connection).name_catalog_rows(domain, declaration)]
