from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from backend.config import settings

LOCAL_TZ = ZoneInfo("Asia/Shanghai")


def local_now() -> datetime:
    return datetime.now(LOCAL_TZ)


def parse_schedule_time(value: str, *, default: time) -> time:
    try:
        hour_text, minute_text = str(value or "").strip().split(":", 1)
        return time(hour=int(hour_text), minute=int(minute_text), tzinfo=LOCAL_TZ)
    except Exception:
        return default


def brief_due_at(kind: str, target_date: date) -> datetime:
    if kind == "morning":
        due_time = parse_schedule_time(settings.clawbot_morning_brief_time, default=time(8, 30, tzinfo=LOCAL_TZ))
    elif kind == "evening":
        due_time = parse_schedule_time(settings.clawbot_evening_brief_time, default=time(18, 0, tzinfo=LOCAL_TZ))
    else:
        raise ValueError(f"unknown brief kind: {kind}")
    return datetime.combine(target_date, due_time)


def due_briefs(now: datetime) -> list[tuple[str, datetime]]:
    today = now.astimezone(LOCAL_TZ).date()
    items = [(kind, brief_due_at(kind, today)) for kind in ("morning", "evening")]
    return [(kind, due_at) for kind, due_at in items if now >= due_at]
