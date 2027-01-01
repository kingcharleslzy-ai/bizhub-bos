"""委外加工费：开应付不许超过能计费的片数；收货当下按好片开应付（公司配置 billOnReceipt 可以关）；收齐且开完票的采购订单关掉。"""

from collections import Counter, defaultdict

import frappe
from frappe.database.database import savepoint
from frappe.utils import strip_html

from bizhub_erp.api import active_role_recipients
from bizhub_erp.ledger_apply import BusinessRuleRejected, _active_by_key, _is_frozen_migration, _remind, _submit_purchase_invoice
from bizhub_erp.native_attention import attention_paused, day, settings_for
from bizhub_erp.same_one import AUTO_BILL
from bizhub_erp.stock_attention import quantity
from bizhub_erp.subcontracting import DIRECT_SHIP_OFFSET, HANDOVER, RECEIPT, came_from_last_shop, coating_transit

ORDER = "Subcontracting Order"
PURCHASE = "Purchase Order"
RECEIPT_ITEM = "Subcontracting Receipt Item"
INVOICE_ITEM = "Purchase Invoice Item"


def billable_quantity(order, row, received, ordered, billed=None):
    """这一行可以计费的片数；开票核对和每日巡检共用。received：{仓库: 收到总数，含次品和损耗}。

    - 送回和损耗都算，没加工退回的（收进别的仓）不算；从加工方直接发给客户的也做了，要算。
      为什么：加工方的对账单按做了的片数列，直发客户的也收钱，做坏的另列一行、单价 0（#4791）。
    - 做完没送回、直接转给下一家的，收货收进外协仓，这家的活也做完了，要算（#4791）。
    - 上一家直接转来的单，收货时已按做了的片数开采购行（直接发客户的算，没做的不算），按采购行的数。
    """
    if came_from_last_shop(order.name):
        return quantity(ordered) if any(received.values()) else quantity(0)
    extras = settings_for("procurement").get("extraBillableWarehouseNames", {}).get(order.supplier, ())
    abbr = frappe.get_cached_value("Company", order.company, "abbr")
    warehouses = {row.warehouse, order.supplier_warehouse, *(f"{name} - {abbr}" for name in extras)} - {None, ""}
    back = sum((quantity(received.get(name)) for name in warehouses), quantity(0))
    if order.supplier_warehouse and (billed is None or billed > back):
        transit = coating_transit(order.company, order.supplier_warehouse, item_codes=[row.item_code])[row.name]
        back += quantity(transit["direct_ship_offset"]) + quantity(sum(transit["direct_shipments"].values()))
    return back


def _overbilled_reason(doc, config, invoice):
    if (doc.docstatus != 1 or not doc.get("purchase_order") or not doc.get("transaction_date")
            or day(doc.transaction_date) < day(config["from"]) or doc.supplier not in (config.get("coveredSuppliers") or [doc.supplier])):
        return None
    over = []
    for row in (doc.get("items") or []):
        if not row.get("purchase_order_item"):
            continue
        proposed = [line for line in (invoice.get("items") or [])
                    if line.get("purchase_order") == doc.purchase_order and line.get("po_detail") == row.purchase_order_item]
        if not proposed:
            continue
        returned = Counter()
        for line in frappe.db.get_values(RECEIPT_ITEM, {"docstatus": 1, "subcontracting_order_item": row.name},
                                         ["warehouse", "received_qty"], as_dict=True, for_update=True):
            returned[line.warehouse] += quantity(line.received_qty)
        billed = sum((quantity(value) for value in frappe.db.get_values(INVOICE_ITEM, {
            "docstatus": 1, "purchase_order": doc.purchase_order, "po_detail": row.purchase_order_item,
            "parent": ["!=", invoice.name],
        }, "qty", pluck=True, for_update=True)), quantity(0))
        now = sum((quantity(line.qty) for line in proposed), quantity(0))
        received = billable_quantity(doc, row, returned, frappe.db.get_value(
            "Purchase Order Item", row.purchase_order_item, "qty"), billed + now)
        if billed + now > received:
            counts = (f"{value.normalize():f}" for value in (max(received - billed, quantity(0)), now, received, billed))
            over.append("{} 最多还能开 {}，这次要开 {}（做完的 {}，已开 {}）。".format(row.item_name or row.item_code, *counts))
    return "；".join(over) or None


def validate_invoice(doc, method=None):
    """委外加工费发票提交前核对：已计费数量不能超过已收回、可计费的数量。"""
    if _is_frozen_migration(doc):
        return
    config = {"from": "1900-01-01", **settings_for("procurement")}   # 没配起算日的公司一律核对
    if doc.get("is_return"):
        return
    purchase_orders = sorted({row.purchase_order for row in (doc.get("items") or []) if row.get("purchase_order")})
    if not purchase_orders:
        return
    orders = frappe.get_all(ORDER, filters={"purchase_order": ["in", purchase_orders], "company": doc.company,
                            "supplier": doc.supplier, "docstatus": 1}, pluck="name", order_by="name asc")
    for name in orders:
        order = frappe.get_doc(ORDER, name, for_update=True)
        if reason := _overbilled_reason(order, config, doc):
            frappe.throw(f"委外订单 {name} 的加工费不能提交。{reason}", BusinessRuleRejected)


