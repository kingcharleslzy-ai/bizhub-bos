"""银行转账类收付款满期未补凭证：登记可调的天数，调之前给所有者看会影响哪些单。

判定和写待办都在账本站内（``bizhub_erp.bank_proof_attention``，官方定时任务每轮跑，#4704）；这里只登记阈值默认值，
预演也问站内同一个判定，不另写一套筛选（以前两套口径对不上，见 #4190）。
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import Any, Mapping

from backend.config import settings

BANK_PAYMENT_PROOF_OVERDUE = "bank_payment_proof_overdue"
_IMPACT_METHOD = "bizhub_erp.bank_proof_attention.threshold_impact"


def OWNER_THRESHOLD_DEFAULTS() -> dict[str, dict[str, Any]]:
    """通用财务凭证巡检默认阈值（登记进平台 ``owner_thresholds`` 数据集，覆盖值存 ERPNext 私有便笺，站内巡检直接读它）。"""
    return {
        "bank_payment_proof_attention_days": {
            "value": 90,
            "unit": "天",
            "note": "银行转账收付款满期未补回单转关注的宽限天数",
            "source": "finance_evidence/bank_payment_proof_attention.py",
        },
    }


async def preview_bank_payment_proof_threshold_impact(
    *, current_value: Decimal, new_value: Decimal, base_result: Mapping[str, Any], read_fn: Any,
    timeout_seconds: float = 8.0,
) -> dict[str, Any]:
    """按调用人自己的权限只读预演；查不到就明说没算出来，绝不报成 0 笔。"""

    if new_value < 0 or new_value != new_value.to_integral_value():
        return {"status": "rejected", "reason": "invalid_value", "hint": "天数阈值必须为非负整数"}
    current_days, new_days = int(current_value), int(new_value)
    change = f"银行转账未补回单转关注天数从 {current_days} 天改为 {new_days} 天"
    started = time.monotonic()
    try:
        result = await asyncio.wait_for(read_fn("erp_call_method", {"method": _IMPACT_METHOD, "args": {
            "company": settings.erpnext_company, "current_days": current_days, "new_days": new_days,
        }}), timeout=timeout_seconds)
        if result.get("status") != "ok":
            raise RuntimeError(result.get("message") or "账本没有返回结果")
        impact = result["payload"]["result"] if "result" in result["payload"] else result["payload"]
        count, start = int(impact["count"]), impact["start_date"]
    except Exception as exc:  # noqa: BLE001 - 查账出错不能当成 0 笔
        reason = f"{int(timeout_seconds)} 秒内没算完" if isinstance(exc, TimeoutError) else str(exc) or type(exc).__name__
        return {**base_result, "status": "degraded_error", "degraded": True, "error": reason, "affected_count": None,
                "samples": [], "elapsed_ms": int((time.monotonic() - started) * 1000),
                "impact_summary": f"{change}：没算出会影响多少笔（{reason}），请勿按 0 笔判断。"}
    verb = "预计新增关注候选" if impact["direction"] == "increase" else "预计减少关注候选"
    summary = (f"{change}：按正式巡检口径，{verb} {count} 笔"
               + (f"（已抽前 {len(impact['samples'])} 条真单样例）。" if impact["samples"] else "。")
               + (f"起算日 {start} 之前的老单不算。" if start else "")
               + "已排除现金方式、已有有效回单号及已关联银行流水；未扣减已开或人工关闭的待办。")
    return {**base_result, "delta_direction": impact["direction"], "affected_count": count,
            "samples": impact["samples"], "elapsed_ms": int((time.monotonic() - started) * 1000),
            "impact_summary": summary}


THRESHOLD_IMPACT_PREVIEWERS: dict[str, Any] = {
    "bank_payment_proof_attention_days": preview_bank_payment_proof_threshold_impact,
}
