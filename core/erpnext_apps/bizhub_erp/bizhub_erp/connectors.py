"""连接器登记处：装着的应用各自带来哪些连接，叫什么、接上能干什么、一步步怎么接、断了怎么办。

每个应用在自己的 ``skills/<技能名>/connectors.json`` 里登记自己带来的，这里合到一起；页面、外部 AI 读的是同一份。
为什么放技能目录：账本官方接口会把技能目录连同手册一起交给外部 AI，客户让自己的 AI 帮着接时看得到同样的步骤。
只有说明，没有钥匙，也没有通不通（那个问后台）。
"""

import json
from pathlib import Path

import frappe


@frappe.whitelist(methods=["GET", "POST"])
def listing():
    found = []
    for app in frappe.get_installed_apps():
        for path in sorted(Path(frappe.get_app_source_path(app)).glob("skills/*/connectors.json")):
            found += json.loads(path.read_text(encoding="utf-8"))["connectors"]
    return found


@frappe.whitelist(methods=["POST"])
def scan_picture(url):
    """把平台给的扫码网址画成码，用官方自带的画法；只画，不存。"""
    from frappe.twofactor import get_qr_svg_code

    frappe.only_for("System Manager")
    return get_qr_svg_code(url).decode()
