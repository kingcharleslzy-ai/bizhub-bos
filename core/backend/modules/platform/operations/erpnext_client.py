"""ERPNext 各业务共用的标准连接、错误分类和来源键。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import random
import re
from urllib.parse import unquote, urlencode
import weakref
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any, Mapping

import httpx


_SITE_WRITE_REVISIONS: dict[tuple[str, str], object] = {}
_TRANSIENT_STATUS = frozenset({408, 429})
_DOCUMENT_LABELS = {
    "Production Run": "生产轮次",
    "Processing Task": "加工任务",
    "Workstation": "工作站",
    "Stock Entry": "库存单",
    "Stock Reconciliation": "盘点单",
    "Delivery Note": "销售发货单",
    "Sales Order": "销售订单",
    "Sales Invoice": "销售单",  # 页面和报错都叫销售单；“发票”只指真增值税发票（所有者）
    "Purchase Receipt": "采购收货单",
    "Purchase Order": "采购订单",
    "Purchase Invoice": "采购应付单",
    "Payment Entry": "收付款单",
    "VAT Invoice": "增值税发票",
    "Comment": "单据理由",
    # 查账时常碰到的 ERPNext 自带单据（手机问答“查了什么”那一行用；通用说法，不含企业名词）。
    "Bin": "库存结存",
    "Item": "货品",
    "Item Group": "货品分组",
    "Item Price": "货品价格",
    "Journal Entry": "日记账凭证",
    "Warehouse": "仓库",
    "Stock Ledger Entry": "库存流水",
    "Batch": "批次",
    "Customer": "客户",
    "Supplier": "供应商",
    "ToDo": "待办",
    "Communication": "往来记录",
    "Subcontracting Order": "委外订单",
    "Subcontracting Receipt": "委外收货",
    "Shipment": "运单",
}


def document_label(doctype: str) -> str:
    """ERPNext 单据类型的中文说法；没登记的照原名。"""

    return _DOCUMENT_LABELS.get(doctype, doctype)
_NATIVE_DOCUMENT_WRITES = frozenset({
    "frappe.client.save", "frappe.client.submit", "frappe.client.cancel", "frappe.client.rename_doc",
})
_METHOD_WRITE_TARGETS = {
    "bizhub_erp.files": "附件分类",
    "bizhub_erp.sales_money": "销售单据",
    "bizhub_erp.procurement_money": "采购单据",
    "bizhub_erp.subcontracting": "委外单据",
    "bizhub_erp.ledger_apply": "批量单据",
}


class _LedgerBusy(RuntimeError):
    # 写口会把“未配置账本”转成业务问题。抢锁失败必须原样交队列重试。
    category = "external_ledger_unavailable"
    retryable = True


class LedgerUnavailable(RuntimeError):
    """账本没配置或连不上：写不进去，调用方原样报出来，不当成功。

    读单按“外部账本暂时连不上”这一类等它恢复后自动接着办（和模型暂时出错同一套重试）。"""

    category = "external_ledger_unavailable"
    retryable = True


# 哪个助手在调 ERPNext：读单员工、总监各用自己的账号（11-26 第 4 件建的），没标的（页面）照旧用原来那把。
# “是哪个助手”由内核的当前助手标记给（读单处理一窗、总监跑读数工具时设）。
_AGENT_TOKENS = {
    "reader_agent": ("erpnext_reader_agent_api_token", "ERPNEXT_READER_AGENT_API_TOKEN", "读单"),
    "director_agent": ("erpnext_director_agent_api_token", "ERPNEXT_DIRECTOR_AGENT_API_TOKEN", "总监"),
}


class AgentLedgerKeyMissing(RuntimeError):
    """读单、总监的钥匙没配：照“账本暂时连不上”重试，但故意不是 ``LedgerUnavailable``——
    好几处把 ``LedgerUnavailable`` 当“这套部署没配 ERPNext、走老库”，钥匙没配绝不能被当成那种情况悄悄写老库。"""

    category = "external_ledger_unavailable"
    retryable = True


def _person_headers() -> dict[str, str] | None:
    """替网页上的人办事时，这个人自己的 ERPNext 凭证；没有人在点、或标了当前助手的回 None（用程序或助手的钥匙）。

    为什么：看得到什么、改得了什么由 ERPNext 按本人权限判，不借服务身份、不提权（所有者 12-12 首日真机：借程序钥匙时
    要你办、早报、规则地图读不到，三处接口 500）。企业站原来借后台那把，“没有权限”这类毛病自己天天用却看不见，
    12-26 并成同一条（#5046）。程序自己的记录不跟人走，见 ``ErpClient.for_platform_records``。"""
    from backend.kernel.runtime.public import current_acting_agent

    if current_acting_agent():
        return None
    from backend.routers.auth import current_person_erpnext_headers

    return current_person_erpnext_headers()


def erpnext_token(default: str | None = None) -> str:
    """当前助手的 ERPNext 钥匙。读单、总监的钥匙没配就报错，不退回去用值班台那把。

    没标助手时用 ``default``（销售应收另配了一把），不给就用原来那把。"""
    from backend.config import settings

    from backend.kernel.runtime.public import current_acting_agent

    identity = current_acting_agent()
    # 值班台单独配了账号就用它自己的：改了账，时间线上要看得出是值班台改的，不和读单记的混在一起（#4823）。
    # 没单独配的站点照旧用原来那把，所以不放进上面“没配就报错”的表。
    if identity == "duty_desk" and (own := settings.erpnext_duty_task_api_token.strip()):
        return own
    if identity not in _AGENT_TOKENS:
        return str(settings.erpnext_api_token if default is None else default).strip()
    field, env, label = _AGENT_TOKENS[identity]
    token = str(getattr(settings, field) or "").strip()
    if not token:
        raise AgentLedgerKeyMissing(f"ERPNext {label}账号的钥匙没配置：{env}")
    return token


class PrivateNoteOwnershipError(ValueError):
    pass


class LedgerError(RuntimeError):
    """它那边拒绝了这次写入（校验、权限、状态）：重试也一样，转人处理。"""

    category = "external_ledger_rejected"
    retryable = False

    def __init__(self, *args: object, status_code: int | None = None) -> None:
        super().__init__(*args)
        self.status_code = status_code


class LedgerCancellationPermissionDenied(LedgerError):
    """ERPNext returned 403 for an atomic batch that includes a cancellation."""


class LedgerBusinessRuleRejected(LedgerError):
    """扩展包业务规则拒绝写入（回话带单据、工序和原因），按业务待核转值班台，不当技术错误。"""

    risk_code = "owner_lifecycle_conflict"


class LedgerFutureNegative(LedgerError):
    """补记（倒填）的这一笔会让后面某个时点结存变负——后面已经有单子把货用掉了。按 ERPNext 原生报错认（报错里带
    “某日某时、被哪张单”），不是“等入库就好”，交值班台人工办（总管 11-18）；“现在就不够”的照旧是 ``LedgerStockShortage``。"""


class LedgerStockShortage(RuntimeError):
    """数量暂缺，走现有读单等待队列；入库唤醒，等待窗口到点（见 source_journal 的等库存规则）转值班台。

    故意不继承 ``LedgerUnavailable``（同 ``AgentLedgerKeyMissing``）：
    发货、采购、退货、贵金属、库存适配等多处业务写口会捕获 ``LedgerUnavailable`` 转成失败字典或业务错，
    导致读单共用预览入口误判成不可重试的 ``owner_preview_unclassified_error``（#4072）。
    独立继承 ``RuntimeError`` 后，缺货异常在所有共用/定制写口原样透传，保留
    ``category="external_inventory_shortage"``、``retryable=True`` 与 ``detail["inventory_keys"]`` 走等入库重试链。"""

    category = "external_inventory_shortage"
    retryable = True


class LedgerQuestion(RuntimeError):
    """账本说这件像是记过，停下来问人的那一句（``recorded_question``）；读单共用的写入口接住，变成待审卡上的问题。
    和 ``LedgerStockShortage`` 一样独立继承：各写口会把 ``LedgerError`` 收成一句失败，两边的数和能点的答法就丢了（#5224）。"""

    code, risk_code = "message_stock_recorded", "formal_relation_ambiguous"

    def __init__(self, seen: dict[str, Any], **content: Any):
        super().__init__(seen["fact"] + seen["then"])
        self.observed_value = recorded_question(seen, **content)


# 建连接单独只等 5 秒（httpx 官方默认值），没建起来由它自带的 retries 换一条新连接再试一次：这时请求还没送出去，不会记两次。
# 等账本回话照旧给足。为什么：12-22 到 12-29 后台有八次一口气开十几条连接、其中一条一直没建起来，跟着整体的 120 秒干等，
# 大屏每次停约七分钟（#5232）。
_TIMEOUT = httpx.Timeout(120, connect=5)
_APPLY_TIMEOUT = httpx.Timeout(600, connect=5)
_STUCK_AT = {"ConnectTimeout": "停在建连接 ", "PoolTimeout": "停在等空位 ", "WriteTimeout": "停在送请求 ", "ReadTimeout": "停在等回话 "}


def _ledger_http(base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=base_url, headers=headers, timeout=_TIMEOUT, trust_env=False,
                             transport=httpx.AsyncHTTPTransport(trust_env=False, retries=1))


_SHARED_HTTP: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[tuple[str, str, str], tuple[httpx.AsyncClient, AsyncGenerator[None, None]]],
] = weakref.WeakKeyDictionary()


def _shared_http(base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    """同一事件循环里同一站点共用一个连接池（每新建一个要装一遍证书，约 60 毫秒；连接也能复用）。

    池子跟着事件循环走：循环结束（``asyncio.run`` 收尾时的 ``shutdown_asyncgens``）就关掉它。不少入口每次调用
    新起一个循环（值班台工具服务、读单读来源等），以前循环结束池子没人关，对端关掉的连接一直挂成 CLOSE-WAIT，
    11-26 12:00 读单进程因此把文件数上限 1,024 用满。长期运行的主循环只在进程退出时关，照旧复用。"""

    pools = _SHARED_HTTP.setdefault(asyncio.get_running_loop(), {})
    key = (base_url, headers.get("Host", ""), headers["Authorization"])
    pool = pools.get(key)
    if pool is not None and not pool[0].is_closed:
        return pool[0]

    client = _ledger_http(base_url, headers)

    async def close_on_loop_shutdown():
        try:
            yield
        finally:
            current = pools.get(key)
            if current is not None and current[0] is client:
                del pools[key]
            await client.aclose()

    cleanup = close_on_loop_shutdown()
    # 在当前循环里推进到第一个 yield：循环由此登记这个异步生成器，收尾时会关它；强引用留在池表里直到那时。
    next(anext(cleanup).__await__(), None)
    pools[key] = (client, cleanup)
    return client


# 本人凭证（通用档案页面请求，见 ``ErpClient.from_settings``）的连接池：同一循环最多留这么多，最久没用的先关。
# 凭证在请求开头核过才会进来，但会话每次登录都换，不设上限池子会越攒越多；和程序钥匙的池子分开，互不挤占。
_PERSON_POOL_LIMIT = 16
_PERSON_HTTP: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, ...], httpx.AsyncClient]] = (
    weakref.WeakKeyDictionary())


