"""往来方合并。

往来方合并：单据都在 ERPNext，由主档写口在一个请求里原生合并客户、供应商（单据链接随之迁），
并掉的老编号挂进继任那家的老主档编号子表（总管 11-25 定 E）。老库单据冻结，不再改挂、不再数老表。
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.master_data.public import run_standard_read, run_standard_write, writes
from backend.modules.platform.agent_runtime.public import require_core_business_modules

from .policy import master_data_entry_policy


HISTORICAL_GOVERNANCE_CONTRACT_VERSION = "bizhub-master-data-historical-governance.v1"


def _party_id(canonical_ref: str) -> int:
    prefix, separator, raw_id = str(canonical_ref or "").partition(":")
    if prefix != "party" or separator != ":" or not raw_id.isdigit():
        raise ValueError("party canonical reference is invalid")
    return int(raw_id)


def _plan(connection, source, target, remember):
    return writes.merge_party_plan(connection, source_party_id=_party_id(source), target_party_id=_party_id(target),
                                   remember_source_as_alias=remember)


async def preview_business_party_merge(db: AsyncSession, *, source_canonical_ref: str, target_canonical_ref: str,
                                       remember_source_as_alias: bool = True) -> dict[str, Any]:
    plan = await run_standard_read(db, lambda c: _plan(c, source_canonical_ref, target_canonical_ref, remember_source_as_alias))
    return {"contractVersion": HISTORICAL_GOVERNANCE_CONTRACT_VERSION,
            "sourceCanonicalRef": source_canonical_ref, "targetCanonicalRef": target_canonical_ref,
            "rememberSourceAsAlias": remember_source_as_alias,
            "previewToken": json.dumps(plan["versions"], sort_keys=True), "rolesAdded": plan["roles_added"],
            "sourceCanonicalLabel": plan["source"]["canonical_name"], "targetCanonicalLabel": plan["target"]["canonical_name"]}


async def apply_business_party_merge(db: AsyncSession, *, source_canonical_ref: str, target_canonical_ref: str,
                                     preview_token: str, reviewer: str, review_note: str,
                                     remember_source_as_alias: bool = True, commit: bool = True) -> dict[str, Any]:
    """同一主体在预览后可能新增另一种身份。核对档名齐全后，用原预览时间交账本锁定复核。"""
    require_core_business_modules(master_data_entry_policy().required_business_modules)
    versions = json.loads(preview_token)

    def merge(connection):
        plan = _plan(connection, source_canonical_ref, target_canonical_ref, remember_source_as_alias)
        for side in ("source", "target"):
            names = {k: row[0] for k, row in plan["versions"][side].items()}
            if not names or names != {k: row[0] for k, row in versions[side].items()} or versions["remember"] != remember_source_as_alias:
                raise ValueError("这两家的资料在您看过以后又改过，请重新看一遍")
        plan["versions"] = versions
        writes.merge_party_master_data(connection, plan)
        target = plan["target"]
        writes.record_governance_action(
            connection, source_kind="business_parties", source_field="canonical_ref", domain="party",
            entity_id=int(target["id"]), label=target["canonical_name"], reviewer=reviewer, review_note=review_note)
        return {"contractVersion": HISTORICAL_GOVERNANCE_CONTRACT_VERSION, "actionKey": f"mdg-{uuid.uuid4().hex}",
                "sourceCanonicalRef": source_canonical_ref, "targetCanonicalRef": target_canonical_ref,
                "rememberSourceAsAlias": remember_source_as_alias,
                "status": "applied", "targetCanonicalLabel": target["canonical_name"]}

    return await run_standard_write(db, merge)
