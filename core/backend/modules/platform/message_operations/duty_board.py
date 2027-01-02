"""值班任务板：值班大模型每次启动领一件、记进度、问所有者、交结果，做完就走。

任务记在 ERPNext 自带的待办和评论上（``duty_todo_store``），不另建表：

- 有哪些事：各模块登记的 ``surfaces.duty_desk_sources``（待审单、需要人判断的异常、技术失败），领的时候现读；
- 来源在我们小库里的事（读单待审、技术失败）同步成值班台自己的编号待办，派给值班台；
  来源本来就是 ERPNext 编号待办的（异常、库存和销售待审），值班台只在那条待办下记评论；
- 案情：只给引用（登记的案情事实 + 编号），由大模型用 ``platform_query_fact`` 等现成工具去读；
- 问所有者：在待办下记一条“值班台问你”的评论，值班台自己的待办改派给所有者，他在页面“要你处理”里看（不发微信）；
- 所有者的回话：在那条待办下记成“所有者”评论（网页卡片、代理转交都走 ``record_owner_words``），
  或者他直接在桌面版那条待办下面写；值班台自己的待办随之改派回值班台；
- 业务写入不在这里：照旧经各负责方 预览 → 执行 → 回读；这里只记任务进度。

2026-11-26 以前的值班任务记在后台小库的工作流任务记录里，只读留着（处理记录、追查旧问题用）。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re
import threading
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.architecture.profile_registry import get_runtime_registry
from backend.config import settings
from backend.modules.platform.agent_attention.public import NativeAttentionUnavailable, attention_policy, dev_handoff_label, watch_until
from backend.kernel.runtime.public import PROCUREMENT_WATCH, VAT_LIST_REMAINDER, business_time, invoice_answers, invoice_exemptions
from backend.modules.platform.agent_runtime.public import (
    QUEUED_WECHAT_SOURCE_STATUSES, answer_case_event_keys, get_runtime_record_spec, open_wechat_read_failures, record_duty_desk_consumer_heartbeat, requeue_review_with_hint,
    read_decision_store, review_todo_store,
    semantic_runtime_code_version, source_cluster_store,
)
from backend.modules.platform.source_ingress.public import (
    TERMINAL_REVIEW_STATUSES, mail_rereading, mail_store, message_store, requeue_mail_with_hint, submit_mail_workbench_review,
)
from backend.timeutils import utc_now
from . import duty_todo_store as store
from .ai_patrol_service import legacy_owner_words, lookup_owner_words

logger = logging.getLogger(__name__)
_MONTH = f"{PROCUREMENT_WATCH}:{VAT_LIST_REMAINDER}:month:"
ACTOR_REF = "duty-board"
LEASE_SECONDS = store.LEASE_SECONDS
RETRY_WAIT = timedelta(minutes=2)
# shelved：所有者说先放着。来源照旧开着、什么都不动；来源指纹变了（如没挂余额变了）才重新出现。
# watch：确实在等外面补来的，转为关注，写清等什么、最晚哪天；到期没来同一条转回异常。查出真差异的不收（所有者 12-31 定）。
OUTCOMES = ("done", "not_needed", "shelved", "dev", "watch")
# 交开发分级（所有者 12-06 定四级，codex-context owner-decisions 第十节）：config＝ERPNext 配置或栏目但值班台改不了，
# private＝要改该企业私有扩展包，generic＝通用扩展包的问题。拿不准按高一级，所以没写按 generic 记。
DEV_LEVELS = ("config", "private", "generic")
DEV_LEVEL_LABELS = {"config": "第 1 级：ERPNext 配置", "private": "第 2 级：私有扩展包", "generic": "第 3 级：通用扩展包"}
SHELVE_SUGGESTION = "先挂着"
# 交开发时给值班台看近几天还在交开发的件，由它认“这件和哪件是同一个程序问题”（same_as）。为什么：转议题原先只按
# 待办的事项键去重，可事项键跟着单子走——同一批消息重读一次换一个待审号、同批几条消息各一个技术失败、同一个入口缺口
# 卡住七张发货单各一个复核待办——12-07 交开发议题 43 张只对应十来件事（所有者同意开线清理并从根上修）。是不是同一个
# 程序问题由大模型对着结论判，代码只列候选、核对点名的那件确实在列，不按词表或单号猜。
DEV_HANDOFF_LOOKBACK = timedelta(days=7)
DEV_HANDOFF_SUMMARY_LIMIT = 160
REVIEW_HINT_LIMIT = 1000  # 员工重做提示的长度上限（与重做入口一致）
# 微信和邮件的待审、读单技术失败都能带提示重做：邮件也是同一套读单员工，只是排回邮件自己的读单队列。
_MAIL_KINDS = ("mail_review", "mail_technical_failure")
_RERUN_KINDS = ("wechat_review", "wechat_technical_failure", *_MAIL_KINDS)
# 任务板的写都在正式机上同一个常驻进程里（值班台工具服务）；那里每次工具调用各开一个线程，
# 所以用线程锁：领活、记进度、问人、交结果在这把锁里排队，两个值班不会领到同一件，过期的领取者交不了结果。
_LOCK = threading.Lock()


@asynccontextmanager
async def _locked():
    await asyncio.to_thread(_LOCK.acquire)
    try:
        yield
    finally:
        _LOCK.release()


def _sources(registry: Any) -> list[dict[str, Any]]:
    return [
        registry.resolve_symbol(str(source["provider"]))(
            registry, include_recent_closed=False, cutoff="0001-01-01", recent_minutes=0,
        )
        for source in registry.duty_desk_sources()
    ]


async def _current_events(db: AsyncSession, registry: Any, *, source_errors: list[str] | None = None) -> list[dict[str, Any]]:
    """各来源现在开着的事。没装“交开发转议题”的公司不领程序故障类（读坏了的、每日体检）：交开发没人接，会每天多一件关不掉的；
    读坏了的照旧由老板自己点“重读”或“不入账”（#5043）。"""
    sources = _sources(registry)
    kinds = registry.duty_desk_event_kinds()
    readable_kinds = {kind for source in sources for kind in source.get("live_state", {})}
    rows = []
    for source in sources:
        if read := source.get("read_events"):
            try:
                rows.extend(await read())
            except NativeAttentionUnavailable as exc:
                # Other callers show or look up the available events. Discovery also reports partial reads.
                if source_errors is not None:
                    source_errors.append(str(exc))
    if "wechat_technical_failure" in readable_kinds:
        failed = await open_wechat_read_failures()
        rows = [row for row in rows if row["event_kind"] != "wechat_technical_failure"]
        rows.extend(failed.values())
    if "mail_technical_failure" in readable_kinds:
        seen = {row["source_id"] for row in rows if row["event_kind"] == "mail_technical_failure"}
        for mail in await mail_store.list_mails(read_states=("retry_pending", "failed", "semantic_quarantined"), with_body=False):
            if (mail.id in seen or mail.native_status != "Open"
                    or (mail.agent_status == "retry_pending" and mail.agent_summary != "semantic_technical_retry")):
                continue
            rows.append({"event_kind": "mail_technical_failure", "event_key": f"mail-technical:{mail.id}",
                         "object_id": mail.id, "source_id": mail.id, "scope": mail.customer_key,
                         "subject": mail.subject or "", "status": mail.agent_status,
                         "occurred_at": str(mail.received_at or mail.created_at or ""),
                         "fingerprint": str(mail.updated_at or mail.agent_status), "reason": "邮件读单出错，尚未入账"})
        by_id = await mail_store.get_mails(seen, with_body=False)
        rows = [row for row in rows if row["event_kind"] != "mail_technical_failure"
                or row["source_id"] not in seen
                or (row["source_id"] in by_id and by_id[row["source_id"]].native_status == "Open")]
    if "mail_review" in readable_kinds:
        mail_events = {row["source_id"]: row for row in rows
                       if row["event_kind"] in ("mail_review", "mail_technical_failure")}
        if mail_events:
            rounds = await review_todo_store.list_reviews(
                review_todo_store.MAIL, sources=["agent"], statuses=["needs_review"], source_ids=mail_events,
            )
            # 待审口默认按审核号升序。同一封只领最新一轮，办完才轮到仍开着的上一张。
            latest = {review.mail_message_id: review for review in rounds}
            round_events = []
            for review in latest.values():
                source = mail_events[review.mail_message_id]
                key = f"mail-review:{review.mail_message_id}:{review.id}"
                round_events.append({**source, "event_kind": "mail_review", "event_key": key,
                                     "fingerprint": review.modified, "status": "needs_review",
                                     "todo_key": review_todo_store.todo_key(review_todo_store.MAIL, review.id),
                                     "owner_todo_keys": []})
            covered = {row["source_id"] for row in round_events}
            rows = [row for row in rows if row["event_kind"] not in ("mail_review", "mail_technical_failure")
                    or row["source_id"] not in covered]
            rows.extend(round_events)
    if not await store.dev_handoffs_installed():
        rows = [row for row in rows if not (kinds.get(row["event_kind"]) or {}).get("technical")]
    for row in rows:
        if row["event_kind"] in _MAIL_KINDS:
            row["incident_key"] = f"incident:mail:{row['source_id']}"  # 一封邮件一件事，每一轮待审、读坏了都是它
    await _batch_wechat(rows)
    return sorted(rows, key=lambda row: (
        int((kinds.get(row["event_kind"]) or {}).get("case_priority", 9)), str(row["occurred_at"] or ""),
    ))


_WECHAT_KINDS = ("wechat_review", "wechat_technical_failure")


async def _batch_wechat(rows: list[dict[str, Any]]) -> None:
    """群消息的待审、技术失败按读单批次合成一件事：取每条消息最近那次读单批次，同一批的几条消息的每张待审、每条技术失败，
    事件号都是这批第一条消息号（``incident:wechat:<号>``，``batch`` 是这批的消息号），值班台一件领、一件问、一件结。

    以前一张待审算一件事，一条消息重读几次就会产生多条重复待办。
    同一批话分几条发、重读一次换一批待审号，也会被拆成多件。事件号跟批次走，
    重读只更新这件事、不另开。只按读单批次这个事实合，不看内容。"""
    wechat = [row for row in rows if row["event_kind"] in _WECHAT_KINDS and str(row.get("source_id") or "").isdecimal()]
    for row in wechat:
        row["incident_key"], row["batch"] = f"incident:wechat:{int(row['source_id'])}", [int(row["source_id"])]
    if not wechat:
        return
    history = await source_cluster_store.source_history(
        source_refs={f"wechat:{int(row['source_id'])}" for row in wechat}, exclude_statuses=("superseded",), members=True)
    latest: dict[str, Any] = {}
    for member, cluster in history:
        latest.setdefault(member.source_ref, cluster)  # 新的在前：每条消息最近那一批
    for row in wechat:
        if (cluster := latest.get(f"wechat:{int(row['source_id'])}")) is None:
            continue
        batch = sorted({int(member.source_id) for member in cluster.members
                        if member.source_kind == "wechat" and member.source_id.isdecimal()
                        and latest.get(member.source_ref, cluster).id == cluster.id})
        if batch:
            row["incident_key"], row["batch"] = f"incident:wechat:{batch[0]}", batch


async def _read_requested(db: AsyncSession, expression: Any, event: dict[str, Any]) -> Any:
    """来源给的当前状态、认相关事项原文：SQL 表达式，或按事件读的函数（来源不在老库里的，如待审待办）。"""
    if callable(expression):
        return await expression(event)
    return await db.scalar(
        text(f"with requested(object_id, source_id) as (select :object_id, :source_id) select {expression} from requested"),
        {"object_id": event.get("object_id"), "source_id": event.get("source_id")},
    )


async def _hold_scope(db: AsyncSession, registry: Any, event: dict[str, Any]) -> tuple[str, ...] | None:
    """Read the single object, operation, specification and blocker recorded by Review."""
    if event.get("event_kind") != "wechat_review":
        return None
    expression = next((item["match_text"]["wechat_review"] for item in _sources(registry)
                       if "wechat_review" in item.get("match_text", {})), None)
    raw = await _read_requested(db, expression, event) if expression else None
    review = json.loads(raw or "{}")
    payload = (review.get("editable_owner_command") or {}).get("payload") or {}
    entries = payload.get("entries") or ()
    if len(entries) != 1:
        return None
    entry, = entries
    scope = tuple(str(entry.get(field) or "").strip() for field in ("crystal_id", "operation", "spec"))
    blockers = sorted({str((risk.get("audit") or {}).get("formal_context_summary") or "")
                       for risk in review.get("risks") or ()} - {""})
    if not all(scope) or not blockers:
        return None
    return (*scope, *blockers)


async def _source_state(db: AsyncSession, registry: Any, event: dict[str, Any], *, owner_confirmation="", readback: Any = None) -> str:
    if len(event.get("members") or ()) > 1:
        # 一件事里有几张待审、几条技术失败：还有一张开着，这件事就开着（办完一张不算办完这件）。
        states = [await _source_state(db, registry, {**event, **member, "members": []}) for member in event["members"]]
        return next((state for state in ("active", "unknown") if state in states), states[0])
    if event.get("direct_todo"):
        return "active" if await store.read_todos([event["todo_key"]]) else "resolved"
    kind = str(event.get("event_kind"))
    if kind == "wechat_review":
        review = await review_todo_store.get_wechat_review(event["object_id"])
        if review is None:
            return "missing"
        return "active" if review_todo_store.is_open(review) else "inactive"
    if kind == "wechat_technical_failure":
        source_id = int(event["source_id"])
        if source_id in await open_wechat_read_failures([source_id]):
            return "active"
        message = await message_store.get_message(source_id)
        if message is None:
            return "missing"
        return "active" if await _rereading(db, event) else "inactive"
    if kind == "mail_review" and (round_id := str(event["event_key"]).rsplit(":", 1)[-1]).isdecimal():
        review = await review_todo_store.get_mail_review(int(round_id))
        if review is None or review.mail_message_id != event["source_id"]:
            return "missing"
        return "inactive" if review.decision_status in TERMINAL_REVIEW_STATUSES else "active"
    if kind == "mail_technical_failure":
        mail = await mail_store.get_mail(int(event["source_id"]), with_body=False)
        if mail is None:
            return "missing"
        if mail.native_status != "Open":
            return "inactive"
        if mail.agent_status in {"retry_pending", "semantic_quarantined", "failed"} or mail.review_status == "failed":
            return "active"
    for source in _sources(registry):
        if event.get("todo_key") and (read := source.get("read_state")):
            import inspect
            kw = {"db": db, "owner_confirmation": owner_confirmation}
            if "readback" in inspect.signature(read).parameters:
                kw["readback"] = readback
            return await read(event, **kw)
        expression = (source.get("live_state") or {}).get(kind)
        if expression:
            return str(await _read_requested(db, expression, event))
    return "unknown" if kind in registry.duty_desk_event_kinds() else "retired"


# ----------------------------------------------------------------- 任务（待办 + 评论）

def _utc_instant(value: Any) -> datetime | None:
    try:
        instant = value if isinstance(value, datetime) else datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant.astimezone(timezone.utc)


def _next_review(at: datetime) -> datetime:
    """那天的次日早上九点（业务时区）。"""
    zone = ZoneInfo(settings.business_timezone)
    return datetime.combine(at.astimezone(zone).date() + timedelta(days=1), datetime.min.time(), zone).replace(hour=9)


def _after(items: list[dict[str, Any]], at: Any) -> list[dict[str, Any]]:
    floor = _utc_instant(at)
    return [item for item in items if floor is None or ((when := _utc_instant(item.get("at"))) and when > floor)]


def _occurrence_start(row: dict[str, Any]) -> datetime | None:
    return store.parse_instant(row.get("bizhub_attention_since") or row.get("creation"))


def _in_occurrence(comment: dict[str, Any], start: datetime | None) -> bool:
    return start is None or ((when := _utc_instant(comment["at"])) is not None and when >= start - timedelta(seconds=1))


