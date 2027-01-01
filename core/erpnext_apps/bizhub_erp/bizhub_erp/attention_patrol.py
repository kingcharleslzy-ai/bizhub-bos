"""站内软提醒巡检：整轮读完、判完，再把编号待办一次写好。

为什么是定时任务（规范化蓝图终稿，#4704）：软提醒只读账本自己的单据，挂在单据事件上会逐单入队压满后台队列
（12-10 因此搬去外围），在外围跑又要跨网络分页、自己记状态、自己报失败。官方 ``scheduler_events`` 整轮只排一个任务，
上一轮没完不重复排；出错整轮回滚并记进 ``Scheduled Job Log``（见 ``keep_run_logs``），系统异常里“定时任务失败”就是读它。

各企业自己工序的巡检放企业扩展包，用同一个 ``Patrol``。
"""

from collections import Counter, defaultdict
from datetime import timedelta

import frappe
from frappe.utils import get_datetime, now_datetime, nowdate

from bizhub_erp.attention_keys import todo_key
from bizhub_erp.ledger_apply import _resolve_todo, _sync_todos
from bizhub_erp.native_attention import (
    attention_paused, day, due_findings, due_window, first_day, settings_for, sync_action,
)
from bizhub_erp.production_config import term
from bizhub_erp.stock_attention import _delivery_link_gap, quantity
from bizhub_erp.subcontract_attention import billable_quantity, close_finished

STOCK_ENTRY = "Stock Entry"
DELIVERY = "Delivery Note"
RECONCILIATION = "Stock Reconciliation"
SUBCONTRACT = "Subcontracting Order"
ROUND_TRIP = "stock_same_day_round_trip"
# 有另一头的走法（领料、拆装、改制、外协）不算“出了又原样记回”。
ROUND_TRIP_COUNTERPART = (
    "Material Transfer for Manufacture", "Material Consumption for Manufacture", "Manufacture", "Repack",
    "Disassemble", "Send to Subcontractor",
)
RECENT_DAYS = 3  # 平时看最近几天改过的单
MAX_CATCHUP_DAYS = 30  # 停机后最多往回补查几天


def rows(doctype, filters, fields, order_by="name asc", **kwargs):
    return frappe.get_all(doctype, filters=filters, fields=fields, order_by=order_by, **kwargs)


def grouped(records, field):
    out = defaultdict(list)
    for row in records:
        out[row[field]].append(row)
    return out


def due(today, value, days):
    return bool(value and value + timedelta(days=int(days or 0)) <= today)


def company_suffix(company):
    abbr = frappe.db.get_value("Company", company, "abbr")
    return f" - {abbr}" if abbr else ""


def bundle_batches(records, *fields, **filters):
    """这些行挂的批次包各含哪些批次：``{批次包: [批次]}``。"""
    bundles = {row.get(field) for row in records for field in fields or ("serial_and_batch_bundle",)} - {None, ""}
    out = defaultdict(list)
    for row in rows("Serial and Batch Entry", {"parent": ["in", sorted(bundles)], "batch_no": ["is", "set"], **filters},
                    ["parent", "batch_no"]) if bundles else ():
        if row.batch_no not in out[row.parent]:
            out[row.parent].append(row.batch_no)
    return out


def row_batches(row, bundles):
    return [row.batch_no] if row.get("batch_no") else bundles.get(row.get("serial_and_batch_bundle"), [])


def _since(method):
    """平时看最近几天；停机或连续失败更久，就从上次跑成那刻（多看一天）补查，免得那段时间改的单永远查不到（#4269）。"""
    now = now_datetime()
    since = now - timedelta(days=RECENT_DAYS)
    job = frappe.db.get_value("Scheduled Job Type", {"method": method}, ["name", "creation"], as_dict=True)
    if job:
        last = frappe.db.get_value("Scheduled Job Log", {"scheduled_job_type": job.name, "status": "Complete"},
                                   "creation", order_by="creation desc") or job.creation
        since = min(since, get_datetime(last) - timedelta(days=1))
    return max(since, now - timedelta(days=MAX_CATCHUP_DAYS))


