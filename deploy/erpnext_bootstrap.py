#!/usr/bin/env python3
"""Initialize a clean generic ERPNext + bizhub_erp site inside erp-backend.

Reads a JSON bootstrap specification from stdin (including passwords so secrets
never appear in process argv or shell history) and invokes Frappe site creation
in-process so passwords are never exposed via child-process argv.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import string
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


BENCH_DIR = Path("/home/frappe/frappe-bench")
BENCH_PY = str(BENCH_DIR / "env/bin/python")
SITES_DIR = BENCH_DIR / "sites"
READONLY_DB_USER = "bizhub_ai_ro"
DB_HOST = "db"
DB_PORT = 3306
SITE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")
DB_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")

CURRENCY_COUNTRIES = {
    "CNY": "China",
    "USD": "United States",
    "EUR": "Germany",
    "GBP": "United Kingdom",
    "JPY": "Japan",
    "SGD": "Singapore",
    "HKD": "Hong Kong",
}


def run_bench(args: list[str], *, cwd: Path = BENCH_DIR, timeout: int = 600) -> list[str]:
    """跑一条账本命令；返回里面要给客户看的“升级说明”，别的输出不留。"""
    proc = subprocess.run(args, cwd=str(cwd), text=True, capture_output=True, check=False, timeout=timeout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"command {' '.join(args[:4])} failed: {detail[-2000:]}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip().startswith("升级说明：")]


def clean_abbr(brand_mark: str, legal_name: str) -> str:
    """公司缩写会跟在每个科目、仓库名后面：简称里有字母就用字母，没有就用简称本身（ERPNext 收中文）。"""
    letters = re.sub(r"[^A-Za-z0-9]", "", brand_mark or "").upper()
    return letters[:6] if len(letters) >= 2 else (re.sub(r"[\W_]", "", brand_mark or "") or re.sub(r"[\W_]", "", legal_name)[:4])


# ERPNext 标准科目表的中文名。为什么建完再改名：开张向导按英文名认默认科目，直接建成中文会认不出；改名走官方入口，
# 默认科目和税费模板跟着变。自带的中文翻译有错有重（机器设备译成“植物”，应收、应付上下两级同名），会计要看的这些照会计科目的
# 通行叫法写在这里，其余用自带翻译。不编科目编号：用哪套会计准则由公司自己定。
ACCOUNT_NAMES_ZH = {
    "Application of Funds (Assets)": "资产", "Accounts Receivable": "应收款项", "Cash In Hand": "库存现金",
    "Loans and Advances (Assets)": "预付及借出款项", "Employee Advances": "员工借款", "Securities and Deposits": "押金及保证金",
    "Stock Assets": "存货", "Stock In Hand": "库存货品", "Tax Assets": "待抵扣税金", "Capital Equipment": "生产设备",
    "Furniture and Fixtures": "家具用具", "Plants and Machineries": "机器设备", "Buildings": "房屋建筑物", "CWIP Account": "在建工程",
    "Investments": "长期投资", "Temporary Accounts": "过渡科目", "Temporary Opening": "开账过渡",
    "Cost of Goods Sold": "销售成本", "Entertainment Expenses": "业务招待费", "Legal Expenses": "法律服务费",
    "Miscellaneous Expenses": "其他费用", "Office Maintenance Expenses": "办公维修费", "Postal Expenses": "快递邮寄费",
    "Print and Stationery": "办公用品及印刷费", "Round Off": "尾差", "Telephone Expenses": "通讯费", "Utility Expenses": "水电费",
    "Write Off": "坏账核销", "Bank Charges": "银行手续费", "Gain/Loss on Asset Disposal": "资产处置损益",
    "Impairment": "资产减值损失", "Tax Expense": "税费", "Sales": "销售收入", "Service": "服务收入",
    "Source of Funds (Liabilities)": "负债", "Accounts Payable": "应付款项", "Payroll Payable": "应付职工薪酬",
    "Customer Advances": "预收账款", "Stock Liabilities": "暂估应付", "Stock Received But Not Billed": "暂估应付货款（货到票未到）",
    "Asset Received But Not Billed": "暂估应付设备款（货到票未到）", "Duties and Taxes": "应交税费", "VAT": "增值税",
    "Short-term Provisions": "短期预计负债", "Long-term Provisions": "长期预计负债", "Loans (Liabilities)": "借款",
    "Unsecured Loans": "信用借款", "Bank Overdraft Account": "银行透支", "Employee Benefits Obligation": "长期应付职工薪酬",
    "Equity": "所有者权益", "Capital Stock": "实收资本", "Dividends Paid": "已分配利润", "Opening Balance Equity": "期初权益",
    "Retained Earnings": "未分配利润", "Revaluation Surplus": "重估增值",
}

# 开张向导建的五个仓也是英文名。中文名照网页上一直用的叫法；自带翻译把“在制品仓”译成“进行中”，看不出是仓。
# 账本界面上不许改仓名，所以开张时就改好；强制开关是账本自己给科目、成本中心改名时用的那个。
WAREHOUSE_NAMES_ZH = {
    "All Warehouses": "所有仓库", "Stores": "仓库", "Work In Progress": "在制品仓",
    "Finished Goods": "成品仓", "Goods In Transit": "在途仓",
}


def _redact_secrets(text: str, values: list[str]) -> str:
    redacted = text
    for secret in values:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def read_site_db_name(site: str, *, sites_dir: Path = SITES_DIR) -> str:
    if not SITE_NAME_RE.fullmatch(site) or ".." in site:
        raise ValueError("invalid ERPNext site name")
    site_config = sites_dir / site / "site_config.json"
    if not site_config.is_file():
        raise RuntimeError(f"site_config.json is missing for site {site}")
    cfg = json.loads(site_config.read_text(encoding="utf-8"))
    db_name = str(cfg.get("db_name") or "").strip()
    if not DB_NAME_RE.fullmatch(db_name):
        raise ValueError("invalid ERPNext site db_name in site_config.json")
    return db_name


READONLY_SQL_BLOCKED_MODULES = frozenset({"Core", "Desk", "Email", "Integrations", "Website", "Workflow", "Custom", "Printing", "Automation", "Social", "Payroll"})
READONLY_SQL_DENIED_TABLES = frozenset({
    "__Auth", "__global_search", "__UserSettings", "tabToDo", "tabSingles", "tabSeries", "tabSessions", "tabDefaultValue",
    "tabDocType", "tabDocPerm", "tabCustom DocPerm", "tabDocField", "tabCustom Field", "tabProperty Setter", "tabUser",
    "tabUser Permission", "tabHas Role", "tabRole", "tabRole Profile", "tabModule Profile", "tabDocShare", "tabNote",
    "tabFile", "tabComment", "tabVersion", "tabActivity Log", "tabAccess Log", "tabError Log", "tabScheduled Job Log",
    "tabEmail Account", "tabEmail Queue", "tabEmail Queue Recipient", "tabCommunication", "tabNotification Log",
    "tabConnected App", "tabToken Cache", "tabSocial Login Key", "tabIntegration Request", "tabServer Script",
    "tabPrepared Report", "tabAPI Request Log", "tabSalary Slip", "tabSalary Structure", "tabSalary Structure Assignment",
    "tabSalary Component", "tabPayroll Entry", "tabPayroll Employee Detail", "tabAdditional Salary", "tabEmployee",
    "tabEmployee External Work History", "tabEmployee Internal Work History", "tabEmployee Education",
    "tabEmployee Benefit Application", "tabEmployee Benefit Claim", "tabEmployee Tax Exemption Declaration",
})
READONLY_SQL_DENIED_PREFIXES = ("oauth", "webhook", "salary ", "payroll ", "user ", "email ", "token ")
READONLY_SQL_DENIED_TABLES_LOWER = frozenset(t.lower() for t in READONLY_SQL_DENIED_TABLES)


def discover_readonly_sql_tables(cur, db_name: str) -> tuple[str, ...]:
    """Discover physical business main + child (istable=1) + custom business tables while excluding sensitive tables."""
    if not DB_NAME_RE.fullmatch(db_name):
        raise ValueError("invalid identifier")
    cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' AND TABLE_NAME LIKE 'tab%%'", (db_name,))
    physical = {str(row[0]) for row in (cur.fetchall() or ()) if row and row[0]}
    cur.execute(f"SELECT name, IFNULL(module, '') FROM `{db_name}`.`tabDocType` WHERE IFNULL(issingle, 0) = 0 AND IFNULL(is_virtual, 0) = 0")
    allowed: list[str] = []
    for row in cur.fetchall() or ():
        dt_name, module = str(row[0] or "").strip(), str(row[1] or "").strip()
        dt_lower, tname = dt_name.lower(), f"tab{dt_name}"
        if (not dt_name or "`" in tname or any(ord(ch) < 32 or ord(ch) == 127 for ch in tname)
                or module in READONLY_SQL_BLOCKED_MODULES or dt_lower.startswith(READONLY_SQL_DENIED_PREFIXES)
                or bool(re.search(r"\b(?:token|secret|password|apikey|api_key)\b", dt_lower))
                or tname.lower() in READONLY_SQL_DENIED_TABLES_LOWER or tname not in physical):
            continue
        allowed.append(tname)
    unique_sorted = tuple(sorted(set(allowed)))
    if not unique_sorted:
        raise RuntimeError("no eligible business tables discovered for read-only SQL")
    return unique_sorted


def verify_readonly_grants(grants, db_name, allowed_tables, ro_user=READONLY_DB_USER):
    if not DB_NAME_RE.fullmatch(db_name) or not DB_NAME_RE.fullmatch(ro_user):
        raise ValueError("invalid identifier")
    account = rf"[`']{ro_user}[`']@[`']%[`']"
    expected = {f"GRANT SELECT ON `{db_name}`.`{table}`" for table in allowed_tables}
    for line in grants:
        prefix, sep, suffix = line.strip().rstrip(";").partition(" TO ")
        if prefix == "GRANT USAGE ON *.*" and re.fullmatch(account + r"(?: IDENTIFIED (?:BY PASSWORD|VIA) .+)?", suffix):
            if " WITH " not in suffix and "GRANT OPTION" not in suffix:
                continue
        if not sep or not re.fullmatch(account, suffix) or prefix not in expected:
            raise RuntimeError("unexpected read-only grants")
        expected.remove(prefix)
    if expected:
        raise RuntimeError("missing business table read-only privilege")


def ensure_readonly_db_user(
    site: str,
    db_root_password: str,
    ro_password: str,
    *,
    db_host: str = DB_HOST,
    db_port: int = DB_PORT,
    ro_user: str = READONLY_DB_USER,
    sites_dir: Path = SITES_DIR,
) -> dict[str, object]:
    """Idempotently provision business-table-scoped SELECT user bizhub_ai_ro@'%'.

    Grants SELECT dynamically on business main, child (istable=1), and custom business tables
    while strictly excluding auth, session, token, system, and payroll tables.
    """
    if not db_root_password:
        raise RuntimeError("missing MariaDB root password")
    if not ro_password or len(ro_password) < 16 or any(ord(ch) < 32 or ord(ch) == 127 for ch in ro_password):
        raise ValueError("invalid read-only database password")
    if not DB_NAME_RE.fullmatch(ro_user):
        raise ValueError("invalid read-only database username")
    db_name = read_site_db_name(site, sites_dir=sites_dir)

    import pymysql

    secrets_to_hide = [db_root_password, ro_password]
    try:
        root_conn = pymysql.connect(
            host=db_host, port=int(db_port), user="root", password=db_root_password,
            charset="utf8mb4", connect_timeout=10, read_timeout=30, write_timeout=30, autocommit=True,
        )
        try:
            with root_conn.cursor() as cur:
                allowed_tables = discover_readonly_sql_tables(cur, db_name)
                cur.execute("CREATE USER IF NOT EXISTS %s@%s IDENTIFIED BY %s", (ro_user, "%", ro_password))
                cur.execute("ALTER USER %s@%s IDENTIFIED BY %s", (ro_user, "%", ro_password))
                cur.execute("REVOKE ALL PRIVILEGES, GRANT OPTION FROM %s@%s", (ro_user, "%"))
                for table in allowed_tables:
                    cur.execute(f"GRANT SELECT ON `{db_name}`.`{table}` TO %s@%s", (ro_user, "%"))
                cur.execute("FLUSH PRIVILEGES")
                cur.execute("SHOW GRANTS FOR %s@%s", (ro_user, "%"))
                grants = [str(row[0]) for row in cur.fetchall() if row]
        finally:
            root_conn.close()
        verify_readonly_grants(grants, db_name, allowed_tables, ro_user)
        verify_readonly_connection(db_name, ro_password, allowed_tables, db_host, db_port, ro_user)
    except Exception as exc:
        raise RuntimeError(
            f"failed to ensure read-only MariaDB user: {_redact_secrets(str(exc), secrets_to_hide)}"
        ) from None

    return {
        "status": "ok",
        "site": site,
        "readonly_db_user": ro_user,
        "readonly_db_name": db_name,
        "readonly_db_host": db_host,
        "readonly_db_port": int(db_port),
        "readonly_table_count": len(allowed_tables),
    }


def verify_readonly_connection(db_name: str, ro_password: str, allowed_tables: tuple[str, ...],
                               db_host: str = DB_HOST, db_port: int = DB_PORT, ro_user: str = READONLY_DB_USER) -> None:
    import pymysql

    ro_conn = pymysql.connect(host=db_host, port=int(db_port), user=ro_user, password=ro_password, database=db_name,
                              charset="utf8mb4", connect_timeout=10, read_timeout=15, write_timeout=15, client_flag=0, autocommit=True)
    try:
        with ro_conn.cursor() as cur:
            cur.execute("SHOW GRANTS FOR CURRENT_USER()")
            verify_readonly_grants([str(item[0]) for item in cur.fetchall() if item], db_name, allowed_tables, ro_user)
            for table in ("tabUser", "__Auth", "tabSingles", "tabSessions"):
                try:
                    cur.execute(f"SELECT 1 FROM `{table}` LIMIT 0")
                except pymysql.MySQLError as exc:
                    if exc.args[0] == 1142:
                        continue
                    raise
                raise RuntimeError("sensitive table is accessible")
    finally:
        ro_conn.close()


# Minimal standard ERPNext v16 DocTypes needed by generic read-only screens & drill-downs.
VIEWER_READABLE = (
    "Company", "Sales Order", "Delivery Note", "Sales Invoice", "Purchase Order", "Purchase Receipt",
    "Purchase Invoice", "Stock Entry", "Payment Entry", "Journal Entry", "Customer", "Supplier",
    "Item", "Item Group", "Warehouse", "UOM", "Batch", "Bin", "Account", "Bank Account",
    "Mode of Payment", "GL Entry", "Payment Ledger Entry", "Stock Ledger Entry",
    "Stock Reconciliation", "Serial and Batch Bundle", "Bank Transaction",
)
READER_SERVICE_DOCTYPES = (
    *VIEWER_READABLE, "Communication", "File", "Report", "Quotation", "Material Request",
    "BOM", "Work Order", "Cost Center", "Project", "Price List", "Item Price", "Address", "Contact",
)
# What the reader keeps for itself: what it has read, what it decided, what waits for a person, and its notes and switches.
READER_RECORD_DOCTYPES = ("BizHub Read Batch", "BizHub Read Decision", "ToDo", "Comment", "Note")
# Looked up while a payment or delivery is checked against the books: who "we" are, names already taught, invoices, defaults.
READER_LOOKUP_DOCTYPES = ("User", "Payer Entity", "BizHub Vocabulary", "VAT Invoice", "Selling Settings", "Stock Settings")
READONLY_VIEWER_ROLES = (
    ("BizHub 只读查看", 0),
    ("BizHub 只读查询", 1),
)
RESERVED_SERVICE_SLUGS = frozenset({
    "bizhub-readonly", "bizhub-task", "bizhub-ingress", "bizhub-direct", "bizhub-gateway",
})
FORBIDDEN_PROFILE_TOKENS = (
    "apikey", "apisecret", "secret", "password", "passwd", "token", "privatekey",
    "cookie", "encryptionkey", "livebooks", "aiwindow",
    "serverscriptenabled", "maintenancemode", "pausescheduler", "muteemails", "developermode",
)
PROFILE_SECRET_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\bsk-[A-Za-z0-9_-]{8,}\b|"
    r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b|\bAKIA[0-9A-Z]{16}\b|"
    r"(?i:\b(?:bearer|token)\s+[A-Za-z0-9:._~+/=-]{8,})|(?i:\bsid=[A-Za-z0-9._~+/=-]{8,})|"
    r"https?://[^/\s:@]+:[^/\s@]+@"
)
KNOWN_VIEW_PERMISSIONS = frozenset({
    "attention.read", "attention.write", "sales.read", "sales.write", "procurement.read", "procurement.write",
    "inventory.read", "inventory.write", "production.read", "production.write", "finance.read", "finance.write",
    "hr.read", "hr.write", "office.read", "office.write", "settings.read", "settings.write",
    "system.admin", "chat.use",
})

# Business blocks a profile can switch on. Without enabledBlocks every block stays on, exactly as before.
BLOCK_NAME_RE = re.compile(r"[a-z][a-z0-9_.]{0,63}")
HR_BLOCK = "hr"


def _page_catalog():
    # 目录随底座原样发布，外部助手、安装机和临时试装容器看同一份。
    here = Path(__file__).resolve()
    path = (here.with_name("customize-catalog.json") if here.parent == Path("/tmp") else
            here.parents[1] / "core/erpnext_apps/bizhub_erp/skills/customize/catalog.json")
    catalog = json.loads(path.read_text(encoding="utf-8")).get("pages") if path.is_file() else None
    if not catalog or not catalog.get("groups"):
        raise ValueError("这个版本的定制目录还没有站内页面，请先升级底座和安装器")
    return catalog


def _validate_page(view: dict, seen_ids: set, seen_routes: set) -> None:
    catalog = _page_catalog()
    vid, route, nav = view["view_id"], view["route_path"], view["nav"]
    where = ""

    def check(ok, reason):
        if not ok:
            raise ValueError(f"站内页 {vid!r} {where}：{reason}")

    def keys(item, expected):
        missing, extra = expected - item.keys(), item.keys() - expected
        if missing:
            hint = ("status 填状态栏名，stages 按顺序列出状态原值" if {"status", "stages"} & missing
                    else "params 固定填 []" if "params" in missing else "请按示例补齐")
            check(False, "缺少 " + "、".join(sorted(missing)) + "，" + hint)
        check(not extra, "请去掉多余的 " + "、".join(sorted(extra)))

    def field(v):
        return isinstance(v, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,139}", v) and v not in ("constructor", "prototype")

    def text(v):
        return isinstance(v, str) and v == v.strip() and re.fullmatch(r"[\w .·（）/，、％%+—-]{1,100}", v)

    def literal(v):
        return isinstance(v, (int, float)) or (isinstance(v, str) and (v in catalog["variables"] or text(v)))

    def condition(v):
        if not isinstance(v, list):
            return literal(v)
        if len(v) != 2 or v[0] not in catalog["operators"]:
            return False
        op, arg = v
        if op in ("in", "between"):
            return isinstance(arg, list) and arg and (op != "between" or len(arg) == 2) and all(map(literal, arg))
        return literal(arg)

    check(isinstance(vid, str) and re.fullmatch(r"[a-z][a-z0-9._-]{1,79}", vid) and vid not in seen_ids,
          "view_id 要唯一，2 到 80 位，小写字母开头，可带数字、点、下划线或短横线")
    check(isinstance(route, str) and re.fullmatch(r"/pages/[a-z][a-z0-9-]{0,63}", route) and route not in seen_routes,
          "route_path 不能重复，填 /pages/ 加小写字母开头的短名，最多 64 位，可带数字和短横线")
    check(text(view["title"]) and len(view["title"]) <= 80, "title 请填 1 到 80 个普通文字")
    check(isinstance(nav, dict), 'nav 请填 {"group":"业务","label":"发货与未收"}')
    keys(nav, {"group", "label"})
    check(nav["group"] in catalog["groups"], "nav.group 只能填 " + "、".join(catalog["groups"]))
    check(text(nav["label"]) and len(nav["label"]) <= 40, "nav.label 请填 1 到 40 个普通文字")
    perms = view["permissions"]
    if isinstance(perms, str):
        view["permissions"] = perms = [perms]
    check(isinstance(perms, list) and len(perms) == 1 and perms[0] in catalog["permissions"]
          and perms[0] in KNOWN_VIEW_PERMISSIONS, "permissions 只选一项：" + "、".join(catalog["permissions"]))
    layout, columns, sources = view["layout"], view["columns"], view["sources"]
    check(isinstance(layout, str) and layout in catalog["layouts"], "layout 请选择 " + "、".join(catalog["layouts"]))
    check(isinstance(columns, list) and 1 <= len(columns) <= 12, "columns 请填 1 到 12 个数值列")
    check(layout != "大屏" or len(columns) == 4, "大屏的 columns 需要四列")
    check(isinstance(sources, list) and 1 <= len(sources) <= 16, "sources 请填 1 到 16 个来源")
    ids = set()
    for i, src in enumerate(sources, 1):
        where = f"第 {i} 个来源"
        check(isinstance(src, dict) and src.get("kind") in ("list", "report"), "kind 请填 list 或 report")
        kind = src["kind"]
        required = set(catalog["source"]) | set(catalog[kind])
        if layout == "在制队列":
            required.update(("status", "stages"))
        keys(src, required)
        if layout == "在制队列":
            stages = src["stages"]
            check(field(src["status"]), "status 请填状态栏名")
            check(isinstance(stages, list) and stages and all(map(text, stages)) and len(stages) == len(set(stages)),
                  "stages 请按展示顺序列出不重复的状态原值，如 [\"Open\", \"Closed\"]")
        check(src["params"] == [], "params 固定填 []，筛选写进 filters")
        check(field(src["id"]) and src["id"] not in ids, "id 用不重复的英文字母开头代号，可带数字、下划线")
        ids.add(src["id"])
        for name in ("title", "doctype"):
            check(text(src[name]), f"{name} 请填非空名称，例如 发货 或 Delivery Note")
        for name in ("group", "date"):
            check(field(src[name]), f"{name} 请填栏名，英文字母开头，可带数字、下划线")
        check(isinstance(src["filters"], dict), "filters 请用大括号填写筛选")
        for k, v in src["filters"].items():
            check(field(k) and condition(v), f"filters.{k} 请填常量或 [运算符, 值]，可用 " + "、".join(catalog["operators"]))
        check(src["filters"].get("company", "$company" if kind == "report" else None) == "$company",
              'filters.company 请填 "$company"')
        if kind == "list":
            fields = src["fields"]
            check(isinstance(fields, list) and all(map(field, fields)) and len(set(fields)) == len(fields),
                  "fields 请列出不重复的原单栏名，不能写公式")
            for key in ("order_by", "limit"):
                check(src[key] == catalog[kind][key], f"{key} 请填 {catalog[kind][key]}，页面会读完全部分页")
        else:
            check(text(src["report_name"]), "report_name 请填已安装的明细报表名")
            check(field(src["document"]), "document 请填原单号栏名")
    for i, col in enumerate(columns, 1):
        where = f"第 {i} 列"
        check(isinstance(col, dict), "用大括号填写 source、field、label、unit")
        keys(col, set(catalog["column"]))
        check(field(col["source"]) and col["source"] in ids, "source 请选择 " + "、".join(sorted(ids)))
        check(field(col["field"]), "field 请填数值栏名")
        check(text(col["label"]), "label 请填列名")
        check(text(col["unit"]), "unit 请填单位，如 件、千克、CNY 或 元")
    for src in sources:
        where = f"来源 {src['id']}"
        used = {col["field"] for col in columns if col["source"] == src["id"]}
        check(used, "请至少给一列的 source 填这个来源的 id")
        if src["kind"] == "list":
            required = {"name", src["group"], src["date"], src.get("status", "name")} | used
            check(set(src["fields"]) == required, "fields 需要这些栏且只填这些：" + "、".join(sorted(required)))


def validate_profile_pack(data: object, *, allow_null_patch: bool = False) -> dict[str, object]:
    """Concise pure-data check rejecting credentials and runtime control flags."""
    if not isinstance(data, dict) or len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > 256 * 1024:
        raise ValueError("profile pack must be a JSON object <= 256 KiB")

    def check_node(node: object, depth: int) -> None:
        if depth > 12:
            raise ValueError("profile pack nesting too deep")
        if isinstance(node, dict):
            for key, val in node.items():
                if not isinstance(key, str) or not key.strip() or len(key) > 140 or any(ord(c) < 32 or ord(c) == 127 for c in key):
                    raise ValueError(f"invalid profile pack key: {key!r}")
                collapsed = re.sub(r"[^a-z0-9]+", "", key.lower())
                if collapsed in {"sid", "dbname", "dbuser", "dbhost", "dbport"} or any(tok in collapsed for tok in FORBIDDEN_PROFILE_TOKENS):
                    raise ValueError(f"forbidden secret or internal state key in profile pack: {key}")
                if PROFILE_SECRET_RE.search(key):
                    raise ValueError("secret material rejected in profile pack")
                if val is None:
                    if allow_null_patch:
                        continue
                    raise ValueError(f"{key} 不能填 null，请填上内容或删掉可选项")
                if depth == 0 and key != "customViews" and (
                    collapsed == "customviews" or isinstance(val, list) and any(
                        isinstance(row, dict) and ("route_path" in row or "layout" in row) for row in val
                    )
                ):
                    raise ValueError(f"请把 {key} 里的页面放进顶层 customViews 数组，不要覆盖原有页面")
                check_node(val, depth + 1)
        elif isinstance(node, list):
            if len(node) > 512 or any(item is None for item in node):
                raise ValueError("invalid profile pack list")
            for item in node:
                check_node(item, depth + 1)
        elif isinstance(node, str):
            if any(ord(c) < 32 and c not in "\n\r\t" for c in node) or PROFILE_SECRET_RE.search(node):
                raise ValueError("secret or control character rejected in profile pack")
        elif isinstance(node, float):
            if not math.isfinite(node):
                raise ValueError("non-finite float in profile pack")
        elif not isinstance(node, (bool, int)):
            raise ValueError("unsupported profile pack value")

    check_node(data, 0)
    if "layout" in data or "route_path" in data:
        raise ValueError('profile_pack.json 要把整页放在 {"customViews": [ ... ]} 里面')
    custom_fields = data.get("customFormFields")
    if custom_fields is not None:
        if not isinstance(custom_fields, dict):
            raise ValueError("customFormFields must map DocType to field names")
        for dt, fields in custom_fields.items():
            if fields is None and allow_null_patch:
                continue
            if not isinstance(fields, list) or not all(isinstance(f, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,139}", f) for f in fields):
                raise ValueError(f"invalid customFormFields entry for {dt}")
    blocks = data.get("enabledBlocks")
    if blocks is not None and (not isinstance(blocks, list) or not 1 <= len(blocks) <= 64 or len(set(blocks)) != len(blocks)
                               or not all(isinstance(b, str) and BLOCK_NAME_RE.fullmatch(b) for b in blocks)):
        raise ValueError("enabledBlocks must list 1-64 unique block names (lowercase letters, digits, '_' or '.'); "
                         "omit it to keep every block on")
    scan_direct = data.get("scanDirectSubmit")
    if scan_direct is not None and not isinstance(scan_direct, bool):
        raise ValueError("scanDirectSubmit must be true or false")
    glossary = data.get("customGlossary")
    if glossary is not None and (not isinstance(glossary, str) or len(glossary) > 10000):
        raise ValueError("customGlossary must be a string <= 10000 characters")
    views = data.get("customViews")
    if views is not None:
        if not isinstance(views, list) or len(views) > 64:
            raise ValueError("customViews 请用方括号列出页面，最多 64 页")
        seen_ids, seen_routes = set(), set()
        req_keys = {"view_id", "title", "route_path", "nav", "permissions", "sources"}
        allowed_keys = req_keys | {"description", "aliases", "hints"}
        for index, entry in enumerate(views, 1):
            page = isinstance(entry, dict) and ("layout" in entry or "columns" in entry or str(entry.get("route_path")).startswith("/pages/"))
            keys = req_keys | {"layout", "columns"} if page else req_keys
            if not isinstance(entry, dict) or not (keys <= set(entry) <= (keys if page else allowed_keys)):
                raise ValueError(f"customViews 第 {index} 页请用大括号填写，核对缺少或多填的项：" +
                                 "、".join(sorted(set(entry) ^ keys if isinstance(entry, dict) else keys)))
            vid, route, title = entry["view_id"], entry["route_path"], entry["title"]
            if page:
                _validate_page(entry, seen_ids, seen_routes)
                seen_ids.add(vid)
                seen_routes.add(route)
                continue
            nav, perms, sources = entry["nav"], entry["permissions"], entry["sources"]
            if (not isinstance(vid, str) or not re.fullmatch(r"^[a-z][a-z0-9._-]{1,79}$", vid) or vid in seen_ids
                    or not isinstance(title, str) or not (1 <= len(title.strip()) <= 80)
                    or not isinstance(route, str) or ".." in route or "//" in route or route in seen_routes
                    or not re.fullmatch(r"^/ext/[A-Za-z0-9][A-Za-z0-9_-]*(?:/[A-Za-z0-9][A-Za-z0-9_-]*){0,3}$", route)
                    or not isinstance(nav, dict) or nav.get("group") not in ("日常", "业务", "系统")
                    or not isinstance(nav.get("label"), str) or not (1 <= len(nav["label"].strip()) <= 40)
                    or not isinstance(perms, list) or not perms or not all(isinstance(p, str) for p in perms) or not set(perms) <= KNOWN_VIEW_PERMISSIONS
                    or not isinstance(sources, list) or not (1 <= len(sources) <= 16)):
                raise ValueError(f"invalid customViews definition: {vid!r}")
            for src in sources:
                if (not isinstance(src, dict) or src.get("kind") not in ("report", "list")
                        or not isinstance(src.get("id"), str) or not isinstance(src.get("title"), str)
                        or not isinstance(src.get("filters"), dict) or not isinstance(src.get("params"), list)
                        or (src["kind"] == "report" and not str(src.get("report_name") or "").strip())
                        or (src["kind"] == "list" and not str(src.get("doctype") or "").strip())):
                    raise ValueError(f"invalid customViews source in {vid!r}")
            seen_ids.add(vid)
            seen_routes.add(route)
    return data


def _merge_profile_dict(base: dict[str, object], patch: dict[str, object]) -> dict[str, object]:
    merged = dict(base)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_profile_dict(merged[key], value)  # type: ignore[arg-type]
        else:
            merged[key] = value
    return merged


def hr_block_enabled(pack: object) -> bool:
    """Only an explicit hr entry installs the HR app; a missing enabledBlocks never does."""
    blocks = pack.get("enabledBlocks") if isinstance(pack, dict) else None
    return isinstance(blocks, list) and HR_BLOCK in blocks


def require_hr_app_code() -> None:
    apps_txt = SITES_DIR / "apps.txt"
    if not apps_txt.is_file() or "hrms" not in apps_txt.read_text(encoding="utf-8").splitlines():
        raise RuntimeError("the hr block needs the hrms app, which this image does not ship")


def site_apps(site: str) -> list[str]:
    import frappe

    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        return list(frappe.get_installed_apps())
    finally:
        frappe.destroy()


def install_hr_app(site: str, pack: object, installed: object = ()) -> bool:
    """Install the bundled HR app once the profile enables the hr block. Never uninstalls it."""
    if not hr_block_enabled(pack) or "hrms" in installed:  # type: ignore[operator]
        return False
    require_hr_app_code()
    run_bench(["bench", "--site", site, "install-app", "hrms"])
    return True


def merge_profile_pack(existing: object, patch: dict[str, object]) -> dict[str, object]:
    validate_profile_pack(patch, allow_null_patch=True)
    base = dict(validate_profile_pack(existing)) if isinstance(existing, dict) else {}
    return validate_profile_pack(_merge_profile_dict(base, patch))


def _query_schema(frappe) -> tuple[list[tuple[object, ...]], str]:
    columns = frappe.db.sql(
        "SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
        "ORDER BY TABLE_NAME,ORDINAL_POSITION"
    )
    if not columns:
        raise RuntimeError("cannot verify schema")
    return columns, hashlib.sha256(json.dumps(columns, default=str).encode()).hexdigest()


# 只有读单账号记账：认得清的单由系统自己直接记（每种单都能在“定制 → 连接器”拨回先给人点一下）。
# 这是够用的最小一组，不给系统管理员：进写账口，加上收付款和发票、发货、收货、出入库各自那一类单。
BOOKING_ROLES = ("BizHub Ledger Writer", "Accounts User", "Sales User", "Purchase User", "Stock User")
# 值班台也记账：系统记错了一张，它对着原图自己改好、作废重做（所有者 12-06、12-07 定，默认开）。用自己的账号改，
# 时间线上看得出是值班台改的，不和读单记的混在一起。改前备份、对不上整笔撤回、留痕都在账本那一层，绕不过去。
BOOKKEEPER_KEYS = frozenset({"intake_reader_api_token", "task_api_token"})


# 网页“派给谁”、单据留言和时间线写的是账号全名：老板看到的是“值班台”“自动读单”，不是账号代号。
ACCOUNT_NAMES_SHOWN = {"task_api_token": "值班台", "intake_reader_api_token": "自动读单"}
# 为什么：账本自带的抬头、版式把这几个词写死成英文，不走翻译，序号栏的 No 又译成“否”，报价单打给客户是英文标题。升级会刷回去，所以每次都补；改动时间不动，官方以后更新版式照样能进来。
PRINT_WORDS = (("Letter Head", "content", "{{ doc.doctype }}", "{{ _(doc.doctype) }}"), ("Print Format", "format_data", " Billed To\\n", " 客户\\n"),
               ("Print Format", "format_data", " Party Name\\n", " 客户\\n"), ("Print Format", "format_data", " Supplier\\n", " 供应商\\n"),
               ("Print Format", "format_data", '"label":"No"', '"label":"Sr"'),
               # 大写金额账本只会写英文，栏位设了“打印时隐藏”，这些版式还是照排：用版式自带的显示条件把那一条收起来。
               ("Print Format", "format_data", '{"label":"","columns":[{"label":"","fields":[{"label":"In Words',
                '{"label":"","visible_if":"0","columns":[{"label":"","fields":[{"label":"In Words'))


def stock_places(company):
    """到货、发货不用先去账本后台配仓库：没有拒收仓就建一个“不良品仓”，期初货放在哪个仓就默认走哪个仓。装好和升级都走这里，已经有的不动。

    为什么：新公司第一张有拒收的送货单会停住，要自己先建仓；到货进一个仓、期初货在另一个仓，发货时两边都说不够。"""
    import frappe
    from bizhub_erp.stock_attention import keep_opening_warehouse

    if not frappe.db.exists("Warehouse", {"company": company, "is_rejected_warehouse": 1, "is_group": 0, "disabled": 0}):
        own = frappe.db.get_value("Warehouse", {"company": company, "warehouse_name": "不良品仓", "is_group": 0, "disabled": 0})
        if own:
            frappe.db.set_value("Warehouse", own, "is_rejected_warehouse", 1)
        else:
            root = frappe.db.get_value("Warehouse", {"company": company, "is_group": 1, "parent_warehouse": ["is", "not set"]})
            frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "不良品仓", "company": company,
                            "parent_warehouse": root, "is_rejected_warehouse": 1}).insert()
    for name in frappe.get_all("Stock Reconciliation", filters={"company": company, "purpose": "Opening Stock", "docstatus": 1},
                               pluck="name", order_by="posting_date asc, creation asc"):
        keep_opening_warehouse(frappe.get_doc("Stock Reconciliation", name))


def service_accounts(spec, *, provision):
    import frappe
    from frappe.core.doctype.user.user import generate_keys
    from frappe.permissions import add_permission, update_permission_property
    from frappe.utils.password import get_decrypted_password, set_encrypted_password

    site = spec["site"]
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        if frappe.conf.get("server_script_enabled") or frappe.db.exists("Server Script", {"disabled": 0}):
            raise RuntimeError("review existing server scripts before upgrading")
        if provision:
            from frappe.desk.page.setup_wizard.setup_wizard import fill_required_system_settings

            # 系统设置有几栏必填，开账那一步不写；空着时管理员在网页上存系统设置会被拒。官方自带的补空，填过的不动。
            # 语言补英文：后端靠账本的英文原句分辨“现在就不够”和“倒填会变负”，人看到的中文跟各自账号的语言走。
            fill_required_system_settings()
        if spec.get("legacy_gateway"):
            from frappe.utils.password import remove_encrypted_password

            key = frappe.db.get_value("User", "Administrator", "api_key")
            if key:
                installed = get_decrypted_password("User", "Administrator", fieldname="api_secret")
                if not secrets.compare_digest(spec["legacy_gateway"], f"{key}:{installed}"):
                    raise RuntimeError("legacy maintenance key no longer matches")
                frappe.db.set_value("User", "Administrator", "api_key", None)
                remove_encrypted_password("User", "Administrator", fieldname="api_secret")
                frappe.clear_cache(user="Administrator")
            frappe.db.set_single_value("System Settings", "enable_mcp", 1)
        if not frappe.db.get_single_value("System Settings", "enable_mcp"):
            raise RuntimeError("native MCP disabled")
        result = {"status": "ok"}
        identities = (
            ("bizhub-readonly", "BizHub 只读查询", READER_SERVICE_DOCTYPES, "reader_api_token"),
            ("bizhub-reader", "BizHub 读单服务", (*READER_SERVICE_DOCTYPES, *READER_RECORD_DOCTYPES, *READER_LOOKUP_DOCTYPES), "intake_reader_api_token"),
            ("bizhub-task", "BizHub 任务服务", (*READER_SERVICE_DOCTYPES, *READER_RECORD_DOCTYPES, *READER_LOOKUP_DOCTYPES), "task_api_token"),
            ("bizhub-ingress", "BizHub 收件服务", ("Company", "Communication", "File"), "ingress_api_token"),
            ("bizhub-direct", "BizHub 直投收件", ("Company", "Communication", "File"), "direct_api_token"),
            ("bizhub-gateway", "BizHub 身份核验", ("User",), "api_token"),
        )
        for slug, role, raw_tables, key in identities:
            tables = tuple(t for t in raw_tables if frappe.db.exists("DocType", t))
            email = f"{slug}@{site}"
            # 读单账号是后来才有的：升级没成、退回旧版以后账本里没有它，也没人拿它的钥匙来核，跳过才开得了站。
            if ((spec.get("action") == "rekey" and key in {"ingress_api_token", "direct_api_token", "intake_reader_api_token"}
                    or key == "intake_reader_api_token" and not provision and key not in spec)
                    and not frappe.db.exists("User", email)):
                if key != "intake_reader_api_token":
                    result["legacy_identities" if key == "ingress_api_token" else "legacy_direct"] = True
                continue
            if provision and spec.get("action") != "rekey":
                if not frappe.db.exists("Role", role):
                    frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
                for table in tables:
                    if not frappe.db.exists("Custom DocPerm", {"parent": table, "role": role}):
                        add_permission(table, role)
                        if key in {"ingress_api_token", "direct_api_token"} and table == "Communication":
                            update_permission_property(table, role, 0, "write", 1)
                            update_permission_property(table, role, 0, "create", 1)
                        if key in {"ingress_api_token", "direct_api_token"} and table == "File":
                            update_permission_property(table, role, 0, "create", 1)
                        if key == "intake_reader_api_token" and table in READER_RECORD_DOCTYPES:
                            update_permission_property(table, role, 0, "write", 1)
                            update_permission_property(table, role, 0, "create", 1)
                    if key in {"reader_api_token", *BOOKKEEPER_KEYS}:
                        if not frappe.db.get_value("Custom DocPerm", {"parent": table, "role": role, "permlevel": 0, "if_owner": 0}, "report"):
                            update_permission_property(table, role, 0, "report", 1)
                    # 老公司的值班账号早就有待办和评论这两行，只能看：补成能写，它自己的账才记得下来。
                    # 供应商也是：老板答了“是新供应商”由它建档。客户、货品账本自带的角色就能建，独缺这一样。
                    if key == "task_api_token" and (table in READER_RECORD_DOCTYPES or table == "Supplier"):
                        for grant in ("create", "write"):
                            if not frappe.db.get_value("Custom DocPerm", {"parent": table, "role": role}, grant):
                                update_permission_property(table, role, 0, grant, 1)
                if not frappe.db.exists("User", email):
                    frappe.get_doc({"doctype": "User", "email": email, "first_name": slug,
                                    "username": slug, "user_type": "System User", "enabled": 1,
                                    "send_welcome_email": 0, "roles": [{"role": role}]}).insert()
                shown = ACCOUNT_NAMES_SHOWN.get(key)
                if shown and frappe.db.get_value("User", email, "full_name") != shown:
                    frappe.db.set_value("User", email, {"first_name": shown, "full_name": shown})
                if key in {"reader_api_token", *BOOKKEEPER_KEYS, "ingress_api_token", "direct_api_token"}:
                    company = spec["legal_name"]
                    if not frappe.db.exists("User Permission", {"user": email, "allow": "Company", "for_value": company}):
                        frappe.get_doc({"doctype": "User Permission", "user": email, "allow": "Company",
                                        "for_value": company, "apply_to_all_doctypes": 1}).insert()
                if key in BOOKKEEPER_KEYS:
                    # 直接加角色行，不整单保存账号：整单保存清掉过接口钥匙。角色被改名、删掉的老公司补不全也不挡升级，
                    # 记不进去的单会停下来给人点，并写明缺权限。
                    held = frappe.get_all("Has Role", filters={"parent": email, "parenttype": "User"}, pluck="role")
                    for extra in BOOKING_ROLES:
                        if extra not in held and frappe.db.exists("Role", extra):
                            frappe.get_doc({"doctype": "Has Role", "parent": email, "parenttype": "User",
                                            "parentfield": "roles", "role": extra}).insert(ignore_permissions=True)
                frappe.clear_cache(user=email)
            doc = frappe.get_doc("User", email)
            # 往来记录自带的权限里系统管理员只能看不能改：读单员的建议确认以后挂不上单，账本页上自带的“关闭”“改挂”也点不动。
            if key == "ingress_api_token" and not frappe.db.get_value("Custom DocPerm", {
                    "parent": "Communication", "role": "System Manager", "permlevel": 0, "if_owner": 0}, "write"):
                update_permission_property("Communication", "System Manager", 0, "write", 1)
            # 系统自己记成的单要挂回那条消息。“挂了哪些单”这一栏是第 2 级权限，没给的话账本不报错、悄悄丢掉。
            if key == "ingress_api_token" and not frappe.db.exists("Custom DocPerm", {
                    "parent": "Communication", "role": role, "permlevel": 2}):
                add_permission("Communication", role, 2)
                update_permission_property("Communication", role, 2, "write", 1)
            # 收件身份默认就能读邮件往来：老板在“邮箱账户”页打开收信，系统马上开始收，不用回服务器补授权。
            # 这个角色 Frappe 的往来记录权限里写死认它，新站里却没有这条记录，没有就建。
            if key == "ingress_api_token":
                if not frappe.db.exists("Role", "Super Email User"):
                    frappe.get_doc({"doctype": "Role", "role_name": "Super Email User", "desk_access": 0}).insert(ignore_permissions=True)
                if "Super Email User" not in {row.role for row in doc.roles}:
                    doc.append("roles", {"role": "Super Email User"})
                    doc.save(ignore_permissions=True)
                    frappe.db.commit()
                    frappe.clear_cache(user=email)
                    doc.reload()
            if key == "ingress_api_token":
                if not doc.enabled or {row.role for row in doc.roles} not in ({role}, {role, "Super Email User"}):
                    raise RuntimeError("service role mismatch, review grants")
            elif not doc.enabled or {row.role for row in doc.roles} - set(
                    BOOKING_ROLES if key in BOOKKEEPER_KEYS else ()) != {role}:
                raise RuntimeError("service role mismatch, review grants")
            if key in {"reader_api_token", *BOOKKEEPER_KEYS, "ingress_api_token", "direct_api_token"}:
                permitted = frappe.get_all("User Permission", filters={"user": email, "allow": "Company"},
                                           fields=["for_value", "apply_to_all_doctypes"])
                if len(permitted) != 1 or not permitted[0].apply_to_all_doctypes:
                    raise RuntimeError("missing exclusive company restriction")
                if spec.get("legal_name", permitted[0].for_value) != permitted[0].for_value:
                    raise RuntimeError("wrong service company")
            for table in tables:
                if not frappe.has_permission(table, "read", user=email):
                    raise RuntimeError("missing service access")
            for table in () if key in BOOKKEEPER_KEYS else VIEWER_READABLE:
                if any(frappe.has_permission(table, action, user=email)
                       for action in ("create", "write", "delete", "submit", "cancel", "amend")):
                    raise RuntimeError("service account has business write authority")
            if provision and spec.get("action") == "rekey":
                if not doc.api_key:
                    raise RuntimeError("missing source service key")
                set_encrypted_password("User", email, secrets.token_hex(24), fieldname="api_secret")
            elif provision and not doc.api_key:
                generate_keys(email)
                doc.reload()
            secret = get_decrypted_password("User", email, fieldname="api_secret")
            if not secret or not doc.api_key:
                raise RuntimeError("service credentials unavailable")
            token = f"{doc.api_key}:{secret}"
            if provision:
                result[key] = token
            elif key in spec and not secrets.compare_digest(token, spec[key]):
                raise RuntimeError("wrong service credentials")
        if provision and spec.get("action") != "rekey":
            stock_places(spec["legal_name"])
            frappe.get_attr("bizhub_erp.money_common.ensure_wallet_modes")(spec["legal_name"])  # 微信、支付宝各有付款方式和账户，升级也补
            for doctype, field, old, new in PRINT_WORDS:
                for name, text in frappe.get_all(doctype, filters={field: ["is", "set"]}, fields=["name", field], as_list=True):
                    if old in text:
                        frappe.db.set_value(doctype, name, field, text.replace(old, new), update_modified=False)
            write_actions = ("create", "write", "delete", "submit", "cancel", "amend")
            for role, desk_access in READONLY_VIEWER_ROLES:
                if not frappe.db.exists("Role", role):
                    frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": desk_access}).insert()
                if role == "BizHub 只读查看" and frappe.db.get_value("Role", role, "desk_access"):
                    frappe.db.set_value("Role", role, "desk_access", 0)
                    frappe.clear_document_cache("Role", role)
                for table in VIEWER_READABLE:
                    if not frappe.db.exists("Custom DocPerm", {"parent": table, "role": role, "permlevel": 0, "if_owner": 0}):
                        add_permission(table, role)
                    rows = frappe.get_all(
                        "Custom DocPerm",
                        filters={"parent": table, "role": role, "permlevel": 0, "if_owner": 0},
                        fields=["read", *write_actions],
                    )
                    if not rows or not all(row.get("read") for row in rows):
                        raise RuntimeError("missing read-only viewer access")
                    if any(row.get(action) for row in rows for action in write_actions):
                        raise RuntimeError("read-only viewer role has write authority")
            readonly_email = f"bizhub-readonly@{site}"
            frappe.clear_cache(user=readonly_email)
            for table in VIEWER_READABLE:
                if any(frappe.has_permission(table, action, user=readonly_email) for action in write_actions):
                    raise RuntimeError("service account has business write authority")
        if provision:
            frappe.db.commit()
        return result
    finally:
        frappe.destroy()


def evidence(spec):
    """Never use counts or a timestamp as proof of an unchanged ledger."""
    import frappe
    from frappe.utils.password import get_decrypted_password

    site = spec["site"]
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        if not frappe.db.exists("Company", spec["legal_name"]):
            raise RuntimeError("wrong company")
        if frappe.db.get_value("Company", spec["legal_name"], "default_currency") != spec["currency"]:
            raise RuntimeError("currency mismatch")
        if frappe.db.exists("Server Script", {"disabled": 0}):
            raise RuntimeError("active scripts require maintenance review")
        submittable = frappe.get_all("DocType", filters={"is_submittable": 1}, pluck="name")
        if not submittable:
            raise RuntimeError("missing submittable types")
        tables = set(submittable) | {"Communication", "ToDo", "Comment", "File", "GL Entry",
                                    "Stock Ledger Entry", "Company", "User Permission", "Has Role",
                                    "DocShare", "Custom DocPerm", "Account", "Warehouse"}
        rows = {}
        for table in sorted(tables):
            if any(ord(c) < 32 for c in table) or chr(96) in table:
                raise RuntimeError("invalid table")
            digest = hashlib.sha256()
            quote = chr(96)
            count = 0
            submitted = 0
            for row in frappe.db.sql(f"SELECT * FROM {quote}tab{table}{quote} ORDER BY name",
                                     as_dict=True, as_iterator=True):
                digest.update(json.dumps(row, default=str, sort_keys=True).encode() + b"\n")
                count += 1
                submitted += int(row.get("docstatus") == 1)
            rows[table] = [count, submitted, digest.hexdigest()]
        files = {}
        for tree in ("public/files", "private/files"):
            root = SITES_DIR / site / tree
            for path in sorted(root.rglob("*")):
                if path.is_symlink():
                    raise RuntimeError("linked attachment")
                if path.is_file():
                    with path.open("rb") as f:
                        files[str(path.relative_to(SITES_DIR / site))] = hashlib.file_digest(f, "sha256").hexdigest()
        if spec.get("decrypt"):
            for slug in ("bizhub-task", "bizhub-readonly", "bizhub-gateway", "bizhub-reader", "bizhub-ingress", "bizhub-direct"):
                if slug in {"bizhub-reader", "bizhub-ingress", "bizhub-direct"} and not frappe.db.exists("User", f"{slug}@{site}"):
                    continue
                if not get_decrypted_password("User", f"{slug}@{site}", fieldname="api_secret"):
                    raise RuntimeError("unreadable service credential")
        _, schema_sha = _query_schema(frappe)
        coverage = {}
        if spec.get("whole_database"):
            tables_raw = frappe.db.sql("SELECT TABLE_NAME FROM information_schema.TABLES "
                                       "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME")
            for (table,) in tables_raw:
                escaped = table.replace(chr(96), chr(96) * 2)
                value = frappe.db.sql(f"CHECKSUM TABLE {chr(96)}{escaped}{chr(96)} EXTENDED")
                if len(value) != 1 or value[0][1] is None:
                    raise RuntimeError("incomplete database checksum")
                coverage[table] = int(value[0][1])
            if not {"tabCustomer", "tabItem", "tabCommunication", "tabFile", "tabSingles", "__Auth"} <= coverage.keys():
                raise RuntimeError("missing database tables")
            singles = frappe.db.sql("SELECT doctype,field,value FROM tabSingles "
                                    "WHERE NOT (doctype='System Settings' AND field IN ('modified','modified_by')) "
                                    "ORDER BY doctype,field,value")
            coverage["settings_digest"] = hashlib.sha256(json.dumps(singles, default=str).encode()).hexdigest()
        return {"coverage": coverage, "site": site, "currency": spec["currency"], "rows": rows, "files": files,
                "schema": schema_sha, "apps": sorted(frappe.get_installed_apps()), "framework": frappe.__version__}
    finally:
        frappe.destroy()


def schema_digest(spec: dict[str, object]) -> dict[str, str]:
    import frappe

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        _, digest = _query_schema(frappe)
        return {"site": site, "schema": digest}
    finally:
        frappe.destroy()


def recover(spec):
    import frappe
    from frappe.commands.site import restore
    from frappe.installer import update_site_config

    site = spec["site"]
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    config = SITES_DIR / site / "site_config.json"
    saved = json.loads(Path(spec["config"]).read_text())
    if not saved.get("encryption_key"):
        raise RuntimeError("missing site encryption key")
    profile_pack = None
    if spec.get("profile_pack"):
        pack_path = Path(spec["profile_pack"])
        if pack_path.is_symlink() or not pack_path.is_file():
            raise RuntimeError("invalid profile_pack recovery file")
        profile_pack = validate_profile_pack(json.loads(pack_path.read_text(encoding="utf-8")))
    args = [spec["db"], "--db-root-username", "root", "--db-root-password", spec["db_root_password"],
            "--with-public-files", spec["public"], "--with-private-files", spec["private"]]
    if spec["db"].endswith("-enc.sql.gz"):
        args.extend(["--encryption-key", saved["backup_encryption_key"]])
    restore.main(args=args, obj=frappe._dict(sites=[site], force=False, verbose=False, profile=False),
                 standalone_mode=False)
    credentials = json.loads(config.read_text())
    for stale_key in ("bizhub_ai_window", "bizhub_live_books", "bizhub_profile_pack", "installed_apps"):
        credentials.pop(stale_key, None)
        saved.pop(stale_key, None)
    credentials.update(saved)
    credentials.update(maintenance_mode=1, server_script_enabled=0)
    if spec["disaster"]:
        credentials.update(mute_emails=1, pause_scheduler=1)
    config.write_text(json.dumps(credentials))
    if profile_pack is not None:
        frappe.init(site=site)
        try:
            update_site_config("bizhub_profile_pack", profile_pack, site_config_path=str(config))
        finally:
            frappe.destroy()
    return {"status": "ok"}


def _resolve_target_erp_user(raw_user: object, site: str) -> str:
    user = str(raw_user or "Administrator").strip()
    if not user:
        user = "Administrator"
    elif user.lower() == "administrator":
        user = "Administrator"
    elif "@" not in user:
        user = f"{user}@{site}"
    slug = user.lower().split("@", 1)[0]
    if slug in {"guest", *RESERVED_SERVICE_SLUGS}:
        raise ValueError(f"cannot manage external AI API key on reserved identity: {user}")
    return user


def manage_ai_access(spec: dict[str, object]) -> dict[str, object]:
    """Issue, revoke, or inspect native ERPNext API keys on a standard administrator/developer/staff account."""
    import frappe
    from frappe.core.doctype.user.user import generate_keys
    from frappe.utils.password import get_decrypted_password, remove_encrypted_password

    site = str(spec["site"])
    action = spec["action"]
    target_user = _resolve_target_erp_user(spec.get("user"), site)
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        if action == "ai_access_issue":
            if not frappe.db.exists("User", target_user):
                raise RuntimeError(f"ERPNext user does not exist: {target_user}")
            doc = frappe.get_doc("User", target_user)
            if not doc.enabled:
                raise RuntimeError(f"ERPNext user is disabled: {target_user}")
            secret = generate_keys(target_user)["api_secret"]
            api_key = str(frappe.db.get_value("User", target_user, "api_key") or "").strip()
            if not api_key or not secret:
                raise RuntimeError("failed to generate native API key")
            frappe.clear_cache(user=target_user)
            frappe.db.commit()
            return {"status": "ok", "user": target_user, "ai_api_token": f"{api_key}:{secret}"}
        if action == "ai_access_revoke":
            if frappe.db.exists("User", target_user):
                frappe.db.set_value("User", target_user, "api_key", None, update_modified=False)
                remove_encrypted_password("User", target_user, fieldname="api_secret")
                frappe.clear_cache(user=target_user)
                frappe.db.commit()
            return {"status": "revoked", "user": target_user}
        if action == "ai_access_status":
            exists = bool(frappe.db.exists("User", target_user))
            api_key = str(frappe.db.get_value("User", target_user, "api_key") or "").strip() if exists else ""
            has_secret = bool(api_key and get_decrypted_password("User", target_user, fieldname="api_secret", raise_exception=False))
            return {"status": "ok", "user": target_user, "account_present": exists, "has_api_key": has_secret}
        raise ValueError(f"unsupported ai_access action: {action}")
    finally:
        frappe.destroy()


def update_profile_pack(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.installer import update_site_config

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    config_path = SITES_DIR / site / "site_config.json"
    frappe.init(site=site)
    try:
        before = json.loads(config_path.read_text(encoding="utf-8"))
        patch = spec.get("patch")
        if not isinstance(patch, dict):
            raise ValueError("profile patch must be a JSON object")
        merged = merge_profile_pack(before.get("bizhub_profile_pack"), patch)
        if hr_block_enabled(merged):
            require_hr_app_code()
        update_site_config("bizhub_profile_pack", merged, site_config_path=str(config_path))
        if json.loads(config_path.read_text(encoding="utf-8")).get("bizhub_profile_pack") != merged:
            raise RuntimeError("profile pack writeback verification failed")
        frappe.connect()
        frappe.clear_cache()
        installed = list(frappe.get_installed_apps())
    finally:
        frappe.destroy()
    hr_installed = install_hr_app(site, merged, installed)
    digest = hashlib.sha256(
        json.dumps(merged, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"status": "updated", "site": site, "keys": sorted(merged.keys()), "profile_sha256": digest,
            "hr_app_installed": hr_installed}


def raise_duty_alert(spec: dict[str, object]) -> dict[str, object]:
    """One open duty-desk ToDo per backup alert; never touches ledger documents."""
    import frappe

    site = str(spec["site"])
    message = str(spec.get("message") or "").strip()
    if not message or len(message) > 1000:
        raise ValueError("duty alert message required")
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        user = f"bizhub-task@{site}"
        description = "【备份提醒】" + message
        if frappe.db.exists("ToDo", {"allocated_to": user, "status": "Open", "description": description}):
            return {"status": "exists"}
        frappe.get_doc({"doctype": "ToDo", "allocated_to": user, "status": "Open", "priority": "High",
                        "description": description, "assigned_by": "Administrator"}).insert(ignore_permissions=True)
        frappe.db.commit()
        return {"status": "raised"}
    finally:
        frappe.destroy()


def create_site_in_process(site: str, db_root_password: str, admin_password: str) -> None:
    """Create the ERPNext site in-process via Click so passwords never appear in argv."""
    script = r"""