def _person_http(base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    pools = _PERSON_HTTP.setdefault(asyncio.get_running_loop(), {})
    key = (base_url, *(f"{name}={headers[name]}" for name in sorted(headers)))
    client = pools.pop(key, None)
    if client is None or client.is_closed:
        while len(pools) >= _PERSON_POOL_LIMIT:
            stale = pools.pop(next(iter(pools)))
            asyncio.ensure_future(stale.aclose())
        client = _ledger_http(base_url, headers)
    pools[key] = client  # 最近用过的排到最后
    return client


_APPLY_PATH = "/api/method/bizhub_erp.ledger_apply.apply"
_PAGE_APPLY_PATH = "/api/method/bizhub_erp.ledger_apply.page_apply"
# 网址里查询串超过这个长度就改用请求正文传条件（常见代理上限约 8KB，留出余量）。
_MAX_QUERY_CHARS = 4000


def clock_text(value: Any) -> str:
    """ERPNext 返回的时刻不补零（如 ``2:34:44``）：统一补成 ``HH:MM:SS``（有小数秒照留），拼日期解析和按字符串排先后都对。"""
    text = str(value or "").strip()
    if not text:
        return text
    main, dot, fraction = text.partition(".")
    parts = main.split(":")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return text
    return ":".join(part.zfill(2) for part in parts) + (dot + fraction if dot else "")


def _clock_rows(rows: Any) -> Any:
    """读回的单据、列表行里的过账时刻统一补零（读 ERPNext 过账时刻只经这一处）。"""
    for row in rows if isinstance(rows, list) else [rows]:
        if isinstance(row, dict) and row.get("posting_time") is not None:
            row["posting_time"] = clock_text(row["posting_time"])
    return rows


# 同一个开关选全量历史站：库存账和主档都按它。
logger = logging.getLogger(__name__)


async def native_history_from(erp: ErpClient) -> str | None:
    """判站：全量历史站返回起点，确认没有这一栏或没设返回 None。

    读不到（没权限、超时、账本一时不通）上抛 ``LedgerUnavailable``，不当没设：当没设就会把全量站当老站，
    老库历史拼进库存页、跳过老来源重交核查（#2851）。读和写都用这一个判法。"""
    try:
        return await erp.native_history_from()
    except LedgerUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - 判站读不到一律停下报错
        raise LedgerUnavailable("库存设置“原生库存账起点”读不到，暂时分不清是不是全量历史站，请稍后重试") from exc


@asynccontextmanager
async def full_history_reader(*, strict=False):
    """Lend the configured client to a read on the full-history site.

    通用版从第一天起账就在账本里、没有老库：不用设“原生库存账起点”（那是整库搬迁才有的开账时刻），读写都直接借出。
    为什么放在这里：原来只有主档那一处放行，消息页的“记成了什么”、待审单核对已有记录照样当成老站读空，
    已经入账的单被说成“没认出要记的业务”（#4795）。"""
    from backend.config import settings

    try:
        erp = ErpClient.from_settings()
    except LedgerUnavailable:
        yield None
        return
    try:
        start = settings.generic_runtime or (
            await erp.native_history_from() if strict else await native_history_from(erp))
        yield erp if start else None
    finally:
        await erp.close()


@asynccontextmanager
async def full_history_writer():
    """写入口判站（严格）：没配 ERPNext 的部署只有老库，借出 None；配了就必须读到开关，
    读不到（没权限、账本不通、值不是日期）一律上抛，不许把全量历史站当正式站去写老库。
    全量历史站借出客户端，正式站借出 None；通用版直接借出（见 ``full_history_reader``）。"""
    from backend.config import settings

    try:
        erp = ErpClient.from_settings()
    except LedgerUnavailable:
        yield None
        return
    try:
        yield erp if settings.generic_runtime or await erp.native_history_from() else None
    finally:
        await erp.close()


async def read_numbered_todos(*, doctype="ToDo", fields, filters, or_filters=None, order_by, live=False):
    try:
        ledger = ErpClient.from_settings()
        try:
            return await ledger.list(doctype, fields=fields, filters=filters, or_filters=or_filters,
                                     order_by=order_by, live=live)
        finally:
            await ledger.close()
    except (LedgerError, LedgerUnavailable):
        return None


async def read_attention_board(reader: ErpClient | None = None) -> dict[str, Any] | None:
    """工作台那张报表 Attention Board 原样读回来（要你处理／值班台在办／异常／关注四栏只在那里算）。
    ``reader`` 不给就用当前登录；给了用给的那把读，由给的人自己关。

    为什么：大屏“需要你看”、早报“要你拿主意”、晚报“新问你／新异常”原来按后台工作队列另算一套分栏，和工作台分法不一样
    （12-19 体检 P1-11；所有者 12-01“三处统一读原生待办同一口径”、12-12 页面取数合同）。读不到回 None，调用方写“没读到”。"""
    try:
        ledger = reader or ErpClient.from_settings()
        try:
            report = await ledger.read_method_get("frappe.desk.query_report.run", report_name="Attention Board",
                                                  filters=json.dumps({}))
        finally:
            if reader is None:
                await ledger.close()
    except (LedgerError, LedgerUnavailable):
        return None
    if not isinstance(report, Mapping) or not isinstance(report.get("result"), list):
        return None
    return {"items": [row for row in report["result"] if isinstance(row, Mapping) and row.get("key")],
            "complete": not report.get("message")}


async def apply_numbered_todo_resolution(action, attribution=""):
    try:
        # 结案、转异常时扩展包会在待办下留一句；署成老板，值班台会当成他答的话去办（#5046）。
        ledger = ErpClient.for_platform_records()
        try:
            actions = [action]
            if attribution:
                from html import escape

                actions.extend({"op": "comment", "doctype": "ToDo", "name": name, "note": escape(attribution, quote=False)}
                               for name in action["expected"])
            await ledger.apply(actions, preview=True)
            await ledger.apply(actions)
        finally:
            await ledger.close()
    except (LedgerError, LedgerUnavailable) as exc:
        raise ValueError("待办未能更新，请刷新后核对") from exc


_NATIVE_HISTORY_FIELD = "bizhub_native_history_from"
_NATIVE_HISTORY_FIELD_PRESENT: dict[str, bool] = {}


class ErpClient:
    """它自带的标准接口（/api/resource、/api/method），按站点名发请求。

    只读范围里（网页查看请求、后台快照重算，见内核 ``read_request_scope``）列表、单张单和报表走进程内的
    账本只读副本（``erpnext_replica``），销售、采购共用；任何写入先让副本作废这一请求、下次读之前先跟上。"""

    def __init__(self, config: Any = None, client: httpx.AsyncClient | None = None, *,
                 base_url: str = "", site: str = "", token: str = ""):
        if config is None:
            config = SimpleNamespace(base_url=base_url, site=site, token=token)
        headers = {"Authorization": f"token {config.token}", "Accept": "application/json"}
        if config.site:
            headers["Host"] = config.site
        self._base_url = str(config.base_url)
        self._site = str(config.site or "")
        self._revision_key = (self._base_url.rstrip("/"), self._site)
        self._shared = client is None
        self._client = client or _shared_http(config.base_url, headers)
        # 只读副本按“谁在读”分开：本人凭证读到的只给同一凭证用，程序钥匙那份照旧共用（见 erpnext_replica）。
        self.replica_identity = ""

    @classmethod
    def from_settings(cls) -> ErpClient:
        from backend.config import settings

        base_url = str(settings.erpnext_base_url or "").strip().rstrip("/")
        site = str(settings.erpnext_site or "").strip()
        person = _person_headers() if base_url else None
        if person:
            return cls._for_person(base_url, site, person)
        token = erpnext_token()
        if not (base_url and token):
            raise LedgerUnavailable("ERPNext 账本没配置：ERPNEXT_BASE_URL／ERPNEXT_API_TOKEN")
        return cls(base_url=base_url, site=site, token=token)

    @classmethod
    def for_books(cls, config: Any) -> ErpClient:
        """销售、采购、库存三本账开连接都走这里：网页上有人在点，就用他本人的账号记，记不记得进由账本按他的权限判；
        没有人在点（读单、后台）照配置里的钥匙。"""
        person = _person_headers()
        return cls._for_person(str(config.base_url), str(config.site or ""), person) if person else cls(config)

    @classmethod
    def for_reader_records(cls) -> ErpClient:
        """读单自己的记录（批次、结论、待审、评论、开关）用的连接。通用版不管谁在页面上看，都用读单账号存取：
        这些是程序要读全的事实（读没读过、答没答过），跟着看的人的权限走会缺一块、重读重记。
        人能不能看这条待办、能不能记这张单，仍用他本人的账号判。企业版照旧用后台那把。"""
        return cls._for_program("reader_agent")

    @classmethod
    def for_platform_records(cls) -> ErpClient:
        """程序自己的记录（流程任务、早报选用、报错登记、值班台的评论）用的连接：企业版不管谁在页面上点，都用后台那把。

        为什么：私人便签只有建它的账号读得到，别人读到的是空，账本不报错；值班台的评论只认值班台账号写的，
        换成点的人写，老板的答复会被当成没说（#5046）。通用版后台那把只核对“这是谁”、读写不了账本，照旧用点的人的。"""
        from backend.kernel.runtime.public import current_acting_agent

        return cls._for_program(current_acting_agent())

    @classmethod
    def _for_program(cls, generic_agent: str | None) -> ErpClient:
        from backend.config import settings
        from backend.kernel.runtime.public import acting_agent, acting_program

        with acting_agent(generic_agent) if settings.generic_runtime else acting_program():
            return cls.from_settings()

    @classmethod
    def for_person(cls, credential: dict[str, str]) -> ErpClient:
        """用网页上这个人本人的登录开连接，写下的就是他本人；不看是哪家公司。"""
        from backend.config import settings

        return cls._for_person(str(settings.erpnext_base_url).strip().rstrip("/"), str(settings.erpnext_site or "").strip(), credential)

    @classmethod
    def _for_person(cls, base_url: str, site: str, credential: dict[str, str]) -> ErpClient:
        headers = {"Accept": "application/json", **credential}
        if site:
            headers["Host"] = site
        client = cls(base_url=base_url, site=site, token="", client=_person_http(base_url, headers))
        client._shared = True  # 池子归 _person_http 管，调用方的 close() 不关它
        client.replica_identity = digest(credential, length=32)
        return client

    async def close(self) -> None:
        if not self._shared:
            await self._client.aclose()

    @property
    def site_identity(self) -> str:
        return digest({"url": self._base_url, "site": self._site})

    @property
    def write_revision(self) -> object | None:
        """本进程同站最近一次已结束、可能落账的写入。"""
        return _SITE_WRITE_REVISIONS.get(self._revision_key)

    async def _write(self, method: str, path: str, **kwargs: Any) -> Any:
        from backend.kernel.runtime.public import current_acting_sources, forget_ledger_round_reads

        from .erpnext_replica import note_write

        note_write(self)
        forget_ledger_round_reads()
        if source := next((ref for ref in current_acting_sources() if ref.startswith(("wechat:", "mail:"))), ""):
            kwargs["headers"] = {"X-BizHub-Source": source}  # 在办哪条消息：账本写进修改记录“因哪张单而改”（document_change.tell_why）
        changed = True
        try:
            response = await self._send(method, path, **kwargs)
            if path == _APPLY_PATH and isinstance(response, dict):
                message = response.get("message")
                if isinstance(message, dict) and message.get("status") in ("preview", "already_done"):
                    changed = False
            return response
        except (LedgerError, LedgerStockShortage):
            changed = False  # 服务明确拒收，事务未提交。
            raise
        finally:
            forget_ledger_round_reads()  # 被拒收也作废：多半是手里的数已经旧了，重试前要现取
            if changed:
                # 成功、超时或取消等待都可能已落账。其他处理在写入期间读到的旧值从这里起失效。
                _SITE_WRITE_REVISIONS[self._revision_key] = object()
                note_write(self)

    def round_memo(self, name: str) -> dict[Any, Any] | None:
        """``ledger_read_round`` 里名叫 ``name`` 的共用备忘，不在里面给 None。
        不同账号看得到的不一样，不能共用；同进程别的单子写过账（write_revision 变了）也重新问。"""
        from backend.kernel.runtime.public import ledger_round_reads

        seen, headers = ledger_round_reads(), self._client.headers
        key = self._revision_key, self.write_revision, headers.get("Authorization"), headers.get("Cookie"), name
        return None if seen is None else seen.setdefault(key, {})

    async def _read(self, method: str, path: str, **kwargs: Any) -> Any:
        """只读的请求：在 ``ledger_read_round`` 里，同一人一模一样的读只问一次，每次交出各自的一份；不在里面照常直接问。
        出错的和空的结果不留，下次照常再问。"""

        if (seen := self.round_memo("reads")) is None:
            return await self._send(method, path, **kwargs)
        key = method, path, json.dumps([kwargs.get("params"), kwargs.get("json")], sort_keys=True, ensure_ascii=False, default=str)
        if key in seen:
            return json.loads(seen[key])
        payload = await self._send(method, path, **kwargs)
        found = isinstance(payload, dict) and (payload.get("data") or payload.get("docs") or payload.get("message"))
        if found and not (found is payload.get("message") and isinstance(found, dict) and [] in found.values()):
            seen[key] = json.dumps(payload)
        return payload

    async def _send(self, method: str, path: str, *, write_target: str = "", binary: bool = False, **kwargs: Any) -> Any:
        unavailable = f"{write_target}暂时写不进 ERPNext" if write_target else "ERPNext 账本暂时不可用"
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            # 读超时等异常本身常不带文字：写明停在哪一步、是哪类错误、哪个请求，免得只看到一句空的“连不上”。
            stuck = _STUCK_AT.get(type(exc).__name__, "")
            raise LedgerUnavailable(f"{unavailable}：{stuck}{type(exc).__name__}（{method} {path}）{exc}") from exc
        if response.status_code >= 400:
            logger.warning("ERPNext 账本没办成：%s %s → %s", method, path, response.status_code)
            try:
                error_type = response.json().get('exc_type')
            except ValueError:
                error_type = None
            # 只把写账方法的锁忙交队列。资源读写仍由调用方重试并核实结果。
            if (path.removeprefix("/api/method/").rpartition(".")[0] in _METHOD_WRITE_TARGETS
                    and error_type in {"QueryTimeoutError", "QueryDeadlockError", "LockTimeoutError"}):
                raise _LedgerBusy("原单正在办理，请稍后重试")
            if error_type in {'NegativeStockError', 'InsufficientStockError', 'BatchNegativeStockError'}:
                raise _stock_refusal(response)
            if response.status_code == 417 and error_type == "BusinessRuleRejected":
                raise LedgerBusinessRuleRejected(_server_message(response))
            if error_type == "OverAllowanceError":
                # 超过原单还能收、发、开票的数（多半已经记过）：停下来给人核对，不当“没读成”重读。
                over = re.search(r"<(?:b|strong)>(-?[\d.,]+?)(?:\.0+)?</", _server_message(response))
                raise LedgerBusinessRuleRejected(
                    f"这次记的比原单还能记的多{f' {over[1]}' if over else ''}，像是已经记过。请核对原单和已记的单。")
        if response.status_code >= 500 or response.status_code in _TRANSIENT_STATUS:
            # 网关错误、它在重启、请求太多：算暂时连不上，等它好了自动重来。504 时它可能其实已办完——
            # 重来时先读它那边的现状、按来源键认回，不会记两次。
            raise LedgerUnavailable(f"{unavailable}：{method} {path} → {response.status_code}{_server_failure(response)}")
        if response.status_code >= 400:
            try:
                error_type = response.json().get('exc_type')
            except ValueError:
                error_type = None
            if "原单或同笔候选已变化，请重新预览" in _server_message(response):
                from backend.modules.platform.agent_runtime.public import BusinessAgentOwnerStateChanged
                raise BusinessAgentOwnerStateChanged("owner_state_changed_after_preview:document")
            if error_type in {'NegativeStockError', 'InsufficientStockError'}:
                raise _stock_refusal(response)
            raise LedgerError(f"{method} {path} → {response.status_code}：{_server_message(response)}",
                              status_code=response.status_code)
        if binary:
            return response.content
        return response.json() if response.content else {}

    @staticmethod
    def _list_params(fields: list[str], filters: list | None, or_filters: list | None, order_by: str | None) -> dict[str, str]:
        params = {"fields": json.dumps(fields), "limit_page_length": "0"}
        if filters:
            params["filters"] = json.dumps(filters)
        if or_filters:
            params["or_filters"] = json.dumps(or_filters)
        if order_by:
            params["order_by"] = order_by
        return params

    async def list(self, doctype: str, *, fields: list[str], filters: list | None = None,
                   or_filters: list | None = None, order_by: str | None = None,
                   live: bool = False, parent: str | None = None,
                   limit_page_length: int | None = None) -> list[dict[str, Any]]:
        from .erpnext_replica import read_list

        if parent:
            # Frappe checks child-list permissions against the parent DocType.
            rows = await self.read_method(
                "frappe.client.get_list", doctype=doctype, parent=parent, fields=fields,
                filters=filters, or_filters=or_filters, order_by=order_by, limit_page_length=limit_page_length or 0,
            )
            if not isinstance(rows, list):
                raise LedgerUnavailable(f"账本返回不完整：{parent}.{doctype} 子表")
            return _clock_rows(rows)
        params = self._list_params(fields, filters, or_filters, order_by)
        if limit_page_length is not None:
            params["limit_page_length"] = str(limit_page_length)
        # 实时列表直接带筛选批量读，省掉在前面查副本的修改水位。
        cached = None if live else await read_list(self, doctype, params, lambda query: self._list_direct(doctype, query))
        return cached if cached is not None else await self._list_direct(doctype, params)

    async def payment_history(self, party: str, *, company: str, paying: bool):
        """查旧款和退货抵款。提问后还可能记进别的款，挂证前也须按同一范围复核（#5281）。"""
        kind, role, bill, word = ("Pay", "Supplier", "Purchase Invoice", "付") if paying else ("Receive", "Customer", "Sales Invoice", "收")
        mine = [["docstatus", "=", 1], ["company", "=", company]]
        paid = await self.list("Payment Entry", live=True, order_by="posting_date desc", filters=[
            *mine, ["payment_type", "=", kind], ["party_type", "=", role], ["party", "=", party]],
            fields=["name", "posting_date", "paid_amount", "unallocated_amount"])
        paid.sort(key=lambda row: not row["unallocated_amount"])
        returned = await self.list(bill, live=True, order_by="posting_date desc", fields=["name", "posting_date", "grand_total"],
                                   filters=[*mine, [role.lower(), "=", party], ["is_return", "=", 1]])
        there = {row["name"]: f"{str(row['posting_date'])[:10]} {word}款 {row['paid_amount']:,.2f} 元" + (
            f"（没用掉 {row['unallocated_amount']:,.2f}）" if row["unallocated_amount"] else "") for row in paid[:8]}
        there |= {row["name"]: f"{str(row['posting_date'])[:10]} 退货 {abs(row['grand_total']):,.2f} 元" for row in returned[:8]}
        return role, word, "Payment Entry" if paid else bill, there

    async def list_pages(self, doctype: str, *, fields: list[str], filters: list, order_by: str,
                         or_filters: list | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """需读齐筛选结果的实时队列，按稳定顺序翻页；指定上限时只取所需条数。"""
        if "name " not in order_by:
            order_by += ", name asc"
        params = self._list_params(fields, filters, or_filters, order_by)
        rows = []
        while True:
            size = min(200, limit - len(rows)) if limit else 200
            params.update(limit_start=str(len(rows)), limit_page_length=str(size))
            page = await self._list_direct(doctype, params)
            rows.extend(page)
            if len(page) < size or (limit and len(rows) >= limit):
                return rows

    async def latest_modification(self, doctype: str) -> str | None:
        rows = await self._list_direct(doctype, {"fields": '["modified"]', "order_by": "modified desc",
                                                 "limit_page_length": "1"})
        return str(rows[0]["modified"]) if rows else None

    async def read_index(self, doctype: str, *, fields: list[str], filters: list | None = None,
                         key: Any, name: str) -> dict[Any, list[dict[str, Any]]] | None:
        """只读范围里：这个查询的结果按 ``key`` 分好组（只读，不许改）；不在只读范围返回 None，调用方照旧逐个问。"""
        from .erpnext_replica import read_index

        params = self._list_params(fields, filters, None, None)
        return await read_index(self, doctype, params, lambda: self._list_direct(doctype, params), key, name)

    async def _list_direct(self, doctype: str, params: dict[str, str]) -> list[dict[str, Any]]:
        if len(urlencode(params)) > _MAX_QUERY_CHARS:
            # 条件里带一长串号码时网址会超出代理上限（414）：改用 ERPNext 自带的列表查询，条件放进请求正文。
            payload = await self._read("POST", "/api/method/frappe.client.get_list", json={"doctype": doctype, **params})
            rows = payload.get("message") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise LedgerUnavailable(f"账本返回不完整：{doctype} 列表")
            return _clock_rows(rows)
        payload = await self._read("GET", f"/api/resource/{doctype}", params=params)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            # 成功却缺内容（如中间代理回了空正文）当失败，不当成“没有这张单”。
            raise LedgerUnavailable(f"账本返回不完整：{doctype} 列表")
        return _clock_rows(payload["data"])

    async def get(self, doctype: str, name: str, *, live: bool = False) -> dict[str, Any]:
        from .erpnext_replica import read_doc

        async def load() -> dict[str, Any]:
            payload = await self._read("GET", f"/api/resource/{doctype}/{name}")
            if not isinstance(payload, dict) or not isinstance(payload.get('data'), dict):
                raise LedgerUnavailable(f'账本返回不完整：{doctype} 单据')
            return _clock_rows(payload['data'])

        if live or name == doctype:
            # 单例（销售设置、库存设置这类，单号就是类型名）没有表，只读副本按列表问改动会报错（#2834 上线 500）：
            # 一律直接问账本，不走副本。
            return await load()
        cached = await read_doc(self, doctype, name, load)
        return cached if cached is not None else await load()

    async def _todo_recipient(self, *, user="", roles=()):
        # 与账本 active_role_recipients 一样只取启用的账号。不能把空角色交给账本，
        # 它会在找不到人时退成不分派，通用值班账号就领不到。
        filters = [["enabled", "=", 1], ["name", "not in", ["Administrator", "Guest"]]]
        if user:
            filters.append(["name", "=", user])
        elif roles:
            filters.append(["Has Role", "role", "in", list(roles)])
        else:
            raise LedgerError("待办没有指定经办人或角色")
        rows = await self.read_method("frappe.client.get_list", doctype="User", fields=["name"],
                                      filters=filters, order_by="name asc", limit_page_length=1)
        if not rows or not rows[0].get("name"):
            raise LedgerError("待办没有可用的经办人，请核对账号和角色")
        return rows[0]["name"]

    @staticmethod
    def _todo_key(key, scope=None):
        # 兼容短编号（范围:对象）和含冒号的业务对象，不按说明猜编号。
        if (not isinstance(key, str) or len(key) > 140 or key.strip() != key
                or not re.fullmatch(r"[\w-]+:[^:\s].*", key) or key.endswith(":")
                or (scope is not None and key.partition(":")[0] != scope)):
            raise LedgerError("待办须有可追溯的范围和业务编号")

    async def _todo_doc(self, doc, *, existing=False):
        from backend.config import settings

        if doc.get("status") in ("Closed", "Cancelled"):
            return doc
        self._todo_key(doc.get("bizhub_todo_key"))
        # 分类只由账本 tag_todo 按编号和企业登记打，避免预填 _user_tags 跳过原生标签关联。
        # 已有分类只随整单保存，不许调用方用新建或清空标签覆盖它。
        if "_user_tags" in doc and (not existing or sum(
                tag.strip() in ("异常", "关注", "待审") for tag in str(doc["_user_tags"] or "").split(",")) != 1):
            raise LedgerError("待办分类由账本按编号统一登记")
        user = str(doc.get("allocated_to") or "").strip()
        if not user:
            user = settings.erpnext_duty_task_user.strip()
        role = settings.erpnext_duty_desk_role.strip()
        recipient = await self._todo_recipient(user=user, roles=[role] if role else [])
        return {**doc, "allocated_to": recipient}

    async def _todo_actions(self, actions):
        prepared, checked = [], set()
        for action in actions:
            op = action.get("op")
            if op == "remind":
                raise LedgerError("未编号提醒不能新建待办，请使用编号待办入口")
            if action.get("doctype") == "ToDo" and op in ("master_insert", "submit", "ensure"):
                action = {**action, "doc": await self._todo_doc(action["doc"])}
            if op == "sync_todos":
                for item in action.get("items") or ():
                    if item.get("status", "Open") != "Open":
                        continue
                    self._todo_key(item.get("key"), action.get("scope"))
                    roles = action.get("roles", action.get("role"))
                    if isinstance(roles, str):
                        roles = [roles]
                    if not roles or any(not isinstance(role, str) or not role.strip() for role in roles):
                        raise LedgerError("待办须指定有效的经办角色")
                    group = tuple(sorted(set(roles)))
                    if group not in checked:
                        await self._todo_recipient(roles=group)
                        checked.add(group)
            prepared.append(action)
        return prepared

    async def insert(self, doctype: str, doc: Mapping[str, Any]) -> dict[str, Any]:
        if doctype == "ToDo":
            doc = await self._todo_doc(doc)
        return (await self._write("POST", f"/api/resource/{doctype}", json=dict(doc),
                                 write_target=_DOCUMENT_LABELS.get(doctype, doctype)))["data"]

    async def update(self, doctype: str, name: str, values: Mapping[str, Any]) -> None:
        if doctype == "ToDo" and (values.get("status") == "Open" or
                                  {"allocated_to", "bizhub_todo_key", "_user_tags"} & values.keys()):
            current = await self.get(doctype, name, live=True)
            # 未提交标签时由原生保存事件按编号打标，旧单的空标签不是本次主动清空。
            current.pop("_user_tags", None)
            checked = await self._todo_doc({**current, **values}, existing=True)
            if checked.get("status") == "Open":
                values = {**values, "allocated_to": checked["allocated_to"]}
        await self._write("PUT", f"/api/resource/{doctype}/{name}", json=dict(values),
                         write_target=_DOCUMENT_LABELS.get(doctype, doctype))

    async def delete(self, doctype: str, name: str) -> None:
        await self._write("DELETE", f"/api/resource/{doctype}/{name}",
                         write_target=_DOCUMENT_LABELS.get(doctype, doctype))

    async def payment_choice(self, body, company, receive):
        where = {"payment_type": "Receive" if receive else "Pay", "party_type": "Customer" if receive else "Supplier", "company": company}
        return await self.read_method("bizhub_erp.same_one.look", payload=json.dumps({
            "doctype": "Payment Entry", "where": where, "redo": bool(body.get("redo")),
            **{k: body.get(k) for k in ("rows", "index", "distinct_from", "prior", "days", "source_key")}}, ensure_ascii=False, default=str))

    async def read_method(self, method: str, **kwargs: Any) -> Any:
        """只读地调一个白名单方法：直接问账本，不走只读副本，也不当写入（不作废副本）。"""
        if method == "bizhub_erp.same_one.look":
            from backend.kernel.runtime.public import current_acting_agent, document_choices
            from copy import deepcopy

            if (choices := document_choices.get()) is not None:
                request = json.loads(kwargs["payload"])
                key = hashlib.sha256(json.dumps([self.site_identity, self.replica_identity, current_acting_agent(), request], sort_keys=True, default=str).encode()).hexdigest()
                if key not in choices:
                    if not isinstance(choices, dict):
                        from backend.modules.platform.agent_runtime.public import BusinessAgentOwnerStateChanged
                        raise BusinessAgentOwnerStateChanged("owner_state_changed_after_preview:document_query")
                    result = (await self._read("POST", f"/api/method/{method}", json=kwargs))["message"]
                    choices[key] = {"request": request, "result": result}
                seen = deepcopy(choices[key]["result"])
                if seen.get("status") == "ask" and len(seen.get("names") or ()) == 1 and seen.get("scope"):
                    seen["check"] = deepcopy(choices[key])
                return seen
        return (await self._read("POST", f"/api/method/{method}", json=kwargs)).get("message")

    async def read_method_get(self, method: str, **params: Any) -> Any:
        """只读地用 GET 调一个白名单方法。带浏览器会话（sid）转问时用它：ERPNext 只核写入类请求的防伪令牌。"""
        return (await self._read("GET", f"/api/method/{method}", params=params or None)).get("message")

    async def lookup_legacy_reference(self, **identity: Any) -> list[dict[str, Any]]:
        """Read the full-migration site's permission-checked native document targets."""
        result = await self.read_method("bizhub_erp.legacy_refs.lookup", **identity)
        if not isinstance(result, dict) or not isinstance(result.get("targets"), list):
            raise LedgerUnavailable("老编号查单没有返回正式单据引用")
        return result["targets"]

    async def doctype_meta(self, doctype: str) -> dict[str, Any]:
        """读单据类型的字段定义（只读，桌面用户可用的那个口，不要求文档类型的读权限）。"""
        return (await self.doctype_meta_bundle(doctype))[0]

    async def doctype_meta_bundle(self, doctype: str) -> list[dict[str, Any]]:
        """单据类型和它各明细表的字段定义（Frappe ``getdoctype`` 原样带回的那一组），本单据排第一。"""
        payload = await self._read("GET", "/api/method/frappe.desk.form.load.getdoctype", params={"doctype": doctype})
        docs = payload.get("docs") if isinstance(payload, dict) else None
        meta = next((doc for doc in docs or [] if isinstance(doc, dict) and doc.get("name") == doctype), None)
        if not isinstance(meta, dict) or not isinstance(meta.get("fields"), list):
            raise LedgerUnavailable(f"账本返回不完整：{doctype} 字段定义")
        return [meta, *(doc for doc in docs if isinstance(doc, dict) and doc is not meta)]

    async def native_history_from(self, *, refresh_field: bool = False) -> Any:
        """直读库存设置并上抛读错。get_single_value 会把空日期时间读成零日期。"""
        from datetime import datetime

        doctype = "Stock Settings"
        key = self.site_identity
        # 只长记“有这一栏”：同一地址换上全量站后，先前记下的“没有”不能一直沿用（#2851）。
        if refresh_field or not _NATIVE_HISTORY_FIELD_PRESENT.get(key):
            meta = await self.doctype_meta(doctype)
            if not any(field.get("fieldname") == _NATIVE_HISTORY_FIELD for field in meta["fields"]):
                return None
            _NATIVE_HISTORY_FIELD_PRESENT[key] = True
        value = await self.read_method(
            "frappe.client.get_single_value", doctype=doctype, field=_NATIVE_HISTORY_FIELD,
        )
        if value is None or value == "":
            return None
        date_text = str(value)
        if date_text.startswith("0000-00-00"):
            # 用可解析的早年日期校验零日期后面可能附带的时间。
            date_text = "0001-01-01" + date_text[10:]
        try:
            parsed = datetime.fromisoformat(date_text)
        except ValueError as exc:
            raise LedgerUnavailable("库存设置“原生库存账起点”读出的值不是日期") from exc
        return None if parsed.year < 1900 else value

    async def document_comments(self, doctype: str, name: str) -> list[str]:
        """Use the native document timeline and its permissions to read comments.

        返回人在时间线上看到的字：时间线按 markdown 排好返回 HTML，这里去掉排版标签（换行标签当换行）再还原转义字符；
        共用写口存评论时已把 markdown 格式字符转义，所以写进去的原文和这里读回的一致。"""
        import re
        from html import unescape

        payload = await self._read("GET", "/api/method/frappe.desk.form.load.get_docinfo",
                                   params={"doctype": doctype, "name": name})
        comments = ((payload or {}).get("docinfo") or {}).get("comments")
        if not isinstance(comments, list):
            raise LedgerUnavailable(f"账本返回不完整：{doctype} 单据时间线")
        return [unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", str(row.get("content") or "")))).strip()
                for row in comments]

    async def _call_method(self, method: str, kwargs: dict[str, Any], *, preview: bool = False) -> Any:
        if method == "bizhub_erp.ledger_apply.apply":
            body = json.loads(kwargs["payload"])
            body["actions"] = await self._todo_actions(body["actions"])
            kwargs = {**kwargs, "payload": json.dumps(body, ensure_ascii=False, default=str)}
        if method in ("frappe.client.insert", "frappe.client.save", "frappe.client.submit"):
            doc = kwargs.get("doc")
            if isinstance(doc, str):
                doc = json.loads(doc)
            if isinstance(doc, Mapping) and doc.get("doctype") == "ToDo":
                existing = method != "frappe.client.insert" and bool(doc.get("name")) and not doc.get("__islocal")
                kwargs = {**kwargs, "doc": await self._todo_doc(doc, existing=existing)}
        read_only = preview or method == "bizhub_erp.procurement_money.purchase_receipt_candidates"
        target = "" if read_only else _METHOD_WRITE_TARGETS.get(method.rpartition(".")[0], "")
        if method in _NATIVE_DOCUMENT_WRITES:
            doc = kwargs.get("doc")
            doctype = kwargs.get("doctype") or (doc.get("doctype", "") if isinstance(doc, Mapping) else "")
            target = _DOCUMENT_LABELS.get(doctype, doctype)
        send = self._send if read_only else self._write
        return (await send("POST", f"/api/method/{method}", json=kwargs, write_target=target)).get("message")

    async def call(self, method: str, *, live: bool = False, **kwargs: Any) -> Any:
        from .erpnext_replica import READ_METHODS, read_report

        if method in READ_METHODS:  # 报表、批号余量这类只读方法：只读范围里走副本，不当写入
            async def read() -> Any:
                return (await self._read("POST", f"/api/method/{method}", json=kwargs)).get("message")

            cached = None if live else await read_report(self, method, kwargs, read)
            return cached if cached is not None else await read()
        if method.startswith(("bizhub_erp.sales_money.", "bizhub_erp.procurement_money.")) and kwargs.get("payload"):
            body = json.loads(kwargs["payload"])
            if not body.get("preview") and "expect" not in body:
                # 无外层确认卡的自动任务和办公原件入账也先试办，原件引用按同一份请求核。
                seen = await self._call_method(method, {"payload": json.dumps({**body, "preview": True})}, preview=True)
                kwargs["payload"] = json.dumps({**body, "expect": (seen or {}).get("expect", "")})
        return await self._call_method(method, kwargs)

    async def cancel(self, doctype: str, name: str) -> None:
        await self.call("frappe.client.cancel", doctype=doctype, name=name)

    async def submit(self, doctype: str, name: str) -> None:
        """提交一张草稿（Frappe 自带 ``frappe.client.submit``，带上它现在的样子，原生照常核“是不是最新”）。"""
        await self.call("frappe.client.submit", doc=await self.get(doctype, name))

    async def save(self, doc: Mapping[str, Any]) -> None:
        """原生保存（``frappe.client.save``）：已提交的单只改“提交后可改”的栏（如增值税发票的分配行）。"""
        await self.call("frappe.client.save", doc=dict(doc))

    async def private_note_state(self, key: str, title: str, change=None) -> dict:
        """读取私有 Note；修改按原生版本保存，竞争时对最新内容重算。"""
        from backend.kernel.runtime.public import is_preview_only

        owner = await self.read_method_get("frappe.auth.get_logged_user")
        filters = [["bizhub_source_key", "=", key]]

        async def read():
            rows = await self.list("Note", fields=["name"], filters=filters, live=True)
            if not rows:
                return {"doctype": "Note", "title": title, "public": 0, "bizhub_source_key": key}
            doc = await self.get("Note", rows[0]["name"], live=True)
            if len(rows) != 1 or doc["public"] or doc["owner"] != owner or doc["bizhub_source_key"] != key:
                raise PrivateNoteOwnershipError("私有笔记来源或所有者不一致")
            return doc

        doc = await read()
        for attempt in range(4):
            state = json.loads(base64.b64decode(doc["content"], validate=True)) if "name" in doc else {}
            if not isinstance(state, dict):
                raise ValueError("私有笔记内容格式不正确")
            if change is None:
                return state
            change(state)
            encoded = base64.b64encode(json.dumps(state, ensure_ascii=False, sort_keys=True,
                                                  separators=(",", ":"), allow_nan=False).encode()).decode()
            if doc.get("content") == encoded or is_preview_only() or ("name" not in doc and not state):
                return state
            doc["content"] = encoded
            try:
                if "name" in doc:
                    await self.save(doc)
                else:
                    await self.insert("Note", doc)
                return state
            except LedgerError:
                if attempt == 3:
                    raise
                await asyncio.sleep(random.uniform(0.01, 0.03) * 2**attempt)
                fresh = await read()
                if fresh.get("modified") == doc.get("modified"):
                    raise
                doc = fresh

    async def read_file_bundle(self, names):
        """Download named Files through Frappe's permission-checked, in-memory ZIP response."""
        return await self._send("GET", "/api/method/frappe.core.api.file.zip_files", binary=True,
                                params={"files": json.dumps(names)})

    async def read_private_file(self, file_url: str) -> bytes | None:
        """只读：按 ERPNext 自带的私有文件下载口（``/private/files/…``，照附件所挂单据的读权限放行）取一份私有附件的内容，
        不落盘；文件不在返回 None。用来核原件指纹。"""
        from urllib.parse import quote

        if not isinstance(file_url, str) or not file_url.startswith("/private/files/"):
            raise ValueError(f"不是私有附件地址：{file_url}")
        path = quote(file_url, safe="/")
        try:
            response = await self._client.get(path, headers={"Accept": "*/*"})
        except httpx.HTTPError as exc:
            raise LedgerUnavailable(f"ERPNext 账本暂时不可用：{type(exc).__name__}（GET {path}）{exc}") from exc
        if response.status_code == 404:
            return None
        if response.status_code >= 500 or response.status_code in _TRANSIENT_STATUS:
            raise LedgerUnavailable(f"ERPNext 账本暂时不可用：GET {path} → {response.status_code}")
        if response.status_code >= 400:
            raise LedgerError(f"GET {path} → {response.status_code}", status_code=response.status_code)
        return response.content

    async def upload_private_file(self, doctype: str, name: str, file_name: str, content: bytes, *,
                                  classify: bool = True) -> str | None:
        from .erpnext_attachments import classify_document_attachments

        response = await self._write(
            "POST", "/api/method/upload_file", data={"doctype": doctype, "docname": name, "is_private": "1"},
            files={"file": (file_name, content)}, write_target=f"{_DOCUMENT_LABELS.get(doctype, doctype)}的原图")
        if classify:
            await classify_document_attachments(self, {doctype: {name}})
        uploaded = response.get("message") if isinstance(response, dict) else None
        return uploaded.get("name") if isinstance(uploaded, dict) else None

    async def apply_production(self, actions: list[dict[str, Any]], *, preview: bool = False,
                               cancellations=()) -> dict[str, Any]:
        """经站内 ``bizhub_erp.ledger_apply.apply`` 同事务原子执行生产轮次与加工任务写账及计划作废。"""
        from .erpnext_attachments import PRODUCTION_DOCUMENTS

        batch: list[dict[str, Any]] = []
        for action in actions:
            if action["doctype"] not in PRODUCTION_DOCUMENTS:
                batch.append(action)
                if action["op"] == "set" and action.get("note"):
                    batch.append({
                        "op": "comment", "doctype": action["doctype"], "name": action["name"], "note": action["note"],
                    })
                continue
            if action["op"] not in {"ensure", "set"}:
                raise LedgerError("无效的生产写入动作")
            item: dict[str, Any] = {
                "op": "production_upsert",
                "mode": action["op"],
                "doctype": action["doctype"],
            }
            for field in (
                "ref", "name", "doc", "values", "expected_modified", "bizhub_source_key", "note", "sources", "today",
            ):
                if field in action and action[field] is not None:
                    item[field] = action[field]
            batch.append(item)
        for cancel in cancellations:
            batch.append({
                "op": "production_cancel_plan",
                "doctype": "Production Run",
                **{k: cancel[k] for k in ("name", "ref", "modified", "reason") if k in cancel},
            })
        if not batch:
            return {
                "status": "already_done", "created": {}, "inserted": [], "set": [], "linked": [], "cancelled": [],
            }
        response = await self.apply(batch, preview=preview)
        docs = response.get("production_documents") or []
        return {
            "status": response["status"],
            "created": dict(response.get("created") or {}),
            "inserted": [row["name"] for row in docs if row.get("inserted")],
            "set": list(response.get("set") or ()),
            "linked": [row["name"] for row in docs if row.get("linked")],
            "cancelled": list(response.get("cancelled") or ()),
        }

    async def production_by_source(self, doctype: str, key: str) -> dict[str, Any] | None:
        if not key.strip():
            raise LedgerError("要建的生产单必须带来源键")
        matches = await self.list(doctype, fields=["name"], filters=[["bizhub_source_key", "=", key]])
        return await self.get(doctype, matches[0]["name"]) if matches else None

    async def production_reason(self, doctype: str, name: str, note: str | None, *, preview: bool) -> bool:
        note = (note or "").strip()
        if not note or note in await self.document_comments(doctype, name):
            return False
        if not preview:
            from html import escape

            await self.insert("Comment", {"reference_doctype": doctype, "reference_name": name,
                                          "comment_type": "Comment", "content": escape(note, quote=False)})
        return True

    @classmethod
    async def apply_configured(cls, actions: list[dict[str, Any]]) -> dict[str, Any]:
        """Run a deferred batch through the same configured write-account entry."""
        client = cls.from_settings()
        try:
            return await client.apply(actions)
        finally:
            await client.close()

    @staticmethod
    def _with_choices(body, preview):
        from backend.kernel.runtime.public import document_choices
        if not preview and (choices := document_choices.get()) and ("key" in body or any(
                a["op"] in {"create", "submit", "bill_goods", "receive_payment"} for a in body["actions"])):
            body["document_choices"] = [c for c in choices.values() if c.get("result", {}).get("scope")]
        return body

    async def page_apply(self, request: Mapping[str, Any], *, preview: bool) -> dict[str, Any]:
        """站内改单口（扩展包 ``ledger_apply.page_apply``）：试办整体回滚，真办要带试办给的指纹。

        总管确认卡用本人会话只试办，真办由页面拿同一份 ``request`` 直接调站内；值班台用接口账号两步都从这里走。"""
        from backend.config import settings
        from backend.kernel.runtime.public import current_acting_agent

        # 有本人在点的，按他本人的权限办；值班台用它自己的账号改（所有者 12-07 放开，每家都一样，#4823）。别的程序账号不许批量写账。
        if settings.generic_runtime and not preview and not self.replica_identity and current_acting_agent() != "duty_desk":
            raise LedgerError("通用预览没有本人确认及可核实的提交回执，禁止批量写账", status_code=403)
        send = self._send if preview else self._write
        response = await send("POST", _PAGE_APPLY_PATH, timeout=_APPLY_TIMEOUT,
                              **({} if preview else {"write_target": "改单"}), json={
            "payload": json.dumps(self._with_choices({**request, "preview": preview}, preview), ensure_ascii=False, default=str)})
        message = response.get("message")
        if not isinstance(message, dict) or message.get("status") not in {"applied", "already_done", "preview"}:
            raise LedgerUnavailable("账本返回不完整：改单口")
        return message

    async def apply(self, actions: list[dict[str, Any]], *, preview: bool = False,
                    files: dict[str, Any] | None = None) -> dict[str, Any]:
        """一次请求在它里面把一串动作做完（扩展包的白名单方法 ``bizhub_erp.ledger_apply.apply``）：要么全成、要么全不成；
        同样的请求重放认作“已办过”；``preview`` 只算不存。

        真写时每张新提交的单随同一个请求带上它的来源原图（``erpnext_attachments`` 按来源键找），扩展包在同一事务里
        建成私有附件；``files`` 是补挂附件（``attach`` 动作）用的现成文件。"""

        from .erpnext_attachments import (classify_document_attachments, finish_source_attachments, link_source_messages,
                                          source_message_documents, with_source_attachments, with_source_messages,
                                          without_declared_sources)

        actions = with_source_messages(await self._todo_actions(actions))
        sourced = [] if preview else source_message_documents(actions)
        plan = None
        if not preview and files is None:
            actions, files, plan = await with_source_attachments(actions, erp=self)
        else:
            actions = without_declared_sources(actions)
        body = self._with_choices({"actions": actions, "preview": preview}, preview)
        _bind_changes(_APPLY_PATH, body)
        if files:
            body["files"] = files
        doctypes = dict.fromkeys(action["doctype"] for action in actions if action.get("doctype"))
        write_target = "、".join(_DOCUMENT_LABELS.get(doctype, doctype) for doctype in doctypes)
        try:
            # 一次办完的口子可能一次交上千行（切换当天那张重新包装单），等得比普通读取久；只放宽这一个请求。
            send = self._send if preview else self._write
            response = await send(
                "POST", _APPLY_PATH, timeout=_APPLY_TIMEOUT,
                write_target="" if preview else write_target, json={"payload": json.dumps(body, ensure_ascii=False, default=str)},
            )
            message = response.get("message")
        except LedgerStockShortage as exc:
            exc.detail = {'inventory_keys': sorted({json.dumps([row['item_code'], row.get('batch_no') or ''])
                for action in actions for row in (action.get('doc') or {}).get('items') or []})}
            raise
        except LedgerError as exc:
            if exc.status_code == 403 and any(action.get("op") == "cancel" or action.get("void") or (action.get("op") == "change" and action.get("doc")) for action in actions):
                raise LedgerCancellationPermissionDenied(str(exc), status_code=exc.status_code) from exc
            raise
        if not isinstance(message, dict) or message.get("status") not in {"applied", "already_done", "preview"}:
            raise LedgerUnavailable("账本返回不完整：一次办完的口子")
        _bind_changes(_APPLY_PATH, body, message)
        if plan is not None:
            # 没随请求挂上的图紧接着补上；账本暂时连不上照样报出去，这笔记账整笔重来（单据认作已办过，只补缺的图）。
            await finish_source_attachments(self, plan, message)
        if sourced and message["status"] != "preview":
            created_links = dict(message.get("created") or {})
            extra_sourced = list(sourced)
            for ref, kind, numbers in sourced:
                if ref in {"growth_daily", "processing_tasks"}:
                    for row in message.get("production_documents") or ():
                        if row.get("doctype") == kind and row.get("name"):
                            doc_name = str(row["name"])
                            created_links[doc_name] = doc_name
                            extra_sourced.append((doc_name, kind, numbers))
            # 记成的单挂回来源消息（消息页“已入账”和“挂了哪些单”读它）；挂不上同样整笔重来。
            await link_source_messages(extra_sourced, created_links)
        if not preview:
            documents: dict[str, set[str]] = {}
            created = message.get("created") or {}
            for ref, kind, _files, _inline in (plan.entries if plan else ()):
                if name := created.get(ref):
                    documents.setdefault(kind, set()).add(name)
            for row in message.get("production_documents") or ():
                if row.get("doctype") and row.get("name"):
                    documents.setdefault(str(row["doctype"]), set()).add(str(row["name"]))
            for action in actions:
                op = action.get("op")
                if op in {"sync_communication", "attach", "office_sync"} or action.get("attachments"):
                    ref = action.get("ref") or (action.get("doc") or {}).get("bizhub_source_key")
                    name = created.get(ref) or action.get("name")
                    if name and not name.startswith("$"):
                        documents.setdefault(action["doctype"], set()).add(name)
            await classify_document_attachments(self, documents)
        return message


    @staticmethod
    def office_readback_sync(readback):
        """Use the async client from synchronous Owner preview adapters."""
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(asyncio.run, readback).result()

    async def office_sync(self, actions: list[dict[str, Any]], *, apply: bool, files=None) -> dict[str, Any]:
        """Preview and apply the very same Office Owner batch through the ledger."""
        if not actions:
            return {"status": "already_done", "created": {}}
        refs = {action["ref"] for action in actions}
        if len(refs) != len(actions):
            raise LedgerError("同一批办公单据含重复来源，请先核对")
        result = await self.apply(actions, preview=True, files=files)
        if apply:
            versions = result.get("attendance_versions", {})
            actions = [{**a, "attendance_version": versions[a["ref"]]} if a["doctype"] == "Attendance" else a for a in actions]
            result = await self.apply(actions, files=files)
            if set(result.get("created", {})) != refs:
                raise LedgerUnavailable("ERPNext 办公单据回读不完整")
        return result


# 原生“将来某时点变负”的报错：……needed in 仓库 on 2026-11-15 10:00:00 for <a href="/desk/stock-entry/MAT-STE-…">…</a>；
# “现在就不够”的没有 “on … for …” 这一段。
_FUTURE_NEGATIVE = re.compile(r'needed in .*? on (\d{4}-\d{2}-\d{2}(?: [\d:.]+)?) for <a href="/(?:desk|app)/([a-z-]+)/([^"]+)"')
# 新装的公司不会碰到：以前装的、或自己又打开“同一单价”的，票价和收货价不同才停在这两句。
_RATE_GAP = re.compile(r"Row #(\d+): Rate must be same as [\w ]+: ([^\s'\"]+)(?: \(([-\d.]+?)(?:\.0)? / ([-\d.]+?)(?:\.0)?\))?")
_OVERBILL = re.compile(r"Item <strong>(.+?)</strong> in row\(s\) .+? billed more than <strong>(.+?)</strong>")
_SHORT_NOW = re.compile(r'([\d.,]+) units of (?:Item )?(.+?) needed in (?:Warehouse )?(.+?) to complete this transaction\.')


def _stock_refusal(response: httpx.Response) -> RuntimeError:
    """原生库存拒收分两种，按原生报错认：后面某个时点变负（倒填冲突，交值班台）、现在就不够（等入库重试）。"""
    message = _server_message(response)
    hit = _FUTURE_NEGATIVE.search(message)
    if not hit:
        # 账本语言得留英文（上面靠英文原句分两种），给人看的这句在这里换成中文；认不出的照原话。
        return LedgerStockShortage(_SHORT_NOW.sub(r"\2 在 \3 还差 \1。", re.sub(r"<[^>]+>", "", message)))
    text = re.sub(r"<[^>]+>", "", message)
    voucher = unquote(hit.group(3))
    exc = LedgerFutureNegative(f"补记这一笔会让后面的结存变负：从 {hit.group(1)} 起，后面的 {voucher} 已经用掉了这批货。{text}")
    exc.detail = {"negative_from": hit.group(1), "voucher": voucher, "voucher_type": hit.group(2), "message": text}
    return exc


def _server_failure(response: httpx.Response) -> str:
    """ERPNext 自己抛的 500（程序出错，不是网关、重启）带上它的报错原文，否则只剩一个状态码查不出原因
    （12-10 副本试写合并老单 2 组都只报“→ 500”，副本拆了就再也看不到，#4030）。网关、重启这类没有 JSON 的不带。"""
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict) or not any(payload.get(key) for key in ("exc_type", "exception", "exc", "_server_messages")):
        return ""
    # 先取异常本身：同一响应里常先带几条橙色提示（如原生“某行零单价”的提醒），不是出错原因（12-10 副本第二次只看到提示）。
    exception = str(payload.get("exception") or "").strip()
    if not exception and payload.get("exc"):
        try:
            frames = json.loads(payload["exc"])
            lines = [line for line in str(frames[-1] if isinstance(frames, list) and frames else frames).splitlines() if line.strip()]
            exception = lines[-1].strip() if lines else ""
        except (TypeError, ValueError):
            exception = ""
    if exception:
        return "：" + exception[:500]
    return "：" + (str(payload.get("exc_type") or "") or _server_message(response))


def refusal_text(exc: Exception | str) -> str:
    """账本拒收的话给人看时只留原因：去掉“POST /api/method/… → 417：”这段请求说明、网页标记和英文异常类名。
    页面各出口都从这里取；程序内部要认异常种类的照旧读原文。"""
    from html import unescape

    text = re.sub(r"^[A-Z]+ /.*? → [0-9]{3}：?", "", str(exc), flags=re.S)
    text = unescape(re.sub(r"<[^>]+>", "", text)).strip()
    # 年末结转后的两句原生拒收：账号多是英文，翻译表翻不到，在这里换成大白话（#5342）。
    if "Period Closing Voucher is already submitted" in text:
        return "已经做过年末结转，开账前的库存和欠款不能再录、也不能作废了；非改不可的请会计先撤掉结转"
    if closed := re.search(r"Books have been closed till the period ending on ([\d./-]+)", text):
        return f"账已经结到 {closed[1]}，这天和以前的单不能再记、再改；非改不可的请会计先撤掉结转"
    return re.sub(r"^(?:[A-Za-z_]+\.)*[A-Za-z]+(?:Error|Exception|Rejected)\s*[:：]\s*", "", text).strip()


def _server_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:300]
    messages = payload.get("_server_messages")
    if messages:
        try:
            parsed = [json.loads(item) for item in json.loads(messages)]
        except (TypeError, ValueError):
            parsed = []
        if parsed:
            # 同一个响应里常先有几条普通提示（如“超额开票已忽略，因为你有某角色”，原生 msgprint、橙色、只是提示），
            # 后面才是真正拒收的那条（原生 throw：带 raise_exception、红色）。报错只说拒收的那条，提示不当成报错。
            chosen = ([item for item in parsed if item.get("raise_exception")]
                      or [item for item in parsed if item.get("indicator") == "red"]
                      or [item for item in parsed if not item.get("alert")] or parsed)
            text = "；".join(str(item.get("message", "")) for item in chosen)
            gaps = [f"第 {row} 行单价{f'是 {now}，' if now else ''}和前面那张单 {name} {f'上的 {old} ' if old else ''}不一样"
                    for row, name, now, old in _RATE_GAP.findall(text)] or [
                    f"“{item}”开的钱超过了前面那张单上的 {most}" for item, most in _OVERBILL.findall(text)]
            if gaps:
                text = ("；".join(gaps) + "。先核对单价和数量。采购票价真变了的，请老板到“定制 → 规则”"
                        "关掉“整条采购流程保持同一单价”，再打开“收货成本跟着采购发票走”，然后重读这一条。")
            return text[:500]
    return str(payload.get("exception") or payload.get("exc_type") or payload)[:500]