def keep_run_logs():
    """给各应用的软提醒巡检打开官方的“写运行记录”。

    Frappe 对 Cron 任务默认不写记录，出错只回滚、不留任何痕迹，“定时任务失败”就报不出来，停机补查也找不到上次跑成那刻。
    记录由官方日志设置到期自动清。
    """
    frappe.db.set_value("Scheduled Job Type", {"method": ["like", "%attention%patrol%"]}, "create_log", 1,
                        update_modified=False)


class Patrol:
    """一轮巡检：待办先整批读进来，各项判定只往 ``actions`` 里记，``write`` 时才锁待办表、一次写完。"""

    def __init__(self, method):
        self.today = day(nowdate())
        self.since = _since(method)
        self.todos = rows("ToDo", {"status": "Open", "bizhub_todo_key": ["is", "set"]},
                          ["name", "modified", "bizhub_todo_key", "description", "reference_type", "reference_name"])
        self.open = {row.bizhub_todo_key for row in self.todos}
        self.closed = {}
        self.actions = []

    def open_names(self, doctype, *prefixes):
        """开着的这几类待办关联的单号。"""
        return {row.reference_name for row in self.todos
                if row.reference_type == doctype and row.bizhub_todo_key.startswith(prefixes)}

    def _was_closed(self, scope, key):
        if scope not in self.closed:
            self.closed[scope] = set(frappe.get_all(
                "ToDo", filters={"status": ["!=", "Open"], "bizhub_todo_key": ["like", f"{scope}:%"]}, pluck="bizhub_todo_key"))
        return key in self.closed[scope]

    def sync(self, scope, doctype, name, event_day, assessed, *, subject=None, dates=None, due_dates=None,
             details=None, discovery=False, superseded=()):
        """``discovery``：按到期日翻出来的旧单只补从没提醒过的，不重开已经结过的。"""
        if not any(assessed.values()) and not any(todo_key(scope, code, subject or name) in self.open for code in assessed):
            return
        doc = frappe._dict(doctype=doctype, name=name, posting_date=event_day)
        findings = due_findings(scope, doc, assessed, subject=subject, dates=dates, due_dates=due_dates, details=details)
        related = {todo_key(scope, code, subject or name) for code in superseded}
        if discovery:
            findings = [row for row in findings if row["description"] and row["key"] not in self.open
                        and (related & self.open or not self._was_closed(scope, row["key"]))]
        if not findings:
            return
        action = sync_action(scope, findings)
        if discovery:
            action["reopen_after"] = {}
        raised = {item["key"] for item in action["items"]}
        # 同一件事换了类别，连原编号一起锁住，在原待办上更新，不能关掉再开。
        if raised & related:
            action["keys"] = sorted(set(action["keys"]) | related)
            action["same_issue"] = [sorted(superseded)]
        keys = set(action["keys"])
        if raised or keys & self.open:
            self.actions.append((_sync_todos, action))
            self.open = self.open - keys | raised

    def resolve(self, key, doctype, name, note):
        found = [row for row in self.todos if row.bizhub_todo_key == key]
        if found and all((row.reference_type, row.reference_name) == (doctype, name) for row in found):
            self.actions.append((_resolve_todo, {"key": key, "outcome": "close", "note": note,
                                                 "expected": {row.name: str(row.modified) for row in found}}))

    def write(self):
        for write, action in self.actions:
            write(action, execute=True)
        return {"actions": len(self.actions), "since": str(self.since)}


def run(method, scopes, *checks):
    """跑一轮：没配这几类关注的站点、正在导入数据时都不跑。"""
    if attention_paused() or not any(settings_for(scope) for scope in scopes):
        return None
    patrol = Patrol(method)
    for company in frappe.get_all("Company", pluck="name", order_by="name"):
        for check in checks:
            check(patrol, company)
    return patrol.write()


# ---- 委外 ----


def subcontracting():
    done = run("bizhub_erp.attention_patrol.subcontracting", ("procurement",), _subcontracting)
    if not attention_paused():   # 每家都要关，不看配没配委外提醒；排在提醒后面，这一轮刚提出来的也算没办完
        close_finished()
    return done


