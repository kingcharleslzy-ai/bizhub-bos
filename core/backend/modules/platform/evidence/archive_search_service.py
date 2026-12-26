"""SQLite FTS5 trigram full-text search across archived office, message, and mail documents."""
from __future__ import annotations
import asyncio, fcntl, hashlib, json, os, re, sqlite3, tempfile, time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from backend.config import settings
from .office_archive_sync import is_ignored_sync_temp_file, match_excluded_office_path, normalize_office_path
from .source_file_service import DOCUMENT_EXTENSIONS, read_mail_body, read_pdf_text, read_source_file
from .workbook_preview_service import load_workbook_sheets

_CHANNEL_ZH, _CHUNK_MAX, _PAGE_RE, _ARCHIVE_DOC_EXTS = {"office": "办公归档", "wechat": "微信附件", "mail": "邮件与附件"}, 12_000, re.compile(r"(?=\[page \d+\]\n)"), DOCUMENT_EXTENSIONS - {".json", ".xml"}

def default_archive_fts_path() -> Path:
    target = ((Path(settings.deploy_root) if str(settings.deploy_root or "").strip() else Path(".")) / "data" / "archive_search_fts.sqlite").resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    return target

def _cap(capability: str, symbol: str) -> Any | None:
    try:
        from backend.architecture.profile_registry import get_runtime_registry
        return get_runtime_registry().resolve_capability(capability, symbol)
    except Exception:  # noqa: BLE001
        return None

def _open_fts_db(db_path: Path | None = None) -> sqlite3.Connection:
    path = Path(db_path).resolve() if db_path else default_archive_fts_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_docs_fts'").fetchone() is None:
        conn.executescript(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"
            "CREATE TABLE IF NOT EXISTS archive_blobs (digest TEXT PRIMARY KEY, chunks_json TEXT NOT NULL, updated_at TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS archive_doc_heads (base_key TEXT PRIMARY KEY, channel TEXT NOT NULL, norm_path TEXT NOT NULL DEFAULT '', digest TEXT NOT NULL, linked_ref TEXT NOT NULL DEFAULT '', modified_at TEXT NOT NULL DEFAULT '');"
            "CREATE VIRTUAL TABLE IF NOT EXISTS archive_docs_fts USING fts5(base_key UNINDEXED, channel UNINDEXED, source_ref UNINDEXED, norm_path UNINDEXED, modified_at UNINDEXED, digest UNINDEXED, filename, location_label, sheet_or_page, linked_ref, body, tokenize='trigram');"
            "CREATE TABLE IF NOT EXISTS archive_sync_state (state_key TEXT PRIMARY KEY, state_val TEXT NOT NULL);"
        )
    return conn

def _pack_lines(lines: list[tuple[int, str]], prefix: str, unit: str) -> list[tuple[str, str]]:
    chunks, buf, chars, s_no, e_no = [], [], 0, 0, 0
    for no, line in lines:
        if buf and chars + len(line) + 1 > _CHUNK_MAX:
            chunks.append((f"{prefix}（第{s_no}~{e_no}{unit}）" if prefix else f"第{s_no}~{e_no}{unit}", "\n".join(buf)))
            buf, chars, s_no = [], 0, 0
        s_no, chars, e_no = s_no or no, chars + len(line) + 1, no
        buf.append(line)
    if buf:
        chunks.append((f"{prefix}（第{s_no}~{e_no}{unit}）" if prefix else f"第{s_no}~{e_no}{unit}", "\n".join(buf)))
    return chunks

def _split_plain(text: str, label: str = "正文") -> list[tuple[str, str]]:
    clean = str(text or "").strip()
    return [(label if len(clean) <= _CHUNK_MAX else f"{label}第{i}段", clean[p:p + _CHUNK_MAX]) for i, p in enumerate(range(0, len(clean), _CHUNK_MAX), 1)] if clean else []

