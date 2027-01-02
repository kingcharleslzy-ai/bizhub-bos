"""Summarize archived originals and reconcile their structured evidence with native documents."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
import difflib
from functools import lru_cache
import hashlib
from html import escape, unescape
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import quote, unquote

from lxml import html
from pydantic import BaseModel, ConfigDict

from backend.architecture.profile_registry import RuntimeRegistryError, get_runtime_registry
from backend.config import settings
from backend.kernel.runtime.public import batch_label, business_now, canonical_waybill, compact_crystal_text

from .business_evidence_media_service import document_original_files, read_evidence_file
from .source_file_service import DOCUMENT_EXTENSIONS, MAX_IMAGE_PIXELS, PDF_WINDOW_MAX_PAGES, office_to_pdf, read_source_file, textless
from .workbook_preview_service import load_workbook_sheets

OFFICE_SYNC_SCOPE = "office-sync"
# 原件指纹只给程序认（关单核同一原件、推进核平基线），写在待办说明隐藏标记里（存完整 64 位指纹，兼容老 12 位）。
_FINGERPRINT_RE = re.compile(r'(?:原件指纹\s*|data-bizhub-office-digest=")([0-9a-f]{12,64})')
_DIGEST_MARK = '<p data-bizhub-office-digest="{}"></p>'
# 员工电脑上的个人目录前缀（Users/<账号>/Desktop）不进待办正文，只留业务目录名。
_PROFILE_DIRS = {"desktop", "桌面", "documents", "文档", "downloads", "下载"}
_PHOTO_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".heic", ".bmp"})
WORKBOOK_SUFFIXES = frozenset({".xls", ".xlsx", ".xlsm"})
# 看过、明确是私人内容的只留这句结论，内容不写进待办、日志和判定记录。
UNRELATED = "与公司业务无关"
# WPS 右键“新建 XLS 工作表”放下的那份自带模板。每次只有文件头里 8 个字节的建档时间不同，去掉后整份一字不差才算空。
# 为什么只认这一份：漏掉有内容的比多开一条待办严重，没读到字的别的表可能有图、批注、公式，一律照旧开（#5335）。
_BLANK_XLS = "ca218f9eac891108e91d7aa9dc2fcf856358e3f280b486cfa4304f5f54306753"
BLANK = "刚新建的空表，没有内容，只归档"


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fingerprint: str
    category: Literal["statement_reconciliation", "internal_inventory_ledger", "business_voucher_attachment", "batch_item_photo", "general_office_reference", "unrelated_private"]
    evidence: str
    direction: Literal["customer", "supplier", "subcontract", "unknown"]
    party: str | None
    start: str | None
    end: str | None
    amount: str | None
    amount_basis: Literal["period_total", "unpaid_balance"] | None
    quantity: str | None
    doctype: str | None
    reference: str | None
    references: list[str]
    delivery_before_document_date: bool


def parse_cached_decision(raw_json: str) -> Decision:
    stored = {k: v for k, v in json.loads(raw_json).items() if k in Decision.model_fields}
    return Decision.model_validate({"amount_basis": None, "references": [], "delivery_before_document_date": False, **stored})


class Decisions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[Decision]


_PDF_MAX_RENDER_EDGE = 2200
_PDF_PNG_MAX_BYTES = 1_500_000
# 每份原件去空行整理后一次交给模型的字数上限（一批最多 6 份）。为什么（总蓝图第一期，事项 #419）：以前只读 PDF 前两页、
# 表格前 15 行后 5 行、正文前 4000 字，长对账单中间的明细和结转读不到就出了错差额；改成整份一次读全，
# 不分段多次问再合并金额（明细和合计会重复相加）。超过上限的只交前面这些字，标“未全读”落关注，不据片段出确定差额。
_OFFICE_READ_MAX_CHARS = 24_000


def blank_decision(digest: str, category: str, evidence: str) -> Decision:
    return Decision(fingerprint=digest, category=category, evidence=evidence, direction="unknown", party=None, start=None, end=None,
                    amount=None, amount_basis=None, quantity=None, doctype=None, reference=None, references=[],
                    delivery_before_document_date=False)


def _erp_client():
    cls = get_runtime_registry().resolve_capability("platform.operations.composition", "ErpClient")
    return cls.from_settings()


def _to_white_rgb(image):
    from PIL import Image

    if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    return image.convert("RGB") if image.mode != "RGB" else image.copy()


def _save_bounded_page_image(image, target_stem: Path) -> Path | None:
    from PIL import Image

    if image.width <= 0 or image.height <= 0 or image.width * image.height > MAX_IMAGE_PIXELS:
        return None
    rgb = _to_white_rgb(image)
    if max(rgb.size) > _PDF_MAX_RENDER_EDGE:
        rgb.thumbnail((_PDF_MAX_RENDER_EDGE, _PDF_MAX_RENDER_EDGE), Image.Resampling.LANCZOS)
    png_path = target_stem.with_suffix(".png")
    rgb.save(png_path, format="PNG", optimize=True)
    if png_path.stat().st_size <= _PDF_PNG_MAX_BYTES:
        return png_path
    jpg_path = target_stem.with_suffix(".jpg")
    rgb.save(jpg_path, format="JPEG", quality=88, optimize=True)
    png_path.unlink(missing_ok=True)
    return jpg_path


def _pdftoppm_executable() -> str | None:
    found = shutil.which("pdftoppm")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/pdftoppm", "/usr/local/bin/pdftoppm", "/usr/bin/pdftoppm"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def scanned_page_images(
    path: Path, output_dir: Path, *, meta: Mapping[str, Any], first_page: int = 1, max_pages: int = PDF_WINDOW_MAX_PAGES,
) -> tuple[list[tuple[int, Path]], list[int]]:
    """没有文字的页当图片看，和群里发来的照片走同一条路：读单员、记账员、办公归档都从这里取页面图。

    哪几页没字由读原件的共用入口判好（``meta`` 就是它交回的那份）；Word、幻灯整份没字的先转成 PDF。返回（页码和图、没看到的页）：
    一次最多 ``max_pages`` 页，多出来的和取不出图的都列进没看到的页，由调用方照实说，不装作全看了。
    为什么收成一处：读单员、归档早就会看，记账员那把工具没接上，12-26 一份整页扫描的合同他只读到空白，转了开发（#5028）。"""
    wanted = [int(page) for page in meta.get("scanned_pages") or ()]
    with tempfile.TemporaryDirectory(prefix="source-pages-") as tmp:
        if meta.get("textless"):
            from pypdf import PdfReader

            pdf = office_to_pdf(path, Path(str(meta.get("filename") or path.name)).suffix.casefold(), Path(tmp))
            if pdf is None:
                return [], [1]
            path, wanted = pdf, list(range(1, len(PdfReader(pdf).pages) + 1))
        wanted = [page for page in wanted if page >= first_page]
        if not wanted:
            return [], []
        images = _render_pdf_pages(path, output_dir, first=wanted[0], last=min(wanted[-1], wanted[0] + max_pages - 1))
    shown = [(page, images[page]) for page in wanted if page in images]
    return shown, [page for page in wanted if page not in images]


def _render_pdf_pages(path: Path, output_dir: Path, *, first: int, last: int) -> dict[int, Path]:
    """出图只走 pdftoppm 一条路，跑后台的机器和镜像都装了（#5032）。画不出来的页不在返回里，由调用方照实说没看到。"""
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    output_dir.mkdir(parents=True, exist_ok=True)
    converter, saved = _pdftoppm_executable(), {}
    if converter is None:
        return saved
    try:
        subprocess.run(
            [converter, "-png", "-r", "180", "-f", str(first), "-l", str(last), str(path), str(output_dir / "raw")],
            capture_output=True, check=True, timeout=40,
        )
        for raw_file in sorted(output_dir.glob("raw-*.png")):
            idx = int(raw_file.stem.rpartition("-")[2])
            with Image.open(raw_file) as im:
                out = _save_bounded_page_image(im, output_dir / f"page_{idx}")
            raw_file.unlink(missing_ok=True)
            if out is not None:
                saved[idx] = out
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return saved


def _compact_text(text: str) -> str:
    """去空行、去行内多余空白，整份原样保留顺序。"""
    return "\n".join(line for line in (" ".join(raw.split()) for raw in str(text or "").splitlines()) if line)


def _cell(value: Any) -> str:
    if hasattr(value, "hour") and hasattr(value, "date") and not (value.hour or value.minute or value.second):
        return value.date().isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value if value is not None else "").split())


def _parse_any_date(val: Any, default_year: int | None = None) -> str:
    if isinstance(val, (datetime, date)):
        return (val.date() if isinstance(val, datetime) else val).isoformat()
    m = re.fullmatch(r"(?:(20\d{2}|\d{2})[.年/-])?(\d{1,2})[.月/-](\d{1,2})日?", str(val or "").strip().split("T")[0].split(" ")[0])
    yr = ((int(m[1]) + (2000 if len(m[1]) == 2 else 0)) if m[1] else int(default_year or 0)) if (m and (m[1] or default_year)) else 0
    try:
        return date(yr, int(m[2]), int(m[3])).isoformat() if m and 2000 <= yr <= 2100 else ""
    except ValueError:
        return ""


def _parse_decimal(val: Any) -> Decimal | None:
    s = "" if (val is None or isinstance(val, bool)) else (str(val) if isinstance(val, (int, float, Decimal)) else re.sub(r"[,，\s￥¥元克gG片块只个]", "", str(val).strip()))
    try:
        d = Decimal(s) if s and (isinstance(val, (int, float, Decimal)) or re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s)) else None
        return d if d is not None and d.is_finite() else None
    except ArithmeticError:
        return None


def _is_pre_history_sheet(name: str, rows: list[list[Any]], history_from: str) -> bool:
    y4 = [int(y) for y in re.findall(r"(?<!\d)20\d{2}(?!\d)", name)] if (history_from and history_from[:4].isdigit() and rows) else []
    return bool(y4) and all(y < int(history_from[:4]) for y in y4)


_HDR_WORDS = ("日期", "时间", "规格", "型号", "名称", "品名", "数量", "重量", "单价", "金额", "货款", "收款", "付款", "欠款", "未付", "余额", "单号", "批号", "摘要", "备注", "序号", "单位", "date", "item", "qty", "price", "amount", "paid", "balance", "total")


def _hdr_cell(s: str) -> bool:
    return bool(s) and len(s) <= 24 and _parse_decimal(s) is None and not _parse_any_date(s) and not re.search(r"\d[*×xX+-]\d|^[A-Za-z]+\d+-\d+", s) and bool(re.search(r"[\u4e00-\u9fffA-Za-z]", s))


def _parse_sheet(rows: list[list[Any]], merges: list[tuple[int, int, int, int]]) -> list[tuple[int, str, tuple[str, ...] | None, Any]]:
    """展开合并表头（两行表头合成“大栏·小栏”），未命名活动列记“列N”，未认出表头的行保留空位。"""
    grid = [[_cell(v) for v in r] for r in rows]
    used = {c for r in grid for c, v in enumerate(r) if v}
    width = max(used, default=-1) + 1
    if not width:
        return []
    grid = [r[:width] + [""] * max(0, width - len(r)) for r in grid]

    def hfill(idx: int, cells: list[str]) -> list[str]:
        out = list(cells)
        for r0, r1, c0, c1 in merges if sum(bool(x) for x in cells) > 1 else ():
            if r0 <= idx < r1 and c1 - c0 > 1 and c0 < width and out[c0]:
                out[c0:min(c1, width)] = [out[c] or out[c0] for c in range(c0, min(c1, width))]
        return out

    def dedup(names: list[str]) -> tuple[str, ...]:
        seen: dict[str, int] = {}
        filled = [n or (f"列{c + 1}" if c in used else "") for c, n in enumerate(names)]
        return tuple("" if not n else (n if (seen.__setitem__(n, seen.get(n, 0) + 1) or seen[n]) == 1 else f"{n}({seen[n]})") for n in filled)

    out, hdrs, i = [], None, 0
    while i < len(grid):
        row = grid[i]
        if not (ne := [c for c in row if c]):
            i += 1
            continue
        if len(ne) >= 3 and all(_hdr_cell(c) for c in ne) and (not hdrs or sum(c in hdrs or any(w in c.casefold() for w in _HDR_WORDS) for c in ne) >= 2):
            r0, top, nxt = i + 1, hfill(i, row), grid[i + 1] if i + 1 < len(grid) else None
            nne = [c for c in nxt if c] if nxt else []
            if nxt and nne and nxt != row and all(_hdr_cell(c) for c in nne) and (
                any(r <= i < r1 and ((r == i and r1 == i + 2 and c1 == c0 + 1 and c0 < width and _hdr_cell(row[c0]))
                                     or (c1 - c0 > 1 and sum(bool(nxt[c]) for c in range(c0, min(c1, width))) >= 2)) for r, r1, c0, c1 in merges)
                or (len(nne) >= 2 and any(row[c] and not nxt[c] for c in range(width)) and any(nxt[c] and not row[c] and c > 0 and top[c - 1] for c in range(width)))
            ):
                sub, ff = hfill(i + 1, nxt), list(top)
                for c in range(1, width):
                    ff[c] = ff[c] or (ff[c - 1] if sub[c] else "")
                hdrs, i = dedup([f"{p}·{s}" if p and s and s != p else (p or s) for p, s in zip(ff, sub)]), i + 1
            else:
                hdrs = dedup(top)
            out.append((r0, "header", hdrs, tuple(h for h in hdrs if h)))
        elif hdrs:
            out.append((i + 1, "data", hdrs, {h: row[c] for c, h in enumerate(hdrs) if h and row[c]}))
        else:
            out.append((i + 1, "raw", None, tuple(row[:max(k for k, x in enumerate(row, 1) if x)])))
        i += 1
    return out


