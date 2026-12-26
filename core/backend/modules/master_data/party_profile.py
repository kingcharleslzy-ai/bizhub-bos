"""Shared presentation labels and wordings of formal business parties."""

from __future__ import annotations

from collections import defaultdict
from types import SimpleNamespace
from typing import Any, Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from . import lookup
from .matching import normalize_identity as normalize_master_text
from .session_entry import run_standard_read
from .source import master_source


def _display_label(canonical_name: str, contacts: Iterable[Any]) -> str:
    canonical = str(canonical_name or "").strip()
    ordered = sorted(
        (
            row
            for row in contacts
            if row.status == "active" and str(row.contact_name or "").strip()
        ),
        key=lambda row: (
            0 if "经理" in str(row.contact_role or "") else 1,
            int(row.id or 0),
        ),
    )
    if not ordered:
        return canonical
    contact = str(ordered[0].contact_name).strip()
    if normalize_master_text(contact) in normalize_master_text(canonical):
        return canonical
    return f"{canonical} · {contact}"


async def load_party_display_labels(
    db: AsyncSession,
    party_ids: Iterable[int | None],
) -> dict[int, str]:
    """Return the one customer-facing label derived from the formal party row."""

    clean_ids = sorted({int(value) for value in party_ids if value not in (None, "")})
    if not clean_ids:
        return {}

    def read(connection) -> dict[int, str]:
        # 经主档取数口，不直读老表；联系人一次取齐再按往来方分（逐家问在全量历史站上一家一趟 ERPNext）。
        source, contacts = master_source(connection), defaultdict(list)
        for contact in source.active_contacts():
            contacts[int(contact["party_id"] or 0)].append(SimpleNamespace(**contact))
        return {
            int(party["id"]): _display_label(party["canonical_name"], contacts.get(int(party["id"]), []))
            for party in source.rows_by_ids("business_parties", clean_ids)
        }

    return await run_standard_read(db, read)


async def load_party_alias_canonical_map(db: AsyncSession) -> dict[str, int]:
    """Map every formal party wording onto its party id (the shared strict index).

    Keys are the master-data format key of the canonical name, legal name and
    every confirmed alias of an active party; a wording two parties share is
    left out, so a caller never folds an ambiguous wording onto one party and
    keeps its own comparison for anything the formal tables do not close.
    """

    index = await run_standard_read(db, lambda connection: lookup.party_name_ids(connection))
    return {key: next(iter(ids)) for key, ids in index.items() if len(ids) == 1}


async def load_party_role_scoped_name(db: AsyncSession, party_id: int | None, *, role_scope: str) -> str:
    """写单时一个往来方用的正式名称；没有或已停用回空。各角色都用同一个正式名（``role_scope`` 只说明调用方是谁）。"""

    if party_id in (None, ""):
        return ""

    def read(connection) -> str:
        row = master_source(connection).entity("business_parties", int(party_id))
        return str(row["canonical_name"] or "").strip() if row is not None and row["status"] == "active" else ""

    return await run_standard_read(db, read)
