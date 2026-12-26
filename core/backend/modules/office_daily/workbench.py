"""Office-daily share of the WeChat workbench presentation tables."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.source_ingress.public import (
    compact_source_record_link,
    WorkbenchContribution,
    WorkbenchRecordFetchContext,
    WorkbenchRecordSource,
    WorkbenchSection,
    WorkbenchSliceContext,
)

from .public import MODULE_ID

OFFICE_DAILY_RECORD_TYPE = "office_daily_report"
OFFICE_DAILY_RECORD_KEY = "office_daily_reports"

# Frozen position inside the single platform readback this was split out of:
# office daily archives were queried, sliced, counted and rendered first.
OFFICE_DAILY_RECORD_ORDER = 10
OFFICE_DAILY_SECTION_ORDER = 10


async def _fetch_office_daily_reports(
    db: AsyncSession, context: WorkbenchRecordFetchContext
) -> dict[str, Any]:
    from .erpnext_records import list_reports

    rows = await list_reports([["bizhub_office_message", "in", [str(mid) for mid in context.message_ids]]]) if context.message_ids else []
    return {OFFICE_DAILY_RECORD_KEY: [{**row, "business_date": context.business_value(row["business_date"]),
                                      "source_time": context.business_value(row["source_time"])} for row in rows]}


def _slice_office_daily_reports(context: WorkbenchSliceContext) -> dict[str, Any]:
    return {
        OFFICE_DAILY_RECORD_KEY: context.direct(
            context.rows(OFFICE_DAILY_RECORD_KEY),
            "source_wechat_message_id",
        )
    }


def _summarize_office_daily_reports(records: dict[str, Any]) -> dict[str, Any]:
    return {
        "office_daily_report_count": len(
            records.get(OFFICE_DAILY_RECORD_KEY) or []
        )
    }


def _office_daily_summary_rows(summary: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
    return (("办公室日报归档", summary.get("office_daily_report_count")),)


async def _review_links(db, *, review_id, wechat_message_id, limit):
    from types import SimpleNamespace

    from .erpnext_records import list_reports

    rows = await list_reports([["bizhub_office_message", "=", str(wechat_message_id)]]) if wechat_message_id else []
    return [compact_source_record_link(
        [SimpleNamespace(id=row["erpnext_name"], business_date=row["business_date"]) for row in rows],
        table_name="Note", model_name="Note", matched_by=["bizhub_office_message"], limit=limit,
    )] if rows else []


def workbench_contribution() -> WorkbenchContribution:
    return WorkbenchContribution(
        module_id=MODULE_ID,
        final_type_labels=((20, OFFICE_DAILY_RECORD_TYPE, "办公室日报原图"),),
        record_sources=(
            WorkbenchRecordSource(
                review_links=_review_links,
                kind=OFFICE_DAILY_RECORD_KEY,
                order=OFFICE_DAILY_RECORD_ORDER,
                module_id=MODULE_ID,
                record_keys=(OFFICE_DAILY_RECORD_KEY,),
                fetch=_fetch_office_daily_reports,
                slice=_slice_office_daily_reports,
                summarize=_summarize_office_daily_reports,
                summary_rows=_office_daily_summary_rows,
            ),
        ),
        # 只归档日期、标题和原图，不读正文。
        written_sections=(
            WorkbenchSection(
                record_key=OFFICE_DAILY_RECORD_KEY, order=OFFICE_DAILY_SECTION_ORDER, module_id=MODULE_ID,
                title="办公室日报归档", fields=("business_date", "title"),
            ),
        ),
    )
