"""Volume identity checks for an external office archive."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fnmatch import fnmatchcase
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path, PurePosixPath, PureWindowsPath
import plistlib
import subprocess


def verify_external_volume_uuid(mount_point: Path, expected_uuid: str) -> None:
    """Verify an external macOS volume UUID when configured, or a writable local directory on Linux."""
    mount_point = Path(mount_point)
    if not mount_point.is_absolute() or not mount_point.is_dir():
        raise ValueError("归档卷或目录不存在")
    if expected_uuid and os.path.isfile("/usr/sbin/diskutil"):
        if not os.path.ismount(mount_point):
            raise ValueError("归档卷未挂载")
        info = plistlib.loads(subprocess.check_output(
            ["/usr/sbin/diskutil", "info", "-plist", str(mount_point)], timeout=8,
        ))
        reported_path = info.get("MountPoint")
        if (
            info.get("Mounted", True) is not True
            or info.get("VolumeUUID") != expected_uuid
            or not reported_path
            or Path(reported_path).resolve(strict=True) != mount_point.resolve(strict=True)
        ):
            raise ValueError("归档卷挂载点或标识不匹配")
        return
    if not os.access(mount_point, os.R_OK | os.W_OK | os.X_OK):
        raise ValueError("归档目录无读写权限")


@dataclass(frozen=True)
class OfficeArchiveSourceSpec:
    code: str
    label: str
    host: str
    inventory_root: str
    task_name: str


@dataclass(frozen=True)
class OfficeArchiveProfile:
    mount: Path
    uuid: str
    root: Path
    sources: tuple[OfficeArchiveSourceSpec, ...]
    tolerance: Decimal
    offline_days: int
    batch_pattern: str
    folders: dict[str, tuple[str, str]]
    resolve_table_batch: Callable | None = None
    reference_only_notes: str = ""
    # 企业的起算日（ISO 日期）：这天以前的老记录只作历史，不比对、不问所有者。空＝不设。
    history_from: str = ""
    exclude_path_rules: tuple[str, ...] = ()
    # 原件不在本机的老归档：每张照片的短指纹 → 整张指纹（算法见 photo_ends）。没有老归档的企业不用给。
    photo_ends: Mapping[str, str] = field(default_factory=dict)


def normalize_office_path(windows_path: str) -> str:
    return re.sub(r"/+", "/", str(windows_path or "").split("#bizhub-history-", 1)[0].strip().replace("\\", "/")).casefold()


# 谁家都不收：微信电脑版输入框的临时图（截图、粘贴图发出去之前的缓存），多是员工个人聊天，发到公司群的那份群消息里本来就有。
# 只挡这一个临时文件夹，从微信另存出来的文件照收。所有者 12-24：“都删，以后也不收”。企业自己的排除规则另写在企业配置里。
DEFAULT_EXCLUDED_PATH_RULES = ("*xwechat_files/*/temp/inputtemp/*",)


def match_excluded_office_path(windows_path: str, rules: tuple[str, ...] = ()) -> str:
    norm, leaf = normalize_office_path(windows_path), PurePosixPath(normalize_office_path(windows_path)).name
    return next((str(r) for r in ((*DEFAULT_EXCLUDED_PATH_RULES, *rules) if norm else ()) if (p := str(r or "").strip().replace("\\", "/").casefold())
                 and (((fnmatchcase(norm, p) or fnmatchcase(leaf, p)) if any(c in p for c in "*?[") else (p in norm)))), "")


def _state_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS receipts (
            digest TEXT PRIMARY KEY, decision TEXT NOT NULL, receipt TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS path_state (source TEXT, norm_path TEXT, windows_path TEXT, digest TEXT, status TEXT,
            retry_pending INTEGER DEFAULT 0, verified_digest TEXT DEFAULT '', excluded_rule TEXT DEFAULT '', updated_at TEXT, PRIMARY KEY(source, norm_path));
        CREATE TABLE IF NOT EXISTS occurrences (
            source TEXT, windows_path TEXT, modified TEXT, size INTEGER,
            digest TEXT NOT NULL, archive_path TEXT NOT NULL,
            PRIMARY KEY(source, windows_path)
        );
        CREATE TABLE IF NOT EXISTS heartbeat (source TEXT PRIMARY KEY, day TEXT NOT NULL);
    """)


