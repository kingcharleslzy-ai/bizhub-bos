"""值班任务记在 ERPNext 自带的待办（ToDo）和评论（Comment）上：任务就是待办，进度、提问、回话都是这条待办下的评论。

两种待办：
- 值班台自己的（``duty:`` 开头的编号）：来源在我们小库里的事（读单待审、技术失败），同步成待办，派给值班台角色；
  问所有者时改派给所有者角色，所有者回了再改派回来。待办说明里带着这件事的来源（``data-bizhub-duty-event``）。
- 各模块自己的编号待办（异常、库存和销售待审）：值班台只在上面记评论，不改派（模块下次同步会把指派抢回去）。

评论分两种：值班台、页面经统一写入口记的，带一个 ``data-bizhub-duty`` 标记（JSON，人看的正文照常显示）；
所有者在桌面版那条待办下面自己写的，没有标记，按作者是所有者账号认成回话。
只用统一写入口里现成的 ``comment``、``sync_todos``、``resolve_todo`` 三个动作，扩展包不加口子。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from html import escape, unescape
from typing import Any
from uuid import uuid4

from backend.config import settings
from backend.kernel.runtime.public import decode_comment_payload
from backend.timeutils import utc_now

SCOPE = "duty"
KEY_PREFIX = f"{SCOPE}:"
LEASE_SECONDS = 1800

# 评论标记里的 t：开始办、放下、进度、问所有者、所有者、结果、新版重做。
CLAIM, RELEASE, NOTE, ASK, OWNER, RESULT, RERUN = "claim", "release", "note", "ask", "owner", "result", "rerun"
HELD = "held"  # 老板收回来自己办、或交给了某个人（账本 attention_board.hand_over 记的）：不是说给值班台的话
NOTED = "知道了，不用再记"  # 值班台改完账告诉老板一声，他点这个就收掉（网页 erpnext/handover.ts 的 NOTED 要一字不差，按它关待办）
REREAD_FAILED = "重读过一遍，还是停在卡上问的那一句，这一下得您来点：确实要记就点“按原样入账”，缺什么在卡上补。要我再办，就说清哪里读错了。"
CLAIM_PAUSED_TEXT = "值班台连续尝试未推进，已暂停重领，请直接交代或排查"
_LABELS = {CLAIM: "值班台开始办", RELEASE: "值班台先放下", NOTE: "值班台进度", ASK: "值班台问你",
           OWNER: "所有者", RESULT: "值班台结果", RERUN: "值班台让员工在新版上重做"}
_MARK = re.compile(r'data-bizhub-duty="([^"]*)"')
_EVENT = re.compile(r'data-bizhub-duty-event="([^"]*)"')
_BREAK = re.compile(r"<br\s*/?>|</(?:p|div|li)>", re.I)
_TAG = re.compile(r"<[^>]*>")
_TODO_FIELDS = ["name", "bizhub_todo_key", "status", "allocated_to", "description", "modified", "creation",
                "bizhub_attention_since", "bizhub_watch_reason", "_user_tags", "reference_type", "reference_name"]


def duty_role() -> str:
    return str(settings.erpnext_duty_desk_role or "").strip()


def owner_role() -> str:
    return str(settings.erpnext_owner_role or "").strip()


def owner_user() -> str:
    return str(settings.erpnext_reminder_user or "").strip()


MESSAGE_EVENT_KINDS = frozenset({"wechat_review", "mail_review", "wechat_technical_failure", "mail_technical_failure"})


def duty_key(event: dict[str, Any]) -> str:
    """一件事一张值班台待办。群消息、邮件按读单批次成一件（``duty:event:wechat:<这批第一条消息号>``、
    ``duty:event:mail:<邮件号>``）：同一批的每一轮待审、技术失败、重读都是这一件，不按待审号各开一张
    （所有者 12-08 批 #3902：“整个事件都没串起来”）。其他来源仍用登记的事项身份。"""
    identity = str(event.get("incident_key") or "")
    identity = identity[len("incident:"):] if identity.startswith("incident:") else str(event["event_key"])
    if event.get("event_kind") in MESSAGE_EVENT_KINDS:
        identity = "event:" + identity
    key = KEY_PREFIX + identity
    return key if len(key) <= 130 else KEY_PREFIX + "h:" + hashlib.sha256(identity.encode()).hexdigest()


def plain(value: Any) -> str:
    return "\n".join(line for part in _BREAK.split(str(value or ""))
                     if (line := unescape(_TAG.sub("", part)).strip()))


def parse_instant(value: Any) -> datetime | None:
    try:
        instant = value if isinstance(value, datetime) else datetime.fromisoformat(str(value or "").replace(" ", "T"))
    except ValueError:
        return None
    if instant.tzinfo is None:
        # ERPNext 存的是站点时区的本地时刻。
        from zoneinfo import ZoneInfo

        instant = instant.replace(tzinfo=ZoneInfo(settings.business_timezone))
    return instant.astimezone(timezone.utc)


def stored_event(todo: dict[str, Any]) -> dict[str, Any] | None:
    match = _EVENT.search(str(todo.get("description") or ""))
    if not match:
        return None
    try:
        return decode_comment_payload(match.group(1))
    except ValueError:
        return None