def _extract_doc_chunks(source: Path | bytes | None, filename: str) -> list[tuple[str, str]]:
    ext, leaf = Path(filename).suffix.casefold(), Path(filename).name
    if source is None or ext not in _ARCHIVE_DOC_EXTS:
        return []
    if isinstance(source, bytes):
        with tempfile.TemporaryDirectory(prefix="fts-doc-") as tmp:
            doc_file = Path(tmp, "doc" + ext)
            doc_file.write_bytes(source)
            return _extract_doc_chunks(doc_file, leaf)
    chunks: list[tuple[str, str]] = []
    try:
        if ext in {".xls", ".xlsx", ".xlsm"}:
            try:
                sheets, _ = load_workbook_sheets(source, data_only=True)
                chunks = [c for s, rows in sheets.items() for c in _pack_lines([(i, f"第{i}行: " + " | ".join(str(v).strip().replace("\n", " ") for v in r if v not in (None, ""))) for i, r in enumerate(rows, 1) if any(v not in (None, "") for v in r)], s, "行")]
            except Exception:  # noqa: BLE001
                chunks = []
        if not chunks:
            text = read_pdf_text(source, page_markers=True)[0] if ext == ".pdf" else read_source_file(source, filename=leaf)[0]
            has_markers = ext in {".pdf", ".ofd"} and "[page " in text
            pages = [(int(m.group(1)), f"第{int(m.group(1))}页: {m.group(2).strip()}") for part in _PAGE_RE.split(text) if (m := re.match(r"\[page (\d+)\]\s*(.*)", part.strip(), re.S)) and m.group(2).strip() and m.group(2).strip() != "[unavailable]"] if has_markers else []
            chunks = _pack_lines(pages, "", "页") if has_markers else _split_plain(text)
    except Exception:  # noqa: BLE001
        chunks = []
    return chunks

def _blob_chunks(conn: sqlite3.Connection, digest: str, source: Path | bytes | None, filename: str) -> list[tuple[str, str]]:
    if source is None or Path(filename).suffix.casefold() not in _ARCHIVE_DOC_EXTS:
        return []
    if row := conn.execute("SELECT chunks_json FROM archive_blobs WHERE digest=?", (digest,)).fetchone():
        return [(str(a), str(b)) for a, b in json.loads(row[0])]
    chunks = _extract_doc_chunks(source, filename)
    conn.execute("INSERT OR REPLACE INTO archive_blobs VALUES (?,?,?)", (digest, json.dumps(chunks, ensure_ascii=False), datetime.now(timezone.utc).isoformat()))
    return chunks

def _upsert_doc(conn: sqlite3.Connection, *, base_key: str, channel: str, source_ref: str, filename: str, location_label: str, norm_path: str = "", digest: str = "", modified_at: str = "", linked_ref: str = "", chunks: list[tuple[str, str]], fallback_body: str = "") -> bool:
    cur = conn.execute("SELECT digest, linked_ref, modified_at FROM archive_doc_heads WHERE base_key=?", (base_key,)).fetchone()
    if cur and (cur[0], cur[1], cur[2]) == (digest, linked_ref, modified_at) and conn.execute("SELECT 1 FROM archive_docs_fts WHERE base_key=? AND filename=? LIMIT 1", (base_key, filename)).fetchone():
        return False
    conn.execute("DELETE FROM archive_docs_fts WHERE base_key=?", (base_key,))
    eff = list(chunks) or [("元数据", fallback_body or filename)]
    if fallback_body and fallback_body not in eff[0][1]:
        eff[0] = (eff[0][0], f"{fallback_body}\n{eff[0][1]}".strip())
    conn.executemany("INSERT INTO archive_docs_fts VALUES (?,?,?,?,?,?,?,?,?,?,?)", [(base_key, channel, source_ref, norm_path, modified_at, digest, filename, location_label, lbl, linked_ref, body) for lbl, body in eff])
    conn.execute("INSERT OR REPLACE INTO archive_doc_heads VALUES (?,?,?,?,?,?)", (base_key, channel, norm_path, digest, linked_ref, modified_at))
    return True

