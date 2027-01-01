"""Customer-neutral observation contracts shared by module contributions."""

from __future__ import annotations

from copy import deepcopy

from dataclasses import dataclass

from typing import Any, Awaitable, Callable, Iterable, Literal


AgentName = str



CONTEXT_CAPABILITIES = (
    "resolve_master_data_candidates",
    "fetch_source_evidence",
    "find_formal_relation_candidates",
    "find_owner_linkage_candidates",
)


def _nullable(kind: str, *, enum: Iterable[Any] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": [kind, "null"]}
    if enum is not None:
        schema["enum"] = [*enum, None]
    return schema


def _strict_object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
    }


def _array(item_schema: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": item_schema}


# 认主档那一步写回单据根上的编号和正式名称；模型不填，负责方按这份放行。
MASTER_DATA_ROOT_FIELDS: dict[str, dict[str, Any]] = {
    **{name: _nullable("integer") for name in (
        "customer_party_id", "supplier_party_id", "material_item_id", "quantity_unit_id", "product_id", "product_spec_id",
    )},
    **{name: _nullable("string") for name in (
        "customer_canonical_name", "supplier_canonical_name", "material_canonical_name", "material_resolution_status",
        "quantity_unit_code", "product_spec_family_key", "order_kind", "treatment_state", "quality_state",
        "logistics_requirement", "master_data_status", "settlement_routing_status",
    )},
    "product_spec_ids": _array({"type": "integer"}),
    "product_spec_family_keys": _array({"type": "string"}),
}


@dataclass(frozen=True)
class ReviewPartitionContract:
    """按某个分区字段把一张整单的待审拆开：键名和口径由登记方声明。

    The runtime only reads the declared storage keys and calls the declared
    hooks, so partition field names, labels and payload shapes stay with the
    contributing module.  The keys are storage-protocol names: already
    persisted decisions, executions and run payloads keep reading exactly as
    before.
    """

    scope_evidence_key: str
    result_key: str
    results_key: str
    rejection_result_key: str
    supersede_reason_code: str
    # 本次执行的分区结果行（挂在待审/执行负载上）；不是分区执行时返回 None。
    execution_result: Callable[..., dict[str, Any] | None]
    # 待审收回时交给登记方补充口径的结果行（如补充所属品类）。
    reconcile_row: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]
    # 整单待审被分区结果取代时的中文说明；不适用返回 None。
    whole_sheet_note: Callable[[dict[str, Any], tuple[dict[str, Any], ...]], str | None]
    # 执行期分区拒绝结果映射成 Owner 风险；不适用返回 None。
    apply_rejection_risk: Callable[..., dict[str, Any] | None]