async def record_verified_office_baseline(erp, state, profile: OfficeArchiveProfile, paths, *, apply: bool) -> list[dict]:
    """表格的已核版本＝值班台最近一次交“已办结”时挂在待办上的那版原件，以后只比那一版之后变动的行。

    从结案那次取，不看待办现在开没开、文件后来换没换：原来只认“结案后再没换过版”的，天天在改的台账永远没有基线，
    核过的老行每次改动都从头再报（例如一份《入库明细》）。结案后才来的新版没人看过，不算。
    """
    from backend.kernel.runtime.business_year import business_aware

    from .business_evidence_media_service import BusinessEvidenceMediaError, read_evidence_file
    from .office_archive_classification import OFFICE_SYNC_SCOPE, WORKBOOK_SUFFIXES, source_keys

    todos = {r["bizhub_source_key"]: r["name"] for r in await erp.list("ToDo", fields=["name", "bizhub_source_key"], live=True, filters=[
        ["bizhub_source_key", "like", f"{OFFICE_SYNC_SCOPE}:%"]])}
    if not todos:
        return []
    done = {r["reference_name"]: str(r["creation"]) for r in await erp.list("Comment", fields=["reference_name", "creation"], live=True, order_by="creation asc", filters=[
        ["reference_doctype", "=", "ToDo"], ["reference_name", "in", list(todos.values())], ["content", "like", "%值班台结果：已办结：%"]])}
    reviewed = {}
    for f in await erp.list("File", fields=["file_url", "is_private", "content_hash", "attached_to_name", "creation"], live=True, order_by="creation asc", filters=[
            ["attached_to_doctype", "=", "ToDo"], ["attached_to_name", "in", list(done)]]) if done else []:
        if str(f["creation"]) < done[f["attached_to_name"]]:
            reviewed[f["attached_to_name"]] = f
    out, now_iso = [], datetime.now(timezone.utc).isoformat()
    for src, label, wpath, current in paths:
        names = [n for key in source_keys({"label": label, "windows_path": wpath}) if (n := todos.get(key)) in reviewed]
        if not names or PurePosixPath(normalize_office_path(wpath)).suffix not in WORKBOOK_SUFFIXES:
            continue
        name = max(names, key=done.__getitem__)
        ps = state.execute("SELECT verified_digest FROM path_state WHERE source=? AND norm_path=?", (src, normalize_office_path(wpath))).fetchone()
        held = archived_object(profile, ps[0]) if ps and ps[0] else None
        if held and held.is_file() and (hashlib.md5(held.read_bytes(), usedforsecurity=False).hexdigest() == reviewed[name]["content_hash"]
                                        or business_aware(datetime.fromtimestamp(held.stat().st_ctime, timezone.utc)) > business_aware(done[name])):
            continue  # 已记过，或结案后程序又核平了更新的一版
        try:
            content = await read_evidence_file(erp, reviewed[name])
        except BusinessEvidenceMediaError:  # 附件已被删，这张表照常全比，不拖累整轮
            out.append({"digest": reviewed[name]["content_hash"], "windows_path": wpath, "status": "baseline_original_missing"})
            continue
        digest = hashlib.sha256(content).hexdigest()
        if apply and not (obj := archived_object(profile, digest)).is_file():
            obj.parent.mkdir(parents=True, exist_ok=True)
            obj.write_bytes(content)
        state.execute("INSERT INTO path_state VALUES (?,?,?,?,'duty_resolved',0,?,'',?) ON CONFLICT(source,norm_path) DO UPDATE SET verified_digest=excluded.verified_digest, updated_at=excluded.updated_at",
                      (src, normalize_office_path(wpath), wpath, current, digest, now_iso))
        out.append({"digest": digest, "windows_path": wpath, "status": "baseline_recorded"})
    state.commit()
    return out