def _subcontracting(patrol, company):
    """已回收可计费数量和已登记加工费对不上：多计的报重复，满期还没登记的报未清。"""
    config = settings_for("procurement")
    if not config.get("from"):
        return
    rules = config.get("rules") or {}
    outstanding_days = int(config.get("outstandingDays") or 0)
    changed = {"company": company, "docstatus": ["in", [1, 2]], "modified": [">=", patrol.since]}
    known = patrol.open_names(SUBCONTRACT, "procurement:settlement_outstanding:", "procurement:subcontract_fee_duplicated:")
    known |= set(frappe.get_all(SUBCONTRACT, filters=changed, pluck="name"))
    if receipts := frappe.get_all("Subcontracting Receipt", filters=changed, pluck="name"):
        known |= set(frappe.get_all("Subcontracting Receipt Item", filters={
            "parent": ["in", receipts], "subcontracting_order": ["is", "set"]}, pluck="subcontracting_order"))
    if invoices := frappe.get_all("Purchase Invoice", filters=changed, pluck="name"):
        ordered = sorted(set(frappe.get_all("Purchase Invoice Item", filters={
            "parent": ["in", invoices], "purchase_order": ["is", "set"]}, pluck="purchase_order")))
        known |= set(frappe.get_all(SUBCONTRACT, filters={"company": company, "purchase_order": ["in", ordered]},
                                    pluck="name")) if ordered else set()
    matured = set()
    window = due_window()
    if config.get("outstandingEnabled") and window and "settlement_outstanding" in rules:
        low = max(day(rules["settlement_outstanding"]["from"]), window[0] - timedelta(days=outstanding_days))
        high = window[1] - timedelta(days=outstanding_days)
        matured = set(frappe.get_all(SUBCONTRACT, filters={
            "company": company, "docstatus": 1, "transaction_date": ["between", [low, high]]},
            pluck="name")) if low <= high else set()
    orders = rows(SUBCONTRACT, {"company": company, "name": ["in", sorted(known | matured)]},
                  ["name", "company", "docstatus", "supplier", "transaction_date", "purchase_order", "supplier_warehouse"]) if known | matured else []
    if not orders:
        return
    items = grouped(rows("Subcontracting Order Item", {"parent": ["in", [row.name for row in orders]]},
                         ["name", "parent", "item_code", "warehouse", "purchase_order_item"]), "parent")
    received, billed = defaultdict(Counter), defaultdict(lambda: quantity(0))
    ordered_qty = {row.name: row.qty for row in rows("Purchase Order Item", {"name": ["in", [
        row.purchase_order_item for lines in items.values() for row in lines if row.purchase_order_item]]}, ["name", "qty"])}
    for row in rows("Subcontracting Receipt Item", {
            "docstatus": 1, "subcontracting_order_item": ["in", [row.name for lines in items.values() for row in lines]]},
            ["subcontracting_order_item", "warehouse", "received_qty"]):
        received[row.subcontracting_order_item][row.warehouse] += quantity(row.received_qty)
    for row in rows("Purchase Invoice Item", {
            "docstatus": 1, "purchase_order": ["in", sorted({row.purchase_order for row in orders if row.purchase_order})]},
            ["purchase_order", "po_detail", "qty"]):
        billed[row.purchase_order, row.po_detail] += quantity(row.qty)
    covered = config.get("coveredSuppliers")
    for order in orders:
        ordered = day(order.transaction_date)
        over, outstanding = [], []
        if (order.docstatus == 1 and order.purchase_order and ordered and ordered >= day(config["from"])
                and (not covered or order.supplier in covered)):
            for row in items[order.name]:
                if not row.purchase_order_item:
                    continue
                back = billable_quantity(order, row, received[row.name], ordered_qty.get(row.purchase_order_item))
                paid = billed[order.purchase_order, row.purchase_order_item]
                if paid > back:
                    over.append(f"{row.item_code} 已计费 {paid}，可计费回收 {back}。")
                if config.get("outstandingEnabled") and back > paid and due(patrol.today, ordered, outstanding_days):
                    outstanding.append(f"{row.item_code} 可计费回收 {back}，尚有 {back - paid} 未登记。")
        assessed = {"settlement_outstanding": "；".join(outstanding) or None}
        discovery = order.name not in known
        if not discovery:
            assessed["subcontract_fee_duplicated"] = "；".join(over) or None
        patrol.sync("procurement", SUBCONTRACT, order.name, ordered, assessed, discovery=discovery, due_dates={
            "settlement_outstanding": ordered + timedelta(days=outstanding_days)} if outstanding else None)


# ---- 库存、发货、盘点 ----


