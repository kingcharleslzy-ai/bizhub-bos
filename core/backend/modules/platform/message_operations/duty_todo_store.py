"""值班任务记在 ERPNext 自带的待办（ToDo）和评论（Comment）上：任务就是待办，进度、提问、回话都是这条待办下的评论。

两种待办：
- 值班台自己的（``duty:`` 开头的编号）：来源在我们小库里的事（读单待审、技术失败），同步成待办，派给值班台角色；
  问所有者时改派给所有者角色，所有者回了再改派回来。待办说明里带着这件事的来源（``data-bizhub-duty-event``）。
- 各模块自己的编号待办（异常、库存和销售待审）：值班台只在上面记评论，不改派（模块下次同步会把指派抢回去）。

评论分两种：值班台、页面经统一写入口记的，带一个 ``data-bizhub-duty`` 标记（JSON，人看的正文照常显示）；
所有者自己写的（桌面版待办下、通用版网页上回话）没有标记，按作者是所有者账号认成回话。
作者认评论真正的建立账号，不认写评论时自报的署名：署名谁都能填，这句话要拿去当改账的依据。企业站和通用版同一套（#5043）。
只用统一写入口里现成的 ``comment``、``sync_todos``、``resolve_todo`` 三个动作，扩展包不加口子。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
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
GAVE_UP = "这件我办了三次没办成，还要我接着办吗？要的话回一句该怎么改；不急就先挂着，也可以收回去自己办。"
STALL_TRIES, STALL_CLAIMS = 3, 6  # 三次没进展就停；断线不算，但总断在同一张上，领过六次也停
_OLD_OUTCOMES = {"resolved": "done", "handoff_dev": "dev"}  # 通用版旧任务板的收尾词
_COMMENT_FIELDS = ["name", "content", "owner", "creation", "reference_name"]
CLAIM_PAUSED_TEXT = "查了几次还定不下来，缺的要你说一句，说了接着办"
_LABELS = {CLAIM: "值班台开始办", RELEASE: "值班台先放下", NOTE: "值班台进度", ASK: "值班台问你",
           OWNER: "所有者", RESULT: "值班台结果", RERUN: "值班台让员工在新版上重做"}
_MARK = re.compile(r'data-bizhub-duty="([^"]*)"')
_EVENT = re.compile(r'data-bizhub-duty-event="([^"]*)"')
_BREAK = re.compile(r"<br\s*/?>|</(?:p|div|li)>", re.I)
_TAG = re.compile(r"<[^>]*>")
_TODO_FIELDS = ["name", "bizhub_todo_key", "status", "allocated_to", "assigned_by", "description", "modified", "modified_by", "creation",
                "bizhub_attention_since", "bizhub_watch_reason", "date", "_user_tags", "reference_type", "reference_name", "owner"]


def duty_roles() -> list[str]:
    """派给值班台时认的角色。企业站和通用版安装器起的名字不同，两个一起认，不加设定（#5043）。"""
    return list(dict.fromkeys(filter(None, (str(settings.erpnext_duty_desk_role or "").strip(), "BizHub 任务服务"))))


def owner_role() -> str:
    return str(settings.erpnext_owner_role or "").strip()


_OWNERS: dict[str, Any] = {"users": set(), "at": 0.0}


async def owner_users() -> set[str]:
    """老板是谁：账本里有所有者角色、在用的账号都算，和“要你处理”报表认的是同一批人；五分钟重查一次。
    为什么：以前企业站只认配置里的一个账号，通用版的老板答了，任务板认不出是他说的（#5043）。"""
    if not _OWNERS["users"] or time.monotonic() - _OWNERS["at"] > 300:
        rows = await _list("User", fields=["name"], order_by="name asc",
                           filters=[["enabled", "=", 1], ["Has Role", "role", "=", owner_role()]])
        desk = await _list("User", fields=["name"], order_by="name asc",
                           filters=[["enabled", "=", 1], ["Has Role", "role", "in", duty_roles()]])
        _OWNERS.update(users={str(row["name"]) for row in rows}, desk={str(row["name"]) for row in desk}, at=time.monotonic())
    return _OWNERS["users"]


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