def archived_object(profile: OfficeArchiveProfile, digest: str) -> Path:
    return profile.root / "archive/objects/sha256" / digest[:2] / digest


# 照片只看大小、开头、结尾就认得出收过没有，不整张搬，员工挪个文件夹不用重搬一遍（#5236）。比的是内容，不看名字、时间。
# 一万四千份原件里，这三样都一样而内容不同的一组也没有。开头结尾缺一不可：同一张重新存过，后面一兆多可以一字不差。
# 表格文档改一格再存，前后常常很像，不走这条。
PHOTO_END = 32 * 1024


def photo_ends(size: int, ends: bytes) -> str:
    return hashlib.sha256(b"%d|" % size + ends).hexdigest()[:32]


def _record_seen_photos(profile, state, legacy, source, transport, rows, moved, apply):
    """收过的照片只记新位置，交回还要整张搬的：没对上、对上不止一张、没读到的都算。"""
    asked = [row for row in rows if PureWindowsPath(row["windows_path"]).suffix.lower() in {".jpg", ".jpeg", ".png"} and int(row["size_bytes"]) > 2 * PHOTO_END]
    seen = set()
    for row, ends in transport.ends(source, asked, PHOTO_END) if asked else ():
        if ends is None:
            continue
        size = int(row["size_bytes"])
        found = {profile.photo_ends.get(key := photo_ends(size, ends))} - {None}
        for digest, in state.execute("SELECT DISTINCT digest FROM occurrences WHERE size=?", (size,)).fetchall():
            if (obj := archived_object(profile, digest)).is_file():
                with obj.open("rb") as handle:
                    head = handle.read(PHOTO_END)
                    handle.seek(-PHOTO_END, os.SEEK_END)
                    if photo_ends(obj.stat().st_size, head + handle.read()) == key:
                        found.add(digest)
        if len(found) != 1:
            continue
        digest, = found
        obj, place = archived_object(profile, digest), profile.root / "archive/files" / source.code / transport.relative(row["windows_path"])
        old = legacy.execute("SELECT object_path FROM office_archive_objects WHERE content_hash=?", (digest,)).fetchone()
        if obj.is_file():
            if apply:
                transport.link(obj, place)
        elif old:
            place = old[0]
        else:
            continue
        state.execute("INSERT OR REPLACE INTO occurrences VALUES (?,?,?,?,?,?)", (source.code, row["windows_path"], row["modified_at"], size, digest, str(place)))
        state.commit()
        seen.add(row["windows_path"])
        if not old:
            moved.append(dict(digest=digest, path=obj, archive_path=str(obj), source_code=source.code, label=source.label, windows_path=row["windows_path"]))
    return [row for row in rows if row["windows_path"] not in seen]


