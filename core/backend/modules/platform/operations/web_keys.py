"""连接器页填钥匙：大模型、企业微信、飞书、钉钉、微信群、邮箱。先试再存，存进账本官方的单（见 ``saved_keys``），用管理员本人的账号写，
存不存得进由账本管。只回“谁在什么时候填的”，任何回包、报错都不带钥匙。

大模型钥匙当场试，还真看一张图：服务商不认、连不上、看不了图的不存；没余额的存下并说明。“其他模型”看不了图也存，只拿来问答。
飞书、钉钉、会话存档能当场问平台，编号密钥不认就不存，还差哪一步照实说；企业微信机器人只有连上才知道，存下后由收件工人去连。邮箱由账本自己登录一遍，登不上就不存。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import random
import re
import socket
from typing import Any, NamedTuple

import httpx

from backend.config import settings
from backend.kernel.runtime import saved_keys
from backend.kernel.runtime.business_year import business_iso
from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

from . import agent_team_service
from .erpnext_client import LedgerError, LedgerUnavailable, refusal_text

_BALANCE_PATHS = {"kimi": "/users/me/balance", "deepseek": "/user/balance"}
# Kimi 有两种钥匙，长得一样、地址不同：开放平台按量付费的，和会员带的编程钥匙。挨个问，认哪边就用哪边，不让人选。
_KIMI_BASES = ("https://api.moonshot.cn/v1", "https://api.kimi.com/coding/v1")

_CHAT_ONLY = "只能问总管；看单还要再接一家会看图的"

# 各家编号、钥匙的样子：贴错时当场说出这是哪一种（所有者自己前后贴错过三次，每次都是另一种，#4795）。只认官方固定的开头和长度。
_LOOKS = (
    (r"sk-kimi-", "kimi", "Kimi 编程会员的钥匙"),
    (r"sk-[0-9a-f]{32}$", "deepseek", "DeepSeek 的钥匙"),
    (r"sk-[0-9A-Za-z]{48}$", "kimi", "Kimi 开放平台的钥匙"),
    (r"cli_[0-9a-z]+$", "feishu", "飞书的应用编号"),
    (r"ding[0-9a-z]{10,}$", "dingtalk", "钉钉的应用编号"),
    (r"ww[0-9a-z]{14,20}$", "wecom_archive", "企业微信的企业编号"),
    (r"aib[\w-]{8,}$", "wecom", "企业微信机器人的编号"),
)
# 收信服务器：看邮箱后缀就知道的几家；别的由管理员填。
_MAIL_HOSTS = {"163.com": "imap.163.com", "126.com": "imap.126.com", "yeah.net": "imap.yeah.net", "qq.com": "imap.qq.com",
               "foxmail.com": "imap.qq.com"}


def _chat_only(key: str) -> bool:
    """接了这家还读不了单：它默认给的型号看不了图，也没接别家会看图的。DeepSeek 默认是 V4 Pro，会看图的 V4.1 Flash 要自己到“助手”里选。"""
    return (saved_keys.KEY_PROVIDERS[key].group == "model" and not routing.model_ready(routing.GENERIC_READER)
            and not (settings.other_model_vision if key == "other" else key == "kimi"))


def list_keys() -> list[dict[str, Any]]:
    rows = []
    for key, provider in saved_keys.KEY_PROVIDERS.items():
        entry = settings.ledger_key(key)
        rows.append({
            "key": key, "label": provider.label, "group": provider.group,
            "fields": [{"key": name, "label": label} for name, label in provider.fields],
            "state": "saved" if entry else "server" if settings.key_on_server(key) else "empty",
            "saved_by": entry.get("saved_by"), "saved_at": business_iso(entry.get("saved_at")) if entry else None,
            "model": entry.get("model") or None, "base_url": (entry.get("base_url") or None) if key == "other" else None,
            "note": (_CHAT_ONLY if _chat_only(key) else _spare(key)) if entry or settings.key_on_server(key) else None,
        })
    return rows


def _spare(key: str) -> str | None:
    """“其他模型”接着、眼下却没轮到它：说清现在用的是哪家，免得填了以为没生效。"""
    main = routing.channel_of(settings.agent_model)
    if key != "other" or main == "other" or any(use["connector"] == "other" for use in model_use()):
        return None
    return f"接好了，眼下还没用上：现在用的是 {routing.CHANNEL_BY_ID[main].label}，它停用以后才轮到这家"


async def save_key(key: str, submitted: Any, *, erp: Any, actor: str) -> str:
    """返回存好后要告诉管理员的一句话；不能存的抛 ``ValueError``，原因可直接给人看。"""
    if key == "mail":
        return await _save_mailbox(submitted, erp=erp, actor=actor)
    if key == "lemon_invoice":
        return await _tax_fetch(erp, "save", payload=json.dumps(submitted if isinstance(submitted, dict) else {}))
    provider = _editable(key)
    values = []
    for place, (name, label) in enumerate(provider.fields):
        value = submitted.get(name) if isinstance(submitted, dict) else None
        value = value.strip() if isinstance(value, str) else ""
        if key == "other" and not place and not value and submitted.get("other_model_base_url") == settings.ledger_key(key).get("base_url"):
            value = str(settings.ledger_key(key).get("api_key") or "")  # 地址没变、只换型号，钥匙不用重贴；换了地址就要重贴，免得把钥匙发给另一家
        if not value:
            raise ValueError(f"请填写{label}")
        if len(value) > 400 or not value.isascii() or not value.isprintable() or " " in value:
            raise ValueError(f"{label}里有空格或中文，请只复制{label}本身")
        owner, what = _looks_like(value)
        # 编号的样子是固定的，认得准，贴错格当场拦；大模型的钥匙几家长得像，先让服务商认，不认了再说像哪一种。
        if owner and provider.group == "intake" and (owner != key or place):
            raise ValueError(f"“{label}”这一格贴的是{what}，没有保存。" + (
                "两格填反了，换过来再试" if owner == key else f"这一页要的是{provider.label}的，请照上面的步骤重新复制"))
        values.append(value)
    message = await _try_and_store(key, values, erp)
    if provider.group == "intake":
        from backend.modules.platform.message_operations.public import set_connector_switch
        from backend.modules.platform.source_ingress.public import report_intake_channel

        set_connector_switch(key=f"{key}_intake", enabled=True, actor=actor)
        report_intake_channel(key, "connecting")  # 旧钥匙的好坏不算数了
    return message


async def remove_key(key: str, *, erp: Any) -> str:
    """停用一家大模型：钥匙从账本里删掉。收件的停用只是暂停（见收件开关），钥匙留着，随时能再打开。"""
    if key == "lemon_invoice":
        return await _tax_fetch(erp, "remove")
    provider = _editable(key)
    if provider.group != "model":
        raise ValueError("没有这一项")
    if settings.key_on_server(key):
        raise ValueError(f"服务器配置里还有一份{provider.label}的钥匙，停了这份它就会顶上。请先在服务器上删掉")
    await _put(erp, "Flow Provider", provider.record, {"enabled": 0, "api_key": ""})
    await _reload()
    return f"已停用，账本里的{provider.label}钥匙已删除"


async def test_key(key: str, name: str, *, erp: Any) -> str:
    """试一下：拿存着的那把重新问一遍平台，什么都不改。不通的抛 ``ValueError``，原因可直接给人看。"""
    if key == "mail":
        await _login_mailbox(erp, name)
        return "通了：账本刚登录过这个邮箱，新来的带附件的邮件会自动读单"
    if key == "lemon_invoice":
        return await _tax_fetch(erp, "pull_bank" if name == "bank" else "save")
    provider = saved_keys.KEY_PROVIDERS.get(key)
    entry = settings.ledger_key(key) if provider else {}
    if provider is None or not entry and not settings.key_on_server(key):
        raise ValueError("还没接，先照步骤填好")
    values = [str(getattr(settings, field) or "") for field, _ in provider.fields]
    if provider.group == "model":
        return (await _try_model(key, values, str(entry.get("model") or ""))).message
    if key == "wecom":
        return "编号和密钥都填了。企业微信机器人要连上才知道通不通，看这一页最上面写的是不是“接通了”"
    if entry:  # 收件钥匙平时只给收件工人；这里用管理员本人的登录去取，只在这一次用
        values = [entry["client_id"], await _secret(erp, "Connected App", await _find(erp, "Connected App", provider.record))]
    _, missing = await _ask_platform(key, values)
    if missing:
        raise ValueError(missing)
    return f"{provider.label}认这个编号和密钥"


async def choose_model(key: str, model: str, *, erp: Any) -> str:
    """换一个型号：先用存着的钥匙真看一张图，看得清才换。"""
    provider = _editable(key)
    if provider.group != "model" or key == "other" or not settings.ledger_key(key):
        raise ValueError("先把钥匙填好，再选型号")
    tried = await _try_model(key, [str(getattr(settings, provider.fields[0][0]))], model)
    await _put_model(erp, provider, tried)
    await _reload()
    return tried.message


def model_use() -> list[dict[str, str]]:
    """现在读单、问答各用哪一家哪个型号（照生效的主模型）。没接通的、读单选了看不了图的都不列。"""
    rows = []
    for what, agents in (("读单", [row["agent_id"] for row in settings.agent_team_readers] or [routing.GENERIC_READER]),
                         ("问答", ["supervisor"])):
        for model in dict.fromkeys(routing.effective_route(agent)["primary_model"] for agent in agents if routing.model_ready(agent)):
            channel = routing.channel_of(model)
            rows.append({"what": what, "connector": channel, "vendor": routing.CHANNEL_BY_ID[channel].label,
                         "model": routing.model_spec(model).label})
    return rows


def _looks_like(value: str) -> tuple[str, str]:
    return next(((owner, what) for shape, owner, what in _LOOKS if re.match(shape, value)), ("", ""))


async def prepare_archive(*, erp: Any) -> dict[str, str]:
    """接会话存档前要登记到企业微信后台的两样：服务器地址和公钥。钥匙对只生成一次，私钥加密存在账本里。"""
    _editable("wecom_archive")
    name = await _find(erp, "Connected App", saved_keys.ARCHIVE_PRIVATE_KEY)
    private = await _secret(erp, "Connected App", name) if name else await _ask_wecom("new_private_key")
    if not name:
        await _put(erp, "Connected App", saved_keys.ARCHIVE_PRIVATE_KEY, {
            "client_id": "服务器生成", "client_secret": private, **_site("wecom_archive")})
    return {"address": await _ask_wecom("server_address"), "public_key": await _ask_wecom("public_key_of", private)}


async def start_scan(key: str) -> str:
    """扫码建机器人：要一张码，回码里的网址。"""
    from backend.modules.platform.source_ingress.public import channel_scan

    if _editable(key).group != "intake" or key == "wecom_archive":
        raise ValueError("这一家不能扫码建")
    return await channel_scan.start(key)


async def finish_scan(key: str, *, erp: Any, actor: str) -> str | None:
    """扫完没有：没扫完回 None；扫完了，把平台给的编号和密钥照手工填的一样验过再存。"""
    from backend.modules.platform.source_ingress.public import channel_scan

    provider = _editable(key)
    values = channel_scan.result(key)
    if values is None:
        return None
    message = await save_key(key, {name: value for (name, _), value in zip(provider.fields, values, strict=True)}, erp=erp, actor=actor)
    channel_scan.forget(key)
    return message


async def _ask_platform(key: str, values: list[str]) -> tuple[bool, str]:
    """问平台：（编号和密钥认不认, 还差哪一步）。企业微信机器人问不了，回（认, 空）。"""
    from backend.modules.platform.source_ingress.public import channel_check

    if key == "wecom_archive":
        return await _ask_wecom("check_archive", *values)
    try:
        return await channel_check.check(key, *values)
    except RuntimeError as exc:
        raise ValueError(str(exc)) from None


async def _save_mailbox(submitted: Any, *, erp: Any, actor: str) -> str:
    """接一个收单的邮箱，存进账本官方的“邮箱账户”。同一个地址再填一次就是换授权码。"""
    from backend.modules.platform.message_operations.public import set_connector_switch
    from backend.modules.platform.source_ingress.public import message_store

    if not message_store.mail_intake_configured():
        raise ValueError("这套系统的收件还没打开邮箱这一路，没有保存。请让装系统的人先打开")
    data = submitted if isinstance(submitted, dict) else {}
    address, server = (str(data.get(name) or "").strip().lower() for name in ("address", "server"))
    code = re.sub(r"\s", "", str(data.get("code") or ""))  # QQ 邮箱的授权码分四段显示，复制下来带空格
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address):
        raise ValueError("请填写完整的邮箱地址，像 name@163.com")
    if not code:
        raise ValueError("请填写授权码")
    server = server or _MAIL_HOSTS.get(address.rpartition("@")[2], "")
    if not server:
        raise ValueError("看不出这是哪一家的邮箱，请在上面选“别的邮箱”，把收信服务器也填上")
    try:
        (await asyncio.to_thread(socket.create_connection, (server, 993), 10)).close()
    except (OSError, UnicodeError):
        raise ValueError(f"服务器连不上 {server}，没有保存。请核对收信服务器的地址，再看服务器能不能上网") from None
    found = await _find(erp, "Email Account", address)
    # 收全部新信，不选官方默认的“只收未读”：同事先在手机上点开看过的信，那样就永远收不进来。
    values = {"password": code, "email_server": server, "incoming_port": "993", "use_imap": 1, "use_ssl": 1, "enable_incoming": 1,
              "email_sync_option": "ALL", "initial_sync_count": "100"}
    await _login_mailbox(erp, found, values if found else {
        **values, "email_id": address, "email_account_name": address, "imap_folder": [{"folder_name": "INBOX"}]})
    set_connector_switch(key="imap_intake", enabled=True, actor=actor)
    return "通了：从现在起，新来的带附件的邮件会自动读单"


async def _login_mailbox(erp: Any, name: str, values: dict[str, Any] | None = None) -> None:
    """存一次“邮箱账户”，账本官方会当场登录收信服务器，登不上就不让存。"""
    try:
        if name:
            await erp.update("Email Account", name, values or {"enable_incoming": 1})
        else:
            await erp.insert("Email Account", values)
    except LedgerUnavailable:
        raise ValueError("账本去登录这个邮箱，没等到回话。请核对收信服务器的地址，过一会儿再试一次") from None
    except LedgerError as exc:
        if exc.status_code in (401, 403):
            raise
        raise ValueError(f"邮箱不让登录{'，没有保存' if values else ''}。先看是不是填成了登录密码，这里要填授权码（改过邮箱密码，旧授权码就作废，"
                         f"要重新生成）；再看网页邮箱里有没有打开 IMAP 收信，只打开 POP3 不行。邮箱那头的原话：{refusal_text(exc)[:160]}") from None


async def _tax_fetch(erp: Any, action: str, **values: Any) -> str:
    # 复用外层 _key_ledger 的权限、断线和业务拒绝处理。
    message = await erp.call(f"bizhub_erp.tax_fetch.{action}", **values)
    await _reload()
    return str(message)


async def _ask_wecom(name: str, *args: str) -> Any:
    from backend.modules.platform.source_ingress.public import wecom_archive_receiver

    try:
        return await asyncio.to_thread(getattr(wecom_archive_receiver, name), *args)
    except RuntimeError as exc:
        raise ValueError(str(exc)) from None


def _editable(key: str) -> saved_keys.KeyProvider:
    provider = saved_keys.KEY_PROVIDERS.get(key)
    if provider is None:
        raise ValueError("没有这一项")
    if (settings.key_on_server(key) and not settings.ledger_key(key)
            or key == "wecom_archive" and not settings.erpnext_ingress_user):
        raise ValueError(f"{provider.label}的钥匙写在服务器配置里，要在服务器上改")
    return provider


async def _try_and_store(key: str, values: list[str], erp: Any) -> str:
    provider = saved_keys.KEY_PROVIDERS[key]
    if provider.group == "model":
        # 换钥匙时留着管理员挑过的型号；新钥匙没有这个型号才重挑。
        tried = await _try_model(key, values, str(settings.ledger_key(key).get("model") or ""))
        await _put(erp, "Flow Provider", provider.record, {"enabled": 1, "api_key": values[0], "base_url": tried.base})
        if tried.model:
            await _put_model(erp, provider, tried)
        message = tried.message
    else:
        if key == "wecom_archive" and not await _find(erp, "Connected App", saved_keys.ARCHIVE_PRIVATE_KEY):
            raise ValueError("请先把这一页的公钥登记到企业微信后台，再填编号和密钥")
        known, missing = await _ask_platform(key, values)
        if not known:
            raise ValueError(f"{missing}。没有保存")
        await _put(erp, "Connected App", provider.record, {"client_id": values[0], "client_secret": values[1], **_site(key)})
        message = f"编号和密钥都对，已存好。还差一步：{missing}" if missing else f"已存好，正在连{provider.label}，半分钟内这一页会说连没连上"
    await _reload()
    if not settings.ledger_key(key):
        raise ValueError("钥匙存进账本了，但后台读不到，还用不了。请让装系统的人核对账本里读单服务账号的角色")
    return message


def _site(key: str) -> dict[str, str]:
    """账本后台把这两格设成必填，空着的话在那里点开就存不了；收单用不上，填那一家开放平台的网址。"""
    return dict.fromkeys(("authorization_uri", "token_uri"), saved_keys.KEY_PROVIDERS[key].site)


async def _put_model(erp: Any, provider: saved_keys.KeyProvider, tried: _Tried) -> None:
    """只记“用哪个型号、看不看得了图”，不启用：启用了官方助手就能拿它聊天。看不看得了图用官方调用库自己的写法记，它不会发给服务商。"""
    await _put(erp, "Flow Model", f"BizHub {provider.record}", {
        "enabled": 0, "provider": provider.record, "model_id": f"{provider.record}/{tried.model}",
        "extra_params": json.dumps({"model_info": {"supports_vision": tried.sees}})})


# 账本里各种单按哪一栏认、哪一栏是密码
_RECORDS = {"Email Account": ("email_id", "password"), "Flow Provider": ("provider", "api_key"), "Flow Model": ("title", ""), "Connected App": ("provider_name", "client_secret")}


async def _find(erp: Any, doctype: str, record: str) -> str:
    rows = await erp.list(doctype, fields=["name"], filters=[[_RECORDS[doctype][0], "=", record]], order_by="creation asc", limit_page_length=1, live=True)
    return rows[0]["name"] if rows else ""


async def _secret(erp: Any, doctype: str, name: str) -> str:
    return str(await erp.read_method_get("frappe.client.get_password", doctype=doctype, name=name, fieldname=_RECORDS[doctype][1]) or "")


async def _put(erp: Any, doctype: str, record: str, values: dict[str, Any]) -> None:
    """有就改、没有就建；存了密钥的再取回来比一次。"""
    title, secret = _RECORDS[doctype]
    if name := await _find(erp, doctype, record):
        await erp.update(doctype, name, values)
    else:
        name = (await erp.insert(doctype, {title: record, **values}))["name"]
    if values.get(secret) and await _secret(erp, doctype, name) != values[secret]:
        raise ValueError("账本里存下的和填的对不上，没有生效，请再填一次")


async def _reload() -> None:
    await asyncio.to_thread(settings.refresh_ledger_keys)
    agent_team_service.forget_channel_status()


class _Tried(NamedTuple):
    base: str      # 用哪个地址
    model: str     # 用哪个型号
    message: str   # 告诉管理员的话
    sees: bool = True


async def _try_model(key: str, values: list[str], wanted: str = "") -> _Tried:
    """试一把大模型钥匙。``wanted`` 是管理员点名的型号，没点名就替他挑。"""
    if key == "other":
        return await _try_other(*values)
    secret, label = values[0], saved_keys.KEY_PROVIDERS[key].label
    configured = str(getattr(settings, routing.CHANNEL_BY_ID[key].base_url_field))
    async with httpx.AsyncClient(timeout=agent_team_service.PROBE_TIMEOUT_SECONDS, trust_env=False) as client:
        result: dict[str, Any] = {}
        for base in dict.fromkeys(filter(None, (configured, *(_KIMI_BASES if key == "kimi" else ())))):
            result = await agent_team_service.probe_channel(client, base, secret)
            if result["status"] != "rejected":
                break
        if result["status"] == "rejected":
            owner, what = _looks_like(secret)
            raise ValueError(f"{label} 不认这把钥匙。" + (f"看样子这是{what}，请换成 {label} 的" if owner and owner != key else
                             "开放平台和编程会员两边都问过了。多半没复制完整，或者在 Kimi 那边已经删了；国际站（platform.kimi.ai）的不能用。重新建一把再贴"
                             if key == "kimi" else "多半没复制完整，或者在那边已经删了。重新建一把再贴"))
        if result["status"] != "ok":
            raise ValueError(f"服务器连不上 {label}（{result['detail_zh']}）。先看服务器能不能上网，再试一次，钥匙不用重新建")
        broke = await _no_balance(client, base.removesuffix("/v1") if key == "deepseek" else base, key, secret)
        model, ability = "", _CHAT_ONLY if _chat_only(key) else "能问总管"
        if key == "kimi":
            seeing = [row["id"] for row in result["listed"] if row.get("supports_image_in")]
            model = wanted if wanted in seeing else _kimi_model(result["listed"])
            if not model:
                raise ValueError("这把 Kimi 钥匙没有能看照片的型号，用不了。请到 Kimi 开放平台开通后再填")
            if not broke:
                ability = f"给它看了一张写着 {await _look_at_picture(client, base, secret, model, label)} 的图，它念对了。用的型号是 {model}"
    if broke:
        return _Tried(base, model, f"钥匙是对的，已存好。但 {label} 账户里没有钱，充值后才能用；充好值不用再贴，点“试一下”就行")
    return _Tried(base, model, f"通了：{ability}")


async def _try_other(secret: str, base: str, model: str) -> _Tried:
    """别家的接口：不问型号表（各家有的没有、有的格式不一样），直接给它看一张图。不行再问一句文字，答得上就只拿来问答。
    两次都带着一个查账工具：总管和读单都要靠它，不支持的当场就会被拒，不等真单来了才发现。"""
    base = base.rstrip("/").removesuffix("/chat/completions")
    if not re.match(r"https?://[^/?#]+", base):
        raise ValueError("接口地址要以 https:// 开头，请照服务商说明里的那一段整个复制，没有保存")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-:./]*", model):
        raise ValueError("型号请照服务商型号表里的编号抄，只有字母、数字和 - . : /，没有保存")
    digits, picture = _picture()
    tools = [{"type": "function", "function": {"name": "find_record", "description": "查账本里的单据", "parameters": {"type": "object", "properties": {}}}}]
    async with httpx.AsyncClient(trust_env=False) as client:
        for content, wait in ((picture, 25), ("请回复：好", 15)):
            try:
                response = await _ask(client, base, secret, model, content, wait, tools=tools)
            except httpx.TimeoutException:
                raise ValueError("这个地址半分钟没有回话，没有保存。过几分钟再试一次；还不行就核对接口地址") from None
            except (httpx.HTTPError, httpx.InvalidURL):
                raise ValueError("服务器连不上这个地址，没有保存。先核对接口地址，再看服务器能不能上网") from None
            if response.status_code in (200, 401):
                break
    if response.status_code == 401:
        raise ValueError("对方不认这把钥匙，没有保存。多半没复制完整；同一家的按量付费和包月套餐，钥匙和接口地址要配成一对")
    if response.status_code != 200:
        raise ValueError(f"对方没让用，没有保存。先核对型号和接口地址，再看账户里有没有钱、这个型号开通了没有。对方的原话：{_their_words(response, secret)}")
    answer = _answer(response)
    if not answer:
        raise ValueError("这个地址回的不是大模型的话，没有保存。多半接口地址少抄了后半截，请照服务商说明整段复制")
    if digits in answer:
        return _Tried(base, model, f"通了：给它看了一张写着 {digits} 的图，它念对了")
    return _Tried(base, model, "通了，能问总管。给它看了一张图，它看不了或者没念对，所以不拿它读单；读单请换一个会看图的型号，或者再接一家", False)


def _their_words(response: httpx.Response, secret: str) -> str:
    try:
        error = response.json().get("error")
        words = str(error.get("message") if isinstance(error, dict) else error or "")
    except (ValueError, AttributeError):
        words = ""
    return (words or f"错误 {response.status_code}").replace(secret, "……")[:160]


def _kimi_model(listed: list[dict[str, Any]]) -> str:
    """能看图的型号里先挑我们用过的（读得准不准核过），没有再挑最新的；高速版另计价，不替客户选。"""
    seeing = {str(row.get("id")): int(row.get("created") or 0) for row in listed
              if row.get("supports_image_in") and "highspeed" not in str(row.get("id"))}
    used = [spec.model_id for spec in routing.MODELS if spec.channel_id == "kimi" and spec.model_id in seeing]
    return used[0] if used else max(seeing, key=seeing.__getitem__, default="")


def _picture() -> tuple[str, list[dict[str, Any]]]:
    """画一张写着五个数字的图让它念，回（那几个数字，连图带问的话）。型号表上写着能看图不算数，念对了才算。"""
    from PIL import Image, ImageDraw, ImageFont

    digits = "".join(random.choices("23456789", k=5))
    picture, stream = Image.new("RGB", (220, 80), "white"), io.BytesIO()
    ImageDraw.Draw(picture).text((20, 12), digits, fill="black", font=ImageFont.load_default(48))
    picture.save(stream, "PNG")
    return digits, [{"type": "text", "text": "图里写的数字是什么？只回数字。"}, {"type": "image_url", "image_url": {
        "url": f"data:image/png;base64,{base64.b64encode(stream.getvalue()).decode()}"}}]


async def _ask(client: httpx.AsyncClient, base: str, secret: str, model: str, content: Any, wait: int = 25, **more: Any) -> httpx.Response:
    return await client.post(f"{base.rstrip('/')}/chat/completions", timeout=wait, headers={
        "Authorization": f"Bearer {secret}", "User-Agent": agent_team_service.USER_AGENT},
        json={"model": model, "messages": [{"role": "user", "content": content}], "max_tokens": 2000, **more})


def _answer(response: httpx.Response) -> str:
    try:
        return str(response.json()["choices"][0]["message"].get("content") or "") if response.status_code == 200 else ""
    except (ValueError, LookupError, TypeError, AttributeError):
        return ""


async def _look_at_picture(client: httpx.AsyncClient, base: str, secret: str, model: str, label: str) -> str:
    digits, content = _picture()
    try:
        answer = _answer(await _ask(client, base, secret, model, content))
    except httpx.HTTPError:
        answer = ""
    if not answer:
        raise ValueError(f"钥匙是对的，但让 {label} 看一张试拍的图时没等到回答。请过几分钟再试一次")
    if digits not in answer:
        raise ValueError(f"钥匙是对的，但 {label} 没看清一张试拍的图，读不了单据。请换一个型号，或者换一家")
    return digits


async def _no_balance(client: httpx.AsyncClient, base: str, key: str, secret: str) -> bool:
    """余额查得到且用不了才算没余额；查不到（接口没有、一时不通）不拦，真没钱时总管会照实说。"""
    try:
        response = await client.get(base.rstrip("/") + _BALANCE_PATHS[key], headers={
            "Authorization": f"Bearer {secret}", "User-Agent": agent_team_service.USER_AGENT})
        data = response.json() if response.status_code == 200 else {}
        if key == "deepseek":
            return data.get("is_available") is False
        balance = (data.get("data") or {}).get("available_balance")
        return balance is not None and float(balance) <= 0
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return False
