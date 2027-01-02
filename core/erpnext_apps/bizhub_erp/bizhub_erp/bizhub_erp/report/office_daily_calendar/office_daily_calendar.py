"""Office daily report calendar over the notes visible to this user."""

import re
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta

import frappe
from frappe.utils import getdate, nowdate

from .. import attachments

COLUMNS = [
    {"fieldname": "month", "label": "月份", "fieldtype": "Data", "width": 110},
    {"fieldname": "received", "label": "收到天数", "fieldtype": "Int", "width": 110},
    {"fieldname": "count", "label": "总份数", "fieldtype": "Int", "width": 110},
]
NOTE_FIELDS = [
    "name", "bizhub_office_date", "bizhub_office_title", "bizhub_office_group",
    "bizhub_office_sender", "bizhub_office_source_time", "bizhub_office_message",
]


def _notes(first, last, *, earliest=False):
    if first > last:
        return []
    return frappe.get_list("Note", filters={"bizhub_office_date": ["between", [first, last]], "bizhub_office_voided": 0},
                           fields=["bizhub_office_date"] if earliest else NOTE_FIELDS, page_length=1 if earliest else 0,
                           order_by="bizhub_office_date asc, bizhub_office_source_time asc, bizhub_office_message asc, name asc")


def _message_order(note):
    return (str(note.get("bizhub_office_source_time") or ""),
            tuple((1, int(part)) if part.isdecimal() else (0, part)
                  for part in re.split(r"(\d+)", note.get("bizhub_office_message") or "")))


def _rest_days(company, start, end):
    """企业的休息日：公司默认节假日表（ERPNext 自带 Holiday List）里的日子；公司没配节假日表时按周日休息。

    为什么：日报日历原来按自然日判，周日没发日报也标“缺”（12 月 12-06、12-13 都是周日；12-19 体检 P1-17）。
    休息日看企业自己在账本里配的节假日表；没配的按最常见的周日休息兜底，配了就以配的为准。"""
    holiday_list = frappe.db.get_value("Company", company, "default_holiday_list") if company else None
    if holiday_list:
        return {getdate(day) for day in frappe.get_all("Holiday", pluck="holiday_date", filters={
            "parent": holiday_list, "parenttype": "Holiday List", "holiday_date": ["between", [start, end]]})}
    return {start + timedelta(days=offset) for offset in range((end - start).days + 1)
            if (start + timedelta(days=offset)).weekday() == 6}


def _day_state(day, today, notes, first, rest=frozenset()):
    if day in notes:
        return "received"
    if day > today:
        return "future"
    if day == today:
        return "today"
    if not first or day < first:
        return "before"
    return "rest" if day in rest else "missing"


def execute(filters=None):
    filters = filters or {}
    today = getdate(nowdate())
    try:
        year = int(filters.get("year") or today.year)
        start, end = date(year, 1, 1), date(year, 12, 31)
    except (ValueError, TypeError):
        frappe.throw("请选择有效的日报年份")
    archive_start = (frappe.conf.get("bizhub_profile_pack") or {}).get("officeDailyArchiveStart")
    archive = getdate(archive_start) if archive_start else date(1000, 1, 1)
    lower = max(archive, start)
    if filters.get("day"):
        day = getdate(filters["day"])
        rows = _notes(day, day) if lower <= day <= end else []
        return COLUMNS, [{"row_kind": "note", **note, "files": attachments("Note", note.name)}
                         for note in sorted(rows, key=_message_order)]

    by_day = defaultdict(list)
    latest_time = None
    for note in _notes(lower, end):
        by_day[note.bizhub_office_date].append(note)
        stamp = note.get("bizhub_office_source_time")
        if stamp and (latest_time is None or stamp > latest_time):
            latest_time = stamp
    # 分年显示不能把收报起点也重置。往年只取当前用户可见的第一份日期。
    prior = _notes(archive, start - timedelta(days=1), earliest=True) if archive < start else []
    first = prior[0].bizhub_office_date if prior else next(iter(by_day), None)
    year_days = (start + timedelta(days=offset) for offset in range((end - start).days + 1))
    company = filters.get("company") or frappe.defaults.get_user_default("Company") or frappe.defaults.get_global_default("company")
    rest = _rest_days(company, start, end)
    states = {day.isoformat(): _day_state(day, today, by_day, first, rest) for day in year_days}
    months = []
    for month in range(12, 0, -1):
        month_start = date(year, month, 1)
        key = month_start.isoformat()[:7]
        if not lower.isoformat()[:7] <= key <= today.isoformat()[:7]:
            continue
        days = [date(year, month, number) for number in range(1, monthrange(year, month)[1] + 1)]
        count = sum(len(by_day.get(day, ())) for day in days)
        if (first and days[-1] >= first) or (not first and year == today.year):
            keys = [day.isoformat() for day in days]
            months.append({"row_kind": "month", "month": key, "n": month, "days": keys, "count": count,
                           "received": sum(states[day] == "received" for day in keys),
                           "missing": [day for day in keys if states[day] == "missing"], "blanks": month_start.weekday()})
    summary = {"row_kind": "summary", "firstDay": first, "latestTime": latest_time, "states": states}
    return COLUMNS, [summary, *months] if filters.get("page") else months
