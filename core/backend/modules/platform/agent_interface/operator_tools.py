"""运维会话用的工具：官方 MCP（``/api/v2/mcp``）没有对应能力的才留在这里，查单、查报表一律走官方。

函数签名和说明就是工具的参数表（官方 MCP SDK 直接读，不另写一份）。启用哪些、哪些只读，由各模块清单
``surfaces.mcp_tools`` 登记。除 ``live_read_health`` 外都在线上常驻后台里跑（``tool_service``），
开发机经 ``live_tool_relay`` 转过去；账务一律交原负责方 预览 → 执行 → 回读，这里不写库、不写 SQL。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
from typing import Annotated, Any, Literal

from pydantic import Field

from .live_tool_relay import BizhubMcpError, live_read_target, truncate

# 工具结果里带原图时放这个键，stdio 服务转成 MCP 标准图片内容。
IMAGE_CONTENT_KEY = "_mcp_image_content"
RUNS_ON_CALLER = frozenset({"live_read_health"})

Mode = Literal["preview", "apply"]
PreviewHash = Annotated[str, Field(description="preview_hash returned by mode=preview; required for mode=apply.")]
AllowWrite = Annotated[bool, Field(description="Must be true for mode=apply.")]
MessageId = Annotated[int, Field(ge=1)]


def _confirm_write(mode: str, allow_business_write: bool) -> None:
    if mode not in {"preview", "apply"}:
        raise BizhubMcpError("invalid_mode", "mode must be preview or apply")
    if mode == "apply" and allow_business_write is not True:
        raise BizhubMcpError("business_write_not_confirmed", "set allow_business_write=true to apply")


def _sessions() -> Any:
    from backend.database import async_session

    return async_session


async def duty_board(
    action: Literal["next", "note", "ask", "rerun", "finish", "handoffs", "fixed", "escalate", "beat"],
    preview: Annotated[bool | None, Field(description="action=next: show without claiming.")] = None,
    preview_all: Annotated[bool | None, Field(description="action=next: release check only; assemble every claimable or paused case without claiming or heartbeat, report failures.")] = None,
    task_id: Annotated[str | None, Field(description="The ToDo number returned by action=next.")] = None,
    claim_token: str | None = None,
    note: str | None = None,
    release: bool | None = None,
    after: Annotated[str | None, Field(description="action=note release=true: task_id of the other task this one waits for; it is offered again once that one is done.")] = None,
    question: Annotated[str | None, Field(description="Plain Chinese for the owner in three short lines (what you verified / where it is stuck / your recommendation with a short reason), under 200 characters; no document numbers, account codes, row numbers, field names or English codes (keep those in your note).")] = None,
    suggestions: Annotated[list[str] | None, Field(description="At most 3 short decisions (15-25 characters each: the business choice and its direct effect, no accounting steps), the recommended one first; 先挂着 is added automatically.")] = None,
    hint: Annotated[str | None, Field(description="Clarification the employee agent reads on rerun.")] = None,
    review_id: Annotated[int | None, Field(description="action=rerun: defaults to the task's own review.")] = None,
    source_message_ids: Annotated[list[int] | None, Field(description="action=rerun: same-group source messages the hint relies on that the review's own batch lacks (e.g. a later correction); they join the employee's re-read.")] = None,
    outcome: Annotated[Literal["done", "dev", "not_needed", "shelved", "watch"] | None, Field(description="watch = an open anomaly that is waiting for something to arrive (needs wait): it becomes 关注 and turns back into an anomaly if it has not arrived by that date.")] = None,
    wait: Annotated[dict[str, Any] | None, Field(description='action=finish outcome=watch: {"for": what it waits for, "until": latest date YYYY-MM-DD, "gap": a difference the arrival would not settle, empty when none; a real difference is refused}.')] = None,
    summary: str | None = None,
    readback: Annotated[Any, Field(description="action=finish outcome=done: the Owner's formal readback.")] = None,
    related_reply_id: Annotated[str | None, Field(description="For shelved only: the original owner reply id (owner_words id) on the same verified work item.")] = None,
    dev_level: Annotated[Literal["config", "private", "generic"] | None, Field(description="action=finish outcome=dev: config = ERPNext setting/field the duty desk cannot change itself; private = this company's private extension needs a rule or code; generic = the shared extension. Unsure = the higher level (generic is the default).")] = None,
    same_as: Annotated[str | None, Field(description="action=finish outcome=dev: task_id from the claim's open_dev_handoffs when this is the same program gap as that earlier handoff (same failing entry and reason, even on another document or a re-read of the same messages); it joins that handoff's issue instead of opening a new one. Leave empty when it is a different problem.")] = None,
    owner_notice: Annotated[str | None, Field(description="action=finish outcome=done after changing posted data for the owner: one plain sentence telling the owner what was changed (shown in his handled list).")] = None,
    since: Annotated[str | None, Field(description="action=handoffs (read-only): ISO time; list dev handoffs finished after it.")] = None,
    task_key: Annotated[str | None, Field(description="action=escalate / fixed: the dev handoff's task_key from action=handoffs.")] = None,
    issue: Annotated[int | None, Field(description="action=fixed: the closed dev-handoff issue number.")] = None,
    commit: Annotated[str | None, Field(description="action=fixed: the fix commit now live (empty when the issue was closed without a fix).")] = None,
    job: Annotated[Literal["dev_handoffs", "private_fix"] | None, Field(description="action=beat: the hourly Mac job reporting one finished round (its heartbeat).")] = None,
) -> dict[str, Any]:
    """The duty board for one-shot duty agents: each start does one case and exits.

    Cases are ERPNext ToDos; progress, questions and owner replies are comments on them.
    action=next atomically claims the next case (owner-answered first, then new pending reviews / attention
    needing judgment / technical failures, then released ones) and returns the case references (read them with
    platform_query_fact), the owner's words and the task's notes; preview=true only shows what would be claimed.
    With the returned task_id + claim_token: action=note records progress (release=true puts the case back
    without a result); action=ask records one plain-Chinese question on the ToDo and reassigns it to the owner,
    who reads it on the web list; the task waits until the owner replies; action=rerun makes the employee agent
    re-read with a text hint (a quarantined WeChat task recovers the failed members of its own batch without
    review_id or source_message_ids); action=finish ends it as done (with the Owner's formal readback), dev (a
    program problem, kept off the owner's list), not_needed (the source is formally closed) or shelved (the owner
    asked to wait or event.standing_hold applies, leaving the source open). Use related_reply_id only after
    confirming the same object, operation and blocker, with no newer evidence.
    action=handoffs (read-only, no claim) lists dev handoffs with the live code_version; action=fixed is for the
    hourly Mac job once the handoff's issue is closed and its fix is live; action=escalate is for the private-fix
    worker when a tier-2 fix fails. This carries the hold only: business writes go through the Owner tools."""

    options = {key: value for key, value in locals().items() if key != "action" and value is not None}
    from backend.modules.platform.message_operations.public import call_duty_board

    async with _sessions()() as session:
        try:
            return {"result": await call_duty_board(session, action=action, **options)}
        except (ValueError, LookupError, PermissionError) as exc:
            await session.rollback()
            raise BizhubMcpError("duty_board_rejected", str(exc)) from exc


async def platform_query_fact(
    fact_id: Annotated[str, Field(description="Registered fact; empty lists all of them with their params.")] = "",
    params: Annotated[dict[str, Any] | None, Field(description="That fact's params.")] = None,
) -> dict[str, Any]:
    """Answer one registered business fact (duty case context, WeChat message detail and group search, mail detail,
    open anomalies, daily health): read-only, with the scope queried, sources, caliber notes and freshness.
    ERPNext documents and reports are not here: read those with the erpnext MCP server."""

    from .business_fact_query_service import BusinessFactQueryError, list_queryable_facts, run_fact_query

    if not fact_id:
        return {"mode": "list", "facts": list_queryable_facts()}
    try:
        async with _sessions()() as session:
            return {"mode": "fact", **await run_fact_query(session, fact_id=fact_id, params=params or {})}
    except BusinessFactQueryError as exc:
        # 缺什么参数、有哪些事实，随错误一起给，调用方不用再查一次。
        hints = [f"{key}={json.dumps(exc.detail[key], ensure_ascii=False, default=str)}"
                 for key in ("required_params", "allowed_params", "example_params", "known_fact_ids", "example_questions")
                 if exc.detail.get(key)]
        raise BizhubMcpError(exc.code, " | ".join([exc.message, *hints])) from exc


async def agent_view_source_images(
    message_id: MessageId,
    before: Annotated[int, Field(ge=0, le=20)] = 8,
    after: Annotated[int, Field(ge=0, le=20)] = 8,
) -> dict[str, Any]:
    """Original images of one business-group source message plus the messages just before and after it in the same
    group, in time order with message id, time, sender and any text. Images come back as MCP image content for this
    session's model only: nothing is stored, cached or logged. At most 30 images; the anchor's images come first."""

    from backend.modules.platform.agent_runtime.public import (
        BusinessAgentSourceImageRecheckError,
        read_source_image_batch,
    )
    from .bot_mcp_http import separate_source_images

    async with _sessions()() as session:
        try:
            batch = await read_source_image_batch(session, message_id=message_id, before=before, after=after)
        except BusinessAgentSourceImageRecheckError as exc:
            raise BizhubMcpError("source_images_read_failed", str(exc)) from exc
        await session.rollback()
    images = separate_source_images(batch)
    return {**batch, IMAGE_CONTENT_KEY: images}


async def agent_recheck_source_image_fact(
    message_id: MessageId,
    metadata_only: Annotated[bool, Field(description="Only canonical source/media metadata, no model call.")] = False,
    source_text_only: Annotated[bool, Field(description="With record_type: literal original page text including table headers/rows and handwritten qualifications; omit field, subject_ref and item_index. Source evidence, not a verified Owner field.")] = False,
    record_type: str = "",
    field: Annotated[str, Field(description="Exact field path; for a collection prefer entries[0].weight_g. An entries[].weight_g template requires item_index unless the Owner registers a safe row label.")] = "",
    subject_ref: Annotated[str, Field(description="Owner-registered independent row label only; a candidate crystal number/name does not replace a structural row index.")] = "",
    item_index: Annotated[int | None, Field(ge=0, le=500, description="0-based original image row index, required with a [] field template when no registered independent row label exists.")] = None,
) -> dict[str, Any]:
    """Blind-read one field from one exact WeChat source image with the independent visual verifier. Stored OCR and
    formal candidate values are excluded from the visual request. Read-only; returns the image hash and an evidence
    reference. record_type and field are required unless metadata_only or source_text_only is set."""

    from backend.modules.platform.agent_runtime.public import (
        BusinessAgentSourceImageRecheckError,
        read_source_metadata,
        recheck_source_image_fact,
    )

    if metadata_only and source_text_only:
        raise BizhubMcpError("source_image_recheck_mode_conflict", "metadata_only and source_text_only are exclusive")
    async with _sessions()() as session:
        try:
            result = await read_source_metadata(session, message_id=message_id) if metadata_only else (
                await recheck_source_image_fact(
                    session, message_id=message_id, record_type=record_type, field=field, subject_ref=subject_ref,
                    source_text_only=source_text_only, item_index=item_index))
        except BusinessAgentSourceImageRecheckError as exc:
            raise BizhubMcpError("source_image_recheck_failed", str(exc)) from exc
        await session.rollback()
    return {"result": result}


async def agent_continue_answered_review(
    event_key: str,
    mode: Mode = "apply",
    review_id: Annotated[int, Field(description="Required for a WeChat Review; a mail Review needs only the answer.")] = 0,
    source_message_id: int = 0,
    answer_id: Annotated[str, Field(description="owner-words:<id> with answer_text = the exact text of that owner_words/owner_replies entry from duty_board (the owner's own words are the authority); or source-evidence:<id>[,<id>...] naming the source messages you re-read yourself, with answer_text = your one-sentence finding.")] = "",
    answer_text: str = "",
    resolution: Annotated[dict[str, Any] | None, Field(description=(
        "disposition: apply | ignore_source. record_type: only to reclassify a wrong top-level type. "
        "field_updates: JSON Pointers relative to editable_owner_command.payload (e.g. /items/0/weight_g), only facts "
        "the answer or your source evidence establishes. confirm_as_is: true only when the answer says 按原样入账, with "
        "disposition=apply and nothing else. business_action: {action_id, arguments}, one action registered by the "
        "Review's Owner. master_data: [{domain: party|product|spec|unit|material, canonical_name or formal_ref "
        "(domain:id of an existing object), attributes, bind_paths (pointers to empty identifier fields, never name "
        "fields)}]. occurrence_decision: distinct, only when the owner's words say this is another occurrence; same, only when the card itself offers it (goods stay, what is missing gets filled in). "
        "use_current_source_candidate: true takes the server's unique persisted re-read of the same source as baseline. "
        "slice_inventory_stocktake: {spec_path, sale_quantity_path, stocktake_date, uncoated_quantity, coated_quantity, "
        "coating_outstanding_quantity, expected_balance_quantity}."))] = None,
    allow_business_write: AllowWrite = False,
) -> dict[str, Any]:
    """Apply the owner's recorded words, or the finding from source messages you re-read, to one pending Review through
    its own Owner's preview -> apply -> readback in one transaction. mode=preview without resolution lists the
    registered fields and actions; with resolution it is a read-only Owner preview."""

    from backend.modules.platform.agent_runtime.public import run_answered_wechat_review_transaction
    from backend.modules.platform.source_ingress.public import refresh_wechat_presentations_for_sources_safely
    from .mcp_capabilities import answered_review_inventory

    _confirm_write(mode, allow_business_write)
    return {"result": await run_answered_wechat_review_transaction(
        _sessions(), event_key=event_key, review_id=review_id, source_message_id=source_message_id,
        answer_id=answer_id, answer_text=answer_text, resolution=resolution or {}, mode=mode,
        inventory_provider=answered_review_inventory(),
        refresh_presentations=refresh_wechat_presentations_for_sources_safely)}


async def agent_relay_owner_correction(
    dataset_key: Annotated[str, Field(description="Edit dataset key or table name, e.g. sales_money.payment.")],
    row_key: Annotated[str, Field(description="Row key as the edit dataset names it; empty with create.")],
    patch: Annotated[dict[str, Any], Field(description="Only the fields to change; {} with void.")],
    owner_quote: Annotated[str, Field(description="The owner's words verbatim (requested_by=owner); the request's content when requested_by names someone else; or with evidence ids your one-sentence finding.")],
    relay_agent: Annotated[str, Field(description="Short agent name: claude_code, codex, zcode, ...")],
    mode: Mode,
    expected_original: Annotated[dict[str, Any] | None, Field(description="Current value you saw for every patched field; a changed row is rejected. Not needed for erpnext.document: check the before values in the preview.")] = None,
    requested_by: Annotated[str, Field(max_length=40, description="Whose words owner_quote is: owner for the owner's own words; otherwise who asked for it, e.g. 总管, 值班台. Required unless evidence ids are given.")] = "",
    evidence_message_ids: Annotated[list[int] | None, Field(description="Source messages you re-read that prove the change, instead of owner words.")] = None,
    evidence_mail_ids: Annotated[list[int] | None, Field(description="Source emails (mail archive numbers) you re-read that prove the change, instead of owner words.")] = None,
    void: Annotated[bool, Field(description="Void this row instead of patching it.")] = False,
    create: Annotated[bool, Field(description="Add one new record; patch holds its fields, expected_original and row_key are empty.")] = False,
    current_names: Annotated[bool, Field(description="true when every document name you give was read from the current ERPNext site: used as given. Omit for a name saved before the site switch, which is first matched to the document that carries it as its old name.")] = False,
    same_matter: Annotated[str, Field(description="erpnext.document only: the row_key returned by the first apply, when this change is another part of that same request; the company activity page then shows them as one item.")] = "",
    relay_session_ref: str = "",
    expected_preview_hash: PreviewHash = "",
    allow_business_write: AllowWrite = False,
) -> dict[str, Any]:
    """The one entry for changing already-booked business data. Registered datasets: agent_list_correction_datasets. Any
    other ERPNext document goes through dataset erpnext.document (row_key "<DocType>:<name>", patch
    {"fields": {field: value}, "rows": [{"row": child row name, field: value}]}): a submitted one is cancelled and
    amended, an unsubmitted one saved in place; every written field and the voucher's ledger balance are read back in
    the same transaction and any mismatch rolls back. Users, roles, permissions and settings are not edited there.
    mode=preview first (tried in full, then rolled back), then mode=apply with its preview_hash."""

    from backend.modules.platform.evidence.public import run_owner_correction_relay

    _confirm_write(mode, allow_business_write)
    return {"result": await run_owner_correction_relay(
        _sessions(), dataset_key=dataset_key, row_key=row_key, patch=patch, expected_original=expected_original,
        owner_quote=owner_quote, relay_agent=relay_agent, relay_session_ref=relay_session_ref or None, mode=mode,
        expected_preview_hash=expected_preview_hash or None, void=void,
        create=create, use_current_names=current_names,
        evidence_message_ids=evidence_message_ids or [], evidence_mail_ids=evidence_mail_ids or [],
        requested_by=requested_by or None, same_matter=same_matter)}


async def agent_list_correction_datasets(
    dataset_key: Annotated[str, Field(description="Optional: one dataset key to read.")] = "",
) -> dict[str, Any]:
    """What agent_relay_owner_correction can change, from the same registration the pages use: each dataset's Chinese
    name, row_key form, whether a row can be edited / voided / added, its fields with type and label,
    required fields, cells that cannot be changed with the reason, and the Owner's hint."""

    from .bot_mcp_http import correction_dataset_rows

    rows = correction_dataset_rows(dataset_key)
    if not rows:
        raise BizhubMcpError("correction_dataset_unknown", f"not a registered edit dataset: {dataset_key}")
    return {"count": len(rows), "datasets": rows}


