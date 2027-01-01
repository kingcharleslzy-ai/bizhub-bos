"""按消息上的有效决定和目录登记选单。作废范围不延伸到同消息的其他业务。"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import document_catalog, is_preview_only
from .read_decision_store import DecisionRecord, list_decisions


class ReviewRetractionUnsupportedError(ValueError):
    """Raised when a review type cannot be safely retracted generically.

    ``needs_manual_review``：ERPNext 那边认不清或没权限，账未改动，交撤回复核由人处理。"""

    def __init__(self, message: str, *, needs_manual_review: bool = False):
        super().__init__(message)
        self.needs_manual_review = needs_manual_review


def _operations(symbol: str) -> Any:
    """运维模块依赖本模块，不能反过来直接引用：经它登记的组合能力取（和待审存取口同一种借法）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


async def _with_erp(work):
    erp = _operations("ErpClient").from_settings()
    try:
        return await work(erp)
    finally:
        await erp.close()


async def _cancel_message_documents(erp, target, message_id: int) -> list[str]:
    """只交登记的有效单，新单在前，扩展包核对版本再作废。"""
    if target.doctype not in _operations("SOURCE_MESSAGE_DOCTYPES"):
        return []
    documents = await erp.list(
        target.doctype, fields=["name", "modified"], live=True, order_by="creation desc",
        filters=[[_operations("SOURCE_MESSAGE_FIELD"), "=", str(message_id)], ["docstatus", "=", 1],
                 *([key, "=", value] for key, value in target.filters.items())],
    )
    actions = [{"op": "change", "doctype": target.doctype, "name": doc["name"], "void": True,
                "expected_modified": doc["modified"]} for doc in documents]
    if not actions:
        return []
    try:
        result = await erp.apply(actions, preview=is_preview_only())
    except _operations("LedgerCancellationPermissionDenied") as exc:
        raise ReviewRetractionUnsupportedError(
            f"新站上值班台账号没有作废这类正式单（{target.doctype}）的权限，这件转撤回复核人工处理，账未改动。",
            needs_manual_review=True,
        ) from exc
    except _operations("LedgerError") as exc:  # 账本拒收（大白话原因，如还有下游有效单）交撤回复核，不吞掉
        raise ReviewRetractionUnsupportedError(str(exc).split("：", 1)[-1]) from exc
    return list((result or {}).get("cancelled") or ())


# 仍可被执行/重放的决策状态（已执行的 consumed 也在内：恢复与重放按它重写）；待复核的
# 决策随其复核单走复核台收口，不在这里改。
_LIVE_DECISION_STATES = ("current", "consumed")


def _decision_source_refs(raw: str | None) -> set[str]:
    try:
        payload = json.loads(raw or "{}")
    except ValueError:
        return set()
    command = payload.get("owner_command") if isinstance(payload, dict) else None
    refs = command.get("source_refs") if isinstance(command, dict) else None
    return {str(ref) for ref in refs or ()}


async def live_message_type_decisions(db: AsyncSession, message_id: int, record_type: str) -> list[DecisionRecord]:
    """该消息仍有效的某类写入决策（来源是这条消息，或命令来源引用里有这条消息）。

    消息撤回与消息改判共用：作废该来源单据后，按同一份口径把已执行决策失效。"""

    ref = f"wechat:{int(message_id)}"
    # 老写法一句“来源是这条 或 决定内容里引用了这条”：ERPNext 这边分两次查再并起来，按建单时刻排。
    found = {
        row.decision_id: row
        for rows in (
            await list_decisions(record_type=record_type, states=_LIVE_DECISION_STATES,
                                 source_kind="wechat", source_id=str(int(message_id))),
            await list_decisions(record_type=record_type, states=_LIVE_DECISION_STATES,
                                 json_contains=f'"{ref}"'),
        )
        for row in rows
    }
    rows = sorted(found.values(), key=lambda row: (row.created_at is not None, row.created_at, row.decision_id))
    return [
        row
        for row in rows
        if (row.source_kind == "wechat" and str(row.source_id) == str(int(message_id)))
        or ref in _decision_source_refs(row.decision_json)
    ]


async def retract_erpnext_source_message(db: AsyncSession, *, message_id: int) -> list[str]:
    """群里撤回一条消息：按消息号把它在 ERPNext 建的、登记了直接撤回的那几类（收付款）有效单据作废。

    按这条消息还有效的决定认类型：有这类决定才作废这类的单；没有决定的消息不碰账本，作废后决定失效，
    再撤零写入。库存这类已入账的照旧开撤回复核由人处理，这里不自动作废。"""
    from .business_agent_decision_v2_service import invalidate_decision_v2

    targets = {
        record_type: spec.erpnext_message_retraction for record_type, spec in sorted(document_catalog().specs.items())
        if spec.erpnext_message_retraction is not None
        and await live_message_type_decisions(db, message_id, record_type)
    }
    if not targets:
        return []

    async def work(erp: Any) -> dict[str, list[str]]:
        return {kind: await _cancel_message_documents(erp, target, message_id) for kind, target in targets.items()}

    cancelled: list[str] = []
    for record_type, names in (await _with_erp(work)).items():
        if names:
            # 只在真作废了这条消息记的单据时让决定失效；只把它当上下文引用的别条收款不动。
            cancelled.extend(names)
            for decision in await live_message_type_decisions(db, message_id, record_type):
                await invalidate_decision_v2(db, decision_id=decision.decision_id,
                                             reason=f"source_message_recalled:{message_id}", owner_effect_retracted=True)
    return cancelled
