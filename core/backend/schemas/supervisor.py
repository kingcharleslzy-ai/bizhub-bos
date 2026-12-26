from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel


class SupervisorTodayBriefOut(BaseModel):
    business_date: date
    kind: Literal["news", "market", "brief", "none"] = "none"
    label: str = ""
    title: str = ""
    sub: str = ""
    summary: str = ""
    source_label: str = ""
    source_url: str | None = None
    published_date: date | None = None


class SupervisorAlertOut(BaseModel):
    severity: str
    module: str
    title: str
    message: str
    detected_at: str | None = None


class SupervisorStatusOut(BaseModel):
    overall_status: str = "ok"
    generated_at: str | None = None
    status_text: str = ""
    alerts: list[SupervisorAlertOut] = []
    checks: dict[str, Any] = {}
    module_digests: dict[str, Any] = {}


class SupervisorAlertsOut(BaseModel):
    overall_status: str = "ok"
    generated_at: str | None = None
    critical_count: int = 0
    warning_count: int = 0
    alerts: list[SupervisorAlertOut] = []


class SupervisorWechatEventOut(BaseModel):
    id: str
    event_type: str
    direction: str
    recipient_name: str | None = None
    severity: str = "info"
    status: str
    content: str = ""
    source: str = ""
    due_at: datetime | None = None
    sent_at: datetime | None = None
    received_at: datetime | None = None
    external_message_ids: list[str] = []
    error: str | None = None
    meta: dict[str, Any] = {}
    created_at: datetime
    updated_at: datetime | None = None


class SupervisorWechatEventsOut(BaseModel):
    events: list[SupervisorWechatEventOut] = []
    next_before_id: str | None = None
    # 同一组筛选下的推送记录总条数（未分页、未合并同类告警）。
    total: int = 0


class SupervisorWechatBootstrapOut(BaseModel):
    snapshot: SupervisorStatusOut
    alert_summary: SupervisorAlertsOut
    today_briefs: list[dict[str, Any]] = []
    recent_events: list[SupervisorWechatEventOut] = []
    next_before_id: str | None = None
    health_coverage: list[dict[str, Any]] = []
