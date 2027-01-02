"""Gate-B 动态脱敏扫描与自动打码共用模块（供公开议题门禁、公开导出检查与一键故障诊断包共用）。

规则与公开议题脱敏门禁共用同一套口径：
- 往来方与公司名：法人后缀词、私有层代码中出现的公司名与简称、检查当刻从账本只读拉取的客户/供应商/员工全名与简称（仅内存比对、用完即丢，名单不进任何仓）；
- 金额、单号、十位以上长数字、手机号、邮箱、8 个汉字以上的引号原话；
- 故障诊断包额外拦截密钥/令牌特征，并在序列化后二次复扫确认 0 命中才放行。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Iterable, Mapping
import urllib.error
import urllib.parse
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[4]
SUFFIX = r"(?:股份有限公司|有限责任公司|有限公司|股份公司|集团有限公司)"
# 只认法人名：前面至少 4 个字，不含标点和“的、在、与”这类虚词。
COMPANY = re.compile(r"(?<![\u4e00-\u9fffA-Za-z])[\u4e00-\u9fffA-Za-z]{4,16}?" + SUFFIX)
GENERIC_PREFIX = re.compile(r"^(?:实业|技术|科技|晶体|贸易|股份|光电科技|光电技术)$")
PLACE = re.compile(
    r"^(?:[一-鿿]{2}(?:省|市|区|县))*(?:北京|上海|天津|重庆|福州|厦门|泉州|济南|淄博|青岛|烟台|深圳|广州|杭州|苏州|南京|武汉|成都|西安|"
    r"山东|福建|江苏|浙江|广东|湖北|四川|河南|河北|安徽|江西|湖南|陕西|辽宁|吉林|黑龙江|云南|贵州|广西)?"
)
INDUSTRY = re.compile(
    r"(?:节能材料|新材料|建筑材料|金属材料|耐火材料|光电科技|光电技术|光学科技|电子科技|信息科技|"
    r"网络科技|智能科技|机电设备|机械设备|光学玻璃|光电仪器|激光科技|精密光学|精密机械|"
    r"光电|光学|晶体|贵金属|金属|电子|科技|实业|技术|材料|化工|贸易|商贸|物流|仪器|设备|机电|"
    r"能源|环保|包装|印刷|玻璃|陶瓷|激光|自动化|工程|咨询|服务|软件|建材|五金|电器|塑料|橡胶|医药|医疗|商行|经营部|厂)+$"
)
_ERP_CODE_RE = re.compile(r"^[A-Z]{2,5}-[A-Z0-9-]+$")
_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")
_KEYCHAIN_SERVICE_RE = re.compile(r"find-generic-password\s+[^\n]*?-s\s+['\"]?([A-Za-z0-9._-]+)['\"]?")
# 仅过滤从公司名截短后退化成通用行业词/常见中文词的简称，不影响完整法人名匹配；
# 另有全国性公共平台/承运商/公用事业名，可能出现在通用代码、税票类型或界面占位示例里。
_GENERIC_DERIVED_STOPWORDS: frozenset[str] = frozenset({
    "航空", "铁路", "电力", "电网", "快递", "速运", "物流", "贸易", "商贸", "科技", "电子",
    "光电", "光学", "材料", "节能", "化工", "机电", "设备", "仪器", "能源", "环保", "软件",
    "信息", "网络", "金融", "银行", "保险", "电信", "移动", "联通", "出行", "餐饮", "酒店",
    "物业", "医药", "医疗", "包装", "印刷", "建筑", "工程", "咨询", "服务", "实业", "集团",
    "控股", "投资", "汽车", "钢铁", "金属", "塑料", "纺织", "食品", "商行", "商店", "超市",
    "中心", "公司", "研究院", "研究所", "大学", "学院", "医院",
    "不一样", "一样", "不同", "相同", "和为", "之和", "合计", "小计", "总计", "明细", "汇总",
    "全部", "默认", "通用", "标准", "正式", "其他", "其它", "唯一", "统一", "自动", "手动",
    "系统", "平台", "管理", "业务", "生产", "采购", "销售", "库存", "财务", "考勤", "办公",
    "人事", "行政", "开发", "测试", "运维", "安全", "数据", "客户", "供应商", "员工", "部门",
    "仓库", "货品", "单据", "发票", "税票", "合同", "订单", "付款", "收款", "对账", "结算", "报销",
})
_PUBLIC_PLATFORM_TERMS: frozenset[str] = frozenset({
    "滴滴出行", "滴滴", "顺丰速运", "顺丰", "国家电网", "中国移动", "中国联通", "中国电信",
    "中国邮政", "中国铁路", "微信", "支付宝", "高德", "美团", "京东", "淘宝", "腾讯", "阿里", "华为", "苹果",
})
PATTERNS: dict[str, re.Pattern[str]] = {
    "金额": re.compile(r"[¥￥]\s*\d|\d[\d,]*(?:\.\d+)?\s*(?:万元|元|块钱)"),
    "单号": re.compile(r"\b[A-Z]{2,}(?:-[A-Z]+)*-\d{2,}(?:-\d+)*\b|\b\d{10,}\b"),
    "手机号": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "邮箱": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "原话": re.compile(r"[“「\"]([^”」\"]*[一-鿿][^”」\"]*)[”」\"]"),
}
SESSION_COOKIE_PATTERN = re.compile(r"(?i)\bsid\s*=\s*[\"']?(?!None\b|null\b|false\b|true\b)[A-Za-z0-9._~+%/-]{6,}")
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\btoken\s+[A-Za-z0-9:._~+/=-]{8,}"),
    re.compile(r"(?i)(?:api[_-]?key|api[_-]?secret|password|secret[_-]?key)\s*[:=]\s*[\"']?[^\s\"',}]{4,}"),
    re.compile(r"https?://[^/\s:@]+:[^/\s@]+@"),
    SESSION_COOKIE_PATTERN,
)
_HAN_RE = re.compile(r"[一-鿿]")


def _private_roots(repo_root: Path | None = None) -> list[Path]:
    base = repo_root or REPO_ROOT
    roots = [path for path in (base / "backend/modules/customer").glob("*") if path.is_dir() and not path.name.startswith("_")]
    roots += [path for path in (base / "erpnext_apps").glob("bizhub_*") if path.is_dir() and path.name != "bizhub_erp"]
    return roots


def _valid_term(term: str, *, is_derived_short: bool = False) -> bool:
    cleaned = term.strip()
    if not cleaned or _ERP_CODE_RE.fullmatch(cleaned) or cleaned.isdigit():
        return False
    if cleaned in _PUBLIC_PLATFORM_TERMS:
        return False
    if is_derived_short and cleaned in _GENERIC_DERIVED_STOPWORDS:
        return False
    has_han = bool(_HAN_RE.search(cleaned))
    if has_han:
        return len(cleaned) >= 2
    return len(cleaned) >= 4


def derive_name_variants(raw: str) -> tuple[set[str], set[str]]:
    """从一条客户/供应商/员工名称或别名派生 ``(原名集合, 截短简称集合)``，过滤易误报的通用行业词与常见短词。"""
    exact: set[str] = set()
    short_terms: set[str] = set()
    text = str(raw or "").strip()
    if not text or _ERP_CODE_RE.fullmatch(text):
        return exact, short_terms

    parts = [text]
    no_paren = _PAREN_RE.sub("", text).strip()
    if no_paren and no_paren != text:
        parts.append(no_paren)
    for part in list(parts):
        if "/" in part:
            parts.extend(piece.strip() for piece in part.split("/") if piece.strip())

    for part in parts:
        if _valid_term(part, is_derived_short=False):
            exact.add(part)
        stem = re.sub(SUFFIX + "$", "", part).strip()
        if stem != part and _valid_term(stem, is_derived_short=True):
            short_terms.add(stem)
        no_place = PLACE.sub("", stem).strip()
        if no_place != stem and _valid_term(no_place, is_derived_short=True):
            short_terms.add(no_place)
        stripped = INDUSTRY.sub("", no_place).strip()
        if stripped != no_place and _valid_term(stripped, is_derived_short=True):
            short_terms.add(stripped)
        if no_place != stem and stripped and stripped != no_place:
            place_prefix = stem[: len(stem) - len(no_place)]
            combined = f"{place_prefix}{stripped}"
            if place_prefix and len(combined) >= 3 and _valid_term(combined, is_derived_short=True):
                short_terms.add(combined)

    short_terms -= exact
    return exact, short_terms


def resolve_ledger_credentials(repo_root: Path | None = None) -> tuple[str, str] | None:
    """只读解析账本地址与只读令牌（环境变量优先，其次本机 ``.mcp.json`` 与钥匙串；不落盘、不写进仓库）。"""
    base_url = (
        os.environ.get("BIZHUB_PUBLIC_SCRUB_ERPNEXT_URL")
        or os.environ.get("ERPNEXT_BASE_URL")
        or ""
    ).strip().rstrip("/")
    token = (
        os.environ.get("BIZHUB_PUBLIC_SCRUB_ERPNEXT_TOKEN")
        or os.environ.get("ERPNEXT_READONLY_TOKEN")
        or ""
    ).strip()
    if not token:
        api_key = os.environ.get("ERPNEXT_API_KEY", "").strip()
        api_secret = os.environ.get("ERPNEXT_API_SECRET", "").strip()
        if api_key and api_secret:
            token = f"{api_key}:{api_secret}"

    keychain_service = os.environ.get("BIZHUB_PUBLIC_SCRUB_KEYCHAIN_SERVICE", "").strip()
    mcp_path = (repo_root or REPO_ROOT) / ".mcp.json"
    if (not base_url or not token) and mcp_path.is_file():
        try:
            mcp_cfg = json.loads(mcp_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            mcp_cfg = {}
        erp_cfg = ((mcp_cfg.get("mcpServers") or {}).get("erpnext") or {}) if isinstance(mcp_cfg, Mapping) else {}
        if not base_url:
            mcp_url = str(erp_cfg.get("url") or "").strip()
            if mcp_url:
                base_url = re.sub(r"/api/v2/mcp/?$", "", mcp_url).rstrip("/")
        if not token and not keychain_service:
            helper = str(erp_cfg.get("headersHelper") or erp_cfg.get("http_headers_helper") or "")
            match = _KEYCHAIN_SERVICE_RE.search(helper)
            if match:
                keychain_service = match.group(1)

    if not token and keychain_service and sys.platform == "darwin" and os.environ.get("CI") != "true":
        try:
            proc = subprocess.run(
                ["security", "find-generic-password", "-s", keychain_service, "-w"],
                check=False,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0:
                token = proc.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            token = ""

    if base_url and token:
        return base_url, token
    return None


def _erpnext_get_list(
    base_url: str,
    token: str,
    doctype: str,
    fields: list[str],
    *,
    filters: list[list[Any]] | None = None,
    parent: str | None = None,
    timeout: int = 30,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "doctype": doctype,
        "fields": json.dumps(fields, ensure_ascii=False),
        "limit_page_length": 0,
    }
    if filters:
        params["filters"] = json.dumps(filters, ensure_ascii=False)
    if parent:
        params["parent"] = parent
    url = f"{base_url}/api/method/frappe.client.get_list?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"Authorization": f"token {token}"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    rows = payload.get("message")
    return rows if isinstance(rows, list) else []


def ledger_private_terms(
    *,
    repo_root: Path | None = None,
    erp_url: str | None = None,
    token: str | None = None,
    required: bool = False,
) -> tuple[set[str], set[str]]:
    """检查当刻从账本只读拉取客户、供应商、员工的全名、已登记别名与派生简称，仅放内存、用完即丢。"""
    resolved_url = (erp_url or "").strip().rstrip("/")
    resolved_token = (token or "").strip()
    if not (resolved_url and resolved_token):
        creds = resolve_ledger_credentials(repo_root)
        if creds is None:
            if required:
                raise RuntimeError("未找到只读账本连接凭据（环境变量或 .mcp.json 钥匙串），拒绝在无真名名单下放行")
            return set(), set()
        resolved_url, resolved_token = creds

    exact_terms: set[str] = set()
    short_terms: set[str] = set()
    try:
        for doctype, name_field in (
            ("Customer", "customer_name"),
            ("Supplier", "supplier_name"),
            ("Employee", "employee_name"),
        ):
            for row in _erpnext_get_list(resolved_url, resolved_token, doctype, ["name", name_field]):
                for raw in (row.get("name"), row.get(name_field)):
                    e, s = derive_name_variants(str(raw or ""))
                    exact_terms |= e
                    short_terms |= s
        for parent in ("Customer", "Supplier"):
            for row in _erpnext_get_list(
                resolved_url,
                resolved_token,
                "BizHub Alias",
                ["alias"],
                filters=[["parenttype", "=", parent]],
                parent=parent,
            ):
                e, s = derive_name_variants(str(row.get("alias") or ""))
                exact_terms |= e
                short_terms |= s
    except (OSError, ValueError, urllib.error.URLError) as exc:
        if required:
            raise RuntimeError(f"只读拉取账本真名名单失败：{exc}") from exc
        return set(), set()

    short_terms -= exact_terms
    return exact_terms, short_terms


def compile_term_pattern(terms: Iterable[str]) -> re.Pattern[str] | None:
    cleaned = sorted({term for term in terms if len(term) >= 2}, key=len, reverse=True)
    if not cleaned:
        return None
    return re.compile("|".join(re.escape(term) for term in cleaned))


def private_terms(
    repo_root: Path | None = None,
    *,
    include_ledger: bool = False,
    require_ledger: bool = False,
) -> set[str]:
    """各企业私有层代码里的公司名/简称；开启 ``include_ledger`` 时叠加当刻从账本只读拉取的客户/供应商/员工名单。"""
    terms: set[str] = set()
    for root in _private_roots(repo_root):
        for path in root.rglob("*"):
            if path.suffix not in {".py", ".json", ".md", ".yaml", ".yml", ".txt"} or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for name in COMPANY.findall(text):
                stem = re.sub(SUFFIX + "$", "", name)
                if GENERIC_PREFIX.match(stem) or re.search(r"[的在与和或及把按]", stem):
                    continue
                exact, short = derive_name_variants(name)
                terms |= exact | short
    if include_ledger or require_ledger:
        exact, short = ledger_private_terms(repo_root=repo_root, required=require_ledger)
        terms |= exact | short
    return {term for term in terms if len(term) >= 2}


def findings(text: str, terms: set[str] | None = None, *, include_secrets: bool = True) -> list[str]:
    """Gate-B 敏感词扫描：强制扫描密钥与会话凭证，检出只报敏感类别名、不回显敏感原文片段。"""
    _ = include_secrets
    hits: list[str] = []
    active_terms = terms if terms is not None else private_terms()
    for term in sorted(active_terms, key=len, reverse=True):
        if term in text:
            hits.append("私有词")
            break
    if COMPANY.search(text):
        hits.append("公司名")
    for label, pattern in PATTERNS.items():
        for match in pattern.finditer(text):
            if label == "原话" and len(_HAN_RE.findall(match.group(1))) < 8:
                continue
            hits.append(label)
            break
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            hits.append("会话凭证" if pattern is SESSION_COOKIE_PATTERN else "密钥")
    return list(dict.fromkeys(hits))


def redact_text(
    text: str,
    terms: set[str] | None = None,
    *,
    strip_long_han: bool = False,
) -> tuple[str, int]:
    """对单段文本执行 Gate-B 敏感词与密钥自动打码，返回 ``(脱敏文本, 打码次数)``。"""
    value = str(text or "")
    if not value:
        return value, 0
    redacted = 0

    for pattern in SECRET_PATTERNS:
        value, n = pattern.subn("[REDACTED_SECRET]", value)
        redacted += n

    active_terms = terms if terms is not None else private_terms()
    for term in sorted(active_terms, key=len, reverse=True):
        if term in value:
            count = value.count(term)
            value = value.replace(term, "[REDACTED_PRIVATE]")
            redacted += count

    value, n = COMPANY.subn("[REDACTED_COMPANY]", value)
    redacted += n

    for label, token in (("金额", "[REDACTED_AMOUNT]"), ("单号", "[REDACTED_REF]"),
                         ("手机号", "[REDACTED_PHONE]"), ("邮箱", "[REDACTED_EMAIL]")):
        value, n = PATTERNS[label].subn(token, value)
        redacted += n

    def _mask_quote(match: re.Match[str]) -> str:
        nonlocal redacted
        if len(_HAN_RE.findall(match.group(1))) >= 8:
            redacted += 1
            return "[REDACTED_QUOTE]"
        return match.group(0)

    value = PATTERNS["原话"].sub(_mask_quote, value)
    if strip_long_han and len(_HAN_RE.findall(value)) >= 8:
        redacted += 1
        return "[REDACTED_TEXT]", redacted
    return value, redacted


def _scrub_value(value: Any, terms: set[str]) -> tuple[Any, int]:
    if isinstance(value, str):
        return redact_text(value, terms=terms, strip_long_han=True)
    if isinstance(value, bool) or value is None:
        return value, 0
    if isinstance(value, int):
        # 10 位以上长整数会被 Gate-B 单号规则命中，转打码占位。
        if abs(value) >= 1_000_000_000:
            return "[REDACTED_REF]", 1
        return value, 0
    if isinstance(value, float):
        return value, 0
    if isinstance(value, list):
        out: list[Any] = []
        total = 0
        for item in value:
            clean, count = _scrub_value(item, terms)
            out.append(clean)
            total += count
        return out, total
    if isinstance(value, Mapping):
        out_map: dict[str, Any] = {}
        total = 0
        for raw_key, item in value.items():
            clean_key, key_count = redact_text(str(raw_key), terms=terms, strip_long_han=True)
            clean_val, val_count = _scrub_value(item, terms)
            out_map[clean_key] = clean_val
            total += key_count + val_count
        return out_map, total
    return redact_text(str(value), terms=terms, strip_long_han=True)


def scrub_support_bundle(
    payload: Mapping[str, Any],
    *,
    terms: set[str] | None = None,
) -> tuple[dict[str, Any], list[str], int]:
    """对故障诊断包做递归脱敏并二次复扫 Gate-B（含密钥），确保最终 JSON 零敏感词命中。"""
    active_terms = terms if terms is not None else private_terms()
    scrubbed, redacted_count = _scrub_value(dict(payload), active_terms)
    assert isinstance(scrubbed, dict)

    serialized = json.dumps(scrubbed, ensure_ascii=False, indent=2)
    remaining = findings(serialized, terms=active_terms, include_secrets=True)
    if remaining:
        # 二次兜底：若字段组合或边界字符仍触发任何命中，对整份文本二次打码再复扫确认零命中。
        for term in sorted(active_terms, key=len, reverse=True):
            if term in serialized:
                serialized = serialized.replace(term, "[REDACTED_PRIVATE]")
                redacted_count += 1
        for pattern in SECRET_PATTERNS:
            serialized, n = pattern.subn("[REDACTED_SECRET]", serialized)
            redacted_count += n
        serialized, n = COMPANY.subn("[REDACTED_COMPANY]", serialized)
        redacted_count += n
        for label, token in (("金额", "[REDACTED_AMOUNT]"), ("单号", "[REDACTED_REF]"),
                             ("手机号", "[REDACTED_PHONE]"), ("邮箱", "[REDACTED_EMAIL]")):
            serialized, n = PATTERNS[label].subn(token, serialized)
            redacted_count += n
        scrubbed = json.loads(serialized)
        remaining = findings(json.dumps(scrubbed, ensure_ascii=False, indent=2), terms=active_terms, include_secrets=True)

    return scrubbed, remaining, redacted_count