def digest(content: Mapping[str, Any], *, length: int = 12) -> str:
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:length]


def base_key(source_key: str) -> str:
    return str(source_key or "").split("~", 1)[0]


# 直接写账本“付款方式”（Mode of Payment）的名字，在账本里加一种就认得。这几个代码是老的读单说明里的写法，
# 换成账本的名字；以后加付款方式不改这里。
PAYMENT_MODE_NAMES = {"bank_transfer": "转账", "cash": "现金", "bank_acceptance": "承兑", "other": "其他", "unknown": ""}


def payment_mode_name(code: str | None) -> str:
    """付款方式 → 账本里的名字：老代码换成名字，本来就是名字的原样；没说的给空，账本上留空。"""

    return PAYMENT_MODE_NAMES.get(str(code or ""), str(code or ""))


async def enabled_payment_modes() -> list[str]:
    # 用读单自己的账号查：答待办的员工没有会计角色也得看见有哪几种可选。
    return [row["name"] for row in await ErpClient.for_reader_records().list(
        "Mode of Payment", fields=["name"], filters=[["enabled", "=", 1]], order_by="name asc", live=True)]


async def chosen_payment_mode(value: str | None, *, ask_unstated: bool) -> str:
    """新记收付款时单子上写哪种付款方式：只认账本里开着的那几种，没开着的停下来问。原件没写的问不问看业务阈值
    ``procurement_settlement/ask_unstated_payment_method``：默认停下来问；设成不问的留空照记，备注写明没核实（``unverified_mode_note``）。
    为什么：以前只有四种可挑，微信一会儿算现金、一会儿算转账，没写的悄悄记进银行户，对现金、对流水时才发现（#4795）。"""
    from backend.kernel.runtime.public import TradeMasterDataError

    name = payment_mode_name(value)
    if not name and not ask_unstated:
        return ""
    if name in (modes := await enabled_payment_modes()):
        return name
    said = f"账本的“付款方式”里没有开着的“{name}”" if name else "看不出这笔钱是用什么付的"
    error = TradeMasterDataError(f"{said}，先没记。请从这几种里选一种：{'、'.join(modes)}。",
                                 risk_code="source_required_field_missing", field="payment_method")
    error.observed_value = {"say": str(error)}  # 待办卡上照这句说，不然只说“没写全”，看不出缺哪一样
    raise error


