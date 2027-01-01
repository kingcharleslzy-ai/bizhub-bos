"""Same-transaction ToDo guards (cancellation closure, tagging) and shared helpers."""

import re
from datetime import date, timedelta
from html import escape

import frappe
from frappe.utils import sanitize_html

from bizhub_erp.attention_keys import fingerprint, todo_key
from bizhub_erp.ledger_apply import BusinessRuleRejected, _sync_todos


class SalesOrderLine:
	"""销售订单行多认一件事：所在的订单还在不在办。“交期过 7 天没发完”的判断要用它（#4825）。

	为什么：账本现在只许提醒的判断看这张单自己，不许查库（见 money_common.AllocationReminder）。
	"""

	@property
	def order_open(self):
		return bool(frappe.db.exists("Sales Order", {
			"name": self.parent, "docstatus": 1, "status": ["not in", ["Closed", "Completed", "On Hold"]]}))


def attention_paused():
    return bool(frappe.flags.in_import)


def settings_for(scope):
    return (frappe.conf.get("bizhub_profile_pack") or {}).get("nativeAttention", {}).get(scope, {})


def is_opening_record(doc):
    sources = tuple(source for source in settings_for("processing").get("openingPickupSources", ()) if source)
    return doc is not None and any(
        str(doc.get(field) or "").startswith(sources) for field in ("bizhub_source_key", "bizhub_source")
    )


def day(value):
    return date.fromisoformat(str(value)[:10]) if value else None


def first_day(config):
    return min(day(rule["from"]) for rule in config["rules"].values())


def event_day(doc):
    return day(doc.get("posting_date") or doc.get("business_date") or doc.get("transaction_date")
               or doc.get("start_date"))


def close_cancelled_document_todos(doc, method=None):
    """Close numbered ToDos in the same transaction as the cancellation."""
    escaped_name = doc.name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    names = frappe.db.get_values("ToDo", {
        "status": "Open", "bizhub_todo_key": ["like", "%:%:" + escaped_name + "%"],
    }, "name", pluck=True, order_by="name", for_update=True)
    for name in names:
        todo = frappe.get_doc("ToDo", name, for_update=True)
        subject = (todo.bizhub_todo_key or "").split(":", 2)[-1]
        if todo.status == "Open" and (subject == doc.name or subject.startswith(doc.name + ":")):
            todo.status = "Closed"
            todo.flags.bizhub_close_reason = "单据已作废"
            todo.save(ignore_permissions=True)


def finding_rows(scope, doc, config, assessed, *, subject=None, dates=None, details=None):
    """Build uniform key and sanitized description rows for ToDo sync."""
    subject = subject or doc.name
    for code, reason in assessed.items():
        rule = config.get("rules", {}).get(code)
        date_of_event = dates.get(code, event_day(doc)) if dates is not None else event_day(doc)
        if not rule or (reason and (not date_of_event or date_of_event < day(rule["from"]))):
            continue
        description = None
        if reason:
            lines = [(rule["label"], reason)]
            if details:
                lines = [*details.items(), ("异常类型", rule["label"]), ("类别", rule["kind"]),
                         ("业务时间", date_of_event), ("原因", reason)]
            description = sanitize_html("<br>".join(f"{escape(label)}：{escape(str(value))}"
                                                    for label, value in lines), linkify=True)
        yield {
            "key": todo_key(scope, code, subject), "doctype": doc.doctype, "document": doc.name,
            "subject": subject, "code": code, "kind": rule["kind"], "event_date": date_of_event,
            "description": description,
        }


def due_window(rule=None):
    """软提醒的回看窗口（含首尾两天）；规则写了 ``unlimitedLookback`` 从它自己的起算日看起，没配天数不限。"""
    from frappe.utils import nowdate

    today = day(nowdate())
    if rule and rule.get("unlimitedLookback") is True:
        return day(rule["from"]), today
    days = (frappe.conf.get("bizhub_profile_pack") or {}).get("attentionDailyLookbackDays")
    return (today - timedelta(days=days - 1), today) if days and days > 0 else None


def due_findings(scope, doc, assessed, *, subject=None, dates=None, due_dates=None, details=None):
    """这张单这一轮该写的判定结果：早于规则起算日的、提醒日不在回看窗口里的不写；每行带提醒日 ``due_date``。"""
    config = settings_for(scope)
    if not assessed or not config.get("roles"):
        return []
    findings = []
    for row in finding_rows(scope, doc, config, assessed, subject=subject, dates=dates, details=details):
        due = row["due_date"] = (due_dates or {}).get(row["code"]) or row["event_date"]
        window = due_window(config["rules"][row["code"]])
        if (not row["description"] or row["kind"] == "拦" or not window
                or (due and window[0] <= due <= window[1])):
            findings.append(row)
    return findings