import json, os, sys
import frappe
from frappe.commands.site import new_site

payload = json.loads(sys.stdin.read())
os.chdir("/home/frappe/frappe-bench/sites")
ctx_obj = frappe._dict(sites=[], force=True, verbose=False, profile=False)
new_site.main(
    args=[
        payload["site"],
        "--db-host", "db",
        "--db-port", "3306",
        "--db-root-username", "root",
        "--db-root-password", payload["db_root_password"],
        "--admin-password", payload["admin_password"],
        "--no-mariadb-socket",
        "--force",
    ],
    obj=ctx_obj,
    standalone_mode=False,
)
"""
    proc = subprocess.run(
        [BENCH_PY, "-c", script],
        cwd=str(BENCH_DIR),
        input=json.dumps({"site": site, "db_root_password": db_root_password, "admin_password": admin_password}),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"in-process new-site failed: {detail[-3000:]}")


def bootstrap_site(spec: dict[str, str]) -> dict[str, object]:
    site = spec["site"]
    db_root_password = spec.get("db_root_password") or ""
    if not db_root_password:
        raise RuntimeError("missing MariaDB root password")
    admin_password = spec["admin_password"]
    admin_username = spec["admin_username"]
    legal_name = spec["legal_name"]
    brand_mark = spec["brand_mark"]
    timezone_name = spec["timezone"]
    currency = spec["currency"]

    site_config = SITES_DIR / site / "site_config.json"
    created_site = False
    if not site_config.is_file():
        create_site_in_process(site, db_root_password, admin_password)
        created_site = True
    # 上次装到一半断了，站点已经在、应用没装全：再装一次时缺哪个补哪个，装不上就报错，不能报“装好了”。
    installed = site_apps(site)
    missing = [app for app in ("erpnext", "bizhub_erp") if app not in installed]
    for app in missing:
        run_bench(["bench", "--site", site, "install-app", app])
    if install_hr_app(site, validate_profile_pack(spec.get("profile_pack") or {}), installed) or missing:
        run_bench(["bench", "--site", site, "migrate"])

    country = CURRENCY_COUNTRIES.get(currency.upper(), "United States")
    year = datetime.now(ZoneInfo(timezone_name)).year  # 按公司所在时区：元旦早上世界时还是去年，会少建今年的年度，当天记不进账
    abbr = clean_abbr(brand_mark, legal_name)

    inner_script = r"""