def unverified_mode_note(mode: str, notes: str, request: dict[str, Any]) -> str:
    """付款方式留空照记的那笔，备注里说一声。更正已记的那笔（带 ``payment_entry``）不说：这次没写，账本照旧用原来那笔的方式。
    为什么：留空又不说，看账的人分不清是漏填还是没核实；后到的凭据也靠这一句认出哪笔还能补。"""
    said = "付款方式未核实"
    return "" if mode or request.get("payment_entry") or said in notes else said


def recorded_question(seen: dict[str, Any], **content: Any) -> dict[str, Any]:
    """账本说像是记过（扩展包 ``same_one``，认单只在那一处）：停下来问的那一问，话照它的说。``content`` 是问的时候这一笔的数，数变了那句答复就不算。
    值班台能照抄的两句都要老板说过话才给；两边都写着号、对上的，“已经记过”它自己就能认；这一问自己带了 ``answers`` 的，那几句它也能自己挑。
    为什么：手册写了“没号的问老板”，它还是把同一天同金额的第二笔真付款当重复件点掉了，漏记一笔（样板机 12-26）。"""
    skip = {"已经记过或不用记：不入账": {"disposition": "ignore_source"}}
    # 候选有冲突时，“另一笔”只排除这次问过的单。“不入账”没有授权把图挂到它上面。
    target = {"voided": "voided", "changed": "distinct_from", "number": "distinct_from"}.get(seen["kind"], "recorded")
    other = {f"是另一笔{'，不是已记的 ' if seen['names'] else ''}{'、'.join(seen['names'])}：照记": {"occurrence_decision": "distinct"}} if seen["other"] else {}
    return {"say": seen["fact"] + seen["then"], "answers": seen.get("answers") or (skip if seen["numbered"] else {}), "owner_answers": seen.get("owner_answers") or (other if seen["numbered"] else {**skip, **other}),
            "occurrence_identity": {target: seen["names"] if seen["other"] else [], **({"check": seen["check"]} if seen.get("check") else {}), **({"doctype": seen["doctype"]} if "doctype" in seen else {}), **content}}


