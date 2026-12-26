"""运单号 ↔ 销售行的共用读口（T2）：物流认销售、销售看物流的地方都只走它，不再各自查表或抠备注。

- 读出到客户的原生发货单运单栏（``lr_no``）。发货单来源键里带着那张销售单据和客户编号，
  换回这张单据里这家客户的销售行；整库搬迁补成的发货单来源键直接写着老销售行号。
  后到的运单补在原发货单上（库存模块“提交后补运单栏”）。

两种“没认上”要分开：
- 发货单还没建（销售还在值班台办）、或这个号没在任何发货单上：正常的“没有”，回空，由调用方照它自己的路走（物流先挂着等）。
- 账本连不上、读失败：抛 :class:`SalesWaybillUnavailable`，由调用方决定拦住还是降级显示。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time



logger = logging.getLogger(__name__)

class SalesWaybillUnavailable(RuntimeError):
    """发货单运单读不到（账本连不上或返回不完整）；不能当成“这个号没有销售”。"""


def delivery_note_shipped_at(note) -> datetime:
    day = date.fromisoformat(str(note["posting_date"])[:10])
    try:
        moment = time.fromisoformat(str(note.get("posting_time") or "00:00:00").split(".")[0].zfill(8))
    except ValueError:
        moment = time()
    return datetime.combine(day, moment)


async def delivery_note_logistics_rows(waybills=None, **scope) -> list[dict]:
    """Read the submitted Delivery Note itself, even when it has no old sales row."""
    from backend.modules.inventory.public.erpnext import delivery_waybills
    from backend.modules.platform.operations.public import LedgerError, LedgerUnavailable

    try:
        return await delivery_waybills(waybills, **scope)
    except (LedgerUnavailable, LedgerError, OSError) as exc:
        raise SalesWaybillUnavailable(f"发货单运单读不到：{exc}") from exc


__all__ = [
    "SalesWaybillUnavailable",
    "delivery_note_logistics_rows",
    "delivery_note_shipped_at",
]
