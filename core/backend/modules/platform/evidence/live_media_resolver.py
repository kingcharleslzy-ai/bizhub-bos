from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import uuid
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from backend.config import settings
from backend.kernel.runtime.public import (
    repository_root,
    stable_runtime_data_root,
)


logger = logging.getLogger(__name__)
_REPO_ROOT = repository_root()


def _normalize_source_path(value: str | None) -> str:
    return str(value or "").strip().replace("/", "\\").lower()


def _safe_cache_path(*, cache_root: Path, cos_key: str) -> Path | None:
    normalized_key = str(cos_key or "").strip().replace("\\", "/").lstrip("/")
    if not normalized_key.startswith("bizhub/live-media/"):
        return None
    parts = PurePosixPath(normalized_key).parts
    if any(part in {"", ".", ".."} for part in parts):
        return None
    relative_parts = parts[2:]
    if not relative_parts:
        return None
    return cache_root.joinpath(*relative_parts)


def _configured_direct_media_root_aliases() -> tuple[Path, ...]:
    runtime_data_root = stable_runtime_data_root(
        repo_root=_REPO_ROOT,
        live_media_cache_root=settings.live_media_cache_root,
    )
    raw_roots = (
        _REPO_ROOT / "data" / "message_image_cache",
        Path(settings.live_media_cache_root),
        Path(settings.wecom_archive_media_root),
        _REPO_ROOT / "data" / "manual_source_images",
        runtime_data_root / "manual_source_images",
        Path(settings.live_media_manifest_path).parent,
    )
    roots: list[Path] = []
    for raw_root in raw_roots:
        raw_root = raw_root.expanduser()
        # Keep trusted configuration aliases so a configured data-root symlink
        # is allowed, while links *inside* that root can still be refused.
        parts = raw_root.parts
        resolved = (runtime_data_root.joinpath(*parts[1:])
                    if not raw_root.is_absolute() and parts and parts[0] == "data"
                    else raw_root if raw_root.is_absolute() else _REPO_ROOT / raw_root)
        resolved = resolved.absolute()
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def _configured_direct_media_roots() -> tuple[Path, ...]:
    return tuple(dict.fromkeys(root.resolve() for root in _configured_direct_media_root_aliases()))


def _resolve_direct_media_path(raw_path: str) -> Path | None:
    """Resolve a current live-archive path without widening filesystem access."""

    source = Path(str(raw_path or "").strip()).expanduser()
    if not source.is_absolute() or ".." in source.parts:
        return None
    try:
        candidate = source.resolve()
    except OSError:
        return None
    if not candidate.is_file():
        return None
    return next((candidate for root in _configured_direct_media_roots() if candidate == root or root in candidate.parents), None)


@lru_cache(maxsize=1)
def _load_manifest(path_text: str) -> dict[str, dict[str, Any]]:
    path = Path(path_text)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("failed to load live media manifest %s: %s", path, exc)
        return {}
    items = payload.get("items")
    if not isinstance(items, list):
        return {}
    mapping: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        source_path = _normalize_source_path(str(item.get("source_path") or ""))
        target_key = str(item.get("target_cos_key") or "").strip()
        if not source_path or not target_key:
            continue
        mapping[source_path] = item
    return mapping


def _download_cos_object(*, cos_key: str, target_path: Path, expected_size: int | None) -> bool:
    coscmd = Path(settings.live_media_coscmd_path)
    if not coscmd.exists():
        logger.warning("live media coscmd missing: %s", coscmd)
        return False
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex}.tmp")
    if tmp_path.exists():
        tmp_path.unlink()
    command = [str(coscmd), "download", "-f", "-y", cos_key, str(tmp_path)]
    try:
        subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("failed to download live media %s: %s", cos_key, exc)
        if tmp_path.exists():
            tmp_path.unlink()
        return False
    if expected_size is not None and tmp_path.stat().st_size != expected_size:
        logger.warning(
            "live media download size mismatch for %s: expected=%s actual=%s",
            cos_key,
            expected_size,
            tmp_path.stat().st_size,
        )
        tmp_path.unlink()
        return False
    tmp_path.replace(target_path)
    return True


def resolve_live_media_path(source_paths: list[str]) -> Path | None:
    """Resolve current archive paths first, then legacy paths through the COS manifest."""

    for raw_path in source_paths:
        direct_path = _resolve_direct_media_path(raw_path)
        if direct_path is not None:
            return direct_path

    manifest = _load_manifest(settings.live_media_manifest_path)
    if not manifest:
        return None
    cache_root = Path(settings.live_media_cache_root)
    for raw_path in source_paths:
        item = manifest.get(_normalize_source_path(raw_path))
        if not item:
            continue
        cos_key = str(item.get("target_cos_key") or "").strip()
        target_path = _safe_cache_path(cache_root=cache_root, cos_key=cos_key)
        if target_path is None:
            continue
        expected_size = item.get("size")
        expected_size_int = int(expected_size) if isinstance(expected_size, int) or str(expected_size).isdigit() else None
        if target_path.exists():
            if expected_size_int is None or target_path.stat().st_size == expected_size_int:
                return target_path
            logger.warning("live media cache size mismatch, redownloading: %s", target_path)
            target_path.unlink()
        if _download_cos_object(cos_key=cos_key, target_path=target_path, expected_size=expected_size_int):
            return target_path
    return None


async def resolve_live_media_path_async(source_paths: list[str]) -> Path | None:
    """Async-safe wrapper for COS manifest lookup and possible coscmd download."""

    return await asyncio.to_thread(resolve_live_media_path, source_paths)
