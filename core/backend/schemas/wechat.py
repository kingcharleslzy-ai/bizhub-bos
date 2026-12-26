"""微信消息采集 Pydantic schemas."""

from typing import Any

from pydantic import BaseModel, Field


class BusinessSourceCorrectionPreviewAction(BaseModel):
    source_message_id: int = Field(gt=0)
    record_type: str = Field(min_length=1, max_length=80)
    edited_payload: dict[str, Any]


class BusinessSourceCorrectionPreviewOut(BaseModel):
    status: str
    can_apply: bool = False
    source_message_id: int
    record_type: str
    normalized_facts: dict[str, Any] = Field(default_factory=dict)
    proposed_changes: dict[str, Any] | None = None
    inventory_delta: dict[str, Any] = Field(default_factory=dict)
    risks: list[dict[str, Any]] = Field(default_factory=list)
    expected_tables: list[str] = Field(default_factory=list)
    command_hash: str
    correction_token: str
    expires_in_seconds: int


class BusinessSourceCorrectionApplyAction(BaseModel):
    correction_token: str = Field(min_length=1)


class BusinessSourceCorrectionApplyOut(BaseModel):
    status: str
    decision_id: str | None = None
    record_type: str | None = None
    source_message_id: int | None = None
    owner_command_hash: str | None = None
    readback: dict[str, Any] | None = None
    review_projection: dict[str, Any] | None = None
    risks: list[dict[str, Any]] = Field(default_factory=list)
