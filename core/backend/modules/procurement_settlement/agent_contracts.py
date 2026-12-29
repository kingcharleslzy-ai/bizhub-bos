"""对外付款凭证的读单约定：读单交哪些栏位、负责方认哪些栏位，以及编译时怎么核凭据。

各企业共用。要加栏位或把说明写成自己公司的叫法，用 ``AgentRecordExtension`` 加在上面，不另登记一份。
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from backend.modules.platform.agent_runtime.public import (
    MASTER_DATA_ROOT_FIELDS,
    AgentContribution,
    CompilerPolicyContribution,
    OwnerPolicy,
    SemanticCompilePolicy,
    TypedCompilePolicy,
    PAID_EARLIER_FIELD, extend_object_schema, payment_method_field,
    record_spec,
    strict_object_schema,
)

from .native_invoices import EXPENSE_ACCOUNT_FIELD, invoice_record_specs
from .payment_evidence import (
    payment_evidence_fields,
    payment_uncertainties_without_purchase_questions,
    structure_payment_evidence,
)
from .trade_ledger_apply import (
    apply_procurement_payment_evidence_payload,
    preview_procurement_payment_evidence_payload,
)

_TEXT = {"type": ["string", "null"]}

# 读单自己查 ERPNext 选定供应商，把正式档名交下来；负责方按这一张核对在不在、停没停，不再拿原文另认。
# 为什么：模型查到的对象原来被丢、后面再按叫法重认，认错过多次（#4070，所有者 12-10 同意“读单交正式编号、负责方只核不猜”）。
SUPPLIER_CODE_FIELD = {**_TEXT, "description": (
    '供应商在 ERPNext 的档名（Supplier 的 name），用 list_documents 查 Supplier 选定后照抄（可按 supplier_name、'
    '叫法子表 [["BizHub Alias","alias","like","%叫法%"]] 查）；水电、快递这类没建档的、认不出唯一一家的写 null')}


def _enrich_owner_schema(_spec, schema):
    extend_object_schema(schema, {
        **MASTER_DATA_ROOT_FIELDS, "procurement_id": {"type": ["integer", "null"]},
        "purchase_line_ref": _TEXT, "evidence_kind": _TEXT, "quantity": {"type": ["number", "null"]}, "unit": _TEXT,
    })
    # 负责方也接收没有这几栏、或还带着老栏的旧命令、待审和页面命令。
    schema["required"] = [name for name in schema.get("required") or () if name not in ("expense_account", "original", "paid_earlier")]
    return schema


def agent_contracts(*, identifier_grammar) -> AgentContribution:
    from backend.modules.trade_core.public import structure_movement_party

    return AgentContribution(
        module_id="procurement_settlement",
        owner_shape_errors=(
            ("procurement_payment_existing_relation_requires_confirmation", "formal_relation_ambiguous", "amount", ()),
        ),
        deterministic_source_hashes=tuple(
            (name, sha256(Path(__file__).with_name(name).read_bytes()).hexdigest())
            for name in ("trade_ledger_apply.py", "payment_evidence.py")
        ),
        records=(*invoice_record_specs(structure_movement_party), record_spec(
            "procurement_payment_evidence",
            agents=("trade-ledger-agent", "generic-reader"),
            facts=strict_object_schema({
                "business_date": _TEXT,
                "payer_name": {**_TEXT, "description": "付款人：银行付款看回单原图上的付款人，不从群名、默认公司或收款人反推；现金付款可看唯一对上的采购合同的需方"},
                "paid_on_behalf_of": {**_TEXT, "description": "只在人工答复明确是个人代付时填本方公司全称；读图时一律留空"},
                "supplier_name": {**_TEXT, "description": "回单上收款人的全称照写；付款摘要里的批号、物料只是摘要"},
                "supplier_code": SUPPLIER_CODE_FIELD,
                "item_name": {**_TEXT, "description": "这笔钱买的是什么：回单摘要、同组消息写了就照写，没写留空"},
                # 付的是哪张由读单认，跟收款的 original 一个说法；说不出的才由账本按先后挂（所有者 11-19）。为什么：12-10 #4083 一笔尾款、
                # 12-10 昌昊 2,000 元（同一批里就带着合同，#5041）都被按先后挂到了旧应付上；原来靠货品、数量去猜，漏填一个数就猜不出。
                "original": {**_TEXT, "description": (
                    "这笔钱付的是哪张单：群里说了、回单摘要或同组消息写了是哪张，或者同一批来源里就带着那张合同、送货单时填。"
                    "同一批里的那张还没有单号，写它的来源号（照 source_refs 里的写法，一张单占几条来源的写第一条）；以前记过的，"
                    "在这家没付清的采购发票（Purchase Invoice，docstatus=1、outstanding_amount>0）里按货品、“尾款”“首付”这些说法对上唯一一张，写它的 name；"
                    "说的是还没开应付的订单的定金，写那张采购订单（Purchase Order）的 name；notes 写对上的依据。"
                    "没说是哪张、对不上、有几张都可能就留空，不要只凭金额自己挑，程序会按先后挂")},
                "amount": {"type": ["number", "null"]},
                "currency": {**_TEXT, "description": "人民币、RMB、人民币元或 ¥ 都写 CNY；回单没写币种按 CNY，明确写了外币才照写"},
                "reference_no": {**_TEXT, "description": "银行回单上的流水号；现金付款留空"},
                "payment_date": _TEXT,
                "payment_method": payment_method_field({
                    **_TEXT, "enum": ["bank_transfer", "bank_acceptance", "cash", "other", "unknown", None],
                    "description": "银行回单写 bank_transfer；明确已付的现金写 cash（流水号空，不要发票）；只说现金结算或没开票不算已付款"}),
                "paid_earlier": PAID_EARLIER_FIELD,
                "notes": _TEXT,
                "business_classification": {
                    **_TEXT, "enum": ["ordinary_procurement", "expense", "unknown", None],
                    "description": "实际采购货款写 ordinary_procurement；写明了是房租、水电、快递、油费、维修这类经营费用的写 expense，没有发票也当时记成费用；"
                                   "收款的是分公司，先查总公司名下有没有一张同样金额、还没付的账单（Purchase Invoice）：有就写 unknown，notes 写上是哪张，不然费用记两遍，没有或金额对不上照写 expense；"
                                   "看不出是货还是费用的（如“网上购物”）写 unknown，照样记这笔付款，先挂预付，发票来了再定，不用停下来问"},
                "expense_account": EXPENSE_ACCOUNT_FIELD,
            }),
            identity=("supplier_name", "amount", "reference_no"),
            owner_schema_enricher=_enrich_owner_schema,
            owner_master_data=structure_payment_evidence,
            compiler="procurement_payment",
            owner="procurement_payment_evidence",
            effect="write",
            description="对外付款凭证；先区分采购付款与经营费用。",
            required=("payer_name", "supplier_name", "amount", "currency", "reference_no"),
        ),),
    )


def compiler_policy_contribution() -> CompilerPolicyContribution:
    return CompilerPolicyContribution(
        module_id="procurement_settlement",
        typed=TypedCompilePolicy(procurement_payment_evidence_fields=payment_evidence_fields),
        semantic=SemanticCompilePolicy(
            _procurement_payment_uncertainties_without_purchase_relation_questions=(
                payment_uncertainties_without_purchase_questions
            ),
        ),
        owner=OwnerPolicy(
            apply_procurement_payment_evidence_payload=apply_procurement_payment_evidence_payload,
            preview_procurement_payment_evidence_payload=preview_procurement_payment_evidence_payload,
        ),
    )