def _sync_office_channel(target: Path, deadline: float | None) -> int:
    with closing(_open_fts_db(target)) as conn:
        prof_fn = _cap("office.archive.sync_profile", "office_sync_profile")
        indexed, profile = 0, (prof_fn() if callable(prof_fn) else None)
        rules = getattr(profile, "exclude_path_rules", ())
        for bk, np in conn.execute("SELECT base_key, norm_path FROM archive_doc_heads WHERE channel='office'").fetchall():
            if np and match_excluded_office_path(np, rules):
                conn.execute("DELETE FROM archive_docs_fts WHERE base_key=?", (bk,))
                conn.execute("DELETE FROM archive_doc_heads WHERE base_key=?", (bk,))
        entries: list[tuple[str, str, str, str, str, str, Path | None, str, str]] = []
        if profile and (idx_dir := profile.root / "index").is_dir():
            labels, covered = {s.code: s.label for s in profile.sources}, set()
            if (st_db := idx_dir / "office_sync_v2_state.sqlite").is_file():
                with closing(sqlite3.connect(f"file:{st_db}?mode=ro", uri=True)) as st:
                    ps_ex = {(r[0], r[1]): str(r[2] or "") for r in st.execute("SELECT source, norm_path, excluded_rule FROM path_state").fetchall()}
                    recs, occs = dict(st.execute("SELECT digest, receipt FROM receipts").fetchall()), st.execute("SELECT source, windows_path, modified, digest FROM occurrences ORDER BY modified DESC").fetchall()
                for src, wpath, mod, dig in occs:
                    np, bkey = normalize_office_path(wpath), f"office:{src}:{hashlib.sha1(normalize_office_path(wpath).encode()).hexdigest()[:16]}"
                    covered.add((src, np))
                    if ps_ex.get((src, np)) or match_excluded_office_path(wpath, rules):
                        conn.execute("DELETE FROM archive_docs_fts WHERE base_key=?", (bkey,))
                        conn.execute("DELETE FROM archive_doc_heads WHERE base_key=?", (bkey,))
                        conn.execute("DELETE FROM archive_blobs WHERE digest=?", (dig,))
                        continue
                    rec, obj = (json.loads(recs[dig]) if dig in recs else {}), profile.root / "archive/objects/sha256" / dig[:2] / dig
                    entries.append((src, labels.get(src, src), wpath, "", str(mod or ""), dig, obj if obj.is_file() else None, str(rec.get("voucher") or rec.get("todo") or rec.get("source_key") or ""), str(rec.get("description") or "")))
            if (leg_db := idx_dir / "office_files.sqlite").is_file():
                with closing(sqlite3.connect(f"file:{leg_db}?mode=ro", uri=True)) as leg:
                    lrows = leg.execute("SELECT employee_code, employee_name, windows_path, filename, modified_at, content_hash FROM office_archive_files WHERE is_deleted=0 ORDER BY CASE WHEN lower(extension) IN ('.xls','.xlsx','.xlsm','.pdf','.docx','.doc','.ofd','.txt','.csv') THEN 0 ELSE 1 END, modified_at DESC").fetchall()
                for code, ename, wpath, fname, mod, dig in lrows:
                    src, np = str(code or ename or "office"), normalize_office_path(wpath)
                    if (src, np) not in covered and not match_excluded_office_path(wpath, rules):
                        covered.add((src, np))
                        obj = profile.root / "archive/objects/sha256" / dig[:2] / dig
                        entries.append((src, str(ename or src), wpath, str(fname or ""), str(mod or ""), dig, obj if obj.is_file() else None, "", ""))
        mirror = (Path(settings.deploy_root) if str(settings.deploy_root or "").strip() else Path(".")) / "data" / "office-mirror"
        for fp in (sorted(mirror.rglob("*")) if mirror.is_dir() else ()):
            if fp.is_file() and not fp.is_symlink() and not is_ignored_sync_temp_file(fp) and not match_excluded_office_path(rel := fp.relative_to(mirror).as_posix(), rules):
                entries.append(("mirror", "办公目录", rel, fp.name, datetime.fromtimestamp(fp.stat().st_mtime, timezone.utc).isoformat(), hashlib.file_digest(fp.open("rb"), "sha256").hexdigest(), fp, "", ""))
        for src, lbl, wpath, fname, mod, dig, obj, linked, desc in entries:
            if deadline and time.monotonic() >= deadline:
                break
            np, bkey = normalize_office_path(wpath), f"office:{src}:{hashlib.sha1(normalize_office_path(wpath).encode()).hexdigest()[:16]}"
            cur = conn.execute("SELECT digest, linked_ref FROM archive_doc_heads WHERE base_key=?", (bkey,)).fetchone()
            if cur and (cur[0], cur[1]) == (dig, linked):
                continue
            clean_name, folder = fname or PurePosixPath(wpath.replace("\\", "/")).name, "/".join(PurePosixPath(wpath.replace("\\", "/")).parts[-3:-1])
            if _upsert_doc(conn, base_key=bkey, channel="office", source_ref=f"office:{dig[:12]}", filename=clean_name, location_label=f"{lbl} · {folder}".strip(" ·"), norm_path=np, digest=dig, modified_at=mod, linked_ref=linked, chunks=_blob_chunks(conn, dig, obj, clean_name), fallback_body=desc):
                indexed += 1
                if indexed % 30 == 0:
                    conn.commit()
        conn.commit()
        return indexed