@dataclass(frozen=True)
class RuntimeRecordSpec:
    record_type: str
    agents: tuple[AgentName, ...]
    facts_schema: dict[str, Any]
    identity_fields: tuple[str, ...]
    required_fact_paths: tuple[str, ...]
    context_capabilities: tuple[str, ...]
    required_context_agents: tuple[AgentName, ...]
    compiler_key: str
    owner_record_type: str | None
    effect: Literal["write", "context", "ignore"]
    review_risks: tuple[str, ...]
    prompt_description_zh: str
    owner_preview: str | None
    owner_writer: str | None
    owner_readback: str | None
    review_projector: str
    owner_schema_enricher: Callable[[Any, dict[str, Any]], dict[str, Any]] | None = None
    # 预览和写入前认往来方等主档：(db, payload=, source_scope=) → 补好主档编号的 payload，认不出报 TradeMasterDataError。
    owner_master_data: Callable[..., Awaitable[dict[str, Any]]] | None = None
    owner_case_context_reader: Callable[..., Any] | None = None
    owner_answer_basis_required: Callable[[dict[str, Any]], bool] | None = None
    owner_review_identity_matches: Callable[[Any, dict[str, Any], dict[str, Any]], Awaitable[bool]] | None = None
    owner_source_change_review: Callable[[Any, dict[str, Any], dict[str, Any]], Awaitable[list[dict[str, Any]] | None]] | None = None
    owner_review_risk_matches: Callable[..., bool] | None = None
    answerable_relation_fields: tuple[str, ...] = ()
    # 按分区拆待审的登记：分区字段、口径和存储键名由登记方声明。
    review_partition: ReviewPartitionContract | None = None
    canonical_owner: str | None = None
    # 负责方命令的语义版本：登记方声明（如 2），通用管线照登记写进命令和命令契约，不按编译键列名单。
    owner_semantic_version: int | None = None
    # 这种单以前叫过的名字，由企业在 ``AgentRecordExtension`` 里登记。
    formerly: tuple[str, ...] = ()
    # 读单用共用货单及其栏名。域内命令和旧决定的键保持原样，以免把重送当作新来源。
    movement: tuple[str, dict[str, str]] | None = None

    @property
    def is_movement(self) -> bool:
        return bool(self.movement) or self.owner_schema_enricher is _movement_owner_schema

    @property
    def owner(self) -> str | None:
        return self.canonical_owner

    def fingerprint_payload(self) -> dict[str, Any]:
        return {
            "record_type": self.record_type,
            **({"movement": self.movement} if self.movement else {}),
            "agents": list(self.agents),
            "facts_schema": self.facts_schema,
            "identity_fields": list(self.identity_fields),
            "required_fact_paths": list(self.required_fact_paths),
            "context_capabilities": list(self.context_capabilities),
            "required_context_agents": list(self.required_context_agents),
            "compiler_key": self.compiler_key,
            "owner_record_type": self.owner_record_type,
            "owner": self.owner,
            "effect": self.effect,
            "review_risks": list(self.review_risks),
            "prompt_description_zh": self.prompt_description_zh,
            "owner_preview": self.owner_preview,
            "owner_writer": self.owner_writer,
            "owner_readback": self.owner_readback,
            "review_projector": self.review_projector,
            "answerable_relation_fields": list(self.answerable_relation_fields),
            "owner_case_context_reader": (
                f"{self.owner_case_context_reader.__module__}:{self.owner_case_context_reader.__qualname__}"
                if self.owner_case_context_reader is not None else None
            ),
            "owner_answer_basis_required": (
                f"{self.owner_answer_basis_required.__module__}:{self.owner_answer_basis_required.__qualname__}"
                if self.owner_answer_basis_required is not None else None
            ),
            "owner_review_identity_matches": (
                f"{self.owner_review_identity_matches.__module__}:{self.owner_review_identity_matches.__qualname__}"
                if self.owner_review_identity_matches is not None else None
            ),
            "owner_source_change_review": (
                f"{self.owner_source_change_review.__module__}:{self.owner_source_change_review.__qualname__}"
                if self.owner_source_change_review is not None else None
            ),
            "owner_review_risk_matches": (
                f"{self.owner_review_risk_matches.__module__}:{self.owner_review_risk_matches.__qualname__}"
                if self.owner_review_risk_matches is not None else None
            ),
            **{
                name: f"{hook.__module__}:{hook.__qualname__}"
                for name, hook in (
                )
                if hook is not None
            },
            "review_partition": (
                {
                    "scope_evidence_key": partition.scope_evidence_key,
                    "result_key": partition.result_key,
                    "results_key": partition.results_key,
                    "rejection_result_key": partition.rejection_result_key,
                    "supersede_reason_code": partition.supersede_reason_code,
                    **{
                        name: f"{hook.__module__}:{hook.__qualname__}"
                        for name, hook in (
                            ("execution_result", partition.execution_result),
                            ("reconcile_row", partition.reconcile_row),
                            ("whole_sheet_note", partition.whole_sheet_note),
                            ("apply_rejection_risk", partition.apply_rejection_risk),
                        )
                    },
                }
                if (partition := self.review_partition) is not None
                else None
            ),
        }


SOURCE_RISKS = (
    "visual_value_unreadable",
    "visual_value_conflict",
    "source_text_conflict",
    "source_required_field_missing",
)


RELATION_RISKS = (
    "master_data_ambiguous",
    "formal_relation_ambiguous",
    # Server-only: relation-first v1 raises one pick-one Review when formal
    # identifiers match several formal records.
    "formal_relation_multiple_matches",
    # Server-only: the counterparty's formal identity does not fit the record type.
    "party_role_record_type_mismatch",
)


OWNER_RISKS = (
    "owner_lifecycle_conflict",
    "duplicate_identity_conflict",
    "business_direction_conflict",
    "numeric_closure_failed",
    "formal_state_conflict",
    # Server-only: this record type is set to wait for one human click before writing.
    "confirm_before_write",
)


WRITE_RISKS = SOURCE_RISKS + RELATION_RISKS + OWNER_RISKS


