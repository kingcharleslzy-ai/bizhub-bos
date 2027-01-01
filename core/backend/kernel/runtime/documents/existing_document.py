"""已有单据的目录、凭据和核对结果。是否同一笔由扩展包 same_one 判断。"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re
from typing import Any, Callable, Iterable, Mapping

from erpnext_apps.bizhub_erp.bizhub_erp.same_one import VERIFIED_SOURCE_ROW as VERIFIED_SOURCE_ROW

from ..identifier_grammar import waybill_prefixes
from ..quantity_parser import finite_decimal

# 只在当前负责方的一次预演或实写中有效。按原请求逐笔回用，不能透过其它请求或跨来源取号。
document_choices: ContextVar[Mapping | None] = ContextVar("document_choices", default=None)

CONFLICT_RISK_CODE = "duplicate_identity_conflict"
ZERO_WRITE_OUTCOMES = frozenset({"supplement", "same_source"})


@dataclass(frozen=True)
class ExistingDocumentRule:
    """一类单据的"同一张单据"判断口径（由单据目录条目提供）。

    ``line_key`` 把一行明细归一成物品身份（返回 None 表示该行不是库存物品，
    不参与比对）；``line_measure_fields`` 按顺序列出候选行上可见的数值列，
    正式单据行取 ``formal_measure_field``；两者都为空表示"只比关键字段"（数值已含在
    行身份里，如发票的对方+金额）。``line_key`` 为 None 时只按外部单号
    匹配；``line_matching`` 为 False 表示行身份不是唯一实物（如规格+数量），
    只有外部单号/同一原图才能认定同一张单据，行只用来判断是否需要更正。
    """

    record_type: str
    relation_type: str
    document_types: tuple[str, ...]
    line_key: Callable[[Mapping[str, Any]], str | None] | None = None
    line_collection: str = "items"
    line_measure_fields: tuple[str, ...] = ()
    measure_tolerance: Decimal = Decimal("0")
    window_days: int = 0
    near_days: int = 0
    near_total_tolerance: Decimal = Decimal("0")
    identifier_fields: tuple[str, ...] = ("tracking_no",)
    line_matching: bool = True
    # 同来源核对（同源重处理、负责方写后回读）认行用的键；缺省同 ``line_key``。域按台账身份认行时声明：
    # 写入方把候选行记成台账上的哪件，回读就按哪件认（按件数记的贵金属配件等没有编号，见声明处）。
    same_source_line_key: Callable[[Mapping[str, Any]], str | None] | None = None
    formal_measure_field: str = "weight_g"
    # 逐件数量字段（候选行与正式单据行同名）：双方都带数量时要求数量一致，
    # 只有重量命中不算同一件；任一方缺数量时保持只按数值列比对的旧行为。
    quantity_field: str = ""

    def formal_measures(self) -> tuple[str, ...]:
        return (self.formal_measure_field,) if self.formal_measure_field else ()
    # 域侧声明的正式单据加载器：把本域正式单据表读成 ``FormalDocument`` 供预览查重；
    # 内核判定不调用它（内核 ``_match_existing`` 仍读 ``business_documents``）。
    # 声明它的域拥有加载语义，平台预览只按目录取用（B12/B14：判定只有内核一份）。
    document_loader: Callable[..., Any] | None = None
    # 事实字段：外部单号唯一命中原单时，补充证据写了这些字段且与原单行不同才算更正；
    # 没写的一律以原单为准（如价格、开票条件）。行按 ``line_key`` 对齐，对不齐的行不比。
    fact_fields: tuple[str, ...] = ()
    # 域侧声明：外部单号还记在单据头以外的地方（如运单关联表、行备注）时，
    # ``(db, 外部单号集合) -> {单据编号: 该单据的外部单号}``，内核据此补全候选。
    formal_identifiers: Callable[..., Any] | None = None
    # 外部单号可由几张单据共用（一张运单装几笔销售）：唯一命中且来源明细被原单覆盖
    # （或来源没写明细）才算补充；来源带来原单没有的明细时单号不作数，照逐行规则判。
    identifier_shared: bool = False
    # 委外料账：``(db, payloads, business_date) -> 加工方当时账上的余料克重``（读不出为 None）。
    # 并入已开审核单时，一边写发出总重、一边写"发出 + 上次余料"，差额正好等于它就是同一笔投入。
    processor_carryover: Callable[..., Any] | None = None
    processor_outbound_types: tuple[str, ...] = ()
    processor_input_tolerance: Decimal = Decimal("0")
    # 按登记量纲读正式委外料账；整批/整类合计不按往来方拆分，未知归属不影响数量。
    processor_ledger_loader: Callable[..., Any] | None = None
    processor_quantity_unit: str = "克"
    processor_shortfall_tolerance: Decimal = Decimal("0")
    processor_balance_scope: str = "party"
    processor_event_types: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ExistingDocumentCatalog:
    rules: tuple[ExistingDocumentRule, ...]
    supplement_words: tuple[str, ...] = ()
    correction_words: tuple[str, ...] = ()
    # 来源消息 -> 原图身份（字节/媒体号）；同一原图就是同一张单据，作为外部单号使用。
    source_identity_tokens: Callable[[Any], Iterable[str]] | None = None

    def rule_for(self, record_type: str) -> ExistingDocumentRule | None:
        return next(
            (rule for rule in self.rules if rule.record_type == record_type),
            None,
        )


@dataclass(frozen=True)
class FormalDocument:
    relation_type: str
    document_type: str
    document_id: int | str
    business_date: date | None
    identifiers: frozenset[str] = frozenset()
    rows: tuple[Mapping[str, Any], ...] = ()
    label: str = ""
    same_source: bool = False
    party_id: int | None = None
    source_message_ids: frozenset[int] = frozenset()
    references: tuple[str, ...] = ()

    @property
    def reference(self) -> str:
        return self.references[0] if self.references else f"{self.document_type}:{self.document_id}"


@dataclass(frozen=True)
class ExistingDocumentMatch:
    outcome: str  # supplement | same_source | recorded (待原 Owner 验证) | amend | new
    basis: str = ""
    document: FormalDocument | None = None
    detail_zh: str = ""
    field: str = ""  # 与原单不同的事实字段（``集合[行号].字段``）
    related_documents: tuple[FormalDocument, ...] = ()
    evidence: tuple[str, ...] = ()
    identity: str = ""
    requested: tuple[str, ...] = ()

    def existing_document(self) -> dict[str, Any] | None:
        if self.document is None:
            return None
        return {
            "relation_type": self.document.relation_type,
            "document_type": self.document.document_type,
            "document_id": self.document.document_id,
            "references": list(self.document.references or (self.document.reference,)),
            "business_date": (
                self.document.business_date.isoformat()
                if self.document.business_date
                else None
            ),
        }

    def duplicate_result(self) -> dict[str, Any]:
        """The one Owner duplicate shape: which formal document it attaches to."""

        return {
            "status": "duplicate",
            "created": 0,
            "outcome": self.outcome,
            "basis": self.basis,
            "existing_document": self.existing_document(),
            **({"existing_documents": [ExistingDocumentMatch(self.outcome, document=row).existing_document()
                for row in self.related_documents]} if self.related_documents else {}),
            "detail_zh": self.detail_zh,
        }

    def conflict_risk(self, source_refs: list[str]) -> dict[str, Any]:
        docs = self.related_documents or ((self.document,) if self.document else ())
        details, options = [], []
        for index, doc in enumerate(docs):
            match = self.evidence[index] if index < len(self.evidence) else self.detail_zh
            refs = doc.references or (doc.reference,)
            sources = sorted(doc.source_message_ids)
            title = f"{doc.label or doc.business_date or ''} {'、'.join(refs)}"
            details.append(f"{title}（{match}）")
            options.append({**ExistingDocumentMatch(self.outcome, document=doc).existing_document(),
                            "label": doc.label, "source_message_ids": sources,
                            "identifiers": sorted(doc.identifiers), "evidence": match})
        detail = self.detail_zh + "；".join(details)
        observed = {**(self.existing_document() or {}), "candidates": options, "say": detail}
        if self.identity and (docs or self.requested):
            names = [doc.reference for doc in docs]
            observed["occurrence_identity"] = {"goods": self.identity, "recorded": names, "candidate_ids": list(self.requested), "evidence_only": True}
            observed["owner_answers"] = {
                **{f"补到{ref}": {"occurrence_decision": "same", "same_as": ref} for ref in names},
                "是另一笔，照记": {"occurrence_decision": "distinct"},
            }
        return {
            "code": CONFLICT_RISK_CODE,
            "field": self.field or "linked_formal_record",
            "source_refs": list(source_refs),
            "observed_value": observed,
            "formal_context_summary": detail,
            "message_zh": detail,
        }


def normalized_identifier(value: Any) -> str:
    text = re.sub(r"[^0-9A-Z]", "", str(value or "").upper())
    return text.removeprefix(next((p for p in waybill_prefixes() if text.startswith(p)), ""))


def identifier_variants(identifiers: frozenset[str]) -> list[str]:
    """外部单号补上各运单前缀的变体（正式单据表按原样存单号，比对要两种写法都认）。"""

    return sorted(
        {f"{prefix}{value}" for value in identifiers for prefix in ("", *waybill_prefixes())}
    )


def formal_label(day: date | None, *parts: Any) -> str:
    """``FormalDocument.label`` 的统一拼法：日期 + 各非空部件。"""

    return " ".join(
        text
        for text in (day.isoformat() if day else "", *(str(part or "") for part in parts))
        if text
    )


class ProcessorInputConflict(ValueError):
    """投入合计对不上。原因码（str）不变，指纹和统计照旧；另带中文明细（哪几个数、差多少）。

    为什么带明细：原来只有原因码，读单交单时退回模型也说不清哪里不对，模型改不了，整条候选只能丢掉
    （12-09 贵金属外发样例两遍都丢，#3668）。"""

    def __init__(self, detail_zh: str = "") -> None:
        super().__init__("processor_input_total_source_conflict")
        self.detail_zh = detail_zh