def _comm_ref(comm: dict[str, Any]) -> tuple[str, str, str]:
    skey, med = str(comm.get("bizhub_source_key") or ""), str(comm.get("communication_medium") or "")
    if med == "Email" or skey.startswith("opening:mail_messages:"):
        tail = skey.removeprefix("opening:mail_messages:").split(":", 1)[0]
        return ("mail", f"mail:{tail}" if tail.isdigit() else f"Communication:{comm.get('name')}", f"{comm.get('sender_full_name') or comm.get('sender') or '邮件'} · {comm.get('subject') or ''}".strip(" ·"))
    tail = skey.removeprefix("opening:wechat_messages:").split(":", 1)[0]
    return ("wechat", f"wechat:{tail}" if tail.isdigit() else f"Communication:{comm.get('name')}", f"{comm.get('subject') or '群消息'} · {comm.get('sender_full_name') or ''}".strip(" ·"))

async def _sync_comm_channels(target: Path, deadline: float | None) -> tuple[int, int]:
    with closing(_open_fts_db(target)) as conn:
        erp_cls = _cap("platform.operations.composition", "ErpClient")
        if (deadline and time.monotonic() >= deadline) or erp_cls is None:
            return 0, int(conn.execute("SELECT count(*) FROM archive_docs_fts").fetchone()[0])
        erp, indexed = erp_cls.from_settings(), 0
        try:
            wm = (conn.execute("SELECT state_val FROM archive_sync_state WHERE state_key='email_comm_watermark'").fetchone() or ("",))[0]
            for em in await erp.list("Communication", fields=["name", "subject", "sender", "sender_full_name", "communication_date", "modified", "content", "bizhub_source_key"], filters=[["communication_medium", "=", "Email"], *([["modified", ">", wm]] if wm else [])], order_by="modified asc", live=True):
                if deadline and time.monotonic() >= deadline:
                    break
                narr, tbls = read_mail_body(str(em.get("content") or ""))
                if body := "\n".join(p for p in (narr, "\n".join(" | ".join(r) for t in tbls for r in t if any(r))) if p).strip():
                    _, ref, loc = _comm_ref({**em, "communication_medium": "Email"})
                    _upsert_doc(conn, base_key=f"mailbody:{em['name']}", channel="mail", source_ref=ref, filename=str(em.get("subject") or em["name"]), location_label=loc, digest=hashlib.sha256(body.encode()).hexdigest(), modified_at=str(em.get("communication_date") or em.get("modified") or ""), chunks=_split_plain(body, "邮件正文"))
                    indexed += 1
                if em.get("modified"):
                    conn.execute("INSERT OR REPLACE INTO archive_sync_state VALUES ('email_comm_watermark', ?)", (str(em["modified"]),))
            conn.commit()
            fwm = (conn.execute("SELECT state_val FROM archive_sync_state WHERE state_key='comm_doc_watermark'").fetchone() or ("",))[0]
            files = await erp.list_pages("File", fields=["name", "file_name", "file_url", "attached_to_name", "creation", "modified"], filters=[["attached_to_doctype", "=", "Communication"], ["is_private", "=", 1], ["is_folder", "=", 0], *([["modified", ">", fwm]] if fwm else [])], or_filters=[["file_name", "like", f"%{ext}"] for ext in sorted(_ARCHIVE_DOC_EXTS)], order_by="modified asc")
            cnames = sorted({str(f["attached_to_name"]) for f in files if f.get("attached_to_name") and Path(str(f.get("file_name") or "")).suffix.casefold() in _ARCHIVE_DOC_EXTS})
            cmap = {str(c["name"]): c for p in range(0, len(cnames), 100) for c in await erp.list("Communication", fields=["name", "communication_medium", "subject", "sender", "sender_full_name", "communication_date", "content", "bizhub_source_key"], filters=[["name", "in", cnames[p:p + 100]]], live=True)}
            for f in files:
                if deadline and time.monotonic() >= deadline:
                    break
                fname, url = str(f.get("file_name") or ""), str(f.get("file_url") or "")
                if Path(fname).suffix.casefold() in _ARCHIVE_DOC_EXTS and url.startswith("/private/") and (raw := await erp.read_private_file(url)):
                    comm, dig = cmap.get(str(f.get("attached_to_name") or ""), {"name": f.get("attached_to_name")}), hashlib.sha256(raw).hexdigest()
                    chan, ref, loc = _comm_ref(comm)
                    ctitle = str(comm.get("content") or "").strip() if chan == "wechat" else ""
                    disp = Path(ctitle).name if (ctitle and "\n" not in ctitle and Path(ctitle).suffix.casefold() in _ARCHIVE_DOC_EXTS) else fname
                    if row := conn.execute("SELECT chunks_json FROM archive_blobs WHERE digest=?", (dig,)).fetchone():
                        chunks = [(str(a), str(b)) for a, b in json.loads(row[0])]
                    else:
                        chunks = await asyncio.to_thread(_extract_doc_chunks, raw, disp)
                        conn.execute("INSERT OR REPLACE INTO archive_blobs VALUES (?,?,?)", (dig, json.dumps(chunks, ensure_ascii=False), datetime.now(timezone.utc).isoformat()))
                    _upsert_doc(conn, base_key=f"commfile:{f['name']}", channel=chan, source_ref=ref, filename=disp, location_label=loc, digest=dig, modified_at=str(comm.get("communication_date") or f.get("creation") or ""), linked_ref=f"File:{f['name']}", chunks=chunks)
                    indexed += 1
                if f.get("modified"):
                    conn.execute("INSERT OR REPLACE INTO archive_sync_state VALUES ('comm_doc_watermark', ?)", (str(f["modified"]),))
                if indexed and indexed % 20 == 0:
                    conn.commit()
            conn.commit()
            return indexed, int(conn.execute("SELECT count(*) FROM archive_docs_fts").fetchone()[0])
        finally:
            await erp.close()