async def _process(items, state, profile, erp, apply, services, *, allow_baseline: bool = True):
    from .office_archive_classification import (
        _PHOTO_SUFFIXES, UNRELATED, WORKBOOK_SUFFIXES, _unread, apply_decision, blank_decision,
        classify, close_todo, file_photo, parse_cached_decision, summarize,
    )

    now_iso, results, work_items, pending = datetime.now(timezone.utc).isoformat(), [], [], {}
    verified_tables = [obj for wpath, digest in state.execute("SELECT windows_path, verified_digest FROM path_state WHERE verified_digest!=''")
                       if PurePosixPath(normalize_office_path(wpath)).suffix in WORKBOOK_SUFFIXES and (obj := archived_object(profile, digest)).is_file()]
    for item in items:
        src_key, norm_path = str(item.get("source_code") or item.get("label") or ""), normalize_office_path(item["windows_path"])
        ps = state.execute("SELECT verified_digest FROM path_state WHERE source=? AND norm_path=?", (src_key, norm_path)).fetchone()
        prev_digest = str(ps[0]) if (allow_baseline and ps and ps[0]) else ""
        if rule := match_excluded_office_path(item["windows_path"], profile.exclude_path_rules):
            await close_todo(erp, item, apply, "这个目录定了不收，不核")
            state.execute("INSERT OR REPLACE INTO path_state VALUES (?,?,?,?,'excluded',0,?,?,?)",
                          (src_key, norm_path, item["windows_path"], item["digest"], prev_digest, rule, now_iso))
            state.commit()
            results.append({"digest": item["digest"], "windows_path": item["windows_path"], "status": "excluded", "matched_rule": rule})
            continue
        prev_obj = archived_object(profile, prev_digest) if prev_digest else None
        enriched = {**item, "_source_key": src_key, "_norm_path": norm_path, "_prev_verified_digest": prev_digest,
                    "_prev_verified_path": prev_obj if (prev_obj and prev_obj.is_file()) else None, "_history_from": profile.history_from,
                    "_last": state.execute("SELECT decision, receipt FROM receipts WHERE digest=?", (prev_digest,)).fetchone(),  # 核过的那一版
                    "_verified_tables": verified_tables, "_rechecks": allow_baseline}
        if prev_digest == item["digest"] or (enriched["_prev_verified_path"] and summarize(enriched).get("zero_business_diff")):
            await close_todo(erp, item, apply, "和核过的那一版内容一样")
            # 只改格式重存的，核过的那一版不挪：结论、差额都记在它名下，挪了下回就对不上号。
            state.execute("INSERT OR REPLACE INTO path_state VALUES (?,?,?,?,'reconciled_matched',0,?,'',?)",
                          (src_key, norm_path, item["windows_path"], item["digest"], prev_digest, now_iso))
            state.commit()
            results.append({"digest": item["digest"], "windows_path": item["windows_path"], "status": "reconciled_matched"})
            continue
        if PurePosixPath(norm_path).suffix in _PHOTO_SUFFIXES:
            work_items.append({**enriched, "_photo": True})
            continue
        cached = state.execute("SELECT decision, receipt FROM receipts WHERE digest=?", (item["digest"],)).fetchone()
        if cached:
            decision, receipt = parse_cached_decision(cached[0]), json.loads(cached[1])
            # 旧回执没记读取状态。取图失败留下的空分类仍待核，第一次重投就重取，不猜提示语。
            if "incomplete" not in receipt and receipt.get("retry_pending"):
                receipt["incomplete"] = decision == blank_decision(item["digest"], "business_voucher_attachment", decision.evidence)
            if not receipt.get("incomplete"):
                enriched["_cached"] = decision
        if "_cached" not in enriched:
            pending.setdefault(item["digest"], enriched)
        work_items.append(enriched)
    decisions, failed, unrelated = {}, set(), set()
    for offset in range(0, len(pending), 6):
        batch = list(pending.values())[offset:offset + 6]
        try:
            decisions.update(await classify(batch, profile, services))
        except Exception as exc:  # noqa: BLE001
            import traceback

            results.append({"status": "batch_failed", "batch_size": len(batch), "digests": [b["digest"] for b in batch],
                            "error": f"{type(exc).__name__}: {str(exc)[:240]}", "traceback": traceback.format_exc(limit=5)})
            failed.update(b["digest"] for b in batch)
    for item in work_items:
        if item["digest"] in failed:
            continue
        try:
            decision = None if item.get("_photo") else item.get("_cached") or decisions[item["digest"]]
            if decision:
                if "_cached" in item:  # 已读全的旧分类只为核单号重抽文字，扫描件抽不出不算读取失败
                    item["summary"] = {k: v for k, v in summarize(item).items() if k != "extract_failed"}
                elif "summary" not in item:  # 同批同一指纹只读一次，别把取图失败覆盖成读过。
                    item["summary"] = {**pending[item["digest"]]["summary"], "path": item["windows_path"]}
                receipt = await apply_decision(erp, decision, item, profile, apply, services)
                if receipt["status"] == "unrelated":
                    decision = blank_decision(item["digest"], "unrelated_private", UNRELATED)
                state.execute("INSERT OR REPLACE INTO receipts VALUES (?,?,?)",
                              (item["digest"], decision.model_dump_json(),
                               json.dumps({**receipt, "incomplete": bool(_unread(item))}, ensure_ascii=False)))
            else:
                receipt = await file_photo(erp, item, profile, apply, services)
            if receipt["status"] == "unrelated":
                unrelated.add(item["digest"])
            new_base = item["digest"] if (allow_baseline and receipt.get("baseline_verified") is True) else item["_prev_verified_digest"]
            state.execute("INSERT OR REPLACE INTO path_state VALUES (?,?,?,?,?,?,?,?,?)",
                          (item["_source_key"], item["_norm_path"], item["windows_path"], item["digest"],
                           str(receipt.get("status") or ""), 1 if receipt.get("retry_pending") else 0, new_base,
                           UNRELATED if item["digest"] in unrelated else "", now_iso))
            state.commit()
            results.append({"digest": item["digest"], "windows_path": item["windows_path"], **({"classification": decision.model_dump()} if decision else {}), **receipt})
        except Exception as exc:  # noqa: BLE001
            import traceback

            results.append({"digest": item["digest"], "status": "item_failed",
                            "error": f"{type(exc).__name__}: {str(exc)[:240]}", "traceback": traceback.format_exc(limit=5)})
    for digest in unrelated if apply else ():  # 与公司业务无关的不留副本，只留指纹、来源路径和结论，内容没变就不再拉
        for alias, in state.execute("SELECT archive_path FROM occurrences WHERE digest=?", (digest,)).fetchall():
            Path(alias).unlink(missing_ok=True)
        archived_object(profile, digest).unlink(missing_ok=True)
    return results


