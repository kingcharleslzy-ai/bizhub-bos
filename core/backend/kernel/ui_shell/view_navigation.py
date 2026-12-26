"""Which pages belong to which left-menu item (build-time source data only).

The menu itself (order, label, icon, dividers) is ERPNext's own ``Sidebar`` record, shipped as a file by each
app: ``erpnext_apps/<app>/<app>/sidebar/``. A menu row and a module here share one key. A module says which
second-level tabs it holds (``section_catalog``) and which addresses light it up; a customer layer adds its
own modules. Pages place themselves into modules through their ``nav`` placement. The page catalog generator
``scripts/architecture/generate_view_catalog.py`` joins the three; no runtime code imports this module.
"""

from __future__ import annotations

from typing import Any

VIEW_NAV_MODULES: dict[str, dict[str, Any]] = {
    # 11-30 所有者批：要你办、消息（微信群和邮件）、公司动态是一条链上的事，合成一个“工作台”，三个页签共用一张事件卡。
    "workbench": {"section_catalog": "section.workbench", "active_prefixes": ["/messages"]},
    # 员工手动录入（事项 #220）：老板、主管从侧栏进录入工作台；只有录入权的账号不走侧栏，直接落到录入页。
    # 每个档案都登记，靠录入权（entry.write）门控：开关 BIZHUB_MANUAL_ENTRY_ENABLED 关着谁都没有这项权，侧栏不出、直访被拦；
    # 企业档案想开时只改站点环境、不改代码（所有者 12-13），所以不再只挂独立商贸档案。
    "entry": {"active_prefixes": ["/entry"]},
    "sales": {"section_catalog": "section.sales", "active_prefixes": ["/sales"]},
    "procurement": {"section_catalog": "section.procurement", "active_prefixes": ["/procurement"]},
    "inventory": {"section_catalog": "section.inventory", "active_prefixes": ["/inventory"]},
    "logistics": {"section_catalog": "section.logistics", "active_prefixes": ["/logistics"]},
    # W54：办公室（考勤 · 日报 · 用电）；用电从运行预警挪来，地址不变。
    "office": {"section_catalog": "section.office", "active_prefixes": ["/attendance", "/office", "/ops/electricity"]},
    # 12-24 所有者点头的“定制”：助手、规则、连接器、插件四个页签并成左边一项，原来的“智能助手”“规则地图”两项
    # 和设置里的“连接器中心”收进来，旧地址自动跳过来。页签由 CustomizeFrame.vue 画，各页权限照旧，
    # 左边这一项落到本人能开的第一个页签（landing 的先后）。
    "customize": {"active_prefixes": ["/customize"]},
}