def stock():
    return run("bizhub_erp.attention_patrol.stock", ("inventory", "sales", "stocktake"),
               _stock_entries, _deliveries, _stocktakes)


def changed_documents(patrol, company, scope, doctype, fields, docstatus=(1, 2)):
    """本类最近改过的单，加上还挂着提醒的单；早于起算日的不看。"""
    config = settings_for(scope)
    if not config.get("rules"):
        return []
    first = first_day(config)
    names = patrol.open_names(doctype, f"{scope}:") | set(frappe.get_all(doctype, filters={
        "company": company, "docstatus": ["in", docstatus], "posting_date": [">=", first],
        "modified": [">=", patrol.since]}, pluck="name"))
    return rows(doctype, {"company": company, "name": ["in", sorted(names)], "posting_date": [">=", first]},
                ["name", "docstatus", "posting_date", *fields]) if names else []


def _stock_entries(patrol, company):
    docs = changed_documents(patrol, company, "inventory", STOCK_ENTRY, [])
    items = grouped(rows("Stock Entry Detail", {"parent": ["in", [doc.name for doc in docs]]},
                         ["parent", "item_code", "s_warehouse", "t_warehouse"]), "parent") if docs else {}
    reasons = _round_trips(docs, items)
    for doc in docs:
        patrol.sync("inventory", STOCK_ENTRY, doc.name, day(doc.posting_date), {ROUND_TRIP: reasons.get(doc.name)})


def _round_trips(docs, items):
    """同一天先出、再照原数记回，净额为零：多半是搬迁、重盘的假出入，会把库龄打断（所有者 12-06 要求找出来）。"""
    places = {doc.name: {(row.item_code, row.get(field)) for row in items.get(doc.name, ())
                         for field in ("warehouse", "s_warehouse", "t_warehouse") if row.item_code and row.get(field)}
              for doc in docs if doc.docstatus == 1}
    wanted = {(day(doc.posting_date), *place) for doc in docs for place in places.get(doc.name, ())}
    if not wanted:
        return {}
    ledger = defaultdict(list)
    for row in rows("Stock Ledger Entry", {
            "is_cancelled": 0, "posting_date": ["in", sorted({key[0] for key in wanted})],
            "item_code": ["in", sorted({key[1] for key in wanted})]},
            ["posting_date", "item_code", "warehouse", "qty_after_transaction", "voucher_type", "voucher_no",
             "batch_no", "serial_and_batch_bundle"], order_by="posting_datetime asc, creation asc, name asc"):
        key = (day(row.posting_date), row.item_code, row.warehouse)
        if key in wanted:
            ledger[key].append(row)
    vouchers = grouped((row for entries in ledger.values() for row in entries), "voucher_type")
    # 盘点只改单价（数量没变）的不算出入。
    counted = defaultdict(list)
    for row in rows("Stock Reconciliation Item", {
            "parent": ["in", sorted({row.voucher_no for row in vouchers[RECONCILIATION]})]},
            ["parent", "item_code", "warehouse", "qty", "current_qty"]) if vouchers[RECONCILIATION] else ():
        counted[row.parent, row.item_code, row.warehouse].append(
            row.current_qty is not None and quantity(row.qty) == quantity(row.current_qty))
    paired = set(frappe.get_all(STOCK_ENTRY, filters={
        "name": ["in", sorted({row.voucher_no for row in vouchers[STOCK_ENTRY]})],
        "purpose": ["in", ROUND_TRIP_COUNTERPART]}, pluck="name")) if vouchers[STOCK_ENTRY] else set()

    def internal(row):
        same = counted.get((row.voucher_no, row.item_code, row.warehouse))
        return (row.voucher_type in (STOCK_ENTRY, RECONCILIATION) and row.voucher_no not in paired
                and not (row.voucher_type == RECONCILIATION and same and all(same)))

    bundles = bundle_batches(row for entries in ledger.values() for row in entries)
    found = {}
    for key, entries in ledger.items():
        if sum(map(internal, entries)) < 2:  # 一出一进至少两笔
            continue
        posted, item_code, warehouse = key
        balance = quantity(frappe.db.get_value("Stock Ledger Entry", {
            "item_code": item_code, "warehouse": warehouse, "is_cancelled": 0, "posting_date": ["<", posted],
        }, "qty_after_transaction", order_by="posting_datetime desc, creation desc, name desc"))
        moves = []
        for row in entries:
            after = quantity(row.qty_after_transaction)
            if internal(row) and after != balance:
                moves.append((row, after - balance))
            balance = after
        out_rows, back_rows = [row for row, change in moves if change < 0], [row for row, change in moves if change > 0]
        # 都是库存单时，出和进的批次要一样才算照原样记回。
        if all(row.voucher_type != RECONCILIATION for row, _ in moves) and (
                {batch for row in out_rows for batch in row_batches(row, bundles)}
                != {batch for row in back_rows for batch in row_batches(row, bundles)}):
            continue
        out = -sum((change for _, change in moves if change < 0), quantity(0))
        back = sum((change for _, change in moves if change > 0), quantity(0))
        running = lowest = quantity(0)
        for _, change in moves:
            running += change
            lowest = min(lowest, running)
        if out > 0 and out == back and lowest < 0:
            found[key] = f"{item_code}（{warehouse}）出 {out}、又入 {back}"
    reasons = {}
    for doc in docs:
        hits = [found[key] for place in sorted(places.get(doc.name, ()))
                if (key := (day(doc.posting_date), *place)) in found]
        if hits:
            more = f" 等 {len(hits)} 处" if len(hits) > 10 else ""
            reasons[doc.name] = f"{day(doc.posting_date)} 同一天先出再照原数记回：" + "；".join(hits[:10]) + more + "。"
    return reasons