def sync_action(scope, findings):
    """把判定结果拼成 ``_sync_todos`` 认的一个动作：有说明的开着，没说明的关掉。"""
    config = settings_for(scope)
    raised = [row for row in findings if row["description"]]
    return {"scope": scope, "roles": config["roles"], "keys": [row["key"] for row in findings],
            "items": [{"key": row["key"], "description": row["description"],
                       "reference_doctype": row["doctype"], "reference_name": row["document"]} for row in raised],
            "alert_keys": [row["key"] for row in raised
                           if row["kind"] == "异常" and config["rules"][row["code"]].get("push")],
            "priority": config.get("priority", "Medium"), "reopen_closed": False,
            "reopen_after": {row["key"]: row["due_date"].isoformat() for row in raised}}


def sync(scope, doc, assessed, *, subject=None, dates=None, due_dates=None, details=None):
    """Synchronize numbered ToDos for one document (used by private document checks)."""
    if doc.get("docstatus") == 2 or attention_paused():
        return
    findings = due_findings(scope, doc, assessed, subject=subject, dates=dates, due_dates=due_dates, details=details)
    if findings:
        _sync_todos(sync_action(scope, findings), execute=True)


# 编号待办的分类标签：ERPNext 自带没有“建待办时按规则自动打标签”的组件（分配规则只管派给谁，不打标签），
# 所以在待办自己的保存事件里打。分类名单是企业包里的 ``todoKinds``，由后端各模块的关注登记生成（唯一出处在后端），
# 这里只照读；没写的算“异常”，“转为关注”那栏有字一律算“关注”。分类失败必须中止本次业务写入，否则会留下无人看见的待办。
#
# 标签什么时候改（所有者 2026-12-01 定，工作台“关注 ⇄ 异常”双向秒切）：建待办时打一次；之后只有两种情况再动——
# 所有者在工作台改分类（``ledger_apply._resolve_todo``：转为关注写“关注”、转为异常写“异常”），已关闭／作废的待办被重开
# 回到规则默认（就在 ``tag_todo`` 里认，哪条路重开都一样）。巡检同步、改说明、换收件人都不碰已有的分类标签，
# 所有者手动升成的“异常”不会被刷回“关注”。
TODO_KINDS = ("异常", "关注", "待审")


def todo_kind(key, watch_reason=None):
    if watch_reason:
        return "关注"
    kinds = (frappe.conf.get("bizhub_profile_pack") or {}).get("todoKinds") or {}
    scope, _, rest = str(key or "").partition(":")
    code, _, subject = rest.partition(":")
    if not subject:
        # 和后端读待办同一个认法：只有两段的编号（如 ``growth-watch:<摘要>``、``sales-return-case:<案号>``）按常驻关注认类型。
        code = "resident_attention"
    # 群消息、邮件读出来等人点的单，和办公文件等值班台核的，在哪家都是“待审”；没有企业包的通用站也要认得，不然进“异常”栏。
    return kinds.get(f"{scope}:{code}") or kinds.get(scope) or (
        "待审" if f"{scope}:{code}" in ("wechat-review:pending", "mail-review:pending", "office-sync:voucher-review", "expense-claim:entry", "mail-lost:broken", "tax-fetch:login", "procurement-watch:payment_allocation_remainder")
        else "关注" if f"{scope}:{code}" == "procurement-watch:opening_debt_booked" else "异常")


class _TagLinkTitle:
    """交给自带 ``update_tags`` 的待办：标签关联表的标题栏最长 140 字，待办标题就是它的说明（常常更长，
    自带写法会报“Value too big”打不上），这里只把标题截成 140 字以内的纯文字，别的照原待办。"""

    def __init__(self, doc):
        self.doctype, self.name, self._doc = doc.doctype, doc.name, doc

    def check_permission(self, ptype):
        return self._doc.check_permission(ptype)

    def get_title(self):
        from frappe.utils import strip_html_tags

        return " ".join(strip_html_tags(self._doc.get_title() or "").split())[:140]


def validate_todo_assignment(key, user, *, for_update=True):
    # 和外层同样允许两段编号。角色预查与保存之间账号还可能被停用，落库时再锁定核实。
    if (not isinstance(key, str) or len(key) > 140 or key.strip() != key
            or not re.fullmatch(r"[\w-]+:[^:\s].*", key) or key.endswith(":")):
        frappe.throw("待办须有可追溯的范围和业务编号")
    if (not isinstance(user, str) or not user.strip() or user in ("Administrator", "Guest")
            or not frappe.db.get_value("User", user, "enabled", for_update=for_update)):
        frappe.throw("待办必须分派给已启用的经办人")


