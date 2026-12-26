"""Shared row source trace and business edit schemas."""

from datetime import datetime

from pydantic import BaseModel


class SourceTraceOut(BaseModel):
    source_type: str = "unknown"
    source_label: str | None = None
    wechat_message_id: int | None = None
    image_message_id: int | None = None
    has_image: bool = False
    image_url: str | None = None
    workbench_url: str | None = None
    source_message_id: str | None = None
    group_name: str | None = None
    sender: str | None = None
    wechat_timestamp: datetime | None = None
    note: str | None = None


class BusinessEditImpactOut(BaseModel):
    level: str
    code: str
    message: str
