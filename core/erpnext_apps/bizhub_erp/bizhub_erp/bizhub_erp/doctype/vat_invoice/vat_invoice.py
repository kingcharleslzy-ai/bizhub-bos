"""增值税票归档票面、原件与逐单分配。"""

from collections import Counter
from contextvars import ContextVar
import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from bizhub_erp.attention_keys import PROCUREMENT_WATCH, SALES_WATCH, VAT_ALLOCATION_REMAINDER, VAT_SOURCE_CONFLICT, fingerprint, todo_key

invoice_replacement = ContextVar("invoice_replacement", default=None)
# 销项票的“没挂完”和“等红字发票”共用一个待办编号，靠这个原因分开：不分，挂上一部分就会被改写成“开票后降了价”。
WAITING_RED = "等红字发票"


def cents(value) -> int:
	"""金额取到分的整数（比较金额一律按分，不用浮点直接比）。"""
	return int(round(flt(value, 2) * 100))

# 方向 → 对方类型、能分到的单据类型
DIRECTIONS = {
	"销项": ("Customer", "Sales Invoice", "customer"),
	"进项": ("Supplier", "Purchase Invoice", "supplier"),
}


def check_void_vat_allocations(status, rows, previous=()):
	if status != "已作废":
		return
	_only_reduce(rows, previous, "作废的票不能再分配")


def _only_reduce(rows, previous, reason):
	before = {(row.reference_doctype, row.reference_name): abs(cents(row.allocated_amount)) for row in previous}
	for row in rows:
		target = row.get("reference_doctype"), row.get("reference_name")
		if target not in before or abs(cents(row.get("allocated_amount"))) > before[target]:
			frappe.throw(reason)


def original_claim(doc, number):
	# 红票到时还没有原单，只能按税局明示的蓝号和双方身份认回原待核；不读待办描述，不按金额配。
	return fingerprint(doc.get("payer_entity"), doc.get("direction"), doc.get("party_tax_id"), number)


def waiting_reds(blue):
	if blue.get("is_return") or not blue.get("party_tax_id") or blue.get("invoice_status") == "已作废":
		return []
	claim = original_claim(blue, blue.get("invoice_no"))
	names = frappe.get_all("ToDo", {"status": "Open", "reference_type": "VAT Invoice",
		"bizhub_todo_key": ["like", f"%:{VAT_SOURCE_CONFLICT}:%:{claim}"]}, pluck="reference_name")
	return frappe.get_all("VAT Invoice", {"name": ["in", names], "docstatus": 1, "is_return": 1,
		"return_against": ["is", "not set"], "invoice_status": ["!=", "已作废"], "direction": blue.get("direction"),
		"payer_entity": blue.get("payer_entity"), "party_tax_id": blue.get("party_tax_id")}, pluck="name") if names else []


def room(row, *, capacity=False):
	"""剩余可分金额。红字已经分给退货单的部分已抵原账，不能再减一次。"""
	if row.invoice_status in ("已作废", "已红冲-全额") or waiting_reds(row):
		return 0
	reds = frappe.db.get_values("VAT Invoice", {"return_against": row.name, "docstatus": ["in", [1, 2]], "is_return": 1},
		["docstatus", "invoice_status", "unallocated_amount"], as_dict=True, for_update=capacity)
	if row.invoice_status == "已红冲-部分" and not reds:
		return None  # 只知道有红字，缺少实票，不能把票面当余额。
	left = cents(row.grand_total if capacity else row.unallocated_amount)
	return (left + sum(cents(r.unallocated_amount) for r in reds if r.docstatus == 1 and r.invoice_status != "已作废")) / 100