def items_in_group(codes, root):
    """这些货品里属于某个货品大类（含下级）的。"""
    from frappe.utils.nestedset import get_descendants_of

    if not codes or not root:
        return set()
    return set(frappe.get_all("Item", filters={
        "name": ["in", sorted(codes)], "item_group": ["in", [root, *get_descendants_of("Item Group", root)]]}, pluck="name"))


def _deliveries(patrol, company):
    """已提交的发货单、退货单缺原单关联。"""
    config = settings_for("sales")
    docs = changed_documents(patrol, company, "sales", DELIVERY, ["is_return", "return_against"], (0, 1, 2))
    items = grouped(rows("Delivery Note Item", {"parent": ["in", [doc.name for doc in docs]]}, [
        "parent", "idx", "item_code", "against_sales_order", "so_detail", "dn_detail"]), "parent") if docs else {}
    codes = {row.item_code for doc in docs if doc.is_return for row in items.get(doc.name, ())}
    members = {root: items_in_group(codes, root) for root in (config.get("roughGroup"), config.get("sliceGroup"))}
    for doc in docs:
        doc["items"] = items.get(doc.name, [])
        gap = _delivery_link_gap(doc, config, lambda code, root: code in members[root]) if doc.docstatus == 1 else None
        patrol.sync("sales", DELIVERY, doc.name, day(doc.posting_date), {"document_link_missing": gap})


def _stocktakes(patrol, company):
    docs = changed_documents(patrol, company, "stocktake", RECONCILIATION, ["purpose"])
    if not docs:
        return
    records = rows("Stock Reconciliation Item", {"parent": ["in", [doc.name for doc in docs]]}, [
        "parent", "item_code", "warehouse", "qty", "current_qty", "batch_no", "serial_and_batch_bundle",
        "current_serial_and_batch_bundle"])
    items = grouped(records, "parent")
    trips = _round_trips(docs, items)
    differences = _stocktake_differences(company, [doc for doc in docs if doc.docstatus == 1
                                                   and doc.purpose == RECONCILIATION], items, records)
    for doc in docs:
        patrol.sync("stocktake", RECONCILIATION, doc.name, day(doc.posting_date), {
            "stocktake_difference_limit": differences.get(doc.name), ROUND_TRIP: trips.get(doc.name)})


def _counted_batches(row, bundles, *, before):
    """这一行盘点前（后）的批次；有数量却说不清批次时返回 None。"""
    if not quantity(row.current_qty if before else row.qty):
        return set()
    if bundle := row.current_serial_and_batch_bundle if before else row.serial_and_batch_bundle:
        return set(bundles.get(bundle, ())) or None
    return {row.batch_no} if row.batch_no else None


