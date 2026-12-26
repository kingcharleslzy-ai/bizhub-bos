from __future__ import annotations

from datetime import date


def iso_date(value: date | None) -> str | None:
    return value.isoformat() if value else None


def month_start(value: date | None = None) -> date:
    target = value or date.today()
    return target.replace(day=1)


def month_bucket(value: date | None) -> str | None:
    if value is None:
        return None
    return value.strftime("%Y-%m")
