from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKIP_PARTS = {".git", ".runtime-venv", ".venv", "__pycache__", "dist", "node_modules", "out", "runtime-build", "runtime-dist", "static"}


def test_no_likely_secret_material_is_committed():
    gitleaks = shutil.which("gitleaks")
    assert gitleaks, "gitleaks is required for secret scanning"
    proc = subprocess.run(
        [gitleaks, "dir", "--no-banner", "--redact", "--config", str(ROOT / ".gitleaks.toml"), str(ROOT)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, (proc.stdout + proc.stderr).strip()


def test_public_core_does_not_import_from_private_paths():
    import_roots = [ROOT / "deploy", ROOT / "bizhubctl", ROOT / "plugins"]
    text = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for root in import_roots
        for path in ([root] if root.is_file() else root.rglob("*"))
        if path.is_file() and not any(part in SKIP_PARTS for part in path.parts)
    )
    assert "PYTHONPATH" not in text
    assert "master_data_service" not in text
    assert "schema_migrations" not in text
    assert not (ROOT / "erpnext_apps").exists()
