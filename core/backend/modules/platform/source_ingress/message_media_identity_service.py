"""Stable physical identity tokens for message images."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .message_store import SourceMessage
from backend.modules.platform.evidence.public import resolve_live_media_path


IMAGE_IDENTITY_TOKEN_RE = re.compile(r"(?i)^[0-9a-f]{12,64}$")


def message_image_identity_tokens(message: SourceMessage) -> set[str]:
    try:
        raw_paths = json.loads(message.image_paths_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        raw_paths = []
    if isinstance(raw_paths, str):
        raw_paths = [raw_paths]
    if not isinstance(raw_paths, list):
        return set()

    tokens: set[str] = set()
    for raw_path in raw_paths:
        path_text = str(raw_path or "").strip()
        if not path_text:
            continue
        path = Path(path_text)
        for token in re.split(r"[_\\.-]+", path.stem):
            if IMAGE_IDENTITY_TOKEN_RE.fullmatch(token):
                tokens.add(token.lower())
        resolved = resolve_live_media_path([path_text])
        if resolved is None:
            continue
        try:
            tokens.add(hashlib.sha256(resolved.read_bytes()).hexdigest())
        except OSError:
            continue
    return tokens