def _comment(row: dict[str, Any], service: str, owners: set[str]) -> dict[str, Any] | None:
    """一条评论 → 值班记录，是谁说的只看这条评论真正是哪个账号建的。带标记的认值班台记的，老板的话也认他本人建的
    （读单、总监等别的账号写的一律不认，防止冒充“所有者的话”拿去当入账授权）；没标记的只认所有者本人写的。"""
    content = str(row.get("content") or "")
    match = _MARK.search(content)
    text = plain(content)
    author = str(row.get("owner") or "")
    at = parse_instant(row.get("creation"))
    base = {"id": str(row["name"]), "todo": str(row.get("reference_name") or ""),
            "at": at.isoformat() if at else str(row.get("creation") or ""), "author": author}
    if match:
        try:
            meta = decode_comment_payload(match.group(1))
        except ValueError:
            return None
        if not isinstance(meta, dict) or not author or author != service and not (meta.get("t") == OWNER and author in owners):
            return None
        # 时刻用写评论时后端记下的（和租约比较用同一个钟，不受站点时区设置影响）。
        if (when := _meta_instant(meta.get("at"))) is not None:
            base["at"] = when.isoformat()
        label = _LABELS.get(meta.get("t"), "")
        if label and text.startswith(label + "："):
            text = text[len(label) + 1:]
        if isinstance(meta.get("text"), str):
            text = meta["text"]  # 所有者的原话原样留在标记里（显示的正文会去掉空行和首尾空白）
        if meta.get("outcome") in _OLD_OUTCOMES:
            meta["outcome"] = _OLD_OUTCOMES[meta["outcome"]]
        return {**base, "tag": meta.get("t"), "meta": meta, "text": text}
    # 所有者自己写的话没有标记（所有者账号和服务账号是同一个时不认，免得模块备注被当成他的话）。
    if author in owners and author != service and text:
        return {**base, "tag": OWNER, "meta": {"t": OWNER, "channel": "erpnext"}, "text": text}
    return None


def _meta_instant(value: Any) -> datetime | None:
    try:
        instant = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant.astimezone(timezone.utc)


_SERVICE_USER: dict[str, str] = {}


async def service_user() -> str:
    """值班台记评论用的那个 ERPNext 账号：配了就认配置里的（网页服务没有它的钥匙，问不出来），没配问一次钥匙登录出来是谁。"""
    if user := settings.erpnext_duty_task_user.strip():
        return user
    if "user" not in _SERVICE_USER:
        with _duty_identity():
            user = await _with_ledger("认不出值班台账号", lambda erp: erp.read_method("frappe.auth.get_logged_user"))
        if not isinstance(user, str) or not user:
            raise DutyStoreUnavailable("ERPNext 认不出值班台账号")
        _SERVICE_USER["user"] = user
    return _SERVICE_USER["user"]