async def payment_together(message: Any, *, record_type: str, role: str, own: dict[str, Any], original: Any = "", asker: str = "") -> dict[str, Any]:
    """收款、付款交给账本认单时要带的那一份（见 ``read_together``）；``role`` 是往来方在读数里的栏名。
    原单号写的是同一批里那张单的来源号，认准了才当来源号给账本；不在这一批里的数字当单号给，账本找不到会停下问（付款 #5041，收款 #5142）。"""
    from backend.kernel.runtime.public import canonical_decimal_text, finite_decimal
    from backend.modules.platform.agent_runtime.public import read_in_one_batch, read_together

    named = str(original or "").strip()
    number = named.removeprefix("wechat:")
    batch_mate = await read_in_one_batch(message, f"wechat:{number}", record_type) if number.isdigit() else ""
    known = await read_together(message, record_type=record_type, doctype="Payment Entry", own=own, asker=asker, amount=canonical_decimal_text(finite_decimal(own["amount"])), beside={"sales_payment": "delivery", "delivery": "sales_payment"}.get(record_type, ""), shape=lambda said: None if "lines" in said and not said.get("received_amount") else {
        "party": said.get(f"{role}_canonical_name") or said.get(f"{role}_code") or said.get(f"{role}_name") or "", "amount": str(finite_decimal(said.get("received_amount") or said.get("amount")) or 0),
        "day": str(said.get("payment_date") or said.get("business_date") or "")[:10],
        "number": next((said[key] for key in ("transaction_no", "voucher_no", "bank_reference_no", "reference_no") if said.get(key)), "")})
    correct = known.pop("correct")
    return {**known, "original": "" if batch_mate else named, "original_message": batch_mate, **({"payment_entry": correct} if correct else {})}