def _spec(
    record_type: str,
    *,
    agents: tuple[AgentName, ...],
    facts: dict[str, Any],
    identity: tuple[str, ...],
    compiler: str,
    owner: str | None,
    effect: Literal["write", "context", "ignore"],
    description: str,
    context: tuple[str, ...] = CONTEXT_CAPABILITIES,
    required_context: tuple[AgentName, ...] = (),
    risks: tuple[str, ...] | None = None,
    required: tuple[str, ...] = (),
    owner_schema_enricher: Callable[[Any, dict[str, Any]], dict[str, Any]] | None = None,
    owner_master_data: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    owner_case_context_reader: Callable[..., Any] | None = None,
    owner_answer_basis_required: Callable[[dict[str, Any]], bool] | None = None,
    owner_review_identity_matches: Callable[[Any, dict[str, Any], dict[str, Any]], Awaitable[bool]] | None = None,
    owner_source_change_review: Callable[[Any, dict[str, Any], dict[str, Any]], Awaitable[list[dict[str, Any]] | None]] | None = None,
    owner_review_risk_matches: Callable[..., bool] | None = None,
    answerable_relation_fields: tuple[str, ...] = (),
    review_partition: ReviewPartitionContract | None = None,
    owner_semantic_version: int | None = None,
    movement: tuple[str, dict[str, str]] | None = None,
) -> RuntimeRecordSpec:
    owner_preview = (
        "backend/modules/platform/agent_runtime/business_agent_owner.py:preview_owner_command"
        if owner is not None
        else None
    )
    owner_writer = (
        "backend/modules/platform/agent_runtime/business_agent_owner.py:apply_owner_command"
        if owner is not None
        else None
    )
    owner_readback = (
        "backend/modules/platform/agent_runtime/business_agent_owner.py:readback_owner_apply"
        if owner is not None
        else None
    )
    return RuntimeRecordSpec(
        record_type=record_type,
        movement=(movement[0], {"entries": "lines", "quantity": "qty", "unit": "uom", "unit_price": "rate", **movement[1]}) if movement else None,
        owner_schema_enricher=owner_schema_enricher,
        owner_master_data=owner_master_data,
        owner_case_context_reader=owner_case_context_reader,
        owner_answer_basis_required=owner_answer_basis_required,
        owner_review_identity_matches=owner_review_identity_matches,
        owner_source_change_review=owner_source_change_review,
        owner_review_risk_matches=owner_review_risk_matches,
        answerable_relation_fields=answerable_relation_fields,
        review_partition=review_partition,
        owner_semantic_version=owner_semantic_version,
        agents=agents,
        facts_schema=facts,
        identity_fields=identity,
        required_fact_paths=required,
        context_capabilities=context,
        required_context_agents=required_context,
        compiler_key=compiler,
        owner_record_type=owner,
        effect=effect,
        review_risks=risks if risks is not None else (WRITE_RISKS if effect == "write" else SOURCE_RISKS),
        prompt_description_zh=description,
        owner_preview=owner_preview,
        owner_writer=owner_writer,
        owner_readback=owner_readback,
        review_projector=(
            "backend/modules/platform/agent_runtime/business_agent_review_v2_service.py:"
            "project_business_agent_review_v2"
        ),
    )



def _movement_owner_schema(_spec, schema):
    """认往来方那一步写回的编号，和人在卡上点的那几样（建档并记的勾、每行实际多少钱、这批货先记过的应付、先扣过钱的红字是哪张）；模型看不到。"""
    _extend_schema_object(schema, MASTER_DATA_ROOT_FIELDS)
    _extend_schema_array_items(schema, "lines", {"new_item": _nullable("boolean"), "actual_amount": _nullable("number")})
    if _spec.record_type == "delivery":
        _extend_schema_object(schema, {"bank_account": _nullable("string")})
    if _spec.record_type in ("purchase_receipt", "purchase_order"):
        _extend_schema_object(schema, {"tax_category": _nullable("string")})
    if _spec.record_type in ("purchase_receipt", "sales_return"):
        _extend_schema_object(schema, {"billed": _nullable("string")})
    return schema