def _readonly(path):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


async def _offline(source, state, profile, erp, apply):
    from .office_archive_classification import todo

    today = date.today()
    last = state.execute("SELECT day FROM heartbeat WHERE source=?", (source.code,)).fetchone()
    first = date.fromisoformat(last[0][:10]) if last and last[0] else today
    state.execute("INSERT OR IGNORE INTO heartbeat VALUES (?,?)", (source.code, first.isoformat()))
    state.commit()
    days = sum((first + timedelta(days=i + 1)).weekday() < 5 for i in range((today - first).days))
    if days > profile.offline_days:
        await todo(erp, ["office-sync:offline:" + source.code], f"{source.label}的设备已有 {days} 个工作日未同步。", apply=apply)
    return {"source": source.code, "status": "offline_skipped"}


def _resolve_archived_item(legacy, state, profile, prefix_or_digest: str) -> dict | None:
    like, labels = f"{prefix_or_digest.lower()}%", {s.code: s.label for s in profile.sources}
    row = state.execute("SELECT digest, source, windows_path FROM occurrences WHERE digest LIKE ? ORDER BY rowid DESC LIMIT 1", (like,)).fetchone()
    if row:
        digest, src_code, label, windows_path = row[0], row[1], labels.get(row[1], row[1]), row[2]
    else:
        lrow = legacy.execute("SELECT content_hash, windows_path, employee_name FROM office_archive_files WHERE content_hash LIKE ? AND is_deleted=0 LIMIT 1", (like,)).fetchone()
        if not lrow:
            return None
        digest, windows_path, label = lrow[0], lrow[1], lrow[2]
        src_code = next((s.code for s in profile.sources if s.label == label), label)
    obj = archived_object(profile, digest)
    if not obj.is_file():
        return None
    with obj.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
            raise ValueError("归档指纹不符")
    return dict(digest=digest, path=obj, archive_path=str(obj), source_code=src_code, label=label, windows_path=windows_path)