class Task:
    """一件值班任务：值班台自己的待办，或者模块自己的编号待办（``native``）。"""

    def __init__(self, key: str, event: dict[str, Any], rows: list[dict[str, Any]], timeline: list[dict[str, Any]],
                 sources: list[dict[str, Any]] | tuple = ()):
        # 编号不是 ``duty:`` 开头的就是模块自己的待办：只记评论，不改派、不关、不挂关注。
        self.key, self.event, self.rows = key, event, rows
        self.native = not key.startswith(store.KEY_PREFIX)
        self.kept_by_person = store.kept_by_person([*rows, *sources])  # ``sources``：这件管着的几张待审
        # 这一次出现以来的评论（同一编号关了又开、模块待办换了一回出现，前一回的评论不算）。
        start = min(filter(None, (_occurrence_start(row) for row in rows)), default=None)
        # 群消息、邮件一批一件：这批每张待审的问答、结果都在同一条时间线上（一件事同时最多一句在问所有者）。
        if key.startswith(_MONTH):
            self.timeline = [item for item in timeline if not item.get("source_owner_word") and (
                start is None or (at := _utc_instant(item["at"])) and at >= start)]
            self.invoice_answers = invoice_answers(self.timeline)
        else:
            self.timeline = [item for item in timeline if item.get("source_owner_word") or _in_occurrence(item, start)]
            self.invoice_answers = {}
        # 办公文件以前几版记过、问过、答过的话，带上那版挂在哪家。只给看、不算数：员工天天改表，不给看就把老板答过的又问一遍（#5202）。
        self.earlier, party = [], None
        for item in timeline if key.startswith("office-sync:") else ():
            if item["tag"] == store.CLAIM:
                party = (item["meta"].get("event") or {}).get("reference_name")
            elif item["tag"] in (store.NOTE, store.ASK, store.OWNER) and item not in self.timeline:
                self.earlier.append({"at": item["at"], "who": item["tag"], "party": party, "text": item["text"]})

    def _of(self, *tags: str) -> list[dict[str, Any]]:
        return [item for item in self.timeline if item["tag"] in tags]

    @property
    def questions(self) -> list[dict[str, Any]]:
        return [{"at": item["at"], "text": item["text"], "suggestions": item["meta"].get("suggestions") or [],
                 "code_version": item["meta"].get("code_version"), "id": item["id"],
                 **({"invoices": item["meta"]["invoices"]} if item["meta"].get("invoices") else {})} for item in self._of(store.ASK)]

    @property
    def notes(self) -> list[dict[str, Any]]:
        # 复核时保留上一回等什么，只给经办人看，不把旧说明当新授权。
        return [{"at": item["at"], "text": item["text"]} for item in self._of(store.NOTE, store.RERUN, store.RELEASE)
                if item["tag"] != store.RELEASE or item["meta"].get("reopened")]

    @property
    def missing(self) -> str:
        """最近一次放下前记的那句：还缺什么、谁知道。问过、交过结果、老板说过话以前的不算。
        只取第一句：手册要它第一句写缺什么、等谁，后面是写给自己接着办的，满是单号（#5313）。"""
        for item in reversed(self.timeline):
            if item["tag"] in (store.ASK, store.RESULT, store.OWNER):
                break
            if item["tag"] == store.NOTE and item["meta"].get("claim"):
                return re.split(r"(?<=[。？！?!])|\n", str(item["text"]).strip(), maxsplit=1)[0][:200]
        return ""

    @property
    def owner_words(self) -> list[dict[str, Any]]:
        return [{"id": item["id"], "at": item["at"], "channel": item["meta"].get("channel"), "text": item["text"],
                 "event_key": self.event.get("event_key")} for item in self._of(store.OWNER)]

    @property
    def last_ask(self) -> dict[str, Any] | None:
        asks = self._of(store.ASK)
        return asks[-1] if asks else None

    @property
    def last_result(self) -> dict[str, Any] | None:
        results = self._of(store.RESULT)
        # 月清单只结所选部分。余票仍在原轮，原答复仅供本次问到的票接续。
        if results and self.key.startswith(_MONTH) and self.rows[0]["status"] == "Open" and results[-1]["meta"].get("outcome") == "done":
            return None
        return results[-1] if results else None

    @property
    def until(self) -> str:
        """这件最晚等到哪天：只看待办自带的到期日。建待办时账本自动填当天，不晚于这一轮出现那天的都算没写。"""
        row = self.rows[0]
        day, since = str(row.get("date") or "")[:10], str(row.get("bizhub_attention_since") or row.get("creation") or "")[:10]
        return day if day > since else ""

    @property
    def expired(self) -> bool:
        """说好的那天过完、次日早上九点还没等来。"""
        return bool(self.until) and _next_review(datetime.fromisoformat(self.until).replace(
            tzinfo=ZoneInfo(settings.business_timezone))) <= _utc_instant(utc_now())

    @property
    def recheck_due(self) -> bool:
        """还没到最晚那天，但值班台自己放下的，次日早上九点先核一遍来了没有。

        为什么：没有批号可比的表，程序认不出后来对没对平，转了关注就再没人核，补平了也一直挂着（#5370）。
        所有者说了先放着的、他自己转的（原因不是值班台写的）等到期再看；程序查出来的异常由它自己的检查收，也不在这里。"""
        meta = (self.last_result or {}).get("meta") or {}
        reason = str(self.rows[0].get("bizhub_watch_reason") or "")
        mine = reason.startswith("值班台：") or (meta.get("hold_basis") or {}).get("kind") == "standing_rule"
        return bool(mine and self.event.get("owner_resolves_todo") and meta.get("outcome") in ("watch", "shelved")
                    and _next_review(_utc_instant(self.last_result["at"])) <= _utc_instant(utc_now()))

    @property
    def instructed(self) -> bool:
        return bool(_after(self.owner_words, (self.last_result or {}).get("at")))

    @property
    def reply_floor(self) -> str | None:
        """回话从哪一刻之后算：最后一问的时刻；那一问是替换前一问的（所有者还没答又改了问法），从最初那一问算。"""
        ask = self.last_ask
        return (ask["meta"].get("floor_at") or ask["at"]) if ask else None

    @property
    def owner_replies(self) -> list[dict[str, Any]]:
        """最后一问之后所有者的回话。"""
        floor = self.reply_floor
        return _after(self.owner_words, floor) if floor else []

    @property
    def standing_words(self) -> list[dict[str, Any]]:
        """能凭着办事的老板的话：问过他的，只算最后一问之后的；从没问过的，算他抢先说的、还没办结的。
        为什么收在一处：领件时给编号、办的时候认编号，以前各算各的；老板看到卡先答了，领到编号却说不算，又叫他原话再回一遍（#5043）。"""
        said = self.owner_words if self.last_ask is None else []
        return self.owner_replies or (said if said and _owner_reply_actionable(self, said[-1]) else [])

    @property
    def new_replies(self) -> list[dict[str, Any]]:
        """还没被值班台领去看过的回话（最后一问、上一个结果之后，且在最后一次“开始办”之后）：只有这些让任务优先领。"""
        floors = [at for at in (self.reply_floor, (self.last_result or {}).get("at")) if at]
        claims = self._of(store.CLAIM)
        if claims:
            floors.append(claims[-1]["at"])
        latest = max(floors, key=lambda at: _utc_instant(at) or datetime.min.replace(tzinfo=timezone.utc)) if floors else None
        # 新任务板上没有提问、没有结果的件（如 11-26 搬过来时老任务板上已“先挂着”的）也算：从最后一次“开始办”之后算，
        # 从没领过就是所有者说过的全部话。所有者答了就要能办掉，不因为这件在新板上没问过而看不见。
        return _after(self.owner_words, latest) if latest else list(self.owner_words)

    def result_event(self, result: dict[str, Any] | None) -> dict[str, Any]:
        """交结果时这件事是哪个事件、什么指纹（换了就是又出了一回）。"""
        return ((result or {}).get("meta") or {}).get("event") or store.stored_event(self.rows[0]) or {}

    @property
    def awaiting_owner(self) -> bool:
        return self.last_ask is not None and not self.owner_replies and not _after(
            self._of(store.RESULT), self.last_ask["at"])

    @property
    def reopened_after_result(self) -> bool:
        """先放着的那件因为依据变了被拿出来过（恢复时记的“放下”）。"""
        result = self.last_result
        return bool(result and any(item["meta"].get("reopened") for item in _after(self._of(store.RELEASE), result["at"])))

    @property
    def fix_mark(self) -> dict[str, Any] | None:
        return _fix_mark(self.timeline)

    @property
    def voluntary_release_at(self) -> datetime | None:
        marks = self._of(store.CLAIM, store.RELEASE, store.ASK, store.RESULT)
        if marks and marks[-1]["tag"] == store.RELEASE and not marks[-1]["meta"].get("reopened"):
            return _utc_instant(marks[-1]["at"])
        return None

    def lease(self) -> dict[str, Any] | None:
        """还在租约里的那次“开始办”：之后没有放下、问人、交结果，且最近一次动静（开始办，或带这次领取凭据的进度、重做）
        在 30 分钟内——值班台每记一笔就续一次租。老板交给了别人、收回自己办的，领着也不算。"""
        marks = self._of(store.CLAIM, store.RELEASE, store.ASK, store.RESULT)
        if self.kept_by_person or not marks or marks[-1]["tag"] != store.CLAIM:
            return None
        claim = marks[-1]
        if self.event.get("event_kind") == "mail_review" and _changed(claim["meta"].get("event") or {}, self.event):
            return None
        touches = [claim["at"], *(item["at"] for item in _after(self._of(store.NOTE, store.RERUN), claim["at"])
                                  if item["meta"].get("claim") == claim["meta"].get("id"))]
        latest = max(filter(None, (_utc_instant(at) for at in touches)), default=None)
        if latest is None or (datetime.now(timezone.utc) - latest).total_seconds() >= LEASE_SECONDS:
            return None
        return claim

    @property
    def watched(self) -> bool:
        # 登记了核对办法的默认关注（如缺快递单号）仍照办；写了等什么的才等到期。
        return any(row.get("bizhub_watch_reason") for row in self.rows)

    @property
    def escalated(self) -> bool:
        # 同一待办换成须立即处理的类别，账本已换分类标签，原关注说明还在。
        return any(row.get("bizhub_watch_reason") and {"异常", "待审"}.intersection(
            str(row.get("_user_tags") or "").split(",")) for row in self.rows)

    stalled_claim: dict[str, Any] | None = None
    now: str | None = None  # 来源眼下的指纹：放下时记下，办的时候自己改动过的不算新材料

    @property
    def held_by_owner(self) -> bool:
        return not self.native and bool(store.holder_role(self.rows))

    @property
    def handed_over(self) -> bool:
        """老板亲手交办的：用“分派给”交的，或没人问、他自己先说的。办不成要回他一句；系统自己翻出来的只停下，不多问他。"""
        return self.key.startswith("handover:") or self.instructed and self.last_ask is None

    @property
    def stall_goes_to_owner(self) -> bool:
        """停手以后是不是去问老板。消息、邮件读出来的只把那几张单摆回原卡；程序故障他答不了，留在“异常”。"""
        kind = self.event.get("event_kind")
        return self.handed_over or kind not in store.MESSAGE_EVENT_KINDS and not get_runtime_registry().duty_desk_event_kinds().get(
            kind, {}).get("technical")

    def waits_for(self, tasks: Mapping[str, Task]) -> bool:
        """放下时说了在等哪一件：那件还没办完就先不领，不白领白放。"""
        marks = self._of(store.CLAIM, store.RELEASE, store.ASK, store.RESULT, store.OWNER)
        other = tasks.get(marks[-1]["meta"].get("after") or "") if marks else None
        return other is not None and not _after(other._of(store.RESULT), marks[-1]["at"])

    def comment_target(self) -> str:
        """评论记在哪一份副本上：值班台自己的待办记在开着的那份；模块待办记在最早那份。"""
        return str(self.rows[0]["name"])


def _fix_mark(timeline: list[dict[str, Any]]) -> dict[str, Any] | None:
    """最后一次交开发之后、本机记下的“挂的开发议题修好并上线了”（见 ``mark_fixed``），还没按它重看过的那条。

    为什么：交开发的件以前是“程序发了新版就重跑一遍”，12-05 至 12-08 重跑 67 次几乎全白跑，每跑一次又交一次开发、
    再开一张议题。所有者 12-08 批 #3902：重看只认三种触发——有新证据、挂的开发议题修好并已上线、约定的跟进时间到。
    这里是第二种；重做或领办过一次就算看过（之后再交开发、再修好，会有新的一条）。"""
    results = [item for item in timeline if item["tag"] == store.RESULT]
    if not results or results[-1]["meta"].get("outcome") != "dev":
        return None
    marks = [item for item in _after(timeline, results[-1]["at"]) if item["tag"] == store.NOTE and item["meta"].get("fixed")]
    if not marks or any(item["tag"] in (store.CLAIM, store.RERUN) for item in _after(timeline, marks[-1]["at"])):
        return None
    return marks[-1]


def _fix_text(mark: dict[str, Any] | None) -> str:
    issue = ((mark or {}).get("meta") or {}).get("fixed", {}).get("issue")
    return f"开发议题 #{issue} 已修好上线" if issue else "对应的程序问题已修好上线"


def _event_for(todo: dict[str, Any]) -> dict[str, Any]:
    """登记事件优先，普通编号待办沿用原单和原编号，不另开一张。"""
    key = str(todo.get("bizhub_todo_key") or "")
    subject = store.plain(todo.get("description"))[:80]
    if key.startswith(store.KEY_PREFIX):
        return store.stored_event(todo) or {"event_kind": "", "event_key": key[len(store.KEY_PREFIX):],
                                           "scope": "", "subject": subject}
    # 已分派的普通异常、老板用“分派给”交办的可原单领取。消息待审由读单批次领取，不能再领一个副本。
    assigned = key.startswith("handover:") or bool(
        todo.get("allocated_to") and not key.startswith(("wechat-review:", "mail-review:"))
        and "异常" in str(todo.get("_user_tags") or "").split(","))
    return {
        "event_kind": "native_attention", "event_key": key, "incident_key": key, "todo_key": key,
        "scope": key.split(":", 1)[0], "subject": subject, "source_ref": f"ToDo:{todo['name']}",
        **({"item_key": f"anomaly:erpnext:{key}"} if assigned else {}),
        "owner_reply_only": not assigned, "direct_todo": True,
        "reference_type": todo.get("reference_type"), "reference_name": todo.get("reference_name"),
    }


def _owner_todo_keys(event: dict[str, Any]) -> set[str]:
    return set(event.get("owner_todo_keys") or event.get("round_todo_keys") or ()) - {_task_key(event)}


def _task(key: str, event: dict[str, Any], rows: list[dict[str, Any]], timelines: dict[str, list[dict[str, Any]]],
          copies: dict[str, list[dict[str, Any]]]) -> Task:
    sources = _owner_todo_keys(event)
    opened = [row for source in sources for row in copies.get(source, ()) if row["status"] == "Open"]
    starts = {str(row["name"]): _occurrence_start(row) for row in opened}
    # 原待审上问过的话、重读过的也带上：旧版直接记在原待审下，换版后不重问、不重读。
    source_words = [{**comment, "source_owner_word": True} for source in sources for comment in timelines.get(source, ())
                    if comment["tag"] in (store.OWNER, store.ASK, store.RERUN) and comment["todo"] in starts
                    and _in_occurrence(comment, starts[comment["todo"]])]
    return Task(key, event, rows, sorted([*timelines.get(key, ()), *source_words],
                                         key=lambda comment: (comment["at"], comment["id"])), opened)


async def _board(events: list[dict[str, Any]] | None):
    """现读开着的编号待办、当前事件的历史副本和原待审下的所有者留言。"""
    opened_rows = await store.read_todos(include_native=True)
    # 展示只认开着的原生待办及其评论；领活才需要按各来源发现新事件。
    if events is None:
        opened_keys = {row["bizhub_todo_key"] for row in opened_rows}
        events = [_event_for(row) for row in opened_rows]
        events = [event for event in events if not (sources := _owner_todo_keys(event)) or sources & opened_keys]
        sources = {source for event in events for source in _owner_todo_keys(event)}
        events = [event for event in events if _task_key(event) not in sources]
    current = _by_task(events, opened_rows)
    source_keys = {source for event in current.values() for source in _owner_todo_keys(event)}
    rows = await store.read_todos(sorted(current.keys() | source_keys), statuses=("Closed",))
    rows += opened_rows
    by_key: dict[str, list] = {}
    for row in rows:
        by_key.setdefault(str(row["bizhub_todo_key"]), []).append(row)
    timelines = await store.read_timelines(rows)
    tasks = {}
    for key, copies in by_key.items():
        if key in source_keys and key not in current:
            continue  # 原待审或同一轮的其他待办，所有者的话交已有的那件处理。
        opened = [row for row in copies if row["status"] == "Open"]
        if not opened:
            continue
        event = current.get(key) or _event_for(opened[0])
        tasks[key] = task = _task(key, event, opened, timelines, by_key)
        if not (task.lease() or task.awaiting_owner):
            task.stalled_claim = await store.stalled_claim(task.timeline, opened, event)
    return tasks, by_key, timelines, current


def _task_key(event: dict[str, Any]) -> str:
    return str(event["todo_key"]) if event.get("todo_key") else store.duty_key(event)


