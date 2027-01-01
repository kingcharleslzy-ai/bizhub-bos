"""连接用的钥匙：大模型的存在官方“模型服务商”（Flow Provider），收件的存在官方“已连接应用”（Connected App）。
两种单的钥匙栏都是官方的密码栏：加密存、列表和导出看不到，看得到最近一次是谁、哪天填的，备份跟着账本走。

这里只给后台取用，不另存一份。为什么不直接用官方取密码的接口：那个只认系统管理员，后台服务账号不该有那么大的权。
按账号分两份，只回下面点了名的几条：
- 读单账号取大模型的；收件的只告诉它“填没填、谁哪天填的”（网页拿它显示状态，值班工人因此也碰不到收件钥匙）；
- 收件账号取收件的。
别的账号回空，不报错：没把钥匙搬进账本的站点，后台照常来问，照常用服务器上写着的。
"""

import frappe
from frappe.utils.password import get_decrypted_password

MODEL_PROVIDERS = ("moonshot", "deepseek", "custom_openai")
INTAKE_APPS = ("企业微信收单", "飞书收单", "钉钉收单", "微信群收单", "微信群收单私钥")
LEDGER_APPS = ("柠檬云取票",)  # 账本自己拿来取票的：谁来问都只说“谁哪天填的”，不给钥匙


@frappe.whitelist(methods=["GET"])
def read_keys():
    roles, found = set(frappe.get_roles()), {}
    reader, intake = "BizHub 读单服务" in roles, "BizHub 收件服务" in roles
    if reader:
        for name in MODEL_PROVIDERS:
            row = frappe.db.get_value("Flow Provider", {"name": name, "enabled": 1}, ["base_url", "modified", "modified_by"], as_dict=True)
            if row and (key := _secret("Flow Provider", name, "api_key")):
                model = frappe.db.get_value("Flow Model", f"BizHub {name}", ["model_id", "extra_params"], as_dict=True) or frappe._dict()
                info = frappe.parse_json(model.extra_params or "{}").get("model_info") or {}
                found[name] = {"api_key": key, "base_url": row.base_url, "model": (model.model_id or "").removeprefix(f"{name}/"),
                               "vision": info.get("supports_vision"), **_saved(row)}
    if reader or intake:
        for label in (*INTAKE_APPS, *LEDGER_APPS):
            row = frappe.db.get_value("Connected App", {"provider_name": label}, ["name", "client_id", "modified", "modified_by"],
                                      as_dict=True, order_by="creation asc")
            if row and (key := _secret("Connected App", row.name, "client_secret")):
                found[label] = {"client_id": row.client_id, **({"client_secret": key} if intake and label in INTAKE_APPS else {}), **_saved(row)}
    return found


def _secret(doctype, name, field):
    return get_decrypted_password(doctype, name, field, raise_exception=False)


def _saved(row):
    return {"saved_by": frappe.utils.get_fullname(row.modified_by), "saved_at": str(row.modified)}
