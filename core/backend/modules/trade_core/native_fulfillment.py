"""原单映射只生成内存中的候选。单据、价格、权限和库存最终均由原生提交事务核实。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from functools import partial
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .public import digest_json, quantity_decimal

Identifier = Annotated[str, Field(min_length=1, max_length=140, pattern=r"^[^/?#%\\\x00-\x1f]+$")]
Quantity = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=6, allow_inf_nan=False)]


def given_free(row: dict[str, Any]) -> bool:
    """单价 0 是白送，不是没填：账本勾的“免费”，或全额折扣（我们自己记白送就这么写，见 ``free_line_fields``）。"""
    return bool(row.get("is_free_item")) or not row.get("rate") and float(row.get("discount_percentage") or 0) == 100


class Line(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    line: Identifier | None = None
    # 没写原单行的认货品：账上的编码，或原件上的品名；``new_item`` 是人点了“建档并记”。
    item_code: Annotated[str, Field(min_length=1, max_length=140)] | None = None
    item_name: Annotated[str, Field(min_length=1, max_length=140)] | None = None
    new_item: bool = False
    kind: Literal["goods", "service"] | None = None  # 要管库存的货，还是人工、运费这类；看不出是空的，建新的那一刻问
    uom: Annotated[str, Field(min_length=1, max_length=140)] | None = None
    rate: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=9)
    qty: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=6)
    due_date: date | None = None
    warehouse: Identifier | None = None
    rejected_qty: Decimal = Field(default=Decimal(0), ge=0, max_digits=18, decimal_places=6)
    rejected_warehouse: Identifier | None = None
    batch_no: Identifier | None = None
    serial_nos: list[Identifier] = Field(default_factory=list, max_length=500)
    allowance_rate: Quantity | None = None
    paper_amount: Decimal | None = None  # 原件这一行写的金额，只拿来核对
    actual_amount: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=2)  # 合计对不上时人填的：这一行实际多少钱
    description: str | None = None  # 原话怎么叫、多少、什么价；货单上的“描述”照它写，空着就是货品档案里的
    # 客户订单：客户自己写的行号、交货批次（一行分几批交），改单时先按这两样认行；``source`` 是这一行从哪条消息、哪封邮件来的；``spec`` 是原件写的规格。
    order_line: str | None = None
    delivery_batch: str | None = None
    source: str | None = None
    spec: str | None = None

    @property
    def customer_line(self) -> tuple[str, str]:
        return self.order_line or "", self.delivery_batch or ""


_MONEY = {"Purchase Receipt": "Purchase Invoice", "Delivery Note": "Sales Invoice"}  # 和货单一起开的应收应付
# 看着像收货、其实不是的，去哪办。由程序停：只靠读单转人工，点的人顺手点了入账，退出去的货就记成又进一批、又欠一笔。
_NOT_RECEIPT = {"subcontract": "这是委外加工的货或加工费，这里还记不了。请到账本的委外订单上办"}


class Movement(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    record_type: Identifier
    original: Identifier | None = None
    original_quoted: str | None = None  # 原件上写明的原单号，照抄；没写是空的，``original`` 就是读单自己挑的
    voucher: Identifier | None = None
    tracking_no: str | None = None  # 快递单号，和送货单号是两种号，各进账本自带的一栏
    occurrence: str | None = None  # 原件没有凭证号时，由写入口按这条消息和货品数量补的身份
    goods_received: Literal["yes", "damaged", "no", "never"] | None = None  # 退货：没到的只减应收，到了再入库；``damaged`` 到了、坏了不能卖；``never`` 货不退回来，只按这么多扣钱
    not_receipt: Literal["return_to_supplier", "subcontract"] | None = None
    # 收货：``bill`` 货还没到、或本来没有货（外协加工费），只欠钱；``goods`` 价还没定，只收货；``late_bill`` 货早收了，这次只补应付，``original`` 是那张收货单。没写就是两样一起。
    only: Literal["bill", "goods", "late_bill"] | None = None
    tax_category: str | None = None  # 只收本人选的公司税费模板，读单模型不填
    billed: str | None = None  # 收货：货到之前先记的应付是哪一张；退货：same 就是先扣过钱的那几张红字。keep 是另外一笔
    allowance_total: Quantity | None = None
    paper_total: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=2)  # 原件写的合计，记进账的应收应付要等于它；下面是整单优惠（抹零）、单价以外另加的税
    discount: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=2)
    tax_added: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=2)
    received_amount: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=2)  # 这张单上的，当场就收了的钱
    paid_by: str | None = None  # 收货：自己人先垫的钱，垫的是谁
    payment_method: str | None = None
    reference_no: str | None = None
    bank_account: str | None = None
    action: Literal["new", "change", "cancel"] = "new"  # 订单：新的、改原来那张、整张不要了
    due_date: date | None = None
    bill_date: date | None = None  # 原件写的购买日，记进应付的“供应商发票日期”
    remarks: str | None = None  # 原件上的说明，照抄进单子的备注
    lines: list[Line] = Field(default_factory=list, max_length=100)
    media_indices: list[Annotated[int, Field(strict=True, ge=1, le=10)]] = Field(default_factory=list, max_length=10)

    @property
    def amending(self):
        """改已有的订单：只写说到的几样，数量、单价没说就不动。"""
        return self.record_type in ("sales_order", "purchase_order") and bool(self.original or self.action != "new")

    @model_validator(mode="after")
    def unique_selection(self):
        if self.not_receipt in _NOT_RECEIPT:
            raise ValueError(_NOT_RECEIPT[self.not_receipt] + "，办完回来点“不入账”。真是收货的，到“录入”里照原件记")
        chosen = [row.line for row in self.lines if row.line]
        if len(set(chosen)) != len(chosen):
            raise ValueError("请勿重复选择原单行")
        partial = self.amending or self.record_type == "allowance"
        if not self.lines and not partial:
            raise ValueError("没看出是什么货、多少。重发一张清楚的，或者用一句话写清")
        if len(set(self.media_indices)) != len(self.media_indices):
            raise ValueError("请勿重复选择原件")
        for index, row in enumerate(self.lines, 1):
            if not (row.line or row.item_code or row.item_name):
                raise ValueError("每行要写清是什么货")
            if row.qty is None and not partial:
                raise ValueError(f"第 {index} 行没写数量，补上再入账")
            if not partial and row.qty + row.rejected_qty <= 0 or row.rejected_qty and self.record_type != "purchase_receipt":
                raise ValueError("请核对本次数量和拒收数量")
        return self

    @field_validator("original", "voucher")
    @classmethod
    def check_reference(cls, value):
        if value in {".", ".."}:
            raise ValueError("请核对原单或凭证号")
        return value

    def canonical(self):
        data = self.model_dump(mode="json")
        if self.tax_category is None:
            data.pop("tax_category")  # 未分税的旧单重送仍用原来的键
        data["media_indices"].sort()
        data["lines"].sort(key=lambda row: row["line"] or "")
        for row in data["lines"]:
            for key in ("qty", "rejected_qty", "allowance_rate", "rate"):
                if row[key] is not None:
                    row[key] = format(Decimal(row[key]).normalize(), "f")
            row["serial_nos"].sort()
        return data


@dataclass(frozen=True)
class NativeAction:
    record_type: str
    source: str
    target: str
    mapper: str
    link: str
    progress: str = ""

    @property
    def is_return(self):
        return self.source == self.target

    async def original(self, erp, request, company):
        if not request.original:
            raise ValueError("请先选好原单")
        doc = await erp.get(self.source, request.original, live=True)
        if (not company or doc.get("company") != company or doc.get("name") != request.original
                or doc.get("doctype") != self.source or not doc.get("modified")):
            raise PermissionError("原单、公司或版本不符")
        party = doc.get("supplier" if self.target == "Purchase Receipt" else "customer")
        if not party or request.record_type != self.record_type:
            raise ValueError("原单缺少往来方或动作不符")
        return doc, self.key(company, party, request)

    def key(self, company, party, request):
        """固定凭证身份不随渠道、请求号、行内容变化。改量或换行只能交更正。"""
        if not (request.voucher or request.occurrence):
            raise ValueError("请填原件上的凭证号")
        return "bos:fulfillment:" + digest_json([company, self.record_type, party, request.voucher or request.occurrence])

    async def seat(self, erp, key):
        """这个凭证号这次用哪个键：有效的那张占着就是它（改过价的修订单键带 ``~n``）；记过、又作废了的，人点了才另起 ``~n`` 重新记。

        为什么（#4795 走查）：读错的单老板作废以后拿原件重发，作废单还占着唯一的凭证键，点多少次都记不进去。
        不自动重记：作废也可能是这笔不做了，同一张单再发一次不能悄悄又记上。"""
        async def taken(doctype):
            rows = await erp.read_method("frappe.client.get_list", doctype=doctype, fields=["name", "bizhub_source_key", "docstatus"],
                                         filters=[["bizhub_source_key", "like", key + "%"]], limit_page_length=100)
            return [row for row in rows or [] if row["bizhub_source_key"].partition("~")[0] == key]

        rows = await taken(self.target)
        live = [row for row in rows if row["docstatus"] != 2]
        if live or not rows:
            return live[0]["bizhub_source_key"] if len(live) == 1 else key
        money = await taken(_MONEY[self.target]) if self.target in _MONEY else []
        if any(row["docstatus"] != 2 for row in money):
            return key  # 货单作废了、一起开的应收应付还在：照旧拦下，免得应收应付记两份
        if not erp.replica_identity:
            raise ValueError(f"这个凭证号记过 {rows[-1]['name']}，后来作废了。要重新记就点“按原样入账”，这笔不做了就点“不入账”")
        return f"{key}~{1 + max(int(row['bizhub_source_key'].partition('~')[2] or 0) for row in [*rows, *money])}"

    async def existing(self, erp, key, *, drafts=False):
        """按固定凭证键找已办的单。``drafts`` 只给员工录入口：恰好一张、键完全相等的草稿回这张草稿（docstatus=0），
        由录入口逐行比对后原地提交；读单、收件确认等其余调用方照旧把草稿当“须先核对”拦下，行为不变（第零期核对 3.3）。"""
        rows = await erp.read_method("frappe.client.get_list", doctype=self.target,
            fields=["name", "bizhub_source_key", "docstatus"],
            filters=[["bizhub_source_key", "like", key + "%"]], limit_page_length=2)
        if not isinstance(rows, list):
            raise ValueError("无法确认原凭证")
        if not rows:
            return None
        name = rows[0]["name"]
        draft = drafts and len(rows) == 1 and rows[0]["bizhub_source_key"] == key and rows[0]["docstatus"] == 0
        if not draft and (len(rows) != 1 or rows[0]["bizhub_source_key"] != key or rows[0]["docstatus"] != 1):
            raise ValueError(f"已有凭证 {name}，草稿、作废或修订状态须先核对")
        return await erp.get(self.target, name, live=True)

    def check_recorded(self, doc, key, request, company):
        order = "purchase_order" if self.progress == "received_qty" else "against_sales_order"
        if (doc.get("docstatus") != 1 or doc.get("bizhub_source_key") != key or doc.get("company") != company
                or doc.get("doctype") != self.target or bool(doc.get("is_return")) != self.is_return
                or self.is_return and request.original and doc.get("return_against") != request.original):
            raise ValueError("原凭证状态或公司不符，请核对原单")
        if not all(line.line for line in request.lines):
            # 没指明原单哪一行的，同一凭证号比货品、合格数和拒收数。
            def goods(rows):
                return sorted((code, *(abs(Decimal(str(value or 0))).normalize() for value in values)) for code, *values in rows)
            if (goods([(row["item_code"], row["qty"], row.get("rejected_qty")) for row in doc["items"]])
                    != goods([(line.item_code or line.item_name, line.qty, line.rejected_qty) for line in request.lines])
                    or request.original and not self.is_return and any(row.get(order) != request.original for row in doc["items"])):
                raise ValueError(f"该凭证已记在 {doc['name']}，内容不同，请走更正")
            return
        by_line = {row.get(self.link): row for row in doc["items"]}
        same = (len(by_line) == len(doc["items"]) == len(request.lines)
                and by_line.keys() == {row.line for row in request.lines})
        for line in request.lines:
            row = by_line.get(line.line, {})
            same = same and bool(row) and (
                Decimal(str(row["qty"])) == (-line.qty if self.is_return else line.qty)
                and Decimal(str(row.get("rejected_qty") or 0)) == line.rejected_qty
                and (not line.warehouse or line.warehouse == row.get("warehouse"))
                and (not line.rejected_warehouse or line.rejected_warehouse == row.get("rejected_warehouse"))
                and (not line.batch_no or row.get("batch_no") == line.batch_no)
                and (not line.serial_nos or sorted(line.serial_nos) == sorted((row.get("serial_no") or "").splitlines()))
                and (self.is_return or row.get(order) == request.original))
        if not same:
            raise ValueError(f"该凭证已记在 {doc['name']}，内容不同，请走更正")

    @staticmethod
    def short_of(row, original, available, line):
        return (f"{row.get('item_name') or row['item_code']} 在原单 {original} 上只剩 {available.normalize():f}，"
                f"这次填了 {(line.qty + line.rejected_qty).normalize():f}，不能超量办理")

    async def suggest(self, erp, request, company):
        """只读岗核原单和行。官方映射要目标创建权，只在本人预演时调用。"""
        original, _ = await self.original(erp, request, company)
        originals = self.available_lines(original, request)
        rows = []
        for line in request.lines:
            source = originals[line.line]
            if not source.get("item_code"):
                raise ValueError(f"原单 {request.original} 这一行没登记货品（多半是开账时带进来的），这里记不了，请到账本的原单上办")
            row = dict(line=line.line, item_code=source["item_code"], uom=source["uom"], qty=str(line.qty), rate=source["rate"])
            # 已退数量账本按库存单位记，换回原单单位再比。
            done = (Decimal(str(source.get(self.progress) or 0)) if self.progress else
                    Decimal(str(source.get("returned_qty") or 0)) / Decimal(str(source.get("conversion_factor") or 1)))
            available = Decimal(str(source["qty"])) - done
            if line.qty + line.rejected_qty > available:
                raise ValueError(self.short_of(source, request.original, available, line))
            rows.append({**row, "available": str(available), "remaining": str(available - line.qty - line.rejected_qty)})
        return dict(status="preview", original=request.original, lines=rows, requires_confirmation=True,
                    modified=original["modified"], doctype=self.target, affects_stock=True)

    @staticmethod
    def available_lines(original, request):
        if (original.get("docstatus") != 1 or original.get("is_return")
                or original.get("status") in {"Cancelled", "Closed", "On Hold", "Stopped"}):
            raise ValueError(f"原单 {request.original} 已关闭、未提交或不能办理")
        originals = {row["name"]: row for row in original["items"]}
        for line in request.lines:
            if line.line not in originals:
                raise ValueError(f"原单 {request.original} 缺少所选行")
            source = originals[line.line]
            if source.get("rate") is None or (not source["rate"] and not given_free(source)):
                raise ValueError(f"原单 {request.original} 上的 {source.get('item_name') or source.get('item_code') or '这一行'} 缺单价")
        return originals

    async def preview(self, erp, request: Movement, company: str, *, drafts=False, key=None):
        original, fixed = await self.original(erp, request, company)
        settled = key  # 读单先问过账本、键也定了；录入页按凭证号认自己那张
        key = settled or await self.seat(erp, fixed)
        existing = None if settled else await self.existing(erp, key, drafts=drafts)
        if existing and existing.get("docstatus") == 1:
            self.check_recorded(existing, key, request, company)
            return dict(status="recorded", document=existing["name"], doctype=self.target, key=key), None
        draft = existing  # 只在 drafts=True 时可能是本凭证的草稿；草稿不占原单余量，照常重新映射
        originals = self.available_lines(original, request)
        selected = {line.line: line for line in request.lines}
        args = {}
        if not self.is_return:
            args["args" if self.progress == "received_qty" else "kwargs"] = {"filtered_children": list(selected)}
        mapped = await erp.read_method(self.mapper, source_name=request.original, **args)
        if (not mapped or mapped.get("doctype") != self.target or mapped.get("company") != company
                or mapped.get("name") or mapped.get("docstatus") or bool(mapped.get("is_return")) != self.is_return
                or self.is_return and mapped.get("return_against") != request.original):
            raise ValueError(f"原单 {request.original} 映射结果不符")
        if mapped.get("packed_items") or mapped.get("discount_amount") or mapped.get("additional_discount_percentage"):
            raise ValueError("组合件或整单折扣请在原生单据核算")
        rows = [row for row in mapped["items"] if row.get(self.link) in selected]
        if len(rows) != len(selected) or {row[self.link] for row in rows} != selected.keys():
            raise ValueError(f"原单 {request.original} 行已办完或剩余明细不唯一")
        quantity_decimal(mapped.get("conversion_rate"))
        settings = {}
        grant = await erp.read_method_get("frappe.client.has_permission", doctype="Stock Settings",
                                          docname="Stock Settings", perm_type="read")
        if grant and grant.get("has_permission"):
            settings = await erp.get("Stock Settings", "Stock Settings", live=True)
        summary = []
        for index, row in enumerate(rows, 1):
            name = row[self.link]
            source, line = originals[name], selected[name]
            what = f"原单 {request.original} 上的 {source.get('item_name') or source.get('item_code') or '这一行'}"
            if not self.is_return and row.get("purchase_order" if self.progress == "received_qty" else "against_sales_order") != request.original:
                raise ValueError(f"{what} 关联不符")
            if (row.get("item_code") != source.get("item_code") or row.get("uom") != source.get("uom")
                    or not row.get("item_code") or not row.get("uom")):
                raise ValueError(f"{what} 品项或单位变化")
            item = await erp.get("Item", row["item_code"], live=True)
            if item.get("disabled") or item.get("name") != row["item_code"]:
                raise ValueError(f"{what} 品项无效")
            # 本入口即使站点或品项放宽超收比例也不开超收。保留原设置供本人核对。
            allowance = item.get("over_delivery_receipt_allowance") or settings.get("over_delivery_receipt_allowance")
            conversion = quantity_decimal(source.get("conversion_factor"))
            if conversion != quantity_decimal(row.get("conversion_factor")):
                raise ValueError(f"{what} 换算率变化")
            ordered = quantity_decimal(source.get("qty"))
            available = Decimal(str(row["qty"])) * (-1 if self.is_return else 1)
            if self.progress:
                available = min(available, ordered - quantity_decimal(source.get(self.progress) or 0, allow_zero=True))
            if available > ordered or line.qty + line.rejected_qty > available:
                raise ValueError(self.short_of(row, request.original, available, line))
            rate = quantity_decimal(source.get("rate"), allow_zero=given_free(source))
            if rate != quantity_decimal(row.get("rate"), allow_zero=True):
                raise ValueError(f"{what} 单价发生变化")
            qty = -line.qty if self.is_return else line.qty
            warehouse = line.warehouse or row.get("warehouse")
            if not warehouse or not self.is_return and row.get("warehouse") and row["warehouse"] != warehouse:  # 退回来的可以另放待检、次品仓
                raise ValueError(f"{what} 仓库不符")
            for wh in filter(None, (warehouse, line.rejected_warehouse)):
                location = await erp.get("Warehouse", wh, live=True)
                if (location.get("company") != company or location.get("is_group") or location.get("disabled")):
                    raise ValueError(f"{what} 仓库不可用")
            if (bool(line.rejected_qty) != bool(line.rejected_warehouse) or line.rejected_warehouse == warehouse
                    or line.rejected_qty and self.target != "Purchase Receipt"):
                raise ValueError("有拒收的，要选好放拒收货的不良品仓，不能和合格品同一个仓（没有就先到账本后台“仓库”建一个）；货当场退回去了的，把拒收改成 0。只有采购收货能填拒收")
            if self.target == "Purchase Receipt":
                row.update(received_qty=float((-1 if self.is_return else 1) * (line.qty + line.rejected_qty)), rejected_qty=float(line.rejected_qty),
                           rejected_warehouse=line.rejected_warehouse)
            if (bool(item.get("has_batch_no")) != bool(line.batch_no)
                    or source.get("batch_no") and source["batch_no"] != line.batch_no
                    or bool(item.get("has_serial_no")) != bool(line.serial_nos)
                    or line.serial_nos and (len(set(line.serial_nos)) != line.qty * conversion
                                           or len(set(line.serial_nos)) != len(line.serial_nos))):
                raise ValueError(f"{what} 请核对批号和序列号")
            row.update(warehouse=warehouse, batch_no=line.batch_no, serial_no="\n".join(line.serial_nos),
                       use_serial_batch_fields=int(bool(line.batch_no or line.serial_nos)),
                       serial_and_batch_bundle=None)
            row.update(idx=index, qty=float(qty), stock_qty=float(qty * conversion), rate=float(rate))
            summary.append(dict(line=name, item_code=row["item_code"], uom=row["uom"], ordered=str(ordered),
                                available=str(available), remaining=str(available - line.qty - line.rejected_qty), qty=str(qty),
                                rejected_qty=str(line.rejected_qty), warehouse=row["warehouse"],
                                conversion=str(conversion), configured_allowance=None if allowance is None else str(allowance),
                                allowed_overage=0))
        mapped.update(items=rows, bizhub_source_key=key, __islocal=1)
        if request.voucher:
            mapped["remarks"] = f"凭证 {request.voucher}"
        if self.target == "Purchase Receipt" and request.voucher:
            mapped["supplier_delivery_note"] = request.voucher
        mapped["lr_no"] = request.tracking_no or None
        # 固定费用不能随部分收发重复计入，纯估值费用不能从价税合计核实。
        partial_order = len(rows) != len(originals) or any(line.qty != Decimal(str(originals[line.line]["qty"])) for line in request.lines)
        if any(tax.get("category") == "Valuation" or (partial_order and tax.get("charge_type") == "Actual")
               for tax in mapped.get("taxes") or ()):
            raise ValueError("估值费用或分批收发的固定费用请在原生单据核算")
        # 税表、行金额和合计都按保存时的精度算，避免数量乘单价有分以下尾数。
        mapped.update(await erp.read_method("bizhub_erp.vat_split.amounts", movement=mapped))
        for line, row in zip(summary, mapped["items"], strict=True):
            line.update(rate=str(row["rate"]), amount=str(row["amount"]))
        result = dict(status="preview", doctype=self.target, original=request.original, modified=original["modified"],
                      company=company, party=original.get("supplier") or original.get("customer"), key=key,
                      currency=mapped["currency"], lines=summary,
                      taxes=str(mapped["total_taxes_and_charges"]), total=str(mapped["grand_total"]),
                      affects_stock=True)
        if draft:
            result.update(draft=draft["name"], draft_modified=draft["modified"], draft_owner=draft.get("owner"))
        return result, mapped

    def confirm_amounts(self, document, preview, request):
        """提交后回读：状态、凭证、行和预演一致，原生计价金额和确认时一致才算办成。"""
        self.check_recorded(document, preview["key"], request, preview["company"])
        expected = {row["line"]: row for row in preview["lines"]}
        actual = {row[self.link]: row for row in document["items"]}
        if (document.get("currency") != preview["currency"]
                or document.get("grand_total") is None
                or Decimal(str(document["grand_total"])) != Decimal(preview["total"])
                or Decimal(str(document.get("total_taxes_and_charges") or 0)) != Decimal(preview["taxes"])
                or any(actual[line.line].get(field) is None
                       or Decimal(str(actual[line.line][field])) != Decimal(expected[line.line][field])
                       for line in request.lines for field in ("rate", "amount"))):
            raise ValueError(f"已提交 {document['name']}，原生计价与确认金额不同，请核对原单，勿重发")
        return document["name"]

    # —— 员工录入口：先存草稿，主管核对后原地提交这张草稿（第零期核对 3.3） ——
    # 为什么不新建第二张：凭证键有数据库唯一约束，草稿已占键；按单号提交会把员工后改的内容一并交上去，
    # 所以主管重新映射、逐行比对草稿，一致才整单带草稿版本（modified）提交，版本对不上 ERPNext 自己拒。

    async def save_draft(self, erp, mapped, preview):
        """把预演映射出的单存成同一凭证键的原生草稿（员工本人会话）。已有本凭证草稿就带版本更新那一张。"""
        if not mapped or preview["status"] != "preview" or mapped["bizhub_source_key"] != preview["key"]:
            raise ValueError("请重新预演")
        doc = {**mapped, "docstatus": 0}
        if self.target == "Delivery Note":
            # 发货单没有“备注”栏，映射里的“凭证 X”会被 ERPNext 丢掉，主管核对时还原不出凭证号（空白机实测）。
            # 只在员工录入的草稿上写进发货单自带的“说明”栏；读单链直接提交的单不经这里，不变。
            doc["instructions"] = mapped["remarks"]
        if preview.get("draft"):
            doc.pop("__islocal", None)
            # 整张单上覆盖要改的栏（同订单草稿的存法）：只送新映射会缺建单时间、建单人，账本当成要改这两栏，一律拒存。
            current = await erp.get(self.target, preview["draft"], live=True)
            await erp.call("frappe.client.save", doc={**current, **doc, "name": preview["draft"],
                                                      "modified": preview["draft_modified"]})
        else:
            try:
                await erp.call("frappe.client.insert", doc=doc)
            except Exception:
                # 响应丢了或别人同时存了：按凭证键回查，同一凭证的草稿算存成，其余照原错报。
                if not await self.existing(erp, preview["key"], drafts=True):
                    raise
        draft = await self.existing(erp, preview["key"], drafts=True)
        if not draft or draft.get("docstatus") != 0:
            raise ValueError("草稿结果待核，请按原凭证号重新查询")
        return draft

    def draft_differences(self, draft, mapped):
        """草稿和主管这次重新映射的结果逐行比：往来方、公司、凭证键、行、品项、单位、数量、仓库、单价、批次、序列号。"""
        party = "supplier" if self.target == "Purchase Receipt" else "customer"
        problems = [f"表头{label}不同" for field, label in (("company", "公司"), (party, "往来方"),
                                                         ("bizhub_source_key", "凭证"), ("currency", "币种"))
                    if (draft.get(field) or "") != (mapped.get(field) or "")]
        if any(Decimal(str(draft.get(k) or 0)) != Decimal(str(mapped.get(k) or 0))
               for k in ("grand_total", "total_taxes_and_charges")):
            problems.append("合计或税额变化，请重新预览")
        drafted = {row.get(self.link): row for row in draft.get("items") or []}
        wanted = {row.get(self.link): row for row in mapped.get("items") or []}
        if len(drafted) != len(draft.get("items") or []) or drafted.keys() != wanted.keys():
            problems.append("明细行和原单所选行不同")
        for line, row in wanted.items():
            got = drafted.get(line)
            if not got:
                continue
            for field in ("item_code", "uom", "warehouse", "rejected_warehouse", "batch_no"):
                if (got.get(field) or "") != (row.get(field) or ""):
                    problems.append(f"原单行 {line} 的{field}不同")
            for field in ("qty", "rejected_qty", "rate"):
                if quantity_decimal(got.get(field) or 0, allow_zero=True) != quantity_decimal(row.get(field) or 0, allow_zero=True):
                    problems.append(f"原单行 {line} 的{field}不同")
            if sorted((got.get("serial_no") or "").split()) != sorted((row.get("serial_no") or "").split()):
                problems.append(f"原单行 {line} 的序列号不同")
        return problems

    async def submit_draft(self, erp, request: Movement, company: str, *, draft_name: str, expected_modified: str):
        """主管本人会话：重新映射 → 和草稿逐行比 → 交改单口提交这张草稿，应收应付当场跟着开 → 回读金额。回（单号，要告诉主管的话）。

        为什么走改单口（#5281）：以前这里只提交货单，应收应付没人开，账上不欠钱也没人提醒；总管卡、值班台提交草稿早就一起开。"""
        from backend.modules.platform.operations.public import change_request

        from .native_direct import DIRECT

        preview, mapped = await self.preview(erp, request, company, drafts=True)
        if preview["status"] == "recorded":
            return preview["document"], "已入账"
        if preview.get("draft") != draft_name:
            raise ValueError("这张草稿和原单、凭证号对不上，请重新核对")
        if str(preview["draft_modified"]) != str(expected_modified):
            raise PermissionError("草稿在预览之后被改过，请重新预览")
        draft = await erp.get(self.target, draft_name, live=True)
        if str(draft.get("modified")) != str(expected_modified) or draft.get("docstatus") != 0:
            raise PermissionError("草稿在预览之后被改过，请重新预览")
        problems = self.draft_differences(draft, mapped)
        if problems:
            raise ValueError("草稿和原单当前余量、单价不一致：" + "；".join(problems[:5]))
        ask = change_request([{"row_key": f"erpnext.document:{self.target}:{draft_name}", "patch": {"docstatus": 1}}], reason="录入页核对过草稿，入账")
        tried = await erp.page_apply({**ask, "key": digest_json([self.target, draft_name, expected_modified])[:32]}, preview=True)
        if tried["status"] == "preview":
            tried = await erp.page_apply({**ask, "key": tried["expect"], "expect": tried["expect"]}, preview=False)
        document = await self.existing(erp, preview["key"])
        if not document:
            raise ValueError("提交结果待核，请按原凭证号重新查询")
        bill = DIRECT[self.record_type][4]
        opened = any(row["doctype"] == bill for row in tried.get("documents") or ())
        refused = next((row["after"] for row in tried.get("changes") or () if "请会计补开" in str(row.get("after"))), "")
        return self.confirm_amounts(document, preview, request), f"已入账，{'应收' if bill == 'Sales Invoice' else '应付'}一起开了" if opened else f"已入账。{refused}".rstrip("。")


