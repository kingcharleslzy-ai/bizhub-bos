"""This module's management view catalog entries (build-time source data only).

The pages this module owns, as the command palette / director may open them, in
customer-neutral wording. The generator collects every enabled module's entries; an
enterprise layer only adds its own views and overrides wording field by field
(``scripts/architecture/view_catalog.py:merge_view_catalog_entries``); see
``docs/current-contracts/display-names.md``.
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.view_catalog import list_source, view_nav as _nav, view_param as _param, view_entry as _view


def _history(module: str) -> dict[str, Any]:
    """``history=<module>``: the module page shows that module's archived anomalies."""

    return _param("history", "enum", values=(module,), aliases={"历史异常": module})


# 页面照“怎么定制”目录（skills/customize/catalog.json）认栏位、念成人话；这里是同一份官方改动记录的第一页（页面 60 条起，再看更早的只是加大条数）。
# 新建和删掉的不在里面：照助手单子自己的建立时间和官方“已删除的单据”。改动里带规矩原文，标 owner_only。
_CHANGES = list_source(
    "changes", "官方改动记录：哪张单、谁、什么时候、每一栏改前改后，最新的在前", "Version",
    fields=("name", "ref_doctype", "docname", "owner", "creation", "data"),
    filters={"ref_doctype": ["in", ["Accounts Settings", "Buying Settings", "Selling Settings", "Stock Settings",
                                    "System Settings", "Custom Sidebar", "Flow Agent"]]},
    order_by="creation desc", limit=60, owner_only=True)


VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    # 12-06 所有者定：智能助手是一栋办公楼，每位助手一间房；原“运行预警”两页并进来——
    # 运行状态在设备间，微信推送在总监室，旧地址路由转址（见 frontend/src/router/index.ts）。
    _view("operations.agents", "智能助手", ("AI 团队", "AI助手", "助手名册", "模型调度", "模型库", "模型用量", "每日用量", "思考等级", "加助手", "agent team"),
          "系统里在岗的 AI 助手（一栋办公楼，每位助手一间房）：谁正在干什么，各自用哪个主模型、备用模型和思考等级、"
          "线上提示词、纠错经验和工具；老板在这里加一位助手、定它管什么、谁能找它；出问题的运行状态钉在页顶。", "agent-team",
          params=(_param("tab", "enum", values=("models",), aliases={"模型库": "models", "每日用量": "models"}),
                  _param("open", "string"),
                  _history("system")),
          nav=_nav("customize", "助手", badge_key="ai", landing_rank=0, landing_badge_key="ai"),
          no_sources_reason="AI 助手的模型、提示词和运行状态，读系统自己的运行记录，没有账本里的业务数字。"),
    _view("operations.supervisor", "设备间", ("运行状态", "运行预警", "预警", "报警摘要", "健康覆盖", "外部采集", "同步状态", "模型渠道",
                                            "supervisor alerts", "external sync"),
          "智能助手页的设备间：各模型渠道通不通、用了多少；收群消息、后台和外面拉来的数据（物流、考勤、邮件、电费、发票等）"
          "一行一项，出事的标红；近 7 天出过的错。", "agent-team",
          kind="subview", route_query={"agent": "models"}, parent_view_id="operations.agents",
          params=(_param("sel", "string"),),
          no_sources_reason="各模型渠道和后台采集通不通，读系统运行状态，没有账本里的业务数字。"),
    _view("operations.wechat", "微信推送", ("推送记录", "微信推送记录", "早晚报", "告警记录", "总监室", "wechat pushes"),
          "智能助手页的总监室：微信里问系统、主动发微信通不通；系统发到微信的早晚报、早上考勤、问你确认和告警，"
          "一件事一行（主、备微信合并），按天折叠，可按类型看。", "agent-team",
          kind="subview", route_query={"agent": "director"}, parent_view_id="operations.agents",
          params=(_param("type", "enum", values=("brief", "attendance", "confirm", "alert"),
                         aliases={"早晚报": "brief", "早报": "brief", "晚报": "brief", "考勤": "attendance",
                                  "问你确认": "confirm", "确认": "confirm", "告警": "alert"}),),
          no_sources_reason="发到微信的推送记录和通不通，读系统推送记录，没有账本里的业务数字。"),
    _view("operations.rules", "规则", ("规则页", "规矩", "规则地图", "写给助手的规矩", "生长规则", "加工规则", "销售规则", "采购规则", "库存规则", "物流规则", "rule map"),
          "一张单从头到尾一条链：消息从哪来、哪位助手看、照哪些规矩认、写成哪张单、账本把哪几道关、直接记还是先给人看。who 换助手，type 换单子（每种单都看用 every）；"
          "值班台、总管这些不读单的也看得到它们照哪些规矩。每条分得出是老板加的、我们做的还是 ERPNext 自带的，点开看原话和怎么改。带 all=1、src、q 时是二级“看全部”：账本自带设置（库存、财务、销售、采购设置的现值，表单定制，定价规则）、"
          "账本事务防线（保存、提交、作废时会拦下的检查）、AI 技能与关注门槛，可按类看、按关键词搜。", "module-rules",
          params=(_param("src", "enum", values=("official", "guard", "skill"),
                         aliases={"账本自带": "official", "账本自带设置": "official", "官方自带": "official",
                                  "事务防线": "guard", "账本事务防线": "guard", "防线": "guard",
                                  "技能": "skill", "技能手册": "skill", "岗位手册": "skill"}),
                  _param("q", "string"), _param("who", "string"), _param("type", "string"),
                  _param("all", "enum", values=("1",), aliases={"全部": "1", "看全部": "1"})),
          nav=_nav("customize", "规则", landing_rank=1),
          no_sources_reason="现在生效的设置、检查和规矩，是规则不是业务数字。"),
    _view("operations.changes", "改过什么", ("定制记录", "改动记录", "谁改的设置", "撤回设置", "change log"),
          "定制里改过的，新的在前：开关、助手、写给助手的规矩、左边菜单、哪种单先看再记。写着谁、什么时候、从什么改成什么；管理员能撤回。",
          "customize-changes",
          sources=(_CHANGES,)),
    _view("operations.own_ai", "让我的 AI 来改", ("接自己的AI", "外面的AI", "WorkBuddy", "插件包", "own ai"),
          "让 WorkBuddy、Codex 这类自己的 AI 连上账本照手册来改：要给它的地址和一句话、它能改什么、改完在“改过什么”里都看得到。",
          "customize-own-ai",
          no_sources_reason="怎么接的步骤，没有账本里的业务数字。"),
    _view("operations.connectors", "连接器", ("连接器中心", "接大模型", "填钥匙", "接微信", "接飞书", "接钉钉", "接邮箱", "推送开关", "connectors"),
          "定制里的连接器页：大模型、从哪收单、往哪提醒、跟着插件来的，各自通不通；点进去每个一页，写着一步步怎么接、断了怎么办。",
          "customize-connectors",
          params=(_param("open", "enum", values=("kimi", "deepseek", "other", "direct", "wecom", "feishu", "dingtalk", "wecom_archive", "mail", "popup"),
                         aliases={"大模型": "kimi", "其他模型": "other", "通义": "other", "智谱": "other", "豆包": "other", "拍照上传": "direct", "企业微信机器人": "wecom", "飞书": "feishu", "钉钉": "dingtalk",
                                  "微信群": "wecom_archive", "会话存档": "wecom_archive", "邮箱": "mail", "电脑弹窗": "popup"}),),
          nav=_nav("customize", "连接器", landing_rank=2),
          no_sources_reason="连接通不通、开没开，读系统运行状态，没有账本里的业务数字。"),
    _view("operations.plugins", "插件", ("插件页", "插件市场", "装了什么插件", "还能装什么", "外部数据插件", "plugins"),
          "定制里的插件市场：装着的、能装的、可以照公司现做的，各能干什么、谁做的、带来哪些页面和助手；点进去写着停了会怎样、怎么装。", "customize-plugins",
          params=(_param("open", "string"),),
          nav=_nav("customize", "插件", landing_rank=3),
          no_sources_reason="装着哪些插件、开没开，读系统运行状态，没有账本里的业务数字。"),
)