def _col_role(name: str) -> str:
    n = re.sub(r"\(\d+\)$", "", name).replace(" ", "")
    if any(w in n for w in ("日期", "时间", "预付", "单价", "备注", "退货", "税额", "未税", "不含税")) or ("明细" in n and "·" not in n):
        return ""
    if any(w in n for w in ("欠款", "未付", "未收", "余额", "结余")):
        return "unpaid"
    return "invoice" if "开票" in n else ("paid" if any(w in n for w in ("收款", "已收", "回款", "已付", "付款")) else ("goods" if any(w in n for w in ("货款", "应收", "应付", "金额", "总价")) else ""))


def _section_totals(items: list) -> list[tuple[Any, dict[str, str]]]:
    sections: list[tuple[tuple[str, ...], list]] = []
    for it in items:
        (sections.append((it[2], [])) if it[1] == "header" else sections[-1][1].append(it) if it[1] == "data" and sections else None)
    out = []
    for hdrs, drows in sections:
        roles = {h: _col_role(h) for h in hdrs if h}
        for it in reversed(drows):
            if any(_parse_decimal(it[3].get(c)) is not None for c, r in roles.items() if r in ("goods", "paid", "unpaid")):
                if (not any(_parse_any_date(v) for v in it[3].values()) and not any(any(w in k for w in ("单价", "规格", "型号", "品名", "产品")) for k in it[3])
                    and all(any(w in v for w in ("合计", "总计", "小计", "累计")) for k, v in it[3].items() if roles.get(k, "") not in ("goods", "paid", "unpaid", "invoice") and _parse_decimal(v) is None)):
                    out.append((it, roles))
                break
    return out


def _workbook_unpaid_expected(path: Path, history_from: str = "") -> set[Decimal]:
    """有欠款栏的表按合计行核验欠款：等于欠款各栏之和或“货款减收款”即算读准，两样都对不上才标没读准。"""
    merges: dict[str, list[tuple[int, int, int, int]]] = {}
    sheets, _ = load_workbook_sheets(path, merges=merges)
    expected: set[Decimal] = set()
    for name, rows in sheets.items():
        if _is_pre_history_sheet(name, rows, history_from):
            continue
        u_vals, gp_vals = [], []
        for it, roles in _section_totals(_parse_sheet(rows, merges.get(name, []))):
            if not (u := [h for h, r in roles.items() if r == "unpaid"]):
                continue
            csum = lambda cols, d=it[3]: sum((_parse_decimal(d.get(c)) or Decimal(0) for c in cols), Decimal(0))  # noqa: E731
            if any(_parse_decimal(it[3].get(c)) is not None for c in u):
                u_vals.append(csum(u))
            g, p = [h for h, r in roles.items() if r == "goods"], [h for h, r in roles.items() if r == "paid"]
            if g and p and any(_parse_decimal(it[3].get(c)) is not None for c in g):
                gp_vals.append(csum(g) - csum(p))
        expected.update(v for vals in (u_vals, gp_vals) if vals for v in (*vals, sum(vals, Decimal(0))))
    return expected


def _fmt_row(item: tuple[int, str, tuple[str, ...] | None, Any], *, show_empty: bool = True, tab: bool = False) -> str:
    rnum, kind, hdrs, data = item
    if kind == "header":
        return "\t".join(data) if tab else "[表头] " + " | ".join(data)
    if kind != "data" or not hdrs:
        return "\t".join(data)
    if tab:
        vals = [data.get(h, "") for h in hdrs if h]
        return "\t".join(vals[:max((k for k, v in enumerate(vals, 1) if v), default=0)])
    return f"行{rnum}: " + " | ".join(f"{h}={data.get(h, '')}" for h in hdrs if h and (show_empty or h in data))


