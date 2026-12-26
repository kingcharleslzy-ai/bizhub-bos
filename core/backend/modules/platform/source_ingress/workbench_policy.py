"""Assemble the WeChat workbench presentation policy from enabled Manifest modules.

This is a projection, not a second business rule.  ``wechat_workbench_service``
is ``platform.source_ingress`` code, so it must not carry customer group names,
customer ``record_type`` vocabulary or the Chinese labels those record types are
shown with.  Each enabled module contributes its own rows through the
``ingress.workbench.<module_id>`` capability; the platform shell only merges the
contributions, freezes the aggregation order and fails closed on conflicts.

Group names are never re-declared here.  Each group-agent module derives them
from the ``runtime_spec.group_names`` its own ``agent.runtime`` binding already
owns; only the display order of the contributing modules comes from
``group_order``.
"""

from __future__ import annotations

from datetime import datetime
from dataclasses import dataclass, field
from typing import Any, Callable

WORKBENCH_CAPABILITY_PREFIX = "ingress.workbench."
WORKBENCH_CONTRIBUTION_SYMBOL = "workbench_contribution"

# The fallback bucket for any group no module claims, plus the record types the
# platform agent runtime itself emits.  Neither names a customer, a group or a
# customer record type, so both stay in the generic shell.
DEFAULT_PRESENTATION_CATEGORY = "other"
DEFAULT_PRESENTATION_CATEGORY_LABEL = "其他消息"
PLATFORM_FINAL_TYPE_LABELS: tuple[tuple[int, str, str], ...] = (
    (10, "business_agent_batch", "业务汇总"),
    (250, "correction_note", "业务纠错"),
    (260, "business_agent_review_context", "待确认事项的补充证据"),
    (280, "source_recall", "来源补充说明"),
    (340, "ignore", "忽略"),
    (350, "unknown", "未识别"),
)


@dataclass(frozen=True)
class HeadlineSource:
    """One typed source of an event package, flattened by the platform shell."""

    source_id: int
    parsed_type: str
    message_payload: dict[str, Any] | None
    review_payloads: tuple[tuple[str, dict[str, Any]], ...]
    active_decision_record_types: tuple[str, ...]
    owner_payload: dict[str, Any] | None
    owner_record_type: str


@dataclass(frozen=True)
class WorkbenchRecordFetchContext:
    """Everything the platform shell resolved once before the typed fetches.

    ``produced`` accumulates the record rows the earlier sources already
    returned, so a source that needs a previous source's formal ids reads them
    here instead of re-querying.  ``projection_index`` collects the per-kind
    "which sources does this formal row answer for" maps.  ``documents`` is the
    one ERPNext readback of the submitted documents these messages wrote (by
    their 来源消息 field); a source that describes some of them reshapes these
    rows instead of reading again.
    """

    message_ids: tuple[int, ...]
    source_details: tuple[str, ...]
    source_messages: tuple[Any, ...]
    review_source_message_ids: dict[str, int]
    business_value: Callable[[Any], Any]
    produced: dict[str, Any]
    projection_index: dict[str, dict[str, list[int]]]
    documents: tuple[dict[str, Any], ...] = ()

    def rows(self, key: str) -> list[dict[str, Any]]:
        return self.produced.get(key) or []


