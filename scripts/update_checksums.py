#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "install/CHECKSUMS.sha256"
LLMS_TXT = ROOT / "llms.txt"
EDGE_ACCESS_CONF = ROOT / "deploy/edge-access.conf"
SKIP_PARTS = {
    ".git",
    ".runtime-venv",
    ".venv",
    ".pytest_cache",
    "__pycache__",
    "dist",
    "node_modules",
    "out",
    "runtime-build",
    "runtime-dist",
    "static",
}


def sync_edge_llms_txt() -> None:
    if not LLMS_TXT.is_file() or not EDGE_ACCESS_CONF.is_file():
        return
    body = LLMS_TXT.read_text(encoding="utf-8")
    if "$" in body:
        raise SystemExit("llms.txt must not contain '$' because nginx interpolates variables in return strings")
    escaped = body.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    conf = EDGE_ACCESS_CONF.read_text(encoding="utf-8")
    updated, count = re.subn(
        r'(location ~ \^/\(\?:app/\)\?llms\\\.txt\$ \{.*?return 200 )"[^"]*";',
        lambda m: f'{m.group(1)}"{escaped}";',
        conf,
        count=1,
        flags=re.S,
    )
    if count != 1:
        raise SystemExit("failed to locate llms.txt return directive in deploy/edge-access.conf")
    if updated != conf:
        EDGE_ACCESS_CONF.write_text(updated, encoding="utf-8")


def included(path: Path) -> bool:
    return (
        path.is_file()
        and path != OUTPUT
        and path.name != ".DS_Store"
        and not any(part in SKIP_PARTS for part in path.relative_to(ROOT).parts)
    )


def main() -> None:
    sync_edge_llms_txt()
    lines = []
    for path in sorted((path for path in ROOT.rglob("*") if included(path)), key=lambda item: item.relative_to(ROOT).as_posix()):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.relative_to(ROOT).as_posix()}")
    OUTPUT.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