def bill_good_pieces(doc, method=None):
    """委外收货、从加工方直接发给客户的当下，按好片和采购单的单价开应付，不等对方的对账单（所有者 12-25，#4914）。
    只开自己这一趟：以前没开的可能照账单另开过、没挂采购单。出错不挡收货，只退回这一段、留提醒；死锁、等锁超时照旧抛出重来。"""
    if not settings_for("procurement").get("billOnReceipt", True) or doc.get("is_return") or attention_paused():
        return
    shown = len(frappe.local.message_log)
    frappe.db.savepoint("subcontract_bill")
    try:
        _bill_trip(doc)
    except Exception as exc:
        if isinstance(exc, frappe.QueryDeadlockError | frappe.QueryTimeoutError):
            raise
        raised = [item["message"] for item in frappe.local.message_log[shown:] if item.get("raise_exception")] or [str(exc)]
        frappe.db.rollback(save_point="subcontract_bill")
        del frappe.local.message_log[shown:]
        _tell(doc, f"这一趟的加工费应付没记上：{strip_html(raised[-1]).rstrip('。')}。补好以后请到采购订单上开应付，以后收货不会再补这一趟。")


def _tell(doc, text):
    doc.add_comment("Comment", text)   # 没有采购经理的公司没人收待办，原单上也要看得到
    for user in active_role_recipients(["Purchase Manager"], required=False):
        _remind({"doctype": doc.doctype, "name": doc.name, "description": text, "user": user, "per_recipient": True,
                 "key_prefix": "procurement:subcontract_fee_unbilled"}, {}, execute=True)


def _bill_trip(doc):
    from erpnext.buying.doctype.purchase_order.purchase_order import get_mapped_purchase_invoice
    source = lambda receipt: (receipt.get("bizhub_source_key") or "-").split("~", 1)[0]
    if doc.doctype == RECEIPT:   # 第一家做完直接转给下一家的，下一家送回时两家一起开
        first = _active_by_key(RECEIPT, source(doc).removesuffix(HANDOVER))
        orders = frappe.get_all(RECEIPT_ITEM, {"parent": ["in", [doc.name, first]]}, pluck="subcontracting_order")
        direct = {row.subcontracting_order_item: doc.get(DIRECT_SHIP_OFFSET) for row in doc.items}
    else:
        direct = {line: row["direct_shipments"][doc.name] for name in {row.warehouse for row in doc.items}
                  if frappe.db.exists(ORDER, {"supplier_warehouse": name, "docstatus": 1})
                  for line, row in coating_transit(doc.company, name).items() if doc.name in row["direct_shipments"]}
        orders = frappe.get_all(f"{ORDER} Item", {"name": ["in", list(direct)]}, pluck="parent")
    for order in (frappe.get_doc(ORDER, name, for_update=True) for name in sorted(set(orders))):
        if frappe.db.get_value(PURCHASE, order.purchase_order, "status") == "Closed":
            continue
        invoice = get_mapped_purchase_invoice(order.purchase_order, ignore_permissions=True)
        for item in invoice.items:
            row, total, trip = order.getone("items", {"purchase_order_item": item.po_detail}), Counter(), Counter()
            for line in frappe.get_all(RECEIPT_ITEM, {"docstatus": 1, "subcontracting_order_item": row.name}, ["parent", "warehouse", "qty"]):
                if line.warehouse == order.supplier_warehouse:
                    line.parent = _active_by_key(RECEIPT, source(frappe.get_doc(RECEIPT, line.parent)) + HANDOVER)
                    line.qty = sum(frappe.get_all(RECEIPT_ITEM, {"parent": line.parent}, pluck="qty"))
                total[line.warehouse] += quantity(line.qty)
                trip[line.warehouse] += quantity(line.qty) if line.parent == doc.name else 0
            billed = sum(map(quantity, frappe.get_all(INVOICE_ITEM, {"docstatus": 1, "po_detail": item.po_detail}, pluck="qty")))
            ordered = quantity(item.qty) + billed
            # 不超过这张委外单一共该付的减去已经开过的：付过款的收货作废重交，不会开两遍。
            item.qty = float(min(billable_quantity(order, row, trip, ordered, 0) + quantity(direct.get(row.name)),
                                 billable_quantity(order, row, total, ordered) - billed))
        invoice.items = [item for item in invoice.items if item.qty > 0]
        if not all(item.rate for item in invoice.items):
            frappe.throw(f"采购订单 {order.purchase_order} 没有加工费单价。")
        if invoice.items:
            _submit_purchase_invoice(invoice, {"posting_date": doc.posting_date, "set_posting_time": 1, "remarks": "加工费按收回的好片自己算。",
                                               "bizhub_source_key": f"{AUTO_BILL}:{doc.name}:{order.name}"})