def _note_why_closed(doc):
    """编号待办关掉、取消时，在它的时间线写一句为什么、看的是哪张单；值班台已交结果的不重复写。

    为什么：所有者 12-06“关闭异常必须写合理理由进备注”，12-10 至 12-24 关掉的 225 条里 82 条没写，多半是程序自动关的（#4875）。
    哪条路关的都经待办自己的保存，所以只写在这里，说明不动；关没关只看状态，谁都不去认这句话（所有者 12-27，#5098）。"""
    before = doc.get_doc_before_save()
    if doc.status == "Open" or not before or before.status != "Open" or not doc.get("bizhub_todo_key"):
        return
    if frappe.db.exists("Comment", {
            "reference_doctype": "ToDo", "reference_name": doc.name, "content": ["like", '%data-bizhub-duty-tag="result"%'],
            "creation": [">", before.modified]}):
        return
    refs = [(doc.reference_type, doc.reference_name)] if doc.reference_type and doc.reference_name else []
    if doc.reference_type == "Communication":  # 待审挂的是来源消息，单号在消息的关联里
        refs = frappe.get_all("Communication Link", {"parent": doc.reference_name}, ["link_doctype", "link_name"], as_list=True)
    names = "、".join(f"{frappe._(kind)} {name}" for kind, name in refs[:5])
    why = doc.flags.get("bizhub_close_reason") or (
        "这条待审已经处理完" if todo_kind(doc.bizhub_todo_key) == "待审" else f"{frappe.utils.get_fullname()} 关的，没写原因")
    doc.add_comment("Comment", escape(f"关闭原因：{str(why).rstrip('。')}" + (f"（{names}）" if names else "") + "。"))


def note_assigner(doc, method=None):
    """改派给谁，就记是谁派的（待办自带的“分派人”）。

    为什么：老板交给财务、收回自己办，只看派给谁、谁派的（attention_board.kept_by_person）；网页按钮、账本后台、值班台问老板
    都经待办自己的保存，记在这一处，从哪改都一样算。以前网页另往留言里藏记号，在账本后台直接改的没有，值班台照样去办（#5098）。"""
    before = doc.get_doc_before_save()
    if before and before.allocated_to != doc.allocated_to:
        doc.assigned_by, doc.assigned_by_full_name = frappe.session.user, frappe.utils.get_fullname()


def hold_lent_bill(doc, method=None):
    """自己人垫钱买的，报销待办指着店家那张应付：待办开着，应付就勾着账本自带的“暂缓付款”；批了、没批、删了都放开（#5072）。
    为什么暂缓：不勾的话，等老板批的时候会被预付、别的付款先占掉。只在开、关那一下动：之后有人在账本后台自己放开的，照他的。"""
    if doc.reference_type != "Purchase Invoice" or not str(doc.get("bizhub_todo_key")).startswith("expense-claim:entry:"):
        return
    before = doc if method == "on_trash" else doc.get_doc_before_save()
    waiting = doc.status == "Open" and method != "on_trash"
    if waiting and "hrms" in frappe.get_installed_apps():  # 记收货时就停，别等老板批了才说办不了
        frappe.throw("本站装了人事模块，员工垫的钱请到账本的报销单里报。把“谁先垫的钱”清空再入账", BusinessRuleRejected)
    if waiting != bool(before and before.status == "Open"):
        frappe.db.set_value(doc.reference_type, {"name": doc.reference_name, "docstatus": 1}, {
            "on_hold": int(waiting), "hold_comment": frappe.utils.strip_html(doc.description) if waiting else ""})


def follow_lent_bill(doc, method=None):
    """自己人垫钱的那张应付作废，报销待办跟着作废；改单重开的，还是那一条，接到新的那张上（#5072）。"""
    gone = doc.docstatus == 2
    todo = (gone or doc.amended_from) and frappe.db.get_value("ToDo", {
        "bizhub_todo_key": ["like", "expense-claim:entry:%"], "status": "Open" if gone else "Cancelled",
        "reference_type": doc.doctype, "reference_name": doc.name if gone else doc.amended_from})
    if method == "before_validate":
        if todo or doc.is_return:
            doc.on_hold = 0  # 账本不许草稿、退货单带着抄来的暂缓；重开的那张，提交后待办接过来再勾上
    elif todo:
        frappe.get_doc("ToDo", todo).update({"status": "Cancelled" if gone else "Open", "reference_name": doc.name}).save(ignore_permissions=True)