def _comment(row: dict[str, Any], service: str, owners: set[str] | None = None) -> dict[str, Any] | None:
    """一条评论 → 值班记录。带标记的只认值班台那个服务账号记的（读单、总监等别的账号写的一律不认，
    防止冒充“所有者的话”拿去当入账授权）；没标记的只认所有者本人在桌面版写的。"""
    content = str(row.get("content") or "")
    match = _MARK.search(content)
    text = plain(content)
    author = str(row.get("comment_email") or "")
    at = parse_instant(row.get("creation"))
    base = {"id": str(row["name"]), "todo": str(row.get("reference_name") or ""),
            "at": at.isoformat() if at else str(row.get("creation") or ""), "author": author}
    if match:
        if not service or author != service:
            return None
        try:
            meta = decode_comment_payload(match.group(1))
            if not isinstance(meta, dict):
                return None
        except ValueError:
            return None
        # 时刻用写评论时后端记下的（和租约比较用同一个钟，不受站点时区设置影响）。
        if (when := _meta_instant(meta.get("at"))) is not None:
            base["at"] = when.isoformat()
        label = _LABELS.get(meta.get("t"), "")
        if label and text.startswith(label + "："):
            text = text[len(label) + 1:]
        if isinstance(meta.get("text"), str):
            text = meta["text"]  # 所有者的原话原样留在标记里（显示的正文会去掉空行和首尾空白）
        return {**base, "tag": meta.get("t"), "meta": meta, "text": text}
    # 所有者在桌面版那条待办下面自己写的话，没有标记（所有者账号和服务账号是同一个时不认，免得模块备注被当成他的话）。
    if author in ({owner_user()} - {""} if owners is None else owners) and author != service and text:
        return {**base, "tag": HELD if "data-bizhub-held" in content else OWNER, "meta": {"t": OWNER, "channel": "erpnext"}, "text": text}
    return None


def _meta_instant(value: Any) -> datetime | None:
    try:
        instant = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant.astimezone(timezone.utc)


_SERVICE_USER: dict[str, str] = {}


async def service_user() -> str:
    """值班台记评论用的那个 ERPNext 账号（原来那把钥匙登录出来是谁），每个进程问一次。"""
    if "user" not in _SERVICE_USER:
        try:
            with _duty_identity():
                erp = _ledger()
            try:
                user = await erp.read_method("frappe.auth.get_logged_user")
            finally:
                await erp.close()
        except _ledger_errors() as exc:
            raise DutyStoreUnavailable(f"ERPNext 认不出值班台账号：{exc}") from exc
        if not isinstance(user, str) or not user:
            raise DutyStoreUnavailable("ERPNext 认不出值班台账号")
        _SERVICE_USER["user"] = user
    return _SERVICE_USER["user"]


