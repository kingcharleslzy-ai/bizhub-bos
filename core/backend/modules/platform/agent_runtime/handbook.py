"""记账手册怎么拼。“怎么记账”只有一页，在扩展包的技能目录（外面的 AI 从账本读的是同一份）；企业不一样的写在自己模块里。

两边按同一套小标题对：企业写了就用企业的，没写就用通用的；企业只留标题不写字，就是这条先不用通用那句。
为什么：以前每个读单员各抄一份，同一件事几处各改一遍，还会同时收到两句相反的话（#4956）。
"""

from __future__ import annotations

from pathlib import Path
import re

BOOKKEEPING_PAGE = Path(__file__).resolve().parents[4] / "erpnext_apps/bizhub_erp/skills/bookkeeping/SKILL.md"


def handbook_page(path: Path) -> str:
    """一页的正文。``<!-- 为什么 -->`` 只给改的人看，不发给模型。"""
    return re.sub(r"<!--.*?-->\n?", "", path.read_text(encoding="utf-8"), flags=re.S).strip()


def bookkeeping_rules(*company_pages: Path, intro: bool = True) -> str:
    """读单员收到的规矩：小标题去掉只留正文；通用页第一个小标题前的说明不发，企业页的照发。
    值班台也收这一份，企业页开头那段“你是读单助手”不给它（``intro=False``）。"""
    general, *own = (re.split(r"^### (.+)$", handbook_page(path), flags=re.M) for path in (BOOKKEEPING_PAGE, *company_pages))
    written = {title for page in own for title in page[1::2]}
    shared = [text for title, text in zip(general[1::2], general[2::2]) if title not in written]
    first, *rest = [page[::2] if intro else page[2::2] for page in own] or [[]]
    return "\n\n".join(filter(None, ("\n".join(filter(None, map(str.strip, texts))) for texts in (first, shared, *rest))))