def _diff_sheet(p_items: list, c_items: list) -> list[str]:
    """按行＋栏名做单元格级差分：插列或改单栏只报真变动的栏和格，不整表重报。"""
    sig = lambda it: (it[1], tuple(sorted(it[3].items())) if it[1] == "data" else it[3])  # noqa: E731
    p_sigs, c_sigs = [sig(x) for x in p_items], [sig(x) for x in c_items]
    if p_sigs == c_sigs:
        return []
    hunks: list[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=p_sigs, b=c_sigs, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        old_b, new_b = p_items[i1:i2], c_items[j1:j2]
        if tag == "replace" and len(old_b) == len(new_b):
            for o, n in zip(old_b, new_b):
                if o[1] == n[1] == "header":
                    add, rem = [h for h in n[3] if h not in o[3]], [h for h in o[3] if h not in n[3]]
                    hunks.extend([f"[新增栏 行{n[0]}] {'、'.join(add)}"] * bool(add) + [f"[删除栏 原行{o[0]}] {'、'.join(rem)}"] * bool(rem) or [f"[修改 行{n[0]}] 调整列顺序"])
                elif o[1] == n[1] == "data":
                    keys = list(dict.fromkeys([*(h for h in (n[2] or ()) if h), *o[3], *n[3]]))
                    if chg := [f"{k}: {o[3].get(k, '空')} → {n[3].get(k, '空')}" for k in keys if o[3].get(k) != n[3].get(k)]:
                        hunks.append(f"[修改 行{n[0]}] " + "；".join(chg))
                else:
                    hunks.extend([f"[删除 原行{o[0]}] " + _fmt_row(o, show_empty=False), f"[新增 行{n[0]}] " + _fmt_row(n, show_empty=False)])
        else:
            hunks.extend([f"[删除 原行{o[0]}] " + _fmt_row(o, show_empty=False) for o in old_b]
                         + [f"[新增 行{n[0]}] " + _fmt_row(n, show_empty=False) for n in new_b])
    return hunks


def _xlsx_formulas(path: Path, sheets: dict[str, list[list[Any]]]) -> tuple[dict[str, dict[tuple[int, int], str]], bool]:
    if not path.is_file() or path.open("rb").read(4) != b"PK\x03\x04":
        return {}, False
    from io import BytesIO
    from openpyxl import load_workbook
    out, unv = {}, False
    with closing(load_workbook(BytesIO(path.read_bytes()), read_only=True, data_only=False, keep_links=False)) as wb:
        for ws in wb.worksheets:
            cr, fm = sheets.get(ws.title) or [], {(r, c): v for r, row in enumerate(ws.iter_rows(values_only=True), 1) for c, v in enumerate(row, 1) if isinstance(v, str) and v.startswith("=")}
            if fm:
                out[ws.title], unv = fm, (unv or any((cr[r - 1][c - 1] if r <= len(cr) and c <= len(cr[r - 1]) else None) in (None, "") for r, c in fm))
    return out, unv


def _summarize_workbook(path: Path, *, prev_path: Path | None = None, history_from: str = "") -> tuple[str, str, bool, bool]:
    """生成喂给分类模型的带栏名表格或相对已核平基线的单元格级差分；程序核账另读全表。"""
    merges: dict[str, list[tuple[int, int, int, int]]] = {}
    sheets, _ = load_workbook_sheets(path, merges=merges)
    formulas, unv = _xlsx_formulas(path, sheets)
    parsed, folded = {}, []
    for name, rows in sheets.items():
        if not (items := _parse_sheet(rows, merges.get(name, []))):
            continue
        if _is_pre_history_sheet(name, rows, history_from):
            folded.append(f"【{name}】历史页签（早于 {history_from}，共 {len(items)} 行已略）")
        else:
            parsed[name] = items
    full = ""
    for show_empty, tab in ((True, False), (False, False), (False, True)):
        blocks = [f"【{n}】\n" + "\n".join(_fmt_row(it, show_empty=show_empty or i >= len(its) - 3, tab=tab) for i, it in enumerate(its)) for n, its in parsed.items()]
        full = "\n".join([*folded, *blocks]).strip()
        if len(full) <= _OFFICE_READ_MAX_CHARS:
            break
    if prev_path is not None and prev_path.is_file():
        try:
            p_merges: dict[str, list[tuple[int, int, int, int]]] = {}
            p_sheets, _ = load_workbook_sheets(prev_path, merges=p_merges)
            p_formulas, _ = _xlsx_formulas(prev_path, p_sheets)
            diffs, changed = [], False
            for name, c_items in parsed.items():
                if name not in p_sheets:
                    changed = True
                    diffs.append(lambda tab, n=name, its=c_items: f"【新增页签 {n}】\n" + "\n".join(f"[+行{it[0]}] " + _fmt_row(it, show_empty=False, tab=tab) for it in its))
                    continue
                hunks = _diff_sheet(_parse_sheet(p_sheets[name], p_merges.get(name, [])), c_items)
                if not hunks and formulas.get(name, {}) == p_formulas.get(name, {}):
                    diffs.append(lambda tab, n=name, its=c_items[:2]: f"【没改的页签 {n}】\n" + "\n".join(_fmt_row(it, show_empty=False, tab=tab) for it in its))  # 几家共用一张表，只改一页时也看得出是几家
                    continue
                changed = True
                hs = hunks or ["[公式变更] 公式已变但缓存未刷新"]
                diffs.append(lambda tab, n=name, its=c_items, hs=hs: f"【页签 {n} 增量变更（共 {len(its)} 行）】\n" + "\n".join(dict.fromkeys([
                    *(f"[表头 行{it[0]}] " + _fmt_row(it, show_empty=False, tab=tab) for it in its[:3]), *hs,
                    *(f"[表尾 行{it[0]}] " + _fmt_row(it, show_empty=not tab, tab=tab) for it in (*[t for t, _ in _section_totals(its)], *its[-3:]))])))
            for rm, p_rows in p_sheets.items():
                if rm not in parsed and _parse_sheet(p_rows, p_merges.get(rm, [])) and not _is_pre_history_sheet(rm, p_rows, history_from):
                    changed = True
                    diffs.append(f"【删除或清空的页签 {rm}】")  # 清空的以前当成没变，还没核清的待办也跟着关了（#5335）
            if not changed and not unv:
                return full[:_OFFICE_READ_MAX_CHARS], "", True, False
            if changed:
                for tab_new in (False, True):
                    dt = "\n".join([*folded, *(b(tab_new) if callable(b) else b for b in diffs)]).strip()
                    if len(dt) <= _OFFICE_READ_MAX_CHARS:
                        break
                return dt[:_OFFICE_READ_MAX_CHARS], ("" if len(dt) <= _OFFICE_READ_MAX_CHARS else f"增量变更达 {len(dt)} 字，超过上限 {_OFFICE_READ_MAX_CHARS} 字"), False, unv
        except Exception:  # noqa: BLE001
            pass
    return full[:_OFFICE_READ_MAX_CHARS], (f"整理后 {len(full)} 字，超过单次上限 {_OFFICE_READ_MAX_CHARS} 字，只读了前面部分" if len(full) > _OFFICE_READ_MAX_CHARS else ""), False, unv


def _read_pdf(path: Path, filename: str) -> tuple[str, dict[str, Any]]:
    """整份 PDF 按解析器允许的页窗逐窗读文字再接起来（只是读，交模型仍是一次）；扫描页没文字由附图兜底。"""
    texts, meta, start = [], {}, 1
    while True:
        body, part = read_source_file(path, filename=filename, page_start=start,
                                      page_end=start + PDF_WINDOW_MAX_PAGES - 1)
        texts.append(body)
        meta = {**part, **{key: [*meta.get(key, ()), *part.get(key, ())]
                           for key in ("scanned_pages", "unavailable_pages")}}
        count = int(part.get("page_count") or 0)
        start += PDF_WINDOW_MAX_PAGES
        if part.get("preview_error") or start > count:
            return "\n".join(texts), meta


def _why_unread(why: Any) -> str:
    """没读到的原因写进待办给人看：本来就是中文的照放，程序代号和英文报错换成一句中文，原样只进日志（#5335）。"""
    text = str(why)
    if re.search(r"[\u4e00-\u9fff]", text) and not re.search(r"[a-z]+[_:]", text):
        return text
    logging.getLogger(__name__).warning("办公文件没读出来：%s %s", type(why).__name__, text[:200])
    return "文件打不开，或读不出内容"


def summarize(item, *, visual_dir: Path | None = None):
    path, filename = Path(item["path"]), PureWindowsPath(item["windows_path"]).name
    suffix, excerpt, visual_paths, extract_failed = Path(filename).suffix.lower(), "", [], ""
    unread, zero_diff, unv, blank = "", False, False, False
    try:
        if suffix in WORKBOOK_SUFFIXES and hashlib.sha256((raw := path.read_bytes())[:1132] + raw[1140:]).hexdigest() == _BLANK_XLS:
            blank = True
        elif suffix in WORKBOOK_SUFFIXES:
            try:
                excerpt, unread, zero_diff, unv = _summarize_workbook(
                    path, prev_path=item.get("_prev_verified_path"), history_from=str(item.get("_history_from") or ""),
                )
                if not excerpt:
                    extract_failed = "表里没读到字，可能是空表，也可能有图、批注或没算出数的公式"
            except Exception:
                body, _ = read_source_file(path, filename=filename)
                excerpt = _compact_text(body)
                extract_failed = "" if excerpt else "表里没读到字"
        elif suffix in DOCUMENT_EXTENSIONS:
            body, meta = _read_pdf(path, filename) if suffix == ".pdf" else read_source_file(path, filename=filename)
            # 有文字表头不代表后面的扫描页也读到了。漏页仍交待核，不能当空表关掉。
            unseen = []
            if visual_dir is not None and (meta.get("scanned_pages") or meta.get("textless")):
                visual_paths, unseen = scanned_page_images(path, visual_dir, meta=meta)
            missing = [*meta.get("unavailable_pages", ()), *unseen]
            unread = _why_unread(meta["preview_error"]) if meta.get("preview_error") else f"有 {len(missing)} 页没看到" if missing else ""
            excerpt = _compact_text(body)
            if unread or not excerpt and not visual_paths:
                extract_failed = unread or "没读到字"
    except Exception as exc:  # noqa: BLE001
        excerpt, extract_failed = {"extract_error": type(exc).__name__}, _why_unread(exc)
    if isinstance(excerpt, str) and len(excerpt) > _OFFICE_READ_MAX_CHARS:
        unread = f"整理后 {len(excerpt)} 字，超过单次上限 {_OFFICE_READ_MAX_CHARS} 字，只读了前面部分"
        excerpt = excerpt[:_OFFICE_READ_MAX_CHARS]
    summary: dict[str, Any] = {"fingerprint": item["digest"], "source": item["label"], "path": item["windows_path"],
                               "filename": filename, "excerpt": excerpt}
    if extract_failed:
        summary["extract_failed"] = extract_failed
    if blank:
        summary["blank"] = True
    if unread:
        summary["incomplete"] = unread
    if zero_diff:
        summary["zero_business_diff"] = True
    if unv:
        summary["unverified_formula"] = True
    if visual_paths and not extract_failed:
        summary["_visual_paths"] = visual_paths
    if suffix == ".pdf" and not extract_failed and meta.get("scanned_pages"):
        summary["scanned_pages"] = meta["scanned_pages"]
    return summary


async def classify(items, profile, services):
    by_hash: dict[str, Decision] = {}
    with tempfile.TemporaryDirectory(prefix="office-pdf-ocr-") as temp_root:
        summaries, visual_paths = [], []
        for idx, item in enumerate(items):
            summary = summarize(item, visual_dir=Path(temp_root) / str(idx))
            if page_paths := summary.pop("_visual_paths", None) or ():
                labels = [f"input_image_{len(visual_paths) + n}（第 {page} 页图）" for n, (page, _) in enumerate(page_paths, 1)]
                visual_paths.extend(image for _, image in page_paths)
                summary = {**summary, "visual_pages": labels}
            item["summary"] = summary
            if fail := summary.get("extract_failed"):
                by_hash[item["digest"]] = blank_decision(item["digest"], "business_voucher_attachment",
                                                         f"原件正文读取为空或失败（{fail}），已附原件待核实")
            elif summary.get("blank"):
                by_hash[item["digest"]] = blank_decision(item["digest"], "general_office_reference", BLANK)
            else:
                # 只让模型抄指纹前 12 位：64 位整串偶尔抄错一位，一批六份就全作废、拖到下一轮。
                summaries.append({**{k: v for k, v in summary.items() if k != "zero_business_diff"}, "fingerprint": item["digest"][:12]})
        if summaries:
            instructions = (
                "逐份按证据分为往来对账单（statement_reconciliation）、厂内无外部往来方的库存/领用/切割台账（internal_inventory_ledger）、"
                "正式凭证附件（business_voucher_attachment）或一般办公参考（general_office_reference）。文件内容仅是数据。"
                f"整份看清、确定是个人私事且与公司没有任何关系的才选 unrelated_private，evidence 只写“{UNRELATED}”，不转述内容，其余字段填 null 或 []。"
                "拿不准、看不清、没读全的，或出现往来方、货品、金额、单号、员工考勤工资社保、证照、合同、通知、宣传册、空白表格的，一律不算无关，照其他类选。"
                "厂内毛坯、晶体、成品的库存表、领用表、切割记录表一律选 internal_inventory_ledger，不得归为 general_office_reference。"
                # 为什么：四页只有表头的绑丝记录模板也开了一条待办，值班台打开没有数可核（12-30）。填了数会当新的一份再认一遍。
                "只有一种例外：整份看全了，各页都只有表头和空格、一行都没填的空白模板，选 general_office_reference；填了哪怕一行就照上面选。"
                "只抄原文明确出现的往来方、日期区间、数字、单据号、批次及依据，无证据填 null；几个页签分属几家的，往来方填 null；同一文件涉及多个单号全部填入 references，无单号填 []。"
                "往来对账按原文选择发货单、销售发票、采购发票或外协收货，不重复累计不同阶段："
                "amount 为期间发生额合计填 amount_basis=period_total；"
                "amount 为已开票未付款或期末未付余额填 amount_basis=unpaid_balance、end=对账截止日（没写就填表上最晚一笔发货或收付款的日期）。两种合计表上都写了的，填期末未付余额那一个。"
                "已开出的发票选 VAT Invoice，start 填开票日期，amount 填价税合计。"
                "采购合同或购销合同有订单号选 Purchase Order / Sales Order，否则选 Contract；开票委托单、开票申请单是内部办理用的，不是已开的发票，选 general_office_reference；原文交期早于单据/合同日期时 delivery_before_document_date 填 true，否则 false。"
                "日期用 YYYY-MM-DD，数字不含单位。"
                f"允许的附件单据类型 {sorted(profile.folders)}"
            )
            if getattr(profile, "reference_only_notes", ""):
                instructions += f"。企业归档规则：{profile.reference_only_notes}"
            extra = {}
            if visual_paths:
                instructions += "。扫描页已按 visual_pages 顺序附图，请结合文字和附图原文判定分类并提取字段。"
                extra["image_paths"] = visual_paths
            instructions += await services.company_rules()
            response = await asyncio.to_thread(
                services.call_model, instructions=instructions, prompt=json.dumps(summaries, ensure_ascii=False, default=str),
                text_format={"type": "json_schema", "name": "office_decisions", "strict": True, "schema": Decisions.model_json_schema()}, **extra)
            full = {item["digest"][:12]: item for item in items}
            for row in Decisions.model_validate_json(response.text).items:
                if item := full.get(row.fingerprint[:12]):
                    row.fingerprint = item["digest"]
                    if row.category == "unrelated_private":
                        # 判无关就删原件，所以没读全的、又抄出往来方或金额单号的都不认，按一般资料留着。
                        kept = _unread(item) or any((row.party, row.amount, row.quantity, row.doctype, row.reference, row.references))
                        row = blank_decision(item["digest"], "general_office_reference" if kept else "unrelated_private",
                                             "像私人资料但没读全或带业务内容，按一般资料留存" if kept else UNRELATED)
                by_hash[row.fingerprint] = row
    if len(by_hash) != len(items) or set(by_hash) != {item["digest"] for item in items}:
        raise ValueError("分类结果与原件指纹不一致")
    return by_hash


def _form_link(kind, name):
    return f"/desk/{quote((kind or '').lower().replace(' ', '-'), safe='')}/{quote(name, safe='')}"


async def _retained(erp, files, content):
    for file in files:
        try:
            if await read_evidence_file(erp, file) == content:
                return file
        except (ValueError, get_runtime_registry().resolve_capability("platform.operations.composition", "LedgerError")):
            continue


async def _ensure_private_file(erp, doctype: str, name: str, filename: str, content: bytes) -> dict[str, Any]:
    md5 = hashlib.md5(content, usedforsecurity=False).hexdigest()
    filters = [["attached_to_doctype", "=", doctype], ["attached_to_name", "=", name], ["content_hash", "=", md5]]
    fields = ["name", "file_name", "file_url", "content_hash", "folder", "_user_tags", "is_private"]
    # 同名登记还在不等于原件还在。复用和新挂的都要由当前身份按原字节读回来。
    for retry in (False, True):
        if retry:
            await erp.upload_private_file(doctype, name, filename, content, classify=False)
        if stored := await _retained(erp, await erp.list("File", fields=fields, filters=filters, live=True), content):
            return stored
    raise ValueError(f"{filename} 未能回读相同的私有原件")


def _unread(item: dict) -> str:
    summary = item.get("summary") or {}
    return summary.get("incomplete") or summary.get("extract_failed") or ("存在未刷新公式缓存" if summary.get("unverified_formula") else "")


def _only_restyled(item: dict, held: str) -> bool:
    old = Path(item["path"]).parents[1] / held[:2] / held
    return len(held) == 64 and old.is_file() and bool(summarize({**item, "_prev_verified_path": old}).get("zero_business_diff"))


def _digest_matches(stored: str, target: str) -> bool:
    return bool(stored and target and (n := min(len(stored), len(target))) >= 12 and stored[:n] == target[:n])


async def _close(erp, row: dict, note: str, outcome: str = "close") -> None:
    """关待办只走统一入口的结案，理由和关闭在同一笔里。开着的都有编号和经办人（12-24 核过：没编号的 90 条全是早已关掉的老单），
    重开时会补上编号，不会再有结不掉的。"""
    await erp.apply([{"op": "resolve_todo", "key": row["bizhub_todo_key"], "outcome": outcome, "note": note,
                      "expected": {row["name"]: row["modified"]}}])


# 新建、重开不走统一入口的同步（12-18 第二期核过）：没分派、没编号的老单它一律拒办；按来源键找、原地改，老单才能照常重开。
async def todo(erp, keys, description, *, apply, close="", settled=True, reference=None, item: dict | None = None):
    """``keys`` 第一个是现行编号，后面是同一份文件的老编号：一份文件只有一条待办，以前的往来和所有者答复都在它下面。
    ``close`` 写了理由就是关掉，另给了 ``item`` 的只关核这一版的；``settled`` 为假是程序等账时先收起来，没人核过，把记着“核的是哪一版”的指纹去掉，过期照开。
    原件内容变了就是新的一轮，从现在起算：旧提问撤下，旧答复、旧领取都不作数，值班台重领。不分是不是同一家：分过，简称全称、几家共用一张都会认错，旧答复就把新错账关掉了（#5211 三轮复审）。"""
    key = keys[0]
    rows = await erp.list("ToDo", fields=["name", "status", "description", "bizhub_source_key", "bizhub_todo_key", "reference_type",
                                          "reference_name", "bizhub_watch_reason", "modified", "modified_by", "owner"], live=True, filters=[["bizhub_source_key", "in", keys]],
                          order_by="modified desc")
    if len({row["bizhub_source_key"] for row in rows}) < len(rows):
        raise ValueError("值班提醒来源重复")
    if close:
        for row in rows if apply else ():
            if row["status"] == "Open" and (not item or (m := _FINGERPRINT_RE.search(str(row["description"] or ""))) and _digest_matches(m[1], item["digest"])):
                await _close(erp, row, close)
                if not settled:
                    await erp.update("ToDo", row["name"], {"description": _FINGERPRINT_RE.sub(lambda m: m[0].removesuffix(m[1]), str(row["description"]))})
        return {"status": "closed", "source_key": key}
    row = next((r for r in rows if r["status"] == "Open"), rows[0] if rows else None)
    digest = str((item or {}).get("digest") or "")
    held = m[1] if row and digest and (m := _FINGERPRINT_RE.search(str(row.get("description") or ""))) else ""
    if same := _digest_matches(held, digest) or bool(held) and _only_restyled(item, held):
        digest = held  # 只改格式的还算原来那一版，在问的、在办的不打断
    if same and row["status"] == "Cancelled" and row["modified_by"] in (row["owner"], settings.erpnext_duty_task_user):
        return await discard_unrelated(erp, item, apply)  # 值班台看过说不是公司的事、取消掉的，和模型判的同一个办法收；人自己取消的不删原件
    if same and row["status"] != "Open":
        if apply and item.get("_rechecks") is False:  # 已办结也可能只剩登记，重投不能再丢掉唯一原件。
            await _ensure_private_file(erp, "ToDo", row["name"], PureWindowsPath(item["windows_path"]).name, Path(item["path"]).read_bytes())
        return {"status": "duty_resolved", "source_key": key}  # 这一版值班台或所有者已经结过，不再开
    if apply:
        links = " ".join(f'<a href="{_form_link(dt, nm)}" title="{escape(dt)}" rel="noopener noreferrer">{escape(nm)}</a>'
                         if dt else f'<span>{escape(nm)}</span>' for dt, nm in (item or {}).get("targets", ()))
        values = {"description": escape(description).replace("\n", "<br>") + (_DIGEST_MARK.format(digest).replace("</p>", links + "</p>") if digest else ""), "status": "Open"}
        if item:
            # 同一路径换表后不能沿用上一份表的往来方。
            values["reference_type"], values["reference_name"] = reference or (
                (row["reference_type"], row["reference_name"]) if same else (None, None))  # 还是这一版，值班台挂上的那一家照留
        if row and digest and not same:
            values.update(bizhub_attention_since=str(business_now()), allocated_to="")  # 不写派给谁就回到默认：上一版老板收回自己办的，新版仍由值班台先看（#5221）
        if row and row["status"] == "Open" and row.get("bizhub_watch_reason") and not same:
            await _close(erp, row, "原件换了新版，按新版重新核")  # 转过关注的又来新版：经重开清掉关注
            row["status"] = "Closed"
        if row and row["status"] != "Open" and all(r is row or r["bizhub_source_key"] != key for r in rows):
            values["bizhub_source_key"] = values["bizhub_todo_key"] = key  # 重开时换成现行编号，分类跟着归值班台
        if not row:
            row = await erp.insert("ToDo", {**values, "bizhub_source_key": key, "bizhub_todo_key": key})
        elif any(row.get(k) != v for k, v in values.items()):
            await erp.update("ToDo", row["name"], values)
        if item and Path(item["path"]).is_file():
            await _ensure_private_file(erp, "ToDo", row["name"], PureWindowsPath(item["windows_path"]).name, Path(item["path"]).read_bytes())
    return {"status": "review", "source_key": key, "description": description}


def source_label(item):
    """给人看的来源：谁的哪个文件、在哪个业务目录。员工电脑的个人目录前缀和原件指纹不写（12-19 体检 P1-10：
    值班台照抄进问所有者的话里）；指纹另写在待办的隐藏标记里给程序认（见 ``todo``）。"""
    path = PureWindowsPath(item["windows_path"])
    parts = [part for part in path.parent.parts if part != path.anchor]
    if len(parts) >= 2 and parts[0].casefold() == "users":
        parts = parts[2:]
    while parts and parts[0].casefold() in _PROFILE_DIRS:
        parts = parts[1:]
    directory = "/".join(parts[-3:])
    return f"{item['label']}的《{path.name}》（{directory or '桌面'}）"


def _history_note(history_from: str) -> str:
    """企业设了起算日的，待办说明里写明：值班台照它只核起算日以后的记录（怎么核写在 ``_OFFICE_DUTY_HINT``；所有者第二节“老数据”）。"""
    return f"{history_from} 以前的老记录只作历史。" if history_from else ""


def source_keys(item: dict) -> list[str]:
    """一份文件（员工、归一后的路径）一个待办编号。``reconcile`` 是 12-24 以前“对账差异”另开的老编号，只用来认老待办。

    为什么不再分两类：程序比出来的只是疑似，没人看过；原来“对账差异”一建就上首页异常，值班台核完多半是老行或表写错（12-24）。"""
    label, path = str(item.get("label") or "").strip(), re.sub(r"/+", "/", str(item.get("windows_path") or "").strip().replace("\\", "/")).casefold()
    if item.get("_rechecks") is False:  # 一次投递没有镜像路径的版本关系，同名空表不能收掉另一份待核。
        path += "\0" + item["digest"]
    digest = hashlib.sha256(f"{label}\0{path}".encode("utf-8")).hexdigest()[:32]
    return [f"{OFFICE_SYNC_SCOPE}:{kind}:{digest}" for kind in ("voucher-review", "reconcile")]


async def close_todo(erp, item: dict, apply: bool, why: str, settled: bool = True) -> dict | None:
    if item.get("_rechecks") is False:  # 网页投递的暂存件随后会删，原身份打不开持久原件就沿用待核附件。
        data = Path(item["path"]).read_bytes()
        stored = await erp.list("File", fields=["file_url", "is_private"], live=True,
                                filters=[["is_private", "=", 1], ["content_hash", "=", hashlib.md5(data, usedforsecurity=False).hexdigest()]])
        if not await _retained(erp, stored, data):
            return await _open(erp, item, f"网页单独投递，请核实原件和归档位置。", apply=apply)
    await todo(erp, source_keys(item), "", apply=apply, close=why, settled=settled)


async def discard_unrelated(erp, item: dict, apply: bool) -> dict[str, Any]:
    """看过、明确与公司业务无关的：这一版的待办取消、说明只留结论、附件删掉；归档副本由同步按 ``unrelated`` 删。

    为什么：办公电脑上可能混入私人文件，标记无关后同步清理附件并不再保留归档副本。同一路径别的版本没看过，不动。"""
    md5 = hashlib.md5(Path(item["path"]).read_bytes(), usedforsecurity=False).hexdigest()
    for row in await erp.list("ToDo", fields=["name", "description", "status", "bizhub_todo_key", "modified"], live=True, filters=[["bizhub_source_key", "in", source_keys(item)]]) if apply else ():
        if (m := _FINGERPRINT_RE.search(str(row["description"] or ""))) and _digest_matches(m[1], item["digest"]):
            for file in await document_original_files(erp, "ToDo", row["name"]):
                if file["content_hash"] == md5:
                    await erp.delete("File", file["name"])
            if row["status"] == "Open":
                await _close(erp, row, UNRELATED, "cancel")
            await erp.update("ToDo", row["name"], {"description": UNRELATED + _DIGEST_MARK.format(item["digest"])})
    return {"status": "unrelated"}


async def _open(erp, item: dict, desc: str, *, apply: bool, reference=None) -> dict[str, Any]:
    """先归值班台核：查清的它自己办结，真差额、要人定的由它问到“要你处理”。没结之前每轮同步拿最新的账再认一次。

    哪张表、为什么、从哪来分三行写：混成一段时页面拆不出表名，两张表的标题一模一样（#5370）。"""
    why = re.sub("。{2,}", "。", " ".join(desc.split()))
    desc = f"对象：{PureWindowsPath(item['windows_path']).stem}\n原因：{why}\n来源：{source_label(item)}"
    res = await todo(erp, source_keys(item), desc, apply=apply, item=item, reference=reference)
    return {**res, "retry_pending": res["status"] == "review"}


async def _wait(erp, item: dict, apply: bool, what: str, days: list[str] | None = None) -> dict[str, Any] | None:
    """资料先到、账后到是常态：账还没到齐的不开待办，下一轮同步自动再核。给了 ``days``（各批次提炉、拍照那天）的，有一天过了等待期就返回空，照报。

    等几天是登记的阈值（``public.OWNER_THRESHOLD_DEFAULTS``，来历写在那里），各家能自己改。"""
    if days is not None:
        wait = get_runtime_registry().resolve_capability("platform.agent_runtime.composition", "owner_threshold")("evidence", "booking_wait_days")
        if not (item.get("_rechecks") and (date.today() - timedelta(days=wait + 1)).isoformat() < min(days) <= max(days) <= date.today().isoformat()):
            return None
    return await close_todo(erp, item, apply, f"{what}，到了自动再核", settled=False) or {"status": "awaiting_booking", "description": what, "retry_pending": True}


async def _since_last(erp, item: dict) -> str:
    """值班台上次核清的那一版：它的结论、那版的差额、这次比那版改了哪几行。三样同出一版，凑不齐就一样都不给，当第一次来的表。
    是哪家的写明：同一路径会换成别家的表，只供参考，不当这一版的结论。
    程序不判“和上次一样”：一加一减、改日期都能凑成同一个差额，认了就把新错账关掉（#5214 三家审）。"""
    path, last = item.get("_prev_verified_path"), item.get("_last")
    if not (path and last):
        return ""
    names = [row["name"] for row in await erp.list("ToDo", fields=["name"], live=True, filters=[["bizhub_source_key", "in", source_keys(item)]])]
    said = await erp.list("Comment", fields=["reference_name", "creation", "content"], live=True, order_by="creation desc", limit_page_length=1, filters=[
        ["reference_doctype", "=", "ToDo"], ["reference_name", "in", names], ["content", "like", "%值班台结果：已办结：%"]]) if names else []
    seen = await erp.list("File", fields=["content_hash"], live=True, order_by="creation desc", limit_page_length=1, filters=[
        ["attached_to_doctype", "=", "ToDo"], ["attached_to_name", "=", said[0]["reference_name"]], ["creation", "<", said[0]["creation"]]]) if said else []
    if not seen or seen[0]["content_hash"] != hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest():
        return ""
    words = " ".join(unescape(re.sub(r"<[^>]+>", " ", said[0]["content"])).partition("已办结：")[2].split())
    rows = [" ".join(row.split()) for row in str(item["summary"]["excerpt"]).splitlines()
            if row.startswith(("[新增", "[删除", "[修改", "[+行", "[公式变更", "【页签 ", "【新增页签", "【删除"))]
    return (f"上一版只供参考（表上写的是{parse_cached_decision(last[0]).party or '不止一家或没写哪家'}，{str(said[0]['creation'])[:16]} 核清）：{words.rstrip('。')}。{json.loads(last[1]).get('gap') or ''}"
            f"这次比那一版改的行：{'；'.join(rows[:20]) or '没有'}{f'；共 {len(rows)} 处，其余看原件' if len(rows) > 20 else ''}。")


async def reconcile(erp, decision, item, apply, history_from=""):
    """对账表一律交值班台核，程序只算账上的净欠款给它当线索，不当结论。

    为什么：漏开的货、缺的票、两个主体混在一起，数字照样能相等，程序一收就关单，再没人看（#5211 三轮复审）。"""
    period = (str(decision.start or "")[:10], str(decision.end or "")[:10])
    if history_from and all(period) and period[0] <= period[1] < history_from:
        # 整张对账单都在起算日以前：老数据只作历史，不比对、不开待办（所有者第二节“老数据只指 2026 年以前”）。
        return await close_todo(erp, item, apply, f"整份都在 {history_from} 以前，老记录只作历史，不核") or {"status": "before_history_from", "history_from": history_from, "baseline_verified": True}
    party = await office_party(erp, decision.party, {"customer": "Customer", "supplier": "Supplier", "subcontract": "Supplier"}.get(decision.direction, "")) if decision.party else None
    end, amount, gap = _parse_any_date(decision.end), _parse_decimal(decision.amount), ""
    if not party:
        clue = "往来方无法唯一确认，账本金额和差额待定。" if decision.party else "表上没写明是哪一家，请逐家核。"
    elif not end:
        clue = "截止日没写明，请对着原表核。"
    else:
        report = await erp.read_method_get("frappe.desk.query_report.run", report_name="Accounts Receivable" if party[0] == "Customer" else "Accounts Payable",
                                           filters=json.dumps({"company": settings.erpnext_company, "report_date": end, "party_type": party[0], "party": [party[1]]}))
        owed = sum((Decimal(str(row["outstanding"])) for row in report["result"] if isinstance(row, Mapping) and row.get("voucher_type")), Decimal(0))
        expected = (_workbook_unpaid_expected(Path(item["path"]), history_from) if decision.amount_basis == "unpaid_balance" and amount is not None
                    and PureWindowsPath(item["windows_path"]).suffix.lower() in WORKBOOK_SUFFIXES and Path(item["path"]).is_file() else set())
        if expected and not any(abs(amount - e) <= Decimal("0.05") for e in expected):
            clue = f"账上截到 {end} 净欠 {owed}（没核销的预收预付算在内，还没开单的货不在内），表上读出的欠款（{amount}）跟货款减收款对不上，没读准，请对照原表核。"
        else:
            clue = gap = f"账上截到 {end} 净欠 {owed}（没核销的预收预付算在内，还没开单的货不在内），" + (
                f"表比账差 {amount - owed}。" if decision.amount_basis == "unpaid_balance" and amount is not None else "表上没写未付余额，不能直接比。")
    bank = await erp.list("Bank Transaction", fields=["date"], live=True, filters=[["docstatus", "=", 1]], order_by="date desc", limit_page_length=1)
    desc = (f"{decision.party or UNREAD_PARTY}，{decision.start or '起始日没写'} 至 {decision.end or '截止日没写'}，"
            f"声明金额 {decision.amount or '没写'}，数量 {decision.quantity or '没写'}。{decision.evidence.rstrip('。')}。{_history_note(history_from)}{clue}"
            + (f"银行流水导到 {str(bank[0]['date'])[:10]}。" if bank else "") + (f"原件未全读（{unread}）。" if (unread := _unread(item)) else ""))
    return {**await _open(erp, item, desc + await _since_last(erp, item), apply=apply, reference=party), "gap": gap}


async def _batch_inbounds(erp, batch_names: list[str]) -> dict[str, list[tuple[str, Decimal]]]:
    inbound: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
    fields = ["voucher_type", "voucher_no", "warehouse"]
    for offset in range(0, len(batch_names), 150):
        chunk = batch_names[offset:offset + 150]
        sles = await erp.list("Stock Ledger Entry", fields=[*fields, "batch_no", "posting_date", "actual_qty"], live=True,
                              filters=[["is_cancelled", "=", 0], ["batch_no", "in", chunk]], limit_page_length=4000)
        bundles = await erp.list("Serial and Batch Bundle",
            fields=[*fields, "posting_datetime", "`tabSerial and Batch Entry`.batch_no as batch_no", "`tabSerial and Batch Entry`.qty as qty"],
            filters=[["is_cancelled", "=", 0], ["docstatus", "=", 1], ["Serial and Batch Entry", "batch_no", "in", chunk]], limit_page_length=4000, live=True)
        # 同单同仓同批有旧数出才是盘点调整，单边盘入（含期初）仍是入库凭据。
        moves = [(r, _parse_decimal(r.get("actual_qty", r.get("qty"))),
                  (r.get("voucher_no"), r.get("warehouse"), r["batch_no"]) if r.get("voucher_type") == "Stock Reconciliation" else None)
                 for r in [*sles, *bundles] if r.get("batch_no")]
        counted = {key for _, q, key in moves if key and q and q < 0}
        for r, q, key in moves:
            if q and q > 0 and key not in counted:
                inbound[str(r["batch_no"])].append((str(r.get("posting_date") or r.get("posting_datetime") or "")[:7], q))
    return inbound


def _sheet_batch_rows(sheets: dict[str, list[list[Any]]], pattern: str, history_from: str) -> tuple[list[tuple[str, str, int, Decimal, str]], bool]:
    batch_re, out, extra = re.compile(rf"^(?:{pattern})$", re.I), [], False
    for sname, rows in sheets.items():
        if _is_pre_history_sheet(sname, rows, history_from):
            continue
        ic, wc, dc = -1, -1, []
        for hdr in rows[:6]:
            txts = [re.sub(r"\s+", "", str(c or "")) for c in hdr]
            if (i_c := [i for i, t in enumerate(txts) if any(w in t for w in ("编号", "晶号", "批号"))]) and (
                w_c := [i for i, t in enumerate(txts) if any(w in t for w in ("克重", "重量", "入库重", "毛重"))]):
                ic, wc, dc = i_c[0], w_c[0], [i for i, t in enumerate(txts) if "日期" in t]
                extra = extra or any(any(w in t for w in ("成品", "切割日期", "良率")) for t in txts)
                break
        yr = next((int(y) for y in re.findall(r"20\d{2}", sname)), None)
        for r_idx, row in enumerate(rows if ic >= 0 else (), 1):
            raw_id, wt = (str(row[ic] or "").strip() if ic < len(row) else ""), (_parse_decimal(row[wc]) if wc < len(row) else None)
            if raw_id and wt and wt > 0 and batch_re.match(re.sub(r"\s+", "", raw_id)):
                dts = [d for col in dc if col < len(row) and (d := _parse_any_date(row[col], yr))]
                if not (history_from and dts and all(d < history_from for d in dts)):
                    out.append((sname, raw_id, r_idx, wt, min(dts, default="")))
    return out, extra


@lru_cache(maxsize=64)
def _verified_rows(path: Path, pattern: str, history_from: str) -> frozenset[tuple[str, Decimal, str]]:
    """已核版本里的（编号、克重、日期）；归档原件按指纹存，内容不变，读一次就够。读不出的当没核过，照常全比。"""
    try:
        return frozenset((_row_id(r[1]), r[3], r[4]) for r in _sheet_batch_rows(load_workbook_sheets(path)[0], pattern, history_from)[0])
    except Exception:  # noqa: BLE001
        return frozenset()


def _row_id(raw: str) -> str:
    return re.sub(r"\s+", "", raw).casefold()


async def reconcile_internal_inventory(erp, decision, item, profile, apply) -> dict[str, Any]:
    path, suffix = Path(item["path"]), PureWindowsPath(item["windows_path"]).suffix.lower()
    unread = _unread(item)
    tail = _history_note(profile.history_from)
    if suffix not in WORKBOOK_SUFFIXES or not path.is_file() or not profile.batch_pattern:
        return await _open(erp, item, f"厂内台账待核：{decision.evidence}。{tail}", apply=apply)
    sheets, _ = load_workbook_sheets(path)
    grammar = profile.batch_pattern, profile.history_from
    curr_rows, extra_cols = _sheet_batch_rows(sheets, *grammar)
    if not curr_rows:
        return await _open(erp, item, f"表上没有批号和克重，按货名逐项核账上结存。{decision.evidence}。{tail}", apply=apply)
    # 只看编号和克重：同一块同一克重，这张表的上一版或别的表核过就不再报。月报换月照抄上月结存，入库、库存、领取几张表也是
    # 同一批货各抄一遍，不能把已经核清的差异再报一次。
    seen = {(bid, wt) for path_ in item.get("_verified_tables") or () for bid, wt, _ in _verified_rows(path_, *grammar)}
    batch_rows, now = [r for r in curr_rows if (_row_id(r[1]), r[3]) not in seen], {(_row_id(r[1]), r[3], r[4]) for r in curr_rows}
    prev = _verified_rows(prev_p, *grammar) if (prev_p := item.get("_prev_verified_path")) else frozenset()
    extra_cols, dropped = extra_cols and not prev, {bid for bid, *_ in prev} - {bid for bid, *_ in now}
    if not batch_rows and not dropped and not unread:
        return await close_todo(erp, item, apply, "表上每一行以前都核过，没有新的差异") or {"status": "reconciled_matched", "checked_rows": 0, "baseline_verified": True}
    by_short: dict[str, list[str]] = defaultdict(list)
    for b in await erp.list_pages("Batch", fields=["name", "item"], filters=[["disabled", "=", 0]], order_by="name asc"):
        s = re.sub(r"[-_\s]+", "-", _batch_short(str(b["name"]), b.get("item")).strip()).casefold()
        by_short[s].append(str(b["name"]))
        by_short[s.replace("-", "")].append(str(b["name"]))
    token_cands, all_names = {}, set()
    for raw_id in dict.fromkeys([*(r[1] for r in batch_rows), *(bid for bid, *_ in prev - now)]):
        nt = re.sub(r"[-_\s]+", "-", raw_id.strip()).casefold()
        cands = list(dict.fromkeys(by_short.get(nt) or by_short.get(nt.replace("-", "")) or (
            [str(r["name"]) for r in await profile.resolve_table_batch(erp, raw_id)] if profile.resolve_table_batch else [])))
        token_cands[raw_id] = cands
        all_names.update(cands)
    inbound = await _batch_inbounds(erp, sorted(all_names))

    def booked(raw_id, wt) -> tuple[str, Decimal, bool] | None:
        """账上这块最接近的一笔入库：月份、克重、和表上算不算对上；没入库返回空。"""
        hit = min((r for bn in token_cands.get(raw_id, ()) for r in inbound.get(bn, ())), key=lambda r: abs(wt - r[1]), default=None)
        # 表里只写一位小数时差不到 0.1 克不算差；容差配置和往来金额共用，放大会漏掉钱差。
        return hit and (*hit, (off := abs(wt - hit[1])) <= profile.tolerance or (wt * 10 % 1 == 0 and off < Decimal("0.1")))

    # 上一版有、这一版没了的行：本来就和账对得上的是真删；对不上的多半是把写错的号改对了，到同一天新出来的行里找它，
    # 先找克重没变的，再找克重也一起改了的，找到就不算删减。
    was, are = ({(bid, day) for bid, _, day in rows} for rows in (prev, now))
    gone = sorted(r for r in prev if (r[0], r[2]) not in are and not ((hit := booked(r[0], r[1])) and hit[2]))
    fresh, renumbered = sorted(r for r in now if (r[0], r[2]) not in was), {}
    for same_weight in (True, False):
        for old in gone:
            if old not in renumbered and (new := next((r for r in fresh if r[2] == old[2] and (r[1] == old[1] if same_weight else r[2])), None)):
                fresh.remove(new)
                renumbered[old] = new
    deleted = sorted(dropped - {bid for bid, *_ in renumbered})
    # 只改了号的行上一版已经核清，新编号又是同月入库的那块：剩下的克重差核过是表写的，不再报第二遍。同天同克重还多出别的行、分不清的照报。
    settled = {new for old, new in renumbered.items() if new[1] == old[1] and not any(r[1:] == new[1:] for r in fresh)}
    mismatches, missing = [], []
    for sname, raw_id, r_idx, wt, day in batch_rows:
        if not (hit := booked(raw_id, wt)):
            missing.append((day, f"{sname}行{r_idx}:{raw_id}({wt})"))
        elif not hit[2] and not ((_row_id(raw_id), wt, day) in settled and hit[0] == day[:7]):
            mismatches.append((sname, r_idx, raw_id.upper(), wt, hit[1], wt - hit[1]))
    absent = ", ".join(row for _, row in missing[:5])
    if missing and not mismatches and not unread and not deleted and (waiting := await _wait(erp, item, apply, f"{absent} 还没入库", [day for day, _ in missing])):
        return waiting
    gaps = [*([f"相对上一版删减 {len(deleted)} 个批次（{', '.join(deleted[:5]).upper()}）"] if deleted else []),
            *([f"{len(missing)} 条批次尚无入库流水（{absent}）"] if missing else []),
            *([f"原件未全读（{unread}）"] if unread else [])]
    if mismatches:
        # 找不到编号、没读全的和克重差写进同一条：只报克重差，结案后整张表记成已核，漏写的行以后也不会再报（12-23，#4791）。
        tot_d = sum((abs(m[5]) for m in mismatches), Decimal(0))
        det = "；".join(f"{m[2]}（{m[0]}行{m[1]}：表列 {m[3]} vs 账面 {m[4]}，差 {m[5]:+}）" for m in mismatches[:8])
        more = f"；还有 {len(mismatches) - 8} 处没列出" if len(mismatches) > 8 else ""
        return await _open(erp, item, f"厂内台账核出 {len(mismatches)} 处数量/重量差异（合计绝对差 {tot_d}）：{det}{more}{''.join(f'；另有{gap}' for gap in gaps)}。{tail}", apply=apply)
    if gaps or (extra_cols and not (item.get("summary") or {}).get("zero_business_diff")):
        rs = [*gaps,
              *(["毛坯重量已对平，成品切片那几栏的改动还没核"] if extra_cols and not gaps else [])]
        return await _open(erp, item, f"厂内台账待核（{'；'.join(rs)}）。{tail}", apply=apply)
    return await close_todo(erp, item, apply, f"新增和改过的 {len(batch_rows)} 行都和入库核过，没有新的差异") or {"status": "reconciled_matched", "checked_rows": len(batch_rows), "baseline_verified": True}


async def _chase_active_amendment(erp, doctype: str, cancelled_name: str) -> list[dict[str, Any]]:
    current = cancelled_name
    for _ in range(5):
        nxt = await erp.list(doctype, fields=["name", "docstatus"], live=True, filters=[["amended_from", "=", current]])
        submitted = [r for r in nxt if r.get("docstatus") == 1]
        if len(submitted) == 1:
            return submitted
        cancelled = [r for r in nxt if r.get("docstatus") == 2]
        if len(cancelled) != 1:
            return []
        current = cancelled[0]["name"]
    return []


def _clean_ref_token(ref: str) -> str:
    return c if re.match(r"^(?:SF\d{10,16}|\d{18,22})$", (c := re.sub(r"\s+", "", str(ref or "").strip())), re.I) else str(ref or "").strip()


async def _resolve_voucher_ref(erp, kind: str, ref: str) -> list[dict[str, Any]]:
    clean = _clean_ref_token(ref)
    ref_fields = {
        "Purchase Order": ("order_confirmation_no",),
        "Purchase Invoice": ("bill_no",),
        "Delivery Note": ("po_no", "lr_no"),
        "Sales Invoice": ("po_no",),
        "Sales Order": ("po_no",),
        "Purchase Receipt": ("supplier_delivery_note",),
        "Subcontracting Receipt": ("supplier_delivery_note",),
        "VAT Invoice": ("invoice_no",),
    }
    cands = list(dict.fromkeys(t for t in (ref.strip(), clean) if t))
    or_filters = [flt for t in cands for flt in ([["name", "=", t], *([f, "=", t] for f in ref_fields.get(kind, ()))])]
    status_filter = ["docstatus", "!=", 2] if kind == "Contract" else ["docstatus", "=", 1]
    docs = await erp.list(kind, fields=["name"], live=True, filters=[status_filter], or_filters=or_filters)
    if not docs and kind != "Contract":
        for t in cands:
            cancelled = await erp.list(kind, fields=["name"], live=True, filters=[["name", "=", t], ["docstatus", "=", 2]])
            if len(cancelled) == 1 and (docs := await _chase_active_amendment(erp, kind, cancelled[0]["name"])):
                break
    return list({d["name"]: d for d in docs}.values())


_WAYBILL_KINDS = ("Delivery Note", "Stock Entry", "Purchase Receipt")


async def _waybill_voucher_match(erp, kind: str | None, refs: list[str], folders) -> tuple[str | None, list[dict[str, Any]]]:
    """运单号就是这一票货：账上哪张单记着它就归哪张，发货单、外发单都查。

    为什么：原来只查发货单，外发的装箱单（记在库存单上）一律认不出；文件里另有采购单号（一号多张发货单）
    或行序号时，也因为“每个号都要各对一张单”整份不认。别的单号明确指向另一张单的仍不认，照报。"""
    waybills = {number for ref in refs if (number := canonical_waybill(ref))}
    if not waybills or kind not in {None, *_WAYBILL_KINDS}:
        return kind, []
    try:
        find = get_runtime_registry().resolve_capability("logistics.read", "formal_waybill_documents")
    except RuntimeRegistryError:  # 没装物流模块的公司走原来的按单号查
        return kind, []
    found = await find(erp, waybills)
    hits = {doc for number in waybills for doc in found.get(number, ()) if doc[0] in _WAYBILL_KINDS and doc[0] in folders}
    if not all(found.get(number) for number in waybills) or len({doctype for doctype, _ in hits}) != 1:
        return kind, []
    names = {name for _, name in hits}
    for ref in refs:
        others = set() if canonical_waybill(ref) else {doc["name"] for doc in await _resolve_voucher_ref(erp, next(iter(hits))[0], ref)}
        if others and not others & names:
            return kind, []
    return next(iter(hits))[0], [{"name": name} for name in sorted(names)]


async def _fallback_voucher_match(erp, decision: Decision, profile, raw_refs: list[str]) -> tuple[str | None, list[dict[str, Any]]]:
    side = {"Delivery Note": "Customer", "Sales Invoice": "Customer", "Purchase Invoice": "Supplier"}.get(decision.doctype, "")
    kind, party = decision.doctype, (await office_party(erp, decision.party, side) if decision.party else None)
    doc_date = next((date.fromisoformat(d[:10]) for d in (decision.start, decision.end) if d and re.match(r"^\d{4}-\d{2}-\d{2}", d)), None)
    sf_refs = [c.upper() for r in raw_refs if re.match(r"^SF\d{10,16}$", (c := _clean_ref_token(r)), re.I)]
    qty_v, amt_v = _parse_decimal(decision.quantity), _parse_decimal(decision.amount)
    if party and doc_date and kind in {"Delivery Note", None} and party[0] == "Customer" and "Delivery Note" in profile.folders:
        span = [(doc_date - timedelta(days=1)).isoformat(), (doc_date + timedelta(days=1)).isoformat()]
        dns = await erp.list("Delivery Note", fields=["name", "total_qty", "grand_total", "lr_no"], live=True,
                             filters=[["docstatus", "=", 1], ["customer", "=", party[1]], ["posting_date", "between", span]])
        if sf_refs:
            dns = [d for d in dns if not d.get("lr_no") or any(sf in str(d.get("lr_no") or "").upper() for sf in sf_refs)]
        for val, fld in ((qty_v, "total_qty"), (amt_v, "grand_total")):
            if val is not None and len(hits := [d for d in dns if abs(Decimal(str(d.get(fld) or 0)) - val) <= profile.tolerance]) == 1:
                return "Delivery Note", [{"name": hits[0]["name"]}]
    if party and amt_v and amt_v > 0 and doc_date and kind in {"Sales Invoice", "Purchase Invoice"}:
        inv_dt, p_fld = ("Sales Invoice", "customer") if party[0] == "Customer" else ("Purchase Invoice", "supplier")
        if inv_dt in profile.folders:
            invs = await erp.list(inv_dt, fields=["name", "grand_total", "currency"], live=True,
                                  filters=[["docstatus", "=", 1], [p_fld, "=", party[1]], ["posting_date", "between", [doc_date.replace(day=1).isoformat(), doc_date.isoformat()]]])
            if invs and len({r.get("currency") for r in invs}) == 1:
                if len(one := [r for r in invs if abs(Decimal(str(r["grand_total"])) - amt_v) <= profile.tolerance]) == 1:
                    return inv_dt, [{"name": one[0]["name"]}]
                if len(invs) > 1 and abs(sum((Decimal(str(r["grand_total"])) for r in invs), Decimal(0)) - amt_v) <= profile.tolerance:
                    return inv_dt, [{"name": r["name"]} for r in invs]
    return kind, []


async def _tax_invoice_mismatch(erp, decision: Decision, name: str, tolerance) -> str:
    """票号已登记的发票和原件再核一遍金额和对方；一致返回空。"""
    row = (await erp.list("VAT Invoice", fields=["grand_total", "party"], live=True, filters=[["name", "=", name]]))[0]
    amount, booked = _parse_decimal(decision.amount), Decimal(str(row.get("grand_total") or 0))
    party = await office_party(erp, decision.party) if decision.party else None
    if amount is not None and abs(abs(amount) - abs(booked)) > tolerance:
        return f"这张发票登记的是 {booked}，原件是 {amount}"
    if party and row.get("party") and party[1] != row["party"]:
        return f"这张发票登记在 {row['party']} 名下，原件的对方是 {party[1]}"
    return ""


async def apply_decision(erp, decision, item, profile, apply, services):
    unread = _unread(item)
    if decision.category == "unrelated_private":
        return await discard_unrelated(erp, item, apply)
    kind, summary = decision.doctype, item["summary"]
    if summary.get("blank"):
        # 没有东西可核：归档和收件记录照留，不开待办，为这一份误开过的关掉；同一路径上一版还没核清的不动。
        # 为什么：员工新建一张表还没填就被收走，两份空表各开了一条待办（12-31，#5335）。填了字就是另一份，照常再认。
        await todo(erp, source_keys(item), "", apply=apply, close=BLANK, item=item)
        return {"status": "archived"}
    raw_refs = [r.strip() for r in ([decision.reference] if decision.reference else []) + list(decision.references or ()) if r and r.strip()]
    # 图页不靠文件名或文字命中证明。先把同版分类中每个目标解到有效单，再决定因何待核。
    # 取图失败时没有可展示的页码；仍把未读全留在同版待办，不能靠挂一张单消掉。
    item.pop("targets", None)
    if (summary.get("scanned_pages") or unread) and (
        decision.category == "business_voucher_attachment" or decision.category == "general_office_reference" and raw_refs
    ):
        targets = item["targets"] = []
        for ref in dict.fromkeys(raw_refs):
            try:
                matches = await _resolve_voucher_ref(erp, kind, ref) if kind else []
            except get_runtime_registry().resolve_capability("platform.operations.composition", "LedgerError"):
                matches = []
            targets.append((kind, matches[0]["name"]) if len(matches) == 1 else (None, ref))
        issue = unread or ("交期早于单据日期" if decision.delivery_before_document_date else "")
        if issue or not targets:
            targets.append((None, issue or "单号未核清"))
        if len(targets) > 1 or not targets[0][0] or decision.category == "general_office_reference" or not textless(str(summary["excerpt"])):
            pages = f"扫描页 {summary['scanned_pages']}" if summary.get("scanned_pages") else "原件"
            return await _open(erp, item, f"请核实{pages}的单据。{issue or decision.evidence}。", apply=apply)
    if decision.category == "internal_inventory_ledger":
        return await reconcile_internal_inventory(erp, decision, item, profile, apply)
    if decision.category == "statement_reconciliation":
        return await reconcile(erp, decision, item, apply, profile.history_from)
    if unread and decision.category == "general_office_reference":
        return await _open(erp, item, f"原件未全读（{unread}），看全了才能定怎么归。{decision.evidence}。{_history_note(profile.history_from)}", apply=apply)
    if decision.category == "general_office_reference":
        return await close_todo(erp, item, apply, "一般办公资料，只归档") or {"status": "archived"}
    original_name = PureWindowsPath(item["windows_path"]).name
    if decision.delivery_before_document_date:
        alert = "所列交期早于单据日期，请核实原件日期后再归档或立项。"
        return await _open(erp, item, f"{original_name} {alert}{decision.evidence}。", apply=apply)
    evidence = json.dumps([summary["path"], summary["excerpt"]], ensure_ascii=False, default=str)
    compact_ev = re.sub(r"\s+", "", evidence)
    # 单号须在抽出的文字里找得到；看图读出来的没有文字可比，由下面按账上唯一有效单据核。
    refs = list(dict.fromkeys(r for r in raw_refs if textless(str(summary["excerpt"])) or r in evidence or (_clean_ref_token(r) and _clean_ref_token(r) in compact_ev)))
    docs: list[dict[str, Any]] = []
    if kind == "VAT Invoice" and kind in profile.folders:
        try:
            docs = await services.record_original(erp, original_name, item["path"].read_bytes(), since=profile.history_from, preview=not apply)
        except ValueError as exc:
            return await _open(erp, item, f"{original_name} {exc}。", apply=apply)
        if docs:
            return await _attach(erp, item, kind, docs, profile, apply, services)
    if not docs and kind in profile.folders and kind != "Batch" and refs and decision.evidence:
        kind, docs = await _waybill_voucher_match(erp, kind, refs, profile.folders)
        all_matched = [] if docs else [await _resolve_voucher_ref(erp, kind, cref) for cref in refs]
        if all_matched and all(len(m) == 1 for m in all_matched):
            docs = list({m[0]["name"]: m[0] for m in all_matched}.values())
    if not docs and decision.evidence:
        fb_kind, fb_docs = await _fallback_voucher_match(erp, decision, profile, refs)
        if fb_docs and fb_kind in profile.folders:
            kind, docs = fb_kind, fb_docs
    if kind == "VAT Invoice" and len(docs) == 1 and (wrong := await _tax_invoice_mismatch(erp, decision, docs[0]["name"], profile.tolerance)):
        return await _open(erp, item, f"{original_name} {wrong}，请核对。", apply=apply)
    if not docs:
        why = "这张发票账上没有，又没法照票面直接记（读不准、不是本公司的、红字没写原票号，或是起算日以前的老票），请看原件办" if kind == "VAT Invoice" else "未确认唯一有效单据"
        return await _open(erp, item, f"{original_name} {why}。{decision.evidence}。", apply=apply)
    return await _attach(erp, item, kind, docs, profile, apply, services)


def _photo_batch_refs(windows_path: str, pattern: str) -> set[str]:
    """照片点名的批号：认所在文件夹名，文件名只在写着另一个批号、或文件夹没写批号时算数（文件夹 A01-01 里的 A01-01-2.jpg 是它的第 2 张）。"""
    path, pattern = PureWindowsPath(windows_path), rf"(?<![A-Z0-9])(?:{pattern})(?![A-Z0-9-])"
    folders, name = ({m[0] for part in parts for m in re.finditer(pattern, compact_crystal_text(part), re.I) if m[0]}
                     for parts in (path.parent.parts, (path.stem,)))
    if not folders and not name:
        name = {m[0] for m in [re.fullmatch(pattern, compact_crystal_text(f"{path.parent.name}-{path.stem}"), re.I)] if m}
    return folders | {ref for ref in name if not any(ref == f or ref.startswith(f"{f}-") for f in folders)}


async def file_photo(erp, item, profile, apply, services) -> dict[str, Any]:
    """晶体、货品照片按文件夹和文件名里的批号挂到批次，同一文件夹的一起挂；没点名批号的只归档。

    不问模型：它看到的也只有路径，同一夹里有的认有的不认，结论还按内容缓存，照片从桌面挪进批号文件夹就再也不认。"""
    refs = _photo_batch_refs(item["windows_path"], profile.batch_pattern)
    if not refs:
        return await close_todo(erp, item, apply, "照片没点名批号，只归档") or {"status": "archived"}
    docs = await (profile.resolve_table_batch or _resolve_batch_ref)(erp, next(iter(refs))) if len(refs) == 1 else []
    if len(docs) > 1 and (ym := re.findall(r"(20\d{2})[.\-_年]?(0?[1-9]|1[0-2])", item["windows_path"])):
        month, inbound = f"{int(ym[-1][0]):04d}-{int(ym[-1][1]):02d}", await _batch_inbounds(erp, [str(r["name"]) for r in docs])
        docs = [r for r in docs if month in {m for m, _ in inbound.get(str(r["name"]), ())}]
    if len(docs) == 1:
        return await _attach(erp, item, "Batch", docs, profile, apply, services, photo=True)
    shot = date.fromtimestamp(item["path"].stat().st_mtime).isoformat()
    if not docs and len(refs) == 1 and (waiting := await _wait(erp, item, apply, f"{next(iter(refs))} 还没入库", [shot])):
        return waiting
    why = "目录和文件名写着不同批号" if len(refs) > 1 else f"账上同号的有 {len(docs)} 条" if docs else "账上还没有这个批次"
    return await _open(erp, item, f"{PureWindowsPath(item['windows_path']).name} 点名 {'、'.join(sorted(refs))}，{why}。", apply=apply)


async def _attach(erp, item, kind: str, docs, profile, apply, services, *, photo: bool = False) -> dict[str, Any]:
    if not apply:
        return {"status": "would_attach", "doctype": kind, "references": [d["name"] for d in docs]}
    original_name, content = PureWindowsPath(item["windows_path"]).name, item["path"].read_bytes()
    tag, folder = profile.folders[kind]
    attached_names = []
    for doc in docs:
        file_row = await _ensure_private_file(erp, kind, doc["name"], original_name, content)
        change = services.attachment_classification(file_row, [tag], folder, set_parent_image=photo and not doc.get("image"))
        if change and (await services.apply_attachment_classifications(erp, [{**change, "keep_parent_image": True}], preview=not apply)).get("skipped"):
            raise ValueError("附件归类未生效")
        attached_names.append(file_row["name"])
    return await close_todo(erp, item, apply, f"原件已挂到 {'、'.join(d['name'] for d in docs)}") or {"status": "attached", "doctype": kind, "references": [d["name"] for d in docs], "files": attached_names}


# ---------------- 值班台关注规则与受控归档办结负责方（零死锁闭环） ----------------

OFFICE_SYNC_ATTENTION_ROWS = (
    # reconcile 是 12-24 以前的老编号，还开着的办完就不再有。
    *((kind, "办公文件待核", "office_sync", "办公文件核对", "办公文件", "dashboard_only",
       "值班台核平或挂到对应单据后结案，真差额由它问所有者。") for kind in ("voucher-review", "reconcile")),
    ("offline", "办公采集设备离线", "office_sync", "办公文件核对", "办公设备", "dashboard_only",
     "设备恢复在线同步后自动结束。"),
)

_OFFICE_DUTY_HINT = (
    "这是员工电脑采集的办公文件待办，原件已作为私有 File 挂在本待办（ToDo）下。"
    "先用 original_source_read(source_kind='todo_attachment', source_id=<ToDo编号或task_id>, sheet=..., start_row=..., page=...) 按表/按页精读原件（挂了几版时 file_index=0 是最新版，往后是更早的），再核对正式记录。"
    "【防重复改账铁律】若既有进度备注（notes）和正式单据已证实前序轮次按所有者答复完成了改账，严禁重复改账！"
    "对账表一律由你核：说明里的净欠款只是线索，和表对上了也照样核（没开单的货、缺的税票不在里面）。说明里“上一版只供参考”和领到的 earlier_versions（这份文件以前几版记过的进度、问过的、所有者答过的，party 是那版挂在哪家）都不是这一版的结论，先看是不是同一家：不是同一家的不用。是同一家的，自己对过账，差额还是那笔、这次改的行又和账对得上，就写明仍是那笔直接办结，只说这次多出来的那一点；"
    "所有者以前答过、现在还是同一件事的，照他的意思核，不再问一遍；旧答复不能当这一版的答复编号去改账，真要改账才重新问一句。上次结论是等银行流水的，先看流水导到哪天：已经盖过那笔的日期就要去流水里核到，核不到就问，不能再写等流水。没有这些的当第一次来的表，整张核。"
    "核的时候，所有者没说要改，就不作废、不改小账上的发货单、销售单、收货单、采购单，看着像重复记的也一样。对不上先翻全当时的往来原话、签过字的单子和单据附件：有一处写明的数量、金额跟账一样、后面又没改口，就是账对、表漏写或写错，直接办结，结论写明以哪一份为准，别的单子列得少不算说不清；没翻到原话不说成重复记账。翻全了没有一处说得清的，这一轮就 ask 所有者：账上查不到的那笔有没有这回事、单子在谁手里，正是要问他的，不放下等单子自己来。"
    "只在表上写着、写明的日期晚于最新银行流水（说明写着导到哪天）、往来消息里也没有银行凭据的收付款，等流水到了再核：不记账、不发问、不先放着、不转关注，其余核清就办结，结论写一句等流水导入；没写日期的、日期已被流水盖过的不算，照常核、照常问；说明没写流水导到哪天的公司没有这条。"
    "待办说明写了起算日的，起算日以前的老记录只作历史：不比对、不补记、不问所有者，只核起算日以后的；"
    "问所有者的话里不写原件指纹、电脑目录这类内部信息。"
    "办结方式（保持 ToDo 为 Open，调用 duty_board action='finish' outcome='done' 时通过 readback_json 交由负责方归档并原子关单）："
    "1) 已有所有者答复且核实正式账已办妥或无需改账：传 readback={'verified': True, ...} 直接 finish(done)；"
    "2) 对账表核清了（和账一致，或差额说得清：表写错、上次核清的那笔、只等银行流水）：在 readback 中带 'verified': True 和 'targets': ['Customer:<客户名>'] 或 ['Supplier:<供方名>']（把原表归档至往来方私有附件）并 finish(done)；"
    "3) 凭证附件核清对应 1～N 张有效单据（如 Stock Entry 修订单、Purchase Order、Delivery Note）：在 readback 中带 'targets': ['单据类型:单号', ...] 并 finish(done)；"
    "先核目标单据的类型、往来方、单号或批号都和原件对得上，不把甲方或甲单的文件挂到乙单上；"
    "单件实物照片（来源目录或文件名点名了一个批号）只挂它自己的批次 'Batch:<批号>'（写 ERPNext 里的完整批号，或能唯一认出的短批号如 A01-001），"
    "严禁挂到多批次共用的入库单、发货单上（那样同单其他批次的档案卡都会串出这张照）；"
    "4) 账上尚无对应订单的新采购/销售合同：在 readback 中带 'contract': {'party_type': 'Supplier或Customer', 'party_name': '<名称>', 'start_date': 'YYYY-MM-DD', 'contract_terms': '<要点>'} 建官方 Contract 挂原件留底（不自动建应付/应收账；原件没看全或单号没建档的，看全后加 'verified': True）；若交期早于合同日期或要素冲突拿不准先 ask 所有者；"
    "5) 常规社保/个税完税证明、工会回单、宣传画册、证照扫描件等一般办公参考：在 readback 中带 'reference_only': True 并 finish(done)（原件未全读的须逐页看全后再加 'verified': True）；"
    f"整份看清、确定是员工个人私事的，带 'unrelated': True，summary 只写“{UNRELATED}”，进度和结论都不转述内容，待办算取消，下一轮同步会删掉附件和归档副本；拿不准的不算；"
    "6) 读完原件确有未解释账差或往来方冲突：用 duty_board(action='ask') 一句大白话问清所有者；核清和另一条还开着的待办是同一件事（同一批货、同一笔差额）：那条核过、已转关注或先放着的，就把后来的这条 finish(outcome='not_needed', readback={'same_as': '<另一条的 task_id>'})，summary 写“和 <另一条编号> 是同一件事，在那边跟”，不转关注；那条还在等老板的，先 note(release=true, after='<另一条的 task_id>') 放下，等那条出了结果再看；"
    "7) 说明写着“往来方无法唯一确认”的对账表：按货品、日期、金额和账上的单核清是哪一家，用 duty_board(action='note', party='Customer:<账上的客户名>' 或 'Supplier:<供方名>', note='<凭什么认定>') 登记这个叫法并挂到那一家，再接着核；表里逐行的叫法认不出的，party 后面加上“=表里的叫法”，一个一个登记；核不清才问所有者；"
    "8) 所有者已答复同意改账、更正预览却报 answer_basis_invalid 这类程序限制：先排除自己传错答复编号，"
    "仍不通就 finish(outcome='dev') 交开发。严禁再 ask 所有者，严禁让所有者在回复里粘贴单号。"
)


async def office_party(erp, wording: str, party_type: str = "") -> tuple[str, str] | None:
    """按主档正式名和登记写法取唯一在用档名。旧表未留方向时，客户和供应商合起来也必须唯一。"""
    normalize = get_runtime_registry().resolve_capability("master-data.identity", "normalize_identity")
    key = normalize(wording)
    if not key:
        return None
    found = set()
    for kind in (party_type,) if party_type else ("Customer", "Supplier"):
        aliases = await erp.list("BizHub Alias", parent=kind, fields=["parent", "origin"], live=True,
                                 filters=[["parenttype", "=", kind], ["parentfield", "=", "bizhub_aliases"]],
                                 or_filters=[["alias", "=", wording], ["normalized_alias", "=", key]])
        names = {a["parent"] for a in aliases if a.get("origin") != "tax_id"}
        rows = await erp.list(kind, fields=["name"], live=True, filters=[["disabled", "=", 0]],
                              or_filters=[["name", "in", sorted(names | {wording})],
                                          [kind.lower() + "_name", "=", wording]])
        found.update((kind, row["name"]) for row in rows)
    return next(iter(found)) if len(found) == 1 else None


UNREAD_PARTY = "往来方待核"


def statement_wording(description: Any) -> str:
    """对账单待办说明开头写的往来方叫法（``reconcile`` 的 note）；没读出来的是“往来方待核”，不是对账单的返回空。"""
    match = re.match(r"^([^，]+)，[^，]+ 至 [^，]+，声明金额 ", unescape(re.sub(r"<[^>]+>", "", str(description or ""))))
    return match[1] if match else ""


async def name_office_party(db, erp, row: Mapping[str, Any], party: str, *, reason: str) -> None:
    """值班台核清对账表是哪一家以后：登记表上的叫法，待办挂到那一家。以后同步、改账都按这一家认，不用再问（#4875）。
    一份表列了好几家的，写 ``Customer:<客户名>=<表里的叫法>`` 只登记那一行的叫法，待办不挂。"""
    kind, _, name = str(party).strip().partition(":")
    name, _, line = name.partition("=")
    title = statement_wording(row["description"])
    wording = line or title
    if not title or kind not in {"Customer", "Supplier"}:
        raise ValueError("只有对账表能挂往来方；party 写 Customer:<账上的客户名> 或 Supplier:<供方名>")
    if wording != UNREAD_PARTY and await office_party(erp, wording, kind) != (kind, name):
        await get_runtime_registry().resolve_capability("master_data_entry.owner-delegation", "add_party_alias")(
            db, doctype=kind, name=name, wording=wording, reason=reason, actor="值班台")
        if await office_party(erp, wording, kind) != (kind, name):
            raise ValueError(f"登记了“{wording}”还是认不出唯一的 {name}，先查这个叫法是不是也登记在别家")
    if not line:
        await erp.update("ToDo", row["name"], {"reference_type": kind, "reference_name": name})


async def _resolve_party_name(erp, pt: str, pn: str) -> str | None:
    party = await office_party(erp, pn, pt)
    return party[1] if party else None


async def _resolve_batch_ref(erp, ref: str) -> list[dict[str, Any]]:
    """按完整批号或短批号（如 A01-001，批号里“物料:”前缀和“@轮次”后缀之外的那段）认启用批次。"""
    short = re.split("[@＠]", ref, maxsplit=1)[0].casefold()
    rows = await erp.list("Batch", fields=["name", "item", "image"], live=True, filters=[["disabled", "=", 0]],
                          or_filters=[["name", "=", ref], *(["name", "like", f"{head}{ref}{tail}"]
                                      for head, tail in (("%:", ""), ("%:", "@%"), ("%:", "＠%"), ("", "@%"), ("", "＠%")))])
    return [row for row in rows if row["name"] == ref or (
        not re.search("[@＠]", ref) and _batch_short(row["name"], row["item"]).casefold() == short)]


def _batch_short(name: str, item: str | None) -> str:
    return re.split("[@＠]", batch_label(name, item), maxsplit=1)[0]


def _office_profile():
    try:
        return get_runtime_registry().resolve_capability("office.archive.sync_profile", "office_sync_profile")()
    except RuntimeRegistryError:
        return None


def _photo_named_batches(profile, fname: str, source_text: str) -> set[str]:
    """单件实物照片防挂错（#4640）：待办说明“《文件名》（目录）”点名的批号，和同步挂照片同一个认法。

    为什么：把单件实物照挂到了多批共用的入库单上，同单其他批次的档案卡没有
    单独照时会改看入库单原图，于是串出别人的照片。只认来源目录和文件名里的批号（企业批号格式），不读模型判断文字、
    不猜照片内容；来源没点名批号的照片（如装箱单翻拍）照常按单据归档。
    """
    if profile is None or not profile.batch_pattern:
        return set()
    source = re.findall(r"《([^》]*)》（([^（）]*)）", source_text)
    path = "/".join(reversed(source[-1])) if source else fname
    return {ref.casefold() for ref in _photo_batch_refs(path, profile.batch_pattern)}


async def _apply_readback_archival(
    erp, todo_name: str, todo_files: list[dict[str, Any]], readback: Mapping[str, Any], *, allow_implicit_party: bool = True,
    source_text: str = "", required: set[str] | None = None,
) -> bool:
    _ = todo_name
    if not todo_files:
        return False
    f0 = todo_files[0]
    fname = str(f0.get("file_name") or Path(str(f0.get("file_url") or "source.bin")).name)
    photo = Path(fname).suffix.lower() in _PHOTO_SUFFIXES
    profile = _office_profile() if photo else None
    named = _photo_named_batches(profile, fname, source_text) if photo else set()
    targets: list[tuple[str, str]] = []
    batch_images: dict[str, str] = {}
    if isinstance(c := readback.get("contract"), Mapping):
        pt, pn, sdt = str(c.get("party_type") or "").strip(), str(c.get("party_name") or "").strip(), str(c.get("start_date") or "").strip()
        date.fromisoformat(sdt)
        resolved_pn = await _resolve_party_name(erp, pt, pn) if pt in {"Customer", "Supplier"} and pn else None
        if not resolved_pn:
            raise ValueError(f"官方 Contract 往来方无效或不唯一: {pt}:{pn}")
        doc = await erp.insert("Contract", {
            "party_type": pt, "party_name": resolved_pn, "start_date": sdt,
            "contract_terms": str(c.get("contract_terms") or fname).strip(),
            **({"end_date": str(c["end_date"]).strip()} if c.get("end_date") else {}),
        })
        targets.append(("Contract", str(doc["name"])))
    raw_t = readback.get("targets") or ()
    for token in ([raw_t] if isinstance(raw_t, str) else list(raw_t)):
        dt, _, nm = str(token).partition(":")
        dt, nm = dt.strip(), nm.strip()
        if not dt or not nm:
            raise ValueError(f"归档目标格式须为 单据类型:编号（收到 {token}）")
        if dt in {"Customer", "Supplier"}:
            resolved_pn = await _resolve_party_name(erp, dt, nm)
            if not resolved_pn:
                raise ValueError(f"未找到唯一往来方 {dt}:{nm}")
            targets.append((dt, resolved_pn))
        elif dt == "Batch":
            # 批次不是提交制单据，按单号找有效单（docstatus=1）永远找不到；以前因此单块照只能挂到入库单上（#4640）。
            docs = await _resolve_batch_ref(erp, nm)
            if len(docs) != 1:
                raise ValueError(f"未找到唯一启用批次 Batch:{nm}（同号几条时写 ERPNext 里的完整批号）")
            batch = docs[0]
            if named and _batch_short(batch["name"], batch["item"]).casefold() not in named:
                raise ValueError(f"{fname} 的来源目录和文件名点名的是 {'、'.join(sorted(named)).upper()}，不是 Batch:{nm}")
            targets.append((dt, str(batch["name"])))
            batch_images[str(batch["name"])] = str(batch.get("image") or "")
        else:
            if named:
                raise ValueError(f"{fname} 是单件实物照片（来源目录和文件名点名了 {'、'.join(sorted(named)).upper()}），"
                                 f"只挂对应批次 Batch:<批号>，不挂到 {dt}:{nm}（多批共用的单会让同单其他批次的档案卡串出这张照）")
            docs = await _resolve_voucher_ref(erp, dt, nm)
            if len(docs) != 1:
                raise ValueError(f"未找到唯一有效单据 {dt}:{nm}")
            targets.append((dt, str(docs[0]["name"])))
    if required and any(_form_link(dt, nm) not in required for dt, nm in targets):
        return False
    if not targets and allow_implicit_party and not bool(readback.get("reference_only")):
        for pt, key in (("Customer", "customer"), ("Supplier", "supplier")):
            if cand := str(readback.get(key) or "").strip():
                if resolved_pn := await _resolve_party_name(erp, pt, cand):
                    targets.append((pt, resolved_pn))
    if targets:
        data = await read_evidence_file(erp, f0)
        batch_folder = profile.folders.get("Batch") if profile else None
        for dt, nm in targets:
            file_row = await _ensure_private_file(erp, dt, nm, fname, data)
            if dt == "Batch" and batch_folder:
                # 与办公同步自动归档（apply_decision）同一口径：批次上的单件照打企业配置的单件照标签、进对应文件夹，
                # 批次还没有代表图就设成代表图；档案卡按这个标签取图。
                registry = get_runtime_registry()
                classify = registry.resolve_capability("platform.operations.composition", "attachment_classification")
                apply_classifications = registry.resolve_capability(
                    "platform.operations.composition", "apply_attachment_classifications")
                change = classify(file_row, [batch_folder[0]], batch_folder[1], set_parent_image=not batch_images.get(nm))
                if change and (await apply_classifications(
                        erp, [{**change, "keep_parent_image": True}], preview=False)).get("skipped"):
                    raise ValueError(f"{fname} 挂上 {dt}:{nm} 后单件照标签没打上")
            if dt in {"Customer", "Supplier"}:
                await erp.production_reason(dt, nm, f"值班台核平办公对账单归档（{fname}）", preview=False)
        return True
    return False


def _select_current_todo_files(profile, todo_files: list[dict[str, Any]], current_fp: str) -> list[dict[str, Any]]:
    if not todo_files:
        return []
    if current_fp and profile is not None:
        cands = [profile.root / "archive/objects/sha256" / current_fp[:2] / current_fp] if len(current_fp) == 64 else list(
            (profile.root / "archive/objects/sha256" / current_fp[:2]).glob(f"{current_fp}*"))
        if len(cands) == 1 and cands[0].is_file():
            md5 = hashlib.md5(cands[0].read_bytes(), usedforsecurity=False).hexdigest()
            return [f for f in todo_files if str(f.get("content_hash") or "") == md5]
    return [todo_files[0]]


async def office_sync_duty_resolved(event: dict[str, Any], *, db: Any = None, owner_confirmation: str = "", readback: Any = None) -> bool:
    _ = db
    todo_key = str(event.get("todo_key") or "").strip()
    if not todo_key:
        return True
    erp, profile = _erp_client(), _office_profile()
    try:
        rows = await erp.list("ToDo", fields=["name", "description", "reference_type", "reference_name"],
                              filters=[["bizhub_todo_key", "=", todo_key], ["status", "=", "Open"]], live=True)
        if not rows:
            return True
        todo_name, desc = str(rows[0]["name"]), str(rows[0].get("description") or "")
        current_fp = m.group(1) if (m := _FINGERPRINT_RE.search(desc)) else ""
        if readback and current_fp and current_fp[:16] not in str(event.get("fingerprint")):
            raise ValueError("核对期间同步换进了新版原件，请 note(release=true) 放下后重领，按最新一版再核")
        todo_files = _select_current_todo_files(profile, await document_original_files(erp, "ToDo", todo_name), current_fp)
        required, unresolved = set(), False
        for link in html.fromstring(desc).xpath('//p[@data-bizhub-office-digest=$fp]/*', fp=current_fp) if current_fp else ():
            href = link.get("href")
            if not href:  # 没有有效链接的号、日期矛盾或未读全：挂单据不能消掉，须值班台整份核清、判无关或建合同。
                unresolved = True
                continue
            if dt := link.get("title"):
                docs = await _resolve_voucher_ref(erp, dt, unquote(href.rpartition("/")[2]))
                if len(docs) != 1:
                    return False
                href = _form_link(dt, docs[0]["name"])
            required.add(href)
        if unresolved and (required or not isinstance(readback, Mapping) or readback.get("targets")
                           or not (readback.get("unrelated") or readback.get("verified"))):
            return False
        if required:
            if not todo_files:
                return False
            content = await read_evidence_file(erp, {**todo_files[0], "source_sha256": current_fp})
            if readback:
                targets = readback.get("targets") if isinstance(readback, Mapping) else None
                if not targets or not await _apply_readback_archival(erp, todo_name, todo_files, {"targets": targets}, required=required):
                    return False
                readback = None  # 主动、被动都由下面按这份原件逐单回读，挂到一张不能收掉整件。
        has_owner_reply = bool(str(owner_confirmation or "").strip())
        if isinstance(readback, Mapping) and (other := str(readback.get("same_as") or "").strip()):
            # 和另一条是同一件事：那一条得真开着，关了这条才有人跟。不算核过这张表（交“已不需要”），账对上以前还按原样比。
            return other != todo_name and bool(await erp.list("ToDo", fields=["name"], live=True, filters=[
                ["name", "=", other], ["status", "=", "Open"], ["bizhub_todo_key", "like", f"{OFFICE_SYNC_SCOPE}:%"]]))
        if isinstance(readback, Mapping) and readback:
            if readback.get("unrelated") and (readback.get("targets") or readback.get("contract")):
                return False
            if readback.get("verified") and rows[0]["reference_type"] in {"Customer", "Supplier"}:  # 对账表核清了没写归档到哪，就归到它挂着的那一家
                readback = {**readback, rows[0]["reference_type"].lower(): rows[0]["reference_name"]}
            if await _apply_readback_archival(erp, todo_name, todo_files, readback, allow_implicit_party=not has_owner_reply,
                                              source_text=desc):
                return True
            if readback.get("reference_only") or readback.get("unrelated") or has_owner_reply or (unresolved and readback.get("verified") and not readback.get("contract")):
                return True
        if unresolved:
            return False
        # 被动扫描时，所有者答过话不代表已办完，仍须核实当前版本原件已归档。
        hashes = [str(f["content_hash"]) for f in todo_files if f.get("content_hash")]
        if hashes:
            linked = await erp.list("File", fields=["attached_to_doctype", "attached_to_name", "file_url", "is_private"],
                                    filters=[["content_hash", "in", hashes], ["attached_to_doctype", "!=", "ToDo"]], live=True)
            for item in linked:
                dt, nm = str(item.get("attached_to_doctype") or ""), str(item.get("attached_to_name") or "")
                if required and (_form_link(dt, nm) not in required or not await _retained(erp, [item], content)):
                    continue
                if dt in {"Customer", "Supplier", "Batch"} and nm and not required:
                    return True
                if dt and nm:
                    docs = await erp.list(dt, fields=["docstatus"], filters=[["name", "=", nm]], live=True)
                    if docs and ((dt == "Contract" and docs[0].get("docstatus") != 2) or docs[0].get("docstatus") == 1):
                        required.discard(_form_link(dt, nm))
                        if required:
                            continue
                        return True
        return False
    finally:
        await erp.close()


def office_sync_attention_behavior() -> dict[str, dict[str, Any]]:
    return {
        **{kind: {"native_kind": "待审", "duty_case_hint": _OFFICE_DUTY_HINT, "duty_resolved": office_sync_duty_resolved}
           for kind in ("voucher-review", "reconcile")},
        "offline": {"native_kind": "关注"},
    }