_INPUT_FIELD_ZH = {"carryover_residual_weight_g": "加工方余料", "observed_input_total_weight_g": "观察到的投入合计",
                   "input_material_total_weight_g": "投入材料合计"}


def _grams(value: Decimal) -> str:
    return f"{value.normalize():f} 克"


def validate_processor_input_observation(
    payload: dict, *, shipment_weight_g: Decimal | None = None,
    unconfirmed_role_fields: Iterable[str] = (),
    tolerance_g: Decimal = Decimal("0"),
) -> Decimal | None:
    """核独立合计，不让派生和覆盖另一次实际观察（包括明确的零）。"""
    for field in ("carryover_residual_weight_g", "observed_input_total_weight_g", "input_material_total_weight_g"):
        if payload.get(field) not in (None, "") and finite_decimal(payload[field]) is None:
            raise ProcessorInputConflict(f"{_INPUT_FIELD_ZH[field]}写的不是数字：{payload[field]}")
    components = payload.get("input_components") or []
    roles: dict[str, list[Decimal]] = {}
    for position, component in enumerate(components, 1):
        if set(component) - {"role", "weight_g"}:
            raise ValueError("legacy_semantic_contract_incomplete:input_component_fields")
        value = finite_decimal(component.get("weight_g"))
        if value is None or not value.is_finite() or value <= 0:
            raise ProcessorInputConflict(f"投入算式第 {position} 段重量不是正数：{component.get('weight_g')}")
        roles.setdefault(str(component.get("role") or "unknown"), []).append(value)
    tolerance = tolerance_g
    if roles.get("shipment"):
        # 来源算式可把实发分几段写（某几行的小计 + 另列的几行），几段之和就是实发。
        shipped = sum(roles["shipment"], Decimal(0))
        if shipment_weight_g is not None and abs(shipped - shipment_weight_g) > tolerance:
            raise ProcessorInputConflict(
                f"投入算式里实发各段相加 {_grams(shipped)}，明细各行重量相加 {_grams(shipment_weight_g)}，"
                f"差 {_grams(shipped - shipment_weight_g)}")
        shipment_weight_g = shipped
    carry = finite_decimal(payload.get("carryover_residual_weight_g"))
    if roles.get("processor_carryover"):
        if len(roles["processor_carryover"]) != 1:
            raise ProcessorInputConflict(f"投入算式里加工方余料写了 {len(roles['processor_carryover'])} 段，只能有一段")
        if carry is not None and carry != roles["processor_carryover"][0]:
            raise ProcessorInputConflict(
                f"加工方余料栏写 {_grams(carry)}，投入算式里的余料是 {_grams(roles['processor_carryover'][0])}")
        carry = roles["processor_carryover"][0]
    unknown_fields = {f"input_components[{index}].role" for index, component in enumerate(components)
        if component.get("role") == "unknown"}
    if set(roles) - {"shipment", "processor_carryover", "independent_input", "unknown"}:
        raise ValueError("processor_input_components_unconfirmed_role")
    # 用途没认清的行只在“正问着用途”时放行（整单待核、不写账）；一句话问几行时只挂在其中一行上，
    # 不能因此整批隔离成读坏了（#3787，12-07 贵金属外发两批）。写账时没有待核疑问，照旧拦住。
    if unknown_fields and not unknown_fields & set(unconfirmed_role_fields):
        raise ValueError("processor_input_components_unconfirmed_role")
    observed = finite_decimal(payload.get("observed_input_total_weight_g"))
    basis = payload.get("input_total_basis")
    if observed is None:
        if basis in {"shipment_only", "combined_input"}:
            raise ValueError("legacy_semantic_contract_incomplete:observed_input_total_weight_g")
        return None
    if not observed.is_finite() or observed < 0:
        raise ProcessorInputConflict(f"观察到的投入合计不能是负数：{_grams(observed)}")
    if basis not in {"shipment_only", "combined_input"}:
        raise ValueError("legacy_semantic_contract_incomplete:input_total_basis")
    if unknown_fields:
        declared = finite_decimal(payload.get("input_material_total_weight_g"))
        if declared is not None and abs(declared - observed) > tolerance:
            raise ProcessorInputConflict(f"投入材料合计 {_grams(declared)}，观察到的投入合计 {_grams(observed)}，不一致")
        return None
    if basis == "shipment_only":
        expected = shipment_weight_g
    elif components and set(roles) <= {"shipment", "processor_carryover", "independent_input"}:
        expected = sum((number for numbers in roles.values() for number in numbers), Decimal(0))
        if carry is not None and not roles.get("processor_carryover"):
            expected += carry
    elif not components and shipment_weight_g is not None and carry is not None:
        expected = shipment_weight_g + carry
    else:
        expected = None
    if expected is None:
        raise ValueError("legacy_semantic_contract_incomplete:input_components")
    if abs(observed - expected) > tolerance:
        basis_zh = "只算实发（明细各行重量相加）" if basis == "shipment_only" else "实发加余料等各段相加"
        raise ProcessorInputConflict(
            f"观察到的投入合计 {_grams(observed)}，按{basis_zh}应为 {_grams(expected)}，差 {_grams(observed - expected)}")
    declared = finite_decimal(payload.get("input_material_total_weight_g"))
    allowed = {observed}
    if shipment_weight_g is not None:
        allowed.add(shipment_weight_g)
        if carry is not None:
            allowed.add(shipment_weight_g + carry)
    if declared is not None and not any(abs(declared - value) <= tolerance for value in allowed):
        raise ProcessorInputConflict(
            f"投入材料合计 {_grams(declared)}，和观察到的投入合计、实发合计"
            f"（{'、'.join(_grams(value) for value in sorted(allowed))}）都对不上")
    return observed


def normalize_processor_input_observation(payload: dict, *, shipment_weight_g: Decimal | None = None,
        unconfirmed_role_fields: Iterable[str] = (), tolerance_g: Decimal = Decimal("0")) -> Decimal | None:
    """Validate once, then project an explicit component into its root alias."""
    observed = validate_processor_input_observation(payload, shipment_weight_g=shipment_weight_g,
        unconfirmed_role_fields=unconfirmed_role_fields, tolerance_g=tolerance_g)
    if payload.get("carryover_residual_weight_g") is None:
        carried = [row["weight_g"] for row in payload.get("input_components") or []
            if row.get("role") == "processor_carryover"]
        if carried:
            payload["carryover_residual_weight_g"] = carried[0]
    return observed