async def agent_relay_owner_work_item_action(
    item_key: Annotated[str, Field(description="Todo item_key, e.g. review:mail:<mail_id>, review:wechat:<review_id>, attention:<observation_key>.")],
    action_id: Annotated[str, Field(description="One of the item's listed actions.")],
    owner_quote: Annotated[str, Field(description="The owner's own words about this item, verbatim.")],
    relay_agent: Annotated[str, Field(description="Short agent name: claude_code, codex, zcode, ...")],
    mode: Mode,
    requested_by: Annotated[str, Field(description="Must be owner: you state these are the owner's own words about this item.")] = "",
    note: Annotated[str | None, Field(description="Optional extra words; required for handoff.")] = None,
    watch_until: Annotated[str | None, Field(description="For as_is on a numbered ToDo only: agreed last day to wait (YYYY-MM-DD). Omit for the usual duration.")] = None,
    relay_session_ref: str = "",
    expected_preview_hash: PreviewHash = "",
    allow_business_write: AllowWrite = False,
) -> dict[str, Any]:
    """Apply the owner's explicit choice on one item of the unified todo list (要你处理) through the same action entry
    the web card, WeChat reply and director card use. Each item lists its own actions (actions[].action_id). Only the
    owner's words about this item are accepted; an answer given for another item or a general rule goes through
    agent_relay_owner_correction or the duty desk. mode=preview first, then mode=apply with its preview_hash. Never
    choose an action the owner did not state."""

    from backend.modules.platform.agent_runtime.public import run_owner_work_item_action_relay

    _confirm_write(mode, allow_business_write)
    return {"result": await run_owner_work_item_action_relay(
        _sessions(), item_key=item_key, action_id=action_id, note=note, mode=mode, owner_quote=owner_quote,
        edits={"watch_until": watch_until} if watch_until is not None else None,
        relay_agent=relay_agent, relay_session_ref=relay_session_ref or None,
        expected_preview_hash=expected_preview_hash or None, requested_by=requested_by or None)}