import json, os, sys
import frappe
from frappe.core.doctype.system_settings.system_settings import clear_system_settings_cache
from frappe.utils.password import update_password
from frappe.utils.scheduler import enable_scheduler, is_scheduler_inactive

payload = json.loads(sys.stdin.read())
site = payload["site"]
os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site)
frappe.connect()
try:
    frappe.set_user("Administrator")
    installed_apps = frappe.get_installed_apps()

    if not frappe.db.exists("Company", payload["legal_name"]):
        from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import get_charts_for_country
        from erpnext.setup.setup_wizard.setup_wizard import setup_complete
        from frappe.desk.page.setup_wizard.install_fixtures import update_genders
        update_genders()
        charts = get_charts_for_country(payload["country"]) or ["Standard"]
        chart_name = "Standard" if "Standard" in charts else charts[0]
        admin_email = f"{payload['admin_username']}@{site}" if "@" not in payload["admin_username"] else payload["admin_username"]
        setup_complete(frappe._dict({
            "language": "en",
            "country": payload["country"],
            "timezone": payload["timezone"],
            "currency": payload["currency"],
            "company_name": payload["legal_name"],
            "company_abbr": payload["abbr"],
            "chart_of_accounts": chart_name,
            # 开张向导自带的一栏：不给，新公司没有银行科目，第一笔转账收付款就记不进。
            "bank_account": "银行存款",
            "set_default": 1,
            "fy_start_date": f"{payload['year']}-01-01",
            "fy_end_date": f"{payload['year']}-12-31",
            "full_name": payload["admin_username"],
            "email": admin_email,
            "password": payload["admin_password"],
            "setup_demo": 0,
        }))
        # 收货时拒收的不开应付：程序开应付单只按合格数，账本自带的开关跟着关，不然收货单一直停在“部分开票”。
        # 只在新公司开张时设一次，老公司自己定过的不动。
        frappe.db.set_single_value("Buying Settings", "bill_for_rejected_quantity_in_purchase_invoice", 0)
        # 货先按估价收、票来了价格不同，默认的“同一单价”会拦下应付单；改成照记，差的钱由账本自己算进成本。同样只设这一次。
        # “只提醒”不管用：票价高的接着会被“超额开票”拦。
        frappe.get_doc("Buying Settings").update({"maintain_same_rate": 0, "set_landed_cost_based_on_purchase_invoice_rate": 1}).save()
        # 点打印默认就是自带的中文版式，不然出来的是账本的英文名版式，客户找不到在哪改；大写金额账本只会写英文，不印。也只设这一次。
        from frappe.printing.doctype.print_format.print_format import make_default
        for name in ("中文送货单", "中文采购单", "中文销售单", "中文盘点表", "中文对账单"):
            make_default(name)
        frappe.get_doc("Global Defaults").update({"disable_in_words": 1}).save()
        # 单位用中文名、接上换算：和老站升级走同一段，清单和改名都在那里。
        frappe.get_attr("bizhub_erp.stock_attention.link_metric_units")()
        frappe.get_doc("Stock Settings").update({"stock_uom": "个"}).save()
        # 开户行必填、账本只让系统管理员建，新账本里又一家都没有：先备好常见的，不然老板和财务建不了银行账户、导不了流水。
        # 名字抄自金融监管总局《银行业金融机构法人名单》（截至 2025-12-31），去掉“股份有限公司”；国有大行、股份行、城商行、民营银行全列，农商行只列大城市的。
        for name in '''
            中国工商银行 中国农业银行 中国银行 中国建设银行 交通银行 中国邮政储蓄银行 中信银行 中国光大银行 招商银行
            上海浦东发展银行 中国民生银行 华夏银行 平安银行 兴业银行 广发银行 渤海银行 浙商银行 恒丰银行
            北京银行 天津银行 河北银行 保定银行 沧州银行 承德银行 邯郸银行 衡水银行 廊坊银行 秦皇岛银行 唐山银行
            邢台银行 张家口银行 晋商银行 内蒙古银行 鄂尔多斯银行 乌海银行 盛京银行 锦州银行 鞍山银行 本溪银行 朝阳银行
            丹东银行 抚顺银行 阜新银行 葫芦岛银行 盘锦银行 铁岭银行 营口银行 吉林银行 哈尔滨银行 龙江银行 上海银行
            江苏银行 南京银行 苏州银行 江苏长江商业银行 杭州银行 湖州银行 嘉兴银行 金华银行 绍兴银行 台州银行 温州银行
            浙江稠州商业银行 浙江民泰商业银行 浙江泰隆商业银行 徽商银行 福建海峡银行 泉州银行 江西银行 赣州银行 九江银行
            上饶银行 齐鲁银行 德州银行 东营银行 济宁银行 莱商银行 临商银行 齐商银行 日照银行 泰安银行 威海市商业银行
            潍坊银行 烟台银行 枣庄银行 中原银行 郑州银行 湖南银行 长沙银行 汉口银行 湖北银行 广州银行 东莞银行
            广东华兴银行 广东南粤银行 珠海华润银行 广西北部湾银行 桂林银行 柳州银行 海南银行 重庆三峡银行 重庆银行
            成都银行 达州银行 长城华西银行 乐山市商业银行 泸州银行 绵阳市商业银行 四川天府银行 遂宁银行 雅安市商业银行
            宜宾市商业银行 自贡银行 贵阳银行 贵州银行 富滇银行 曲靖市商业银行 云南红塔银行 西藏银行 西安银行 长安银行
            甘肃银行 兰州银行 青海银行 宁夏银行 石嘴山银行 乌鲁木齐银行 昆仑银行 哈密市商业银行 大连银行 宁波银行
            宁波东海银行 宁波通商银行 厦门银行 厦门国际银行 青岛银行 新疆银行 蒙商银行 四川银行 辽沈银行 山西银行
            天津金城银行 上海华瑞银行 浙江网商银行 温州民商银行 深圳前海微众银行 湖南三湘银行 重庆富民银行 四川新网银行
            北京中关村银行 吉林亿联银行 武汉众邦银行 福建华通银行 威海蓝海银行 江苏苏商银行 梅州客商银行 安徽新安银行
            辽宁振兴银行 江西裕民银行 无锡锡商银行
            北京农村商业银行 上海农村商业银行 天津农村商业银行 天津滨海农村商业银行 重庆农村商业银行 广州农村商业银行
            深圳农村商业银行 东莞农村商业银行 佛山农村商业银行 珠海农村商业银行 江门农村商业银行 中山农村商业银行
            惠州农村商业银行 广东顺德农村商业银行 广东南海农村商业银行 成都农村商业银行 武汉农村商业银行
            浙江萧山农村商业银行 浙江杭州余杭农村商业银行 浙江义乌农村商业银行 浙江温州鹿城农村商业银行
            浙江温州瓯海农村商业银行 浙江温州龙湾农村商业银行 浙江绍兴瑞丰农村商业银行 浙江绍兴恒信农村商业银行
            宁波鄞州农村商业银行 宁波慈溪农村商业银行 宁波余姚农村商业银行 宁波甬城农村商业银行 青岛农村商业银行
            济南农村商业银行 无锡农村商业银行 江苏苏州农村商业银行 江苏江阴农村商业银行 江苏常熟农村商业银行
            江苏张家港农村商业银行 江苏昆山农村商业银行 江苏太仓农村商业银行 江苏江南农村商业银行 江苏紫金农村商业银行
            江苏南通农村商业银行 江苏扬州农村商业银行 徐州农村商业银行 合肥科技农村商业银行 芜湖扬子农村商业银行
            厦门农村商业银行 福建福州农村商业银行 泉州农村商业银行 南昌农村商业银行 长沙农村商业银行 河南农村商业银行
            陕西秦农农村商业银行 辽宁农村商业银行 大连农村商业银行 长春发展农村商业银行 哈尔滨农村商业银行 太原农村商业银行
            贵阳农村商业银行 海南农村商业银行 兰州农村商业银行 宁夏黄河农村商业银行 青海西宁农村商业银行
            杭州联合农村商业银行
        '''.split():
            if not frappe.db.exists("Bank", name):
                frappe.get_doc({"doctype": "Bank", "bank_name": name}).insert()
        frappe.db.commit()
        if payload["account_names"]:
            from erpnext.accounts.doctype.account.account import update_account_number
            for row in frappe.get_all("Account", filters={"company": payload["legal_name"]},
                                      fields=["name", "account_name", "account_number"]):
                name = payload["account_names"].get(row.account_name) or frappe._(row.account_name, "zh")
                if name != row.account_name:
                    update_account_number(row.name, name, row.account_number)
            for old, new in payload["warehouse_names"].items():
                name = frappe.db.get_value("Warehouse", {"warehouse_name": old, "company": payload["legal_name"]})
                if name:
                    frappe.db.set_value("Warehouse", name, "warehouse_name", new)
                    frappe.rename_doc("Warehouse", name, f"{new} - {payload['abbr']}", force=1, show_alert=False)
            frappe.db.commit()

    if payload.get("sample_tax_id"):
        company = frappe.get_doc("Company", payload["legal_name"])
        if company.tax_id and company.tax_id != payload["sample_tax_id"]:
            raise RuntimeError("sample company identity conflict")
        company.tax_id = payload["sample_tax_id"]
        company.save()

    frappe.db.set_single_value("System Settings", "allow_login_using_user_name", 1)
    frappe.db.set_single_value("System Settings", "time_zone", payload["timezone"])
    frappe.cache.delete_value("time_zone")
    update_password("Administrator", payload["admin_password"])

    for role_name, desk_access in (("BizHub 所有者", 1), ("BizHub 只读查询", 1), ("BizHub 只读查看", 0)):
        if not frappe.db.exists("Role", role_name):
            frappe.get_doc({"doctype": "Role", "role_name": role_name, "desk_access": desk_access}).insert(ignore_permissions=True)

    admin_user = payload["admin_username"]
    if admin_user.split("@", 1)[0].strip().lower() in {"bizhub-readonly", "bizhub-reader", "bizhub-task", "bizhub-ingress", "bizhub-direct", "bizhub-gateway"}:
        raise RuntimeError("administrator username cannot use a reserved service identity")
    if admin_user.lower() != "administrator":
        admin_email = admin_user if "@" in admin_user else f"{admin_user}@{site}"
        desired_roles = (
            "System Manager", "HR Manager", "HR User", "Item Manager", "Accounts Manager", "Accounts User",
            "Stock Manager", "Stock User", "Purchase Manager", "Purchase Master Manager", "Purchase User",
            "Sales Manager", "Sales Master Manager", "Sales User", "Manufacturing Manager", "Manufacturing User",
            "BizHub 所有者", "BizHub 页面写账",
        )
        if not frappe.db.exists("User", admin_email):
            user_doc = frappe.get_doc({
                "doctype": "User", "email": admin_email, "first_name": admin_user, "username": admin_user,
                "enabled": 1, "user_type": "System User", "send_welcome_email": 0,
                # 只把账号设成中文；整站语言留英文，后端靠英文认账本报错。
                "language": "zh",
                "roles": [{"role": r} for r in desired_roles if frappe.db.exists("Role", r)],
            })
            user_doc.insert(ignore_permissions=True)
        else:
            user_doc = frappe.get_doc("User", admin_email)
            existing_roles = {r.role for r in user_doc.roles}
            for role in desired_roles:
                if role not in existing_roles and frappe.db.exists("Role", role):
                    user_doc.append("roles", {"role": role})
            user_doc.username = admin_user
            user_doc.enabled = 1
            user_doc.save(ignore_permissions=True)
        update_password(admin_email, payload["admin_password"])

    admin_doc = frappe.get_doc("User", "Administrator")
    if "BizHub 所有者" not in {r.role for r in admin_doc.roles}:
        admin_doc.append("roles", {"role": "BizHub 所有者"})
        admin_doc.save(ignore_permissions=True)

    # ERPNext 自带的“开张已完成”登记：公司和管理员都建好后补记，不然开账按钮全会跳到英文开张向导。
    frappe.get_single("Installed Applications").update_versions()

    frappe.db.set_single_value("System Settings", "enable_mcp", 1)
    frappe.db.set_single_value("System Settings", "strip_exif_metadata_from_uploaded_images", 0)
    if not frappe.conf.pause_scheduler:
        enable_scheduler()
    frappe.db.commit()
    frappe.clear_document_cache("System Settings", "System Settings")
    clear_system_settings_cache()
    if frappe.db.get_single_value("System Settings", "strip_exif_metadata_from_uploaded_images", cache=False) != 0:
        raise RuntimeError("uploaded image metadata stripping is not disabled after setup")
    if not frappe.conf.pause_scheduler and is_scheduler_inactive():
        raise RuntimeError("site scheduler is inactive after setup")
    print(json.dumps({
        "status": "ok", "site": site, "company": payload["legal_name"],
        "abbr": payload["abbr"], "installed_apps": installed_apps,
    }, ensure_ascii=False))