class VATInvoice(Document):
	def validate(self):
		self.party_type = DIRECTIONS[self.direction][0]
		self._validate_unique()
		self._validate_return()
		self._validate_allocations()

	def before_update_after_submit(self):
		self._validate_allocations()

	def on_submit(self):
		self.watch_red_invoice(again=self.amended_from)
		if self.return_against:
			from bizhub_erp.tax_list import list_loose
			list_loose(self, "on_submit")

	def on_update_after_submit(self):
		self.watch_red_invoice(new=self.flags.price_cut)
		# 票全挂上了，“没有应付可分”那条跟着关：留着，值班台照它去补应付，费用就记两遍（#5134）。
		for name in [] if self.beyond_tolerance else frappe.get_all("ToDo", {"status": "Open", "bizhub_todo_key": todo_key(PROCUREMENT_WATCH, VAT_ALLOCATION_REMAINDER, self.name)}, pluck="name"):
			todo = frappe.get_doc("ToDo", name).update({"status": "Closed"})
			todo.flags.bizhub_close_reason = "票已经全部挂上"
			todo.save(ignore_permissions=True)

	def on_cancel(self):
		self.watch_red_invoice(again=True)

	def watch_red_invoice(self, new=False, again=False):
		"""开票后降了价：票比账上多出来的那截挂一条关注，写明多多少；红字票、票状态、挂接一变就重算，对上了自己关（#5043）。
		红字先抵这张票上各单的退货，多的才算冲降价：不然替别的单退货开的红字，会把这条悄悄关掉。"""
		from bizhub_erp.api import active_role_recipients
		from bizhub_erp.money_common import _tail

		vat = frappe.get_doc("VAT Invoice", self.return_against) if self.return_against else self
		key, old = (todo_key(SALES_WATCH, VAT_ALLOCATION_REMAINDER, name) for name in (vat.name, vat.amended_from))
		name, status, reason = frappe.db.get_value("ToDo", {"bizhub_todo_key": key}, ["name", "status", "bizhub_watch_reason"], order_by="creation desc") or (None, None, None)
		# 自己关掉的，红字作废、原票改过重开时再挂起来；人看过关掉的，平常改动不再翻出来。
		if status != "Open" and not new and not (
				again and frappe.db.exists("ToDo", {"bizhub_todo_key": ["in", [key, old]], "bizhub_watch_reason": WAITING_RED})):
			return
		red = sum(frappe.get_all("VAT Invoice", {"return_against": vat.name, "docstatus": 1}, pluck="unallocated_amount"))
		for row in vat.allocations:
			for back in frappe.get_all("Sales Invoice", {"return_against": row.reference_name, "docstatus": 1}, ["name", "grand_total"]):
				red -= back.grand_total - sum(frappe.get_all("VAT Invoice Allocation", {"reference_name": back.name, "docstatus": 1}, pluck="allocated_amount"))
		red = min(flt(red, 2), 0)
		left = max(flt(vat.unallocated_amount + red, 2), 0) if vat.docstatus == 1 and vat.invoice_status != "已作废" else 0
		if status != "Open" and not left:
			return
		if status == "Open" and reason != WAITING_RED and not new:   # “没挂完”那条：剩的进了尾差、票作废或全额红冲才关，别的变动不碰，不改写成“开票后降了价”
			if left > _tail(vat.party_type, vat.party) and vat.invoice_status != "已红冲-全额":
				return
			left = 0
		todo = frappe.get_doc("ToDo", name) if status == "Open" else frappe.new_doc("ToDo", bizhub_todo_key=key,
			reference_type="VAT Invoice", reference_name=vat.name, allocated_to=active_role_recipients(["Accounts User"])[0])
		todo.update({"status": "Open", "bizhub_watch_reason": WAITING_RED, "description": f"对象：{vat.party_name or vat.party} 的销项票 {vat.invoice_no}"
			f"<br>原因：开票后降了价，票比账上多 {left:,.2f} 元{'（开过的红字已扣掉）' if red else ''}，等红字发票。"} if left else {"status": "Closed"})
		todo.flags.bizhub_close_reason = "票和账对上了"
		todo.save(ignore_permissions=True)

	def _validate_unique(self):
		"""同一主体、同一方向、同一票号只能有一张有效单；来源键也只能有一张有效单。"""
		filters = {"docstatus": 1, "name": ["!=", self.name]}
		same = frappe.db.get_value(
			"VAT Invoice",
			{**filters, "payer_entity": self.payer_entity, "direction": self.direction, "invoice_no": self.invoice_no},
		)
		if same:
			frappe.throw(_("{0} 的{1}票 {2} 已经记在 {3}").format(
				self.payer_entity, self.direction, self.invoice_no, same))
		if self.bizhub_source_key and frappe.db.get_value(
				"VAT Invoice", {**filters, "bizhub_source_key": self.bizhub_source_key}):
			frappe.throw(_("来源键 {0} 已有有效单").format(self.bizhub_source_key))

	def _validate_return(self):
		if self.is_return and flt(self.grand_total) >= 0:
			frappe.throw(_("红字票的价税合计应为负数"))
		if not self.is_return and flt(self.grand_total) <= 0:
			frappe.throw(_("蓝字票的价税合计应为正数"))
		if self.return_against:
			original = frappe.db.get_value(
				"VAT Invoice", self.return_against, ["payer_entity", "direction"], as_dict=True)
			if not original or (original.payer_entity, original.direction) != (self.payer_entity, self.direction):
				frappe.throw(_("原票必须是同一主体、同一方向的增值税发票"))

	def _validate_allocations(self):
		reference_doctype, party_field = DIRECTIONS[self.direction][1:]

		sign = 1 if flt(self.grand_total) > 0 else -1
		seen = {}
		total = 0.0
		prefix = "sales_invoice_allocations:" if self.direction == "销项" else "procurement_invoice_allocations:"
		before = self.get_doc_before_save()
		if not before and self.amended_from:
			before = frappe.get_doc("VAT Invoice", self.amended_from, check_permission="read")
		identity = ("company", "direction", "party", "payer_entity")
		fields = ("bizhub_line_key", "reference_doctype", "reference_name", "allocated_amount")
		same_identity = before and all(before.get(field) == self.get(field) for field in identity)
		previous = before.allocations if same_identity else ()
		# A native amendment keeps the allocation row and amount, including split migration rows.
		by_name = {row.name: row for row in self.allocations}
		previous = [frappe._dict(row.as_dict()) for row in previous]
		for old in previous:
			row = by_name.get(old.name)
			if not row or row.reference_name == old.reference_name or row.reference_doctype != reference_doctype:
				continue
			if any(old.get(field) != row.get(field) for field in ("reference_doctype", "allocated_amount", "bizhub_line_key")):
				continue
			target = frappe.get_doc(reference_doctype, row.reference_name, for_update=True, check_permission="read")
			if (target.docstatus == 1 and (target.amended_from == old.reference_name
					or invoice_replacement.get() == (reference_doctype, old.reference_name, target.name)) and target.company == self.company
					and self.party and target.get(party_field) == self.party):
				old.reference_name = row.reference_name
		original_rows = Counter(tuple(row.get(field) for field in fields) for row in previous)
		if self.direction == "进项" and self.invoice_status == "已作废":
			check_void_vat_allocations(self.invoice_status, self.allocations, previous)
		targets = {}
		for row in self.allocations:
			key = tuple(row.get(field) for field in fields)
			unchanged = original_rows[key] > 0
			if unchanged:
				original_rows[key] -= 1
			recorded = unchanged and str(row.get("bizhub_line_key") or "").startswith(prefix)
			if row.reference_doctype != reference_doctype:
				frappe.throw(_("第 {0} 行：{1}票只能分到 {2}").format(
					row.idx, self.direction, reference_doctype))
			if row.reference_name in seen and not (recorded and seen[row.reference_name]):
				frappe.throw(_("第 {0} 行：{1} 重复分配").format(row.idx, row.reference_name))
			seen[row.reference_name] = recorded
			if flt(row.allocated_amount) == 0 or (flt(row.allocated_amount) > 0) != (sign > 0):
				frappe.throw(_("第 {0} 行：分到的金额不能为零，正负要和票面一致").format(row.idx))
			if not unchanged:
				target = frappe.get_doc(reference_doctype, row.reference_name, for_update=True, check_permission="read")
				if target.docstatus != 1:
					frappe.throw(_("第 {0} 行：{1} 不是有效（已提交）的单据").format(row.idx, row.reference_name))
				if target.company != self.company:
					frappe.throw(_("第 {0} 行：{1} 不在同一本账").format(row.idx, row.reference_name))
				if not self.party or target.get(party_field) != self.party:
					frappe.throw(_("第 {0} 行：{1} 的对方不是 {2}").format(row.idx, row.reference_name, self.party))
				targets.setdefault(row.reference_name, (row.idx, target))
			total += flt(row.allocated_amount)
		self._validate_target_capacity(reference_doctype, targets)
		# 起算日前已分：挂在起算日及以前老出货上的部分（那些出货在 ERPNext 里没有销售单），算进已分配
		before = flt(self.allocated_before_cutover)
		if before and (before > 0) != (sign > 0):
			frappe.throw(_("起算日前已分的正负要和票面一致"))
		total += before
		# 按分比（总管 11-18）：先各自取到分再比，差不到一分不误拦
		if abs(cents(total)) > abs(cents(self.grand_total)):
			frappe.throw(_("分配合计 {0} 超过票面 {1}").format(total, self.grand_total))
		# 已挂后才来红字只待核，不动旧账。新挂、换单都要核实扣红字后的上限，旧单只减可放开。
		if sign > 0 and targets and cents(total) > cents(room(self, capacity=True)):
			_only_reduce(self.allocations, previous, _("已超出扣除红冲后可分配的金额，请核对原票和红字票"))
		self.allocated_total = total
		self.unallocated_amount = flt(self.grand_total) - total

	def _validate_target_capacity(self, reference_doctype, targets):
		"""这次新分或改分到的每张单：各张有效税票分到它的合计（红票按负数抵）不超过它的金额。
		为什么（C210b，#3760）：上面只核本票分配合计不超本票票面，几张票各自没超、累计分到同一张应付单／销售单可以超过那张单，
		多出来的进项票额等于凭空记进成本抵扣。基数和自动分配（``money_common._vat_rows_by_date``）、改单时的核对
		（``ledger_apply._check_invoice_capacity``）同一口径：单据价税合计，按分比、看绝对值。本票没动的行（含搬迁照抄的）不重核，
		老账上已超的单只在这次又往上分时才拦。目标单已在上面加行锁，并发分配同一张单会排队，后到的读到先到的分配。"""
		for name, (idx, target) in targets.items():
			mine = sum(flt(row.allocated_amount) for row in self.allocations if row.reference_name == name)
			others = sum(flt(value) for value in frappe.get_all("VAT Invoice Allocation", filters={
				"parenttype": "VAT Invoice", "parentfield": "allocations", "docstatus": 1,
				"reference_doctype": reference_doctype, "reference_name": name, "parent": ["!=", self.name or ""]},
				pluck="allocated_amount"))
			if abs(cents(mine + others)) > abs(cents(target.grand_total)):
				frappe.throw(_("第 {0} 行：{1} 已分到的增值税发票合计 {2} 超过这张单的金额 {3}").format(
					idx, name, flt(mine + others, 2), flt(target.grand_total, 2)))