_TEXT, _NUMBER, _DAY = {"type": ["string", "null"]}, {"type": ["number", "null"]}, "写成 YYYY-MM-DD；没写留空，不要自己推"
# 发货、收货、订单、退货、折让各自另有的栏；共有的几栏在 ``movement_record_specs``。
_MOVEMENT_FIELDS = {
    "tracking_no": {**_TEXT, "description": "原件上有快递单号才填"},
    "due_date": {**_TEXT, "description": f"交期，{_DAY}"},
    "action": {"type": "string", "enum": ["new", "change", "cancel"],
               "description": "new 新订单；change 改已有的订单（改数量、单价、交期，加一样，去掉一样）；cancel 整张不要了"},
    "goods_received": {**_TEXT, "enum": ["yes", "damaged", "no", None],
                       "description": "退的货到我们手上了没有：到了 yes，没提坏就算好的；到了、写明坏了或不能再卖 damaged；还没到 no。看不出到没到，或提了有毛病、说不准还能不能卖，留空"},
    "not_receipt": {**_TEXT, "enum": ["return_to_supplier", "subcontract", None],
                    "description": "是收货就留空。我们退给供应商的货写 return_to_supplier；我们出料、送出去给别家加工的货写 subcontract，加工费只有给这家加工方开过委外采购订单的才写；师傅、临时工来干活的工钱不是，留空"},
    "allowance_total": {**_NUMBER, "description": "整单一共少收多少钱；按件让的留空，写在行里"},
    "received_amount": {**_NUMBER, "description": "这张单上的货或活，当场收了多少钱；填了就别另交收款。赊着、月结留空；以前付的定金也留空，另交一条收款"},
    "paid_by": {**_TEXT, "description": "自己人先掏钱买的（“小陈垫的”），写垫钱的是谁；自己说“我垫的”就写发消息的人。公司付的、赊着的、没说的留空"},
    "reference_no": {**_TEXT, "description": "当场收的那笔钱的转账流水号；没写留空"},
    "paper_total": {**_NUMBER, "description": "原件上写的这张单最后该付的数，照抄；写了几个的（合计、抹零后、折后、价税合计、实付），抄最后要付的那个。自己算着对不上也照抄，照样 write，系统会停下来问；一个都没写才留空，不要自己加。原件上两处说法打架（大写和小写不一样、写着待核），哪怕有一个算得平，也转人工问以哪个为准，这条加一项 review_field 写 paper_total。"
                    "上期欠款、累计应付、扣掉定金以后的余款都不是这张单的。和各行加起来对不上，核过原图就是这么写的，照记，不要标成要问人，也不要凑数，程序会去问"},
    "discount": {**_NUMBER, "description": "整单少收的钱，纸上写着抹零、优惠、打折这类字才填，写少收了多少元；只是合计比各行加起来少、没写为什么的留空，不许倒算。每行单价已经是折后价的、没有的留空；付过的定金不是优惠"},
    "tax_added": {**_NUMBER, "description": "单价不含税、合计里另外加了税的，写加了多少元税，写到分；只写税率的照税率算。单价照原件写不含税的。单价本来就含税、没提税的留空"},
}
_MOVEMENT_LINE_FIELDS = {
    # 为什么：人工、安装建成了要管库存的货，干完活记不上，一律报“库存不够”（水电队头一个月 25 张，收入是 0，#5072）。
    "kind": {**_TEXT, "enum": ["goods", "service", None], "description": "能放进仓库、数得出还剩几件的写 goods；人工、安装、维修、运费、包工包料这类干活收的钱写 service；看不出留空，程序会问"},
    "rate": {**_NUMBER, "description": "原件写了单价才填，白送写 0；没写留空，不要自己找价补"},
    "paper_amount": {**_NUMBER, "description": "原件上这一行写的金额，照抄；没写留空，不要自己乘"},
    "due_date": {**_TEXT, "description": f"这一行另写了交期才填，{_DAY}"},
    "allowance_rate": {**_NUMBER, "description": "每件让多少钱"},
    "warehouse": {**_TEXT, "description": "原件写了仓库才填"},
    # 当场退回去的货没进我们仓：记成拒收要占一个不良品仓，还把订单算成已到齐，补送那次就超量（#4795 走查）。
    "rejected_qty": {**_NUMBER, "description": "采购收货里不合格、但货留在我们这儿的数量，另列；当场退回、对方拉走的不算拒收，只按实收填 qty"},
    "rejected_warehouse": _TEXT, "batch_no": _TEXT, "serial_nos": {"type": ["array", "null"], "items": {"type": "string"}},
}