def free_line_fields(rate: Any) -> dict[str, Any]:
    """往 ERPNext 写单价的地方共用：单价 0 的行（白送、零元单）原生当“没填单价”、按价目价补上；
    记成全额折扣（原生的白送写法）才保持 0。单价不为 0 回空。"""
    from decimal import Decimal, InvalidOperation

    try:
        zero = Decimal(str(rate if rate is not None else "")) == 0
    except InvalidOperation:
        return {}
    return {"discount_percentage": 100.0, "discount_amount": 0} if zero else {}


MIGRATION_KEY_PREFIX = "opening:"
# 整库搬迁衍生出的来源名（一张老行搬成应收、付款、红字、出货几张）：去掉这些尾巴就是老表名。
_MIGRATION_DERIVED_SUFFIXES = ("_receivable", "_payable", "_payment", "_credit", "_ship")
# 按“<身份>:<版本摘要或随单派生段>”写来源键的单据，身份自身至少三段（<命名空间>:<种类>:<对象号>），末段只可能是
# digest(12 位十六进制) / fingerprint(16 位十六进制) 或随单派生角色后缀；自身就是完整身份的来源键（如两段渠道来源键、
# 三段办公日报或工序任务来源键、四段 24 位摘要手工凭证键）末段就是对象号，不能剥掉。
_TRAILING_VERSION_TAIL_RE = re.compile(
    r"[0-9a-f]{12}|[0-9a-f]{16}|invoice|no-vat|cash|purchase|order|send"
)


def identity_of(source_key: str) -> str:
    """来源键去掉内容摘要或随单派生尾段（和 ``~n``）＝ 单子的身份。

    - 整库搬迁写的来源键 ``opening:<老表>:<老行号>`` 最后一段是老行号，身份到老行号为止；更正时后面接的指纹照常去掉。
      没有老行号的搬迁键（``opening:sha256:<摘要>``）身份就是这三段。
    - 非搬迁键只有当前缀已含至少三段身份（``prefix.count(":") >= 2``）且末段属于追加的内容摘要（12/16 位十六进制）
      或随单派生角色（``invoice``/``no-vat``/``cash``/``purchase``/``order``/``send``）时才剥掉末段；不带版本摘要的直写键
      （``wechat:<号>``、``mail:<号>``、``office-daily:msg:<号>``、``bizhub:processing-task:<指纹>`` 等）原样保留完整身份。"""

    key = base_key(source_key)
    if key.startswith(MIGRATION_KEY_PREFIX):
        parts = key.split(":")
        end = next((index for index, part in enumerate(parts[2:], 2) if part.isdecimal()), 2)
        return ":".join(parts[: end + 1])
    prefix, sep, tail = key.rpartition(":")
    if sep and prefix.count(":") >= 2 and _TRAILING_VERSION_TAIL_RE.fullmatch(tail):
        return prefix
    return key


def source_key_patterns(identity: str) -> list[str]:
    """按身份模糊查来源键的式样（ERPNext ``like``，几个式样任一命中，放 ``or_filters``）：新写法是 ``<身份>:<摘要>``；
    身份是老行引用 ``bizhub:<老表>:<老行号>`` 时，另加整库搬迁写的 ``opening:…<老表>…:<老行号>``（含衍生名、
    更正后接的指纹）。模糊式样会多查到，查回来仍须按身份核对。"""
    from backend.kernel.runtime.public import parse_line_ref

    patterns = [f"{identity}:%"]
    try:
        ref = parse_line_ref(identity)
    except ValueError:
        ref = None
    if ref is not None and ref.legacy:
        migrated = f"{MIGRATION_KEY_PREFIX}%{ref.name}%:{ref.number}"
        patterns += [migrated, f"{migrated}:%"]
    return patterns


def legacy_row_of(source_key: str) -> tuple[str, int] | None:
    """整库搬迁写的来源键认回老行：``opening:<来源名>:<老行号>`` → （老表名, 老行号）；不是搬迁键回 None。

    来源名可以带衍生尾巴（``sales_orders_receivable`` → ``sales_orders``），也可以是两段
    （``tax_invoice_receivable:sales_invoices`` → ``sales_invoices``）：取最后一段去掉尾巴。
    认来源的地方都用这一个，不各自拆。"""

    key = identity_of(source_key)
    if not key.startswith(MIGRATION_KEY_PREFIX):
        return None
    namespace, _, row_id = key[len(MIGRATION_KEY_PREFIX):].rpartition(":")
    if not namespace or not row_id.isdecimal():
        return None
    table = namespace.rsplit(":", 1)[-1]
    for suffix in _MIGRATION_DERIVED_SUFFIXES:
        if table.endswith(suffix):
            table = table[: -len(suffix)]
            break
    return table, int(row_id)


UNSPECIFIED_ENTITY = "未指明主体"


def entity_dimension(entity: str | None) -> str:
    """写到单据上的我方主体：ERPNext 自带会计维度 ``payer_entity`` 的值；没指明就留空（会计维度空就是没指明）。"""

    value = str(entity or "").strip()
    return "" if value in ("", UNSPECIFIED_ENTITY) else value


