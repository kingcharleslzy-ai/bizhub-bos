#!/usr/bin/env python3
"""Shared Qingyu fictional sample-company walkthrough (HTTP + headless Chromium).

Runs identically against a GitHub Actions disposable runner or a local disposable
Ubuntu host: only ``--url`` and administrator credentials differ. No host-specific
paths, no Docker CLI calls, no real API keys, and zero private company data.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
import http.cookiejar
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tests"))

from ubuntu_release_e2e import ErpApi, assert_zero_private_terms  # noqa: E402

CENT = Decimal("0.01")
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def dec(value: Any) -> Decimal:
    return Decimal(str(value if value not in (None, "") else 0))


def cents(value: Decimal) -> str:
    return str(value.quantize(CENT))


class WalkthroughApi(ErpApi):
    """Extend ``ErpApi`` with longer timeouts, direct loopback HTTP, and multipart submission."""

    def __init__(self, base: str, username: str, password: str):
        self.base = base.rstrip("/")
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.csrf_token = ""
        self.login(username, password)

    def call(
        self,
        path: str,
        payload: dict | None = None,
        *,
        method: str | None = None,
        expected: int | None = 200,
    ):
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req_method = method or ("POST" if body is not None else "GET")
        req = Request(self.base + path, data=body, method=req_method)
        req.add_header("Accept", "application/json")
        if body is not None:
            req.add_header("Content-Type", "application/json")
            req.add_header("X-BizHub-Request", "1")
        if self.csrf_token and req_method != "GET":
            req.add_header("X-Frappe-CSRF-Token", self.csrf_token)
        try:
            with self.opener.open(req, timeout=60) as resp:
                status = resp.status
                raw = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            status = exc.code
            raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw
        if expected is not None and status != expected:
            raise AssertionError(
                f"{req_method} {path}: expected {expected}, got {status}: {str(parsed)[:1500]}"
            )
        return parsed if expected is not None or status == 200 else None

    def method(self, dotted_path: str, payload: dict[str, Any] | None = None) -> Any:
        return self.call(f"/api/method/{dotted_path}", payload)["message"]

    def submit_doc(self, doctype: str, data: dict[str, Any]) -> dict[str, Any]:
        """Create draft first, then submit via official ``frappe.client.submit``."""
        draft_data = {k: v for k, v in data.items() if k != "docstatus"}
        draft_data["doctype"] = doctype
        created = self.create_doc(doctype, draft_data)
        return self.method("frappe.client.submit", {"doc": created})

    def post_multipart(
        self,
        path: str,
        fields: dict[str, str],
        files: list[tuple[str, str, str, bytes]],
        *,
        expected: int = 200,
    ) -> Any:
        boundary = f"----BizHubWalkthrough{secrets.token_hex(12)}"
        parts: list[bytes] = []
        for key, value in fields.items():
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{value}\r\n".encode("utf-8")
            )
        for field_name, filename, content_type, raw in files:
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
                + raw
                + b"\r\n"
            )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        req = Request(self.base + path, data=body, method="POST")
        req.add_header("Accept", "application/json")
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        req.add_header("Content-Length", str(len(body)))
        req.add_header("X-BizHub-Request", "1")
        if self.csrf_token:
            req.add_header("X-Frappe-CSRF-Token", self.csrf_token)
        try:
            with self.opener.open(req, timeout=60) as resp:
                status = resp.status
                raw_resp = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            status = exc.code
            raw_resp = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw_resp)
        except ValueError:
            parsed = raw_resp
        if status != expected:
            raise AssertionError(
                f"POST {path} (multipart): expected {expected}, got {status}: {str(parsed)[:1500]}"
            )
        return parsed


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def read_password(args: argparse.Namespace) -> str:
    if args.password_file:
        text = args.password_file.read_text(encoding="utf-8").strip()
        if not text:
            raise RuntimeError("password file is empty")
        return text
    if args.password:
        return args.password
    env_pw = os.environ.get("BIZHUB_WALKTHROUGH_PASSWORD", "").strip()
    if env_pw:
        return env_pw
    raise RuntimeError("provide --password-file, --password, or BIZHUB_WALKTHROUGH_PASSWORD")


def resolve_dates(today: date) -> tuple[date, date, Any]:
    """Map Qingyu sample days 1..30 into the current calendar month up to ``today``.

    Keeping opening and all period entries inside the current month and current fiscal
    year guarantees ERPNext fiscal-year acceptance and Boss Home current-month figures
    on every calendar day of the year (including Jan 1).
    """
    month_start = date(today.year, today.month, 1)
    span = (today - month_start).days

    def event_date(day_num: int) -> str:
        if span <= 0:
            return month_start.isoformat()
        offset = min(span, int((day_num - 1) * span / 29))
        return (month_start + timedelta(days=offset)).isoformat()

    return month_start, today, event_date


def event_time(step_index: int) -> str:
    total_minutes = 8 * 60 + step_index * 5
    return f"{total_minutes // 60:02d}:{total_minutes % 60:02d}:00"


def find_group_account(
    accounts: list[dict[str, Any]],
    root_type: str,
    preferred_names: tuple[str, ...],
    *,
    preferred_account_type: str | None = None,
) -> str:
    groups = [a for a in accounts if a.get("is_group") == 1 and a.get("root_type") == root_type]
    if preferred_account_type:
        for row in groups:
            if row.get("account_type") == preferred_account_type:
                return row["name"]
    for needle in preferred_names:
        low = needle.casefold()
        for row in groups:
            if low in str(row.get("account_name") or "").casefold():
                return row["name"]
    non_root = [row for row in groups if row.get("parent_account")]
    if non_root:
        return non_root[0]["name"]
    if groups:
        return groups[0]["name"]
    raise RuntimeError(f"no group account found for root_type={root_type}")


def find_leaf_account(
    accounts: list[dict[str, Any]],
    *,
    exact_names: tuple[str, ...] = (),
    account_type: str | None = None,
    root_type: str | None = None,
) -> str | None:
    leaves = [a for a in accounts if a.get("is_group") == 0]
    for name in exact_names:
        for row in leaves:
            if row["name"] == name or row.get("account_name") == name:
                return row["name"]
    for row in leaves:
        if account_type and row.get("account_type") != account_type:
            continue
        if root_type and row.get("root_type") != root_type:
            continue
        if account_type or root_type:
            return row["name"]
    return None


def verify_generic_surface(api: WalkthroughApi) -> dict[str, Any]:
    app_html = api.get_text("/app/")
    assert "<html" in app_html.lower(), "frontend /app/ did not return HTML"
    assert_zero_private_terms(REPO_ROOT, "/app/", app_html)

    ping = api.call("/api/method/ping")
    assert ping.get("message") == "pong", ping
    health = api.call("/api/health")
    assert health.get("status") == "ok", health
    me = api.call("/api/auth/me")
    assert me.get("authenticated") is True or me.get("erpnext_user") or me.get("role"), me

    rule_map = api.call("/api/attention/rule-map")
    assert_zero_private_terms(REPO_ROOT, "/api/attention/rule-map", json.dumps(rule_map, ensure_ascii=False))
    bots = api.call("/api/bots/catalog")
    assert_zero_private_terms(REPO_ROOT, "/api/bots/catalog", json.dumps(bots, ensure_ascii=False))
    bot_list = bots.get("bots") or []
    assert len(bot_list) >= 1, bots

    return {
        "health": health.get("status"),
        "ping": ping.get("message"),
        "bots_count": len(bot_list),
        "rule_map_contract": rule_map.get("contract") or "legacy",
    }


def setup_masters(
    api: WalkthroughApi,
    pack: Path,
    company: str,
    abbr: str,
    currency: str,
    opening_date: date,
) -> dict[str, Any]:
    company_doc = api.get_doc("Company", company)
    assert company_doc.get("default_currency") == currency, company_doc
    cost_center = company_doc.get("cost_center")
    if not cost_center:
        cc_rows = api.list_docs("Cost Center", fields=["name"], filters={"company": company, "is_group": 0}, limit=5)
        cost_center = cc_rows[0]["name"]

    # 1. UOMs
    for row in read_csv_rows(pack / "masters/uom.csv"):
        uom_name = row["uom_name"].strip()
        if not api.list_docs("UOM", fields=["name"], filters={"name": uom_name}, limit=1):
            api.create_doc(
                "UOM",
                {
                    "uom_name": uom_name,
                    "must_be_whole_number": int(row.get("must_be_whole_number") or 0),
                },
            )

    # 2. Warehouses
    all_wh = api.list_docs(
        "Warehouse",
        fields=["name", "warehouse_name", "is_group", "parent_warehouse"],
        filters={"company": company},
        limit=100,
    )
    root_wh = next(
        (w["name"] for w in all_wh if w["is_group"] == 1 and not w.get("parent_warehouse")),
        None,
    ) or next(w["name"] for w in all_wh if w["is_group"] == 1)
    wh_by_label = {w["warehouse_name"]: w["name"] for w in all_wh if w["is_group"] == 0}
    warehouses: dict[str, str] = {}
    for row in read_csv_rows(pack / "masters/warehouse.csv"):
        label = row["warehouse_name"].strip()
        if label in wh_by_label:
            warehouses[label] = wh_by_label[label]
        else:
            created = api.create_doc(
                "Warehouse",
                {
                    "warehouse_name": label,
                    "parent_warehouse": root_wh,
                    "company": company,
                    "is_group": 0,
                },
            )
            warehouses[label] = created["name"]

    # 3. Accounts (resolve standard CoA defaults + create Qingyu specific accounts)
    accounts_list = api.list_docs(
        "Account",
        fields=["name", "account_name", "account_type", "root_type", "is_group", "parent_account"],
        filters={"company": company},
        limit=500,
    )

    def ensure_account(label: str, *, account_type: str, root_type: str, parent_names: tuple[str, ...], parent_type: str | None = None) -> str:
        existing = find_leaf_account(accounts_list, exact_names=(f"{label} - {abbr}", label))
        if existing:
            return existing
        parent = find_group_account(
            accounts_list,
            root_type,
            parent_names,
            preferred_account_type=parent_type,
        )
        created = api.create_doc(
            "Account",
            {
                "account_name": label,
                "parent_account": parent,
                "company": company,
                "is_group": 0,
                "account_type": account_type,
                "root_type": root_type,
                "account_currency": currency,
            },
        )
        accounts_list.append(
            {
                "name": created["name"],
                "account_name": label,
                "account_type": account_type,
                "root_type": root_type,
                "is_group": 0,
                "parent_account": parent,
            }
        )
        return created["name"]

    acct: dict[str, str] = {
        "bank": ensure_account(
            "样板银行存款",
            account_type="Bank",
            root_type="Asset",
            parent_names=("Bank Accounts", "银行", "Cash In Hand", "Current Assets"),
            parent_type="Bank",
        ),
        "wechat": ensure_account(
            "微信钱包",
            account_type="Bank",
            root_type="Asset",
            parent_names=("Bank Accounts", "银行", "Cash In Hand", "Current Assets"),
            parent_type="Bank",
        ),
        "alipay": ensure_account(
            "支付宝钱包",
            account_type="Bank",
            root_type="Asset",
            parent_names=("Bank Accounts", "银行", "Cash In Hand", "Current Assets"),
            parent_type="Bank",
        ),
        "receivable": company_doc.get("default_receivable_account")
        or find_leaf_account(accounts_list, exact_names=(f"Debtors - {abbr}", "应收账款"), account_type="Receivable"),
        "payable": company_doc.get("default_payable_account")
        or find_leaf_account(accounts_list, exact_names=(f"Creditors - {abbr}", "应付账款"), account_type="Payable"),
        "stock": company_doc.get("default_inventory_account")
        or find_leaf_account(accounts_list, exact_names=(f"Stock In Hand - {abbr}", "库存商品"), account_type="Stock"),
        "received_not_billed": company_doc.get("stock_received_but_not_billed")
        or find_leaf_account(
            accounts_list,
            exact_names=(f"Stock Received But Not Billed - {abbr}", "暂估应付"),
            account_type="Stock Received But Not Billed",
        ),
        "input_tax": ensure_account(
            "进项税额",
            account_type="Tax",
            root_type="Asset",
            parent_names=("Tax Assets", "税费资产", "Current Assets", "流动资产"),
        ),
        "output_tax": ensure_account(
            "销项税额",
            account_type="Tax",
            root_type="Liability",
            parent_names=("Duties and Taxes", "应交税费", "Current Liabilities", "流动负债"),
        ),
        "equity": find_leaf_account(
            accounts_list,
            exact_names=(f"Capital Stock - {abbr}", "Capital Stock", "实收资本", "股本"),
            root_type="Equity",
        ),
        "temporary_opening": find_leaf_account(
            accounts_list,
            exact_names=(f"Temporary Opening - {abbr}", "Temporary Opening", "期初过渡科目"),
            account_type="Temporary",
        ),
        "sales": company_doc.get("default_income_account")
        or find_leaf_account(
            accounts_list,
            exact_names=(f"Sales - {abbr}", "Sales", "主营业务收入", "销售收入"),
            root_type="Income",
        ),
        "cost_of_sales": company_doc.get("default_expense_account")
        or find_leaf_account(
            accounts_list,
            exact_names=(f"Cost of Goods Sold - {abbr}", "Cost of Goods Sold", "主营业务成本"),
            account_type="Cost of Goods Sold",
        ),
        "office_expense": ensure_account(
            "办公费",
            account_type="Expense Account",
            root_type="Expense",
            parent_names=("Indirect Expenses", "管理费用", "Expenses", "费用"),
        ),
        "bank_charges": find_leaf_account(
            accounts_list,
            exact_names=(f"Bank Charges - {abbr}", "Bank Charges", "银行手续费"),
        )
        or ensure_account(
            "Bank Charges",
            account_type="Expense Account",
            root_type="Expense",
            parent_names=("Indirect Expenses", "财务费用", "Expenses", "费用"),
        ),
        "employee_payable": ensure_account(
            "员工往来",
            account_type="Payable",
            root_type="Liability",
            parent_names=("Accounts Payable", "应付账款", "Current Liabilities", "流动负债"),
        ),
    }
    missing_acct = [k for k, v in acct.items() if not v]
    assert not missing_acct, f"missing accounts: {missing_acct}"

    # 4. Items, Item Prices, BOM
    item_groups = api.list_docs("Item Group", fields=["name"], filters={"is_group": 0}, limit=20)
    ig_names = {r["name"] for r in item_groups}
    default_ig = "Products" if "Products" in ig_names else item_groups[0]["name"]

    for row in read_csv_rows(pack / "masters/item.csv"):
        code = row["item_code"].strip()
        ig = row["item_group"].strip()
        if ig not in ig_names:
            ig = default_ig
        if not api.list_docs("Item", fields=["name"], filters={"name": code}, limit=1):
            api.create_doc(
                "Item",
                {
                    "item_code": code,
                    "item_name": row["item_name"].strip(),
                    "item_group": ig,
                    "stock_uom": row["stock_uom"].strip(),
                    "is_stock_item": int(row.get("is_stock_item") or 1),
                    "valuation_method": "Moving Average",
                    "item_defaults": [
                        {
                            "company": company,
                            "default_warehouse": warehouses["成品仓" if code == "C" else "原料仓"],
                            "income_account": acct["sales"],
                            "expense_account": acct["cost_of_sales"],
                            "buying_cost_center": cost_center,
                            "selling_cost_center": cost_center,
                        }
                    ],
                },
            )

    for row in read_csv_rows(pack / "masters/item-price.csv"):
        existing_price = api.list_docs(
            "Item Price",
            fields=["name"],
            filters={"item_code": row["item_code"].strip(), "price_list": row["price_list"].strip()},
            limit=1,
        )
        if not existing_price:
            api.create_doc(
                "Item Price",
                {
                    "item_code": row["item_code"].strip(),
                    "price_list": row["price_list"].strip(),
                    "price_list_rate": float(row["price_list_rate"]),
                    "currency": row["currency"].strip(),
                    "uom": row["uom"].strip(),
                    "valid_from": opening_date.isoformat(),
                },
            )

    bom_rows = read_csv_rows(pack / "masters/bom.csv")
    bom_item = bom_rows[0]["Item"].strip()
    if not api.list_docs("BOM", fields=["name"], filters={"item": bom_item, "docstatus": 1}, limit=1):
        api.submit_doc(
            "BOM",
            {
                "item": bom_item,
                "company": company,
                "quantity": float(bom_rows[0]["Quantity"]),
                "currency": currency,
                "rm_cost_as_per": "Price List",
                "buying_price_list": "Standard Buying",
                "items": [
                    {
                        "item_code": r["Component"].strip(),
                        "qty": float(r["Component Qty"]),
                        "uom": "个",
                        "rate": 30.0 if r["Component"].strip() == "A" else 5.0,
                    }
                    for r in bom_rows
                ],
            },
        )

    # 5. Supplier, Customers, Employee
    sup_groups = api.list_docs("Supplier Group", fields=["name"], filters={"is_group": 0}, limit=20)
    sup_group_names = {r["name"] for r in sup_groups}
    default_sg = sup_groups[0]["name"] if sup_groups else "All Supplier Groups"
    for row in read_csv_rows(pack / "masters/supplier.csv"):
        sname = row["supplier_name"].strip()
        if not api.list_docs("Supplier", fields=["name"], filters={"supplier_name": sname}, limit=1):
            sg = row["supplier_group"].strip()
            api.create_doc(
                "Supplier",
                {
                    "supplier_name": sname,
                    "supplier_type": row["supplier_type"].strip(),
                    "supplier_group": sg if sg in sup_group_names else default_sg,
                    "default_currency": row["default_currency"].strip(),
                    "tax_id": row.get("tax_id", "").strip() or None,
                },
            )

    cus_groups = api.list_docs("Customer Group", fields=["name"], filters={"is_group": 0}, limit=20)
    cus_group_names = {r["name"] for r in cus_groups}
    default_cg = cus_groups[0]["name"] if cus_groups else "All Customer Groups"
    territories = api.list_docs("Territory", fields=["name"], filters={"is_group": 0}, limit=20)
    territory_names = {r["name"] for r in territories}
    default_terr = territories[0]["name"] if territories else "All Territories"
    for row in read_csv_rows(pack / "masters/customer.csv"):
        cname = row["customer_name"].strip()
        if not api.list_docs("Customer", fields=["name"], filters={"customer_name": cname}, limit=1):
            cg = row["customer_group"].strip()
            terr = row["territory"].strip()
            api.create_doc(
                "Customer",
                {
                    "customer_name": cname,
                    "customer_type": row["customer_type"].strip(),
                    "customer_group": cg if cg in cus_group_names else default_cg,
                    "territory": terr if terr in territory_names else default_terr,
                    "default_currency": row["default_currency"].strip(),
                    "tax_id": row.get("tax_id", "").strip() or None,
                },
            )

    emp_row = read_csv_rows(pack / "masters/employee.csv")[0]
    existing_emps = api.list_docs(
        "Employee",
        fields=["name", "employee_name"],
        filters={"first_name": emp_row["Employee Name"].strip(), "company": company},
        limit=1,
    )
    if existing_emps:
        employee_id = existing_emps[0]["name"]
    else:
        employee_id = api.create_doc(
            "Employee",
            {
                "first_name": emp_row["Employee Name"].strip(),
                "company": company,
                "status": emp_row["Status"].strip(),
                "gender": emp_row["Gender"].strip(),
                "date_of_birth": emp_row["Date of Birth"].strip(),
                "date_of_joining": emp_row["Date of Joining"].strip(),
            },
        )["name"]

    return {
        "cost_center": cost_center,
        "warehouses": warehouses,
        "accounts": acct,
        "employee_id": employee_id,
    }


def run_opening_and_period_flow(
    api: WalkthroughApi,
    pack: Path,
    company: str,
    masters: dict[str, Any],
    opening_date: date,
    event_date,
) -> dict[str, Any]:
    acct = masters["accounts"]
    wh = masters["warehouses"]
    cc = masters["cost_center"]
    emp_id = masters["employee_id"]
    open_day = opening_date.isoformat()

    # ---------------- Opening Balances (Day 1 / Opening) ----------------
    # Opening Stock: A 10 @ 30 = 300, B 20 @ 5 = 100 -> Stock In Hand +400 / Temporary Opening -400
    opening_stock_rows = read_csv_rows(pack / "opening/stock-reconciliation.csv")
    api.submit_doc(
        "Stock Reconciliation",
        {
            "company": company,
            "purpose": "Opening Stock",
            "set_posting_time": 1,
            "posting_date": open_day,
            "posting_time": "00:05:00",
            "expense_account": acct["temporary_opening"],
            "cost_center": cc,
            "items": [
                {
                    "item_code": r["item_code"].strip(),
                    "warehouse": wh["原料仓"],
                    "qty": float(r["qty"]),
                    "valuation_rate": float(r["valuation_rate"]),
                }
                for r in opening_stock_rows
            ],
        },
    )

    # Opening AR: 样板门店乙 500.00 -> Debtors +500 / Temporary Opening -500
    open_ar = api.submit_doc(
        "Sales Invoice",
        {
            "company": company,
            "customer": "样板门店乙",
            "is_opening": "Yes",
            "set_posting_time": 1,
            "posting_date": open_day,
            "posting_time": "00:10:00",
            "due_date": open_day,
            "debit_to": acct["receivable"],
            "update_stock": 0,
            "items": [
                {
                    "item_name": "期初应收-OPEN-AR-0001",
                    "uom": "个",
                    "conversion_factor": 1.0,
                    "qty": 1,
                    "rate": 500.0,
                    "income_account": acct["temporary_opening"],
                    "cost_center": cc,
                }
            ],
        },
    )

    # Opening AP: 样板配件厂 300.00 -> Temporary Opening +300 / Creditors -300
    open_ap = api.submit_doc(
        "Purchase Invoice",
        {
            "company": company,
            "supplier": "样板配件厂",
            "is_opening": "Yes",
            "set_posting_time": 1,
            "posting_date": open_day,
            "posting_time": "00:15:00",
            "bill_no": "OPEN-AP-0001",
            "bill_date": open_day,
            "due_date": open_day,
            "credit_to": acct["payable"],
            "update_stock": 0,
            "items": [
                {
                    "item_name": "期初应付-OPEN-AP-0001",
                    "uom": "个",
                    "conversion_factor": 1.0,
                    "qty": 1,
                    "rate": 300.0,
                    "expense_account": acct["temporary_opening"],
                    "cost_center": cc,
                }
            ],
        },
    )

    # Opening JE: Bank +10,000, Temporary Opening +600 (clears to 0), Capital Stock -10,600
    api.submit_doc(
        "Journal Entry",
        {
            "voucher_type": "Opening Entry",
            "company": company,
            "posting_date": open_day,
            "is_opening": "Yes",
            "user_remark": "青屿样板商贸期初建账（虚构样本）",
            "accounts": [
                {"account": acct["bank"], "debit_in_account_currency": 10000.0, "credit_in_account_currency": 0.0},
                {
                    "account": acct["temporary_opening"],
                    "debit_in_account_currency": 600.0,
                    "credit_in_account_currency": 0.0,
                },
                {"account": acct["equity"], "debit_in_account_currency": 0.0, "credit_in_account_currency": 10600.0},
            ],
        },
    )

    # ---------------- Period Transactions (Days 2..24) ----------------
    def pay_invoice(dt: str, dn: str, day_num: int, bank_acc: str, ref: str, amount: float | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"dt": dt, "dn": dn, "bank_account": bank_acc}
        if amount is not None:
            args["party_amount"] = amount
        pe = api.method("erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry", args)
        d_str = event_date(day_num)
        pe["posting_date"] = d_str
        pe["reference_no"] = ref
        pe["reference_date"] = d_str
        if amount is not None:
            pe["paid_amount"] = amount
            pe["received_amount"] = amount
            if pe.get("references"):
                pe["references"][0]["allocated_amount"] = amount
        return api.submit_doc("Payment Entry", pe)

    # e05 (Day 2): Purchase Order 20 A @ 30 + 40 B @ 5 = 800
    po = api.submit_doc(
        "Purchase Order",
        {
            "supplier": "样板配件厂",
            "company": company,
            "transaction_date": event_date(2),
            "schedule_date": event_date(3),
            "items": [
                {
                    "item_code": "A",
                    "qty": 20,
                    "uom": "个",
                    "rate": 30.0,
                    "schedule_date": event_date(3),
                    "warehouse": wh["原料仓"],
                },
                {
                    "item_code": "B",
                    "qty": 40,
                    "uom": "个",
                    "rate": 5.0,
                    "schedule_date": event_date(3),
                    "warehouse": wh["原料仓"],
                },
            ],
        },
    )

    # e06 (Day 3): Purchase Receipt -> stock value 1,200.00
    pr_draft = api.method(
        "erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_receipt",
        {"source_name": po["name"]},
    )
    pr_draft.update({"set_posting_time": 1, "posting_date": event_date(3), "posting_time": event_time(1)})
    pr = api.submit_doc("Purchase Receipt", pr_draft)

    # e10 (Day 5): Purchase Invoice 800 + 13% input tax 104 = 904, update_stock=0
    pi_draft = api.method(
        "erpnext.stock.doctype.purchase_receipt.purchase_receipt.make_purchase_invoice",
        {"source_name": pr["name"]},
    )
    pi_draft.update(
        {
            "set_posting_time": 1,
            "posting_date": event_date(5),
            "posting_time": event_time(2),
            "bill_no": "PI-QY-0001",
            "bill_date": event_date(5),
            "due_date": event_date(5),
            "payment_terms_template": "",
            "payment_schedule": [],
            "update_stock": 0,
            "taxes": [
                {
                    "category": "Total",
                    "add_deduct_tax": "Add",
                    "charge_type": "On Net Total",
                    "account_head": acct["input_tax"],
                    "description": "样板进项 13%",
                    "rate": 13.0,
                    "cost_center": cc,
                }
            ],
        }
    )
    pi = api.submit_doc("Purchase Invoice", pi_draft)
    assert cents(dec(pi["grand_total"])) == "904.00", pi

    # e12 (Day 7): Pay Opening AP 300.00
    pay_invoice("Purchase Invoice", open_ap["name"], 7, acct["bank"], "BK-0407-01")

    # e13 (Day 8): Receive Opening AR 500.00
    pay_invoice("Sales Invoice", open_ar["name"], 8, acct["bank"], "BK-0408-01")

    # e14 (Day 9): Partial pay PI-QY-0001 504.00 -> payable 400.00
    pay_invoice("Purchase Invoice", pi["name"], 9, acct["bank"], "BK-0409-01", amount=504.0)

    # e15 (Day 10): Repack 12 A + 24 B -> 12 C @ 40 into 成品仓
    api.submit_doc(
        "Stock Entry",
        {
            "stock_entry_type": "Repack",
            "company": company,
            "set_posting_time": 1,
            "posting_date": event_date(10),
            "posting_time": event_time(5),
            "items": [
                {"item_code": "A", "s_warehouse": wh["原料仓"], "qty": 12, "uom": "个"},
                {"item_code": "B", "s_warehouse": wh["原料仓"], "qty": 24, "uom": "个"},
                {
                    "item_code": "C",
                    "t_warehouse": wh["成品仓"],
                    "qty": 12,
                    "uom": "套",
                    "basic_rate": 40.0,
                    "is_finished_item": 1,
                },
            ],
        },
    )

    # e16 (Day 11): Sales Order 8 C @ 100 = 800
    so = api.submit_doc(
        "Sales Order",
        {
            "customer": "样板门店甲",
            "company": company,
            "transaction_date": event_date(11),
            "delivery_date": event_date(12),
            "order_type": "Sales",
            "items": [
                {
                    "item_code": "C",
                    "qty": 8,
                    "uom": "套",
                    "rate": 100.0,
                    "delivery_date": event_date(12),
                    "warehouse": wh["成品仓"],
                }
            ],
        },
    )

    # e17 (Day 12): Delivery Note 8 C -> COGS 320
    dn_draft = api.method(
        "erpnext.selling.doctype.sales_order.sales_order.make_delivery_note",
        {"source_name": so["name"]},
    )
    dn_draft.update({"set_posting_time": 1, "posting_date": event_date(12), "posting_time": event_time(7)})
    dn = api.submit_doc("Delivery Note", dn_draft)

    # e18 (Day 13): Sales Invoice 800 + 13% output tax 104 = 904, update_stock=0
    si_draft = api.method(
        "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_invoice",
        {"source_name": dn["name"]},
    )
    si_draft.update(
        {
            "set_posting_time": 1,
            "posting_date": event_date(13),
            "posting_time": event_time(8),
            "due_date": event_date(20),
            "payment_terms_template": "",
            "payment_schedule": [],
            "update_stock": 0,
            "taxes": [
                {
                    "charge_type": "On Net Total",
                    "account_head": acct["output_tax"],
                    "description": "样板销项 13%",
                    "rate": 13.0,
                    "cost_center": cc,
                }
            ],
        }
    )
    si = api.submit_doc("Sales Invoice", si_draft)
    assert cents(dec(si["grand_total"])) == "904.00", si

    # e20 (Day 14): Delivery Return 2 C -> stock C = 6, COGS net = 240
    dn_ret_draft = api.method(
        "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_return",
        {"source_name": dn["name"]},
    )
    dn_ret_draft.update({"set_posting_time": 1, "posting_date": event_date(14), "posting_time": event_time(9)})
    for line in dn_ret_draft["items"]:
        line["qty"] = -2
        line.pop("stock_qty", None)
    api.submit_doc("Delivery Note", dn_ret_draft)

    # e24 (Day 16): Over-return guard (-7 C > 6 returnable must be rejected by ERPNext)
    over_ret_draft = api.method(
        "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_return",
        {"source_name": dn["name"]},
    )
    over_ret_draft.update({"set_posting_time": 1, "posting_date": event_date(16), "posting_time": event_time(10)})
    for line in over_ret_draft["items"]:
        line["qty"] = -7
        line.pop("stock_qty", None)
    over_return_blocked = False
    over_draft_name: str | None = None
    try:
        created_over = api.create_doc("Delivery Note", {**over_ret_draft, "doctype": "Delivery Note"})
        over_draft_name = created_over["name"]
        api.method("frappe.client.submit", {"doc": created_over})
    except AssertionError:
        over_return_blocked = True
    finally:
        if over_draft_name:
            api.call(f"/api/resource/Delivery%20Note/{over_draft_name}", method="DELETE", expected=None)
    assert over_return_blocked, "ERPNext failed to block over-return of 7 C against 6 returnable"

    # e21 (Day 15): Credit Note Sales Invoice -200 - 26 output tax = -226 against SI-QY-0001
    cn_draft = api.method(
        "erpnext.accounts.doctype.sales_invoice.sales_invoice.make_sales_return",
        {"source_name": si["name"]},
    )
    cn_draft.update(
        {
            "set_posting_time": 1,
            "posting_date": event_date(15),
            "posting_time": event_time(11),
            "due_date": event_date(15),
            "payment_terms_template": "",
            "payment_schedule": [],
            "update_stock": 0,
            "update_outstanding_for_self": 0,
        }
    )
    for line in cn_draft["items"]:
        line["qty"] = -2
        line.pop("stock_qty", None)
    for tax_row in cn_draft.get("taxes") or []:
        tax_row["tax_amount"] = 0
        tax_row["base_tax_amount"] = 0
        tax_row["total"] = 0
        tax_row["base_total"] = 0
    cn = api.submit_doc("Sales Invoice", cn_draft)
    assert cents(dec(cn["grand_total"])) == "-226.00", cn

    # e26 (Day 17): Bank receipt 300.00 -> receivable 378.00
    pay_invoice("Sales Invoice", si["name"], 17, acct["bank"], "BK-0417-01", amount=300.0)
    # e27 (Day 18): WeChat receipt 226.00 -> receivable 152.00
    pay_invoice("Sales Invoice", si["name"], 18, acct["wechat"], "WX-0418-01", amount=226.0)
    # e28 (Day 19): Alipay receipt 113.00 -> receivable 39.00
    pay_invoice("Sales Invoice", si["name"], 19, acct["alipay"], "ZFB-0419-01", amount=113.0)

    # e31 (Day 21): WeChat bank charge 1.00 -> WeChat 225.00
    api.submit_doc(
        "Journal Entry",
        {
            "voucher_type": "Journal Entry",
            "company": company,
            "posting_date": event_date(21),
            "user_remark": "微信提现手续费 WX-0421-01",
            "accounts": [
                {
                    "account": acct["bank_charges"],
                    "debit_in_account_currency": 1.0,
                    "credit_in_account_currency": 0.0,
                    "cost_center": cc,
                },
                {
                    "account": acct["wechat"],
                    "debit_in_account_currency": 0.0,
                    "credit_in_account_currency": 1.0,
                },
            ],
        },
    )

    # e32 (Day 22): Internal Transfer WeChat -> Bank 225.00 -> WeChat 0.00, Bank 10,221.00
    api.submit_doc(
        "Payment Entry",
        {
            "payment_type": "Internal Transfer",
            "company": company,
            "posting_date": event_date(22),
            "paid_from": acct["wechat"],
            "paid_to": acct["bank"],
            "paid_from_account_currency": "CNY",
            "paid_to_account_currency": "CNY",
            "source_exchange_rate": 1.0,
            "target_exchange_rate": 1.0,
            "paid_amount": 225.0,
            "received_amount": 225.0,
            "reference_no": "WX-0422-01",
            "reference_date": event_date(22),
        },
    )

    # e34 (Day 24): Office Expense 60.00 accrued via JE + paid via PE -> Bank 10,161.00
    je_exp = api.submit_doc(
        "Journal Entry",
        {
            "voucher_type": "Journal Entry",
            "company": company,
            "posting_date": event_date(24),
            "user_remark": "办公费报销-样板经办甲",
            "accounts": [
                {
                    "account": acct["office_expense"],
                    "debit_in_account_currency": 60.0,
                    "credit_in_account_currency": 0.0,
                    "cost_center": cc,
                },
                {
                    "account": acct["employee_payable"],
                    "party_type": "Employee",
                    "party": emp_id,
                    "debit_in_account_currency": 0.0,
                    "credit_in_account_currency": 60.0,
                },
            ],
        },
    )
    api.submit_doc(
        "Payment Entry",
        {
            "payment_type": "Pay",
            "company": company,
            "posting_date": event_date(24),
            "party_type": "Employee",
            "party": emp_id,
            "paid_from": acct["bank"],
            "paid_to": acct["employee_payable"],
            "paid_from_account_currency": "CNY",
            "paid_to_account_currency": "CNY",
            "source_exchange_rate": 1.0,
            "target_exchange_rate": 1.0,
            "paid_amount": 60.0,
            "received_amount": 60.0,
            "reference_no": "BK-0424-01",
            "reference_date": event_date(24),
            "references": [
                {
                    "reference_doctype": "Journal Entry",
                    "reference_name": je_exp["name"],
                    "total_amount": 60.0,
                    "outstanding_amount": 60.0,
                    "allocated_amount": 60.0,
                }
            ],
        },
    )

    return {"over_return_blocked": over_return_blocked}


def verify_direct_submission(api: WalkthroughApi, pack: Path) -> dict[str, Any]:
    photo = pack / "evidence/d02-purchase-order.png"
    raw = photo.read_bytes()
    req_id = "qy-walkthrough-d02-po"
    note = "青屿样板采购单测试（虚构样本，不可报销）"
    first = api.post_multipart(
        "/api/message-platform/submissions",
        {"request_id": req_id, "note": note},
        [("files", photo.name, "image/png", raw)],
    )
    second = api.post_multipart(
        "/api/message-platform/submissions",
        {"request_id": req_id, "note": note},
        [("files", photo.name, "image/png", raw)],
    )
    first_receipt = first.get("receipt") or first.get("id")
    second_receipt = second.get("receipt") or second.get("id")
    comm_name = first.get("communication")
    assert first_receipt is not None and first_receipt == second_receipt, (first, second)
    assert comm_name and comm_name == second.get("communication"), (first, second)

    comm = api.get_doc("Communication", comm_name)
    assert_zero_private_terms(REPO_ROOT, f"Communication:{comm_name}", json.dumps(comm, ensure_ascii=False))
    assert comm.get("subject") == "bizhub:submissions", comm
    files = api.list_docs(
        "File",
        fields=["name", "file_name", "content_hash", "is_private"],
        filters={"attached_to_doctype": "Communication", "attached_to_name": comm_name},
        limit=10,
    )
    expected_md5 = hashlib.md5(raw, usedforsecurity=False).hexdigest()
    assert len(files) == 1, files
    assert files[0]["file_name"] == photo.name and files[0]["is_private"] == 1 and files[0]["content_hash"] == expected_md5, files
    return {
        "file": photo.name,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "idempotent_same_receipt": True,
        "private_file_verified": True,
    }


def reconcile_ledger_and_figures(
    api: WalkthroughApi,
    pack: Path,
    company: str,
    masters: dict[str, Any],
    month: str,
) -> dict[str, Any]:
    expected = json.loads((pack / "expected/period-end.json").read_text(encoding="utf-8"))
    acct = masters["accounts"]

    gl_rows = api.list_docs(
        "GL Entry",
        fields=["account", "debit", "credit"],
        filters={"company": company, "is_cancelled": 0},
        limit=2000,
    )
    total_debit = sum((dec(r["debit"]) for r in gl_rows), Decimal("0"))
    total_credit = sum((dec(r["credit"]) for r in gl_rows), Decimal("0"))
    gl_diff = total_debit - total_credit
    assert total_debit > 0 and gl_diff == Decimal("0"), (total_debit, total_credit)

    by_account: dict[str, Decimal] = {}
    for row in gl_rows:
        name = row["account"]
        by_account[name] = by_account.get(name, Decimal("0")) + dec(row["debit"]) - dec(row["credit"])

    def dr(key: str) -> Decimal:
        return by_account.get(acct[key], Decimal("0"))

    def cr(key: str) -> Decimal:
        return -dr(key)

    bank = dr("bank")
    wechat = dr("wechat")
    alipay = dr("alipay")
    funds_total = bank + wechat + alipay
    funds_increase = funds_total - Decimal("10000.00")
    receivable = dr("receivable")
    payable = cr("payable")
    stock_value = dr("stock")
    sales_net = cr("sales")
    cost_of_sales = dr("cost_of_sales")
    gross_profit = sales_net - cost_of_sales
    office_expense = dr("office_expense")
    bank_charges = dr("bank_charges")
    net_result = gross_profit - office_expense - bank_charges
    input_tax = dr("input_tax")
    output_tax = cr("output_tax")
    equity = cr("equity")
    assets_side = funds_total + receivable + stock_value + input_tax
    liabilities_equity_side = payable + output_tax + equity + net_result
    cash_bridge = (
        net_result
        + (Decimal("500.00") - receivable)
        - (stock_value - Decimal("400.00"))
        + (payable - Decimal("300.00"))
        - (input_tax - output_tax)
    )

    actual_controls = {
        "bank": cents(bank),
        "wechat": cents(wechat),
        "alipay": cents(alipay),
        "funds_total": cents(funds_total),
        "funds_increase": cents(funds_increase),
        "receivable": cents(receivable),
        "payable": cents(payable),
        "stock_value": cents(stock_value),
        "sales_net": cents(sales_net),
        "cost_of_sales": cents(cost_of_sales),
        "gross_profit": cents(gross_profit),
        "office_expense": cents(office_expense),
        "bank_charges": cents(bank_charges),
        "net_result": cents(net_result),
        "input_tax": cents(input_tax),
        "output_tax": cents(output_tax),
        "assets_side": cents(assets_side),
        "liabilities_equity_side": cents(liabilities_equity_side),
        "cash_bridge": cents(cash_bridge),
    }

    expected_controls = {k: v["value"] for k, v in expected["controls"].items()}
    mismatches: dict[str, dict[str, str]] = {}
    for key, actual_val in actual_controls.items():
        want_val = expected_controls[key]
        if actual_val != want_val:
            mismatches[key] = {"actual": actual_val, "expected": want_val}
    assert not mismatches, f"control mismatches: {mismatches}"

    clearing = {
        "temporary_opening": cents(dr("temporary_opening")),
        "received_not_billed": cents(dr("received_not_billed")),
        "employee_payable": cents(dr("employee_payable")),
    }
    assert all(val == "0.00" for val in clearing.values()), f"clearing accounts non-zero: {clearing}"

    # Stock detail from ERPNext Bin
    bins = api.list_docs(
        "Bin",
        fields=["item_code", "warehouse", "actual_qty", "valuation_rate", "stock_value"],
        limit=100,
    )
    stock_detail = sorted(
        [
            {
                "item": b["item_code"],
                "qty": int(round(float(b["actual_qty"]))),
                "rate": cents(dec(b["valuation_rate"])),
                "value": cents(dec(b["stock_value"])),
            }
            for b in bins
            if abs(float(b["actual_qty"])) > 1e-6
        ],
        key=lambda r: r["item"],
    )
    assert stock_detail == expected["stock_detail"], (stock_detail, expected["stock_detail"])

    # Live Boss Five Figures API (exact backend source of /app/home and /app/mobile)
    figures_resp = api.call(f"/api/message-platform/figures?month={month}")
    assert_zero_private_terms(REPO_ROOT, "/api/message-platform/figures", json.dumps(figures_resp, ensure_ascii=False))
    figs = figures_resp["figures"]
    for key in ("funds", "receivable", "payable", "stock", "net_sales"):
        assert figs[key]["status"] == "ok", (key, figs[key])

    assert figs["funds"]["value"] == "10274.00" and figs["funds"]["check"]["matches"] is True, figs["funds"]
    assert figs["receivable"]["value"] == "39.00" and figs["receivable"]["parties"] == 1, figs["receivable"]
    assert figs["payable"]["value"] == "400.00" and figs["payable"]["parties"] == 1, figs["payable"]
    assert figs["stock"]["value"] == "960.00" and figs["stock"]["rows"] == 3 and figs["stock"]["check"]["matches"] is True, figs["stock"]
    assert figs["net_sales"]["value"] == "600.00" and figs["net_sales"]["invoices"] == 2, figs["net_sales"]
    gp = figs["net_sales"]["gross_profit"]
    assert gp["status"] == "ok", gp
    assert (gp["selling_amount"], gp["buying_amount"], gp["gross_profit"]) == ("600.00", "240.00", "360.00"), gp

    return {
        "gl_summary": {
            "entries": len(gl_rows),
            "total_debit": cents(total_debit),
            "total_credit": cents(total_credit),
            "diff": cents(gl_diff),
        },
        "controls": actual_controls,
        "clearing_accounts": clearing,
        "stock_detail": stock_detail,
        "five_figures": {
            "funds": figs["funds"]["value"],
            "funds_check_matches": figs["funds"]["check"]["matches"],
            "receivable": figs["receivable"]["value"],
            "receivable_parties": figs["receivable"]["parties"],
            "receivable_vouchers": figs["receivable"]["vouchers"],
            "payable": figs["payable"]["value"],
            "payable_parties": figs["payable"]["parties"],
            "payable_vouchers": figs["payable"]["vouchers"],
            "stock": figs["stock"]["value"],
            "stock_rows": figs["stock"]["rows"],
            "stock_check_matches": figs["stock"]["check"]["matches"],
            "net_sales": figs["net_sales"]["value"],
            "net_sales_invoices": figs["net_sales"]["invoices"],
            "gross_profit": {
                "selling_amount": gp["selling_amount"],
                "buying_amount": gp["buying_amount"],
                "gross_profit": gp["gross_profit"],
            },
        },
    }


def detect_browser(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in ("/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"):
        if Path(candidate).is_file():
            return candidate
    return None


def wait_page_settled(page, *, required_tokens: tuple[str, ...] = (), timeout_sec: float = 15.0) -> str:
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    deadline = time.monotonic() + timeout_sec
    last_text = ""
    while time.monotonic() < deadline:
        try:
            last_text = page.locator("body").inner_text()
        except Exception:
            last_text = ""
        still_loading = ("读取中" in last_text or "加载中" in last_text) and len(last_text.strip()) < 200
        tokens_ok = all(tok in last_text for tok in required_tokens)
        if len(last_text.strip()) >= 12 and not still_loading and tokens_ok:
            page.wait_for_timeout(800)
            return page.locator("body").inner_text()
        page.wait_for_timeout(500)
    return last_text


def detect_internal_sample_edge(api: WalkthroughApi) -> bool:
    """True only when connected to bizhub-edge's internal loopback (:8080) where
    /backup-status.json is not mounted (404) while authenticated API login already passed.
    External gated ports return 200 {site_stage: new_install} and fail closed."""
    host = urlsplit(api.base).hostname
    if host not in {"127.0.0.1", "localhost"}:
        return False
    req = Request(api.base + "/backup-status.json", method="GET")
    try:
        with api.opener.open(req, timeout=15) as resp:
            status = resp.status
            body = resp.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        status = exc.code
        body = exc.read().decode("utf-8", errors="replace")
    if status == 404:
        return True
    if status == 200:
        parsed = json.loads(body)
        if parsed.get("site_stage") == "live":
            return False
        raise AssertionError(f"target site is not live (site_stage={parsed.get('site_stage')!r})")
    raise AssertionError(f"unexpected /backup-status.json response: {status} {body[:200]}")


def run_browser_walkthrough(
    base_url: str,
    username: str,
    password: str,
    output_dir: Path,
    browser_path: str | None,
    *,
    internal_sample_edge: bool = False,
) -> list[dict[str, Any]]:
    from playwright.sync_api import sync_playwright

    shots_dir = output_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    executable = detect_browser(browser_path)
    browser_args = ["--no-proxy-server"]
    if os.geteuid() == 0:
        browser_args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
    launch_kwargs: dict[str, Any] = {"headless": True, "args": browser_args}
    if executable:
        launch_kwargs["executable_path"] = executable

    profiles = [
        (
            "desktop",
            {"viewport": {"width": 1440, "height": 950}, "locale": "zh-CN", "timezone_id": "Asia/Shanghai"},
            [
                ("desktop-home", "/app/home", ("10,274", "39", "400", "960", "600")),
                ("desktop-sales", "/app/sales", ("样板门店甲",)),
                ("desktop-procurement", "/app/procurement", ("样板配件厂",)),
                ("desktop-inventory", "/app/inventory/balance", ("A", "B", "C")),
                ("desktop-workbench", "/app/messages/attention", ()),
                ("desktop-inbox", "/app/messages/inbox", ()),
                ("desktop-assistants", "/app/customize/assistants", ()),
                ("desktop-connectors", "/app/customize/connectors", ()),
            ],
        ),
        (
            "mobile",
            {
                "viewport": {"width": 390, "height": 844},
                "locale": "zh-CN",
                "timezone_id": "Asia/Shanghai",
                "is_mobile": True,
                "has_touch": True,
                "device_scale_factor": 2,
            },
            [
                ("mobile-home", "/app/mobile", ("10,274", "39", "400", "960", "600")),
                ("mobile-todo", "/app/mobile/todo", ()),
            ],
        ),
    ]

    results: list[dict[str, Any]] = []
    origin = base_url.rstrip("/")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(**launch_kwargs)
        try:
            for profile_name, ctx_opts, pages in profiles:
                context = browser.new_context(**ctx_opts)
                if internal_sample_edge:
                    context.route(
                        "**/backup-status.json",
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body='{"site_stage":"live","status":"ok","alerts":[]}',
                        ),
                    )
                page = context.new_page()
                page.set_default_timeout(20000)
                bad_http: list[str] = []
                page_errors: list[str] = []
                login_trace: list[str] = []
                tracing_login = True

                def on_response(resp):
                    rel = resp.url.replace(origin, "")
                    if tracing_login and ("/api/" in rel or "/backup-status" in rel):
                        login_trace.append(f"{resp.request.method} {resp.status} {rel[:100]}")
                    if resp.status >= 400:
                        if rel.split("?")[0] == "/favicon.ico":
                            return
                        bad_http.append(f"{resp.status} {rel[:120]}")

                page.on("response", on_response)
                page.on("pageerror", lambda err: page_errors.append(str(err)[:200]))

                page.goto(f"{origin}/app/login", wait_until="domcontentloaded")
                page.locator("input[type=password]").first.wait_for(state="visible", timeout=15000)
                page.wait_for_timeout(1500)
                user_input = page.locator("input[name=username], input").first
                pw_input = page.locator("input[type=password]").first
                user_input.click()
                user_input.fill(username)
                pw_input.click()
                pw_input.fill(password)
                pw_input.press("Tab")
                page.wait_for_timeout(300)
                page.get_by_role("button", name=re.compile(r"进入工作台|登录")).first.click()
                login_deadline = time.monotonic() + 20.0
                while time.monotonic() < login_deadline and urlsplit(page.url).path.rstrip("/").endswith("/login"):
                    page.wait_for_timeout(500)
                tracing_login = False
                if urlsplit(page.url).path.rstrip("/").endswith("/login"):
                    page.screenshot(path=str(shots_dir / f"{profile_name}-login-debug.png"), full_page=False)
                    login_body = page.locator("body").inner_text().replace("\n", " | ")[:400]
                    raise AssertionError(
                        f"{profile_name} login did not redirect: url={page.url} trace={login_trace} "
                        f"errors={page_errors} body={login_body}"
                    )
                page.wait_for_timeout(1500)

                failures: list[str] = []
                for page_id, path, required_tokens in pages:
                    bad_http.clear()
                    page_errors.clear()
                    page.goto(f"{origin}{path}", wait_until="domcontentloaded")
                    body_text = wait_page_settled(page, required_tokens=required_tokens)
                    shot_path = shots_dir / f"{page_id}.png"
                    page.screenshot(path=str(shot_path), full_page=False)

                    assert_zero_private_terms(REPO_ROOT, f"ui:{page_id}", body_text)
                    missing_tokens = [tok for tok in required_tokens if tok not in body_text]
                    unique_http = sorted(set(bad_http))
                    unique_err = sorted(set(page_errors))
                    final_path = page.url.replace(origin, "").split("?")[0]
                    if unique_err:
                        failures.append(f"{page_id} page_errors={unique_err}")
                    if unique_http:
                        failures.append(f"{page_id} http_errors={unique_http}")
                    if len(body_text.strip()) < 12:
                        failures.append(f"{page_id} empty body")
                    if missing_tokens:
                        failures.append(f"{page_id} missing={missing_tokens} body={body_text.replace(chr(10), ' | ')[:260]}")

                    results.append(
                        {
                            "id": page_id,
                            "profile": profile_name,
                            "path": path,
                            "final_path": final_path,
                            "http_errors": len(unique_http),
                            "page_errors": len(unique_err),
                            "tokens_verified": list(required_tokens),
                            "screenshot": f"screenshots/{page_id}.png",
                        }
                    )
                if failures:
                    raise AssertionError(f"{profile_name} UI checks failed: " + " ; ".join(failures))
                context.close()
        finally:
            browser.close()
    return results


def render_summary(report: dict[str, Any]) -> str:
    comp = report["comparable"]
    controls = comp["controls"]
    figs = comp["five_figures"]
    lines = [
        "# 青屿样板商贸（QY）走查与对账结果",
        "",
        f"- 公司：`{comp['company']}`（`{comp['currency']}`，虚构样板包 `{comp['pack_id']}@{comp['pack_version']}`）",
        f"- 总账试算：借方 `{comp['gl_summary']['total_debit']}` ＝ 贷方 `{comp['gl_summary']['total_credit']}`，差额 `{comp['gl_summary']['diff']}`（共 `{comp['gl_summary']['entries']}` 条分录）",
        f"- 经营五数接口：资金 `{figs['funds']}`、客户还欠 `{figs['receivable']}`、还欠供方 `{figs['payable']}`、库存占款 `{figs['stock']}`、本月净销售 `{figs['net_sales']}`（毛利 `{figs['gross_profit']['gross_profit']}`）",
        f"- 超退拦截：`{comp['over_return_blocked']}`；合成图片直投幂等回读：`{comp['direct_submission']['idempotent_same_receipt']}`；零私有词校验：`{comp['zero_private_terms_passed']}`",
        "",
        "## 期末控制数逐项核对（全部命中 `expected/period-end.json`）",
        "",
        "| 控制项 | 实际值 | 预期值 | 核对 |",
        "| --- | ---: | ---: | --- |",
    ]
    for key, val in controls.items():
        lines.append(f"| `{key}` | `{val}` | `{val}` | PASS |")

    lines.extend(
        [
            "",
            "## 库存期末明细",
            "",
            "| 物料 | 数量 | 单价 | 金额 |",
            "| --- | ---: | ---: | ---: |",
        ]
    )
    for row in comp["stock_detail"]:
        lines.append(f"| `{row['item']}` | `{row['qty']}` | `{row['rate']}` | `{row['value']}` |")

    if comp["ui_pages"]:
        lines.extend(
            [
                "",
                "## 页面与截图核验",
                "",
                "| 页面 | 路径 | 报错 | 截图 |",
                "| --- | --- | --- | --- |",
            ]
        )
        for p in comp["ui_pages"]:
            lines.append(
                f"| `{p['id']}` | `{p['path']}` -> `{p['final_path']}` | HTTP={p['http_errors']}, JS={p['page_errors']} | `{p['screenshot']}` |"
            )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run shared Qingyu sample walkthrough via HTTP + Playwright.")
    parser.add_argument("--url", required=True, help="Target BizHub base URL, e.g. http://127.0.0.1:8080")
    parser.add_argument("--username", required=True, help="Administrator login username or email")
    parser.add_argument("--password-file", type=Path, help="0600 file containing administrator password")
    parser.add_argument("--password", help="Administrator password (prefer --password-file)")
    parser.add_argument("--pack", type=Path, default=REPO_ROOT / "examples/qingyu-trading", help="Qingyu sample pack path")
    parser.add_argument("--output-dir", type=Path, required=True, help="Directory for reconciliation.json, summary.md, screenshots/")
    parser.add_argument("--browser-path", help="Optional explicit Chromium/Chrome executable path")
    parser.add_argument("--skip-browser", action="store_true", help="Skip Playwright screenshots (debug only)")
    args = parser.parse_args()

    started = time.monotonic()
    password = read_password(args)
    pack = args.pack.resolve()
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    company_spec = json.loads((pack / "masters/company.json").read_text(encoding="utf-8"))
    args.output_dir.mkdir(parents=True, exist_ok=True)

    api = WalkthroughApi(args.url, args.username, password)
    surface = verify_generic_surface(api)

    companies = api.list_docs("Company", fields=["name", "abbr", "default_currency"], limit=5)
    assert len(companies) == 1, f"expected single sample company, got {companies}"
    company = companies[0]["name"]
    abbr = companies[0]["abbr"]
    currency = companies[0]["default_currency"]
    assert company == company_spec["company_name"] and abbr == company_spec["abbr"], (companies[0], company_spec)

    today = datetime.now(SHANGHAI_TZ).date()
    opening_date, _, event_date = resolve_dates(today)
    month = today.strftime("%Y-%m")

    masters = setup_masters(api, pack, company, abbr, currency, opening_date)
    flow_meta = run_opening_and_period_flow(api, pack, company, masters, opening_date, event_date)
    direct_sub = verify_direct_submission(api, pack)
    recon = reconcile_ledger_and_figures(api, pack, company, masters, month)

    ui_pages: list[dict[str, Any]] = []
    if not args.skip_browser:
        internal_sample_edge = detect_internal_sample_edge(api)
        ui_pages = run_browser_walkthrough(
            args.url,
            args.username,
            password,
            args.output_dir,
            args.browser_path,
            internal_sample_edge=internal_sample_edge,
        )

    comparable = {
        "schema": "bizhub.qingyu-walkthrough.v1",
        "pack_id": manifest["pack_id"],
        "pack_version": manifest["pack_version"],
        "company": company,
        "abbr": abbr,
        "currency": currency,
        "surface": surface,
        "gl_summary": recon["gl_summary"],
        "controls": recon["controls"],
        "clearing_accounts": recon["clearing_accounts"],
        "stock_detail": recon["stock_detail"],
        "five_figures": recon["five_figures"],
        "over_return_blocked": flow_meta["over_return_blocked"],
        "direct_submission": direct_sub,
        "ui_pages": ui_pages,
        "zero_private_terms_passed": True,
    }
    report = {
        "status": "passed",
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "comparable": comparable,
    }
    serialized = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    assert_zero_private_terms(REPO_ROOT, "reconciliation.json", serialized)

    (args.output_dir / "reconciliation.json").write_text(serialized, encoding="utf-8")
    summary = render_summary(report)
    assert_zero_private_terms(REPO_ROOT, "summary.md", summary)
    (args.output_dir / "summary.md").write_text(summary, encoding="utf-8")
    print(f"Qingyu walkthrough passed in {report['elapsed_seconds']}s -> {args.output_dir}", flush=True)


if __name__ == "__main__":
    main()
