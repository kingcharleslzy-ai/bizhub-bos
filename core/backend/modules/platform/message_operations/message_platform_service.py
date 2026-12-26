"""消息平台摘要：各微信群最新一条消息的时间，加邮件同步情况，给大屏的后台快照。

微信、邮件的列表和详情由页面直接读 ERPNext 往来记录，待处理的件数以值班台清单为准，这里不另算。
邮件同步情况由企业的邮件渠道（来源工作台策略里的 ``message_mail_channel``）交出；没有邮件渠道的企业只看微信。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import business_aware
from backend.modules.platform.agent_attention.public import (
    require_dashboard_snapshot_row,
    read_work_queue,
    snapshot_is_stale,
)
from backend.modules.platform.source_ingress.public import message_store, workbench_policy

# 消息摘要快照的键：企业把 get_message_platform_summary 放进自己的快照清单。
MESSAGE_SUMMARY_SNAPSHOT_KEY = "message_platform_summary"


def _latest_datetime(values: list[Any]) -> Any:
    return max((value for value in values if value is not None), default=None)


async def _mail_sync_summary(db: AsyncSession) -> dict[str, Any]:
    channel = workbench_policy().message_mail_channel
    if channel is None:
        return {}
    duty_queue = await read_work_queue(db, allowed_modules=frozenset({"mail"}), limit=0)
    return {
        **await channel.sync_summary(db),
        # 大屏“邮件待读”＝值班台清单里还开着的邮件行数（待审、待回复），与值班台同一份清单，不另算；
        # “要你处理”只认值班台在问的，邮件行不再按那个类别数。
        "action_count": (duty_queue.get("counts") or {}).get("review"),
    }


# 消息平台异常规则：(类型, 中文名, 类, 类中文名, 对象, 默认通知等级[, 怎样算解决])。
MESSAGE_PLATFORM_RULE_ROWS = (
    ("message_platform_failed", "消息处理失败", "", "", "消息", "urgent_attention", "消息重新处理成功后自动结束。"),
    ("message_platform_needs_review", "消息待人工审核", "", "", "消息", "dashboard_only", "审核完成后自动结束。"),
    ("message_platform_reply_required", "邮件待回复客户", "", "", "邮件", "dashboard_only", "回复客户后自动结束。"),
    ("message_platform_unbound_group", "群消息还没接上处理程序", "", "", "群", "urgent_attention"),
)


async def _wechat_latest_message_times(groups: list[str]) -> dict[str, Any]:
    """每个群最新一条消息的时间：向 ERPNext 往来记录按时间倒序只取一条（消息时间，缺了用采集时刻）。

    消息时间是北京时间、不带时区，出接口带上时区（大屏把不带时区的当世界时，12-08 曾多显示 8 小时，#3880）。
    """

    latest: dict[str, Any] = {}
    for group_name in groups:
        rows = await message_store.list_messages(groups=[group_name], newest_first=True, limit=1)
        latest[group_name] = business_aware(_latest_datetime([message.occurred_at for message in rows]))
    return latest


async def get_message_platform_summary(db: AsyncSession) -> dict[str, Any]:
    # 只算有人读的（12-06，#3693；12-21，#4697）：这份快照只有大屏在读，读的就是各群最新消息时间和邮件同步情况。
    # 待处理、失败、待确认、待阅读这些件数页面都直接数 ERPNext 往来记录和待办，这里不再整读消息另算一份。
    latest_by_group = await _wechat_latest_message_times(list(workbench_policy().groups))
    return {
        "wechat_groups": [{"group_name": group_name, "latest_message_at": latest_at}
                          for group_name, latest_at in latest_by_group.items()],
        "wechat_latest_message_at": _latest_datetime(list(latest_by_group.values())),
        "mail_sync": await _mail_sync_summary(db),
    }


def _json_default(value: Any) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


async def compute_message_summary_snapshot(session: AsyncSession) -> str:
    """消息摘要快照的计算：企业把它以 ``MESSAGE_SUMMARY_SNAPSHOT_KEY`` 放进快照清单。"""

    return json.dumps(await get_message_platform_summary(session), ensure_ascii=False, default=_json_default)


async def read_message_platform_summary() -> dict[str, Any]:
    """消息平台摘要读取：只读后台快照（标注生成时间/stale）；还没算出来回“正在算”，不在网页进程里现算。"""

    row = await require_dashboard_snapshot_row(None, MESSAGE_SUMMARY_SNAPSHOT_KEY, label="消息平台汇总")
    payload = json.loads(row.payload_json)
    payload["summary_generated_at"] = row.generated_at.isoformat() if row.generated_at else None
    payload["summary_stale"] = snapshot_is_stale(row)
    return payload
