"""客户回款的读单约定：读单交哪些栏位、负责方认哪些栏位。

各企业共用。要加栏位或把说明写成自己公司的叫法，用 ``AgentRecordExtension`` 加在上面，不另登记一份。
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from backend.modules.platform.agent_runtime.public import (
    MASTER_DATA_ROOT_FIELDS,
    AgentContribution,
    PAID_EARLIER_FIELD, extend_object_schema, PAYMENT_METHOD_FIELD,
    record_spec,
    strict_object_schema,
)
from backend.modules.platform.operations.public import INVOICE_STATUSES

from .native_statement import account_statement_spec
from .sales_settlement_service import structure_payment_party

_TEXT = {"type": ["string", "null"]}

# 读单交正式编号（#4070，所有者 12-10 同意）：读单自己查 ERPNext 选定客户，负责方只核选定的这一家（在不在、停没停用）。
CUSTOMER_CODE_FIELD = {**_TEXT, "description": (
    "商业客户在 ERPNext 的客户档名（Customer 的 name），用 list_documents 查 Customer 选定后照抄"
    "（也可按收货电话查 Contact 的 mobile_no，再看它 links 挂的客户）；收货人、中介不是客户。认不出就写 null")}

# 开出的发票对哪几张销售单由读单认（和收款的 original 一个道理）。为什么：读单早就认出来了，只写在备注里，账本看不见，一律按先后挂，十二月起八张挂错了单。
# 怎么找写在栏位说明里（12-28，#5178）：只说“去对”时，一张开了十五单的票有几遍只认出三四张就交了，剩下的按先后挂到不相干的单上；没按单号找，也没拿合计和票额比。
INVOICE_ORIGINAL_FIELD = {**_TEXT, "description": (
    "这张蓝字票开的是哪几张销售单：在这家的销售发票（Sales Invoice，docstatus=1）里找，写它们的 name，几张用“、”隔开，notes 写依据。"
    "票面、随票的明细、对账表或聊天里有单号的先按单号找：订单号、货单号找到销售单，运单号先找发货单（Delivery Note）再找明细行指着它的销售单；"
    "没有单号的拿逐行的克重、数量和金额去对。退过货、扣过重的按扣掉剩下的算。找完把这几张剩下的加起来和票额比，差得多就是还有没找到的，接着找；"
    "查不到依据的不写，差的会留着不挂、等人补，不要为了凑够票额多写。同一批里刚发的货还没有单号，留空；只有合计碰巧相等、几张都可能的也留空")}

# 开票、收票都读：票记过以后才作废、红冲的，凭它改到原来那张上（#5290）。
INVOICE_STATUS_FIELD = {**_TEXT, "enum": [*sorted(INVOICE_STATUSES), None], "description": "只写图上明示的票状态（盖着作废章、写着已红冲），没写就留空。账上这张票已经作废、红冲，图上却没写的，是早先的图：照票面交，不用问，程序不会改回正常"}


def _enrich_owner_schema(_spec, schema):
    extend_object_schema(schema, MASTER_DATA_ROOT_FIELDS)
    schema["properties"]["bank_account"] = _TEXT  # 人在待办上选的银行账户，不让读图替人填。
    # 模型按严格格式给这些栏，负责方也接收缺少它们的旧命令、待审和页面命令。
    schema["required"] = [name for name in schema.get("required") or () if name not in ("payee_name", "payee_account_no", "paid_earlier", "original")]
    return schema


def agent_contracts(*, identifier_grammar) -> AgentContribution:
    return AgentContribution(
        module_id="sales_settlement",
        deterministic_source_hashes=tuple(
            (name, sha256(Path(__file__).with_name(name).read_bytes()).hexdigest())
            for name in ("trade_ledger_apply.py", "sales_settlement_service.py")
        ),
        records=(account_statement_spec(), record_spec(
            "sales_payment",
            agents=("trade-ledger-agent", "generic-reader"),
            facts=strict_object_schema({
                "business_date": _TEXT,
                "customer_name": _TEXT,
                "customer_code": CUSTOMER_CODE_FIELD,
                "payer_name": _TEXT,
                "payee_account_no": {**_TEXT, "description": "回单我方收款账号，照抄可见部分和星号，不填付款人的账号；没写留 null"},
                "payee_name": {**_TEXT, "description": "我方收款主体全称，照回单上的收款人写；未写明留 null"},
                "amount": {"type": ["number", "null"]},
                "currency": _TEXT,
                "payment_method": PAYMENT_METHOD_FIELD,
                "reference_no": _TEXT,
                "payment_date": _TEXT,
                # 付的是哪张由读单认（和付款的 item_name 一个道理）；没说的才由账本按先后挂。客户说了付哪张、却挂到最早那张，对账就对不上（#5047）。
                "original": {**_TEXT, "description": (
                    "这笔钱付的是哪张单：只在客户说了、回单摘要或同组消息写了是哪张（送货单号、订单号、“那批某某的尾款”、装箱单上写明付本票）时填。"
                    "同一批里的那张还没有单号，写它的来源号（照 source_refs 里的写法，一张单占几条来源的写第一条）；以前记过的，在这家没收清的销售发票（Sales Invoice，docstatus=1、outstanding_amount>0，明细行带 delivery_note、sales_order）里对上唯一一张，"
                    "写它的 name；说的是还没发货的订单的定金，写那张销售订单（Sales Order）的 name；说付的是哪张发票的，写发票号码，几张用“、”隔开；notes 写对上的依据。"
                    "没说是哪张、有几张都可能就留空，不要按金额自己挑，程序会按先后挂")},
                "paid_earlier": PAID_EARLIER_FIELD,
                "notes": _TEXT,
            }),
            identity=("customer_name", "amount", "reference_no"),
            answerable_relation_fields=("bank_account",),
            owner_schema_enricher=_enrich_owner_schema,
            owner_master_data=structure_payment_party,
            compiler="sales_payment",
            owner="sales_payment",
            effect="write",
            description="客户回款。",
            required=("customer_name", "amount"),
        ),),
    )