@dataclass(frozen=True)
class WorkbenchSliceContext:
    """The already-loaded records plus the two generic row filters."""

    records: dict[str, Any]
    selected_ids: set[int]
    projection_index: dict[str, Any]

    def rows(self, key: str) -> list[dict[str, Any]]:
        return self.records.get(key) or []

    def direct(self, rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        return [
            row
            for row in rows
            if row.get(key) is not None and int(row[key]) in self.selected_ids
        ]

    def projected(
        self,
        rows: list[dict[str, Any]],
        *,
        record_kind: str,
        direct_key: str = "source_wechat_message_id",
    ) -> list[dict[str, Any]]:
        indexed_sources = self.projection_index.get(record_kind) or {}
        return [
            row
            for row in rows
            if (
                row.get(direct_key) is not None
                and int(row[direct_key]) in self.selected_ids
            )
            or bool(
                self.selected_ids
                & {
                    int(value)
                    for value in indexed_sources.get(str(row.get("id")), [])
                }
            )
        ]


@dataclass(frozen=True)
class WorkbenchRecordSource:
    """One Owner module's share of the formal workbench readback.

    ``order`` freezes the position this source held inside the single platform
    function it was split out of; ``record_keys`` are the result keys it owns,
    so the platform shell can answer the empty-input case without querying.
    """

    kind: str
    order: int
    module_id: str
    record_keys: tuple[str, ...] = ()
    fetch: Callable[..., Any] | None = None
    slice: Callable[..., Any] | None = None
    summarize: Callable[..., Any] | None = None
    summary_rows: Callable[..., Any] | None = None
    review_links: Callable[..., Any] | None = None


@dataclass(frozen=True)
class WorkbenchSection:
    """One ordered section read back from a formal table: which rows, its title and fields.

    ``value_labels`` is the owning module's wording for coded column values.
    """

    record_key: str
    order: int
    module_id: str
    title: str
    fields: tuple[str, ...]
    value_labels: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class MailMessageRead:
    id: int
    review_status: str | None
    agent_status: str | None
    subject: str | None
    external_message_id: str
    from_name: str | None
    from_email: str | None
    received_at: Any
    updated_at: Any
    review_reason: str | None


@dataclass(frozen=True)
class MailReviewRead:
    id: int
    mail_message_id: int
    decision_status: str | None
    decision_type: str | None
    source: str | None
    reviewer: str | None
    final_data_json: str | None
    notes: str | None
    created_at: Any
    reviewed_at: Any

    @property
    def payload_json(self) -> str | None:
        return self.final_data_json


@dataclass(frozen=True)
class MessageMailChannel:
    """一个企业的邮件渠道交给消息平台的读取口（都由该企业的邮件 Owner 实现）。

    ``sync_summary(db) -> dict``（同步时间与 report 情况）；
    ``thread_message_ids(db, *, message_id) -> set[int]`` 是同一封邮件所在会话的全部邮件编号（没有会话时为空）。
    """

    sync_summary: Callable[..., Any]
    read_messages: Callable[..., Any] | None = None
    read_reviews: Callable[..., Any] | None = None
    thread_message_ids: Callable[..., Any] | None = None


@dataclass(frozen=True)
class WorkbenchContribution:
    """One module's share of the workbench presentation tables."""

    module_id: str
    # Set by the modules that own a workbench group agent; it orders their
    # ``group_categories`` entries inside the workbench group list.
    group_order: int | None = None
    group_categories: tuple[tuple[str, str], ...] = ()
    category_labels: tuple[tuple[str, str], ...] = ()
    business_date_final_types: tuple[str, ...] = ()
    final_type_labels: tuple[tuple[int, str, str], ...] = ()
    category_headline_labels: tuple[tuple[str, Callable[..., str]], ...] = ()
    record_sources: tuple[WorkbenchRecordSource, ...] = ()
    written_sections: tuple[WorkbenchSection, ...] = ()
    category_formal_summaries: tuple[tuple[str, Callable[..., str]], ...] = ()
    # 该类目从正式回读的几段（[{"title", "rows"}]）说成的一句标题；算不出给空。
    category_section_headlines: tuple[tuple[str, Callable[..., str]], ...] = ()
    # 消息平台的邮件渠道。
    message_mail_channel: MessageMailChannel | None = None
    # 企业的邮件渠道参数（mail_channel_profile.MailChannelProfile）；交了它，邮件渠道由平台按参数生成。
    mail_channel_profile: Any = None


@dataclass(frozen=True)
class WorkbenchPolicy:
    """The assembled read-only projection the workbench shell consults."""

    groups: tuple[str, ...]
    group_categories: dict[str, str]
    category_labels: dict[str, str]
    business_date_final_types: frozenset[str]
    final_type_labels: dict[str, str]
    category_headline_labels: dict[str, Callable[..., str]]
    record_sources: tuple[WorkbenchRecordSource, ...]
    written_sections: tuple[WorkbenchSection, ...]
    category_formal_summaries: dict[str, Callable[..., str]]
    category_section_headlines: dict[str, Callable[..., str]]
    message_mail_channel: MessageMailChannel | None = None
    mail_channel_profile: Any = None


_SINGLE_VALUE_SLOTS = (
    "message_mail_channel",
    "mail_channel_profile",
)


def _merge_unique(
    target: dict[str, Any], entries: tuple[tuple[Any, Any], ...], table: str
) -> None:
    for key, value in entries:
        if key in target:
            raise ValueError(f"workbench_policy_duplicate:{table}.{key}")
        target[key] = value


def assemble_workbench_policy(registry: Any) -> WorkbenchPolicy:
    """Resolve workbench contributions through this Registry, fail-closed."""
    group_sources: list[tuple[int, str, int, str]] = []
    group_categories: dict[str, str] = {}
    category_labels: dict[str, str] = {
        DEFAULT_PRESENTATION_CATEGORY: DEFAULT_PRESENTATION_CATEGORY_LABEL
    }
    business_date_final_types: set[str] = set()
    ordered_labels: list[tuple[int, str, str]] = list(PLATFORM_FINAL_TYPE_LABELS)
    category_headline_labels: dict[str, Callable[..., str]] = {}
    record_sources: list[WorkbenchRecordSource] = []
    record_source_kinds: set[str] = set()
    record_keys: set[str] = set()
    written_sections: list[WorkbenchSection] = []
    section_slots: set[tuple[str, int]] = set()
    category_formal_summaries: dict[str, Callable[..., str]] = {}
    category_section_headlines: dict[str, Callable[..., str]] = {}
    slots: dict[str, Any] = {name: None for name in _SINGLE_VALUE_SLOTS}

    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"{WORKBENCH_CAPABILITY_PREFIX}{module_id}"
        provides = (module.get("capabilities") or {}).get("provides", [])
        if capability not in provides:
            continue
        contribution = registry.resolve_capability(
            capability, WORKBENCH_CONTRIBUTION_SYMBOL
        )()
        if (
            not isinstance(contribution, WorkbenchContribution)
            or contribution.module_id != module_id
        ):
            raise ValueError(f"workbench_policy_provider_mismatch:{module_id}")
        if contribution.group_order is not None:
            # Each provider lists its groups in its own agent.runtime spec
            # order; ``group_order`` only sequences the modules themselves.
            for position, (group_name, _category) in enumerate(
                contribution.group_categories
            ):
                group_sources.append(
                    (contribution.group_order, module_id, position, group_name)
                )
        _merge_unique(group_categories, contribution.group_categories, "group_categories")
        _merge_unique(category_labels, contribution.category_labels, "category_labels")
        business_date_final_types.update(contribution.business_date_final_types)
        ordered_labels.extend(contribution.final_type_labels)
        _merge_unique(
            category_headline_labels,
            contribution.category_headline_labels,
            "category_headline_labels",
        )
        for source in contribution.record_sources:
            if source.module_id != module_id:
                raise ValueError(f"workbench_policy_record_source_owner:{source.kind}")
            if source.kind in record_source_kinds:
                raise ValueError(f"workbench_policy_duplicate:record_sources.{source.kind}")
            record_source_kinds.add(source.kind)
            for record_key in source.record_keys:
                if record_key in record_keys:
                    raise ValueError(
                        f"workbench_policy_duplicate:record_keys.{record_key}"
                    )
                record_keys.add(record_key)
            record_sources.append(source)
        for section in contribution.written_sections:
            if section.module_id != module_id:
                raise ValueError(f"workbench_policy_section_owner:{section.record_key}")
            if (section.record_key, section.order) in section_slots:
                raise ValueError(f"workbench_policy_duplicate:written_sections.{section.record_key}")
            section_slots.add((section.record_key, section.order))
            written_sections.append(section)
        _merge_unique(
            category_formal_summaries,
            contribution.category_formal_summaries,
            "category_formal_summaries",
        )
        _merge_unique(
            category_section_headlines,
            contribution.category_section_headlines,
            "category_section_headlines",
        )
        for slot in _SINGLE_VALUE_SLOTS:
            value = getattr(contribution, slot)
            if value is None:
                continue
            if slots[slot] is not None:
                raise ValueError(f"workbench_policy_slot_duplicate:{slot}")
            slots[slot] = value

    groups: list[str] = []
    for _order, _module_id, _position, group_name in sorted(group_sources):
        if group_name in groups:
            raise ValueError(f"workbench_policy_duplicate:groups.{group_name}")
        groups.append(group_name)

    if slots["mail_channel_profile"] is not None and slots["message_mail_channel"] is None:
        from .mail_channel import message_mail_channel

        slots["message_mail_channel"] = message_mail_channel()

    final_type_labels: dict[str, str] = {}
    for _order, record_type, label in sorted(
        ordered_labels, key=lambda item: (item[0], item[1])
    ):
        if record_type in final_type_labels:
            raise ValueError(
                f"workbench_policy_duplicate:final_type_labels.{record_type}"
            )
        final_type_labels[record_type] = label

    return WorkbenchPolicy(
        groups=tuple(groups),
        group_categories=group_categories,
        category_labels=category_labels,
        business_date_final_types=frozenset(business_date_final_types),
        final_type_labels=final_type_labels,
        category_headline_labels=category_headline_labels,
        record_sources=tuple(
            sorted(record_sources, key=lambda source: (source.order, source.kind))
        ),
        written_sections=tuple(
            sorted(written_sections, key=lambda section: (section.order, section.record_key))
        ),
        category_formal_summaries=category_formal_summaries,
        category_section_headlines=category_section_headlines,
        message_mail_channel=slots["message_mail_channel"],
        mail_channel_profile=slots["mail_channel_profile"],
    )


_WORKBENCH_POLICY: WorkbenchPolicy | None = None
_WORKBENCH_HOST: Any = None


def workbench_policy() -> WorkbenchPolicy:
    global _WORKBENCH_POLICY, _WORKBENCH_HOST
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    host = installed_agent_host()
    if _WORKBENCH_POLICY is None or _WORKBENCH_HOST is not host:
        _WORKBENCH_POLICY = assemble_workbench_policy(host.registry)
        _WORKBENCH_HOST = host
    return _WORKBENCH_POLICY


def reset_workbench_policy_cache() -> None:
    global _WORKBENCH_POLICY, _WORKBENCH_HOST
    _WORKBENCH_POLICY = None
    _WORKBENCH_HOST = None


def presentation_category_labels() -> dict[str, str]:
    return workbench_policy().category_labels


def presentation_category_for_group(group_name: str) -> str:
    return workbench_policy().group_categories.get(
        str(group_name or "").strip(), DEFAULT_PRESENTATION_CATEGORY
    )


def wechat_final_type_labels() -> dict[str, str]:
    return workbench_policy().final_type_labels


def compact_source_record_link(rows, *, table_name, model_name, matched_by, limit):
    """Format an Owner's bounded rows without selecting or querying its entities."""
    hints = ("id", "crystal_id", "furnace_no", "order_no", "po_number",
             "batch_no", "spec", "status", "business_date", "record_date", "created_at")
    compact = []
    for row in rows[:limit]:
        values = {}
        for name in hints:
            value = getattr(row, name, None)
            if value is not None:
                values[name] = (value.isoformat() if isinstance(value, datetime) else
                                value if isinstance(value, (int, float, bool)) else str(value))
        compact.append(values)
    return {"table": table_name, "model": model_name, "matched_by": matched_by,
            "row_count": min(len(rows), limit), "truncated": len(rows) > limit, "rows": compact}
