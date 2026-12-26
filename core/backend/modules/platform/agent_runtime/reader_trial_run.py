"""同类已办旧单只读试跑（三方合议 4.4“怎样试”）：改读单说明、主档或别名之前，拿已办件和同类最近几件比一比。

两种试法，走的都是正式读单那条链（同一份说明、同一套整理和负责方预览）：
- 不给说明：用当时模型交的那几条，按现在的账再核一遍，列出现在核不过的。不调模型。
- 给一段候选说明：把说明当“带提示重读”的提示交给读单，真重读，和当时交的逐栏比。先报要读几件，本人点头才调；
  模型只见原件和本人看得到的正式单，不给执行工具。

两种都不产生新正式决定、业务草稿、消息回执、待办或外发：不改读单状态、不记评论、不写单据，整段在只读预演上下文里跑。
只拿本人有权看原件的那几件。不能承诺重建旧时余额：主档和余量按现在的算，变化照实标出来。
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from backend.config import settings

MAX_SAMPLES = 5
_DONE_STATES = ("pending_review", "parsed", "reviewed", "imported")
_WORDS = ("notes", "reason_zh")  # 模型自己写的话，每次措辞都不同，不比


async def _read_batch(message: Any) -> dict[str, Any]:
    """当时读这条的那一批：一起读的来源号，和模型交的几条。没有就是空的。"""
    from .agent_runtime_bindings import GENERIC_READER
    from .source_cluster_store import latest_cluster_for_source

    batch = await latest_cluster_for_source(f"wechat:{message.id}", agent_name=GENERIC_READER, blobs=("result_json",))
    result = json.loads(batch.result_json or "{}") if batch else {}
    read = (result.get("inference_tool_trace") or {}).get("simple_reader") or {}
    refs = [item["source_ref"] for item in (result.get("semantic_candidates") or {}).get("source_coverage") or []]
    return {"sources": sorted({int(ref.split(":")[1]) for ref in refs}), "records": read["records"],
            "not_recorded": read.get("not_recorded") or []} if refs and read.get("records") else {}


def compare(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """当时交的几条和这次交的几条比：少了、多了，或同一种单上哪几栏不同。"""
    from .review_reason_presentation import field_label_zh

    def spread(item):
        """明细一行行摊开比：整张明细当一栏，只说得出“这条记录不同”，看不出哪行哪个数变了。"""
        rows = {name: value for name, value in (item.get("facts") or {}).items() if isinstance(value, list) and value and isinstance(value[0], dict)}
        return {**{name: value for name, value in (item.get("facts") or {}).items() if name not in rows},
                **{f"{name}[{index}].{leaf}": value for name, lines in rows.items() for index, line in enumerate(lines) for leaf, value in line.items()}}

    def differs(old, new):
        was, now = spread(old), spread(new)
        return [(name, was.get(name) or "空", now.get(name) or "空") for name in sorted({*was, *now})
                if name.rpartition(".")[2] not in _WORDS and (was.get(name) or None) != (now.get(name) or None)]

    rest, changes = list(after), []
    for old in before:
        same = [new for new in rest if (new["record_type"], new["action"]) == (old["record_type"], old["action"])]
        if not same:
            changes.append({"kind": "当时交的有一条这次没有"})
            continue
        new = min(same, key=lambda item: len(differs(old, item)))
        rest.remove(new)
        changes += [{"kind": f"{field_label_zh(name, record_type=old['record_type'])}当时是“{was}”，这次是“{now}”"} for name, was, now in differs(old, new)]
    return changes + [{"kind": "这次多出一条"} for _ in rest]


async def _try(erp: Any, batch: dict[str, Any], instructions: str) -> list[dict[str, Any]]:
    """把那一批照正式读法再走一遍，回和当时不一样的地方。"""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from backend.database import async_session
    from .agent_runtime_bindings import GENERIC_READER, binding_for_agent
    from .business_agent_semantic_group_runtime import (
        _GroupPreparation, build_semantic_group_manifest, semantic_group_model_config, snapshot_semantic_source_message,
    )
    from .business_agent_semantic_inference import read_semantic_knowledge
    from .contributions import with_clarifications
    from .erpnext_read_tools import READ_TOOLS, DirectErpReadSession
    from .original_source_read import source_message_store
    from .simple_reader import records_to_semantic_payload, run_simple_reader

    binding = binding_for_agent(GENERIC_READER)
    messages = [message for _, message in sorted((await source_message_store().get_messages(batch["sources"])).items())]
    rows, model_config = [snapshot_semantic_source_message(message) for message in messages], semantic_group_model_config(binding.adapter)
    with TemporaryDirectory(prefix="trial-reread-") as folder:
        manifest = await build_semantic_group_manifest(
            rows, adapter=binding.adapter, business_date=binding.resolve_business_date(messages[0]) or "", erp=erp, originals_dir=Path(folder))
        knowledge = with_clarifications(read_semantic_knowledge(manifest=manifest), [instructions])
        async with async_session() as db:
            preparation = _GroupPreparation(db=db, adapter=binding.adapter, manifest=manifest, rows=rows, windows=None, model_config=model_config,
                                            artifact_dir=Path(folder), sdk_settings=None, use_sdk=True, knowledge=knowledge)
            if not instructions:
                failures = await preparation.check_candidates(records_to_semantic_payload(
                    agent_name=GENERIC_READER, manifest=manifest, records=batch["records"], not_recorded=batch["not_recorded"]), {})
                return [{"kind": failure.detail_zh or failure.reason} for failure in failures]
            read = await run_simple_reader(
                db=db, manifest=manifest, windows=None, model_config=model_config, request_id=Path(folder).name, prior_context=None,
                knowledge=knowledge, visual_view_dir=Path(folder) / "views", check_candidates=preparation.check_candidates,
                group_title=preparation.group_title,
                erp_server_factory=lambda: DirectErpReadSession(role="reader", erp=erp._client, allowed_tools=READ_TOOLS))
    return compare(batch["records"], read.tool_bundle["simple_reader"]["records"])


def cost_token(actor: str, message_ids: list[int], instructions: str) -> str:
    """付费重读的确认指纹：本人、这一批原件、这段说明三样绑在一起；换了哪样都要重新看额度、重新点头。"""
    import hashlib

    return hashlib.sha256(json.dumps([actor, sorted(int(i) for i in message_ids), str(instructions or "").strip()],
                                     ensure_ascii=False).encode()).hexdigest()


async def trial_reread(*, message_ids: list[int], actor: str, can_read: Callable[[Any], Awaitable[bool]],
                       open_erp: Callable[[], Awaitable[Any]], instructions: str = "", confirm_token: str = "",
                       sample: int = 3) -> dict[str, Any]:
    """拿点名的已办件加同类最近几件（同一群/渠道）只读试跑。

    ``instructions`` 为空＝用当时交的几条按现在的账核；不为空＝带这段说明真重读，``confirm_token`` 对上才调模型，
    不点头只回要读几件。"""
    from backend.kernel.runtime.public import preview_only
    from .original_source_read import source_message_store

    if not settings.generic_runtime:
        raise PermissionError("旧单试跑先在通用档案上线")
    store = source_message_store()
    named = [m for m in (await store.get_messages(sorted({int(i) for i in message_ids}))).values()]
    if not named:
        raise ValueError("请点名至少一件已办的单")
    picked: dict[int, Any] = {int(m.id): m for m in named}
    for group in sorted({m.group_name for m in named}):
        for message in await store.list_messages(groups=[group], states=_DONE_STATES, newest_first=True,
                                                 limit=max(0, min(int(sample), MAX_SAMPLES)) + len(named)):
            if len(picked) >= len(named) + max(0, min(int(sample), MAX_SAMPLES)):
                break
            picked.setdefault(int(message.id), message)
    rows, batches, skipped = [], {}, []
    for message in picked.values():
        batches[message.id] = await _read_batch(message) if message.parse_status in _DONE_STATES else {}
        if not batches[message.id]:
            skipped.append({"message": int(message.id), "reason": "还没读完或没有存下的读数"})
        elif not await can_read(message):
            skipped.append({"message": int(message.id), "reason": "你没有看这件原件的权限"})
        else:
            rows.append(message)
    model_mode = bool(str(instructions or "").strip())
    estimate = {"requests": len(rows) if model_mode else 0}
    token = cost_token(actor, [int(m.id) for m in rows], instructions)
    if model_mode and confirm_token != token:
        # 没点头，或点头时的那批原件、说明和现在抽到的不一样（换了消息号、改了说明、同群又办完了新件）：重新请本人确认试读件数。
        return {"status": "needs_cost_confirmation", "mode": "model", "estimate": estimate,
                "messages": [int(m.id) for m in rows], "skipped": skipped, "confirm_token": token}
    # 用本人登录连接读原单和主档：本人看不到的单子，试跑也看不到（不借后台账号）。
    erp = await open_erp()
    results = []
    try:
        with preview_only():
            for message in rows:
                changes = await _try(erp, batches[message.id], str(instructions or "").strip())
                results.append({"message": int(message.id), "group": message.group_name, "same": not changes, "changes": changes})
    finally:
        await erp.close()
    return {"status": "ok", "mode": "model" if model_mode else "mapping", "estimate": estimate,
            "results": results, "skipped": skipped,
            "note": "只读试跑：没有改读单状态、没有写单据、待办、评论或回执；主档和余量按现在的算。"}


__all__ = ["compare", "cost_token", "trial_reread"]
