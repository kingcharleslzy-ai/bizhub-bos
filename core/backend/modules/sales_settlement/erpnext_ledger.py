"""销售的钱只记 ERPNext；复用采购的来源身份、一次请求、作废重开和收款末尾重挂。"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Mapping

from backend.modules.platform.operations.public import (
    ErpClient as ErpClient,
    LedgerUnavailable as LedgerUnavailable,
    erpnext_token as erpnext_token,
    LedgerError as LedgerError,
    _server_message as _server_message,
    _TRANSIENT_STATUS as _TRANSIENT_STATUS,
    digest as digest,
    base_key as base_key,
    identity_of as raw_identity_of,
    legacy_row_of,
    source_key_patterns,
    entity_dimension as entity_dimension,
    entity_of as entity_of,
)

logger = logging.getLogger(__name__)

FORMAL_PREFIX = "bos"
UNSPECIFIED_ENTITY = "未指明主体"
_ZERO = Decimal("0.00")


def _source_identity(row: Mapping[str, Any]) -> str:
    return identity_of(row.get("bizhub_source_key") or "")


# ------------------------------------------------------------------ 配置和连接


@dataclass(frozen=True)
class LedgerConfig:
    base_url: str
    site: str
    token: str = field(repr=False)
    company: str
    income_account: str
    bank_account: str
    marker: str
    tax_account: str = ""


def ledger_config() -> LedgerConfig:
    import os

    from backend.config import settings

    if settings.generic_runtime:
        # 通用版一家公司只连一个账本，收款和付款、库存用同一份连接，不另配一套，也就不用拿标记核对连的是哪个站。
        if not ((token := erpnext_token()) and settings.erpnext_base_url and settings.erpnext_company):
            raise LedgerUnavailable("账本没配置：ERPNEXT_BASE_URL／ERPNEXT_API_TOKEN／ERPNEXT_COMPANY")
        return LedgerConfig(settings.erpnext_base_url.rstrip("/"), str(settings.erpnext_site or "").strip(), token,
                            settings.erpnext_company, "", str(settings.erpnext_bank_account or "").strip(), marker="")
    values = {key: os.environ.get("ERPNEXT_SALES_" + key, "").strip()
              for key in ("BASE_URL", "SITE", "API_TOKEN", "COMPANY", "MARKER")}
    values["API_TOKEN"] = erpnext_token(values["API_TOKEN"])
    if not all(values.values()):
        raise LedgerUnavailable("销售应收账本没配置：ERPNEXT_SALES_BASE_URL／SITE／API_TOKEN／COMPANY／MARKER")
    return LedgerConfig(values["BASE_URL"].rstrip("/"), values["SITE"], values["API_TOKEN"], values["COMPANY"],
                        os.environ.get("ERPNEXT_SALES_INCOME_ACCOUNT", "").strip(),
                        os.environ.get("ERPNEXT_SALES_BANK_ACCOUNT", "").strip(), values["MARKER"],
                        tax_account=os.environ.get("ERPNEXT_SALES_TAX_ACCOUNT", "").strip())


# ------------------------------------------------------------------ 来源键


def payment_identity(source_kind: str, source_ref: str) -> str:
    from backend.kernel.runtime.public import source_document_ref

    return source_document_ref("sales_payment", source_kind, source_ref)


_LEGACY_TABLES = (("orders", "sales_orders"), ("payments", "sales_payments"),
                  ("tax_invoices", "tax_invoices"), ("bank", "bank_transactions"))
# 整库搬迁按老行写、销售账本按老行认回的表：上面几张，加上按消息一条一张写的下单群订单（``wechat_messages``，
# 见 :func:`.plan_orders.source_order_identity`）。
_MIGRATED_ROW_TABLES = frozenset({table for _kind, table in _LEGACY_TABLES} | {"wechat_messages"})


def identity_of(source_key: str) -> str:
    """销售单据的身份：老写法 ``bizhub:sales:<类>:<号>`` 和整库搬迁写的 ``opening:<老表>[_receivable…]:<号>``
    都认回同一条老行引用，按老行查单两种都查得到。"""
    from backend.kernel.runtime.public import legacy_row_ref

    if (legacy := legacy_row_of(source_key)) is not None and legacy[0] in _MIGRATED_ROW_TABLES:
        return legacy_row_ref(*legacy)
    identity = raw_identity_of(source_key)
    for kind, table in _LEGACY_TABLES:
        prefix = f"bizhub:sales:{kind}:"
        if identity.startswith(prefix):
            return legacy_row_ref(table, int(identity[len(prefix):]))
    return identity


def source_identity(identity: str) -> str:
    for table, kind in (("sales_orders", "orders"), ("sales_payments", "payments"),
                        ("tax_invoices", "tax_invoices"), ("bank_transactions", "bank")):
        if identity.startswith(f"bizhub:{table}:"):
            return f"bizhub:sales:{kind}:{identity.rsplit(':', 1)[1]}"
    return identity


def item_code(item_name: str, unit: str) -> tuple[str, str]:
    # 和销售照抄货品编码相同，已有货品不再建第二套。
    from backend.modules.platform.operations.public import fingerprint
    name = " ".join(str(item_name or "未标货品").split())
    return "BH-S-" + fingerprint({"name": name, "uom": unit, "is_stock_item": True}), name


@dataclass(frozen=True)
class LedgerRef:
    doctype: str
    name: str
    source_key: str
    identity: str

    def to_json(self) -> list[str]:
        return [self.doctype, self.name, self.source_key, self.identity]


# ------------------------------------------------------------------ 账本


class Ledger:
    def __init__(self, client: ErpClient, config: LedgerConfig):
        self.erp = client
        self.config = config
        self._accounts: dict[str, str] | None = None
        self._masters: dict[str, set[str]] = {}

    @classmethod
    def open(cls) -> "Ledger":
        config = ledger_config()
        return cls(ErpClient.for_books(config), config)

    async def close(self) -> None:
        await self.erp.close()

    async def _read_index(self, doctype: str, **kwargs: Any) -> dict[Any, list[dict[str, Any]]] | None:
        """只读范围里走共用的账本只读副本（分好组的结果）；不在只读范围或连接不支持时返回 None，照旧逐个问。"""
        reader = getattr(self.erp, "read_index", None)
        return await reader(doctype, **kwargs) if reader is not None else None

    # ---------------------------------------------------------- 科目和主数据（往来方、物料仍归咱们写，这里照抄过去）

    async def accounts(self) -> dict[str, str]:
        if self._accounts is None:
            company = await self.erp.get("Company", self.config.company)
            self._accounts = {
                "receivable": company.get("default_receivable_account") or "",
                "bank": self.config.bank_account or company.get("default_bank_account") or "",
                "income": self.config.income_account or company.get("default_income_account") or "",
            }
        return self._accounts

    async def _have(self, doctype: str, name: str) -> bool:
        known = self._masters.setdefault(doctype, set())
        if name in known:
            return True
        if await self.erp.list(doctype, fields=["name"], filters=[["name", "=", name]]):
            known.add(name)
            return True
        return False

    async def _first_leaf_group(self, doctype: str) -> str:
        return (await self.erp.list(doctype, fields=["name"], filters=[["is_group", "=", 0]]))[0]["name"]

    async def _new_customer_placement(self) -> tuple[str, str]:
        """新客户放哪个客户组、哪个区域：用销售设置里的默认客户组、默认区域（原生），没填才照旧取第一个叶子。
        客户组也表示客户的结算口径（如按验收定价），不能让新客户按排序落进别的组。"""
        async def default(field: str) -> str:
            return await self.erp.read_method("frappe.client.get_single_value", doctype="Selling Settings", field=field)

        return (await default("customer_group") or await self._first_leaf_group("Customer Group"),
                await default("territory") or await self._first_leaf_group("Territory"))

    # ---------------------------------------------------------- 认单

    async def current(self, doctype: str, identity: str) -> dict[str, Any] | None:
        """这个身份当前有效（已提交）的那张单；没有返回 None。"""

        index = await self._read_index(doctype, fields=["name", "bizhub_source_key", "docstatus"],
                                          filters=[["docstatus", "=", 1]], key=_source_identity, name="sales_identity")
        if index is not None:
            # 只读范围：这类单的有效单走共用的账本只读副本，按身份分好组（与下面逐个模糊查询认的是同一批单）
            rows = list({row["name"]: row for row in index.get(identity, ()) if row.get("bizhub_source_key")}.values())
            if len(rows) > 1:
                raise LedgerError(f"{identity} 在账本里有 {len(rows)} 张有效单，先查清")
            return dict(rows[0]) if rows else None
        # 新写法、旧写法、整库搬迁写的来源键一次任一命中（模糊查询会多查到，下面按身份核对、按单号去重）。
        patterns = {*source_key_patterns(identity), *source_key_patterns(source_identity(identity))}
        rows = await self.erp.list(doctype, fields=["name", "bizhub_source_key", "docstatus"], filters=[["docstatus", "=", 1]],
                                   or_filters=[["bizhub_source_key", "like", pattern] for pattern in sorted(patterns)])
        rows = list({row["name"]: row for row in rows if identity_of(row["bizhub_source_key"]) == identity}.values())
        if len(rows) > 1:
            raise LedgerError(f"{identity} 在账本里有 {len(rows)} 张有效单，先查清")
        return rows[0] if rows else None

    async def _fresh_key(self, doctype: str, key: str) -> str:
        taken = {row["bizhub_source_key"] for row in await self.erp.list(
            doctype, fields=["bizhub_source_key"], filters=[["bizhub_source_key", "like", f"{key}%"]])}
        if key not in taken:
            return key
        n = 1
        while f"{key}~{n}" in taken:
            n += 1
        return f"{key}~{n}"

    async def _run(self, actions: list[dict[str, Any]]) -> dict[str, str]:
        """把这一串动作一次交给它（在“只预览”里就只算不存），返回 新单的引用名 → 单号。"""

        from backend.kernel.runtime.public import is_preview_only

        if not actions:
            return {}
        if self.config.marker and (await self.erp.get("Payer Entity", self.config.marker)).get("name") != self.config.marker:
            raise LedgerError("销售站点标记不可读，停止")
        result = await self.erp.apply(actions, preview=is_preview_only())
        return dict(result.get("created") or {})

    # ---------------------------------------------------------- 主数据：缺的随同一次请求补上（预览时也不真建）

    async def customer_actions(self, customer: str) -> list[dict[str, Any]]:
        """缺客户就建：销售单、发货单、收款凡引用客户的写入都用这一处，排在同一请求里引用它的单据前面。

        客户按往来方现在的正式名认（发货单、销售单引用的就是它）。全量历史站上客户由主档入口先建好，
        这里只会认到已有；不带编号新建会被扩展包拒。"""
        if not customer or await self._have("Customer", customer):
            return []
        group, territory = await self._new_customer_placement()
        return [{"op": "ensure", "doctype": "Customer", "name": customer, "doc": {
            "customer_name": customer, "customer_type": "Company", "customer_group": group, "territory": territory}}]

    async def settles_in_cash(self, customer: str) -> bool:
        """客户档勾了“现结”：出货当单收款，收的一律是现金。新客户还没有档案，回否。"""
        rows = await self.erp.list("Customer", fields=["bizhub_cash_settlement"], filters=[["name", "=", customer]])
        return any(int(row.get("bizhub_cash_settlement") or 0) for row in rows)

    async def customer_unbilled(self, customer: str, as_of: date) -> dict[str, Decimal]:
        """扩展包“按总数对账”报表：这家客户截到这天每个货品还剩多少没开票 {货品名: 数量}。"""

        message = await self.erp.call("frappe.desk.query_report.run", report_name="Customer Totals Reconciliation",
                                      filters={"customer": customer, "as_of_date": as_of.isoformat()},
                                      ignore_prepared_report=True)
        if not isinstance(message, dict) or not isinstance(message.get("result"), list):
            raise LedgerUnavailable("账本返回不完整：按总数对账")
        return {str(row["item_name"]): Decimal(str(row.get("remaining_qty") or 0))
                for row in message["result"] if isinstance(row, dict) and row.get("item_code")}


__all__ = [
    "ErpClient", "Ledger", "LedgerConfig", "LedgerError", "LedgerRef", "LedgerUnavailable",
    "UNSPECIFIED_ENTITY", "base_key", "digest", "identity_of", "item_code", "ledger_config",
    "payment_identity",
]
