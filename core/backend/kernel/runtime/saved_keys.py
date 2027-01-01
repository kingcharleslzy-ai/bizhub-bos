"""网页上填的钥匙存在账本里：大模型的在官方“模型服务商”，收件的在官方“已连接应用”，加密，看得到最近一次是谁、哪天填的。

为什么存账本：所有者 12-24 定“钥匙改为加密存在账本里”（以前存服务器文件；经过见 #4825）。
后台用服务账号来取，取到只放内存。账本里有的那家以账本为准；没有的照旧用服务器配置（环境变量），一点不动。
哪个账号取得到哪几条，由账本那头判，见 ``bizhub_erp.connection_keys``；补进设置见 ``backend.config.Settings.refresh_ledger_keys``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class KeyProvider:
    label: str
    group: str                            # model / intake / ledger（账本自己用的，后台只知道谁哪天填的）
    record: str                           # 账本里那条的名字
    fields: tuple[tuple[str, str], ...]   # (Settings 栏名, 页面上的叫法)；收件的依次是编号、密钥
    site: str = ""                        # 那一家的开放平台

    @property
    def columns(self) -> tuple[str, ...]:
        return ("api_key",) if self.group == "model" else ("client_id", "client_secret")


KEY_PROVIDERS: dict[str, KeyProvider] = {
    # 排在 Kimi 前面：两家都填时主模型记的是 Kimi（读得准不准核过），这家留着给管理员点名用。
    "other": KeyProvider("其他模型", "model", "custom_openai", (
        ("other_model_api_key", "钥匙"), ("other_model_base_url", "接口地址"), ("other_model_id", "型号"))),
    "kimi": KeyProvider("Kimi", "model", "moonshot", (("kimi_code_api_key", "钥匙"),)),
    "deepseek": KeyProvider("DeepSeek", "model", "deepseek", (("deepseek_api_key", "钥匙"),)),
    "wecom": KeyProvider("企业微信", "intake", "企业微信收单", (
        ("wecom_supervisor_bot_id", "机器人编号"), ("wecom_supervisor_bot_secret", "机器人密钥")), "https://work.weixin.qq.com"),
    "feishu": KeyProvider("飞书", "intake", "飞书收单", (
        ("feishu_app_id", "应用编号（App ID）"), ("feishu_app_secret", "应用密钥（App Secret）")), "https://open.feishu.cn"),
    "dingtalk": KeyProvider("钉钉", "intake", "钉钉收单", (
        ("dingtalk_client_id", "应用编号（Client ID）"), ("dingtalk_client_secret", "应用密钥（Client Secret）")), "https://open.dingtalk.com"),
    "wecom_archive": KeyProvider("微信群（会话存档）", "intake", "微信群收单", (
        ("wecom_archive_corp_id", "企业编号（CorpID）"), ("wecom_archive_secret", "存档密钥（Secret）")), "https://work.weixin.qq.com"),
    "lemon_invoice": KeyProvider("柠檬云", "ledger", "柠檬云取票", ()),
}
# 会话存档解密用的私钥由服务器生成，单独存一条：停用再接时不用重新登记公钥，页面只给得出公钥。
ARCHIVE_PRIVATE_KEY = "微信群收单私钥"
_MODEL_FIELDS = {"kimi": ("kimi_code_base_url", "agent_model", "business_agent_wechat_visual_model"),
                 "deepseek": ("deepseek_base_url",), "other": ("other_model_base_url", "agent_model", "other_model_id")}
# 账本可能改到的设置栏；没填时要退回服务器上写的值，所以启动时先记一份。
SETTING_NAMES = (*(name for provider in KEY_PROVIDERS.values() for name, _ in provider.fields),
                 *dict.fromkeys(name for names in _MODEL_FIELDS.values() for name in names), "wecom_archive_private_key", "other_model_vision")


def fetch(base_url: str, site: str, token: str) -> dict[str, dict[str, Any]]:
    """拿这把服务钥匙去账本取它看得到的几条；连不上、被拒、答得不对都抛错，由调用方沿用上次取到的。"""
    import httpx

    response = httpx.get(f"{base_url.rstrip('/')}/api/method/bizhub_erp.connection_keys.read_keys", timeout=5, trust_env=False,
                         headers={"Authorization": f"token {token}", "Accept": "application/json", **({"Host": site} if site else {})})
    response.raise_for_status()
    rows = response.json().get("message")
    return {name: row for name, row in rows.items() if isinstance(row, dict)}


def entry(key: str, rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """这家在账本里填好的那一条；没填、没填齐回空。"""
    row = rows.get(KEY_PROVIDERS[key].record) or {}
    if KEY_PROVIDERS[key].group == "intake" and not row.get("client_id") or key == "wecom_archive" and ARCHIVE_PRIVATE_KEY not in rows:
        return {}
    return row


def setting_values(rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """账本里填好的几家换成设置栏；只看得到“填没填”、看不到密钥的那几条不算。"""
    values: dict[str, Any] = {}
    for key, provider in KEY_PROVIDERS.items():
        row = entry(key, rows)
        if not row.get(provider.columns[-1]):
            continue
        values.update({name: row[column] for (name, _), column in zip(provider.fields, provider.columns)})
        if key == "wecom_archive":
            values["wecom_archive_private_key"] = rows[ARCHIVE_PRIVATE_KEY]["client_secret"]
        if key == "other":
            values["other_model_vision"] = bool(row.get("vision"))
        base, *models = _MODEL_FIELDS.get(key, ("",))
        values.update({name: value for name, value in ((base, row.get("base_url")), *((name, row.get("model")) for name in models)) if value})
    return values