async def parse_comments(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    service = await service_user()
    return [comment for row in rows if (comment := _comment(row, service)) is not None]


class DutyStoreUnavailable(RuntimeError):
    """ERPNext 读写不通：值班台这一轮不领、不写，下次再来。"""


def _operations(symbol: str) -> Any:
    """ERPNext 客户端从运维模块登记的组合能力取（运维模块依赖本模块，不能反过来直接引用）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _ledger():
    if settings.generic_runtime:
        token = settings.erpnext_duty_task_api_token.strip()
        user = settings.erpnext_duty_task_user.strip()
        # 任务工种不能借查账钥匙、账务写钥匙或安装身份办事。
        if (not token or not user or user in {"Guest", "Administrator"}
                or not settings.erpnext_base_url or token.split(":")[0] in {
                    other.strip().split(":")[0] for other in (
                        settings.erpnext_api_token, settings.erpnext_director_agent_api_token,
                        settings.erpnext_reader_agent_api_token,
                    )
                }):
            raise PermissionError("需要配置独立任务权限")
        return _operations("ErpClient")(base_url=settings.erpnext_base_url,
                                        site=settings.erpnext_site, token=token)
    return _operations("ErpClient").from_settings()


def _duty_identity():
    """读值班台自己的待办和评论一律用值班台那把钥匙：读单等别的助手顺带来读时也一样，
    否则它看不见值班台的待办，“服务账号是谁”也会认成它自己。写照旧按当前助手的账号。"""
    from backend.kernel.runtime.public import acting_agent

    return acting_agent("duty_desk")


def _ledger_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


async def _list(doctype: str, *, fields: list[str], filters: list, order_by: str) -> list[dict[str, Any]]:
    try:
        with _duty_identity():
            erp = _ledger()
        try:
            return await erp.list(doctype, fields=fields, filters=filters, order_by=order_by, live=True)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise DutyStoreUnavailable(f"ERPNext {doctype} 读不到：{exc}") from exc


async def apply(actions: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        erp = _ledger()
        try:
            return await erp.apply(actions)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise DutyStoreUnavailable(f"ERPNext 待办写不进去：{exc}") from exc


async def read_todos(keys: list[str] | None = None, *, statuses: tuple[str, ...] = ("Open",),
                     include_native: bool = False) -> list[dict[str, Any]]:
    """按编号读各人的副本。不给编号时默认只读值班台自己的待办。"""
    filters: list = [["status", "in", list(statuses)]]
    if keys is not None:
        if not keys:
            return []
        filters.append(["bizhub_todo_key", "in", sorted(set(keys))])
    elif include_native:
        filters.append(["bizhub_todo_key", "is", "set"])
    else:
        filters.append(["bizhub_todo_key", "like", KEY_PREFIX + "%"])
    return await _list("ToDo", fields=_TODO_FIELDS, filters=filters, order_by="creation asc, name asc")


async def _requeue_generic_sources(erp: Any, hint: str, task: dict[str, Any], source_message_ids: list[int] | None) -> list[int]:
    """带提示重读走共用重做入口，按最近一次读它的那一批整批重排：照片和后补的一句话是一批读的，拆开会漏掉补的那句。"""
    from backend.database import async_session
    from backend.modules.platform.agent_runtime.public import (
        binding_for_agent, requeue_business_agent_semantic_cluster, requeue_review_with_hint, source_cluster_store)

    ids = [int(i) for i in (source_message_ids or []) if str(i).strip().isdigit() or isinstance(i, int)]
    clean_ids = sorted({i for i in ids or await _assigned_messages(erp, task) if i > 0})
    if not clean_ids:
        raise ValueError("缺少可重读的收件号（source_message_ids）")
    requeued: list[int] = []
    kind, _sep, review_id = str(task.get("bizhub_todo_key") or "").rpartition(":")
    async with async_session() as db:
        if kind == "wechat-review:pending":
            # 待审单走共用的“带提示重做”：重读有了结果，旧的这张跟着收掉；不然账记上了卡还开着，再点一次就记两遍（#4823）。
            return (await requeue_review_with_hint(
                db=db, review_id=int(review_id), hint=hint, actor="duty-desk", source_message_ids=ids))["requeued_message_ids"]
        for mid in clean_ids:
            if mid in requeued:
                continue
            cluster = await source_cluster_store.latest_cluster_for_source(f"wechat:{mid}", blobs=())
            if cluster is None:
                raise ValueError(f"收件 {mid} 还没读过，等它读完再说")
            requeued += (await requeue_business_agent_semantic_cluster(
                db=db, cluster_row_id=int(cluster.id), adapter=binding_for_agent("generic-reader").adapter,
                actor="duty-desk", reason="duty_rerun_with_hint", hint=hint))["requeued_message_ids"]
    return requeued


async def _review(task: dict[str, Any], *, to_click: bool = False) -> Any:
    """这条待办是还没入账、值班台能自己办掉的消息待审就给出来；只等老板点的不给，问“入账了没有”（``to_click``）时才给。"""
    from backend.modules.platform.agent_runtime.public import load_owner_thresholds, review_todo_store as reviews

    review = await reviews.get_wechat_review(reviews.review_number(reviews.WECHAT, task["bizhub_todo_key"]))
    if review:
        await load_owner_thresholds()
    return review if review and review.review_status == "pending" and (to_click or not reviews.awaits_click(review)) else None


def _choices(review: Any, spoken: Any) -> dict[str, Any] | None:
    """卡上问“是不是同一笔、是哪张的”时，值班台能照抄的几句和各自的答复（写账程序那一问自己带的）；别的疑点回 None，照旧改栏、照记。"""
    risks = json.loads(review.suggested_data_json or "{}").get("risks") or []
    asked = next((value for risk in risks if isinstance(value := risk.get("observed_value"), dict) and value.get("occurrence_identity")), None)
    if asked and asked["occurrence_identity"].get("candidate_ids"):  # 收付款像是同一笔：两条轨共用的问法，答法在这里补
        # 停到这儿的都没有流水号，两句都要老板说过话才给。为什么：手册写了“没号的问老板”，它还是把同一天同金额的第二笔真付款当重复件点掉了，漏记一笔（样板机 12-26）。
        asked = {"owner_answers": {"就是已经记过的那一笔：不入账": {"disposition": "ignore_source"}, "是另外一笔：照记": {"occurrence_decision": "distinct"}}}
    return asked and {**asked.get("answers", {}), **(asked.get("owner_answers", {}) if spoken else {})}


async def _assigned_messages(erp: Any, task: dict[str, Any]) -> list[int]:
    """这件待办关联的原始消息号：待审单认挂着的那条往来，账上的单认挂着它的那几条，都没有再认说明里写的。"""
    from backend.modules.platform.source_ingress.public import message_store

    kind, name = task.get("reference_type"), task.get("reference_name")
    if (review := await _review(task)) and review.wechat_message_id:
        return [review.wechat_message_id]  # 待审自己记着；邮件那条往来没共享给值班台，它的账号看不到
    if kind == "Communication" and name:
        rows = await erp.list("Communication", fields=["bizhub_source_key"], filters=[["name", "=", name]], live=True)
        return [number for row in rows if (number := message_store.message_number(row["bizhub_source_key"]))]
    if kind and name:
        return sorted(set(await _operations("document_message_ids")(erp, kind, name)))
    event = stored_event(task) or {}
    return ([int(event["source_id"])] if str(event.get("source_id") or "").isdigit()
            else sorted({int(number) for number in re.findall(r"\bmsg:(\d+)\b", str(task.get("description") or ""))}))


async def _reread_finished(rerun: dict[str, Any]) -> bool:
    """值班台让重读的那一批读完没有。读完记上账的，待办会跟着收掉；还开着就是这遍也没过，
    得回到老板面前，不然这张卡一直挂在值班台名下没人管（#4823）。"""
    from backend.modules.platform.agent_runtime.public import source_cluster_store

    for number in rerun["meta"].get("source_message_ids") or ():
        cluster = await source_cluster_store.latest_cluster_for_source(f"wechat:{number}", blobs=())
        done = _meta_instant(cluster.completed_at) if cluster else None  # 批次时刻是不带时区的世界时
        if done is None or done <= _meta_instant(rerun["at"]):
            return False
    return True


def _result_requires_close(comment: dict[str, Any] | None) -> bool:
    return bool(comment and comment.get("tag") == RESULT and comment.get("meta", {}).get("outcome") not in {"handoff_dev", "waiting_owner"})


# 不走统一入口的“结案”（12-18 第二期核过）：通用站受派待办里有原生“分派给”建的、没有业务编号，结案按编号办不到。
async def _close_todo_verified(erp: Any, name: str) -> None:
    await erp.update("ToDo", name, {"status": "Closed"})
    closed = await erp.read_method("frappe.client.get_list", doctype="ToDo",
                                   filters=[["name", "=", name], ["status", "=", "Closed"]], fields=["name"], limit_page_length=1)
    if not isinstance(closed, list) or not closed:
        raise DutyStoreUnavailable("待办关闭未读回，暂停处理")


async def _point_to_current(erp: Any, task: dict[str, Any]) -> dict[str, Any]:
    """改账是作废旧单、开新单，待办跟着指到新单，老板点开看到的就是改好的那张。

    旧单一作废，账本会顺手关掉挂在它名下的异常待办；话还没跟老板说，重新打开。换成两段的 ``handover:`` 编号，巡检和作废都不会再来关。"""
    kind, name = task.get("reference_type"), task.get("reference_name")

    async def found(*filters: list) -> list[dict[str, Any]]:
        return await erp.read_method("frappe.client.get_list", doctype=kind, fields=["name"], filters=list(filters), limit_page_length=1) or []

    if not kind or not name or not await found(["name", "=", name], ["docstatus", "=", 2]):
        return task
    current = next(iter(await found(["amended_from", "=", name], ["docstatus", "=", 1])), {"name": name})["name"]
    await erp.update("ToDo", task["name"], {
        "status": "Open", "reference_name": current, "bizhub_todo_key": f"handover:{current}",
        "description": str(task.get("description") or "").replace("<br>关闭原因：单据已作废。", "")})
    rows = await erp.read_method("frappe.client.get_list", doctype="ToDo", fields=["modified", "status"],
                                 filters=[["name", "=", task["name"]]], limit_page_length=1)
    return {**task, **rows[0], "reference_name": current}


async def _accounts(erp: Any, *, signed_in: bool = True) -> tuple[str, list[str]]:
    """值班台自己的账号，和老板的（账本里有所有者角色、还在用的，和待办清单报表认的是同一批人）。"""
    user = settings.erpnext_duty_task_user.strip()
    if not user or signed_in and await erp.read_method_get("frappe.auth.get_logged_user") != user:
        raise PermissionError("需要核对任务账号")
    rows = await erp.read_method("frappe.client.get_list", doctype="User", fields=["name"], limit_page_length=0,
                                 filters=[["enabled", "=", 1], ["Has Role", "role", "=", owner_role()]])
    return user, [str(row["name"]) for row in rows]


async def assigned_comments(erp: Any, task: dict[str, Any], user: str, owners: list[str]) -> list[dict[str, Any]]:
    """受派待办下认得的留言，按先后：值班台自己记的，和老板本人写的。

    作者认评论真正的建立账号（``owner``），不认写评论时自报的署名：署名谁都能填，这句话要拿去当改账的依据。"""
    rows = await erp.read_method("frappe.client.get_list", doctype="Comment",
                                 filters=[["reference_doctype", "=", "ToDo"], ["reference_name", "=", task["name"]],
                                          ["comment_type", "=", "Comment"]],
                                 fields=["name", "owner", "comment_email", "content", "reference_name", "creation"],
                                 order_by="creation desc, name desc", limit_page_length=100)
    if not isinstance(rows, list):
        raise DutyStoreUnavailable("无法核对任务评论")
    timeline = [comment for row in reversed(rows) if (comment := _comment(
        {**row, "comment_email": row.get("owner")}, user, set(owners))) is not None]
    claim = next((item for item in reversed(timeline) if item["tag"] in (CLAIM, ASK, RESULT, RERUN, RELEASE)), None)
    for item in timeline if claim and claim["tag"] == CLAIM else ():
        if item["tag"] == NOTE and timeline.index(item) > timeline.index(claim) and item["meta"].get("version"):
            claim["meta"]["version"] = item["meta"]["version"]  # 本轮自己登记往来方带动的，凭证照旧算数
    if claim and claim["tag"] == CLAIM and str(task["bizhub_todo_key"] or "").startswith(("wechat-review:", "expense-claim:")):
        claim["meta"]["version"] = task["modified"]  # 续办时自己会存它几次；被别人动过没有，由续办那边核
    return timeline


async def name_party(db: Any, row: dict[str, Any], party: str, reason: str) -> None:
    from backend.modules.platform.evidence.public import name_office_party

    erp = _ledger()
    try:
        await name_office_party(db, erp, row, party, reason=reason.strip() or "值班台按原件和账上的单核清")
    finally:
        await erp.close()


async def hand_over(todo: str | None, words: str) -> dict[str, Any]:
    """通用站：老板把一件事连同他说的话交给值班台，和网页“交给值班台”按钮走账本里同一处（attention_board.hand_over）。

    用他本人的登录写。为什么：网页服务手上没有值班台的钥匙（安装器故意不给，#4823），也不该借它的名义；
    总管替他出的确认卡点下去时同样算他本人，不用总管那把只读钥匙。"""
    from backend.kernel.runtime.public import acting_agent

    duty = settings.erpnext_duty_task_user.strip()
    if not todo or not duty:
        raise ValueError("这件事没有待办可以交，请刷新后再试")
    try:
        with acting_agent(None):
            erp = _operations("ErpClient").from_settings()
        try:
            said = await erp.call("bizhub_erp.attention_board.hand_over", todo=todo, to=duty, words=words)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise DutyStoreUnavailable(f"没能交给值班台：{exc}") from exc
    return {"status": "recorded", "feedback_id": said, "ready_for_duty": True, "verified": True}


async def verify_assigned_claim(task_id: str, claim_token: str) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """通用站原生待办领件内，核实当前租约有效并返回事件快照、已解析评论与纯文本说明。"""
    if not settings.generic_runtime or not task_id or not claim_token:
        raise PermissionError("需要当前领件及本人答复")
    erp = _ledger()
    try:
        user, owners = await _accounts(erp)
        rows = await erp.read_method("frappe.client.get_list", doctype="ToDo",
                                     filters=[["allocated_to", "in", [user, *owners]], ["status", "=", "Open"], ["name", "=", task_id]],
                                     fields=["name", "bizhub_todo_key", "allocated_to", "description", "modified", "status", "reference_type", "reference_name"], limit_page_length=1)
        if not isinstance(rows, list) or not rows:
            raise PermissionError("这件任务不在你手上了")
        task = rows[0]
        parsed = await assigned_comments(erp, task, user, owners)
        svc = [c for c in parsed if c["tag"] not in (OWNER, NOTE)]  # 只记一句进度不算收尾，和领件那边同一个认法
        if not svc or svc[-1]["tag"] != CLAIM or svc[-1]["id"] != claim_token or svc[-1]["meta"].get("version") != task["modified"]:
            raise PermissionError("领件凭证无效或原件已变")
        desc = plain(task.get("description"))
        ev = stored_event(task) or {"event_key": f"todo:{task_id}", "subject": desc[:200]}
        if task.get("reference_type") == "Communication":
            # 还没入账的待审挂的是那条往来，不是账上的单：认成来源消息，能改的单从消息上挂着的找。
            ev.update(event_kind="wechat", source_id=next(iter(await _assigned_messages(erp, task)), None))
            if review := await _review(task):
                # 续办认这个编号；只等老板点的没有，就续办不了
                ev.update(event_key=f"wechat-review:{review.id}", answers=_choices(review, any(c["tag"] == OWNER for c in parsed)))
        elif task.get("reference_type") and task.get("reference_name"):
            ev.update(reference_type=task["reference_type"], reference_name=task["reference_name"])
        ev.update(todo_key=task.get("bizhub_todo_key") or "", description=task.get("description") or "")
        return ev, parsed, desc
    finally:
        await erp.close()


async def verify_assigned_owner_reply(task_id: str, claim_token: str, raw_answer_id: str) -> tuple[dict[str, Any], str]:
    """通用站原生待办领件内，核实所有者本人在该待办下的最新未办结答复。"""
    if not raw_answer_id:
        raise PermissionError("需要当前领件及本人答复")
    ev, parsed, _ = await verify_assigned_claim(task_id, claim_token)
    replies = [c for c in parsed if c["tag"] == OWNER]
    if not replies or str(replies[-1]["id"]) != raw_answer_id or not replies[-1]["text"].strip():
        raise PermissionError("需要当前领件及本人最新答复")
    return ev, replies[-1]["text"]


async def assigned_words(comment_id: str) -> dict[str, Any] | None:
    """老板写在待办下的那一句，按编号找，认法和领件同一处：续办凭它记账，真记之前再核一遍是不是他说的、说的是不是这一张。
    用读单存取自己记录的那个连接：老板自己点的时候也要核，网页服务没有值班台的钥匙。"""
    erp = _operations("ErpClient").for_reader_records()
    try:
        user, owners = await _accounts(erp, signed_in=False)
        on = await erp.list("Comment", fields=["reference_name"], filters=[["name", "=", comment_id], ["reference_doctype", "=", "ToDo"]], live=True)
        for task in await erp.list("ToDo", fields=["name", "bizhub_todo_key", "modified"], filters=[["name", "=", on[0]["reference_name"]]], live=True) if on else ():
            return next(({**said, "event_key": str(task["bizhub_todo_key"]).replace(":pending:", ":")} for said in await assigned_comments(erp, task, user, owners)
                         if said["id"] == comment_id and said["tag"] == OWNER), None)
    finally:
        await erp.close()


async def assigned_task(action: str, *, preview: bool = False, task_id: str = "", claim_token: str = "",
                        note: str = "", release: bool = False, question: str = "", suggestions: list[str] | None = None,
                        outcome: str = "", summary: str = "", hint: str = "", source_message_ids: list[int] | None = None,
                        task_key: str = "", owner_notice: str = "", db: Any = None, party: str = "", down: bool = False,
                        **_unused: Any) -> dict[str, Any]:
    """通用值班在本人受派的原生待办下记评论、重跑提示、提问或完结关单，领件和进展以原站回读为准。

    老板答了话就重新可领，领件时把他的话一起带上（不然答完没人接着办）。改过账的带 ``owner_notice`` 结：
    待办先不关，变成“要你处理”里的一句话，老板点“知道了”才收掉（所有者 12-06：动账的事后告诉管理员一声）。"""
    if not settings.generic_runtime or action not in {"next", "note", "ask", "finish", "rerun", "escalate"}:
        raise PermissionError("此任务动作未授权")
    target_id = task_id or task_key
    erp = _ledger()
    try:
        user, owners = await _accounts(erp)
        # 老板交代的先办，再翻他名下停着的待审：和企业站一样值班台先查一遍，不用他一张张交。不改派，只记“开始办”：
        # 值班台停了、办不成，单子一直在老板名下，不会挂着没人点。
        scopes = [[["allocated_to", "in", [user, *owners]], ["name", "=", target_id]]] if target_id else [
            [["allocated_to", "=", user], ["status", "=", "Open"]],
            [["allocated_to", "in", owners or [user]], ["status", "=", "Open"], ["bizhub_todo_key", "like", "wechat-review:pending:%"]]]
        async def assignments():
            start = 0
            while scopes:
                rows = await erp.read_method("frappe.client.get_list", doctype="ToDo", filters=scopes[0],
                                             fields=["name", "bizhub_todo_key", "allocated_to", "description", "modified", "status", "reference_type", "reference_name"],
                                             order_by="creation asc, name asc", limit_start=start, limit_page_length=20)
                if not isinstance(rows, list):
                    raise DutyStoreUnavailable("任务读取失败")
                for row in rows:
                    yield row
                start += len(rows)
                if target_id or len(rows) < 20:
                    scopes.pop(0)
                    start = 0

        async for task in assignments():
            name = task["name"]
            timeline = await assigned_comments(erp, task, user, owners)
            # 只记一句进度不算收尾，看它前面那条。以前算：值班台先写“正在续办”，后面的重读、改账全被挡掉，
            # 这件也不再领给任何人，一直挂在值班台名下（#4823）。只记进度就结束的，由领件那边按没办成计次。
            last = next((item for item in reversed(timeline) if item["tag"] not in (OWNER, NOTE)), None)
            if action in {"ask", "finish"} and last and last["tag"] == CLAIM and last["id"] == claim_token:
                was, task = task["modified"], await _point_to_current(erp, task)
                if task["modified"] != was:
                    last["meta"]["version"] = task["modified"]  # 是本轮自己改账带动的，凭证照旧算数
            settled = task["status"] != "Open"  # 续办记上账，待审跟着收了：还收一句结论，别的不用再办
            if settled and not (action == "finish" and last and last["id"] == claim_token):
                break
            words = [item for item in timeline if item["tag"] == OWNER]
            # 上次领件之后老板又说了话（答了问，或正办着的时候补了一句）：这一件还得再办。
            replied = bool(last and words and timeline.index(words[-1]) > max(
                (index for index, item in enumerate(timeline) if item["tag"] in (CLAIM, HELD)), default=-1))
            if _result_requires_close(last) and not replied and not preview:
                await _close_todo_verified(erp, name)
                if action == "finish" and target_id == name:
                    return {"status": "resolved", "task_id": name, "version": task["modified"],
                            "outcome": last["meta"].get("outcome", "resolved"), "comment": last["id"]}
                continue
            if action == "next" and last and not replied and last["tag"] == RERUN:
                if not await _reread_finished(last):
                    continue
                # 老板说过话、停的是写账程序自己那一问：值班台拿原话再办一次，只让一次。为什么：他答了“是另外一笔”，重读后又叫他点一遍（样板机 12-26）。
                again = words and sum(item["tag"] == RERUN for item in timeline[timeline.index(words[-1]):]) == 1 and await _review(task)
                if not (again and _choices(again, words)):
                    await erp.call("frappe.desk.form.utils.add_comment", reference_doctype="ToDo", reference_name=name,
                                   content=body(ASK, REREAD_FAILED, version=task["modified"])[0], comment_email=user, comment_by=user)
                    continue
            elif last and not replied and last["tag"] in (ASK, RESULT, RERUN) and last["meta"].get("version") == task["modified"]:
                if action == "next":
                    continue
                raise PermissionError("本次任务已留处理记录，请重新领件")
            review = await _review(task, to_click=action == "finish") if action in {"next", "finish"} else None
            since = timeline[timeline.index(words[-1]) if words else 0:]
            tries, cut = sum(item["tag"] == CLAIM for item in since), sum(bool(item["meta"].get("down")) for item in since)
            if action == "next" and task["allocated_to"] != user and (  # 大模型断了、超时的不占两次；总断在同一张上，领过六次也停
                    not review or tries - cut >= 2 or tries >= 6 or last and last["tag"] == HELD and not replied):
                continue  # 老板名下的只领能办掉的待审；他收回去自己办的、两次没办成的留给他
            info = {"task_id": name, "version": task["modified"]}
            if action == "next" and preview:
                return {"status": "ready", **info}
            extra_meta: dict[str, Any] = {}
            close_todo = False
            requeued_ids: list[int] = []
            if action == "next":
                tag, text = CLAIM, "已领取"
            else:
                if action != "escalate" and (not target_id or not claim_token or not last or last["tag"] != CLAIM
                        or last["id"] != claim_token or last["meta"].get("version") != task["modified"]):
                    raise ValueError("这件刚被改过或收回了，本轮不用再办")
                if action == "note":
                    if party:
                        await name_party(db, task, party, note)
                        task["modified"] = (await erp.get("ToDo", name, live=True))["modified"]
                    tag, text = (RELEASE if release else NOTE), (note.strip() or ("先放下待后续再核" if release else ""))
                    extra_meta.update({"down": True} if down else {})
                elif action in {"ask", "escalate"}:
                    tag, text = ASK, question.strip()
                    if opts := [str(item).strip() for item in (suggestions or []) if str(item).strip()]:
                        text += "".join(f"\n{idx}. {item}" for idx, item in enumerate(opts, 1))
                        extra_meta["suggestions"] = opts
                elif action == "rerun":
                    tag, text = RERUN, hint.strip()
                    if not text or len(text) > 8000:
                        raise ValueError("重读提示须为 1~8000 字")
                    # 重读成另一种单会换一张新卡，只看手上这张认不出来，会没完没了地重读。
                    cards = [] if words or not task["reference_name"] else await erp.list("ToDo", fields=["name"], live=True, filters=[
                        ["reference_name", "=", task["reference_name"]], ["name", "!=", name]])
                    if cards and await erp.list("Comment", fields=["name"], live=True, filters=[
                            ["reference_name", "in", [card["name"] for card in cards]], ["content", "like", f'%data-bizhub-duty-tag="{RERUN}"%']]):
                        raise ValueError("这份原件已经重读过一遍了：能定就续办，定不了就问老板")
                    requeued_ids = await _requeue_generic_sources(erp, text, task, source_message_ids)
                    extra_meta.update(hint=text, source_message_ids=requeued_ids)
                # 报销和待审单一样：开着就是没记也没拒。以前不在这条里，老板答应了，它一张没记就回“按您说的处理了”（#4795）。
                elif review or not settled and str(task["bizhub_todo_key"]).startswith("expense-claim:entry:"):
                    raise ValueError("这张还没入账，不能就这么结：能定的、不用记的都用 agent_continue_answered_review 续办，读错了用 rerun，定不了用 ask")
                elif owner_notice.strip() and not settled:
                    tag, text = ASK, owner_notice.strip()
                    extra_meta.update(notice=True, summary=summary.strip()[:4000], suggestions=[NOTED])
                else:
                    tag, clean_outcome, text = RESULT, (outcome.strip() or "resolved"), summary.strip() or owner_notice.strip()
                    extra_meta["outcome"] = clean_outcome
                    close_todo = clean_outcome not in {"handoff_dev", "waiting_owner"} and not replied and not settled
                if not text or len(text) > 8000:
                    raise ValueError("任务说明或问题须为 1~8000 字")
            content, mark = body(tag, text, version=task["modified"], **extra_meta)
            await erp.call("frappe.desk.form.utils.add_comment", reference_doctype="ToDo",
                           reference_name=name, content=content, comment_email=user, comment_by=user)
            saved = next((item for item in await assigned_comments(erp, task, user, owners) if item["meta"].get("id") == mark), None)
            if not saved:
                raise DutyStoreUnavailable("未能核实任务评论，暂停处理")
            if tag == CLAIM:
                stored = json.loads(review.suggested_data_json or "{}") if review else {}
                return {"status": "claimed", "borrowed": task["allocated_to"] != user, **info, "claim_token": saved["id"],
                        "review": review and {"event_key": f"wechat-review:{review.id}", "review_id": review.id, "record_type": review.suggested_type,
                                              "answers": (choices := _choices(review, words)) and list(choices), "risks": stored.get("risks"), "payload": (stored.get("editable_owner_command") or {}).get("payload")},
                        "description": plain(task.get("description"))[:4000],
                        "document": f'{task["reference_type"]}:{task["reference_name"]}' if task.get("reference_name") else "",
                        "source_message_ids": await _assigned_messages(erp, task),
                        "asked": last["text"] if last and last["tag"] == ASK else "",
                        "owner_words": [{"at": item["at"], "text": item["text"][:4000]} for item in words[-5:]],
                        "answer_id": f"owner-words:{words[-1]['id']}" if words else ""}  # 凭老板的话改账时原样交给更正入口
            if close_todo:
                await _close_todo_verified(erp, name)
                return {"status": "resolved", **info, "outcome": extra_meta["outcome"], "comment": saved["id"]}
            if tag == RERUN:
                return {"status": "requeued", **info, "comment": saved["id"], "source_message_ids": requeued_ids}
            return {"status": "noted" if tag == NOTE else "recorded", **info, "comment": saved["id"], **extra_meta}
        if target_id:
            # 不当成没有权限：老板中途收回、关掉是正常的，报成权限故障会让整个值班台停下来。
            raise ValueError("这件已经收回或关掉了，本轮不用再办")
        return {"status": "empty"}
    except _ledger_errors() as exc:
        if getattr(exc, "status_code", None) in (401, 403):
            raise PermissionError("需要配置任务权限") from exc
        raise DutyStoreUnavailable("任务服务暂时不可用") from exc
    finally:
        await erp.close()


async def stalled_claim(timeline, rows, event):
    """按一件的领取轮次计数。两次只记进度就放下，或三次空领，等新事实再办。"""
    names = {row["name"] for row in rows}
    changed = max(filter(None, (parse_instant(row.get("modified")) for row in rows)), default=None)
    attempts = []
    released = noted = False
    for comment in reversed(timeline):
        tag, meta = comment["tag"], comment["meta"]
        if tag in {ASK, RESULT, OWNER, RERUN} or meta.get("fixed") or meta.get("reopened") or meta.get("readback_verified"):
            break
        if comment["todo"] not in names:
            continue
        if tag == RELEASE:
            released = True
        elif tag == NOTE:
            noted = True
        elif tag == CLAIM:
            before = meta.get("event") or {}
            at = _meta_instant(comment["at"])
            if ((changed and at and changed > at)
                    or (event.get("fingerprint") and before.get("fingerprint") != event["fingerprint"])
                    or meta.get("later_recorded") or (noted and not released)):
                break
            if attempts and released != attempts[0][0]:
                break
            attempts.append((released, comment))
            if len(attempts) >= (2 if released else 3):
                kind = before.get("reference_doctype") or before.get("reference_type")
                if kind and before.get("reference_name") and at:
                    docs = await _list(kind, fields=["modified"], filters=[["name", "=", before["reference_name"]]],
                                       order_by="name asc")
                    if docs and (modified := parse_instant(docs[0]["modified"])) and modified > at:
                        break
                return attempts[0][1]
            released = noted = False
    return None


async def read_timelines(todos: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """每个待办编号下（所有副本合起来）按时间排好的值班评论。"""
    names = {str(todo["name"]): str(todo["bizhub_todo_key"]) for todo in todos}
    timelines: dict[str, list[dict[str, Any]]] = {key: [] for key in names.values()}
    if not names:
        return timelines
    rows = await _list("Comment", fields=["name", "content", "comment_email", "creation", "reference_name"],
                       filters=[["reference_doctype", "=", "ToDo"], ["comment_type", "=", "Comment"],
                                ["reference_name", "in", sorted(names)]],
                       order_by="creation asc, name asc")
    for comment in await parse_comments(rows):
        timelines[names[comment["todo"]]].append(comment)
    for timeline in timelines.values():
        timeline.sort(key=lambda item: item["at"])
    return timelines


async def read_result_comments(*, limit: int = 2000, since: datetime | None = None) -> list[dict[str, Any]]:
    """值班台交过的结果（处理记录用），最新的在前；``since`` 只读那之后的（ERPNext 按站点时区存）。"""
    filters = [["reference_doctype", "=", "ToDo"], ["comment_type", "=", "Comment"],
               ["content", "like", f'%data-bizhub-duty-tag="{RESULT}"%']]
    if since is not None:
        from zoneinfo import ZoneInfo

        local = since.astimezone(ZoneInfo(settings.business_timezone)).replace(tzinfo=None)
        filters.append(["creation", ">=", local.strftime("%Y-%m-%d %H:%M:%S")])
    rows = await _list("Comment", fields=["name", "content", "comment_email", "creation", "reference_name"],
                       filters=filters, order_by="creation desc, name desc")
    return await parse_comments(rows[:limit])


def body(tag: str, text: str, /, **meta: Any) -> tuple[str, str]:
    """评论正文：人看的一句，外加机器认的标记。返回（正文，这条评论自己的标记号）。"""
    mark = uuid4().hex
    payload = escape(json.dumps({"t": tag, "id": mark, "at": utc_now().isoformat(), **meta},
                                ensure_ascii=False), quote=True)
    lines = "<br>".join(escape(line) for line in f"{_LABELS[tag]}：{text}".splitlines())
    return f'<p data-bizhub-duty-tag="{tag}" data-bizhub-duty="{payload}">{lines}</p>', mark


async def owner_comments(event_key: str) -> list[dict[str, Any]]:
    """记在值班待办下、指明是这件事（事项键）的“所有者”评论，按先后。"""
    rows = await _list("Comment", fields=["name", "content", "comment_email", "creation", "reference_name"],
                       filters=[["reference_doctype", "=", "ToDo"],
                                ["content", "like", f'%data-bizhub-duty-tag="{OWNER}"%']], order_by="creation asc")
    return [item for item in await parse_comments(rows)
            if item["tag"] == OWNER and item["meta"].get("event_key") == event_key]


async def find_comment(todo_name: str, mark: str) -> dict[str, Any] | None:
    rows = await _list("Comment", fields=["name", "content", "comment_email", "creation", "reference_name"],
                       filters=[["reference_doctype", "=", "ToDo"], ["reference_name", "=", todo_name],
                                ["content", "like", f"%{mark}%"]], order_by="creation desc")
    return next((item for item in await parse_comments(rows) if item["meta"].get("id") == mark), None)


def comment_action(todo_name: str, content: str) -> dict[str, Any]:
    return {"op": "comment", "doctype": "ToDo", "name": todo_name, "note": content}


async def add_comment(todo_name: str, tag: str, text: str, /, **meta: Any) -> dict[str, Any]:
    """记一条评论并读回（拿到评论号）；读不回就算没记上。"""
    content, mark = body(tag, text, **meta)
    await apply([comment_action(todo_name, content)])
    comment = await find_comment(todo_name, mark)
    if comment is None:
        raise DutyStoreUnavailable("评论记了但读不回")
    return comment


def event_description(event: dict[str, Any], label: str) -> str:
    payload = escape(json.dumps(event, ensure_ascii=False, default=str), quote=True)
    subject = " ".join(str(part) for part in (event.get("scope"), event.get("subject")) if part)
    # 同一件事的每张待审都写在“来源”里：页面按这一行认出它们已在值班台这件里，不再各自单列。
    sources = "、".join(dict.fromkeys(str(item["event_key"]) for item in event.get("members") or [event]))
    return (f'<p data-bizhub-duty-event="{payload}">{escape(label)}：{escape(subject or str(event["event_key"]))}</p>'
            f"<p>来源：{escape(sources)}（{escape(_local_stamp(event.get('occurred_at')))}）</p>")


def _local_stamp(value: Any) -> str:
    """来源时刻给人看：事件时刻按世界时记（不带时区当世界时），说明里写北京时间到分钟。
    为什么：页面“涉及 · 时间”和值班台都照这一行读，原来写世界时，11:01 的消息显示成 03:01（12-08 真人验收）。"""
    if value in (None, ""):
        return ""
    try:
        instant = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace(" ", "T"))
    except ValueError:
        return str(value)
    instant = instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant
    from zoneinfo import ZoneInfo

    return f"{instant.astimezone(ZoneInfo(settings.business_timezone)):%Y-%m-%d %H:%M}"


def sync_action(keys_items: list[dict[str, Any]], role: str, *, reopen: bool) -> dict[str, Any]:
    """把这几条值班台自己的待办同步给一个角色（同一编号只留这个角色的人那一份；其余副本自动关）。"""
    return {"op": "sync_todos", "scope": SCOPE, "roles": [role] if role else [],
            "keys": [item["key"] for item in keys_items], "items": keys_items, "reopen_closed": reopen}


def holder_role(rows: list[dict[str, Any]]) -> str:
    """这件现在在谁手上：开着的副本派给所有者就是所有者，否则是值班台。"""
    owner = owner_user()
    return owner_role() if owner and any(str(row.get("allocated_to") or "") == owner for row in rows) else duty_role()


def resolve_action(key: str, rows: list[dict[str, Any]], outcome: str, note: str) -> dict[str, Any]:
    return {"op": "resolve_todo", "key": key, "outcome": outcome, "note": note,
            "expected": {str(row["name"]): row["modified"] for row in rows}}