async def refresh_archive_search_index(*, db_path: Path | None = None, budget_seconds: float | None = 3.5) -> dict[str, Any]:
    target = Path(db_path).resolve() if db_path else default_archive_fts_path()
    lock_fd = os.open(target.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy_skipped"}
        deadline = (time.monotonic() + budget_seconds) if budget_seconds is not None else None
        off_n = await asyncio.to_thread(_sync_office_channel, target, (time.monotonic() + budget_seconds * 0.6) if budget_seconds is not None else None)
        com_n, total = await _sync_comm_channels(target, deadline)
        return {"status": "ok", "office_indexed": off_n, "comm_indexed": com_n, "indexed_chunks": total}
    finally:
        os.close(lock_fd)

def _make_excerpt(body: str, terms: list[str], width: int = 200) -> str:
    text = re.sub(r"[ \t]+", " ", str(body or "")).strip()
    if len(text) <= width:
        return text
    pos = min((idx for t in terms if (idx := text.casefold().find(t.casefold())) >= 0), default=0)
    start, end = max(0, pos - 50), min(len(text), max(0, pos - 50) + width)
    return ("…" if start > 0 else "") + text[start:end].strip() + ("…" if end < len(text) else "")

async def search_archived_documents(query: str, *, channel: str = "", limit: int = 10, db_path: Path | None = None) -> dict[str, Any]:
    clean_q, clean_ch = " ".join(str(query or "").split()), str(channel or "").strip().lower()
    if not clean_q or len(clean_q) > 200:
        return {"status": "error", "error_code": "invalid_query", "message": "请输入 1~200 字的检索词。"}
    clean_ch = "" if clean_ch in {"all", "*"} else clean_ch
    if clean_ch not in {"", "office", "wechat", "mail"}:
        return {"status": "error", "error_code": "invalid_channel", "message": "channel 仅支持 office、wechat、mail 或留空。"}
    capped = max(1, min(int(limit or 10), 20))
    try:
        await refresh_archive_search_index(db_path=db_path, budget_seconds=3.5)
    except Exception:  # noqa: BLE001
        pass
    terms = [t for t in clean_q.split(" ") if t][:8]
    fts_terms, short_terms = [t for t in terms if len(t) >= 3], [t for t in terms if len(t) < 3]
    where, params = [], []
    if fts_terms:
        where.append("archive_docs_fts MATCH ?")
        params.append(" AND ".join('"' + t.replace('"', '""') + '"' for t in fts_terms))
    if clean_ch:
        where.append("channel = ?")
        params.append(clean_ch)
    for st in short_terms:
        where.append("(filename || ' ' || location_label || ' ' || sheet_or_page || ' ' || linked_ref || ' ' || body) LIKE ? ESCAPE '\\'")
        params.append("%" + st.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    params.append(capped * 4)
    sql = ("SELECT channel, source_ref, filename, location_label, norm_path, sheet_or_page, digest, modified_at, linked_ref, body FROM archive_docs_fts"
           + (" WHERE " + " AND ".join(where) if where else "")
           + (" ORDER BY bm25(archive_docs_fts), modified_at DESC LIMIT ?" if fts_terms else " ORDER BY modified_at DESC LIMIT ?"))
    prof_fn = _cap("office.archive.sync_profile", "office_sync_profile")
    rules = getattr(prof_fn() if callable(prof_fn) else None, "exclude_path_rules", ())
    hits, per_doc = [], {}
    with closing(_open_fts_db(db_path)) as conn:
        total_chunks = conn.execute("SELECT count(*) FROM archive_docs_fts").fetchone()[0]
        rows = conn.execute(sql, params).fetchall()
    for r in rows:
        if r["channel"] == "office" and r["norm_path"] and match_excluded_office_path(r["norm_path"], rules):
            continue
        key = (r["channel"], r["source_ref"], r["filename"])
        if per_doc.get(key, 0) >= 2:
            continue
        per_doc[key] = per_doc.get(key, 0) + 1
        hits.append({"channel": r["channel"], "channel_zh": _CHANNEL_ZH.get(r["channel"], r["channel"]), "source_ref": r["source_ref"], "filename": r["filename"], "location": r["location_label"], "sheet_or_page": r["sheet_or_page"], "modified_at": r["modified_at"], "digest_prefix": str(r["digest"] or "")[:12], "linked_ref": r["linked_ref"], "excerpt": _make_excerpt(r["body"], terms)})
        if len(hits) >= capped:
            break
    return {"status": "ok", "query": clean_q, "channel": clean_ch or "all", "count": len(hits), "indexed_chunks": total_chunks, "hits": hits}