def tag_todo(doc, method=None):
    """新建、重开编号待办时核验归属和分类，关掉时补理由。个人待办和历史结案不受影响。"""
    _note_why_closed(doc)
    if doc.status != "Open" or doc.flags.get("bizhub_tagging"):
        return
    key = doc.get("bizhub_todo_key")
    before = doc.get_doc_before_save()
    reopened = before is not None and before.status in ("Closed", "Cancelled")
    def business(record):
        return record and (record.get("bizhub_todo_key") or record.get("bizhub_source_key"))

    if not business(doc) and not business(before):
        return
    opening = before is None or reopened
    if opening or any(doc.get(field) != before.get(field)
                      for field in ("bizhub_todo_key", "bizhub_source_key", "allocated_to")):
        validate_todo_assignment(key, doc.get("allocated_to"))
    elif not key:
        return
    if reopened and doc.get("bizhub_watch_reason"):
        frappe.db.set_value("ToDo", doc.name, "bizhub_watch_reason", None, update_modified=False)
        doc.bizhub_watch_reason = None
    if not opening and len(todo_kind_tags(frappe.db.get_value("ToDo", doc.name, "_user_tags"))) == 1:
        return
    write_todo_kind(doc, todo_kind(key, doc.get("bizhub_watch_reason")))


def todo_kind_tags(tags):
    """``_user_tags`` 里已有的分类标签（去掉别的标签）；空的是还没打过。"""
    return [tag for tag in str(tags or "").split(",") if tag in TODO_KINDS]


def todo_kind_tag(tags):
    """待办现在的分类：和页面 ``kindOf`` 同一认法，按“异常、关注、待审”取第一个命中的；没打过返回空。"""
    return next((kind for kind in TODO_KINDS if kind in str(tags or "").split(",")), "")


def write_todo_kind(doc, want):
    """把待办的分类标签改成 ``want``（别的标签照留），同步自带的标签关联表。"""
    from frappe.desk.doctype.tag.tag import update_tags

    current = [tag for tag in (frappe.db.get_value("ToDo", doc.name, "_user_tags") or "").split(",") if tag]
    others = [tag for tag in current if tag not in TODO_KINDS]
    tags = ",".join([*others, want])
    if want not in TODO_KINDS:
        frappe.throw("待办分类须为异常、关注或待审")
    doc.flags.bizhub_tagging = True
    try:
        # 照自带 DocTags.add / update 的写法：先建标签本身，再写 _user_tags（不动修改时间），再同步标签关联表。
        if not frappe.db.exists("Tag", want):
            frappe.get_doc({"doctype": "Tag", "name": want}).insert(ignore_permissions=True)
        frappe.db.set_value("ToDo", doc.name, "_user_tags", tags, update_modified=False)
        update_tags(_TagLinkTitle(doc), tags)
        # 分类与待办同成同败。不得只回滚标签后继续提交空分类待办。
        stored = frappe.db.get_value("ToDo", doc.name, "_user_tags", for_update=True)
        links = frappe.db.get_values("Tag Link", {"document_type": "ToDo", "document_name": doc.name,
                                      "tag": ["in", TODO_KINDS]}, "tag", pluck=True, for_update=True)
        if todo_kind_tags(stored) != [want] or links != [want]:
            frappe.throw("待办分类未完整保存，请重试")
    finally:
        doc.flags.bizhub_tagging = False


def queue_lost_mail(doc, method=None):
    """等这封信存好再另起一步：在这里出错，账本会把信的记录一起撤掉。"""
    frappe.enqueue("bizhub_erp.native_attention.report_lost_mail", name=doc.name, enqueue_after_commit=True)


def report_lost_mail(name):
    """没收下的信给老板列一条待办，请对方重发。同一封重抓不再报；没附件的、开始收信以前的旧信不报，和正常收信同一条线。"""
    from email import message_from_string, policy
    from email.utils import parseaddr

    from bizhub_erp.attention_board import OWNER_ROLE

    account, raw = frappe.db.get_value("Unhandled Email", name, ["email_account", "raw"])
    mail = message_from_string(raw or "", policy=policy.default)
    sent, opened = getattr(mail["Date"], "datetime", None), frappe.db.get_value("Email Account", account, "creation")
    if not any(part.get_filename() for part in mail.walk()) or sent and frappe.utils.date_diff(opened, sent.date()) > 1:
        return
    key = todo_key("mail-lost", "broken", fingerprint(account, raw))
    who = parseaddr(str(mail["From"] or ""))[1] or "没写发件人"
    words = f"附件坏了没收下的邮件：{who} 来信，标题“{mail['Subject'] or '没写'}”，整封都没收下，请让对方重新存一份再发。"
    _sync_todos({"scope": "mail-lost", "roles": [OWNER_ROLE], "keys": [key], "reopen_closed": False, "items": [{
        "key": key, "description": escape(words)}]}, execute=True)
