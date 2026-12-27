"""采购发票、付款、分摊的客户规则挂钩。

通用流程只认这里声明的口子。客户在自己的模块里交一份策略进来，经运行登记表的
``procurement_settlement.policy.<模块号>`` 能力取到；最多一家提供，没人提供时用下面的通用默认
（主数据按通用规则认、只收人民币、没有委外加工费、按库存收货和采购发票的读单规则没有就不接）。

口子是客户规则：主数据怎么认（物料、单位、写法词表）、委外加工费怎么挂、库存收货怎么记。
写入日期和付款凭证各企业同一套，不在这里。
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import date
from types import SimpleNamespace
from typing import Any, Callable

_EXTERNAL_PURCHASE_SOURCE = "external_purchase"
_DEFAULT_INVENTORY_EFFECTS = frozenset({"none", "material_inventory_inbound"})


async def _default_resolve_material_name(
    db: Any, domain: str, raw_text: str = "", *, entity_id: int | None = None, source_scope: str = "",
) -> Any:
    from backend.modules.master_data.public import entity_record, resolve

    if entity_id is not None:
        record = await entity_record(db, domain, int(entity_id))
        if record is None:
            raise ValueError(f"{domain}#{entity_id} not found")
        return SimpleNamespace(entity_id=int(record.entity_id), label=str(record.canonical_name))
    resolution = await resolve(db, domain, raw_text, context={"source_scope": source_scope})
    if not resolution.resolved or resolution.entity_id is None:
        raise ValueError(f"{domain} '{raw_text}' unresolved")
    record = await entity_record(db, domain, int(resolution.entity_id))
    label = str(record.canonical_name) if record is not None else str(raw_text).strip()
    return SimpleNamespace(entity_id=int(resolution.entity_id), label=label)


async def _default_normalize_purchase_batch_entries(
    _db: Any, payload: dict[str, Any],
) -> tuple[list[tuple[int, dict[str, Any], str, str, Any]], dict[str, Any] | None]:
    normalized_entries: list[tuple[int, dict[str, Any], str, str, Any]] = []
    for index, entry in enumerate(payload.get("entries") or [], start=1):
        if not isinstance(entry, dict):
            continue
        item_name = str(entry.get("item_name") or "").strip()
        if not item_name:
            continue
        material_source = str(entry.get("material_source") or "").strip() or _EXTERNAL_PURCHASE_SOURCE
        inventory_effect = str(entry.get("inventory_effect") or "").strip() or "none"
        if material_source != _EXTERNAL_PURCHASE_SOURCE:
            return [], {"type": "procurement_batch", "created": 0,
                        "error": "invalid_procurement_material_source", "entry_index": index}
        if inventory_effect not in _DEFAULT_INVENTORY_EFFECTS:
            return [], {"type": "procurement_batch", "created": 0,
                        "error": "invalid_procurement_inventory_effect", "entry_index": index}
        normalized_entries.append((index, entry, material_source, inventory_effect, None))
    return normalized_entries, None


async def _default_apply_purchase_stock_defaults(
    _db: Any, lines: tuple[dict[str, Any], ...] | list[dict[str, Any]],
) -> tuple[tuple[dict[str, Any], ...], dict[str, Any]]:
    return tuple(lines), {}


def _default_validate_purchase_stock_doc(_doc: Any) -> list[Any]:
    return []


def _default_purchase_batch_moves(_doc: Any) -> list[Any]:
    return []


async def _default_resolve_master_data(db: Any, domain: str, text: Any, **options: Any) -> Any:
    from backend.modules.master_data.public import resolve

    return await resolve(db, domain, text, **options)


async def _no_fee_outbounds(_db: Any, **_options: Any) -> list[Any]:
    return []


def _purchase_rules_missing(*_args: Any, **_kwargs: Any) -> Any:
    raise ValueError("procurement_settlement_purchase_rules_missing")


CAPABILITY_PREFIX = "procurement_settlement.policy."
CONTRIBUTION_SYMBOL = "procurement_settlement_policy_contribution"


@dataclass(frozen=True)
class ProcurementSettlementPolicy:
    resolve_master_data: Callable[..., Any] = _default_resolve_master_data
    unit_code: Callable[..., Any] = lambda _token: None
    # 车间写法里的内包装、外包装单位词表：() → (内包装词, 外包装词)。
    unit_word_lists: Callable[[], tuple[tuple[str, ...], tuple[str, ...]]] = lambda: ((), ())
    # 委外加工费挂委外单：每类委外单据一份（``subcontract_fees.SubcontractFeePolicy``），没有就给空元组。
    subcontract_fees: tuple[Any, ...] = ()

    # 读单企业规则。通用写口仍负责原生单据、挂接和同源重送。
    structure_invoice: Callable[..., Any] = _purchase_rules_missing
    payment_currencies: tuple[str, ...] = ("CNY",)
    cash_payment_note: str = "现金已付"
    # 原件没写付款方式的付款要不要停下来问；不问的付款方式留空照记，备注写明没核实。
    ask_unstated_payment_method: bool = True
    # 两笔付款日子差几天以内，要核是不是同一笔。
    payment_duplicate_window_days: int = 3
    subcontract_fee_link_start_date: date = date.min
    fee_outbounds: Callable[..., Any] = _no_fee_outbounds
    fee_agreement: Callable[..., Any] = _purchase_rules_missing
    purchase_stock_weights: Callable[..., Any] = _purchase_rules_missing
    prepare_purchase_stock: Callable[..., Any] = _purchase_rules_missing
    purchase_stock_result: Callable[..., dict[str, Any]] = _purchase_rules_missing
    receipt_item_mismatch_message: str = "所选收货行和这行的货品、数量或单位对不上，请核对"
    receipt_match_description: str = "供应方、货品和数量"

    # 采购单据 Owner 的企业库存/主数据扩展挂钩：默认保持纯通用行为，企业按需注入专属库存口径。
    resolve_material_name: Callable[..., Any] = _default_resolve_material_name
    normalize_purchase_batch_entries: Callable[..., Any] = _default_normalize_purchase_batch_entries
    apply_purchase_stock_defaults: Callable[..., Any] = _default_apply_purchase_stock_defaults
    validate_purchase_stock_doc: Callable[..., Any] = _default_validate_purchase_stock_doc
    purchase_batch_moves: Callable[..., Any] = _default_purchase_batch_moves
    purchase_batch_item_kinds: frozenset[str] = frozenset()


DEFAULT_POLICY = ProcurementSettlementPolicy()


def assemble_procurement_settlement_policy(registry: Any) -> ProcurementSettlementPolicy:
    found: list[ProcurementSettlementPolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, ProcurementSettlementPolicy):
            raise ValueError(f"procurement_settlement_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if not found:
        return DEFAULT_POLICY
    if len(found) > 1:
        raise ValueError(f"procurement_settlement_policy_provider_count:{len(found)}")
    missing = [item.name for item in fields(ProcurementSettlementPolicy) if getattr(found[0], item.name) is None]
    if missing:
        raise ValueError(f"procurement_settlement_policy_slot_missing:{','.join(missing)}")
    return found[0]


_POLICY: ProcurementSettlementPolicy | None = None
_HOST: Any = None


def procurement_settlement_policy() -> ProcurementSettlementPolicy:
    global _POLICY, _HOST
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    host = installed_agent_host()
    if _POLICY is None or _HOST is not host:
        _POLICY = assemble_procurement_settlement_policy(host.registry)
        _HOST = host
    return _POLICY


__all__ = [
    "DEFAULT_POLICY",
    "ProcurementSettlementPolicy",
    "assemble_procurement_settlement_policy",
    "procurement_settlement_policy",
]
