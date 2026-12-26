"""Settings belongs to the shared application shell in every profile."""

from scripts.architecture.view_catalog import view_entry, view_param

VIEW_CATALOG_ENTRIES = (
    view_entry(
        "shell.settings", "设置", ("系统设置", "我的账号", "个人账号", "界面设置", "外观", "团队成员", "成员和权限", "备份和版本"), "设置小窗口：我的账号、外观、这台电脑、成员和权限、备份和版本。", "settings",
        params=(view_param("tab", "enum", values=("account", "appearance", "device", "team", "system", "remote")),),
        no_sources_reason="账号、外观、本机、成员和备份版本的设置，没有账本里的业务数字。",
    ),
)

# 仅独立商贸档案挂载的路由和导航。企业档案有自己的首页和办事入口，不能混入共用条目。
STANDALONE_NAV_MODULES = {
    "home": {"active_prefixes": ["/home"]},
    "opening": {"active_prefixes": ["/opening"]},
    # 人事（业务块 hr，企业配置明确开了才显示）。
    "hr": {"active_prefixes": ["/hr"]},
}