finally:
    frappe.destroy()
"""
    inner_payload = json.dumps({
        "site": site, "legal_name": legal_name, "abbr": abbr,
        "sample_tax_id": spec.get("sample_tax_id") if created_site else None,
        # 样板数据包按英文科目名、仓名写好了，样板公司不改名。
        "account_names": ACCOUNT_NAMES_ZH if country == "China" and not spec.get("sample_tax_id") else None,
        "warehouse_names": WAREHOUSE_NAMES_ZH,
        "country": country, "timezone": timezone_name, "currency": currency,
        "year": year, "admin_username": admin_username, "admin_password": admin_password,
    })
    proc = subprocess.run([BENCH_PY, "-c", inner_script], input=inner_payload, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"site setup failed: {detail[-3000:]}")
    lines = [line for line in proc.stdout.splitlines() if line.strip().startswith("{")]
    if not lines:
        raise RuntimeError(f"site setup returned no JSON payload: {proc.stdout[-1000:]}")
    result = json.loads(lines[-1])
    result["created_site"] = created_site
    result.update(service_accounts(spec, provision=True))
    ro_password = spec.get("ro_password") or "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))
    ro_info = ensure_readonly_db_user(site, db_root_password, ro_password)
    result["readonly_db_user"] = ro_info["readonly_db_user"]
    result["readonly_db_name"] = ro_info["readonly_db_name"]
    return result


CUSTOM_FIELD_EXPORT_KEYS = (
    "dt", "fieldname", "label", "fieldtype", "options", "insert_after", "reqd",
    "read_only", "hidden", "in_list_view", "in_standard_filter", "default",
    "fetch_from", "fetch_if_empty", "permlevel", "precision", "length",
    "non_negative", "unique", "translatable", "allow_on_submit", "no_copy", "print_hide",
    "is_virtual",
)
PROPERTY_SETTER_EXPORT_KEYS = (
    "doctype_or_field", "doc_type", "field_name", "row_name",
    "property", "property_type", "value", "default_value",
)


def validate_custom_report_cost_roles(report_name: str, columns: list[object], report_roles: list[str]) -> None:
    policy = _page_catalog()
    exposed = sorted({fname for col in (columns or []) if (fname := (str(col.get("fieldname") or "") if isinstance(col, dict) else str(col).split(":", 1)[0]).strip()) in policy["cost_fields"]})
    if not exposed:
        return
    cleaned = {str(r).strip() for r in (report_roles or []) if str(r).strip()}
    if not cleaned or (unauthorized := sorted(cleaned.difference(policy["cost_roles"]))):
        reason = "还没有限制岗位" if not cleaned else "请移除岗位 " + "、".join(unauthorized)
        raise RuntimeError(f"报表 {report_name} 的成本或毛利栏（{'、'.join(exposed)}）只供限权岗位查看，{reason}（non-finance/entry roles）")
NON_COLUMN_FIELDTYPES = frozenset({
    "Section Break", "Column Break", "Tab Break", "HTML", "Button", "Image", "Fold", "Heading",
    "Table", "Table MultiSelect",
})


def _has_pending_custom_fields(frappe, columns: list[tuple[object, ...]]) -> bool:
    cols_by_table: dict[str, set[str]] = {}
    for row in columns:
        cols_by_table.setdefault(str(row[0]), set()).add(str(row[1]))
    for cf in frappe.get_all("Custom Field", fields=["dt", "fieldname", "fieldtype", "options", "is_virtual"]) or []:
        dt, fname = str(cf.get("dt") or "").strip(), str(cf.get("fieldname") or "").strip()
        ftype, opts = str(cf.get("fieldtype") or "").strip(), str(cf.get("options") or "").strip()
        if not dt or not fname:
            continue
        if not frappe.db.exists("DocType", dt):
            return True
        if ftype in ("Link", "Table", "Table MultiSelect") and opts and not frappe.db.exists("DocType", opts):
            return True
        dt_vals = frappe.db.get_value("DocType", dt, ["issingle", "is_virtual"], as_dict=True) or {}
        if dt_vals.get("issingle") or dt_vals.get("is_virtual") or cf.get("is_virtual") or ftype in NON_COLUMN_FIELDTYPES:
            continue
        if fname not in cols_by_table.get(f"tab{dt}", ()):
            return True
    return False


def pre_custom_apply_check(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.utils.background_jobs import is_job_enqueued

    op_desc = "running update" if spec.get("operation") == "update" else "applying or rolling back a customer pack"
    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    cfg_raw = json.loads((SITES_DIR / site / "site_config.json").read_text(encoding="utf-8"))
    raw_pack = cfg_raw.get("bizhub_profile_pack")
    current_pack = validate_profile_pack(raw_pack) if raw_pack is not None else None
    frappe.init(site=site)
    frappe.connect()
    try:
        candidates = frappe.get_all("Data Import", filters={"status": ["in", ["Pending", "In Progress"]]},
                                    fields=["name", "status"]) or []
        if any(r.get("status") == "In Progress" or is_job_enqueued(f"data_import||{r.get('name')}") for r in candidates):
            raise RuntimeError(f"in-flight Data Import jobs must complete before {op_desc}")
        columns, schema_sha = _query_schema(frappe)
        installed_apps = list(frappe.get_installed_apps())
        pack_modules = frappe.get_all("Module Def", filters={"app_name": "customer_pack"}, pluck="name") or []
        custom_doctypes = (
            frappe.get_all("DocType", filters={"module": ["in", pack_modules]}, pluck="name") or []
            if pack_modules else []
        )
        return {
            "status": "ok",
            "site": site,
            "schema": schema_sha,
            "installed_apps": installed_apps,
            "custom_doctypes": sorted(custom_doctypes),
            "profile_pack": current_pack,
            "pending_schema_sync": _has_pending_custom_fields(frappe, columns),
        }
    finally:
        frappe.destroy()


def export_custom_schema(spec: dict[str, object]) -> dict[str, object]:
    import frappe

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        cf_rows = frappe.get_all("Custom Field", fields=list(CUSTOM_FIELD_EXPORT_KEYS), order_by="idx asc, creation asc") or []
        ps_rows = frappe.get_all("Property Setter", fields=list(PROPERTY_SETTER_EXPORT_KEYS), order_by="creation asc") or []
        strip_meta = {"creation", "modified", "modified_by", "owner", "docstatus", "idx", "parent", "parentfield", "parenttype"}
        custom_dt_defs = []
        for dt_row in frappe.get_all("DocType", filters={"custom": 1}, fields=["name"], order_by="istable desc, creation asc") or []:
            dt_name = str(dt_row.get("name") or "").strip()
            if not dt_name:
                continue
            raw_doc = frappe.get_doc("DocType", dt_name).as_dict(no_nulls=True)
            custom_dt_defs.append({
                k: ([{ck: cv for ck, cv in item.items() if ck not in (strip_meta - {"idx"})} if isinstance(item, dict) else item for item in v]
                    if isinstance(v, list) else v)
                for k, v in raw_doc.items() if k not in strip_meta
            })
        return {
            "status": "ok",
            "site": site,
            "custom_fields": [{k: r[k] for k in CUSTOM_FIELD_EXPORT_KEYS if r.get(k) is not None} for r in cf_rows],
            "property_setters": [{k: r[k] for k in PROPERTY_SETTER_EXPORT_KEYS if r.get(k) is not None} for r in ps_rows],
            "custom_doctypes_defs": custom_dt_defs,
        }
    finally:
        frappe.destroy()


def _sync_custom_field_target_tables(frappe) -> None:
    for dt in sorted({str(r.get("dt") or "").strip() for r in (frappe.get_all("Custom Field", fields=["dt"]) or []) if str(r.get("dt") or "").strip()}):
        if frappe.db.exists("DocType", dt):
            dt_vals = frappe.db.get_value("DocType", dt, ["issingle", "is_virtual"], as_dict=True) or {}
            if not dt_vals.get("issingle") and not dt_vals.get("is_virtual"):
                frappe.clear_cache(doctype=dt)
                frappe.db.updatedb(dt)


def apply_custom_pack(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.installer import update_site_config
    from frappe.model.sync import sync_for

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    apps_txt = SITES_DIR / "apps.txt"
    if not apps_txt.is_file() or "customer_pack" not in apps_txt.read_text(encoding="utf-8").splitlines():
        raise RuntimeError("customer_pack is missing from sites/apps.txt; run erp-configurator first")
    validated_pack = validate_profile_pack(spec.get("profile_pack") or {})

    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        installed = list(frappe.get_installed_apps())
    finally:
        frappe.destroy()
    install_hr_app(site, validated_pack, installed)
    if "customer_pack" not in installed:
        run_bench(["bench", "--site", site, "install-app", "customer_pack"])
    notes = run_bench(["bench", "--site", site, "migrate"])

    os.chdir(SITES_DIR)
    config_path = SITES_DIR / site / "site_config.json"
    frappe.init(site=site)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        frappe.clear_cache()
        sync_for("customer_pack", force=True, reset_permissions=True)
        app_path = Path(frappe.get_app_path("customer_pack"))
        for mod in frappe.get_all("Module Def", filters={"app_name": "customer_pack"}, pluck="name") or []:
            mod_dir = app_path / frappe.scrub(mod) / "report"
            for rep in frappe.get_all("Report", filters={"module": mod, "is_standard": "Yes"}, pluck="name") or []:
                if not (mod_dir / frappe.scrub(rep) / f"{frappe.scrub(rep)}.json").is_file():
                    frappe.delete_doc("Report", rep, ignore_permissions=True, force=True)
        update_site_config("bizhub_profile_pack", validated_pack, site_config_path=str(config_path))
        if json.loads(config_path.read_text(encoding="utf-8")).get("bizhub_profile_pack") != validated_pack:
            raise RuntimeError("profile pack writeback verification failed during custom apply")
        _sync_custom_field_target_tables(frappe)
        frappe.clear_cache()
        frappe.db.commit()
        _, schema_sha = _query_schema(frappe)
        installed_after = list(frappe.get_installed_apps())
    finally:
        frappe.destroy()
    if "customer_pack" not in installed_after:
        raise RuntimeError("customer_pack missing from installed_apps after apply")
    if spec.get("db_root_password") and spec.get("ro_password"):
        ensure_readonly_db_user(site, str(spec["db_root_password"]), str(spec["ro_password"]))
    profile_sha = hashlib.sha256(
        json.dumps(validated_pack, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"status": "ok", "site": site, "installed_apps": installed_after, "schema": schema_sha, "profile_sha256": profile_sha, "notes": notes}


def detach_custom_pack(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.installer import remove_app, update_site_config

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    restore_pack = spec.get("restore_profile_pack")
    validated_restore = validate_profile_pack(restore_pack) if restore_pack is not None else None
    os.chdir(SITES_DIR)
    config_path = SITES_DIR / site / "site_config.json"
    frappe.init(site=site)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        pack_modules = frappe.get_all("Module Def", filters={"app_name": "customer_pack"}, pluck="name") or []
        if pack_modules and frappe.get_all("DocType", filters={"module": ["in", pack_modules]}, pluck="name"):
            raise RuntimeError("cannot detach customer_pack with custom DocTypes via Tier-1 rollback")
        if "customer_pack" in frappe.get_installed_apps():
            remove_app("customer_pack", yes=True, no_backup=True)
        before_cfg = json.loads(config_path.read_text(encoding="utf-8"))
        if validated_restore is not None:
            update_site_config("bizhub_profile_pack", validated_restore, site_config_path=str(config_path))
        elif "bizhub_profile_pack" in before_cfg:
            cleaned_cfg = {k: v for k, v in before_cfg.items() if k != "bizhub_profile_pack"}
            config_path.write_text(json.dumps(cleaned_cfg, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        frappe.clear_cache()
        frappe.db.commit()
        installed_after = list(frappe.get_installed_apps())
    finally:
        frappe.destroy()
    if "customer_pack" in installed_after:
        raise RuntimeError("customer_pack still present in installed_apps after detach")
    return {"status": "ok", "site": site, "installed_apps": installed_after}


def _assert_closed_site_and_apps(site: str, expect_pack: bool) -> Path:
    read_site_db_name(site, sites_dir=SITES_DIR)
    config_path = SITES_DIR / site / "site_config.json"
    if json.loads(config_path.read_text(encoding="utf-8")).get("maintenance_mode") != 1:
        raise RuntimeError("closed-window operation requires maintenance_mode=1")
    apps_txt = SITES_DIR / "apps.txt"
    apps = [ln.strip() for ln in apps_txt.read_text(encoding="utf-8").splitlines() if ln.strip()] if apps_txt.is_file() else []
    if not apps or ("customer_pack" in apps) != expect_pack:
        raise RuntimeError("sites/apps.txt customer_pack entry disagrees with target image overlay state")
    return config_path


def migrate_site_closed(spec: dict[str, object]) -> dict[str, object]:
    import frappe

    site = str(spec["site"])
    config_path = _assert_closed_site_and_apps(site, bool(spec.get("expect_customer_pack")))
    notes = run_bench(["bench", "--site", site, "migrate"])
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    try:
        frappe.connect()
        _sync_custom_field_target_tables(frappe)
        frappe.clear_cache()
        frappe.db.commit()
    finally:
        frappe.destroy()
    if json.loads(config_path.read_text(encoding="utf-8")).get("maintenance_mode") != 1:
        raise RuntimeError("maintenance_mode changed unexpectedly during closed-window migration")
    return {"status": "migrated", "site": site, "notes": notes}


def verify_closed_pre_traffic(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    import service_access

    site, expect_pack = str(spec["site"]), bool(spec.get("expect_customer_pack"))
    _assert_closed_site_and_apps(site, expect_pack)
    if not callable(getattr(service_access, "ledger", None)):
        raise RuntimeError("ERP service_access:ledger WSGI entrypoint missing")
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        probe = frappe.db.sql("SELECT 1")
        if not probe or int(probe[0][0]) != 1:
            raise RuntimeError("pre-traffic MariaDB probe failed")
        if not frappe.db.exists("Company", spec["legal_name"]):
            raise RuntimeError("company missing after closed-window migration")
        if frappe.db.get_value("Company", spec["legal_name"], "default_currency") != spec["currency"]:
            raise RuntimeError("company currency mismatch after closed-window migration")
        for core_dt in ("Company", "Item", "Sales Invoice", "Stock Entry"):
            if not frappe.get_meta(core_dt).fields:
                raise RuntimeError(f"pre-traffic metadata load failed for {core_dt}")
        installed_apps = list(frappe.get_installed_apps())
        if "erpnext" not in installed_apps or "bizhub_erp" not in installed_apps or ("customer_pack" in installed_apps) != expect_pack:
            raise RuntimeError("installed_apps state disagrees with target overlay")
        if frappe.conf.get("server_script_enabled") or frappe.db.exists("Server Script", {"disabled": 0}):
            raise RuntimeError("Server Script must remain disabled before traffic release")
        if not frappe.db.get_single_value("System Settings", "enable_mcp"):
            raise RuntimeError("pre-traffic ERPNext MCP setting check failed")
        if callable(getattr(frappe.cache, "ping", None)):
            frappe.cache.ping()
        columns, schema_sha = _query_schema(frappe)
        if _has_pending_custom_fields(frappe, columns):
            raise RuntimeError("pending Custom Field schema sync remained incomplete before traffic release")
        return {"status": "ok", "site": site, "installed_apps": installed_apps, "schema": schema_sha}
    finally:
        frappe.destroy()


def _try_report(frappe, query_report, name, filters):
    if not frappe.db.exists("Report", name):
        raise ValueError(f"找不到报表 {name}")
    def run():
        return query_report.run(name, filters=filters, ignore_prepared_report=True, are_default_filters=False)
    out = run()
    if not isinstance(out, dict) or "columns" not in out or "result" not in out:
        raise RuntimeError(f"报表 {name} 没有直接返回列和明细")
    roles = [r.role for r in frappe.get_doc("Report", name).roles or [] if r.role]
    validate_custom_report_cost_roles(name, out["columns"], roles)
    frappe.set_user("Guest")
    try:
        run()
    except frappe.PermissionError:
        return out
    raise RuntimeError(f"访客也能看报表 {name}，请改用受限来源")


def _try_page(frappe, query_report, view, company, user):
    from bizhub_erp.customize import page_issue

    frappe.set_user(user)
    if problem := page_issue(view, company):
        raise ValueError(f"站内页 {view['title']}：{problem}")
    today = frappe.utils.today()
    variables = {"$company": company, "$month_start": today[:8] + "01", "$today": today,
                 "$this_year": int(today[:4]), "$user": user}

    def fill(value):
        return [fill(x) for x in value] if isinstance(value, list) else variables.get(value, value)

    for src in view["sources"]:
        frappe.set_user(user)
        dt = src["doctype"]
        label = f"站内页 {view['title']} 的 {src['title']}"
        filters = {k: fill(v) for k, v in src["filters"].items()}
        if src["kind"] == "list":
            meta = frappe.get_meta(dt)
            options = {f.fieldname: f.options for f in meta.fields if f.fieldtype == "Currency"}
            fields = {f.fieldname: f.fieldtype for f in meta.fields}
            fields.update(name="Data", docstatus="Int", creation="Datetime", modified="Datetime", owner="Data")
            required = set(src["fields"]) | set(filters)
            if meta.istable or meta.issingle or meta.is_virtual:
                raise ValueError(f"{label} 的 doctype 请选择普通单据")
            if missing := required - fields.keys():
                raise ValueError(f"{label} 请按 {dt} 的原栏名改 fields 或 filters：" + "、".join(sorted(missing)))
            if "status" in src and fields[src["status"]] == "Select":
                # 只核本栏允许的选项；筛选可能有意限定阶段，没出现的状态不强求全列。
                stages = (meta.get_field(src["status"]).options or "").splitlines()
                if stages and not set(src["stages"]).issubset(stages):
                    raise ValueError(f"{label} 的 stages 请按 {src['status']} 原值填写，可选：" + "、".join(filter(None, stages)))
            frappe.get_list(dt, fields=src["fields"], filters=filters, order_by=src["order_by"], limit_page_length=1)
        else:
            result = _try_report(frappe, query_report, src["report_name"], {"company": company, **filters})
            if not isinstance(result["result"], list) or not result["columns"]:
                raise ValueError(f"{label} 请换能直接读到原单明细的报表")
            columns = [c for c in result["columns"] if isinstance(c, dict) and c.get("fieldname")]
            fields = {c["fieldname"]: c.get("fieldtype") for c in columns}
            options = {c["fieldname"]: c.get("options") for c in columns if c.get("fieldtype") == "Currency"}
            for key in ("group", "date", "document", "status"):
                if key in src and src[key] not in fields:
                    raise ValueError(f"{label} 的 {key} 请填报表返回的栏名，找不到 {src[key]}")
            link = next(c for c in result["columns"] if isinstance(c, dict) and c.get("fieldname") == src["document"])
            if not ((link.get("fieldtype") == "Link" and link.get("options") == dt)
                    or (link.get("fieldtype") == "Dynamic Link" and link.get("options") in fields)):
                raise ValueError(f"{label} 原单号栏要能链接到所选单据")
        frappe.set_user("Guest")
        if frappe.has_permission(dt, "read"):
            raise ValueError(f"{label} 访客也能查看，请改用受限来源")
        if fields.get(src["date"]) not in ("Date", "Datetime"):
            raise ValueError(f"{label} 的 date 请换成日期栏，当前填了 {src['date']}")
        for col in view["columns"]:
            if col["source"] != src["id"]:
                continue
            key, unit = col["field"], col["unit"]
            if fields.get(key) == "Currency":
                # 隔离试装没有客户原单。按栏位的币种设置和明确的筛选来核，不能拿公司本币冒充外币。
                ref = options[key]
                if not ref or ref == "Company:company:default_currency":
                    currency = frappe.get_cached_value("Company", company, "default_currency")
                elif re.fullmatch("[A-Z]{3}", ref):
                    currency = ref
                else:
                    currency = filters.get(ref)
                    if isinstance(currency, list) and currency[0] == "=":
                        currency = currency[1]
                    if not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
                        raise ValueError(f"{label} 的 {key} 按 {ref} 计价，请在 filters 用 {ref} 限定一个币种，并把 unit 填成相同代码")
                if unit != currency and not (currency == "CNY" and unit == "元"):
                    raise ValueError(f"{label} 的 {key} 是 {currency} 金额，unit 请填 {currency}，当前填了 {unit}")
            if fields.get(key) not in ("Currency", "Int", "Float", "Long Int"):
                raise ValueError(f"{label} 的 field 请换成金额或数值栏，当前填了 {key}")


def smoke_test_custom_pack(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.desk import query_report
    from frappe.installer import update_site_config
    from frappe.utils import set_request
    from frappe.website.page_renderers.template_page import TemplatePage

    site = str(spec.get("site") or "test.bizhub.local")
    phase = str(spec.get("phase") or "all")
    if phase not in ("all", "prepare", "migrate_and_verify"):
        raise ValueError(f"unsupported rehearsal phase: {phase!r}")
    require_pack = bool(spec.get("require_customer_pack", True))
    install_in_prep = bool(spec.get("install_pack_in_prepare", False))
    pack_already_installed = bool(spec.get("pack_already_installed", False))
    db_root_password = str(spec.get("db_root_password") or "")
    if phase in ("all", "prepare") and not db_root_password:
        raise RuntimeError("missing ephemeral MariaDB root password")
    apps_txt = SITES_DIR / "apps.txt"
    has_pack_txt = apps_txt.is_file() and "customer_pack" in apps_txt.read_text(encoding="utf-8").splitlines()
    if (phase in ("all", "migrate_and_verify") and require_pack and not has_pack_txt) or (
        phase == "prepare" and install_in_prep and not has_pack_txt
    ):
        raise RuntimeError("customer_pack is missing from ephemeral sites/apps.txt")
    validated_pack = validate_profile_pack(spec.get("profile_pack") or {})
    currency = str(spec.get("currency") or "CNY").upper()
    country = CURRENCY_COUNTRIES.get(currency, "China")
    timezone_name = str(spec.get("timezone") or "Asia/Shanghai")
    company = "Smoke Test Co"

    if phase in ("all", "prepare"):
        admin_password = secrets.token_urlsafe(24)
        create_site_in_process(site, db_root_password, admin_password)
        run_bench(["bench", "--site", site, "install-app", "erpnext"])
        run_bench(["bench", "--site", site, "install-app", "bizhub_erp"])
        install_hr_app(site, validated_pack)
        if install_in_prep:
            run_bench(["bench", "--site", site, "install-app", "customer_pack"])
        os.chdir(SITES_DIR)
        frappe.init(site=site)
        frappe.connect()
        try:
            frappe.set_user("Administrator")
            if not frappe.db.exists("Company", company):
                from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import get_charts_for_country
                from erpnext.setup.setup_wizard.setup_wizard import setup_complete
                from frappe.desk.page.setup_wizard.install_fixtures import update_genders
                update_genders()
                charts = get_charts_for_country(country) or ["Standard"]
                setup_complete(frappe._dict({
                    "language": "en", "country": country, "timezone": timezone_name, "currency": currency,
                    "company_name": company, "company_abbr": "STC",
                    "chart_of_accounts": "Standard" if "Standard" in charts else charts[0],
                    "fy_start_date": "2026-01-01", "fy_end_date": "2026-12-31",
                    "full_name": "Smoke Admin", "email": "smoke-admin@example.com",
                    "password": admin_password, "setup_demo": 0,
                }))
            for role_name, desk_access in (("BizHub 所有者", 1), ("BizHub 只读查询", 1), ("BizHub 只读查看", 0)):
                if not frappe.db.exists("Role", role_name):
                    frappe.get_doc({"doctype": "Role", "role_name": role_name, "desk_access": desk_access}).insert(ignore_permissions=True)
            for dt_def in spec.get("custom_doctypes_defs") or []:
                dt_name = dt_def.get("name") if isinstance(dt_def, dict) else None
                if dt_name and not frappe.db.exists("DocType", dt_name):
                    mod = dt_def.get("module")
                    if mod and not frappe.db.exists("Module Def", mod):
                        frappe.get_doc({"doctype": "Module Def", "module_name": mod, "custom": 1}).insert(ignore_permissions=True)
                    for perm in dt_def.get("permissions") or []:
                        r_name = perm.get("role") if isinstance(perm, dict) else None
                        if r_name and not frappe.db.exists("Role", r_name):
                            frappe.get_doc({"doctype": "Role", "role_name": r_name}).insert(ignore_permissions=True)
                    frappe.get_doc({**dt_def, "doctype": "DocType", "custom": 1}).insert(ignore_permissions=True)
            deferred_cf = []
            for cf in spec.get("custom_fields") or []:
                dt, fname = cf.get("dt"), cf.get("fieldname")
                if (not dt or not fname or not frappe.db.exists("DocType", dt)
                        or (cf.get("fieldtype") in ("Link", "Table", "Table MultiSelect")
                            and cf.get("options") and not frappe.db.exists("DocType", cf["options"]))):
                    deferred_cf.append(cf)
                    continue
                if not frappe.db.exists("Custom Field", {"dt": dt, "fieldname": fname}):
                    doc_data = {"doctype": "Custom Field", **cf}
                    ia = doc_data.get("insert_after")
                    if ia and ia not in ("", "append") and not frappe.get_meta(dt).has_field(ia):
                        doc_data.pop("insert_after", None)
                    frappe.get_doc(doc_data).insert(ignore_permissions=True)
            for ps in spec.get("property_setters") or []:
                dt, prop = ps.get("doc_type"), ps.get("property")
                if dt and prop and frappe.db.exists("DocType", dt):
                    if not frappe.db.exists("Property Setter", {"doc_type": dt, "field_name": ps.get("field_name"), "property": prop}):
                        frappe.get_doc({"doctype": "Property Setter", **ps}).insert(ignore_permissions=True)
            frappe.db.commit()
            frappe.clear_cache()
            _, pre_schema = _query_schema(frappe)
            prep_info = {"status": "prepared", "pre_schema": pre_schema, "deferred_cf": deferred_cf}
        finally:
            frappe.destroy()
        if phase == "prepare":
            return prep_info
    else:
        prep_info = {"pre_schema": str(spec["pre_schema"]), "deferred_cf": list(spec.get("deferred_cf") or [])}

    if require_pack and not pack_already_installed:
        run_bench(["bench", "--site", site, "install-app", "customer_pack"])
    run_bench(["bench", "--site", site, "migrate"])

    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        frappe.clear_cache()
        if validated_pack:
            update_site_config("bizhub_profile_pack", validated_pack, site_config_path=str(SITES_DIR / site / "site_config.json"))
        installed_apps = list(frappe.get_installed_apps())
        if require_pack and "customer_pack" not in installed_apps:
            raise RuntimeError("customer_pack is missing from installed_apps after install-app")
        for cf in prep_info["deferred_cf"]:
            dt, fname = cf.get("dt"), cf.get("fieldname")
            if not dt or not fname or not frappe.db.exists("DocType", dt):
                raise RuntimeError(f"Custom Field {dt}.{fname} targets missing DocType {dt!r}")
            if cf.get("fieldtype") in ("Link", "Table", "Table MultiSelect") and cf.get("options") and not frappe.db.exists("DocType", cf["options"]):
                raise RuntimeError(f"Custom Field {dt}.{fname} links to missing DocType {cf['options']!r}")
            if not frappe.db.exists("Custom Field", {"dt": dt, "fieldname": fname}):
                frappe.get_doc({"doctype": "Custom Field", **cf}).insert(ignore_permissions=True)
        _sync_custom_field_target_tables(frappe)
        frappe.db.commit()
        frappe.clear_cache()

        custom_doctypes: list[str] = []
        report_names: set[str] = set()
        routes: set[str] = set()
        if require_pack:
            # Frappe 16.67 起普通账号不许用保留的 .invalid 邮箱，改用文档专用的 example.com（只在一次性烟测站里）。
            smoke_user = "smoke-manager@example.com"
            wanted_roles = [r for r in ("Purchase Manager", "Purchase User", "Stock Manager", "Stock User",
                                        "Sales Manager", "Accounts Manager", "BizHub 只读查询", "BizHub 所有者")
                            if frappe.db.exists("Role", r)]
            if not frappe.db.exists("User", smoke_user):
                frappe.get_doc({
                    "doctype": "User", "email": smoke_user, "first_name": "Smoke",
                    "user_type": "System User", "enabled": 1, "send_welcome_email": 0,
                    "roles": [{"role": r} for r in wanted_roles],
                }).insert(ignore_permissions=True)
            if not frappe.db.exists("User Permission", {"user": smoke_user, "allow": "Company", "for_value": company}):
                frappe.get_doc({
                    "doctype": "User Permission", "user": smoke_user, "allow": "Company",
                    "for_value": company, "apply_to_all_doctypes": 1,
                }).insert(ignore_permissions=True)
            frappe.db.commit()

            app_path = Path(frappe.get_app_path("customer_pack"))
            modules = [m.strip() for m in (app_path / "modules.txt").read_text(encoding="utf-8").splitlines() if m.strip()]
            custom_doctypes = frappe.get_all("DocType", filters={"module": ["in", modules]}, pluck="name") if modules else []
            report_names = set(frappe.get_all("Report", filters={"module": ["in", modules], "disabled": 0}, pluck="name") or []) if modules else set()
            views = validated_pack.get("customViews") or []
            report_names.update(src["report_name"] for v in views if "layout" not in v
                                for src in v["sources"] if src["kind"] == "report")
            for rname in sorted(report_names):
                frappe.set_user(smoke_user)
                _try_report(frappe, query_report, rname, {"company": company})

            for view in views:
                if "layout" not in view:
                    routes.add(view["route_path"])
                else:
                    _try_page(frappe, query_report, view, company, smoke_user)
                    report_names.update(src["report_name"] for src in view["sources"] if src["kind"] == "report")

            www_ext = app_path / "www/ext"
            if www_ext.is_dir():
                for html_file in sorted(www_ext.rglob("*.html")):
                    rel = html_file.relative_to(app_path / "www").with_suffix("").as_posix()
                    routes.add("/" + (rel[: -len("/index")] if rel.endswith("/index") else rel))

            inline_script_re = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>", re.I)
            for route in sorted(routes):
                frappe.set_user(smoke_user)
                set_request(method="GET", path=route)
                renderer = TemplatePage(path=route.lstrip("/"))
                if not renderer.can_render():
                    raise RuntimeError(f"extension route {route} has no renderable template under www/ext/")
                renderer.set_pymodule()
                if not renderer.pymodule_name or getattr(frappe.get_module(renderer.pymodule_name), "no_cache", 0) not in (1, True):
                    raise RuntimeError(f"extension route {route} requires underscore controller with no_cache = 1")
                resp = renderer.render()
                html = resp.get_data(as_text=True)
                if getattr(resp, "status_code", 200) != 200 or "/app/" not in html or inline_script_re.search(html):
                    raise RuntimeError(f"extension route {route} failed HTTP 200, /app/ back-link, or strict CSP check")
                frappe.set_user("Guest")
                set_request(method="GET", path=route)
                try:
                    TemplatePage(path=route.lstrip("/")).render()
                except frappe.PermissionError:
                    pass
                else:
                    raise RuntimeError(f"extension route {route} did not enforce PermissionError against Guest")

        frappe.set_user("Administrator")
        if not frappe.db.exists("Company", company):
            raise RuntimeError("rehearsal company missing after migration")
        if frappe.conf.get("server_script_enabled") or frappe.db.exists("Server Script", {"disabled": 0}):
            raise RuntimeError("Server Script must remain disabled during custom pack smoke test")
        _, post_schema = _query_schema(frappe)
        return {
            "status": "ok",
            "site": site,
            "tested_reports": sorted(report_names),
            "tested_routes": sorted(routes),
            "custom_doctypes": sorted(custom_doctypes),
            "pre_schema": prep_info["pre_schema"],
            "post_schema": post_schema,
            "schema_changed": bool(post_schema != prep_info["pre_schema"] or custom_doctypes),
        }
    finally:
        frappe.destroy()


def main() -> int:
    spec = json.loads(sys.stdin.read())
    action = spec.get("action")
    if action == "verify_worker_access":
        result = service_accounts(spec, provision=False)
    elif action == "evidence":
        result = evidence(spec)
    elif action == "schema_digest":
        result = schema_digest(spec)
    elif action == "new_target":
        create_site_in_process(spec["site"], spec["db_root_password"], secrets.token_urlsafe(48))
        result = {"status": "ok"}
    elif action == "recover":
        result = recover(spec)
    elif action in ("ai_access_issue", "ai_access_revoke", "ai_access_status"):
        result = manage_ai_access(spec)
    elif action == "set_profile":
        result = update_profile_pack(spec)
    elif action == "duty_alert":
        result = raise_duty_alert(spec)
    elif action == "pre_custom_apply_check":
        result = pre_custom_apply_check(spec)
    elif action == "export_custom_schema":
        result = export_custom_schema(spec)
    elif action == "apply_custom_pack":
        result = apply_custom_pack(spec)
    elif action == "detach_custom_pack":
        result = detach_custom_pack(spec)
    elif action == "smoke_test_custom_pack":
        result = smoke_test_custom_pack(spec)
    elif action == "smoke_test_base_migration":
        result = smoke_test_custom_pack({**spec, "require_customer_pack": False})
    elif action == "migrate_site_closed":
        result = migrate_site_closed(spec)
    elif action == "verify_closed_pre_traffic":
        result = verify_closed_pre_traffic(spec)
    elif action in ("ensure_readonly_db_user", "provision", "rekey"):
        result = ensure_readonly_db_user(spec["site"], spec.get("db_root_password") or "", spec.get("ro_password") or "")
        if action != "ensure_readonly_db_user":
            result.update(service_accounts(spec, provision=True))
    elif action is None:
        result = bootstrap_site(spec)
    else:
        raise ValueError("unknown maintenance operation")
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