# 收款、付款共用：账上早有的那一笔不再记第二遍。为什么：供货单写“已付定金 300”，账上十天前付过，又记了一笔（#5161）。
PAID_EARLIER_FIELD = {"type": ["boolean", "null"], "description": (
    "原件把这笔钱写成以前就付过的（“已预付”“此前已付”“已付定金”），又没写哪天付的，填 true，照常 write，不用自己停下问："
    "这家账上有收付款、退货的，先摆给值班台认是哪一笔，不会多记；一笔都没有的照记。"
    "无号又没写原日期的现金收付，确是新一笔填 false，补拍旧款填 true，拿不准填 null。其他写明哪天付的、对账或只说状态的填 null")}


# 收款、付款、当场收款共用：照账本“付款方式”里的名字写，账本里加一种就认得。
PAYMENT_METHOD_FIELD = {**_TEXT, "description": (
    "用什么付的：用 list_documents 查 Mode of Payment（enabled=1），照抄对得上的那个 name。微信里转的写微信，支付宝里转的写支付宝，"
    "银行转的才写转账，付现钱的写现金（流水号空着），不要互相代替、也不要拿“其他”凑；公司有几个银行户、各有一种付款方式的（名字里带银行或账号尾号），"
    "回单上本公司那一方的账号对得上哪种就写哪种，对不上的写转账；只说现金结算、没开票的不算已经付了；原件看不出是用什么付的写 null，不要猜")}


def movement_record_specs(kinds: dict[str, str], *, party: str, fields: tuple[str, ...] = (), line_fields: tuple[str, ...] = (),
                          owner_master_data: Callable[..., Awaitable[dict[str, Any]]] | None = None) -> tuple[RuntimeRecordSpec, ...]:
    """通用版的收发货、订单、退货、折让。只给模型看栏位；核对和写账在领域登记的写入口（``trade_core.record_movement``）。"""

    ordering = "action" in fields
    line = {
        "line": {**_TEXT, "description": "原单明细行的 name（系统行名，不是行号或货号）；" + ("加一样新的、新订单留空" if ordering else "没有原单留空")},
        "item_code": {**_TEXT, "description": "账上这件货品的编码，用 list_documents 查 Item 认准了才写；认不准留空"},
        "item_name": {**_TEXT, "description": "品名规格，照原件写"},
        "uom": {**_TEXT, "description": "单位：和账上这件货的单位是一个意思就写账上那个；不是一个意思、或账上没有这件货，照原件写；没写留空"},
        "qty": {**_NUMBER, "description": "数量；改订单时写改完以后的总数，这一样不要了写 0，没说改数量留空" if ordering else
                "本次合格数量；全部拒收填 0" if "rejected_qty" in line_fields else "数量"},
        **{name: _MOVEMENT_LINE_FIELDS[name] for name in line_fields},
    }
    facts = {
        f"{party}_name": {**_TEXT, "description": "对方名称，照原件写"},
        f"{party}_code": {**_TEXT, "description": f"对方在账上的档名（{party.title()} 的 name），查到才写，认不出留空"},
        "business_date": {**_TEXT, "description": "原件上的日期，写成 YYYY-MM-DD；没写留空"},
        "original": {**_TEXT, "description": "要改、不要了的那张已入账订单的单号；新订单留空；没说是哪张、账上又不止一张对得上的也留空，不要挑最近、最像的" if ordering else "原单号；原件没写的，照原图、聊天和账上的单认，认准了就填；没说是哪张、账上又不止一张对得上的留空，不要挑最像的"},
        **({} if ordering else {"original_quoted": {**_TEXT, "description": "原件上写明的原单号（订单号；退货、折让是当初的送货单号或应收单号），照原件抄；没写留空，不要拿查到的单号填"}}),
        "voucher": {**_TEXT, "description": ("订单号，照原件写；改订单时原话提到的订单号也写这里；没有留空" if ordering else "原件上独立的真实凭证号（送货单号、退货单号等）；没有留空")},
        **{name: PAYMENT_METHOD_FIELD if name == "payment_method" else _MOVEMENT_FIELDS[name] for name in fields},
        "earlier_pages": {"type": ["array", "null"], "items": {"type": "integer"},
                          "description": "和本批合成这一张的前几页：照抄同群前文里那条 waiting 的 id；没有留空"},
        "lines": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "properties": line, "required": list(line)}},
    }
    return tuple(_spec(
        record_type, agents=("generic-reader",), owner=record_type, effect="write", compiler=record_type, context=(),
        identity=(f"{party}_name", "original", "voucher"), description=description,
        owner_schema_enricher=_movement_owner_schema, owner_master_data=owner_master_data,
        answerable_relation_fields=("bank_account",) if record_type == "delivery" else {"purchase_receipt": ("billed", "tax_category"), "purchase_order": ("tax_category",), "sales_return": ("billed",)}.get(record_type, ()),
        facts={"type": "object", "additionalProperties": False, "properties": facts, "required": list(facts)},
    ) for record_type, description in kinds.items())