async def live_read_health() -> dict[str, Any]:
    """Live runtime health and the canonical deployment marker map, read over SSH from this machine (works while the
    live backend is down, which is when it is needed). Do not guess marker filenames under the backend root."""

    host, root = live_read_target()
    command = (f"set -eu; set -a; . {root}/live.env; set +a; cd {root}/repo; {root}/.venv/bin/python "
               f"scripts/check_tencent_live_runtime_health.py --backend-root {root} --repo-root {root}/repo --json")
    done = await asyncio.to_thread(subprocess.run, ["ssh", host, command], stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, timeout=120)
    try:
        report = {"json": json.loads(done.stdout)}
    except json.JSONDecodeError:
        report = {"stdout": truncate(done.stdout, 2500), "stderr": truncate(done.stderr, 1000)}
    return {"status": "success" if done.returncode == 0 else "failed", "returncode": done.returncode, **report}


def operator_tools(*, read_only: bool = False, duty_desk: bool = False) -> dict[str, tuple[Any, bool]]:
    """各模块清单登记、这里实现的工具：名字 → （函数，是否只读）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return {
        name: (globals()[name], bool(item.get("read_only")))
        for name, item in get_runtime_registry().mcp_tool_declarations().items()
        if (item.get("read_only") or not read_only) and ("duty_desk" in item or not duty_desk)
    }


async def run_operator_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """在本进程执行一个工具。``target``、``allow_subprocess`` 是旧客户端的写法，忽略。"""
    arguments = {key: value for key, value in arguments.items() if key not in {"target", "allow_subprocess"}}
    function = operator_tools()[name][0]
    try:
        inspect.signature(function).bind(**arguments)
    except TypeError as exc:
        raise BizhubMcpError("invalid_arguments", f"{name}: {exc}") from exc
    return await function(**arguments)


__all__ = ["IMAGE_CONTENT_KEY", "RUNS_ON_CALLER", "operator_tools", "run_operator_tool"]