def entity_of(doc: Mapping[str, Any]) -> str:
    """单据上的我方主体：读会计维度 ``payer_entity``。"""

    return str(doc.get("payer_entity") or UNSPECIFIED_ENTITY)


# 货品分组（原生 item_group 树）：分组名、层级和认法都是企业参数（``rules``），这里只按参数认、按参数建树，不写任何分组名。
# rules = {"tree": [{"name": 组名, "children": [子组名, ...]}, ...],
#          "by_kind": {库存品类: 组名},                       # 整个品类挂一个组（如毛坯、晶片）
#          "by_key_prefix": {库存品类: {大类前缀: 组名, "*": 组名}},  # 按货品身份的大类分（如专项器具）
#          "by_name": [[品名正则, 组名], ...],                  # 按品名认（采购货品、库存耗材），先到先得
#          "default": 组名}
def item_group_for(rules: Mapping[str, Any] | None, *, kind: str | None = None, key: str | None = None,
                   name: str | None = None, uom: str | None = None) -> str | None:
    """一个货品该挂的原生分组；企业没给分组参数就回 None（照 ERPNext 默认）。

    ``by_name`` 每条是 [名字规则, 分组] 或 [名字规则, 分组, {"uom": [库存单位…]}]：带单位的那条只认这几种库存单位的货品
    （同叫“废晶体”，按片记的是晶片、按克记的是毛坯）。"""

    import re

    if not rules:
        return None
    if kind and kind in (rules.get("by_key_prefix") or {}):
        prefixes = rules["by_key_prefix"][kind]
        head = str(key or "").split("|", 1)[0].split(":", 1)[0]
        return prefixes.get(head) or prefixes.get("*") or rules.get("default")
    if kind and kind in (rules.get("by_kind") or {}):
        return rules["by_kind"][kind]
    text = str(name or "")
    for pattern, group, *only in rules.get("by_name") or ():
        units = (only[0] if only else {}).get("uom")
        if units and str(uom or "") not in units:
            continue
        if re.search(pattern, text):
            return group
    return rules.get("default")


def item_group_tree_actions(rules: Mapping[str, Any] | None, root: str = "All Item Groups") -> list[dict[str, Any]]:
    """建分组树的动作（缺了就建，已有不动）：有子组的是组节点，子组和无子组的顶层组是可挂货品的叶子。"""

    actions = []
    for node in (rules or {}).get("tree") or ():
        children = list(node.get("children") or ())
        actions.append({"op": "ensure", "doctype": "Item Group", "name": node["name"], "doc": {
            "item_group_name": node["name"], "parent_item_group": root, "is_group": int(bool(children))}})
        actions.extend({"op": "ensure", "doctype": "Item Group", "name": child, "doc": {
            "item_group_name": child, "parent_item_group": node["name"], "is_group": 0}} for child in children)
    return actions


def expire_item_price_action(name: str, *, valid_upto: str, note: str) -> dict[str, Any]:
    """用 ERPNext 原生截止日停用一条价格，保留原单。"""
    return {"op": "set", "doctype": "Item Price", "name": name,
            "values": {"valid_upto": valid_upto, "note": note}}


_CHANGES = ContextVar("document_changes", default=None)


@contextmanager
def document_changes(expected=None):
    """保留站内返回的整批改动和版本，随原有人工确认凭据往返，不在外面重算一遍。"""
    plans = [] if expected is None else list(expected)
    token = _CHANGES.set((expected is None, plans))
    try:
        yield plans
    finally:
        _CHANGES.reset(token)


def _bind_changes(method, body, result=None):
    active = _CHANGES.get()
    if active is None:
        return
    collecting, plans = active
    if collecting and result and result.get("expect"):
        plans.append({"method": method, **{k: result[k] for k in ("expect", "changes", "targets")}})
    elif not collecting and not body["preview"] and result is None:
        targets = {f"{a.get('doctype')}:{a.get('name')}" for a in body.get("actions", ())}
        body["expect"] = next((plans.pop(i)["expect"] for i, plan in enumerate(plans)
                               if plan["method"] == method and (method != _APPLY_PATH or targets.intersection(plan["targets"]))), "")


async def call_ledger_method(open_ledger, method: str, payload: Mapping[str, Any], *,
                             preview: bool, db: Any = None) -> dict[str, Any]:
    """Send one ledger method request with the preview flag and any evidence images."""
    body = {**dict(payload), "preview": preview}
    message_ids = [int(value) for value in body.pop("evidence_message_ids", None) or ()]
    if message_ids and db is not None and not preview:
        from .erpnext_attachments import SourceRefs, load_files

        loaded = await load_files(db, SourceRefs(messages=message_ids))
        files = {f"f{index}": item.payload()
                 for index, item in enumerate(loaded)}
        if files:
            body["files"] = {**(body.get("files") or {}), **files}
            body["attachments"] = [*(body.get("attachments") or ()), *files]

    ledger = open_ledger()
    try:
        if method in {"bizhub_erp.sales_money.receive_payment", "bizhub_erp.procurement_money.pay_supplier"} and (
                body.get("rows") and body.get("source_key") and not body.get("payment_entry") and not body.get("payment_choice")):
            body["payment_choice"] = await ledger.erp.payment_choice(body, ledger.config.company, method.endswith(".receive_payment"))
            if body["payment_choice"]["status"] == "ask":
                return body["payment_choice"]
        _bind_changes(method, body)
        params = {"payload": json.dumps(body, ensure_ascii=False, default=str)}
        if preview:
            message = await ledger.erp._call_method(method, params, preview=True)
        else:
            message = await ledger.erp.call(method, **params)
    except LedgerError as exc:
        if type(exc) is not LedgerError:
            raise
        raise LedgerError(refusal_text(exc), status_code=exc.status_code) from exc
    finally:
        await ledger.close()
    message = dict(message or {})
    _bind_changes(method, body, message)
    if message_ids and not preview and (docs := message.get("docs") or (
            method.endswith(".put_vat_invoice") and not message.get("kept_recorded") and {"vat": message.get("name")})):  # 只补票种、票状态的回执只有单号
        # 收付款、外协送回走账本自己的方法，不经上面那个一次办完的口子，以前没人把单挂回消息：记上了的收付款在消息页显示“不用记”，
        # 点开也看不出记成了哪笔（#4795 走查）；外协送回再读一遍也认不出是记过的（#4985）。票登记了的，消息页写“没认出要记的业务”（#5203）；
        # 票号冲突没入账的（``kept_recorded``）不挂。
        from .erpnext_attachments import link_source_messages

        await link_source_messages([("payment", "Payment Entry", message_ids), *(
            (ref, "Subcontracting Receipt", message_ids) for ref in ("subcontracting_receipt", "next_subcontracting_receipt")), *(
            (ref, "VAT Invoice", message_ids) for ref in ("vat", "vat_invoice")), ("payable", "Purchase Invoice", message_ids)], docs, message.get("cancelled") or ())
    return message


# 整库换上后，换上前存下的正式站单号在新站可能换了号：接收程序把原单号记在“原正式站单号”栏。
PRIOR_NAME_FIELD = "bizhub_prior_name"
_PRIOR_NAME_FIELDS: dict[tuple[str, str], bool] = {}


async def _has_prior_name(erp: ErpClient, doctype: str) -> bool:
    key = (erp.site_identity, doctype)
    if key not in _PRIOR_NAME_FIELDS:
        meta = await erp.doctype_meta(doctype)
        _PRIOR_NAME_FIELDS[key] = any(field.get("fieldname") == PRIOR_NAME_FIELD for field in meta["fields"])
    return _PRIOR_NAME_FIELDS[key]


async def prior_name_target(erp: ErpClient, doctypes: tuple[str, ...], name: str) -> tuple[str, str] | None:
    """把存下的原正式站单号认成 (单据类型, 现单号)；在内核“现单号”标记里不翻，照原号用。

    原单号唯一命中就认它，多张同原单号交人工，没命中就返回 None、照原号用。
    例如旧站某张外发单已换号，新站的同名入库单是另一张单。
    单号没变但原单号唯一命中时也返回其类型，供跨类型查找的调用方锁定凭证。
    """

    from backend.kernel.runtime.public import is_current_names

    if is_current_names():
        return None
    found: list[tuple[str, str]] = []
    for doctype in doctypes:
        if not await _has_prior_name(erp, doctype):
            continue
        rows = await erp.list(doctype, fields=["name"], filters=[[PRIOR_NAME_FIELD, "=", name]], live=True)
        found.extend((doctype, row["name"]) for row in rows)
    if len(found) > 1:
        raise LedgerError(f"原正式站单号 {name} 在新站对不上唯一一张单，请人工核对")
    return found[0] if found else None


async def current_amendment(erp: ErpClient, doctypes: tuple[str, ...], name: str, *, allow_void=False) -> tuple[str, str] | None:
    """作废＋修订过的单：顺着 ERPNext 自带修订链（``amended_from``）认到现在有效（已提交）的那一张，返回 (类型, 现单号)。

    单号不在这些类型里返回 None；本身就是有效单原样返回。链在某张作废单后面没有（作废重送和人审认单可按空处理）、或有不止一张修订单，
    末张不是已提交单（草稿），一律拦下交人工，不猜。"""

    for doctype in doctypes:
        rows = await erp.list(doctype, fields=["name", "docstatus"], filters=[["name", "=", name]], live=True)
        if not rows:
            continue
        current, seen = rows[0], {str(name)}
        while int(current["docstatus"]) == 2:
            successors = await erp.list(doctype, fields=["name", "docstatus"], live=True, filters=[
                ["amended_from", "=", current["name"]], ["docstatus", "in", [1, 2]]])
            if not successors and allow_void:
                return None
            if len(successors) != 1 or successors[0]["name"] in seen:
                raise LedgerError(f"{doctype} {name} 已作废，顺着修订链找不到唯一一张现在有效的单，请人工核对")
            current = successors[0]
            seen.add(current["name"])
        if int(current["docstatus"]) != 1:
            raise LedgerError(f"{doctype} {name} 顺着修订链认到的 {current['name']} 还没提交，请人工核对")
        return doctype, str(current["name"])
    return None


# 子表行引用上游单据明细行时（如销售单行 dn_detail 指发货单行），上游单据一并作废＋修订后
# 明细行号会换成新单行号；按上游单据自身的 amended_from 修订链翻到新行号后再比，不猜、不放松校验。
_UPSTREAM_LINE_LINKS: dict[str, tuple[str, str]] = {
    "dn_detail": ("Delivery Note", "delivery_note"),
    "so_detail": ("Sales Order", "sales_order"),
    "pr_detail": ("Purchase Receipt", "purchase_receipt"),
    "po_detail": ("Purchase Order", "purchase_order"),
}
_DEFAULT_LINE_IDENTITIES: tuple[str, ...] = (
    "bizhub_line_key", "dn_detail", "so_detail", "po_detail", "pr_detail",
)