def shared_record_specs(roles):
    reference_agents = tuple(role.agent_name for role in roles if role.simple_reader_source_references)
    references = (_spec(
        "source_reference", agents=reference_agents, owner=None, effect="context",
        compiler="source_reference", context=(), description="已核对的补充证据，仅保存来源和认回的正式对象。",
        facts={"type": "object", "additionalProperties": False,
               "properties": {"observed_type": {"type": "string"}, "reason": {"type": "string"},
                              "documents": {"type": "array", "items": {"type": "string"}},
                              "tracking_no": {"type": ["string", "null"]},
                              "logistics_requirement": {"type": ["string", "null"]}},
               "required": ["observed_type", "reason", "documents"]},
        identity=("observed_type", "documents", "reason"),
    ),) if reference_agents else ()
    return (
    *references,
    _spec(
        'source_correction_relation',
        agents=tuple(role.agent_name for role in roles if role.observation_role and role.source_corrections),
        facts={'type': 'object',
         'additionalProperties': False,
         'properties': {'correction_ref': {'type': ['string', 'null']},
                        'target_source_ref': {'type': ['string', 'null']},
                        'target_record_type': {'type': ['string', 'null']},
                        'target_field': {'type': ['string', 'null']},
                        'original_value': {'type': ['string', 'null']},
                        'corrected_value': {'type': ['string', 'null']},
                        'reason': {'type': ['string', 'null']}},
         'required': ['correction_ref',
                      'target_source_ref',
                      'target_record_type',
                      'target_field',
                      'original_value',
                      'corrected_value',
                      'reason']},
        identity=('correction_ref', 'target_source_ref', 'target_field'),
        compiler='source_correction_relation',
        owner=None,
        effect='context',
        description='服务端专用的自然语言纠错关系结果；模型不得作为普通候选输出。',
        context=(),
        risks=('formal_relation_ambiguous',),
    ),
    _spec(
        'ignore',
        agents=tuple(role.agent_name for role in roles if role.observation_role),
        facts={'type': 'object',
         'additionalProperties': False,
         'properties': {'reason': {'type': ['string', 'null']},
                        'source_kind': {'type': ['string', 'null']}},
         'required': ['reason', 'source_kind']},
        identity=('reason',),
        compiler='ignore',
        owner=None,
        effect='ignore',
        description='明确无业务效果的来源；若来源可能含业务但看不清或对不上对象，不交 ignore，改交 review 并写一句问所有者的话，不得静默跳过。',
        # Relation-first v1 also queries formal relations for ignore
        # candidates (read-only); it never grants write capabilities.
        context=('find_formal_relation_candidates',),
        risks=('visual_value_unreadable', 'visual_value_conflict', 'source_text_conflict', 'source_required_field_missing') + RELATION_RISKS,
    ),
    )


def _extend_schema_object(
    schema: dict[str, Any],
    additions: dict[str, dict[str, Any]],
    *,
    required: Iterable[str] = (),
) -> None:
    properties = schema.setdefault("properties", {})
    properties.update(deepcopy(additions))
    current_required = list(schema.get("required") or [])
    schema["required"] = list(
        dict.fromkeys([*current_required, *required])
    )
    schema["additionalProperties"] = False

def _extend_schema_array_items(
    schema: dict[str, Any],
    field: str,
    additions: dict[str, dict[str, Any]],
) -> None:
    array_schema = (schema.get("properties") or {}).get(field)
    if not isinstance(array_schema, dict):
        raise ValueError(f"owner_payload_array_missing:{field}")
    item_schema = array_schema.get("items")
    if not isinstance(item_schema, dict):
        raise ValueError(f"owner_payload_array_items_missing:{field}")
    _extend_schema_object(item_schema, additions)