def _by_task(events: list[dict[str, Any]], opened: list[dict[str, Any]] | tuple = ()) -> dict[str, dict[str, Any]]:
    """当前事件按任务（同一件事）分好：同一件事上有几个事件时，按登记的 ``case_priority``、时间先后排在前面的那个为主
    （``_current_events`` 已按这个顺序排好；领办、显示用它）。

    群消息、邮件的几个事件（同一批消息的几张待审、技术失败）全部记进主事件的 ``members``，指纹把成员一起算进去：
    多了、少了一张待审，就是这件事有了新东西。这件事已有开着的值班台待办（说明里记着当时的成员）就接着用那张：
    重读后这批第一条换了号、12-08 以前一张待审一张的，都接在原来那张上，问过的话、所有者的回话不丢。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        groups.setdefault(_task_key(event), []).append(event)
    held = [(str(row["bizhub_todo_key"]), _identities(saved)) for row in opened
            if str(row["bizhub_todo_key"]).startswith(store.KEY_PREFIX)
            and (saved := store.stored_event(row)) and saved.get("event_kind") in store.MESSAGE_EVENT_KINDS]
    current: dict[str, dict[str, Any]] = {}
    for key, members in groups.items():
        event = members[0]
        if event.get("event_kind") in store.MESSAGE_EVENT_KINDS and not event.get("todo_key"):
            mine = set().union(*map(_identities, members))
            key = next((old for old, ids in held if ids & mine and old not in current), key)
            event = _joined({**event, "owner_todo_keys": sorted({todo for item in members for todo in item.get("owner_todo_keys") or ()})},
                            [{field: item[field] for field in _MEMBER_FIELDS if field in item} for item in members])
        current.setdefault(key, event)
    return current


_MEMBER_FIELDS = ("event_kind", "event_key", "object_id", "source_id", "subject", "status", "fingerprint", "occurred_at")


def _joined(event: dict[str, Any], members: list[dict[str, Any]]) -> dict[str, Any]:
    """这几张（按先后排好）合成的一件：打头那张的编号、对象算这件的，指纹把每张都算进去。"""
    event = {**event, **members[0], "members": members}
    if len(members) > 1:
        joined = "|".join(f"{item['event_key']}@{item.get('fingerprint')}" for item in members)
        event["fingerprint"] = f"{members[0].get('fingerprint')}+{hashlib.sha256(joined.encode()).hexdigest()[:16]}"
    return event


def _member_keys(event: dict[str, Any]) -> set[str]:
    return {str(item["event_key"]) for item in event.get("members") or [event]}


def _identities(event: dict[str, Any]) -> set[str]:
    """认“是不是同一件事”用的：它的每个成员事件和这批的每条消息。"""
    return _member_keys(event) | {f"wechat:{number}" for number in event.get("batch") or ()}


async def task_key_for_event(db: AsyncSession, event_key: str) -> tuple[str, dict[str, Any] | None]:
    """事项键 → 任务的待办编号（和当前的事件，没有就是 None）。"""
    events = await _current_events(db, get_runtime_registry())
    if any(event["event_key"] == event_key for event in events):
        for key, event in _by_task(events, await store.read_todos()).items():
            if event_key in _identities(event):
                return key, event
    rows = await store.read_todos([event_key])
    if rows and not event_key.startswith(store.KEY_PREFIX):
        return event_key, _event_for(rows[0])
    raise ValueError("这件事已经办完了，或者换了一回出现，请刷新后再说")


async def event_key_for_todo(db: AsyncSession, todo_name: str) -> str | None:
    """待办（某一份副本）→ 它对应的事项键：值班台自己的从待办说明里读，模块待办按当前这一回出现认。"""
    rows = await _todos_by_name({str(todo_name)})
    if not rows:
        return None
    key = str(rows[0]["bizhub_todo_key"])
    if key.startswith(store.KEY_PREFIX):
        return (store.stored_event(rows[0]) or {}).get("event_key")
    if key.startswith("wechat-review:pending:"):
        return key.replace(":pending:", ":")  # 等老板点的、刚收掉的不在当前来源里，照编号认
    for event in await _current_events(db, get_runtime_registry()):
        if event.get("todo_key") == key or key in _owner_todo_keys(event):
            return event["event_key"]
    return key if await store.read_todos([key]) else None


async def event_members_for_todo(todo_name: str) -> list[str]:
    """值班台待办（一件事）记着的成员事项键：所有者在这件事上说的话，对这件事的每张待审都算数（#3902）。"""
    rows = await _todos_by_name({str(todo_name)})
    saved = store.stored_event(rows[0]) if rows and str(rows[0]["bizhub_todo_key"]).startswith(store.KEY_PREFIX) else None
    return sorted({str(item["event_key"]) for item in (saved or {}).get("members") or ()})


def _kind_label(event: dict[str, Any]) -> str:
    return {"wechat_review": "群消息待审", "mail_review": "邮件待审", "wechat_technical_failure": "群消息读坏了",
            "mail_technical_failure": "邮件读坏了"}.get(str(event.get("event_kind")), "值班事项")


def duty_todo_item(event: dict[str, Any], task_key: str | None) -> dict[str, Any]:
    return {"key": task_key or store.duty_key(event), "description": store.event_description(event, _kind_label(event)),
            "status": "Open", "priority": "Medium"}


async def ensure_duty_todo(event: dict[str, Any], *, role: str = "", reopen: bool = True,
                           task_key: str | None = None) -> None:
    """值班台自己的待办建好（或重开、改派）给这个角色；默认值班台。模块自己的待办不归这里管。"""
    if event.get("todo_key"):
        raise ValueError("模块自己的待办不能改派")
    await store.apply([store.sync_action([duty_todo_item(event, task_key)], role, reopen=reopen, service=await store.service_user())])


# ----------------------------------------------------------------- 所有者的话

async def owner_words(db: AsyncSession, event_key: str, *, after: Any = None,
                      task: Task | None = None) -> list[dict[str, Any]]:
    """这件事所有者说过的话：待办下的“所有者”评论，加上 11-26 以前记在小库里的（只读）。

    小库里的旧话按事项键记。重读时可带上登记关联的旧答复供参考；当前领取和结案仍按具体事件。"""
    words = list(task.owner_words) if task is not None else []
    legacy = [word for key in await answer_case_event_keys(db, event_key)
              for word in await legacy_owner_words(db, key)]
    return _after(legacy + words, after)


def _kept_candidate(task: Task) -> bool:
    return task.lease() is not None


async def _hold_basis(db: AsyncSession, registry: Any, task: Task,
                      related_reply_id: str | None) -> dict[str, Any] | None:
    event = task.event
    ask = task.last_ask
    direct = await owner_words(db, event["event_key"], after=ask["at"] if ask else None, task=task)
    if direct:
        answer = await lookup_owner_words(db, direct[-1]["id"])
        return {"kind": "direct", "reply_id": answer["id"], "event_key": answer["event_key"],
                "owner_quote": answer["owner_quote"]} if answer else None
    if not related_reply_id or not (scope := await _hold_scope(db, registry, event)):
        return None
    answer = await lookup_owner_words(db, related_reply_id)
    if not answer or answer["event_key"] == event["event_key"]:
        return None
    _, _, source_id = str(answer["event_key"]).partition("wechat-review:")
    if not source_id.isdecimal():
        return None
    original = await _shelved_result(answer)
    if original is None:
        return None
    result, old_event, replies, original_key, words = original
    basis = result["meta"].get("hold_basis") or {}
    used_reply = (basis.get("kind") == "direct" and str(basis.get("reply_id")) == str(related_reply_id)
                  or str(related_reply_id) in {str(reply["id"]) for reply in replies})
    # 引用的那句之后所有者在那件事上又说过话（待办下的、小库里的），原搁置就不再算数。
    later = [str(word["id"]) for word in _after(await legacy_owner_words(db, answer["event_key"]) + words, answer["at"])]
    if result["meta"].get("outcome") != "shelved" or not used_reply or later:
        return None
    if old_event.get("object_id") != int(source_id) or scope != await _hold_scope(db, registry, old_event):
        return None
    message = await message_store.get_message(int(event["source_id"]))
    if message is None:
        return None
    # 所有者 2026-08-24 原话：“前面的5条 都已经确认保留了 为啥还要再提起？？”。
    # 对象（晶体、工序、规格、卡住的原因）一样就沿用原来的“先挂着”，不要求新旧原文逐字一样，
    # 也不因为后来群里又提到这块就作废；是不是同一件事由值班台对着原报和新报判断、写进结果。
    identifier = re.compile(rf"(?<![\w-]){re.escape(scope[0])}(?![\w-])", re.IGNORECASE)

    def lines(source: message_store.SourceMessage) -> list[str]:
        return ["".join(line.split()).casefold() for line in (source.content or "").splitlines()
                if identifier.search(line)]

    return {"kind": "related", "reply_id": answer["id"], "event_key": answer["event_key"],
            "owner_quote": answer["owner_quote"], "original_task_id": original_key,
            "source_message_id": message.id, "evidence": [*scope, *lines(message)]}


async def _shelved_result(answer: dict[str, Any]):
    """那句回话所在那件事最后一次“先放着”的结果、当时的事件、当时挂上的回话和任务编号
    （值班台自己的待办）。"""
    key = await _todo_key_of_comment(answer.get("id"))
    rows = await store.read_todos([key], statuses=("Open", "Closed")) if key else []
    if rows:
        timeline = (await store.read_timelines(rows)).get(key, [])
        results = [item for item in timeline if item["tag"] == store.RESULT]
        if results:
            last = results[-1]
            asks = [item for item in timeline if item["tag"] == store.ASK and item["at"] <= last["at"]]
            replies = [item for item in timeline if item["tag"] == store.OWNER
                       and (not asks or item["at"] > asks[-1]["at"]) and item["at"] <= last["at"]]
            words = [item for item in timeline if item["tag"] == store.OWNER]
            return last, last["meta"].get("event") or _event_for(rows[0]), replies, key, words
    return None


async def _todo_key_of_comment(comment_id: Any) -> str | None:
    """回话评论挂在哪条待办（编号）下；11-26 以前的数字编号不在待办上，是 None。"""
    raw = str(comment_id or "")
    if not raw or raw.isdigit():
        return None
    rows = await store._list("Comment", fields=["reference_name"],
                             filters=[["name", "=", raw], ["reference_doctype", "=", "ToDo"]], order_by="creation asc")
    todos = await _todos_by_name({str(rows[0]["reference_name"])}) if rows else []
    return str(todos[0]["bizhub_todo_key"]) if todos else None


# 运单、采购单这类长编号（可带两位字母前缀）；只拿来认“说的是不是同一批货”。
_IDENTIFIER_RE = re.compile(r"(?<![0-9A-Z])(?:[A-Z]{2})?\d{9,15}(?![0-9A-Z])")
# 来源编号相差这么多以内、同一类同一处来的，算同一批图。
_ADJACENT_SOURCES = 5
_RELATED_LIMIT = 10


def _source_number(event: dict[str, Any]) -> int | None:
    try:
        return int(event.get("source_id"))
    except (TypeError, ValueError):
        return None


async def _related(db: AsyncSession, registry: Any, event: dict[str, Any], events: list[dict[str, Any]],
                   tasks: dict[str, Task]) -> list[dict[str, Any]]:
    """和这件事相关的其他未办事项（同一编号，或同处来的相邻来源）及所有者在那些事项上说过的话。"""
    expressions = {kind: expression for source in _sources(registry)
                   for kind, expression in (source.get("match_text") or {}).items()}

    async def identifiers(item: dict[str, Any]) -> set[str]:
        expression = expressions.get(str(item.get("event_kind")))
        value = await _read_requested(db, expression, item) if expression else item.get("subject")
        if not expression and item.get("todo_key") and (task := tasks.get(item["todo_key"])):
            value = " ".join([str(value or ""), *(store.plain(row.get("description")) for row in task.rows)])
        return set(_IDENTIFIER_RE.findall(str(value or "").upper()))

    mine, number = await identifiers(event), _source_number(event)
    hold_scope = await _hold_scope(db, registry, event)
    related = []
    for other in events:
        if other["event_key"] in _identities(event):
            continue  # 同一件事的成员（同一批的别的待审）已在 event.members 里
        shared = sorted(mine & await identifiers(other))
        other_number = _source_number(other)
        adjacent = (other["event_kind"] == event["event_kind"] and other["scope"] == event["scope"]
                    and number is not None and other_number is not None
                    and abs(other_number - number) <= _ADJACENT_SOURCES)
        same_hold_scope = bool(hold_scope and await _hold_scope(db, registry, other) == hold_scope)
        if not shared and not adjacent and not same_hold_scope:
            continue
        related.append({"task_id": next((key for key, task in tasks.items() if other["event_key"] in _identities(task.event)), _task_key(other)),
                        "event": other, "shared_identifiers": shared[:5], "adjacent_source": adjacent,
                        "same_hold_scope": same_hold_scope,
                        "case_refs": _case_refs(registry, other),
                        "owner_words": await owner_words(db, other["event_key"], task=tasks.get(_task_key(other)))})
        if len(related) >= _RELATED_LIMIT:
            break
    return related


# 待审单之后同群已记账的同类单据（所有者 12-08 验收发现）：上午问所有者“这几件货是哪几个编号”，
# 同群下一条消息把编号发全了，读单逐件记了销售；可这道题挂在前一条消息的待审单上，值班台问过就只等所有者回话，
# 后面的入账没有任何一路回头重核，题目一直挂在“要你处理”里。同一批话分几条发、先缺后补很常见，不只这一家。
# 这里只列事实（同群、在这条之后、同一类单据、已入账且回读核过），这道题是不是已被它办掉由值班台对着正式记录判断，
# 代码不按名称、关键词替它下结论（所有者 12-04：防线和猜测分开）。
# 回看时长与读单“同群前文”一致：之后这么久里读的消息都把这条当前文看过，更晚的不算同一批话。
# 群消息时间是北京时间、不带时区，终点不能拿 UTC 当前时刻去截（12-08 上线回读：终点比起点早，一直查不到）。
LATER_RECORDED_WINDOW = timedelta(hours=36)
_LATER_RECORDED_LIMIT = 10
LATER_RECORDED_HINT = (
    "这条之后同群已入账了同类单据（later_recorded 里的消息）。先看那几条的原图原文和入账的正式单据，"
    "核这道题是不是已被它们办掉（缺的资料后来补齐了、同一件业务已经记了）：办掉了就按“同一来源已经正式入过账”结掉，"
    "agent_continue_answered_review 的 answer_id 写 source-evidence:<那条消息号>、resolution.disposition=ignore_source、"
    "answer_text 写已入账的单号，再 finish；没办掉或只办了一部分，照原规矩办（仍等回答就 note release=true 写清为什么）。"
)