async def parse_comments(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    service, owners = await service_user(), await owner_users()
    return [comment for row in rows if (comment := _comment(row, service, owners)) is not None]


class DutyStoreUnavailable(RuntimeError):
    """ERPNext 读写不通：值班台这一轮不领、不写，下次再来。``status_code`` 是账本回的，401、403 就是账号少了权限。"""

    status_code: int | None = None


def _operations(symbol: str) -> Any:
    """ERPNext 客户端从运维模块登记的组合能力取（运维模块依赖本模块，不能反过来直接引用）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _ledger(*, write: bool = False):
    """值班台自己的连接。通用版的网页服务没有值班台的钥匙（安装器故意不给，#4823）：读用读单存取自己记录的那个连接，
    写用点的人本人的登录，都不借值班台的名义。"""
    from backend.kernel.runtime.public import acting_agent

    client = _operations("ErpClient")
    if not settings.generic_runtime:
        return client.for_platform_records()  # 网页上点“交给值班台”的话也用后台那把记，换成点的人写，值班记录里就读不回（#5046）
    token, user = settings.erpnext_duty_task_api_token.strip(), settings.erpnext_duty_task_user.strip()
    if not token:
        with acting_agent(None):
            return client.from_settings() if write else client.for_reader_records()
    # 任务工种不能借查账钥匙、账务写钥匙或安装身份办事。
    if not user or user in {"Guest", "Administrator"} or token.split(":")[0] in {
            other.strip().split(":")[0] for other in (
                settings.erpnext_api_token, settings.erpnext_director_agent_api_token, settings.erpnext_reader_agent_api_token)}:
        raise PermissionError("需要配置独立任务权限")
    with acting_agent("duty_desk"):
        return client.from_settings()


def _duty_identity():
    """读值班台自己的待办和评论一律用值班台那把钥匙：读单等别的助手顺带来读时也一样，
    否则它看不见值班台的待办，“服务账号是谁”也会认成它自己。写照旧按当前助手的账号。"""
    from backend.kernel.runtime.public import acting_agent

    return acting_agent("duty_desk")


def _ledger_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


async def _with_ledger(what: str, work: Any, *, write: bool = False) -> Any:
    try:
        erp = _ledger(write=write)
        try:
            return await work(erp)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        failed = DutyStoreUnavailable(f"ERPNext {what}：{exc}")
        failed.status_code = getattr(exc, "status_code", None)
        raise failed from exc


async def _list(doctype: str, *, fields: list[str], filters: list, order_by: str) -> list[dict[str, Any]]:
    with _duty_identity():
        return await _with_ledger(f"{doctype} 读不到", lambda erp: erp.list(
            doctype, fields=fields, filters=filters, order_by=order_by, live=True))


async def apply(actions: list[dict[str, Any]]) -> dict[str, Any]:
    return await _with_ledger("待办写不进去", lambda erp: erp.apply(actions), write=True)


async def read_todos(keys: list[str] | None = None, *, statuses: tuple[str, ...] = ("Open",),
                     include_native: bool = False) -> list[dict[str, Any]]:
    """按编号读各人的副本。不给编号时默认只读值班台自己的待办。"""
    await owner_users()  # 后面 ``holder_role`` 认在谁手上，先备好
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


async def unnumbered() -> list[str]:
    """派给值班台、没有编号的待办：老板用 ERPNext 自带的“分派给”交办的。任务板处处按编号走，见到就由 ``number_handed_over`` 补一个。"""
    rows = await _list("ToDo", fields=["name"], order_by="creation asc", filters=[
        ["allocated_to", "=", await service_user()], ["status", "=", "Open"], ["bizhub_todo_key", "is", "not set"]])
    return [str(row["name"]) for row in rows]


async def number_handed_over() -> None:
    for name in await unnumbered():
        await _with_ledger("待办补不上编号", lambda erp: erp.update("ToDo", name, {"bizhub_todo_key": f"handover:{name}"}), write=True)


async def voided(row: dict[str, Any]) -> bool:
    """这条是账本作废它挂的那张单时顺手关的（native_attention）：看那张单自己作废没有。"""
    return bool(row.get("reference_type") and row.get("reference_name") and await _list(
        row["reference_type"], fields=["name"], filters=[["name", "=", row["reference_name"]], ["docstatus", "=", 2]], order_by="name asc"))


async def reopen_voided(row: dict[str, Any]) -> str:
    """改账作废了旧单，账本顺手关掉了挂在它名下的待办，可还有话要问老板：换成不跟单子走的编号重新打开。回新编号。"""
    key = f"handover:{row['name']}"
    await _with_ledger("待办重开不了", lambda erp: erp.update("ToDo", row["name"], {"status": "Open", "bizhub_todo_key": key}), write=True)
    return key


_HANDOFFS: set[bool] = set()


async def dev_handoffs_installed() -> bool:
    """这家装没装“交开发转议题”：看它报没报过心跳，健康巡检也这么认。没装的，程序故障类的件不领、不许交开发：没人接（#5043）。"""
    if not _HANDOFFS and await _list("Comment", fields=["name"], order_by="creation desc", filters=[
            ["reference_doctype", "=", "ToDo"], ["content", "like", "%consumer_heartbeat%"], ["content", "like", "%dev_handoffs%"]]):
        _HANDOFFS.add(True)
    return bool(_HANDOFFS)


def choices(review: Any, spoken: Any) -> dict[str, Any] | None:
    """卡上问“是不是同一笔、是哪张的”“每行实际多少钱”时，值班台能照抄的几句和各自的答复（写账程序那一问自己带的）；别的疑点回 None，照旧改栏、照记。"""
    risks = json.loads(review.payload_json or "{}").get("risks") or []
    asked = next((value for risk in risks if isinstance(value := risk.get("observed_value"), dict) and (value.get("occurrence_identity") or value.get("asks"))), None)
    if asked and (asked.get("occurrence_identity") or {}).get("candidate_ids"):  # 收付款像是同一笔：两条轨共用的问法，答法在这里补
        # 停到这儿的都没有流水号，两句都要老板说过话才给。为什么：手册写了“没号的问老板”，它还是把同一天同金额的第二笔真付款当重复件点掉了，漏记一笔（样板机 12-26）。
        asked = {"owner_answers": {"就是已经记过的那一笔：不入账": {"disposition": "ignore_source"}, "是另外一笔：照记": {"occurrence_decision": "distinct"}}}
    elif asked and asked.get("asks"):  # 每行多少钱：老板也可能说这张不用记
        asked = {"owner_answers": {**asked.get("owner_answers", {}), "这张不用记：不入账": {"disposition": "ignore_source"}}}
    if not asked or not {"answers", "owner_answers"} & asked.keys():  # 只说哪栏不对、没带现成答法的（发票号位数不对）：照旧改栏，不然它只能去问老板（#5290）
        return None
    return {**asked.get("answers", {}), **(asked.get("owner_answers", {}) if spoken else {})}


async def name_party(db: Any, row: dict[str, Any], party: str, reason: str) -> None:
    from backend.modules.platform.evidence.public import name_office_party

    erp = _ledger(write=True)
    try:
        await name_office_party(db, erp, row, party, reason=reason.strip() or "值班台按原件和账上的单核清")
    finally:
        await erp.close()


async def hand_over(rows: list[dict[str, Any]], item: dict[str, Any] | None, keys: list[str], text: str, /, **meta: Any) -> dict[str, Any]:
    """把一件事连同老板的话交给值班台，读回那句话；读不回就算没交上。``rows`` 是这件开着的待办，没有就照 ``item`` 新开；``keys`` 是跟着一起派回的几条。

    点的人有本人登录的（通用版网页），和“交给值班台”按钮走账本里同一处（attention_board.hand_over），开待办、记话、改派都成或都不成：
    网页服务手上没有值班台的钥匙（安装器故意不给，#4823），也不该借它的名义。那一处只认老板本人；没有本人登录的网页、外面 AI 转来的话是后台的账号记的，
    照旧一步步写，断在半路的由 ``send_back`` 补。"""
    desk, (content, mark) = await service_user(), body(OWNER, text, **meta)
    if await _own_login():
        opening = None if rows else json.dumps({"bizhub_todo_key": item["key"], **{name: item[name] for name in ("description", "status", "priority")}}, ensure_ascii=False)
        await _with_ledger("没能交给值班台", lambda erp: erp.call("bizhub_erp.attention_board.hand_over", todo=rows[0]["name"] if rows else "",
                                                          to=desk, words=text, note=content, opening=opening), write=True)
        rows = rows or await read_todos([item["key"]])
        return await _read_back(str(rows[0]["name"]) if rows else "", OWNER, mark)
    if not rows:
        await apply([sync_action([item], "", reopen=True, service=desk)])
        rows = await read_todos([item["key"]])
    comment = await add_comment(str(rows[0]["name"]), OWNER, text, **meta)
    await send_back(item, keys)
    return comment


async def send_back(item: dict[str, Any] | None, keys: list[str]) -> None:
    """收回过、交给过别人的，他又让值班台办，就是交回来了：连它管着的几张待审一起派回，不然它还当在别人手上，不领。
    有本人登录的那条路在账本里已经一起派了。``item`` 是值班台自己的那件，模块自己的待办没有。"""
    if await _own_login():
        return
    rows = await read_todos(keys)
    await take_back(rows)
    if item and holder_role([row for row in rows if row["bizhub_todo_key"] == item["key"]]):
        await apply([sync_action([item], "", reopen=True, service=await service_user())])


async def _own_login() -> bool:
    async def known(erp: Any) -> bool:
        return bool(erp.replica_identity)

    return await _with_ledger("认不出是谁在点", known, write=True)


async def stalled_claim(timeline: list[dict[str, Any]], rows: list[dict[str, Any]], event: dict[str, Any]) -> dict[str, Any] | None:
    """三次没进展就停，停了回最后一次领取。只数这件自己的留言，重启不丢；别处不再另数（#5043）。

    只有真问了老板、真收了尾、老板说了话、程序修好了、改完核过，或者材料真变了，才从头数。记一句进度、自己叫重读、放下和超时轮着来
    都不算进展：以前这三样各能归零，有一件领了 42 次、放下 38 次。断线的不占次数；放下时说了在等哪一件的也不占。
    材料变没变从最后一次放下算起：自己办的时候动过的，不算新材料。"""
    tries: list[dict[str, Any]] = []
    ended: dict[str, Any] | None = None
    seen = None
    for comment in timeline:
        tag, meta = comment["tag"], comment["meta"]
        if tag in {ASK, RESULT, OWNER} or meta.get("fixed") or meta.get("reopened") or meta.get("readback_verified"):
            tries, ended = [], None
        elif tag == CLAIM:
            now = (meta.get("event") or {}).get("fingerprint")
            if meta.get("later_recorded") or ended and (ended["meta"].get("stalled") or now != seen):
                tries = []
            tries.append(comment)
            ended, seen = comment, now
        elif tag == RELEASE and tries:
            ended, seen = comment, meta.get("fingerprint") or seen
            if meta.get("down"):
                tries[-1] = {**tries[-1], "down": True}
            elif meta.get("after"):
                tries.pop()
    if sum(not item.get("down") for item in tries) < STALL_TRIES and len(tries) < STALL_CLAIMS:
        return None
    if event.get("fingerprint") and seen and event["fingerprint"] != seen:
        return None
    before, since = tries[-1]["meta"].get("event") or {}, _meta_instant(ended["at"])
    changed = [parse_instant(row.get("modified")) for row in rows]
    if (kind := before.get("reference_doctype") or before.get("reference_type")) and before.get("reference_name"):
        changed += [parse_instant(row["modified"]) for row in await _list(
            kind, fields=["modified"], filters=[["name", "=", before["reference_name"]]], order_by="name asc")]
    # 领的时候看到的相关的事，有一件后来办完了，这件就能接着办（同一封信在群里又发一遍，等的就是信那件的结果）。
    if related := sorted({key for item in tries for key in item["meta"].get("related") or ()}):
        ends = await read_timelines(await read_todos(related, statuses=("Open", "Closed")))
        changed += [_meta_instant(item["at"]) for items in ends.values() for item in items if item["tag"] == RESULT]
    return None if any(at and since and at > since for at in changed) else tries[-1]


async def read_timelines(todos: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """每个待办编号下（所有副本合起来）按时间排好的值班评论。"""
    names = {str(todo["name"]): str(todo["bizhub_todo_key"]) for todo in todos}
    timelines: dict[str, list[dict[str, Any]]] = {key: [] for key in names.values()}
    if not names:
        return timelines
    rows = await _list("Comment", fields=_COMMENT_FIELDS,
                       filters=[["reference_doctype", "=", "ToDo"], ["comment_type", "=", "Comment"],
                                ["reference_name", "in", sorted(names)]],
                       order_by="creation asc, name asc")
    for comment in await parse_comments(rows):
        timelines[names[comment["todo"]]].append(comment)
    # 老板用 ERPNext 自带的“分派给”交办，话写在待办说明里，下面没有留言：待办是他本人建的，说明就是他的第一句话；别人建的不算。
    # 为什么：只看留言的话，他写明了改成多少，值班台手里没有他的话，又叫他原样再回一句（样板机 12-27，#5043）。
    service, owners = await service_user(), await owner_users()
    for todo in todos:
        key, author, at = str(todo["bizhub_todo_key"]), str(todo.get("owner") or ""), parse_instant(todo.get("creation"))
        words = plain(todo.get("description")).strip()
        if (key.startswith("handover:") and author in owners and author != service and at and words
                and not any(item["tag"] == OWNER for item in timelines[key])):
            timelines[key].append({"id": str(todo["name"]), "todo": str(todo["name"]), "at": at.isoformat(), "author": author,
                                   "tag": OWNER, "meta": {"t": OWNER, "channel": "erpnext"}, "text": words})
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
    rows = await _list("Comment", fields=_COMMENT_FIELDS,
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
    rows = await _list("Comment", fields=_COMMENT_FIELDS,
                       filters=[["reference_doctype", "=", "ToDo"],
                                ["content", "like", f'%data-bizhub-duty-tag="{OWNER}"%']], order_by="creation asc")
    return [item for item in await parse_comments(rows)
            if item["tag"] == OWNER and item["meta"].get("event_key") == event_key]


async def find_comment(todo_name: str, mark: str) -> dict[str, Any] | None:
    rows = await _list("Comment", fields=_COMMENT_FIELDS,
                       filters=[["reference_doctype", "=", "ToDo"], ["reference_name", "=", todo_name],
                                ["content", "like", f"%{mark}%"]], order_by="creation desc")
    return next((item for item in await parse_comments(rows) if item["meta"].get("id") == mark), None)


def comment_action(todo_name: str, content: str) -> dict[str, Any]:
    return {"op": "comment", "doctype": "ToDo", "name": todo_name, "note": content}


async def add_comment(todo_name: str, tag: str, text: str, /, **meta: Any) -> dict[str, Any]:
    """记一条评论并读回（拿到评论号）；读不回就算没记上。"""
    content, mark = body(tag, text, **meta)
    await apply([comment_action(todo_name, content)])
    return await _read_back(todo_name, tag, mark)


async def _read_back(todo_name: str, tag: str, mark: str) -> dict[str, Any]:
    comment = await find_comment(todo_name, mark)
    if comment is None:
        raise DutyStoreUnavailable("话留在待办下了，但值班台只认老板本人说的" if tag == OWNER else "评论记了但读不回")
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


def sync_action(keys_items: list[dict[str, Any]], role: str, *, reopen: bool, service: str) -> dict[str, Any]:
    """把这几条值班台自己的待办同步给老板（``role`` 是所有者角色）或值班台（同一编号只留一份；其余副本自动关）。"""
    owner = role == owner_role()
    return {"op": "sync_todos", "scope": SCOPE, "roles": [role] if owner else duty_roles(),
            "preferred_recipient": str(settings.erpnext_reminder_user or "").strip() if owner else service,
            "keys": [item["key"] for item in keys_items], "items": keys_items, "reopen_closed": reopen}


def holder_role(rows: list[dict[str, Any]]) -> str:
    """这件现在在谁手上：开着的副本派给所有者就是所有者，否则是值班台（空）。"""
    return owner_role() if any(str(row.get("allocated_to") or "") in _OWNERS["users"] for row in rows) else ""


def kept_by_person(rows: list[dict[str, Any]]) -> bool:
    """老板收回自己办、或交给了某个人：值班台不碰，领在手上的也算交出去了，不再改账、不替他关（以前收回的还会再领，两边一起办；
    在单据页直接改“分派给”的，它照样改了账，还把财务那件关掉了，样板机 12-27，#5043）。

    只看待办派给谁、谁派的，和账本 attention_board.kept_by_person 同一条，改一处要一起改；为什么写在那边。"""
    owners, holder = _OWNERS["users"], "allocated_to"
    return bool(owners) and any(row["status"] == "Open" and row.get(holder) and row[holder] not in _OWNERS["desk"] and (
        row.get("assigned_by") in owners or row[holder] not in owners and row["bizhub_todo_key"].startswith(
            ("handover:", KEY_PREFIX, "wechat-review:", "mail-review:", "expense-claim:", "mail-lost:"))) for row in rows)


async def take_back(rows: list[dict[str, Any]]) -> None:
    desk = await service_user()
    for row in rows:
        if kept_by_person([row]):
            await _with_ledger("待办派不回值班台", lambda erp, name=row["name"]: erp.update("ToDo", name, {"allocated_to": desk}), write=True)


def resolve_action(key: str, rows: list[dict[str, Any]], outcome: str, note: str, **more: Any) -> dict[str, Any]:
    """``more``：转关注要带 ``date``（最晚等到哪天），到期没等来转回异常要带 ``overdue``。"""
    return {"op": "resolve_todo", "key": key, "outcome": outcome, "note": note, **more,
            "expected": {str(row["name"]): row["modified"] for row in rows}}