async def current_amendment_lines(
    erp: ErpClient,
    doctype: str,
    original: str,
    current: str,
    lines,
    identity_field: str | tuple[str, ...],
    *,
    old_doc: Mapping[str, Any] | None = None,
    current_doc: Mapping[str, Any] | None = None,
    deleted_lines: set[str] | frozenset[str] = frozenset(),
    _seen: frozenset[tuple[str, str]] = frozenset(),
) -> dict[str, str]:
    """原单的明细行号 → 现单的同一行（统一更正外层回读与跨修订链翻行的唯一共用入口）：
    1. 优先按登记的稳定行身份栏直接唯一匹配；
    2. 若该栏是指向上游单据明细的引用（dn_detail/so_detail/pr_detail/po_detail）且上游单据也作废＋修订过，
       顺上游单据的 amended_from 链翻出上游新行号后再精确匹配（解决销售单联动修订发货单时双双换行号）；
    3. 仅当原行无任何非空稳定身份栏且同一子表行数未变时，按同表原行序兜底（Frappe copy_doc 修订保序）；
    4. 删行允许在现单已消失；其余认不出唯一一行或匹配到多行一律拦下，绝不放松校验。"""

    def table_rows(doc: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
        tables: dict[str, list[dict[str, Any]]] = {}
        for key, value in doc.items():
            if isinstance(value, list):
                rows = [row for row in value if isinstance(row, dict) and row.get("name")]
                if rows:
                    tables[key] = rows
        return tables

    old_doc = old_doc if old_doc is not None else await erp.get(doctype, original, live=True)
    current_doc = current_doc if current_doc is not None else await erp.get(doctype, current, live=True)
    old_tables = table_rows(old_doc)
    new_tables = table_rows(current_doc)
    old_rows = {
        str(row["name"]): (table, idx, row)
        for table, rows in old_tables.items()
        for idx, row in enumerate(rows)
    }
    new_names = {str(row["name"]) for rows in new_tables.values() for row in rows}
    all_new_rows = [row for rows in new_tables.values() for row in rows]
    fields = (identity_field,) if isinstance(identity_field, str) else tuple(identity_field)
    seen = _seen | {(doctype, original)}
    upstream_cache: dict[tuple[str, str], tuple[str, dict[str, str]] | None] = {}

    async def upstream_line_id(field: str, old_row: Mapping[str, Any], table: str) -> str | None:
        link = _UPSTREAM_LINE_LINKS.get(field)
        if link is None:
            return None
        up_doctype, parent_field = link
        old_parent = str(old_row.get(parent_field) or "").strip()
        old_detail = str(old_row.get(field) or "").strip()
        if not old_parent or not old_detail or (up_doctype, old_parent) in seen:
            return None
        cache_key = (up_doctype, old_parent)
        if cache_key not in upstream_cache:
            try:
                up_found = await current_amendment(erp, (up_doctype,), old_parent)
            except LedgerError:
                up_found = None
            upstream_cache[cache_key] = (
                (up_found[1], {}) if up_found is not None and up_found[1] != old_parent else None
            )
        cached = upstream_cache[cache_key]
        if cached is None:
            return None
        up_current, up_map = cached
        if old_detail not in up_map:
            batch = [
                str(r.get(field))
                for r in old_tables.get(table, ())
                if str(r.get(parent_field) or "").strip() == old_parent and r.get(field)
            ]
            try:
                up_map.update(await current_amendment_lines(
                    erp, up_doctype, old_parent, up_current, batch, _DEFAULT_LINE_IDENTITIES, _seen=seen,
                ))
            except LedgerError:
                return None
        return up_map.get(old_detail)

    output: dict[str, str] = {}
    for line in dict.fromkeys(str(value) for value in lines if value):
        if line in new_names:
            output[line] = line
            continue
        entry = old_rows.get(line)
        if entry is None:
            if line in deleted_lines:
                continue
            raise LedgerError(
                f"{doctype} {original} 已改过，现在有效的是 {current}；原来的行 {line} 在现单里认不出唯一一行，"
                f"请按 {current} 的行号再提"
            )
        table, old_index, old_row = entry
        candidate_rows = new_tables.get(table) or all_new_rows
        has_identity = False
        matched: str | None = None
        for field in fields:
            identity = old_row.get(field)
            if identity in (None, ""):
                continue
            has_identity = True
            matches = [str(row["name"]) for row in candidate_rows if row.get(field) == identity]
            if len(matches) == 1:
                matched = matches[0]
                break
            if len(matches) > 1:
                raise LedgerError(
                    f"{doctype} {original} 已改过，现在有效的是 {current}；原来的行 {line} 按 {field}={identity} 在现单里匹配到多行，"
                    f"请按 {current} 的行号再提"
                )
            mapped_identity = await upstream_line_id(field, old_row, table)
            if mapped_identity and mapped_identity != str(identity):
                matches = [str(row["name"]) for row in candidate_rows if row.get(field) == mapped_identity]
                if len(matches) == 1:
                    matched = matches[0]
                    break
                if len(matches) > 1:
                    raise LedgerError(
                        f"{doctype} {original} 已改过，现在有效的是 {current}；原来的行 {line} 按修订后的 {field}={mapped_identity} 在现单里匹配到多行，"
                        f"请按 {current} 的行号再提"
                    )
        if matched is not None:
            output[line] = matched
            continue
        if not has_identity:
            old_tbl_rows = old_tables.get(table, ())
            new_tbl_rows = new_tables.get(table, ())
            if len(old_tbl_rows) == len(new_tbl_rows) and 0 <= old_index < len(new_tbl_rows):
                output[line] = str(new_tbl_rows[old_index]["name"])
                continue
        if line in deleted_lines:
            continue
        raise LedgerError(
            f"{doctype} {original} 已改过，现在有效的是 {current}；原来的行 {line} 在现单里认不出唯一一行，"
            f"请按 {current} 的行号再提"
        )
    return output


def with_amendments(resolve, doctypes: tuple[str, ...], lines: Mapping[str, tuple[str, Any]] | None = None):
    """统一更正入口的翻号（数据集的 ``resolve_refs``）外面再包一层：给的是作废＋修订过的原单号，就顺 ERPNext 自带修订链
    认到现在有效那张；``lines``（{补丁栏: (每行里指行号的键, 修订照抄的行身份栏)}）里逐行指的原单行号翻成现单行号。
    入口每条路最前面和转交更正的写后回读都过这一个口，所以按原单号改、改完回读都按现单。认不出唯一就拦（ValueError）。"""

    async def resolve_refs(db, ref, values):
        if resolve is not None:
            ref, values = await resolve(db, ref, values)
        if not ref:
            return ref, values
        try:
            erp = ErpClient.from_settings()
        except LedgerUnavailable:
            return ref, values
        try:
            found = await current_amendment(erp, doctypes, str(ref), allow_void=not values and doctypes == ("Payment Entry",))
            if found is None or found[1] == str(ref):
                return ref, values
            doctype, current = found
            values = dict(values)
            for field, (key, identity) in (lines or {}).items():
                raw = values.get(field)
                rows = json.loads(raw) if isinstance(raw, str) and raw.strip()[:1] == "[" else raw
                if not isinstance(rows, list):
                    continue
                mapping = await current_amendment_lines(
                    erp, doctype, str(ref), current, [row.get(key) for row in rows if isinstance(row, Mapping)], identity)
                rows = [{**row, key: mapping.get(str(row[key]), row[key])}
                        if isinstance(row, Mapping) and row.get(key) else row for row in rows]
                values[field] = json.dumps(rows, ensure_ascii=False) if isinstance(raw, str) else rows
            return current, values
        except LedgerError as exc:
            raise ValueError(str(exc)) from exc
        finally:
            await erp.close()

    resolve_refs.doctypes = doctypes  # 更正范围与正式翻号共用登记的单据类型。
    return resolve_refs


async def resolve_prior_name(erp: ErpClient, doctype: str, name: str) -> str:
    target = await prior_name_target(erp, (doctype,), name)
    return target[1] if target else name


async def prior_line_target(erp: ErpClient, doctype: str, parent: str, line: str,
                            *, doc: Mapping[str, Any] | None = None) -> str | None:
    """父单已认定后，优先认唯一的原正式站明细行名，即使父单里另有同名行。

    多行同原行名交人工，没换号或没命中就返回 None、照原行名用。
    """

    from backend.kernel.runtime.public import is_current_names

    if is_current_names():
        return None
    if doc is None:
        doc = await erp.get(doctype, parent, live=True)
    rows = [row for value in doc.values() if isinstance(value, list)
            for row in value if isinstance(row, dict) and row.get(PRIOR_NAME_FIELD) == line]
    if len(rows) > 1:
        raise LedgerError(f"原正式站明细 {line} 在 {doctype} {parent} 里对不上唯一一行，请人工核对")
    return rows[0]["name"] if rows and rows[0]["name"] != line else None


async def resolve_prior_reference(erp: ErpClient, reference: Mapping[str, Any]) -> dict[str, Any]:
    """Read a stored ERPNext document/line reference without modifying the saved value."""
    from backend.kernel.runtime.public import is_current_names

    doctype, name = reference["doctype"], reference["name"]
    line = reference.get("line")
    if isinstance(line, str) and line and not is_current_names() and await _has_prior_name(erp, doctype):
        # 引用的明细行就在现单号这张单里：这是从新站现读的引用，原样用。新站另一张单的“原正式站单号”
        # 恰好也是这个号时（换号后号码重排撞上），不能再翻过去，否则单号和明细行对不上。
        try:
            current = await erp.get(doctype, name, live=True)
        except LedgerError:
            current = None
        if current and any(isinstance(row, dict) and row.get("name") == line
                           for value in current.values() if isinstance(value, list) for row in value):
            return dict(reference)
    parent = await resolve_prior_name(erp, doctype, name)
    result = {**reference, "name": parent}
    if isinstance(line := reference.get("line"), str) and line and await _has_prior_name(erp, doctype):
        result["line"] = await prior_line_target(erp, doctype, parent, line) or line
    return result


async def remap_prior_names(value: Any, *, names: Mapping[str, tuple[str, ...]],
                            references: frozenset[str] = frozenset(), erp: ErpClient | None = None) -> Any:
    """把指令里存下的正式站单号换成新站现单号（原样改在 ``value`` 里）。

    ``names``：哪个栏位存的是哪几类单的单号（字符串或单号列表）；``references``：存成
    ``{"doctype","name","line"}`` 的正式单引用栏位。换上前（新站没有原单号栏）什么都不改；
    没有这些栏位就不问账本。"""

    keys = set(names) | set(references)

    def mentions(node: Any) -> bool:
        if isinstance(node, list):
            return any(mentions(item) for item in node)
        return isinstance(node, dict) and any(key in keys or mentions(item) for key, item in node.items())

    if not mentions(value):
        return value
    own_client = erp is None
    if own_client:
        erp = ErpClient.from_settings()

    # 先把指令里提到的单号全收齐，每类单一次批量问“哪张新单的原单号是它”，再逐个换；
    # 不再每提到一个单号就问一次（一条指令几十个单号、整理几十遍，同样的问题会问上千次）。
    wanted: dict[str, set[str]] = {}

    def collect(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                collect(item)
        elif isinstance(node, dict):
            for key, item in node.items():
                if key in names and key not in references:
                    for entry in (item if isinstance(item, list) else [item]):
                        if isinstance(entry, str) and entry:
                            for doctype in names[key]:
                                wanted.setdefault(doctype, set()).add(entry)
                else:
                    collect(item)

    from backend.kernel.runtime.public import is_current_names

    targets: dict[str, list[tuple[str, str]]] = {}
    if not is_current_names():
        collect(value)
        for doctype, mentioned in sorted(wanted.items()):
            if not await _has_prior_name(erp, doctype):
                continue
            for row in await erp.list(doctype, fields=["name", PRIOR_NAME_FIELD],
                                      filters=[[PRIOR_NAME_FIELD, "in", sorted(mentioned)]], live=True):
                targets.setdefault(row[PRIOR_NAME_FIELD], []).append((doctype, row["name"]))

    async def one(doctypes: tuple[str, ...], name: Any) -> Any:
        if not isinstance(name, str) or not name:
            return name
        found = [hit for hit in targets.get(name, ()) if hit[0] in doctypes]
        if len(found) > 1:
            raise LedgerError(f"原正式站单号 {name} 在新站对不上唯一一张单，请人工核对")
        return found[0][1] if found else name

    async def reference(item: Any) -> Any:
        if (isinstance(item, dict) and isinstance(item.get("doctype"), str)
                and isinstance(item.get("name"), str) and item["name"]):
            return await resolve_prior_reference(erp, item)
        return item

    async def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                await walk(item)
            return
        if not isinstance(node, dict):
            return
        for key, item in node.items():
            if key in references:
                node[key] = [await reference(entry) for entry in item] if isinstance(item, list) else await reference(item)
            elif key in names and isinstance(item, list):
                node[key] = [await one(names[key], entry) for entry in item]
            elif key in names:
                node[key] = await one(names[key], item)
            else:
                await walk(item)

    try:
        await walk(value)
    finally:
        if own_client:
            await erp.close()
    return value


# ---------------------------------------------------------------- 任意单据原生更正（作废＋修订／原单保存）

def fingerprint(content):
    return digest(content, length=16)


def source_key(namespace, kind, identity, content):
    return f"{namespace}:{kind}:{identity}:{fingerprint(content)}"


def fresh_key(key, taken):
    candidate, number = key, 0
    while candidate in taken:
        number += 1
        candidate = f"{key}~{number}"
    taken.add(candidate)
    return candidate


def native_revision_actions(originals, submitted, *, note, require_active=False, check_modified=True):
    """原生作废、修订和留痕的一笔事务。单张同类型修订继承原单，多张重记按负责方提供的来源关联。"""
    actions = []
    for doctype, original in originals:
        cancel = {"op": "cancel", "doctype": doctype, "name": original["name"]}
        if require_active or check_modified:
            cancel["expected_modified"] = original["modified"]
        if require_active:
            cancel["require_active"] = True
        actions.append(cancel)
    for entry in submitted:
        doc = entry["doc"]
        if len(originals) == len(submitted) == 1 and originals[0][0] == entry["doctype"]:
            doc = {**doc, "amended_from": originals[0][1]["name"]}
        actions.append({**entry, "op": "submit", "doc": doc})
    if note:
        targets = ([(entry["doctype"], "$" + entry["ref"]) for entry in submitted]
                   + [(doctype, doc["name"]) for doctype, doc in originals])
        actions.extend({"op": "comment", "doctype": doctype, "name": name, "note": note}
                       for doctype, name in targets)
    return actions