async def _later_recorded(
    events: list[dict[str, Any]],
    *,
    seen_by_event: dict[str, set[int]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """每件群消息待审：之后同群已入账（写入决定已执行且回读核过）的同类单据，按事件编号给。

    先按来源消息号去重并排除已见，再限制本批最多 ``_LATER_RECORDED_LIMIT`` 条（#3886），
    防止前面已看过的 10 条入账把 36 小时窗口内后续补齐资料的新入账挡在视野外。"""
    wanted = [event for event in events if event.get("event_kind") == "wechat_review"
              and event.get("source_id") and event.get("subject") and event.get("scope")]
    if not wanted:
        return {}
    messages = await message_store.get_messages({int(event["source_id"]) for event in wanted})
    later_ids: dict[str, list[int]] = {}
    for event in wanted:
        message = messages.get(int(event["source_id"]))
        start = message.wechat_timestamp if message is not None else None
        if start is None:
            continue
        rows = await message_store.list_messages(
            groups=[message.group_name], since=start, until=start + LATER_RECORDED_WINDOW,
            limit=500, with_content=False)
        later_ids[event["event_key"]] = [row.id for row in rows if row.id != message.id and (
            row.wechat_timestamp is None or row.wechat_timestamp > start or row.id > message.id)]
    candidates = sorted({source for ids in later_ids.values() for source in ids})
    if not candidates:
        return {}
    try:
        decisions = await read_decision_store.list_decisions(
            source_kind="wechat", source_ids=candidates, action="write", state="consumed",
            record_types=sorted({str(event["subject"]) for event in wanted}), blobs=("decision_json",))
    except read_decision_store.ReadDecisionStoreUnavailable:
        return {}  # 读单决定这一轮读不到：只是少一条重核线索，下一轮再看，不挡领活。
    found: dict[str, list[dict[str, Any]]] = {}
    for event in wanted:
        event_key = event["event_key"]
        ids = set(later_ids.get(event_key) or ())
        seen = (seen_by_event or {}).get(event_key) or set()
        by_message: dict[int, dict[str, Any]] = {}
        for decision in decisions:
            if decision.record_type != event["subject"] or not str(decision.source_id or "").isdecimal():
                continue
            msg_id = int(decision.source_id)
            if msg_id not in ids or msg_id in seen or msg_id in by_message:
                continue
            try:
                readback = (json.loads(decision.decision_json or "{}") or {}).get("readback") or {}
            except (TypeError, ValueError):
                readback = {}
            if readback.get("verified") is not True:
                continue
            by_message[msg_id] = {
                "message_id": msg_id, "record_type": decision.record_type,
                "decision_id": decision.decision_id,
                "recorded_at": str(decision.consumed_at or decision.updated_at or ""),
            }
        if by_message:
            found[event_key] = [by_message[msg_id] for msg_id in sorted(by_message)[:_LATER_RECORDED_LIMIT]]
    return found


# 读到哪儿再判：一批消息出了待审，比这批最后一条早的消息（任何群）还在读，就先等它读完再交值班台（不问人、不报异常）。
# 为什么：每个群各读各的（生产群静默 3 分钟、交易群 10 分钟），读得快的群先读完就去查账，查不到就问“账上还没有”
# （例如生产群领料先出待审、值班台立刻问人，而交易群更早发的退货几分钟后才读完入账）。
# 等它读完再领，值班台领到时看的就是已入账的正式账，按现在的账判（要重读就照常让员工带提示重做），不另设自动重读。
# 同一个人在待审开出来之前接着发的也等：一次发得多会分两批读，缺的那页就在后一批。不等就叫前一批整批重读，
# 同批早记好的十张又各开一条待审（#5267，12-29 走查）。待审开出来以后再发的不等，免得一直发就一直不办。
# 做法照告警系统的成熟写法（Prometheus Alertmanager 的 inhibit_rules：另一条还在报时先压住这条），不自创判断。
# 收到 20 分钟还没读完的由健康巡检报“群消息没读完”（同一个 20 分钟，见 operations 的读单超时），不再等它。
READ_WAIT = timedelta(minutes=20)
_STILL_READING = QUEUED_WECHAT_SOURCE_STATUSES - {"pending_review", "failed", "semantic_quarantined"}


def _reviews_of(event: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in event.get("members") or [event] if item.get("event_kind") == "wechat_review"]


async def _batch_messages(events: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """每件有待审的群消息事件：这批的消息（按事件编号给）。"""
    wanted = {event["event_key"]: [int(number) for number in event.get("batch") or [event.get("source_id")]
                                   if str(number or "").isdecimal()] for event in events if _reviews_of(event)}
    found = await message_store.get_messages({number for ids in wanted.values() for number in ids})
    return {key: [found[number] for number in ids if number in found] for key, ids in wanted.items() if ids}


def _last_at(messages: list[Any]) -> datetime | None:
    return max(filter(None, (item.occurred_at for item in messages)), default=None)


def _opened_at(event: dict[str, Any]) -> datetime | None:
    """这件里最后一张待审是什么时候开出来的（待审记的是世界时，换成和消息时间一样的北京时间）。"""
    return business_time(max((datetime.fromisoformat(item["occurred_at"]) for item in _reviews_of(event) if item.get("occurred_at")),
                             default=None))


async def _reading_before(events: list[dict[str, Any]]) -> dict[str, list[int]]:
    """每件有待审的群消息事件：近 20 分钟收到、还在读的消息号：比这批最后一条早的（任何群），和同一个人接着发的。"""
    batches = await _batch_messages(events)
    reading = await message_store.list_messages(states=_STILL_READING, since=business_time(utc_now() - READ_WAIT),
                                                limit=500, with_content=False) if batches else []
    opened = {event["event_key"]: _opened_at(event) for event in events if event["event_key"] in batches}
    found = {key: sorted(item.id for item in reading if (last := _last_at(messages)) and item.occurred_at
                         and (item.occurred_at <= last or (opened[key] and item.occurred_at <= opened[key] and any(
                             (item.group_name, item.sender) == (message.group_name, message.sender) for message in messages)))
                         and item.id not in {message.id for message in messages})
             for key, messages in batches.items()}
    return {key: ids for key, ids in found.items() if ids}


def _later_seen(task: Task) -> set[int]:
    """值班台领这件时已经看过的“之后同群已入账”的消息（记在每次“开始办”上）。"""
    return {int(value) for item in task._of(store.CLAIM)
            for value in item["meta"].get("later_recorded") or () if str(value).isdecimal()}


def _case_refs(registry: Any, event: dict[str, Any]) -> list[dict[str, Any]]:
    """去哪里读案情：登记的案情事实 + 它要的编号。只给引用，不抄内容。"""
    if event.get("direct_todo"):
        return []
    if event.get("item_key") or event.get("round_item_keys"):
        # 事项待办：同一件里合进来的几条待办（同一原因挂在同一张单据上）各给一条案情引用。
        # 邮件待审也带待办编号但没有事项编号，走下面登记的案情事实。
        return [{"tool": "platform_query_fact", "fact_id": "company_work_items", "params": {"item_key": item_key}}
                for item_key in event.get("round_item_keys") or [event["item_key"]]]
    route = registry.duty_desk_answer_routes().get(str(event["event_kind"])) or {}
    fact_id = route.get("case_fact")
    if not fact_id:
        return []
    fact = next((item for item in registry.business_facts() if item.get("fact_id") == fact_id), {})
    ids = {"review_id": event.get("object_id"), "message_id": event.get("source_id")}
    required = (fact.get("params") or {}).get("required") or []
    return [{"tool": "platform_query_fact", "fact_id": fact_id,
             "params": {name: ids[name] for name in required if name in ids}}]


async def _rereading(db: AsyncSession, event: dict[str, Any]) -> bool:
    """这件的来源消息（含同一件里的整批）还在员工的读单队列里（重做没读完）。"""
    if event.get("event_kind") not in _RERUN_KINDS or not event.get("source_id"):
        return False
    if event["event_kind"] in _MAIL_KINDS:
        return await mail_rereading(db, message_id=int(event["source_id"]))
    ids = {int(event["source_id"]), *(int(number) for number in event.get("batch") or ())}
    return any(message.parse_status == "agent_pending" for message in (await message_store.get_messages(ids)).values())


def _auto_rerun_hint(task: Task) -> str:
    """沿用值班台上一次给员工的提示；没有就用交开发时写清的依据。"""
    for note in reversed(task.notes):
        note_text = str(note.get("text") or "")
        if note_text.startswith(("已让员工带提示重做待审单", "已让员工带提示重读邮件")) and "：" in note_text:
            return note_text.split("：", 1)[1].strip()[:REVIEW_HINT_LIMIT]
    result = task.last_result
    basis = str(result["meta"].get("summary") or "").strip() if result else ""
    return ("对应的程序问题已修好上线，请按原来源重做；值班台之前的核对：" + basis)[:REVIEW_HINT_LIMIT] if basis else (
        "对应的程序问题已修好上线，请按原来源重做。")


async def _latest_read(db: AsyncSession, message_id: int, kind: str = "wechat"):
    """这条来源最近一次被读单的那一窗（读单批次）；``kind`` 是来源引用的前缀（wechat / mail）。"""
    return await source_cluster_store.latest_cluster_for_source(f"{kind}:{int(message_id)}", blobs=())


async def _requeue_quarantined_source(
    db: AsyncSession, message_id: int, *, hint: str | None = None, actor: str = ACTOR_REF,
) -> dict[str, Any]:
    """被隔离的来源：交给它最近所在那一窗的员工，走技术补救重排（只重排还停在技术失败的成员）。"""
    from backend.modules.platform.agent_runtime.public import (
        binding_for_agent, requeue_business_agent_semantic_cluster,
    )

    message = await message_store.get_message(message_id)
    if message is None or message.parse_status != "semantic_quarantined":
        raise ValueError("source is no longer quarantined")
    cluster = await _latest_read(db, message_id)
    binding = binding_for_agent(str(cluster.agent_name or "")) if cluster is not None else None
    if binding is None:
        raise ValueError("source has no persisted cluster or semantic agent to rerun")
    return await requeue_business_agent_semantic_cluster(
        db=db, cluster_row_id=int(cluster.id), adapter=binding.adapter, actor=actor,
        reason="duty_board_hinted_technical_recovery" if hint else "duty_board_fixed_technical_recovery",
        force_new_execution=True, hint=hint,
    )


async def _auto_rerun(db: AsyncSession, task: Task) -> bool:
    """挂的开发议题修好上线后，领任务时替值班排一次重做；排上了返回 True（这件先不交出去），排不上就照常交值班台。"""
    event, version, mark = task.event, semantic_runtime_code_version(), task.fix_mark
    what, why = f"来源 {event.get('source_id')}", _fix_text(mark)
    # 识别做法和提示都没变时，读单记录自己沿用上次的识别结果（不再调模型），只把负责方预览在新版上重跑一遍。
    try:
        if event["event_kind"] in _MAIL_KINDS:
            what, hint = f"邮件 {int(event['source_id'])}", _auto_rerun_hint(task)
            await requeue_mail_with_hint(db, message_id=int(event["source_id"]), hint=hint, actor=ACTOR_REF)
            note, requeued = f"{why}：领任务时已自动让员工重读{what}，读完再交值班台：{hint}", True
        elif event["event_kind"] == "wechat_technical_failure":
            what = f"来源消息 {int(event['source_id'])} 所在的那一窗"
            await _requeue_quarantined_source(db, int(event["source_id"]))
            note, requeued = (f"{why}：领任务时已自动让员工重排{what}（只重排还停在技术失败的来源；"
                              "同一来源重交认回已入账的原单，不另记），读完再交值班台"), True
        else:
            what, hint = f"待审单 {int(event['object_id'])}", _auto_rerun_hint(task)
            await requeue_review_with_hint(db=db, review_id=int(event["object_id"]), hint=hint, actor=ACTOR_REF)
            note, requeued = f"{why}：领任务时已自动让员工重做{what}，读完再交值班台：{hint}", True
    except ValueError as exc:
        note, requeued = f"{why}，自动重做{what}没排上（{exc}），直接交值班台办", False
    await db.commit()
    await store.add_comment(task.comment_target(), store.RERUN, note[:2000], version=version,
                            **({"fixed": mark["meta"]["id"]} if mark else {}))
    return requeued


# ----------------------------------------------------------------- 领活

def _fix_rerun(task: Task) -> bool:
    """挂的开发议题修好上线了、还没按它重看过，且这件能自动重读：领的时候先替值班台排一次重做。"""
    return task.fix_mark is not None and _needs_rerun(task)


async def _dev_relook(db: AsyncSession, task: Task, before: dict[str, Any]) -> str | None:
    """交开发的件什么时候再看一次，只在这一处判断：返回 "look"（交回值班台）、"rerun"（先自动重做，读完再交回）或 None。

    只认两种触发（所有者 12-08 批 #3902：发了新版不重跑，12-05 至 12-08 重跑 67 次几乎全白跑）：
    1. 来了新证据：换了事件、来源指纹变了，或先放着的那件被拿出来过；
    2. 挂的开发议题修好上线（_fix_mark）：能重读的先重做一遍，重做读完再交回值班台；不能重读的直接交回。
       “重做读完”认最后结果之后有重做、来源已不在读。重读可能只改了原待审，指纹没变，
       也应当交回。值班台交了新结果以后重做就在结果之前，不会反复交回。
    来源还在读的一律等回读（同批任一待办已把来源排上）。12-09 所有者追问“同样的苗头为啥不一起修”：
    原来这三种在领活里各写一段、关掉后重开的又另判一次且只认技术失败，现在都走这里和 _fix_rerun。"""
    if _changed(before, task.event) or task.reopened_after_result:
        return "look"
    result = task.last_result
    if task.fix_mark is None and not (result and _after(task._of(store.RERUN), result["at"])):
        return None
    if await _rereading(db, task.event):
        return None
    return "rerun" if _fix_rerun(task) else "look"


def _needs_rerun(task: Task) -> bool:
    """修好上线后能自动重做（重读来源）的件；别的交回值班台看。"""
    event = task.event
    # 所有者答过话的邮件不再自动重读：邮件重读一次就是新一轮待审，会又交回值班台、一直绕。
    if event.get("event_kind") in _MAIL_KINDS and task.owner_words:
        return False
    return event.get("event_kind") in _RERUN_KINDS and bool(event.get("object_id"))


async def _plan(db: AsyncSession, registry: Any) -> dict[str, Any]:
    """这一轮能领哪些（只读，不写）：所有者已回话的在前，然后是新事和其他能领的；外加要收尾、要重开、要补办的。"""
    source_errors = []
    events = await _current_events(db, registry, source_errors=source_errors)
    tasks, copies, timelines, current = await _board(events)
    answered, fresh, other, stale, reopen, park, restore, repair, stalled, noted = [], [], [], [], [], [], [], [], [], []
    active_event_keys = {key for event in current.values() for key in _identities(event)}
    current_mail = {event["source_id"] for event in current.values() if event["event_kind"] == "mail_review"}
    # 在等所有者回话的群消息待审：之后同群又入账了同类单据、值班台还没看过的，交回值班台重核（见 _later_recorded）。
    waiting_later = [(current[key], _later_seen(task)) for key, task in tasks.items()
                     if key in current and (task.awaiting_owner or task.stalled_claim)]
    later = await _later_recorded(
        [event for event, _ in waiting_later],
        seen_by_event={event["event_key"]: seen for event, seen in waiting_later},
    )
    # 有待审的群消息事件：比这批早的消息还在读就先等（见 _reading_before）。
    reading = await _reading_before([event for event in current.values() if _reviews_of(event)])

    for key, task in tasks.items():
        if source_errors and (task.native or task.event.get("todo_key")) and key not in current:
            continue  # 未读到来源的待办留到下一轮，不能拿旧状态领取或关闭。
        if (task.native and key not in current and task.event.get("owner_reply_only")
                and not task.instructed and task.fix_mark is None):
            continue  # 没有登记来源的原生待办，仍可由所有者留言交办，或在交开发修好上线后按 fixed 标记重看一次。
        held = _kept_candidate(task)
        if not task.native and key not in current:
            if task.event.get("event_kind") in store.MESSAGE_EVENT_KINDS and task.event["event_key"] in active_event_keys:
                repair.append((task, "close", "同一事件已有独立待办，旧副本归档"))
                continue
            technical = task.event.get("event_kind") == "wechat_technical_failure"
            if held and not technical:
                continue
            state = await _source_state(db, registry, task.event) if task.event.get("event_kind") else "retired"
            if state not in ("active", "unknown"):
                stale.append((task, "来源已退役（不再登记）" if state == "retired" else "来源已正式关闭", state))
                continue
            if task.event.get("event_kind") == "mail_review" and task.event["source_id"] in current_mail:
                continue  # 仍开着的较早审核单等当前一轮办完再领。
            if technical:
                continue  # 退出隔离清单后，在读的只等回读，离队的直接收尾，不受旧租约阻挡。
        if held:
            continue
        if key in current:
            task.event = {**task.event, **current[key]}
        if task.kept_by_person:
            continue
        if task.awaiting_owner and task.last_ask["meta"].get("notice"):
            noted.append(task)
            continue
        # 所有者答过的要能办掉（所有者 2026-08-24 原话：“前面的5条 都已经确认保留了 为啥还要再提起？？”）：
        # 不管这件是挂着的、交过结果的还是在等回答，只要来了所有者还没被看过的新回话，就排到最前面领。
        # 判断只在这一处，下面各分支不再各查一遍。
        if task.new_replies:
            answered.append((task, task.new_replies))
            continue
        result = task.last_result
        outcome = result["meta"].get("outcome") if result is not None else None
        # 交开发的件等修好后续办，不能让被动扫描提前结案。
        if task.native and task.event.get("owner_resolves_todo") and not task.watched and outcome != "dev":
            if await _source_state(db, registry, task.event) == "resolved":
                repair.append((task, "close", "已回读原单确认满足办结条件"))
                continue
        if task.stalled_claim and not later.get(task.event["event_key"]):
            if not task._of(store.CLAIM, store.RELEASE)[-1]["meta"].get("stalled"):
                stalled.append(task)
            continue
        if task.waits_for(tasks):
            continue
        if (task.watched or task.event.get("waits_for")) and not task.instructed:
            if task.escalated:
                restore.append(task)
            elif not task.until and not (task.watched and outcome == "watch"):
                park.append(task)  # 规则刚生成的，和定这条规矩以前就放着的：补上等什么、最晚哪天
            elif not task.until or task.expired or task.recheck_due:
                restore.append(task)
            elif not task.native and await _shelve_changed(db, registry, task, current.get(key)):
                restore.append(task)
            continue
        # 仅在所有者回复后才领的关注待办，若此前已因所有者回复领办并交开发，
        # 开发修好后写入 fixed 标记（task.fix_mark 非空）时放行进入 _dev_relook 重看一次，
        # 领办后 _fix_mark 失效不会重复领，也不影响未回复关注的跳过规矩（12-08 规矩 #3902）。
        if task.event.get("owner_reply_only") and not task.instructed and task.fix_mark is None:
            continue
        if task.event["event_key"] in reading:
            continue  # 比这批早的消息还在读：读完再看，不领、不问
        if result is not None and not task.awaiting_owner and not task.instructed:
            if outcome == "watch" and not task.watched:
                other.append((task, None))  # 值班台转的关注又被所有者转回异常：照新事办
                continue
            if outcome == "dev":
                if relook := await _dev_relook(db, task, task.result_event(result)):
                    other.append((task, "rerun" if relook == "rerun" else None))
                continue
            if _changed(task.result_event(result), task.event) or task.reopened_after_result:
                other.append((task, None))  # 交过结果以后又出了一回：照新事办
                continue
            if (not task.native or task.event.get("owner_resolves_todo")) and outcome in ("done", "not_needed"):
                if task.event.get("event_kind") in store.MESSAGE_EVENT_KINDS:
                    other.append((task, None))  # 旧结果不能关仍在当前待办来源里的这件。
                    continue
                repair.append((task, "close", str(result["meta"].get("summary") or "已办完")))
            elif (not task.native or task.event.get("owner_resolves_todo")) and outcome == "shelved":
                quote = ((result["meta"].get("hold_basis") or {}).get("owner_quote") or "先放着")[:500]
                repair.append((task, "watch", quote))  # 日子没写上的重新起数
            continue  # 这一次出现已经交过结果：不再领
        if task.awaiting_owner:
            # 所有者 2026-08-24 原话：“前面的5条 都已经确认保留了 为啥还要再提起？？”。
            # 等回答的一律等所有者回话，发了新版也不重读（所有者 12-08，#3902）；只有来了新证据才交回值班台重核：
            # 来源指纹变了（重读出了新结果），或同群后来又入账了同类单据。
            if (not task.native and _changed(store.stored_event(task.rows[0]) or {}, task.event)
                    and not await _rereading(db, task.event)):
                other.append((task, None))
            elif later.get(task.event["event_key"]):
                other.append((task, None))
            continue
        if await _rereading(db, task.event):
            # 来源还在读（不论是值班台带提示重做、技术重试还是命令行重排的）：等回读。原来只认技术重试留的记号，
            # 带提示重做记的是备注，刚排完下一轮又派出去撞车（#4179，12-14 8526）。
            continue
        if not task.timeline:
            fresh.append(task)  # 还没人碰过的（新建的值班台待办、模块待办）
            continue
        other.append((task, None))
    for key, event in current.items():
        if key in tasks:
            continue
        if event.get("todo_key"):
            continue  # 模块待办这一轮没读到开着的副本：不替它建，下一轮再看
        history = copies.get(key, [])
        pending = _task(key, event, [], timelines, copies)
        if pending.kept_by_person:
            continue
        if pending.new_replies:
            answered.append((pending, pending.new_replies))
            continue
        if pending.awaiting_owner:
            continue  # 旧版直接在原待审上问过、老板还没答：不重问
        if not history:
            if event["event_key"] not in reading:  # 比这批早的消息还在读：读完再建这件
                fresh.append(event)
            continue
        # 值班台自己的待办已经关了、来源又开着：换了事件或来源指纹变了就照新事重开；群消息、邮件的来源还开着也重开，
        # 挂的议题修好上线、能重读的先自动重做（和开着的件同一条规则，见 _fix_rerun）。比的是最后一个结果记下的事件。
        timeline = timelines.get(key, [])
        results = [item for item in timeline if item["tag"] == store.RESULT]
        latest = max(history, key=lambda row: str(row.get("modified") or ""))
        before = (results[-1]["meta"].get("event") if results else None) or store.stored_event(latest) or {}
        if _changed(before, event):
            reopen.append((event, None))
        elif event.get("event_kind") in store.MESSAGE_EVENT_KINDS:
            reopen.append((event, "rerun" if _fix_rerun(pending) else None))
    return {"source_errors": source_errors, "events": events, "tasks": tasks, "copies": copies, "answered": answered, "fresh": fresh, "other": other,
            "stale": stale, "reopen": reopen, "park": park, "restore": restore, "repair": repair, "later": later,
            "stalled": stalled, "noted": noted}


async def _shelve_changed(db: AsyncSession, registry: Any, task: Task, event: dict[str, Any] | None) -> bool:
    """先放着的那件：来源指纹变了，或者引用的原搁置答复不成立了，就重新出现。"""
    if event is None:
        return False
    result = task.last_result
    if _changed(store.stored_event(task.rows[0]) or {}, event):
        return True
    basis = (result["meta"].get("hold_basis") if result else None) or {}
    if basis.get("kind") != "related":
        return False
    probe = Task(task.key, {**task.event, **event}, task.rows, task.timeline)
    return await _hold_basis(db, registry, probe, basis.get("reply_id")) != basis


def _changed(stored: dict[str, Any], event: dict[str, Any]) -> bool:
    """同一件事又出了一回：换了一个事件（同一封邮件从待审变成读坏了、同一条群消息换了一张待审单），或来源指纹变了。"""
    return (str(stored.get("event_key")) != str(event.get("event_key"))
            or str(stored.get("fingerprint")) != str(event.get("fingerprint")))


async def _preview_every_packet(db: AsyncSession, registry: Any) -> dict[str, Any]:
    plan = await _plan(db, registry)
    targets = [*_candidates(plan), *(("paused", task, None) for task in plan["tasks"].values() if task.stalled_claim)]
    failed = []
    for kind, target, _extra in targets:
        task = target if isinstance(target, Task) else Task(_task_key(target), target, [], [])
        try:
            await _packet(db, registry, task, claim_token=None, events=plan["events"], tasks=plan["tasks"],
                          later_recorded=plan["later"].get(task.event.get("event_key")))
        except Exception as exc:  # noqa: BLE001 - 逐件报出，不因一件出错漏看后面的
            failed.append({"task_id": task.key, "event_kind": task.event.get("event_kind"), "candidate": kind,
                           "error": f"{type(exc).__name__}: {exc}"[:300]})
    return {"status": "failed" if failed else "ok", "checked": len(targets), "failed": failed,
            "open_events": len(plan["events"]),
            **({"source_errors": plan["source_errors"]} if plan["source_errors"] else {})}


def _candidates(plan: dict[str, Any]) -> list[tuple[str, Any, Any]]:
    """（种类, 对象, 附加）按领的先后：已回话的、新事、重开的、其他未主动放下的、主动放下的（按放下时间升序，跳过 10 分钟实时对话租约）。
    没办出结果刚放下的，满 2 分钟才再给，免得三次机会几分钟就用完；断线放下的不拦，同一轮要换个模型接着办。"""
    lately = datetime.now(timezone.utc) - RETRY_WAIT
    unreleased = [(task, mode) for task, mode in plan["other"] if task.voluntary_release_at is None]
    released = sorted(
        ((task, mode) for task, mode in plan["other"] if (at := task.voluntary_release_at) is not None
         and (at <= lately or task._of(store.RELEASE)[-1]["meta"].get("down"))),
        key=lambda pair: pair[0].voluntary_release_at or datetime.min.replace(tzinfo=timezone.utc),
    )
    return ([("answered", task, replies) for task, replies in plan["answered"]]
           + [("fresh", event, None) for event in plan["fresh"]]
           + [("reopen", event, mode) for event, mode in plan["reopen"]]
           + [("other", task, mode) for task, mode in unreleased]
           + [("other", task, mode) for task, mode in released])


async def _close_stale(db: AsyncSession, plan: dict[str, Any]) -> None:
    """收掉正式关闭的来源，或补办之前已记录的结果。"""
    for task, reason, state in plan["stale"]:
        summary = f"{reason}，任务板自动收尾"
        try:
            await store.add_comment(task.comment_target(), store.RESULT, summary, outcome="not_needed",
                                    summary=summary, source_state=state, code_version=semantic_runtime_code_version(),
                                    event=task.event)
            await _resolve_task(task, "close", summary)
        except store.DutyStoreUnavailable:
            continue  # 这件刚变过：下一轮再收
    for task in plan["park"]:
        try:
            event, since = task.event, _occurrence_start(task.rows[0])
            reason = str(task.rows[0].get("bizhub_watch_reason") or event.get("waits_for"))
            await _resolve_task(task, "watch", reason, date=watch_until(
                event.get("watch_rule") or "", since and since.astimezone(ZoneInfo(settings.business_timezone)).date()))
        except store.DutyStoreUnavailable:
            continue
    for task in plan["restore"]:
        # 到期没等来的转回异常接着办；所有者说先放着的到期、次日先核一遍的，回到原来那一栏由值班台先看。
        overdue = task.expired and not ((task.last_result or {}).get("meta") or {}).get("outcome") == "shelved"
        waits = str(task.rows[0].get("bizhub_watch_reason") or task.event.get("waits_for") or "").removeprefix("值班台：")
        note = ("提醒类别已升级，重新核实" if task.escalated else
                f"等到 {task.until} 还没等来，转回异常接着办" if overdue
                else f"先放到 {task.until}，到期了，先核一遍" if task.expired
                else "先核一遍来了没有" if task.recheck_due or not task.until else "先放着的依据变了，重新拿出来办")
        if waits:
            note += f"。原来写的：{waits}"
        try:
            # 清关注原因和留下复核记录同一笔提交，不能清完了才发现说明写不进去。
            content, _ = store.body(store.RELEASE, note, reopened=True)
            await store.apply([store.resolve_action(task.key, task.rows, "restore", "", overdue=overdue),
                               store.comment_action(task.comment_target(), content)])
        except store.DutyStoreUnavailable:
            continue
    for task, outcome, note in plan["repair"]:
        # 结果记上了、待办却没关上（或没挂上关注）：补办，不让它一直开着没人领。
        try:
            await _resolve_task(task, outcome, note)
        except store.DutyStoreUnavailable:
            continue
    for task in plan["stalled"]:
        # 三次没进展：消息、邮件读出来的把那几张单摆回“要你处理”直接点，读单写好的那句问话就在卡上（页面照停住的记号摆）；
        # 其余的问老板一句，问话在前，卡在哪在后。醒着放下的在 add_note 就拦住了，到这里的多半是办到一半断了、没来得及问。
        # 为什么：以前只写“连续尝试未推进”，落在“异常”里，首页不数，老板不知道缺什么，一直停着（#5313）。
        try:
            missing = task.missing
            if task.stall_goes_to_owner:
                question = f"{store.GAVE_UP}\n卡在：{missing}" if missing else store.GAVE_UP
                await store.add_comment(task.comment_target(), store.ASK, question, question=question)
                if not task.native:
                    await ensure_duty_todo(task.event, role=store.owner_role(), task_key=task.key)
            else:
                await store.add_comment(task.comment_target(), store.RELEASE, missing or store.CLAIM_PAUSED_TEXT, stalled=True,
                                        fingerprint=task.event.get("fingerprint"))
        except store.DutyStoreUnavailable:
            continue
    for task in plan["noted"]:
        # 旧版改完账留一句等老板点“知道了”，现在都进处理记录、不用点：换版时还没点的自动收掉。
        text = task.last_ask["text"]
        try:
            await store.add_comment(task.comment_target(), store.RESULT, f"已办结：{text}", outcome="done", summary=text,
                                    owner_notice=text, event=task.event)
            await _resolve_task(task, "close", "改账已记进处理记录")
        except store.DutyStoreUnavailable:
            continue


async def _resolve_task(task: Task, outcome: str, note: str, **more: Any) -> None:
    if outcome == "watch":
        more.setdefault("date", watch_until())
    action = store.resolve_action(task.key, task.rows, outcome, note, **more)
    await store.apply([action])


# 交给值班台模型的时刻栏：任务板内部一律世界时（和租约同一个钟），交出去前换成北京时间带时区。
# 为什么：模型照抄世界时写进进展和问所有者的话，所有者看到“03:09（世界时）”还得自己加 8 小时（12-08 真人验收）。
_MODEL_TIME_KEYS = frozenset({"at", "occurred_at", "answered_at", "floor_at"})


def _business_times(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: (_local_instant(item) if key in _MODEL_TIME_KEYS else _business_times(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_business_times(item) for item in value]
    return value


def _local_instant(value: Any) -> Any:
    if not isinstance(value, (str, datetime)) or not value:
        return value
    instant = _utc_instant(value)
    return instant.astimezone(ZoneInfo(settings.business_timezone)).isoformat() if instant else value


async def _packet(db: AsyncSession, registry: Any, task: Task, **context: Any) -> dict[str, Any]:
    return _business_times(await _raw_packet(db, registry, task, **context))


async def _open_reviews(event: Mapping[str, Any]) -> list[Any]:
    """这件事里还开着的待审（群消息、网页交的、邮件）。"""
    reviews = [await review_todo_store.get_wechat_review(item["object_id"]) for item in _reviews_of(event)]
    if event.get("event_kind") == "mail_review" and (number := str(event["event_key"]).rsplit(":", 1)[-1]).isdecimal():
        reviews.append(await review_todo_store.get_mail_review(int(number)))
    return [review for review in reviews if review is not None and review_todo_store.is_open(review)]


def _review_payload(review: Any) -> dict[str, Any]:
    return (json.loads(review.payload_json or "{}").get("editable_owner_command") or {}).get("payload") or {}


def _owners_call(review: Any) -> bool:
    """这张停着是在等老板定，不是程序办不了：是不是同一笔、认不认得这家、只等他点的、没写价又没让值班台定价的。"""
    risks = json.loads(review.payload_json or "{}").get("risks") or []
    return bool(store.choices(review, False) is not None or review_todo_store.awaits_click(review)
                or any(risk.get("code") == "master_data_ambiguous" for risk in risks)
                or not attention_policy().desk_settles_price
                and any("rate" in line and line["rate"] is None for line in _review_payload(review).get("lines") or ()))


async def card_answers(review_id: int, by_owner: bool) -> dict[str, Any] | None:
    review = await review_todo_store.get_wechat_review(review_id)
    return store.choices(review, by_owner) if review is not None else None


async def may_open_separately(review_id: int) -> bool:
    """续办被程序自己卡住的这张，能不能另开一张新单把它记上。等老板定的一律不行（#4823：单还停着又另开一张，记了两遍）。"""
    review = await review_todo_store.get_wechat_review(review_id)
    return review is not None and review_todo_store.is_open(review) and not _owners_call(review)


_PAYMENTS = frozenset({"Payment Entry", "Journal Entry", "sales_money.payment", "sales_money.journal_entry", "procurement_money.payment"})


async def open_wechat_reviews(event: Mapping[str, Any], opening: set[str]) -> dict[int, int]:
    """这件里还停着、另开 ``opening`` 这种单会记重的群消息和网页待审：待审号对消息号。

    收付款只会和收付款记重，货和票只会和货、票记重；对账表本来不记账。为什么要分：付款停着是因为缺那张采购单，
    照老板的话补采购单也拦，付款就永远办不完（#5043）。"""
    waiting = {}
    for review in await _open_reviews(event):
        spec = get_runtime_record_spec(review.record_type or "")
        pays = spec is not None and "payment_method" in (spec.facts_schema.get("properties") or {})
        if review.kind == review_todo_store.WECHAT and pays in {kind in _PAYMENTS for kind in opening} and not (
                spec is not None and spec.effect == "context" and spec.owner_case_context_reader):
            waiting[review.id] = int(review.wechat_message_id)
    return waiting


async def require_recorded(recorded_in: Any) -> None:
    """值班台自己把一张待审按“不入账”关掉以前，核它说的那张真是本公司记上了账的；是不是这一笔由它看过原图定（所有者 12-27）。
    老板说过的、照抄卡上答法的不走这里。

    为什么：委外送回的货它看完图写一段理由就替老板关了，账上没有、也没人知道（#4795）。"""
    refs = [str(ref).partition(":")[::2] for ref in (recorded_in if isinstance(recorded_in, list) else [recorded_in]) if ref]
    if not refs or not all(kind and name for kind, name in refs):
        raise PermissionError("老板没说过不用记，要自己关就写明已经记在账上哪张单：resolution 里加 \"recorded_in\": [\"单据类型:单号\"]。账上没有就 ask 一句。")
    recorded = await store._with_ledger("账上那张单读不到", lambda erp: _recorded_docs(erp, refs))
    if missing := "、".join(f"{kind}:{name}" for (kind, name), docs in zip(refs, recorded) if not docs):
        raise PermissionError(f"{missing} 不算记上了账（账上没有、还是草稿、已作废，或是别家公司的），不能凭它关。")


async def _recorded_docs(erp: Any, refs: list[tuple[str, str]]) -> list[list[dict[str, Any]]]:
    """每张只留算数的：本公司已提交的；生产轮次、加工任务从来不走提交，没作废、没弃用就算。"""
    production = store._operations("PRODUCTION_DOCUMENTS")
    return [[doc for doc in await erp.list(kind, fields=["*"], filters=[["name", "=", name]], live=True)
             if doc["docstatus"] == (kind not in production) and doc.get("company") in (None, settings.erpnext_company)
             and not doc.get("voided") and doc.get("status") != "已弃用"] for kind, name in refs]


async def _materials(task: Task) -> dict[str, Any]:
    """领到手就能看的材料：为什么停、读出来的内容、能照抄的答法、原话原文、老板那句话的凭据。

    以前只有通用版给这些，企业站要自己再查一遍；邮件那条往来值班台的账号看不到，不给原文它连是哪封都不知道（#4823）。"""
    event, words = task.event, task.standing_words
    reviews = []
    for review in await _open_reviews(event):
        stored = json.loads(review.payload_json or "{}")
        answers = store.choices(review, words)
        reviews.append({"event_key": f"wechat-review:{review.id}" if review.kind == review_todo_store.WECHAT else event["event_key"],
                        "review_id": review.id, "record_type": review.record_type,
                        "risks": stored.get("risks") or stored.get("_review_reason"),  # 撤回复核只有一句原因
                        "payload": _review_payload(review) or None,
                        **({"answers": list(answers)} if answers is not None else {})})
    ids, kind, name = _event_wechat_source_ids(event), event.get("reference_doctype") or event.get("reference_type"), event.get("reference_name")
    if task.native and kind and name:  # 交办改哪张单的：那张单是凭哪几条消息记的
        ids.update(await store._with_ledger("原消息读不到", lambda erp: store._operations("document_message_ids")(erp, kind, name)))
    messages = (await message_store.get_messages(ids)).values()
    return {"reviews": reviews,
            "messages": [{"message_id": item.id, "scope": item.group_name, "sender": item.sender, "sent_at": str(item.occurred_at or "")[:16],
                          "text": (item.content or "")[:4000]} for item in messages],
            **({"description": store.plain(task.rows[0].get("description"))[:4000]} if task.native and task.rows else {}),
            **({"answer_id": f"{_OWNER_WORDS_PREFIX}{words[-1]['id']}"} if words else {})}


async def _raw_packet(db: AsyncSession, registry: Any, task: Task, *, claim_token: str | None,
                      events: list[dict[str, Any]], tasks: dict[str, Task],
                      later_recorded: list[dict[str, Any]] | None = None,
                      related: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    event = task.event
    event_key = event.get("event_key")
    later = (later_recorded if later_recorded is not None else
             (await _later_recorded([event], seen_by_event={event_key: _later_seen(task)})).get(event_key))
    return {
        "task_id": task.key, "claim_token": claim_token, "lease_seconds": LEASE_SECONDS,
        "event": event, "source_state": await _source_state(db, registry, event),
        # 一件事里每张待审、每条技术失败各给一条案情引用（成员在 event.members 里）。
        "case_refs": list({json.dumps(ref, sort_keys=True, default=str): ref for item in event.get("members") or [event]
                           for ref in _case_refs(registry, {**event, **item})}.values()),
        "owner_words": await owner_words(db, event["event_key"], task=task),
        "related": related if related is not None else await _related(db, registry, event, events, tasks),
        **await _materials(task),
        # 这条之后同群已入账的同类单据：先按正式记录核这道题是不是已被它办掉（见 _later_recorded）。
        **({"later_recorded": later, "later_recorded_hint": LATER_RECORDED_HINT} if later else {}),
        "notes": task.notes, "questions": task.questions, "owner_replies": task.owner_replies,
        **({"earlier_versions": task.earlier[-12:]} if task.earlier else {}),
        # 只在真领到时读（预览和上线逐件组装不读，免得每两分钟多扫一遍评论）。
        **({"open_dev_handoffs": await _open_dev_handoffs(exclude=task.key)}
           if claim_token and await store.dev_handoffs_installed() else {}),
    }


async def _open_dev_handoffs(*, exclude: str = "") -> list[dict[str, Any]]:
    """近几天最后一次结果仍是交开发的件（每件取最近那次结论），供交开发时用 ``same_as`` 点名同一个程序问题。"""
    comments = await store.read_result_comments(since=utc_now() - DEV_HANDOFF_LOOKBACK)
    keys = {str(row["name"]): str(row.get("bizhub_todo_key") or "")
            for row in await _todos_by_name({item["todo"] for item in comments})}
    seen: set[str] = set()
    items = []
    for comment in comments:  # 最新的在前：每件只认最近一次结果
        key = keys.get(comment["todo"]) or ""
        if not key or key in seen:
            continue
        seen.add(key)
        meta = comment["meta"]
        if key == exclude or meta.get("outcome") != "dev":
            continue
        event = meta.get("event") or {}
        items.append({"task_id": key, "at": comment["at"], "dev_level": meta.get("dev_level") or "generic",
                      "event_kind": event.get("event_kind"),
                      "summary": str(meta.get("summary") or "")[:DEV_HANDOFF_SUMMARY_LIMIT]})
    return items


async def _reload(key: str, event: dict[str, Any]) -> Task:
    """重读一件：开着的副本是任务本身，评论连同已关副本下的一起读（改派过的，问和答记在不同副本下）。"""
    rows = await store.read_todos([key, *_owner_todo_keys(event)], statuses=("Open", "Closed"))
    mine = [row for row in rows if row["bizhub_todo_key"] == key]
    # 改账是作废旧单、开新单，或一挂好订单就核清了，账本顺手关掉这件待办：这一轮还得能接着改别的、收尾。只认最后动过的那一份，老板自己关的、交给别人的不碰；值班台没单独账号的分不清谁关的，只认作废带关的。
    opened = [row for row in mine if row["status"] == "Open"] or [
        row for row in sorted(await store.read_todos([key], statuses=("Closed", "Cancelled")), key=lambda row: str(row["modified"]))[-1:]
        if row["modified_by"] not in await store.owner_users() and not store.kept_by_person([{**row, "status": "Open"}]) and (
            await store.voided(row) or settings.erpnext_duty_task_api_token.strip() and row["modified_by"] == await store.service_user())]
    if not opened:
        raise ValueError("这件任务的待办已关，请重新领")
    copies: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        copies.setdefault(str(row["bizhub_todo_key"]), []).append(row)
    return _task(key, event, opened, await store.read_timelines(rows), copies)


async def next_task(db: AsyncSession, *, preview: bool = False, preview_all: bool = False, sweep: bool = False) -> dict[str, Any]:
    """领下一件（带租约）；``preview`` 只看会领到哪件，不写任何东西；``sweep`` 只收尾、补编号，不领。
    ``preview_all`` 给上线合成检查用：能领的和已暂停重领的每一件都按领取时的样子组装一遍，只报哪件组装出错，不写任何东西。"""
    registry = get_runtime_registry()
    if preview_all:
        return await _preview_every_packet(db, registry)
    if preview:
        plan = await _plan(db, registry)
        partial = {"source_errors": plan["source_errors"]} if plan["source_errors"] else {}
        candidates = _candidates(plan)
        if not candidates:
            # 空板仍可能有旧待办要收尾，预览只提示，仍由正式 next 持锁处理。
            cleanup = any(plan[key] for key in ("stale", "park", "restore", "repair", "stalled", "noted")) or await store.unnumbered()
            return {"status": "unavailable" if partial else "empty", "open_events": len(plan["events"]),
                    **({"cleanup_pending": True} if cleanup else {}), **partial}
        kind, target, extra = candidates[0]
        task = target if isinstance(target, Task) else Task(_task_key(target), target, [], [])
        return {"status": "preview", **partial, "would_claim": await _packet(
            db, registry, task, claim_token=None, events=plan["events"], tasks=plan["tasks"],
            later_recorded=plan["later"].get(task.event.get("event_key"))),
            "candidates": len(candidates), "open_events": len(plan["events"])}
    async with _locked():
        await store.number_handed_over()
        plan = await _plan(db, registry)
        partial = {"source_errors": plan["source_errors"]} if plan["source_errors"] else {}
        await _close_stale(db, plan)
        version = semantic_runtime_code_version()
        failure = None
        for kind, target, extra in () if sweep else _candidates(plan):
            try:
                taken = await _take(db, kind, target, extra, version, plan=plan)
            except (store.DutyStoreUnavailable, ValueError) as exc:
                failure = exc  # 这件刚变过或写不进去：领下一件
                continue
            if taken is None:
                continue
            task, later_batch, related = taken
            claim = task.lease()
            return {"status": "claimed", **partial, **await _packet(
                db, registry, task, claim_token=claim["meta"]["id"], events=plan["events"], tasks=plan["tasks"],
                later_recorded=later_batch, related=related)}
        if failure is not None and isinstance(failure, store.DutyStoreUnavailable):
            raise failure  # 一件都没领上、又是 ERPNext 写不进去：照实报错，不当成“没活”
        return {"status": "unavailable" if partial else "empty", "open_events": len(plan["events"]), **partial}


async def _take(
    db: AsyncSession, kind: str, target: Any, extra: Any, version: str,
    *, plan: dict[str, Any],
) -> tuple[Task, list[dict[str, Any]], list[dict[str, Any]]] | None:
    """把一个候选变成领到手的任务（建待办、改派回来、自动重做、记“开始办”）；排了自动重做的先不交出去，返回 None。"""
    if kind in ("fresh", "reopen") and not isinstance(target, Task):
        await ensure_duty_todo(target)
        task = await _reload(_task_key(target), target)
    else:
        task = target
        if kind == "answered" and (not task.rows or task.held_by_owner):
            await ensure_duty_todo(task.event, task_key=task.key)  # 所有者回了：改派回值班台
            task = await _reload(task.key, task.event)
        elif not task.native and _changed(store.stored_event(task.rows[0]) or {}, task.event):
            # 同一件事换了事件（换轮、换状态）：待办说明跟上现在这个，还在谁手上照旧。
            await ensure_duty_todo(task.event, role=store.holder_role(task.rows), task_key=task.key)
            task = await _reload(task.key, task.event)
    if extra == "rerun" and await _auto_rerun(db, task):
        return None
    event_key = task.event.get("event_key")
    # 规划、开始办留痕、领办回执使用同一批未见入账，避免标记了本次没看到的消息（#3886）。
    if event_key in plan["later"]:
        seen = list(plan["later"][event_key])
    else:
        seen = (await _later_recorded([task.event], seen_by_event={event_key: _later_seen(task)})).get(event_key, [])
    if task.native and not task.event.get("reference_name") and task.key.startswith("inventory-review:"):
        resolve = get_runtime_registry().resolve_capability("inventory.movement", "inventory_review_documents")
        docs = await store._with_ledger("要核的单读不到", lambda erp: resolve(erp, settings.erpnext_company, task.rows[0].get("description") or ""))
        if len(docs) == 1:
            kind, name = next(iter(docs))
            task.event.update(reference_doctype=kind, reference_name=name)
    related = await _related(db, get_runtime_registry(), task.event, plan["events"], plan["tasks"])
    await store.add_comment(task.comment_target(), store.CLAIM, "开始办这件", code_version=version,
                            event=task.event, related=[item["task_id"] for item in related],
                            **({"later_recorded": [item["message_id"] for item in seen]} if seen else {}))
    task = await _reload(task.key, task.event)
    if task.lease() is None:
        raise store.DutyStoreUnavailable("“开始办”记了但读不回")
    return task, seen, related


_OWNER_WORDS_PREFIX = "owner-words:"
_SOURCE_EVIDENCE_PREFIX = "source-evidence:"


def _normalize_owner_words_id(answer_id: str) -> str:
    """只接受裸评论号或 ``owner-words:<评论号>``，拒绝 ``source-evidence:`` 等其他前缀。"""
    cleaned = str(answer_id or "").strip()
    if not cleaned:
        raise PermissionError("需要当前领件及本人答复")
    if cleaned.startswith(_OWNER_WORDS_PREFIX):
        cleaned = cleaned[len(_OWNER_WORDS_PREFIX):].strip()
    if not cleaned or ":" in cleaned:
        raise PermissionError("需要当前领件及本人答复")
    return cleaned


def _parse_source_evidence_ids(answer_id: str) -> list[int]:
    """解析并校验 ``source-evidence:<id>[,<id>...]`` 中的正整数来源消息号（禁空、禁非数字、禁重复）。"""
    cleaned = str(answer_id or "").strip()
    if not cleaned.startswith(_SOURCE_EVIDENCE_PREFIX):
        raise PermissionError("需要有效的来源证据消息号")
    raw_tail = cleaned[len(_SOURCE_EVIDENCE_PREFIX):].strip()
    if not raw_tail:
        raise PermissionError("需要有效的来源证据消息号")
    parts = [part.strip() for part in raw_tail.split(",")]
    if not parts or any(not part.isdigit() or int(part) <= 0 for part in parts):
        raise PermissionError("需要有效的来源证据消息号")
    ids = sorted({int(part) for part in parts})
    if len(ids) != len(parts):
        raise PermissionError("来源证据消息号不能重复")
    return ids


def _event_wechat_source_ids(event: Mapping[str, Any]) -> set[int]:
    """提取当前领办事件（含整批 batch 与多待审 members）关联的群消息编号集合。"""
    ids: set[int] = set()
    members = [m for m in (event.get("members") or ()) if isinstance(m, Mapping)]
    event_kinds = {str(event.get("event_kind") or ""), *(str(m.get("event_kind") or "") for m in members)}
    event_keys = {str(event.get("event_key") or ""), *(str(m.get("event_key") or "") for m in members)}
    is_wechat = any(k.startswith("wechat") for k in event_kinds) or any(k.startswith("wechat") for k in event_keys)
    if is_wechat:
        candidates: list[Any] = [event.get("source_id"), *(event.get("batch") or ())]
        for member in members:
            candidates.append(member.get("source_id"))
        for raw in candidates:
            text = str(raw or "").strip()
            if text.isdigit() and int(text) > 0:
                ids.add(int(text))
    ids.update(int(match) for match in re.findall(r"\b(?:wechat|msg):(\d+)\b", str(event.get("incident_key") or "")) if int(match) > 0)
    return ids


def _owner_reply_actionable(task: Task, reply: dict[str, Any]) -> bool:
    """该条本人答复尚未被业务结果办结，允许当前租约续办。

    1. 正常情形：``task.instructed`` 为真（答复之后尚未交过任何结果）。
    2. 交开发修复后续办：答复后若仅因程序故障交过 ``outcome=dev``（从未被
       ``done``/``not_needed``/``shelved``/``watch`` 办结），且开发已通过
       ``mark_fixed`` 写入修复标记后重领，仍属同一条尚未落地的本人原话。
    """
    if task.instructed:
        return True
    last_result = task.last_result
    if last_result is None or last_result["meta"].get("outcome") != "dev":
        return False
    non_dev_results = [
        item for item in task._of(store.RESULT)
        if item["meta"].get("outcome") != "dev"
    ]
    if non_dev_results and not _after([reply], non_dev_results[-1]["at"]):
        return False
    return any(
        item["tag"] == store.NOTE and item["meta"].get("fixed")
        for item in _after(task.timeline, last_result["at"])
    )


async def claimed_owner_reply(
    db: AsyncSession,
    task_id: str,
    claim_token: str,
    answer_id: str,
    *,
    answer_text: str = "",
    allow_source_evidence: bool = False,
    for_correction: bool = False,
):
    """核验当前值班租约内的答复依据：

    - 默认仅接受尚未办结的最新本人答复，返回规范化的 ``owner-words:<编号>``；
    - 当 ``allow_source_evidence=True``（待审续办、原图工作台只读预览）时，同时允许值班台重读核实的
      ``source-evidence:<id>[,<id>...]``，核租约有效、消息真有；和本件有没有关系由值班台判断、写进核对说明（所有者 12-27，#5149）。
    """
    if not task_id or not claim_token or not answer_id:
        raise PermissionError("需要当前领件及本人答复")
    cleaned_answer_id = str(answer_id or "").strip()

    def selected_event(task, selected):
        claim = task.lease()["id"]
        if pair := task.invoice_answers.get(selected):
            ask, answer, excluded = pair
            if selected in excluded:
                raise PermissionError("这张票已明确免记，请只办余票")
            claim = [claim, ask["id"], answer["id"]]
        return {**task.event, "reference_name": selected, "tax_invoice": [task.key, task.rows[0]["name"], claim, selected]}

    prefix = f"{_SOURCE_EVIDENCE_PREFIX}tax-invoice"
    if for_correction and (cleaned_answer_id == prefix or cleaned_answer_id.startswith(prefix + ":")):
        task = await _claimed(db, task_id, claim_token, whole=True)
        event, finding = task.event, str(answer_text or "").strip()
        monthly = task.key.startswith(_MONTH)
        selected = cleaned_answer_id[len(prefix) + 1:].strip() if monthly else event.get("reference_name")
        if not selected or not monthly and cleaned_answer_id != prefix or len(finding) > 4000 or (
                event.get("reference_doctype") or event.get("reference_type")) != "VAT Invoice":
            raise PermissionError("月清单请用 source-evidence:tax-invoice:所选增值税发票单号，逐张核对后补记")
        return selected_event(task, selected), finding, cleaned_answer_id
    if allow_source_evidence and cleaned_answer_id.startswith(_SOURCE_EVIDENCE_PREFIX) and not (for_correction and str(task_id).strip().startswith(_MONTH)):
        evidence_ids = _parse_source_evidence_ids(cleaned_answer_id)
        canonical_id = f"{_SOURCE_EVIDENCE_PREFIX}{','.join(str(mid) for mid in evidence_ids)}"
        finding = str(answer_text or "").strip()
        if len(finding) > 4000:
            raise PermissionError("来源核对说明不能超过 4000 字")
        task = await _claimed(db, task_id, claim_token, whole=True)
        event = task.event
        if not event.get("event_key"):
            raise PermissionError("当前任务缺少有效事项")
        if set(evidence_ids) - set(await message_store.get_messages(evidence_ids)):
            raise PermissionError("来源证据消息不存在")
        return event, finding, canonical_id

    if for_correction and str(task_id).strip().startswith(_MONTH):
        cleaned_answer_id, _, selected = cleaned_answer_id.rpartition(":")
    raw_id = _normalize_owner_words_id(cleaned_answer_id)
    canonical_id = f"{_OWNER_WORDS_PREFIX}{raw_id}"
    task = await _claimed(db, task_id, claim_token, whole=True)
    if for_correction and task.key.startswith(_MONTH):
        if selected not in task.invoice_answers:
            raise PermissionError("请用 owner-words:答复编号:本次所问税票的单号")
        replies = [task.invoice_answers[selected][1]]
    else:
        replies = task.standing_words
    if not task.event.get("event_key"):
        raise PermissionError("当前任务缺少有效事项")
    if not replies or not replies[-1]["text"].strip():
        raise PermissionError("这件待办下没有所有者答复；要他定的先问，自己重看来源核实的用 source-evidence:<消息号>")
    if str(replies[-1]["id"]) != raw_id:
        raise PermissionError(f"answer_id 不是当前事项适用的所有者答复（最新一条是 owner-words:{replies[-1]['id']}）")
    if not _owner_reply_actionable(task, replies[-1]):
        raise PermissionError("这条所有者答复已经办结过，不能再凭它改账；还要改先问他")
    if for_correction and task.key.startswith(_MONTH):
        return selected_event(task, selected), replies[-1]["text"], canonical_id
    return task.event, replies[-1]["text"], canonical_id


async def _claimed(db: AsyncSession, task_id: str, claim_token: str, *, whole: bool = False) -> Task:
    """还在手上的这一件。已经自己办掉的那几张不再算进来，问老板、交结果、叫重读都照剩下的记，不然刚问完又当成“情况变了”
    领回来重问；``whole`` 给核依据用：领到手的每一张都算，办掉的也要能回读。"""
    key = str(task_id or "")
    rows = await store.read_todos([key]) or await store.read_todos([key], statuses=("Closed",))
    if not rows:
        raise ValueError("这件任务不在你手上了（待办已关），请重新领")
    saved = _event_for(rows[0])
    current = _by_task(await _current_events(db, get_runtime_registry()), rows).get(key)
    task = await _reload(key, current or saved)
    lease = task.lease()
    if lease is None or lease["meta"].get("id") != str(claim_token or ""):
        raise ValueError("这件任务不在你手上了（租约过期或已交结果），请重新领")
    bound = lease["meta"].get("event")
    expected = current if current is not None else (saved if not task.native else bound)
    # 一件里有几张待审，还开着的有一张是领到手的那几张里的，就还是这件。为什么：以前只比打头那张，打头的一办完，
    # 剩下那张续不了、放不下，也问不了老板，要干等半小时租约过（旧单回放两件都卡在这，#5043）。
    if not bound or not expected or not _member_keys(bound) & _member_keys(expected):
        raise ValueError("当前事件和领取时不同，请重新领")
    if bound.get("event_kind") == "mail_review":
        if current is None and await _source_state(db, get_runtime_registry(), bound) == "active":
            raise ValueError("邮件审核已换轮或当前轮无法核实，请重新领取")
    task.now = (current or saved).get("fingerprint")
    task.event = bound
    if not whole and current and bound.get("members") and (closed := _member_keys(bound) - _member_keys(current)):
        task.event = _joined({**bound, "owner_todo_keys": current.get("owner_todo_keys") or []},
                             [item for item in bound["members"] if str(item["event_key"]) not in closed])
    return task


def _clean(value: Any, *, name: str, limit: int) -> str:
    if isinstance(value, (dict, list)):  # 以前照样转成字存下，老板看到的答法是带大括号的一串（#5043）
        raise ValueError(f"{name} 每条只写一句话，不要写成带栏名的一组")
    cleaned = str(value or "").strip()
    if not cleaned or len(cleaned) > limit:
        raise ValueError(f"{name} must be 1-{limit} characters")
    return cleaned


async def add_note(db: AsyncSession, *, task_id: str, claim_token: str, note: str = "", release: bool = False,
                   rerun: bool = False, readback_verified: bool = False, party: str = "", after: str = "",
                   down: bool = False) -> dict[str, Any]:
    """记一笔；``release`` 放下这件事（下次再领），不交结果；``party`` 登记这张对账表是哪一家（``name_office_party``）。
    放下时 ``after`` 写在等哪一件（那件的 task_id），那件办完才再领；``down`` 是大模型断线、循环替它放下的，不占次数。"""
    async with _locked():
        task = await _claimed(db, task_id, claim_token)
        if after:
            other = (await store.read_timelines(await store.read_todos([after]))).get(after)
            if after == task.key or other is None:
                raise ValueError("after 要填 related 里另一件已经领过、还没办完的 task_id；那件办完了就不用等，接着办")
            if any(item["meta"].get("after") == task.key for item in other[-1:]):
                raise ValueError("那件正等着这一件：先把这件办了，办不了就问老板")
        # 再放就停手、要去问老板的那一次，不收“放下”，当场定去处。为什么：等外面补原件的放三次，进度原文就被当成问话推给老板，
        # 满是票号，没有一句他答得了的（12-31 取票结果，#5313）。循环替它放下的不带进度，照收。
        if release and note and not (rerun or down or after or task.awaiting_owner) and task.stall_goes_to_owner and await store.stalled_claim(
                [*task.timeline, {"tag": store.RELEASE, "at": utc_now().isoformat(), "meta": {"fingerprint": task.now}}],
                task.rows, {**task.event, "fingerprint": task.now}):
            raise ValueError("这件放下过两次了，这次不能再放下，当场选一个：等外面补来、不用谁办的，用 finish，异常写 watch 并带 wait，"
                             "带 standing_hold 的写 shelved；程序的毛病写 dev；要老板定的，用 ask 写一句他答得了的话")
        if party:
            await store.name_party(db, task.rows[0], party, note)
        if note or not release:
            await store.add_comment(task.comment_target(), store.RERUN if rerun else store.NOTE, _clean(note, name="note", limit=2000),
                                    claim=str(claim_token), readback_verified=readback_verified)  # 带上领取凭据：记一笔就续一次租
        if release:
            await store.add_comment(task.comment_target(), store.RELEASE, "先放下，下次再领", fingerprint=task.now,
                                    **({"down": True} if down else {}), **({"after": after} if after else {}))
    return {"status": "released" if release else "noted", "task_id": task.key}


async def ask_owner(db: AsyncSession, *, task_id: str, claim_token: str, question: str,
                    suggestions: list[str] | None = None, readback=None) -> dict[str, Any]:
    """用一句大白话问所有者（可附 2–3 个文字建议），记在待办下，值班台自己的待办改派给所有者；任务进入“等回答”。"""
    async with _locked():
        task = await _claimed(db, task_id, claim_token)
        kind = get_runtime_registry().duty_desk_event_kinds().get(task.event.get("event_kind"), {})
        if kind.get("technical"):
            raise ValueError("技术故障请交开发处理")
        question = _clean(question, name="question", limit=500)
        options = [_clean(item, name="suggestion", limit=100) for item in (suggestions or [])][:3]
        # 每句提问都给所有者留一条“先挂着”的出路；值班台自己写的“先挂着……”一类不留，免得同一个意思出现两条。
        options = [*(item for item in options if not item.startswith((SHELVE_SUGGESTION, "先放着"))), SHELVE_SUGGESTION]
        options = task.event.get("case_suggestions") or options
        # 上一问所有者还没答（发新版后领回来重判、要问的变了）：换成这一问，回话仍从上一问之后算。
        floor = {"floor_at": task.reply_floor} if task.awaiting_owner else {}
        if task.key.startswith(_MONTH):
            ids = (readback or {}).get("invoices")
            if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i.strip() for i in ids):
                raise ValueError("请在 readback.invoices 列出这一问涉及的增值税发票单号")
            rows = await store._list("VAT Invoice", fields=["name", "direction", "invoice_no", "payer_entity", "creation"],
                                     filters=[["name", "in", ids], ["docstatus", "=", 1]], order_by="name")
            asked = {r["name"]: f"{r['direction']}票{r['invoice_no']}" for r in rows if task.key == f"{_MONTH}{r['payer_entity']}-{str(r['creation'])[:7]}"}
            if set(asked) != set(ids):
                raise ValueError("只能问本主体这个取回月的有效税票")
            floor = {"invoices": asked}
            question += "\n本次所问：" + "、".join(asked.values())
            options = [*options[:1], *invoice_exemptions(asked), SHELVE_SUGGESTION]
        lines = question + "".join(f"\n{index}. {item}" for index, item in enumerate(options, 1))
        if task.rows[0]["status"] != "Open":
            task.key = await store.reopen_voided(task.rows[0])
        await store.add_comment(task.comment_target(), store.ASK, lines, question=question, suggestions=options,
                                code_version=semantic_runtime_code_version(), **floor)
        if not task.native:
            await ensure_duty_todo(task.event, role=store.owner_role(), task_key=task.key)
    return {"status": "waiting_owner", "task_id": task.key, "delivery": {"status": "page_only"}}


def _formal_report(readback: Any) -> bool:
    """例行体检带回来的必须是读到的数：非空的映射，带状态时必须是 ok（读不到 unavailable、为空 empty、出错都不算）。"""
    return isinstance(readback, Mapping) and bool(readback) and readback.get("status", "ok") == "ok"


async def _same_matter(task: Task, other: str) -> str:
    """和 ``other`` 是同一件事、并到那边跟：认任务编号，也认待办单号，交回待办单号。
    为什么两样都认：值班台手里拿的是任务编号，以前只认单号，填对了也并不过去，成了异常（#5244）。
    只并到核过、已转关注或先放着的：没核过的、写了结论还没关掉的也认，两件会互相并；正在问老板的也认，他一答那件关了，这件就没人跟。"""
    rows = await store.read_todos([other]) or await store.read_todos([str(row["bizhub_todo_key"]) for row in await _todos_by_name({other})])
    found = await _reload(str(rows[0]["bizhub_todo_key"]), _event_for(rows[0])) if rows else None
    if found and found.key != task.key and (found.awaiting_owner or found.instructed):
        raise ValueError(f"那件还在等老板，或他刚答了还没办：先用 note(release=true, after='{found.key}') 放下这件，等那件出了结果再看")
    if not found or found.key == task.key or not found.watched or ((found.last_result or {}).get("meta") or {}).get("outcome") not in ("watch", "shelved"):
        raise ValueError("same_as 填另一件的 task_id，那件得还开着、值班台核过并已转关注或先放着；没核过的、交了开发的不能并，各核各的")
    return found.comment_target()


def _today() -> str:
    return utc_now().replace(tzinfo=timezone.utc).astimezone(ZoneInfo(settings.business_timezone)).date().isoformat()


def _checked_wait(task: Task, wait: Any) -> tuple[str, str]:
    """转关注要写的三样：等什么、最晚哪天、有没有等来了也补不平的差。交回等什么和日子。

    为什么：以前写一句“保留原账”就能转关注，150 公斤没入库的货从此没人管（所有者 12-31）。"""
    otherwise = "说不清等什么的不是关注：凭据够就当场办掉，只有人知道的用 ask 问一句，程序办不了的写 dev"
    if not isinstance(wait, Mapping) or not {"for", "until", "gap"} <= set(wait):
        raise ValueError('转关注要带 wait：{"for": 等什么, "until": 最晚哪天（年-月-日）, "gap": 等来了也补不平的差，没有写空}。' + otherwise)
    if str(wait["gap"] or "").strip():
        raise ValueError("查出真差异的不能放进关注：凭据够就当场办掉，只有人知道的用 ask 问一句，程序办不了的写 dev")
    if task.expired:
        raise ValueError(f"上回说等到 {task.until}，没等来，不能再接着等：凭据够就当场办掉，不然用 ask 问一句，程序办不了的写 dev")
    waits, latest = _clean(wait["for"], name="wait.for", limit=100), task.until or watch_until()
    try:
        until = date.fromisoformat(str(wait["until"])).isoformat()
    except ValueError as exc:
        raise ValueError("wait.until 写成 年-月-日") from exc
    # 最后一天早上复核还没到，原期限仍有效；新开等待不能填今天。
    today = _today()
    if not (today < until <= latest or until == task.until == today):
        raise ValueError(f"最晚哪天仍填今天 {today}" if task.until == today else
                         f"最晚哪天要在今天以后、不晚于 {latest}" + ("（上回定的日子，不能往后挪）" if task.until else ""))
    return waits, until


async def finish_task(db: AsyncSession, *, task_id: str, claim_token: str, outcome: str, summary: str,
                      readback: Any = None, related_reply_id: Any = None, dev_level: Any = None,
                      owner_notice: Any = None, same_as: Any = None, wait: Any = None) -> dict[str, Any]:
    """交结果：已办结（带正式回读）、交开发（程序本身的问题）、已不需要（来源已正式关闭）、
    先放着（所有者回话说先挂着或不清楚；不带回读、来源不动）、转为关注（确实在等外面补来的，``wait`` 写等什么、
    最晚哪天、有没有真差异；只用于开着的异常，所有者在工作台能转回异常）。

    “已办结”一般要求来源已关（待审已审、待办已结）；例行体检这类来源（登记 ``closes_on_report``）
    整天都“开着”——今天这一回存在就是开着，没有要关的东西——带着读到的正式读数报完就算本日办结，
    读不到的不算。"""
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {sorted(OUTCOMES)}")
    if dev_level not in (None, "") and (outcome != "dev" or dev_level not in DEV_LEVELS):
        raise ValueError(f"dev_level 只用于交开发，取 {list(DEV_LEVELS)} 之一")
    if owner_notice not in (None, "") and outcome != "done":
        raise ValueError("owner_notice 只用于已办结：替所有者改了账，事后告诉他一声")
    if same_as not in (None, "") and outcome != "dev":
        raise ValueError("same_as 只用于交开发：点名 open_dev_handoffs 里同一个程序问题的那件")
    if outcome == "dev" and not await store.dev_handoffs_installed():
        raise ValueError("这家公司没有开发接手，交出去没人管：改用 ask，用大白话告诉老板哪一步记不了、他自己可以怎么办")
    level = (str(dev_level) if dev_level else "generic") if outcome == "dev" else None
    notice = _clean(owner_notice, name="owner_notice", limit=300) if owner_notice else None
    if wait not in (None, "") and outcome != "watch":
        raise ValueError("wait 只用于转关注")
    registry = get_runtime_registry()
    async with _locked():
        task = await _claimed(db, task_id, claim_token)
        summary = _clean(summary, name="summary", limit=2000)
        if outcome == "watch":
            item_key_str = str(task.event.get("item_key") or "")
            if not (task.native and (item_key_str.startswith("anomaly:")
                                     or (task.event.get("owner_resolves_todo") and item_key_str.startswith("review:")))):
                raise ValueError("只有开着的异常或本模块待核事项能由值班台转为关注")
            waits, until = _checked_wait(task, wait)
            summary = f"{summary[:300].rstrip('。')}。\n等：{waits}"
            await _resolve_task(task, "watch", f"值班台：{summary}", date=until)
            summary += f"，最晚 {until}"
            result = {"outcome": outcome, "summary": summary, "source_state": "watch",
                      "code_version": semantic_runtime_code_version()}
            await store.add_comment(task.comment_target(), store.RESULT, f"转为关注：{summary}", **result,
                                    event=task.event)
            return {"status": "finished", "task_id": task.key, **result, "at": utc_now().isoformat()}
        kind = registry.duty_desk_event_kinds().get(task.event.get("event_kind")) or {}
        same = str(same_as or "").strip()
        if same and same not in {item["task_id"] for item in await _open_dev_handoffs(exclude=task.key)}:
            raise ValueError("same_as 要填 open_dev_handoffs 里另一件的 task_id（近几天仍在交开发的件）")
        owner_resolves_todo = task.native and task.event.get("owner_resolves_todo")
        if owner_resolves_todo and isinstance(readback, Mapping) and readback.get("same_as"):
            if outcome != "not_needed":
                raise ValueError("readback 的 same_as 只配 not_needed：并到那边跟，不算这张核过；这张自己核清了就去掉 same_as")
            readback = {**readback, "same_as": await _same_matter(task, str(readback["same_as"]).strip())}
        words = task.standing_words
        confirmation = str(words[-1]["text"]) if owner_resolves_todo and outcome == "done" and words else ""
        if task.key.startswith(_MONTH) and isinstance(readback, Mapping) and readback.get("no_entry"):
            scope = readback.get("invoices")
            if not (owner_resolves_todo and outcome == "done" and isinstance(scope, list) and scope
                    and all(isinstance(i, str) for i in scope) and (pair := task.invoice_answers.get(scope[0]))):
                raise ValueError("不用记只认这一轮问过的原票和老板的答复")
            ask, reply, excluded = pair
            chosen = {i: ask["meta"]["invoices"][i] for i in excluded if task.invoice_answers.get(i) == pair}
            if readback["no_entry"] != reply["text"] or set(scope) != set(chosen):
                raise ValueError("只可办结这一问中明确不用记的票")
            confirmation = (reply["text"], chosen)
            readback = {**readback, "invoices": chosen}
        state = await _source_state(
            db, registry, task.event, owner_confirmation=confirmation,
            readback=readback if outcome == "done" or outcome == "not_needed" and "same_as" in (readback or {}) else None,
        )
        # 查清无需入账或已由其他负责方入账，都用上面核过非空的结论结掉领取的这一轮。
        # 邮件审核不以所有者回话为前提，也不重读邮件或重做账。
        if outcome in ("done", "not_needed") and state == "active" and task.event["event_kind"] == "mail_review":
            round_id = task.event["event_key"].rsplit(":", 1)[-1]
            if round_id.isdecimal():
                review = await review_todo_store.get_mail_review(int(round_id))
                if review and review.mail_message_id == int(task.event["source_id"]):
                    await submit_mail_workbench_review(
                        db, message_id=review.mail_message_id, review_status="skipped", decision_type=review.decision_type,
                        reviewer=ACTOR_REF, notes=summary, expected_round=(review.id, task.event["fingerprint"]),
                    )
                    state = await _source_state(db, registry, task.event)
                    if outcome == "done" and state == "inactive" and not readback:
                        readback = {
                            "message_id": review.mail_message_id, "review_id": review.id,
                            "source_state": state, "summary": "已回读确认本轮邮件待审已结案",
                        }
        if owner_resolves_todo and outcome == "done" and state == "resolved" and not readback:
            readback = {"source_state": "resolved", "summary": "已回读原单确认满足办结条件"}
        if owner_resolves_todo and outcome in ("done", "not_needed") and state != "resolved":
            raise ValueError("原单或归档回读尚未确认满足办结条件（如补单号、readback 归档目标 targets/contract、标记 reference_only 或已有所有者答复），不能结案")
        if (outcome == "done" and task.event["event_kind"] == "mail_review"
                and state not in {"active", "inactive"}):
            raise ValueError("没有读到领取的邮件审核结果，请核对后重新领取")
        handed_over = task.key.startswith("handover:")  # 老板用“分派给”交办的，没有别的来源会来关它，办完就由这里关
        if outcome == "done" and state == "active" and not kind.get("closes_on_report") and not handed_over:
            raise ValueError("领取的原事项还开着，请先通过负责方办结并核对正式记录")
        if outcome == "done" and not readback:
            raise ValueError("已办结必须带负责方的正式回读")
        if outcome == "done" and kind.get("closes_on_report") and not _formal_report(readback):
            raise ValueError("例行体检没读到正式读数（读不到、为空或出错），不能按已办结；读不到请交开发")
        basis = (await _hold_basis(db, registry, task, str(related_reply_id) if related_reply_id else None)
                 if outcome == "shelved" else None)
        if outcome == "shelved" and not basis and owner_resolves_todo and task.event.get("standing_hold"):
            # 这类事项所有者定过“查不到就先挂着”（登记在规则的 duty_standing_hold，如缺快递单号 11-27“不催、不报”），
            # 照那句原话挂着，不再逐件问（所有者 12-09 批：没出处的“查不到就问”改掉）。
            basis = {"kind": "standing_rule", "owner_quote": str(task.event["standing_hold"])}
        if outcome == "not_needed" and state == "active" and not handed_over:
            raise ValueError("来源还开着，不能按“已不需要”结束")
        if outcome == "shelved" and not basis:
            raise ValueError("“先放着”须有本事项的所有者回话，或引用同一件事且证据未变的原搁置答复")
        result = {"outcome": outcome, "summary": summary, "readback": readback, "source_state": state,
                  # 交开发的叫法按登记定（读消息入账的才叫“入账受阻”），写在这里，客户端工作台只读这条评论。
                  **({"handoff_label": dev_handoff_label(task.event.get("event_kind")), "dev_level": level,
                      **({"same_as": same} if same else {})}
                     if outcome == "dev" else {}),
                  # 改完账不用他点“知道了”；没问过他、自己凭凭据改的标出来，处理记录里看得到今天有几笔。
                  **({"owner_notice": notice, **({} if words else {"by_itself": True})} if notice else {}),
                  # 记下是在哪一版程序上判的：交开发的发新版后再试；办完但来源仍隔离的技术失败发新版后重开。
                  "code_version": semantic_runtime_code_version(), **({"hold_basis": basis} if basis else {})}
        label = {"done": "已办结", "not_needed": "已不需要", "shelved": "先放着", "dev": "交开发（程序在修）"}[outcome]
        await store.add_comment(task.comment_target(), store.RESULT, f"{label}：{summary}", **result,
                                event=task.event)
        if outcome == "shelved" and not task.native and _changed(store.stored_event(task.rows[0]) or {}, task.event):
            # 办掉过几张：待办说明也只留还开着的，不然下一轮又当成“依据变了”拿出来。
            await ensure_duty_todo(task.event, role=store.holder_role(task.rows), task_key=task.key)
            task = await _reload(task.key, task.event)
        if outcome == "dev" and task.held_by_owner:
            await ensure_duty_todo(task.event, task_key=task.key)  # 交开发不留在所有者的待办里
        elif task.rows[0]["status"] == "Open" and (not task.native or owner_resolves_todo or handed_over):
            if outcome in ("done", "not_needed"):  # 看过、根本不是公司的事的算取消，不算办结
                await _resolve_task(task, "cancel" if isinstance(readback, Mapping) and readback.get("unrelated") else "close", summary)
            elif outcome == "shelved":
                # 照规矩等资料的，每天核一遍、日子不往后挪；过了才重新起数。
                await _resolve_task(task, "watch", basis["owner_quote"][:500], **(
                    {"date": task.until} if basis["kind"] == "standing_rule" and task.until >= _today() else {}))
    return {"status": "finished", "task_id": task.key, **result, "at": utc_now().isoformat()}


async def rerun_with_hint(db: AsyncSession, *, task_id: str, claim_token: str, hint: str,
                          review_id: int | None = None, source_message_ids: list[int] | None = None) -> dict[str, Any]:
    """按任务来源让员工带提示重读；待审可点名取证，技术隔离恢复已登记的一批。"""
    task = await _claimed(db, task_id, claim_token)
    event = task.event
    # 老板没再说话、程序也没修过，同一件只自己重读一遍：读两遍还不对，再读也一样（以前重读一次就从头数，会没完没了）。
    floor = [item["at"] for item in task.timeline if item["tag"] == store.OWNER or item["meta"].get("fixed")]
    if any(item["meta"].get("claim") or item["meta"].get("hint") for item in _after(task._of(store.RERUN), max(floor, default=None))):
        raise ValueError("这份原件已经重读过一遍了：能定就续办，定不了就问老板")
    if event["event_kind"] in _MAIL_KINDS:
        # 邮件一封一读：重读这封邮件本身，提示记在这封邮件上；点名别的来源不适用。
        if source_message_ids:
            raise ValueError("source_message_ids only applies to wechat reviews")
        result = await requeue_mail_with_hint(db, message_id=int(event["source_id"]), hint=hint, actor=ACTOR_REF,
                                              review_id=review_id)
        await add_note(db, task_id=task.key, claim_token=claim_token, rerun=True, release=True,
                       note=f"已让员工带提示重读邮件 {int(event['source_id'])}：{str(hint).strip()}")
        return {"status": "requeued", "task_id": task.key, "mail_id": int(event["source_id"]), "requeue": result}
    if event["event_kind"] == "wechat_technical_failure":
        if review_id is not None or source_message_ids:
            raise ValueError("技术隔离按这件任务的来源批次恢复，请只给重读提示")
        hint = _clean(hint, name="hint", limit=REVIEW_HINT_LIMIT)
        source_id = int(event["source_id"])
        result = await _requeue_quarantined_source(db, source_id, hint=hint)
        await add_note(db, task_id=task.key, claim_token=claim_token, rerun=True, release=True,
                       note=(f"来源 {source_id} 最近一次已读成功，没再重读，按那次结果收尾" if result.get("restored")
                             else f"已让员工带提示重读来源 {source_id} 的技术隔离批次：{hint}"))
        return {"status": "requeued", "task_id": task.key, "source_id": source_id, "requeue": result}
    target = review_id or (event["object_id"] if event["event_kind"] == "wechat_review" else None)
    if not target:
        raise ValueError("review_id is required for this task")
    result = await requeue_review_with_hint(db=db, review_id=int(target), hint=hint, actor=ACTOR_REF,
                                            source_message_ids=source_message_ids)
    named = f"（一起取证来源 {', '.join(map(str, source_message_ids))}）" if source_message_ids else ""
    await add_note(db, task_id=task.key, claim_token=claim_token, rerun=True, release=True,
                   note=f"已让员工带提示重做待审单 {target}{named}：{str(hint).strip()}")
    return {"status": "requeued", "task_id": task.key, "review_id": int(target), "requeue": result}


# ----------------------------------------------------------------- 给页面和其他模块读

READ_FAILED_ADVICE = ("这条没读成，还没记账。先点“重读”再试一次；还是不行，到“定制”的“连接器”里点“试一下”，看读照片的模型通不通；"
                      "通了还读不成，就看原件到“录入”里自己记，记完回来点“不入账”。")


async def _generic_read_failures() -> list[dict[str, Any]]:
    failed = list((await open_wechat_read_failures()).values())
    await _batch_wechat(failed)
    return failed


async def settle_read_failure(db: AsyncSession, *, message_id: int, reread: bool, actor: str) -> bool:
    """通用版的人在“没读成”那件上点的两种处理，同一批几条消息一起办：重读和值班台走同一个重排入口；不入账就标成不用记。
    回来的是现读核过的结果：重读的已排上队，或者这件不再列着。"""
    failed = await _generic_read_failures()
    batch = next((row["batch"] for row in failed if row["source_id"] == message_id), None)
    if batch is None:
        raise ValueError("这条已经处理过了，请刷新")
    if reread:
        try:
            await _requeue_quarantined_source(db, message_id, actor=actor)
        except ValueError as exc:
            raise ValueError("这条没法自动重读，请看原件，到“录入”里自己记，记完回来点“不入账”") from exc
        return (await message_store.get_message(message_id)).parse_status == "agent_pending"
    for number in batch:
        if any(row["source_id"] == number for row in failed):
            message = await message_store.set_parse_state(number, "skipped")
            await message_store.comment_on_message(message, f"不入账：{actor.removeprefix('management:')} 在待办上点的")
    return not any(row["source_id"] == message_id for row in await _generic_read_failures())


async def open_tasks(db: AsyncSession | None) -> list[dict[str, Any]]:
    """值班台手上还开着的事（现读待办和评论），待办清单据此挂到对应那一行：

    - ``asking``：在等所有者回答（所有者已回话的不算），``text`` 是值班台问的那句话；
    - ``dev``：交开发了、来源还开着，``text`` 是值班台写的结论，``at`` 是交开发的时刻；
    - ``paused``：查了几次定不下来停了手，等所有者说一句，``text`` 是还缺什么。
    - ``technical``：仍开着的技术失败（原待办还没领也显示）。
    - ``working``：持有有效租约或刚收到回话，``text`` 是值班台最近记的进度，
      ``at`` 是这件任务开始的时刻。
    """
    if not await store.dev_handoffs_installed():
        # 没装“交开发转议题”的：读坏了、还没进账的消息值班台不领，由老板自己点，这里补给页面，不然客户不知道有一张没记上。
        # 值班台在问、在办的，页面直接读账本里的待办和评论。同一批几条消息算一件。
        # 程序报的原因多半是英文代码，不放卡上，留在那条消息自己的记录里。
        failed = [{**row, "reason": f"没收下，账上没有记。{row['reason'].rstrip('。')}。看过了点“知道了，不用记”。" if row["untaken"] else READ_FAILED_ADVICE}
                  for row in await _generic_read_failures()]
        tasks, current = {}, {row["incident_key"]: row for row in reversed(failed)}
    else:
        events = await _current_events(db, get_runtime_registry()) if db is not None else None
        tasks, _, _, current = await _board(events)
    rows = []
    for key, task in tasks.items():
        if key in current:
            task.event = {**task.event, **current[key]}
        elif task.event.get("event_kind") in store.MESSAGE_EVENT_KINDS:
            continue  # 来源已关闭，等任务板收尾时也不再对外显示。
        if task.kept_by_person:
            continue
        technical = task.event["event_kind"] in {"wechat_technical_failure", "mail_technical_failure"}
        if (stalled := task.stalled_claim) and not technical:
            rows.append({"task_id": key, "event": task.event, "state": "paused",
                         "text": task.missing or store.CLAIM_PAUSED_TEXT, "suggestions": [], "at": stalled["at"]})
            continue
        if task.native and not task.timeline:
            continue
        if task.watched and not task.instructed and not task.awaiting_owner and (
                (task.last_result or {}).get("meta", {}).get("outcome") != "dev"):
            continue
        result = task.last_result
        if result is not None and not task.awaiting_owner and not task.instructed:
            outcome = result["meta"].get("outcome")
            if outcome == "dev":
                rows.append({"task_id": key, "event": task.event, "state": "dev",
                             "text": str(result["meta"].get("summary") or ""), "suggestions": [], "at": result["at"]})
            continue
        if task.awaiting_owner:
            ask = task.last_ask
            rows.append({"task_id": key, "event": task.event, "state": "asking",
                         "text": str(ask["meta"].get("question") or ask["text"]),
                         "suggestions": list(ask["meta"].get("suggestions") or []), "at": ask["at"]})
            continue
        if not (technical or task.lease() or task.new_replies):
            continue
        notes = task.notes
        started = task.timeline[0]["at"] if task.timeline else str(task.rows[0].get("creation") or "")
        rows.append({"task_id": key, "event": task.event, "state": "technical" if technical else "working",
                     "text": str(notes[-1].get("text") or "") if notes else str(task.event.get("reason") or "读单出错"),
                     "suggestions": [], "at": started})
    represented = {row["task_id"] for row in rows}
    for key, event in current.items():
        if key not in represented and event["event_kind"] in {"wechat_technical_failure", "mail_technical_failure"}:
            rows.append({"task_id": key, "event": event, "state": "technical", "suggestions": [],
                         "text": str(event.get("reason") or "读单出错"), "at": event.get("occurred_at")})
    return rows


async def finished_tasks(db: AsyncSession, *, offset: int = 0, limit: int = 200,
                         completed_date: Any = None) -> dict[str, Any]:
    """值班办完的事（处理记录）：已办结、已不需要、先放着、交开发；``completed_date`` 按结果日期（上海时间）筛。"""
    comments = await store.read_result_comments()
    todos = {str(row["name"]): row for row in await _todos_by_name({item["todo"] for item in comments})}
    zone = ZoneInfo(settings.business_timezone)
    items = []
    for comment in comments:
        at = str(comment["at"])
        if completed_date is not None and (instant := _utc_instant(at)) and instant.astimezone(zone).date() != completed_date:
            continue
        todo = todos.get(comment["todo"]) or {"bizhub_todo_key": "", "description": ""}
        event = comment["meta"].get("event") or _event_for(todo)
        items.append({"task_id": comment["id"], "event": event, "outcome": comment["meta"].get("outcome"),
                      "summary": comment["meta"].get("summary") or "", "at": at,
                      **{key: comment["meta"][key] for key in ("dev_level", "owner_notice", "by_itself", "same_as")
                         if comment["meta"].get(key)},
                      "todo": comment["todo"], "task_key": str(todo.get("bizhub_todo_key") or "")})
    return {"total": len(items), "items": items[offset:offset + limit]}


async def _todos_by_name(names: set[str]) -> list[dict[str, Any]]:
    if not names:
        return []
    return await store._list("ToDo", fields=["name", "bizhub_todo_key", "description"],
                             filters=[["name", "in", sorted(names)]], order_by="creation asc")


async def dev_handoffs(db: AsyncSession, *, since: Any = None) -> dict[str, Any]:
    """交开发的件（只读）：``since`` 之后交的，带级别、值班台写的结论和待办号，供本机开议题、修复工接手。"""

    floor = _utc_instant(str(since)) if since else None
    if since and floor is None:
        raise ValueError("since 要写 ISO 时间")
    payload = await finished_tasks(db, limit=10_000)
    items = []
    for item in payload["items"]:
        if item.get("outcome") != "dev" or not item.get("todo"):
            continue
        instant = _utc_instant(str(item.get("at") or ""))
        if floor is not None and (instant is None or instant <= floor):
            continue
        event = item.get("event") or {}
        level = item.get("dev_level") or "generic"
        items.append({"task_id": item["task_id"], "todo": item["todo"], "task_key": item.get("task_key") or "",
                      "at": item["at"], "dev_level": level,
                      "dev_level_label": DEV_LEVEL_LABELS[level], "summary": item.get("summary") or "",
                      "event_kind": event.get("event_kind"), "event_key": event.get("event_key"),
                      "scope": event.get("scope"), "same_as": item.get("same_as") or ""})
    # 正式站现在跑的版本：本机按它判断议题的修复提交上线没有（见 mark_fixed）。
    return {"status": "ok", "items": items, "code_version": semantic_runtime_code_version()}


async def mark_fixed(db: AsyncSession, *, task_key: str, issue: Any, commit: Any = None) -> dict[str, Any]:
    """本机交开发议题任务报：这件挂的开发议题关了，修复提交已在正式站上线（议题不修了关掉的没有提交）。

    记一条“修好了”的进度；任务板只在这之后再看这件一次（能重读的自动重做，别的交回值班台），
    不再按“发了新版”重跑（所有者 12-08，#3902）。同一议题对同一次交开发只记一次。"""
    _ = db
    key = str(task_key or "").strip()
    try:
        number = int(issue)
    except (TypeError, ValueError):
        raise ValueError("issue 要写议题号") from None
    if not key:
        raise ValueError("task_key 不能为空")
    rows = await store.read_todos([key], statuses=("Open", "Closed"))
    if not rows:
        return {"status": "skipped", "reason": "找不到这件的待办"}
    async with _locked():
        latest = max(rows, key=lambda row: str(row.get("modified") or ""))
        timeline = (await store.read_timelines(rows)).get(key, [])
        results = [item for item in timeline if item["tag"] == store.RESULT]
        if not results or results[-1]["meta"].get("outcome") != "dev":
            return {"status": "skipped", "reason": "最后的结果不是交开发"}
        if any(item["tag"] == store.NOTE and (item["meta"].get("fixed") or {}).get("issue") == number
               for item in _after(timeline, results[-1]["at"])):
            return {"status": "already"}
        done = "修好上线" if commit else "关闭"
        await store.add_comment(str(latest["name"]), store.NOTE, f"开发议题 #{number} 已{done}，再看一次这件",
                                fixed={"issue": number, "commit": str(commit or "")})
    return {"status": "ok", "task_id": key}


async def escalate_handoff(db: AsyncSession, *, task_key: str, question: str,
                           suggestions: list[str] | None = None) -> dict[str, Any]:
    """修复工修不好（第 2 级没过检查或回放）：在那件交开发的待办下问本企业管理员一句、附 2～3 个办法，
    进他的“要你处理”；不转开发者（所有者 12-06）。管理员回话后值班台照常领回去办。"""

    key = str(task_key or "")
    rows = await store.read_todos([key])
    if not rows:
        raise ValueError("找不到这件交开发的待办（已关）")
    async with _locked():
        task = await _reload(key, _event_for(rows[0]))
        if (task.last_result or {}).get("meta", {}).get("outcome") != "dev":
            raise ValueError("这件待办最后的结果不是交开发，不能由修复工转问")
        question = _clean(question, name="question", limit=500)
        options = [_clean(item, name="suggestion", limit=100) for item in (suggestions or [])][:3]
        options = [*(item for item in options if not item.startswith((SHELVE_SUGGESTION, "先放着"))), SHELVE_SUGGESTION]
        lines = question + "".join(f"\n{index}. {item}" for index, item in enumerate(options, 1))
        await store.add_comment(task.comment_target(), store.ASK, lines, question=question, suggestions=options,
                                code_version=semantic_runtime_code_version(), escalated_by="private_fix_worker")
        if not task.native:
            await ensure_duty_todo(task.event, role=store.owner_role(), task_key=task.key)
    return {"status": "waiting_owner", "task_id": task.key, "delivery": {"status": "page_only"}}


# ----------------------------------------------------------------- 工具入口

async def call_duty_board(db: AsyncSession, *, action: str, **arguments: Any) -> dict[str, Any]:
    # 真领了、记了、问了、结了，就是值班台在办：记一次心跳，一件办得久也不会被当成停了（线上健康检查和“要你处理”都按它认）。
    # 只看不领的预览、领的时候出了错，由值班循环自己记（它还知道钥匙、暂停、大模型那头），免得同一轮记两次。
    if action == "beat":
        # 本机每小时的定时任务（交开发转议题、修复工）跑成一轮报一声：健康巡检按它看这几项有没有停
        # （Mac 关机、断网、登录失效都会停），停了报“本机定时任务停了”异常。值班台自己的心跳照旧由 next 记。
        job = str(arguments.get("job") or "")
        if job not in ("dev_handoffs", "private_fix"):
            raise ValueError("beat 的 job 只能是 dev_handoffs 或 private_fix")
        return await record_duty_desk_consumer_heartbeat(db, succeeded=True, job=job)
    if action == "handoffs":
        # 只读：本机每小时把新交开发的件开成议题（不是值班台在看活，不记心跳）。
        return await dev_handoffs(db, since=arguments.get("since"))
    if action == "fixed":
        # 本机交开发议题任务报议题已修好上线（不是值班台在看活，不记心跳）。
        return await mark_fixed(db, task_key=str(arguments.get("task_key") or ""), issue=arguments.get("issue"),
                                commit=arguments.get("commit"))
    if action == "escalate":
        # 修复工修不好时转问本企业管理员（不是值班台在看活，不记心跳）。
        result = await escalate_handoff(db, task_key=str(arguments.get("task_key") or ""),
                                        question=str(arguments.get("question") or ""),
                                        suggestions=arguments.get("suggestions"))
        await db.commit()
        return result
    result = await _call_duty_board(db, action=action, **arguments)
    await db.commit()
    if not (arguments.get("preview") or arguments.get("preview_all") or result.get("source_errors")):
        try:
            await record_duty_desk_consumer_heartbeat(db, succeeded=True)
        except Exception:  # noqa: BLE001  事已经办成了，心跳没记上不能报成没办成，不然会再办一遍
            logger.warning("duty board heartbeat skipped", exc_info=True)
    return result


async def _call_duty_board(db: AsyncSession, *, action: str, **arguments: Any) -> dict[str, Any]:
    if action == "next":
        return await next_task(db, preview=arguments.get("preview") is True,
                               preview_all=arguments.get("preview_all") is True, sweep=arguments.get("sweep") is True)
    handlers = {"note": add_note, "ask": ask_owner, "finish": finish_task, "rerun": rerun_with_hint}
    if action not in handlers:
        raise ValueError(f"action must be one of {['next', *handlers]}")
    allowed = {
        "note": ("note", "release", "party", "after", "down"), "ask": ("question", "suggestions", "readback"),
        "finish": ("outcome", "summary", "readback", "related_reply_id", "dev_level", "owner_notice", "same_as", "wait"), "rerun": ("hint", "review_id", "source_message_ids"),
    }[action]
    return await handlers[action](db, task_id=str(arguments["task_id"]), claim_token=str(arguments.get("claim_token") or ""),
                                  **{name: arguments[name] for name in allowed if name in arguments})
