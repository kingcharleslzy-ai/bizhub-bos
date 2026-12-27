"""收款、开票、分摊的客户规则挂钩。

通用流程只认这里声明的口子。客户在自己的模块里交一份策略进来，经运行登记表的
``sales_settlement.policy.<模块号>`` 能力取到；最多一家提供，没人提供时用下面的通用默认
（本公司按 ERPNext 登记的付款主体认、默认税率和重复收款窗口按常用值、按库存出货的规则没有就不接）。

口子是客户规则：哪些订单算正式销售、应收怎么估、货品家族和规格写法、本公司是谁、
按客户角色开关的结算方式，以及阈值。写入日期、发票号写法各企业同一套，不在这里。
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Callable, Mapping


CAPABILITY_PREFIX = "sales_settlement.policy."
CONTRIBUTION_SYMBOL = "sales_settlement_policy_contribution"


async def _no_plan_item(db: Any, line: dict[str, Any]) -> dict[str, Any] | None:
    return None


async def _no_plan_lines(db: Any, lines: Any) -> dict[int, Any]:
    return {}


def _line_spec(line: Mapping[str, Any]) -> str:
    return str(line.get("spec") or "")


async def _keep_invoice_customer(db: Any, *, payload: dict[str, Any], source_scope: str) -> None:
    return None


def _plan_entry_rate(entry, quantity, unit, rate, supplement):
    return rate, None


_DEFAULT_THRESHOLDS = {
    "default_vat_rate": Decimal("0.13"),
    "payment_duplicate_window_days": 3,
    "statement_amount_tolerance": Decimal("0"),
}


def _money_spec() -> Any:
    from backend.kernel.runtime.public import DecimalSpec

    return DecimalSpec("sales_single_money", 2, signed_zero=True, max_abs=Decimal("1000000000000"),
                       range_error="金额异常，请核对")


async def _registered_own_company(*values: Any) -> Any:
    """本公司按 ERPNext 登记的付款主体（公司档存下时自动建，税号随公司档）认：名称或税号完全相同才算。"""
    from backend.modules.master_data.public import default_normalize_name
    from backend.modules.platform.operations.public import ErpClient

    wanted = [key for value in values if (key := default_normalize_name("party", value))]
    if not wanted:
        return None
    erp = ErpClient.from_settings()
    try:
        rows = await erp.list("Payer Entity", fields=["name", "entity_name", "tax_id"], order_by="name asc")
    finally:
        await erp.close()
    named = {key: row for row in rows for field_name in ("name", "entity_name", "tax_id")
             if (key := default_normalize_name("party", row.get(field_name)))}
    row = next((named[key] for key in wanted if key in named), None)
    return None if row is None else SimpleNamespace(canonical_name=row["name"], tax_id=str(row.get("tax_id") or ""))


def _shipment_rules_missing(*_args: Any, **_kwargs: Any) -> Any:
    raise ValueError("sales_settlement_shipment_rules_missing")


@dataclass(frozen=True)
class SalesSettlementPolicy:
    # 按键名读这家客户的结算阈值（容差、默认税率、重复收款窗口等）。
    threshold: Callable[[str], Any] = _DEFAULT_THRESHOLDS.__getitem__
    # 原件没写付款方式的收款要不要停下来问；不问的付款方式留空照记，备注写明没核实。
    ask_unstated_payment_method: bool = True
    # 单笔金额的精度与上限。
    money_spec: Callable[[], Any] = _money_spec
    # 本公司是谁：(税号, 名称) → 带 canonical_name、tax_id 的主体，不是本公司回 None。
    match_own_company: Callable[..., Any] = _registered_own_company
    canonicalize_spec_text: Callable[[Any], Any] = lambda value: str(value or "").strip()
    # 读单发货：企业负责整理原报、识别货品与批次，并给出随发货单记录的提醒。没接的企业不走按库存出货这条路。
    prepare_shipment: Callable[..., None] = _shipment_rules_missing
    close_shipment_master_data: Callable[..., Any] = _shipment_rules_missing
    shipment_invoice_conflict: Callable[..., Any] = _shipment_rules_missing
    shipment_identity_error: Callable[..., Any] = _shipment_rules_missing
    restore_shipment_batches: Callable[..., None] = _shipment_rules_missing
    shipment_outbound_conflicts: Callable[..., Any] = _shipment_rules_missing
    shipment_reported_attention: Callable[..., Any] = _shipment_rules_missing
    # 沿用单据负责方对人工更正和内核阻断的判定。
    confirmed_correction_of: Callable[..., bool] = _shipment_rules_missing
    document_violation_error: Callable[..., Any] = _shipment_rules_missing
    # 原单没写交期时，可按收单时刻补交期和依据；企业没给或收单时刻不明时沿用下单日。
    default_plan_delivery_date: Callable[[Any], tuple[date | None, str | None]] = lambda _ordered_at: (None, None)
    # 从归一的销售明细取已选的订单号、NUM 和实发量，按明细下标返回；发货挂接用原生订单行核对。
    sales_plan_lines: Callable[..., Any] = _no_plan_lines
    # 计划行在订单上记哪个货品 {"item_code", "item_name", "uom", "conversion_factor"}：要和发货单行同一个货品、单位、换算，
    # 发货单行才挂得上订单行（ERPNext 核这三样）。企业不给就按销售货品记。
    plan_entry_rate: Callable[..., Any] = _plan_entry_rate
    plan_order_item: Callable[..., Any] = _no_plan_item
    # 一条销售行在库存里是哪个货品键（不分块号的货，如片按规格）：出货价目提示按它认发货单行，必须和库存写口那条移动的
    # 货品键同一个写法（别名、家族归一由企业给）。企业不给就按销售行的规格原文。
    shipment_price: Callable[[Mapping[str, Any]], Mapping[str, Any]] = lambda _line: {}
    stock_item_key: Callable[[Mapping[str, Any]], str] = _line_spec
    # 读单开票前按买方名认出唯一正式客户、把客户号补进 payload（企业主数据的认人做法）。企业不给就只认 payload 里已有的客户号，
    # 没有客户号照样拦下。
    close_invoice_customer: Callable[..., Any] = _keep_invoice_customer
    # 临时，切换当天删：企业客户页只读适配和已确认期初参数。
    statement_layouts: tuple[dict[str, Any], ...] = ()
    # 按总数核的客户对账单（企业给读法，如客户自己的收货表）：读得出就返回 {"customer": 原生客户名, "rows": [每行
    # product、quantity_g（可开票数量）、receive_date、waybill_no、po_number…]}，读不出回 None，再按上面的版式逐笔核。
    statement_totals_sheet: Callable[..., Any] | None = None
    # 这种对账单的货品对上我方哪个货品（按原生货品名）：返回和表上同一个货品键，对不上回 None。
    statement_totals_product: Callable[[str], Any] = lambda _name: None
    statement_spec_key: Callable[[Any], str] = str
    statement_date_tolerance_days: Callable[[], Any] = lambda: 0
    # 数量金额都相同的“同一笔”可放宽到的日期差（只用来在同身份候选里挑，不放宽身份）。
    statement_twin_date_tolerance_days: Callable[[], Any] = lambda: 0
    # 销售明细里对应原生批号的字段。
    shipment_batch_field: str = "batch_no"
    # 销售行交给企业计价时的明细字段。
    shipment_items_field: str = "items"
    # 发货单说明栏允许的免运单物流要求词表（通用默认不含具体承运商名；企业配置可追加如“不走顺丰”）。
    no_waybill_requirements: tuple[str, ...] = ("自提", "别家快递", "无需快递单号")
    # 读单物流要求代码 -> 说明栏中文词表映射。
    no_waybill_requirement_labels: Mapping[str, str] = field(default_factory=lambda: {
        "pickup": "自提",
        "other_carrier": "别家快递",
    })


DEFAULT_POLICY = SalesSettlementPolicy()


def assemble_settlement_policy(registry: Any) -> SalesSettlementPolicy:
    found: list[SalesSettlementPolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, SalesSettlementPolicy):
            raise ValueError(f"sales_settlement_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if not found:
        return DEFAULT_POLICY
    if len(found) > 1:
        raise ValueError(f"sales_settlement_policy_provider_count:{len(found)}")
    missing = [item.name for item in fields(SalesSettlementPolicy) if getattr(found[0], item.name) is None]
    if missing:
        raise ValueError(f"sales_settlement_policy_slot_missing:{','.join(missing)}")
    return found[0]


_POLICY: SalesSettlementPolicy | None = None
_HOST: Any = None


def settlement_policy() -> SalesSettlementPolicy:
    global _POLICY, _HOST
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    host = installed_agent_host()
    if _POLICY is None or _HOST is not host:
        _POLICY = assemble_settlement_policy(host.registry)
        _HOST = host
    return _POLICY


__all__ = ["DEFAULT_POLICY", "SalesSettlementPolicy", "assemble_settlement_policy", "settlement_policy"]