def cancel_good_piece_bills(doc, method=None):
    """收货作废：自动开的应付没付过钱就跟着作废；付过钱、挂了发票的不动，提醒人看。
    比未付金额，不看单据状态：付了一部分又过期的，官方状态也是“逾期”。"""
    from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_total_in_party_account_currency
    for name in frappe.get_all("Purchase Invoice", {"docstatus": 1, "bizhub_source_key": ["like", f"{AUTO_BILL}:{doc.name}:%"]}, pluck="name"):
        invoice = frappe.get_doc("Purchase Invoice", name, for_update=True)
        invoice.flags.ignore_permissions = True
        if (invoice.outstanding_amount != get_total_in_party_account_currency(invoice)
                or frappe.db.exists("VAT Invoice Allocation", {"reference_name": name, "docstatus": 1})):
            _tell(invoice, f"收货 {doc.name} 作废了，这张加工费应付付过钱或挂了发票，没有动。请核对。")
        else:
            invoice.cancel()


def close_finished():
    """货收齐、加工费也按片数开完的委外采购订单，用官方的“关闭”结掉，下面的委外订单跟着关；随委外巡检跑。
    为什么：官方委外收货不回写采购订单的已收比例，不关就永远停在“待收货”，采购待收里全是早办完的单。
    为什么不在收货、开票那一刻关：两张单同时交，各自看不到对方，谁也不关；草稿、直发也各有各的漏（#5344）。"""
    for name in frappe.get_all(PURCHASE, {"docstatus": 1, "is_subcontracted": 1, "per_billed": [">=", 100], "status": ["not in", ["Closed", "On Hold"]]}, pluck="name"):
        with savepoint(catch=frappe.ValidationError):
            purchase, billed, back, done, away = frappe.get_doc(PURCHASE, name, for_update=True), Counter(), defaultdict(Counter), Counter(), False
            orders = [frappe.get_doc(ORDER, order) for order in frappe.get_all(ORDER, {"purchase_order": name, "docstatus": 1}, pluck="name")]
            for line in frappe.get_all(INVOICE_ITEM, {"purchase_order": name, "docstatus": 1}, ["po_detail", "qty"]):
                billed[line.po_detail] += quantity(line.qty)
            for line in frappe.get_all(RECEIPT_ITEM, {"subcontracting_order": ["in", [order.name for order in orders]], "docstatus": 1}, ["subcontracting_order_item", "warehouse", "received_qty"]):
                back[line.subcontracting_order_item][line.warehouse] += quantity(line.received_qty)
            for order, row in ((order, row) for order in orders for row in order.items):
                made = billable_quantity(order, row, back[row.name], row.qty)
                done[row.purchase_order_item] += made
                away = away or made < quantity(row.qty)   # 发出去的还没回齐；采购订单上只写了计费的片数，看不出来
            # 已开票比例按金额算，涨了价、没开完也会满，所以再比片数：票要开够，又不能比做完的多；多开了票、货没回齐就被人关掉、
            # 还挂着没办的提醒，都是没说清的，留给人关。多做了几片、照做完的开票，不算多开。官方的 subcontracted_qty 不够数，是委外订单还没下完。
            if purchase.per_billed >= 100 and not away and all(
                    row.subcontracted_qty >= row.qty and quantity(row.qty) <= billed[row.name] <= done[row.name] for row in purchase.items) and not frappe.db.exists(
                    "ToDo", {"status": "Open", "reference_type": ["in", [PURCHASE, ORDER]], "reference_name": ["in", [name, *(order.name for order in orders)]]}):
                purchase.update_status("Closed")


def reopen_finished(doc, method=None):
    """办完关掉的，要作废它的应付、收货、发料，或者再退货，先重开采购订单和这张单自己那张委外订单，不然官方不让动；还是办完的，巡检会再关上。
    只管作废和退货：再收、再发照官方拦下，不然一张草稿就把人关掉的单打开了。没开完票就关的是人决定不办了，全照官方拦下；别的委外订单不动，可能是人关的。"""
    if method != "before_cancel" and not doc.get("is_return"):
        return
    from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import set_subcontracting_order_status

    own = frappe.get_all(ORDER, {"name": ["in", [doc.get("subcontracting_order"), *(row.get("subcontracting_order") for row in doc.items)]]}, ["name", "status", "purchase_order"])
    for name in sorted({row.get("purchase_order") or "" for row in [*doc.items, *own]}):
        purchase = frappe.db.get_value(PURCHASE, {"name": name, "is_subcontracted": 1}, ["status", "per_billed"], as_dict=True)
        if not purchase or (purchase.status == "Closed" and purchase.per_billed < 100):
            continue
        if purchase.status == "Closed":
            frappe.get_doc(PURCHASE, name, for_update=True).update_status("Submitted")
        for order in own:
            if order.purchase_order == name and order.status == "Closed":
                set_subcontracting_order_status(order.name)