_FACT_LABELS = {"original": "原单号", "voucher": "原件上的凭证号", "lines": "对应的原单明细行"}


async def record_movement(*, record_type: str, payload: dict[str, Any], message: Any, db: Any = None,
                          source_kind: str = "", dry_run: bool = False, batch: dict[str, Any] | None = None, prepared: Any = None) -> dict[str, Any]:
    """读单记发货、收货、订单、退货、折让的写入口，同一凭证号只记一张。发货、收货有没有订单都行，货单和应收应付一次办成
    （``native_direct``）；订单只记订单，后来的话改原来那张（``native_orders``）；退货、折让、退给供应商的记在原应收应付上减（``native_returns``）。

    ``batch``：一条读数里报了几家采购的，查重时几家一起对（见 ``native_direct.seen_before``）；``held`` 是几家攒着一起交的动作，
    带着它真记只攒不交，几家齐了由叫它的那边交一次（要么都记要么都不记），交完照每一家的回执补挂原图。
    ``prepared``：按批号、按克重出货的公司，发货单已经由库存那边拼好（``native_direct.Prepared``），这里不再认货品、认仓、拼单。

    谁来办就用谁的账本权限：能建目标单的走整张预演；没有记账权限的读单账号预演只核往来方、货品、价、行和余量，
    并交回 no_write_right 停下来等人点，真记时由点“按原样入账”的本人再完整预演一遍。"""

    from backend.architecture.profile_registry import get_runtime_registry
    from backend.config import settings
    from backend.kernel.runtime.public import current_acting_agent
    from . import native_direct as direct, native_orders as orders, native_returns as returns, paper_total

    resolve = get_runtime_registry().resolve_capability
    ledger = "platform.operations.composition"
    asked_as = record_type
    if record_type == "purchase_receipt" and payload.get("not_receipt") == "return_to_supplier":  # 退给供应商：从原收货单退货、原应付上减，和客户退货同一条路
        record_type = "purchase_return"
    action = next(item for capability in ("procurement.receiving", "sales.fulfillment")
                  for item in resolve(capability, "native_actions")() if item.record_type == record_type)
    try:
        request = Movement.model_validate({"record_type": record_type, **{
            key: [{name: value for name, value in row.items() if value not in (None, "")} for row in value]
            if key == "lines" else value
            for key, value in payload.items() if key in Movement.model_fields and value not in (None, "")}})
        if record_type == "sales_return" and request.goods_received in ("no", "never"):  # 货没到：先不退货，只在原应收上减
            action = replace(action, target="Sales Invoice")
        result = {"type": asked_as, "created": 0, "erp_doctype": action.target, **({"dry_run": True} if dry_run else {})}
    except ValidationError as exc:
        first = exc.errors()[0]
        field = str(first["loc"][0]) if first["loc"] else "lines"
        own_words = str((first.get("ctx") or {}).get("error") or "") or f"缺{_FACT_LABELS.get(field, field)}，或写法不对"
        return {"type": asked_as, "created": 0, "erp_doctype": action.target, "error": own_words, "observed_value": {"say": own_words},
                "risk_code": "source_required_field_missing", "error_field": field, **({"dry_run": True} if dry_run else {})}
    store = resolve("platform.source_ingress.composition", "message_store")
    # 照片和后补的一句话是同一批里的几条消息，都挂到单上。记账前先取好：记成以后再取，取不到会把已记成的单报成没记上。
    # 邮件来的订单没有群消息号，只按客户订单号认。
    said_in = [int(message.id)] if message else []
    numbers = sorted({*said_in, *(int(value) for value in payload.get("source_message_ids") or [])})
    pages = payload.get("earlier_pages") and await direct.earlier_pages(payload["earlier_pages"])  # 合进来的前几页：照片和单子也挂到那几条消息上
    numbers = sorted({*numbers, *(int(page.wechat_message_id) for page in pages or ())})
    sources = {} if dry_run else await store.get_messages(numbers)
    photos = [source for source in sources.values() if (source.source or {}).get("media")]
    group = [number for number, source in sources.items() if source not in photos and source.msg_type in ("image", "mixed")]  # 微信群里的图，原件不随收件存
    erp, evidence, company = resolve(ledger, "ErpClient").from_settings(), [], settings.erpnext_company
    party_role = direct.role_of(record_type)
    ordering, crediting = action.target in orders.ORDERS, action.target == "Sales Invoice"  # 后者只减应收、不动货：折让，或货还没到的退货
    batch = dict(batch or {})
    held, asker = batch.pop("held", None), batch.get("record_type") or asked_as
    name, recorded, booked, told, original, guessed, cash, receipt, paying, filled = None, False, {}, "", None, [], "", "", None, {}
    def pending():
        # 合交的 ref 在 hold 里按动作起点加后缀。回执直接对号，不能再把每一家当新消息重跑。
        async def finish(client, created):
            papers = []
            for step in held[start:end]:
                ref = step.get("ref", "")
                kind = step.get("doctype")
                if step["op"] == "bill_goods":
                    kind = _MONEY[kind]
                elif step["op"] == "receive_payment":
                    kind = "Payment Entry"
                elif not (step["op"] == "create" and (kind in (action.target, "Purchase Invoice", "Sales Invoice", "ToDo"))):
                    continue
                if ref:
                    papers.append((kind, created[ref]))
                    if created.get(ref + "c"):
                        papers.append(("Payment Entry", created[ref + "c"]))
            primary = name or created.get(f"goods_{start}")
            if primary:
                papers.insert(0, (action.target, primary))
            papers = list(dict.fromkeys(papers))
            kind, primary = papers[0]
            attached = [await store.attach_receipt(client, source, kind, doc) for source in photos for kind, doc in papers]
            if group:
                await resolve(ledger, "attach_group_photos")(client, group, papers)
            if numbers:
                await store.link_documents([(kind, doc, numbers) for kind, doc in papers])
            return {"erp_doctype": kind, "erp_docname": primary, "erp_documents": papers, "cash_ref": dict(papers).get("Payment Entry", ""),
                    **({"evidence": "attached" if set(attached) == {"attached"} else "pending_evidence"} if attached else {})}

        end = len(held)
        return {**result, "created": 1, "deduplicated": False, "no_write_right": False, "look_first": guessed, "finish": finish}

    start = len(held or ())
    if request.only == "late_bill":
        action = replace(action, source="Purchase Receipt")
    try:
        if record_type == "purchase_return" and request.original and await erp.get("Purchase Receipt", request.original, live=True) is None:
            action = replace(action, source="Purchase Invoice", target="Purchase Invoice")  # 不管库存的没有收货单，选的是那张应付
        grant = not dry_run or (await erp.read_method_get(
            "frappe.client.has_permission", doctype=action.target, docname="", perm_type="create")).get("has_permission")
        original = await erp.get(action.source, request.original, live=True) if request.original and not request.amending else None
        said = payload.get(f"{party_role}_code")
        if original:
            direct.same_party(said, original, party_role)
        if not prepared:
            request = await direct.settle_items(erp, request, original, creatable=record_type in direct.DIRECT)
            request = await direct.settle_warehouses(erp, request, company)
        if record_type == "purchase_receipt" and await direct.off_stock(erp, request):
            action = replace(action, target="Purchase Invoice")
        elif record_type == "purchase_return" and (crediting := action.target == "Purchase Invoice" or await direct.off_stock(erp, request)):  # 买来就记费用的，没有库存可退，只减应付
            action = replace(action, source="Purchase Invoice", target="Purchase Invoice")
        result["erp_doctype"] = action.target
        if request.amending:
            linked = {document for source in (await store.get_messages(numbers, with_links=True)).values() for doctype, document in source.links if doctype == action.target}
            name, recorded, told, guessed = await orders.change(
                erp, request, target=action.target, company=company, party=said or payload.get(f"{party_role}_name"), said=said,
                preview=dry_run, grant=grant, linked=sorted(linked))
            preview = {"status": "recorded" if recorded else "preview"}
        else:
            party = original.get(party_role) if original else prepared.doc[party_role] if prepared else await direct.ledger_party(db, payload, party_role)
            request.occurrence = message and f"wechat:{message.id}:" + digest_json(sorted(
                [line.item_code or line.item_name or line.line, str(line.qty and line.qty.normalize())] for line in request.lines) + ([batch["index"]] if batch.get("index") else []))
            key = action.key(company, party, request) + (":ahead" if crediting and record_type == "sales_return" else "")
            masters, money, doc, claim, billing, due, gap, fixed = [], None, None, None, None, None, "", None
            # 先认这次是不是记过，没记过才去找原单：刚好发完、退完以后再回头找，原单上已经没有余量，会认不出来。
            seen = await direct.seen_before(erp, request, message, target=action.target, company=company, party=party,
                                            day=direct.business_day(payload, message, original), key=key, batch=batch)
            if seen["target"] != action.target:  # 早先只开了应付的那张
                action = replace(action, target=seen["target"])
                result["erp_doctype"] = action.target
            changed = ordering and seen.get("kind") == "number"  # 同一个订单号、写的不一样：说清哪里不一样，下面选上那张就能改
            if seen["status"] == "ask" and not changed and seen["kind"] not in ("paper", "alike"):
                raise direct.likely_recorded(seen, action.target)
            recorded_doc = await erp.get(action.target, seen["names"][0], live=True) if changed or seen["status"] == "recorded" else None
            if pages and not recorded_doc and (gone := [page for page in pages if page.review_status != "pending"]):
                raise direct.NeedsAnswer(f"前面那 {len(gone)} 页停着的那件，刚刚有人已经处理了。先看那几页记成了哪张：记过了就把这页补进去，不要另记一张")
            key = (recorded_doc or {}).get("bizhub_source_key") or seen.get("key") or key
            cash_key = direct.cash_key(recorded_doc) if recorded_doc else key
            collect = partial(direct.take_cash, erp, request, message, db=db, party=party, key=cash_key, seen=seen, company=company, asker=asker, writes=grant)
            if not recorded_doc and (action.target == "Purchase Receipt" or request.goods_received == "damaged"):
                request = await direct.settle_rejects(erp, request, company)
            if not recorded_doc or crediting and record_type == "sales_return":
                if record_type not in direct.DIRECT:
                    request, original, told = await returns.settle(erp, request, original, source=action.source, company=company, party=party, messages=said_in)
                elif original and not request.only:
                    if seen["status"] == "ask":  # 像是记过的先问是不是同一张：就是记过的那张把订单发完了，先对订单行只会说“已经办完了”（#5281）
                        await direct.require_distinct_movement(
                            erp, request, {direct.DIRECT[record_type][0]: party, "items": [{"item_code": line.item_code} for line in request.lines]}, seen, target=action.target,
                            day=direct.business_day(payload, message, original), order=original, unpriced=[], collect=collect, company=company, asker=asker)
                    request = await direct.settle_rows(erp, request, original, action.progress)
                day = direct.business_day(payload, message, original)
            if recorded_doc:
                name, recorded, preview = recorded_doc["name"], True, {"status": "recorded", "document": recorded_doc["name"]}
                if ordering and not seen.get("own") and (differs := orders.compare(request, recorded_doc, target=action.target)[2]):
                    raise direct.NeedsAnswer(f"订单号 {request.voucher} 已经记在 {name}，这次不一样：{'；'.join(differs)}。"
                                             + ("要照这次的改，在下面选上那张订单" if direct.answerable("original", asker) else "要照这次的改，到账本的那张订单上改，改完点“不入账”")
                                             + "；是另一张，把订单号改对再入账")
                if changed:
                    raise direct.likely_recorded(seen, action.target)
                if not seen.get("same"):  # 同源重送也要核原单是否还缺应收应付和现结收款
                    await direct.ask_unbilled(erp, request, recorded_doc, seen, party=party, day=direct.business_day(payload, message, original), collect=collect, company=company, asker=asker)
                if record_type == "delivery" and request.tracking_no and grant and not dry_run:  # 同一条消息再读，这回看清了快递单号：补到原单的空栏，有号的不动
                    late, _ = await resolve("sales_settlement.waybill-backfill", "late_waybill_actions")([(action.target, recorded_doc)], tracking_no=request.tracking_no, logistics_requirement=None)
                    if late:
                        await direct.carry_out(erp, [name, request.tracking_no], late, preview=False)
                if seen.get("same") and grant:  # 答了是同一张：没开过的应收应付、当场收的钱、空着的单号补上，货不动
                    filled = await direct.fill_in(erp, request, recorded_doc, seen=seen, terms={**direct.bill_terms(request), **(prepared.terms if prepared else {})}, key=key, collect=collect,
                                                  day=direct.business_day(payload, message, original), company=company, preview=dry_run, held=None if dry_run else held)
                    if "held" in filled:
                        return pending()
                    booked, receipt = dict(filled), filled.get("Payment Entry", "")
                if request.received_amount and grant and not seen.get("same"):  # 上回单子记成了、收款没跟上，或者后来才说是当场收的，补上
                    cash, receipt, _ = await collect(day=direct.business_day(payload, message, original), delivery=name, preview=dry_run)
            elif crediting:
                money, doc = await returns.credit_only(erp, request, original)
            elif original and request.only in ("bill", "late_bill"):
                money, doc = direct.bill_from(request, original)
            elif prepared:
                if stopped := await direct.open_prices(erp, prepared, company=company, party=party, likely=seen["status"] == "ask"):
                    return {**result, **stopped}
                doc, day = prepared.doc, prepared.doc["posting_date"]
                doc.update(direct.blank_numbers(request, {"doctype": action.target, **doc}))
            elif ordering or not original:
                doc, masters = await direct.draft(erp, request, target=action.target, company=company, party=party, day=day, asker=asker, likely=seen["status"] == "ask")
                told = orders.finish_order(request, doc, target=action.target, day=day) if ordering else ""
                # 没有订单、原件又没写单价，用的是账上的价：直接记也要先给人看一眼（所有者 12-24“缺东西的停下来问”）。订单也停：
                # 照订单发货时按订单价开应收，不再停。
                guessed = direct.unpriced_text(request, doc["items"])
            elif grant:
                preview, doc = await action.preview(erp, request, company, key=key)
            else:
                preview = await action.suggest(erp, request, company)
                doc = {"company": company, "customer": original.get("customer"), "supplier": original.get("supplier"), "items": preview["lines"]}
            if not recorded:
                if grant and not money and record_type in ("purchase_receipt", "purchase_order") and request.only != "late_bill":
                    choices = await erp.read_method_get("bizhub_erp.vat_split.supplier_choices", company=company, supplier=party)
                    if choices:
                        if request.tax_category not in choices.values():
                            # 只能问本人。按缺字段交回重读，会把六个选项改写成一句没有答法的话。
                            raise direct.NeedsAnswer(f"{party}开专票吗？开几个点？", code="confirm_before_write", field="tax_category",
                                owner_answers={label: direct.filled(tax_category=category) for label, category in choices.items()})
                        doc["taxes_and_charges"] = request.tax_category
                preview = {"status": "preview", "doctype": action.target, "lines": doc["items"], "affects_stock": action.target != "Purchase Invoice" and not (ordering or crediting)}
                if record_type in direct.DIRECT and not money and action.target != "Purchase Invoice":
                    billing = await direct.bill_for(erp, request, doc, target=action.target)
                ahead = bool(billing and billing["ahead"])
                if record_type in direct.DIRECT and not money and grant and not prepared and request.only != "goods":
                    due, gap, fixed = await paper_total.settle_total(erp, request, doc, lambda was: direct.book(
                        erp, doc, target=action.target, key=key, note="核合计", message_id=None, day=day, masters=masters, money=None, preview=True, fixed=was, trial=True), link=action.link, early=ahead)
                    if fixed and billing:  # 优惠、税摊进了单价，要开的数跟着变
                        billing = await direct.bill_for(erp, request, doc, target=action.target)
                await direct.require_distinct_movement(erp, request, doc, seen, target=action.target, day=day,
                                                       order=original or prepared and doc if record_type in direct.DIRECT else None, unpriced=guessed, collect=collect, company=company, asker=asker)  # 拼好的已经逐行认过订单，不再问是哪张
                if crediting:
                    told, doc = told + returns.credit_text(request, money), None
                elif action.is_return:
                    money = await returns.credit_for(erp, request, original, tuple(row.get(action.link) for row in doc["items"]))
                    told += ("货从库存里减掉，" if record_type != "sales_return" else "货退回仓库，" if request.goods_received != "damaged" else "坏了不能卖的，退进" + "、".join(sorted({line.warehouse.rpartition(" - ")[0] or line.warehouse for line in request.lines})) + "，"
                             if all(line.warehouse for line in request.lines) else direct.NO_REJECTS + "，") + returns.credit_text(request, money)
                elif money:  # 只补应付，货不动
                    money["doc"].update({"remarks": None, **direct.bill_terms(request)})  # 收货单上“估价、待发票”那句不带到有了发票价的应付上
                    told, doc = direct.ready_text(request, doc), None
                else:
                    terms = direct.bill_terms(request) if record_type in ("delivery", "purchase_receipt") else {}
                    terms.update(prepared.terms if prepared else {})
                    money = billing and {**billing, "doc": terms, "due": None if ahead else due}
                    billed = action.target == "Purchase Receipt" and not request.only and money and not ahead and await direct.billed_before(erp, request, doc, day=day, message=message)
                    if billed:
                        request.remarks = "；".join(filter(None, (request.remarks, f"应付在{direct.billed_when(billed)}已经记过（{billed['name']}），这张只记入库；不是同一笔的，再补记一张应付")))
                    money = money if money and money["amount"] and not billed else None
                    if action.target == "Purchase Invoice":
                        doc.update(terms)
                    elif request.paid_by and not money:
                        raise direct.NeedsAnswer(f"这张没有新开的应付可以转成欠{request.paid_by}：应付早就记过了，或者没有金额。把“谁先垫的钱”清空再入账，垫的那笔请会计另转")
                    claim = request.paid_by and await direct.claim_for(
                        resolve(ledger, "ErpClient").for_reader_records(), request, supplier=payload.get("supplier_name") or party, day=day)
                    cash = direct.spot_text(money)
                    if request.received_amount and grant:  # 收款有话要问，在货单记进去之前问
                        cash, _, paying = await collect(day=day, preview=True)
                    told = "；".join(filter(None, [direct.ready_text(request, doc), gap, ahead and "订单上早开过票的数先抵掉，这次只开没开过的", cash, request.paid_by and f"{request.paid_by}垫的钱，记完再请老板批准，转成欠他的", billed and f"应付早记过了（{billed['name']}），这次只记入库", told]))
                voucher = f"{'客户订单号' if record_type == 'sales_order' else '凭证'} {request.voucher}" if request.voucher else ""
                if doc and not ordering and not prepared:
                    if action.is_return:  # 账本把原单的钟点和承运商也抄过来。隔天退的记当天 0 点：消息多半晚发，照发消息的钟点，当天早些时候又领用、再发的会说还没入库。和原单同一天的照原单的钟点，不许早过它
                        doc.update({"transporter": None, "transporter_name": None, **({"posting_time": "00:00:00"} if day > str(original["posting_date"])[:10] else {})})
                    remarks = "；".join(filter(None, (voucher, request.remarks)))
                    doc.update({"remarks": remarks} if action.target == "Purchase Invoice" else {"lr_no": request.tracking_no or None, **(
                        {"instructions": "；".join(filter(None, (action.is_return and (request.remarks or "").replace("凭证 ", "凭证"), voucher)))} if action.target == "Delivery Note" else {"supplier_delivery_note": request.voucher, "remarks": remarks})})
                if grant:
                    book = partial(direct.book, erp, doc, target=action.target, key=key, message_id=next(iter(said_in), None), day=day, masters=masters, money=money, claim=claim, cash=paying, due=due, fixed=fixed, prepared=prepared,
                                   note="，".join(filter(None, ("读单记入", voucher or not prepared and "原件没有凭证号", gap))) + (f"，{told}" if ordering and "没写交期" in told else "") + (f"。{request.remarks}" if ordering and request.remarks else ""))
                    booked = await book(preview=dry_run, held=None if dry_run else held)
                    if held is not None and not dry_run:
                        return pending()
                name = None if dry_run else booked.get(action.target) or (await action.existing(erp, key))["name"]
                receipt = "" if dry_run else booked.get("Payment Entry", "")
            if not dry_run and request.goods_received == "no" and crediting or request.paid_by and (recorded or not dry_run):
                records = resolve(ledger, "ErpClient").for_reader_records()
                try:
                    if not request.paid_by:
                        await returns.await_goods(records, original, request, key=key)
                    elif (todo := await direct.lent_claim(erp, records, request, name, target=action.target, preview=dry_run)) and not dry_run:
                        for source in photos:  # 小票也挂到待办上，老板对着它批
                            await store.attach_receipt(records, source, "ToDo", todo)
                finally:
                    await records.close()
        if name and (not dry_run or recorded):
            bill_type = _MONEY.get(action.target) or action.target
            more = booked.pop("credits", ())  # 一次退的货开在几张应收上，各减各的，都挂上
            if recorded and (bill := _MONEY.get(action.target) or crediting and action.target) and grant:  # 上回记完、图还没挂就断了的，应收应付上的这回补上
                rows = await erp.list(bill, fields=["name"], live=True, filters=[["docstatus", "=", 1], ["is_return", "=", int(crediting or action.is_return)], ["name", "!=", name],
                    ["bizhub_source_key", "like", f"{key.partition('~')[0].partition(':bill')[0]}%"] if crediting or action.is_return else ["bizhub_source_key", "=", key]])
                more = sorted({row["name"] for row in rows}) if crediting or action.is_return else ()
                booked = {} if more else {**booked, **{bill: row["name"] for row in rows}}
                if action.target == "Delivery Note" and not action.is_return:  # 当场收的那笔也是一起记的
                    booked.update({"Payment Entry": row["name"] for row in await erp.list("Payment Entry", fields=["name"], live=True, filters=[["docstatus", "=", 1], ["bizhub_source_key", "like", f"{cash_key}:cash%"]])})
            papers = [*{**booked, action.target: name}.items(), *((bill_type, credit) for credit in more)]  # 一起记的每一张都挂上原图，不只货单
            evidence = [await store.attach_receipt(erp, source, doctype, document) for source in photos for doctype, document in papers] if not dry_run else []
            if group and not dry_run:
                await resolve(ledger, "attach_group_photos")(erp, group, papers)
    except resolve(ledger, "LedgerStockShortage") as exc:
        if prepared:  # 批号、克重都是核过的，不会是人工、运费：照原来的等库存走
            raise
        # 当初把人工、运费建成了要管库存的货：从来没进出过库、有人认了是人工的，改成不管库存，接着记（#5072）。读单自己不改。
        records = resolve(ledger, "ErpClient").for_reader_records()  # 点的人多半看不了库存流水
        try:
            unmoved = await direct.never_stocked(records, request)
            work = {index: request.lines[index].item_code for index in unmoved if request.lines[index].kind == "service"}
            if work and (erp.replica_identity or current_acting_agent() == "duty_desk"):
                if dry_run:
                    return {**result, "created": 1, "look_first": guessed, "observed_value": {"say": f"先把{'、'.join(work.values())}改成不管库存，再照原样记"}}
                now = {code: await direct.unstock(erp, code) for code in dict.fromkeys(work.values())}
                return await record_movement(record_type=asked_as, message=message, db=db, source_kind=source_kind, payload={**payload, "lines": [
                    {**row, "item_code": now[work[index]], "line": None} if index in work else row for index, row in enumerate(payload["lines"])]}, batch=batch)
        except resolve(ledger, "LedgerError") as refusal:
            return direct.refused(result, refusal, field="lines")
        finally:
            await records.close()
        # 不走“等库存”那条：小公司多半是入库还没补记，直接停成一张写明缺多少的卡，补完再点一下就记。
        named = "、".join(f"第 {index + 1} 行“{request.lines[index].item_name or request.lines[index].item_code}”" for index in unmoved)
        return {**result, "error": str(exc), "risk_code": "owner_lifecycle_conflict", "error_field": "lines",
                "observed_value": {"unmoved": unmoved, "say": f"库存不够，这张没记：{resolve(ledger, 'refusal_text')(exc).rstrip('。.')}。货在别的仓，先到“库存”里调拨过来；还没入库的，先补记入库；数量写错了就改。弄好再点。"
                                   + (f"{named}从来没进过库：要是人工、安装、运费这类，在下面选成“人工、运费这类”再点，以后都不管它的库存，这张接着记。" if unmoved else "")}}
    except (PermissionError, ValueError, resolve(ledger, "LedgerError")) as exc:
        return direct.refused(result, exc, field=getattr(exc, "field", None) or ("lines" if isinstance(exc, direct.NeedsAnswer) else "original"))
    finally:
        await erp.close()
    if name and numbers and not dry_run:
        await store.link_documents([(doctype, document, numbers) for doctype, document in papers])
    return {**result, "created": int(not recorded or bool(cash or filled)), "deduplicated": recorded and not cash and not filled, "erp_docname": name, "cash_ref": receipt, "movement_preview": preview,
            "erp_documents": papers if name and (not dry_run or recorded) else [],
            "no_write_right": not grant and not recorded, "look_first": not recorded and guessed,
            **({"observed_value": {"say": f"读好了，还没记。{told}。对着原图看一眼：对就按原样入账，不对就改了再入账。"}} if dry_run and not recorded else {}),
            **({"evidence": "attached" if set(evidence) == {"attached"} else "pending_evidence"} if evidence else {})}
