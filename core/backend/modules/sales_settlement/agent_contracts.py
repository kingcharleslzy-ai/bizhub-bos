"""客户回款的读单约定：读单交哪些栏位、负责方认哪些栏位。

各企业共用。要加栏位或把说明写成自己公司的叫法，用 ``AgentRecordExtension`` 加在上面，不另登记一份。
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from backend.modules.platform.agent_runtime.public import (
    MASTER_DATA_ROOT_FIELDS,
    AgentContribution,
    extend_object_schema, payment_method_field,
    record_spec,
    strict_object_schema,
)

from .native_statement import account_statement_spec
from .sales_payment_service import structure_sales_payment_payload

_TEXT = {"type": ["string", "null"]}

# 读单交正式编号（#4070，所有者 12-10 同意）：读单自己查 ERPNext 选定客户，负责方只核选定的这一家（在不在、停没停用）。
CUSTOMER_CODE_FIELD = {**_TEXT, "description": (
    "商业客户在 ERPNext 的客户档名（Customer 的 name），用 list_documents 查 Customer 选定后照抄"
    "（也可按收货电话查 Contact 的 mobile_no，再看它 links 挂的客户）；收货人、中介不是客户。认不出就写 null")}


def _enrich_owner_schema(_spec, schema):
    extend_object_schema(schema, MASTER_DATA_ROOT_FIELDS)
    # 模型按严格格式给这三栏，负责方也接收缺少它们的旧命令、待审和页面命令。
    schema["required"] = [name for name in schema.get("required") or () if name not in ("payee_name", "paid_earlier", "original")]
    return schema


def agent_contracts(*, identifier_grammar) -> AgentContribution:
    return AgentContribution(
        module_id="sales_settlement",
        owner_shape_errors=(
            ("sales_payment_existing_relation_requires_confirmation", "formal_relation_ambiguous", "amount", ()),
        ),
        deterministic_source_hashes=tuple(
            (name, sha256(Path(__file__).with_name(name).read_bytes()).hexdigest())
            for name in ("trade_ledger_apply.py", "sales_payment_service.py")
        ),
        records=(account_statement_spec(), record_spec(
            "sales_payment",
            agents=("trade-ledger-agent", "generic-reader"),
            facts=strict_object_schema({
                "business_date": _TEXT,
                "customer_name": _TEXT,
                "customer_code": CUSTOMER_CODE_FIELD,
                "payer_name": _TEXT,
                "payee_name": {**_TEXT, "description": "我方收款主体全称，照回单上的收款人写；未写明留 null"},
                "amount": {"type": ["number", "null"]},
                "currency": _TEXT,
                "payment_method": payment_method_field({**_TEXT, "enum": ["bank_transfer", "bank_acceptance", "cash", "other", "unknown", None]}),
                "reference_no": _TEXT,
                "payment_date": _TEXT,
                # 付的是哪张由读单认（和付款的 item_name 一个道理）；没说的才由账本按先后挂。客户说了付哪张、却挂到最早那张，对账就对不上（#5047）。
                "original": {**_TEXT, "description": (
                    "这笔钱付的是哪张单：只在客户说了、回单摘要或同组消息写了是哪张（送货单号、订单号、“那批某某的尾款”、装箱单上写明付本票）时填。"
                    "同一批里的那张还没有单号，写它的来源号（照 source_refs 里的写法，一张单占几条来源的写第一条）；以前记过的，在这家没收清的销售发票（Sales Invoice，docstatus=1、outstanding_amount>0，明细行带 delivery_note、sales_order）里对上唯一一张，"
                    "写它的 name；说的是还没发货的订单的定金，写那张销售订单（Sales Order）的 name；notes 写对上的依据。"
                    "没说是哪张、对不上、有几张都可能就留空，不要按金额自己挑，程序会按先后挂")},
                "paid_earlier": {"type": ["boolean", "null"], "description": (
                    "原件把这笔钱写成以前就付过的（“已预付”“此前已付”），又没写哪天到账，填 true，照常 write，不用自己停下问："
                    "这家有收款、退货的，先摆给值班台认是哪一笔，不会多记；一笔都没有的照记。"
                    "这次新付的、写明到账日的、内部对账表上的已收款、群里说的已收款，都填 null")},
                "notes": _TEXT,
            }),
            identity=("customer_name", "amount", "reference_no"),
            owner_schema_enricher=_enrich_owner_schema,
            owner_master_data=structure_sales_payment_payload,
            compiler="sales_payment",
            owner="sales_payment",
            effect="write",
            description="客户回款。",
            required=("customer_name", "amount"),
        ),),
    )