def _batch_sizes(batches):
    """批次的规格：先看产出它的轮次，再看批次来源轮次，最后才用批次上抄的那份。"""
    if not batches:
        return {}
    sizes = {}
    for run in rows("Production Run", {"crystal_batch": ["in", sorted(batches)], "docstatus": ["<", 2]},
                    ["crystal_batch", "run_size"], order_by="start_date desc, creation desc, name desc"):
        sizes.setdefault(run.crystal_batch, run.run_size)
    records = rows("Batch", {"name": ["in", sorted(batches)]},
                   ["name", "reference_doctype", "reference_name", "bizhub_crystal_size"])
    sources = {row.reference_name for row in records if row.reference_doctype == "Production Run"} - {None, ""}
    by_run = {run.name: run.run_size for run in rows("Production Run", {
        "name": ["in", sorted(sources)], "docstatus": ["<", 2]}, ["name", "run_size"])} if sources else {}
    suffix = term("size_suffix") or ""
    for row in records:
        source = by_run.get(row.reference_name) if row.reference_doctype == "Production Run" else None
        sizes[row.name] = sizes.get(row.name) or source or (row.bizhub_crystal_size or "").removesuffix(suffix) or None
    return sizes


def _stocktake_differences(company, docs, items, records):
    """盘点差额超过企业配的容差；同一组货品合起来算，说不清件数的那组不判。"""
    limits = settings_for("stocktake").get("limits")
    if not docs or not limits:
        return {}
    suffix = company_suffix(company)
    catalog = {row.name: row for row in rows("Item", {"name": ["in", sorted({row.item_code for row in records})]},
                                             ["name", "item_name", "item_group", "stock_uom"])}
    bundles = bundle_batches(records, "serial_and_batch_bundle", "current_serial_and_batch_bundle", qty=["!=", 0])
    sizes = _batch_sizes({batch for found in bundles.values() for batch in found}
                         | {row.batch_no for row in records if row.batch_no}) if any(
        rule.get("crystalSize") for rule in limits) else {}
    reasons = {}
    for doc in docs:
        totals, ceiling, unknown = defaultdict(lambda: quantity(0)), {}, set()
        counted = defaultdict(lambda: (set(), set()))
        for row in items.get(doc.name, ()):
            item = catalog.get(row.item_code)
            if not item or row.current_qty is None:
                continue
            warehouse = row.warehouse.removesuffix(suffix)
            for rule in limits:
                if (item.item_group != rule["itemGroup"] or item.stock_uom not in rule["units"]
                        or (rule.get("warehouses") and warehouse not in rule["warehouses"])
                        or (rule.get("itemNames") and item.item_name not in rule["itemNames"])
                        or item.item_name in rule.get("exceptItemNames", ())):
                    continue
                label = rule["label"]
                if rule.get("perItem"):
                    place = next((group[0] for group in rule["warehouseGroups"] if warehouse in group), None)
                    if place is None:
                        continue
                    label = f"{item.item_name} {place}"
                bucket = (label, rule["units"][item.stock_uom])
                ceiling[bucket] = quantity(rule["limit"])
                if rule.get("countBatches") and item.stock_uom == rule["countBatches"]:
                    before, after = (_counted_batches(row, bundles, before=flag) for flag in (True, False))
                    if before is None or after is None:
                        unknown.add(bucket)
                    else:
                        size = rule.get("crystalSize")
                        for kept, found in zip(counted[bucket], (before, after), strict=True):
                            kept.update(batch for batch in found if not size or sizes.get(batch) == size)
                    if rule.get("crystalSize"):  # 同一行的批次可能分属大小两组，接着配下一条
                        continue
                elif rule.get("estimateFrom"):
                    grams = quantity(rule.get("estimatedGramsPerPiece"))
                    before, after = quantity(row.current_qty), quantity(row.qty)
                    if not grams or before % grams or after % grams:
                        unknown.add(bucket)
                    else:
                        totals[bucket] += (after - before) / grams
                else:
                    totals[bucket] += quantity(row.qty) - quantity(row.current_qty)
                break
        for bucket, (before, after) in counted.items():
            totals[bucket] += len(after) - len(before)
        reasons[doc.name] = "；".join(
            f"{label}差额 {delta} {unit}，超过 {ceiling[label, unit]} {unit}"
            for (label, unit), delta in sorted(totals.items())
            if (label, unit) not in unknown and abs(delta) > ceiling[label, unit]) or None
    return reasons