async def run_office_archive_sync(profile, transport, erp, *, services, apply=False, digests: tuple[str, ...] = ()):
    """Archive on the verified disk. Preview receipts and fingerprints live only in memory."""
    from .office_archive_classification import _PHOTO_SUFFIXES, todo

    verify_external_volume_uuid(profile.mount, profile.uuid)
    index = (profile.root / "index").resolve(strict=True)
    if not index.is_relative_to(profile.mount.resolve(strict=True)):
        raise ValueError("归档路径或预览模式不正确")
    import fcntl

    fd = os.open(index, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with ExitStack() as stack:
            legacy = stack.enter_context(closing(_readonly(index / "office_files.sqlite")))
            dbfile = index / "office_sync_v2_state.sqlite"
            state = stack.enter_context(closing(sqlite3.connect(dbfile if apply else ":memory:")))
            if not apply and dbfile.exists():
                with closing(_readonly(dbfile)) as existing:
                    existing.backup(state)
            _state_schema(state)
            if digests:
                out, items = [], []
                for token in digests:
                    if (resolved := _resolve_archived_item(legacy, state, profile, token)) is None:
                        out.append({"digest": token, "status": "not_found_in_local_archive"})
                    else:
                        items.append(resolved)
                out.extend(await _process(items, state, profile, erp, apply, services))
                return out
            labels = {s.code: s.label for s in profile.sources}
            results = await record_verified_office_baseline(erp, state, profile, [
                (src, labels.get(src, src), wpath, digest) for src, wpath, digest in state.execute("SELECT source, windows_path, digest FROM occurrences").fetchall()], apply=apply)

            async def take(source, batch):
                if not batch:
                    return
                with transport.fetch(source, batch) as files:
                    work, occurrences = [], []
                    for row, path in files:
                        with path.open("rb") as handle:
                            digest = hashlib.file_digest(handle, "sha256").hexdigest()
                        supplied_hash = row.get("sha256") or row.get("content_hash")
                        if supplied_hash and digest != supplied_hash:
                            raise ValueError("原件与清单指纹不符")
                        if legacy.execute("SELECT 1 FROM office_archive_tombstones WHERE content_hash=? AND revoked_at IS NULL", (digest,)).fetchone():
                            continue
                        obj = archived_object(profile, digest)
                        known = legacy.execute("SELECT 1 FROM office_archive_objects WHERE content_hash=?", (digest,)).fetchone()
                        alias = profile.root / "archive/files" / source.code / transport.relative(row["windows_path"])
                        # 照片和老归档里的指纹一样、原件在老归档盘上的，只记那边的位置，不再存一份：员工挪个文件夹就重存一遍，盘会撑满（#5236）。
                        # 不收的目录里的原件已经删了，不算还在，照存。
                        held = None if obj.is_file() or PureWindowsPath(row["windows_path"]).suffix.lower() not in _PHOTO_SUFFIXES else next((
                            kept for kept, old_path in legacy.execute("SELECT o.object_path, f.windows_path FROM office_archive_objects o JOIN office_archive_files f"
                                                                      " ON f.content_hash=o.content_hash WHERE o.content_hash=? AND f.is_deleted=0", (digest,))
                            if kept != str(obj) and not match_excluded_office_path(old_path, profile.exclude_path_rules)), None)
                        if apply and not held:
                            transport.store(path, obj, digest)
                            transport.link(obj, alias)
                        occurrences.append((source.code, row["windows_path"], row["modified_at"], row["size_bytes"], digest, held or str(alias)))
                        if not known:
                            work.append(dict(digest=digest, path=obj if apply else path, archive_path=str(obj),
                                             source_code=source.code, label=source.label, windows_path=row["windows_path"]))
                    state.executemany("INSERT OR REPLACE INTO occurrences VALUES (?,?,?,?,?,?)", occurrences)
                    state.commit()
                    results.extend(await _process(work, state, profile, erp, apply, services))

            # 每台的表格文档都收完，才轮到照片；照片随时能断，断了这一趟就收尾，剩下的下一趟接着（#5236）。
            photos, moved = [], []
            for source in profile.sources:
                retry, seen = [], set()
                for digest, windows_path in state.execute("SELECT digest, windows_path FROM occurrences WHERE source=?", (source.code,)).fetchall():
                    if (npath := normalize_office_path(windows_path)) in seen:
                        continue
                    seen.add(npath)
                    ps = state.execute("SELECT digest, retry_pending, excluded_rule FROM path_state WHERE source=? AND norm_path=?", (source.code, npath)).fetchone()
                    if match_excluded_office_path(windows_path, profile.exclude_path_rules):
                        if not ps or not ps[2]:
                            retry.append(dict(digest=digest, path=profile.root, archive_path="", source_code=source.code, label=source.label, windows_path=windows_path))
                        continue
                    has_old = state.execute("SELECT 1 FROM receipts WHERE digest=?", (digest,)).fetchone() or legacy.execute("SELECT 1 FROM office_archive_objects WHERE content_hash=?", (digest,)).fetchone()
                    obj = archived_object(profile, digest)
                    if obj.is_file() and ((ps and (ps[0] != digest or int(ps[1]) == 1)) or (not ps and not has_old)):
                        retry.append(dict(digest=digest, path=obj, archive_path=str(obj), source_code=source.code, label=source.label, windows_path=windows_path))
                results.extend(await _process(retry, state, profile, erp, apply, services))
                try:
                    manifest = transport.manifest(source)
                except SourceOffline:
                    results.append(await _offline(source, state, profile, erp, apply))
                    continue
                fresh = []
                for row in transport.changed(legacy, manifest):
                    supplied_hash = row.get("sha256") or row.get("content_hash")
                    if supplied_hash and legacy.execute("SELECT 1 FROM office_archive_objects WHERE content_hash=?", (supplied_hash,)).fetchone():
                        continue
                    obj_ex = archived_object(profile, supplied_hash) if supplied_hash else None
                    if obj_ex and obj_ex.is_file() and not state.execute(
                        "SELECT 1 FROM occurrences WHERE source=? AND windows_path=? AND modified=? AND size=? AND digest=?",
                        (source.code, row["windows_path"], row["modified_at"], row["size_bytes"], supplied_hash),
                    ).fetchone():
                        alias = profile.root / "archive/files" / source.code / transport.relative(row["windows_path"])
                        if apply:
                            transport.link(obj_ex, alias)
                        state.execute("INSERT OR REPLACE INTO occurrences VALUES (?,?,?,?,?,?)",
                                      (source.code, row["windows_path"], row["modified_at"], row["size_bytes"], supplied_hash, str(alias)))
                        state.commit()
                        results.extend(await _process([dict(digest=supplied_hash, path=obj_ex, archive_path=str(obj_ex),
                                                            source_code=source.code, label=source.label, windows_path=row["windows_path"])],
                                                      state, profile, erp, apply, services))
                    elif not state.execute("SELECT 1 FROM occurrences WHERE source=? AND windows_path=? AND modified=? AND size=?",
                                           (source.code, row["windows_path"], row["modified_at"], row["size_bytes"])).fetchone():
                        fresh.append(row)
                batches = transport.batches(fresh, lambda rows, source=source: _record_seen_photos(profile, state, legacy, source, transport, rows, moved, apply))
                await take(source, next(batches))
                photos.append((source, batches))
                await todo(erp, ["office-sync:offline:" + source.code], "", close="设备恢复同步了", apply=apply)
                state.execute("INSERT OR REPLACE INTO heartbeat VALUES (?,?)", (source.code, date.today().isoformat()))
                state.commit()
                results.append({"source": source.code, "status": "synced", "changed": len(fresh), "limit_mb": transport.max_file_bytes >> 20,
                                "too_large": [f"{source.label}的 {PureWindowsPath(row['windows_path']).name}（{int(row['size_bytes']) >> 20} MB）" for row in transport.too_large]})
            try:
                for source, batches in photos:
                    for batch in batches:
                        await take(source, batch)
            except (SourceOffline, TimeoutError) as why:  # 断线照旧算出错；只是到了时限不算
                results.append({"status": "batch_failed" if isinstance(why, SourceOffline) else "photos_next_time", "error": str(why)})
            results.extend(await _process(moved, state, profile, erp, apply, services))
            if apply:
                try:
                    from .archive_search_service import refresh_archive_search_index

                    await refresh_archive_search_index(budget_seconds=25.0)
                except Exception:  # noqa: BLE001
                    pass
            return results
    finally:
        os.close(fd)


_TEMP_PREFIXES = (".syncthing.", ".stfolder", ".stversions", ".stignore", "~$", "._")
_TEMP_SUFFIXES = (".partial", ".tmp", ".temp", ".crdownload", ".part")
_TEMP_EXACT = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


def is_ignored_sync_temp_file(path: Path) -> bool:
    from .source_file_service import SUPPORTED_EXTENSIONS

    name, lower = path.name, path.name.lower()
    if not name or lower in _TEMP_EXACT or name.startswith("."):
        return True
    if any(name.startswith(p) or lower.startswith(p) for p in _TEMP_PREFIXES) or any(lower.endswith(s) for s in _TEMP_SUFFIXES):
        return True
    return path.suffix.lower() not in SUPPORTED_EXTENSIONS


class FolderInboxTransport:
    """标准办公文件夹插座：严格区分只读持续同步镜像目录（office-mirror）与一次性投递暂存目录（office-drop）。"""

    def __init__(self, *, mirror_root: Path, drop_root: Path, state_db: Path) -> None:
        self.mirror_root, self.drop_root, self.state_db = Path(mirror_root), Path(drop_root), Path(state_db)

    async def scan_mirror(self, profile: OfficeArchiveProfile, erp, *, services, apply: bool = True) -> list[dict]:
        if not self.mirror_root.is_dir():
            return []
        self.state_db.parent.mkdir(parents=True, exist_ok=True)
        work = []
        for src in sorted(p for p in self.mirror_root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            for fp in sorted(src.rglob("*")):
                if not fp.is_file() or fp.is_symlink() or is_ignored_sync_temp_file(fp):
                    continue
                if any(part.startswith(".") for part in fp.relative_to(src).parts[:-1]):
                    continue
                with fp.open("rb") as fh:
                    digest = hashlib.file_digest(fh, "sha256").hexdigest()
                work.append({"digest": digest, "path": fp, "archive_path": str(fp), "label": src.name, "windows_path": str(fp.relative_to(src))})
        if not work:
            return []
        with closing(sqlite3.connect(self.state_db if apply else ":memory:")) as state:
            _state_schema(state)
            recorded = await record_verified_office_baseline(erp, state, profile, [(w["label"], w["label"], w["windows_path"], w["digest"]) for w in work], apply=apply)
            return [*recorded, *await _process(work, state, profile, erp, apply, services)]

    async def ingest_drop_batch(self, files: list[tuple[str, bytes]], profile: OfficeArchiveProfile, erp, *, services, label: str = "网页投递") -> list[dict]:
        import shutil
        import uuid

        self.drop_root.mkdir(parents=True, exist_ok=True)
        self.state_db.parent.mkdir(parents=True, exist_ok=True)
        batch_dir = self.drop_root / f"drop-{uuid.uuid4().hex[:12]}"
        batch_dir.mkdir(parents=True, exist_ok=True)
        work, results = [], []
        try:
            for idx, (raw_name, content) in enumerate(files):
                clean_rel = "/".join(p for p in Path(str(raw_name or f"file-{idx}")).parts if p not in ("", ".", "..", "/"))
                slot_dir = batch_dir / f"{idx:03d}"
                target = slot_dir / (Path(clean_rel).name or f"file-{idx}")
                if is_ignored_sync_temp_file(target) or not content:
                    continue
                slot_dir.mkdir(parents=True, exist_ok=True)
                tmp = target.with_suffix(target.suffix + ".partial")
                tmp.write_bytes(content)
                tmp.replace(target)
                work.append({"digest": hashlib.sha256(content).hexdigest(), "path": target, "archive_path": str(target),
                             "label": label, "windows_path": clean_rel or target.name})
            if not work:
                return []
            with closing(sqlite3.connect(self.state_db)) as state:
                _state_schema(state)
                results = await _process(work, state, profile, erp, True, services, allow_baseline=False)
                return results
        finally:
            # 失败件可能只剩这一份，不能随同批成功件清掉。
            done = {row["digest"] for row in results if row.get("digest") and row["status"] != "item_failed"}
            for item in work:
                pending = self.drop_root / item["digest"]
                if item["digest"] in done:
                    pending.unlink(missing_ok=True)
                elif item["path"].exists():
                    item["path"].replace(pending)
            shutil.rmtree(batch_dir, ignore_errors=True)


class SourceOffline(Exception):
    """The configured source cannot currently produce an interactive inventory."""
