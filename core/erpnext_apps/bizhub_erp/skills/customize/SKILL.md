---
name: customize
description: 怎么定制必知 BOS。老板要加助手、藏或挪左边菜单、加一条规矩、拨账本开关、接连接器，要按箱进按包卖、满多少打折、哪个岗位看不到哪一栏，或者问改过什么、要撤回时，先读这本再动手。
license: GPL-3.0-or-later
compatibility: Frappe/ERPNext v16，经 /api/v2/mcp 连接
allowed-tools: search_doctypes get_doctype_schema list_documents get_document create_document update_document delete_document call_method
---

# 怎么定制

写给第一次连进来的 AI。能改的都在账本自己的单据里，用官方接口读和存；页面上点、跟总管说、您来改，改的是同一处。

## 每次都这样做

1. **先读现在的值**，再说要改什么。
2. **先给人看，等他点头再存**：哪一项、现在是什么、改成什么、改了会怎样（目录里 `impact` 写着后果）。他说“改吧”之前一个字都不存。
3. **存的时候带上刚读到的 `modified`**。报时间不符（TimestampMismatchError），就是别人刚改过：重读一遍，再给他看。
4. **存完再读一遍**，告诉他改成了什么、怎么撤回。
5. 报没有权限，就照实说他的账号改不了这一项。不换账号，不绕道，不去加岗位。
6. 规矩行首写着“（停用）”的不照做；写着“（只给某某）”的只有那一位照做。
7. **不在聊天里收钥匙、密码、验证码**。他贴出来了，就请他去后台作废那一把再重建。
8. **目录里没有、账本自带能设的，也给他改**，照下面“目录里没有的，用账本自带的设”那一节。不建新的单据类型和栏位，不写代码。动别人的账号和岗位，要老板本人这一次亲口说了是谁、改成什么。真做不到的，就说做不到。

您用谁的账号登录，“改过什么”里记的就是谁。老板想分清是人改的还是 AI 改的，请他给 AI 单开一个账号，再用那个账号连。

## 要另外搭页面、报表、单据的

先看工作区、单据看板和已有报表能否满足。要在必知菜单加一页，照同版安装包 `plugins/bizhub-core/docs/generic-bos-kit/customization.md` 的「客户给自己加一页」从头做。完整配置在安装包的 `examples/customer-page.json`，可选项看本目录 `catalog.json` 的 `pages`。已有包只追加一页，保留其他设置。试装不等于切换，获准后才切换，重开后逐笔核数，再换无权账号试菜单和地址。

动手前先读定制手册的[“前人踩过的坑”](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.12.1/plugins/bizhub-core/docs/generic-bos-kit/customization.md#前人踩过的坑)，做完照每条的“验”自查，把结果告诉他。最要紧的三句：

- 状态和数字只认单据自己的栏位，不另造记号，不写进备注再认字。
- 从助手、账本后台、网页各改一次，页面和报表都要跟着变。
- 改错用自带的作废、修订、冲红，不直接改数，不删单。

## 目录：能改的都在这一份里

`call_method`，method 写 `bizhub_erp.customize.catalog`，args 空着。回来的几段：

- `settings`：账本开关。`doctype` 和 `field` 是落在哪，`impact` 是改了会怎样；没有 `impact` 的只能看。
- `menu`：左边菜单。
- `rules`：写给助手的规矩。
- `messages`：主动发消息（早报、晚报、考勤条、有新异常、系统出故障、税局登录链接、客户来信，以及谁能在微信里问总管）。
- `records`：一张单一条的，就是助手。每栏叫什么、能填什么、不写是什么，都在 `fields` 里；`templates` 是现成的几位。

## 账本开关

- 读：`get_document`，doctype 和 name 都写目录里的 `doctype`（例如都写 `Stock Settings`）。
- 存：`update_document`，doctype、name 同上，data 写 `{"allow_negative_stock": 1, "modified": "刚读到的"}`。同一张设置单里要改几项，一次存完。
- 怎么填：`check` 写 1 或 0；`yesno` 写 `"Yes"` 或 `"No"`；`percent` 写数字；`select` 写 `options` 左边的那个词；`date` 写 `"2026-01-31"`，不要了写空。

## 左边菜单

下面的 `sidebar` 都写目录里 `menu.sidebar` 给的那个名字。

三个方法都在 `frappe.desk.doctype.custom_sidebar.custom_sidebar.` 下面，用 `call_method`：

- 读：`get_sidebar_layer`，args `{"sidebar": "…", "layer": "site"}`。`site` 是全公司，`user` 是只有他自己看到的。
- 存全公司的：`save_site_sidebar`，args `{"sidebar": "…", "items": "整份菜单的 JSON 文字", "modified": "刚读到的"}`。
- 存只他自己的：`save_sidebar_customization`，写法一样。

读回来的 `items` 是整份菜单，改完整份交回去，别的行原样带着：

- 藏起来：那一行 `hidden` 写 1；放出来写 0。只是不显示，谁能看没有变。
- 挪位置：换那一行在整份里的先后。`type` 是 `Section Break` 的是分隔线，不是页面。
- 恢复出厂：把读回来的 `below` 当 `items` 交回去。
- “定制”（`key` 是 `customize`）不要藏，藏了就没地方再打开它。

他没说“只改我自己的”，就是全公司；先问清楚再存。

## 写给助手的规矩

- 读：`bizhub_erp.customize.read_rules`，args 空着，回来 `rules`（一行一条）和 `modified`。
- 存：`bizhub_erp.customize.save_rules`，args `{"rules": ["老王就是王氏五金", "…"], "modified": "刚读到的"}`，整份交回去，别的条原样带着。不要直接改系统设置里那一栏。
- 写法：用平常说话的写法，一条说一件事，不放代码和尖括号。
- 停用一条：在行首加“（停用）”，不用删；再用上就去掉。
- 只给某一位：行首写“（只给财务总管）”，几位之间用顿号；两样都有就连着写“（停用）（只给财务总管）”。
- 名字用页面上看到的那个。

## 主动发消息

页面、总管确认卡和您都只走下面这一对口子，不要直接改 `Notification`、`Scheduled Job Type` 或 `User`：

- 读：`call_method`，method 写 `bizhub_erp.customize.read_messages`，args 空着。回来 `kinds`（7 种内置消息加规则页单据提醒；`last.to` 是上次真收到的人和公司）、`people`（收件人与能不能微信问总管）、`companies`、`channels`（已接好的主动发送渠道）、`me`、`problems` 和 `modified`。
- 存：`call_method`，method 写 `bizhub_erp.customize.save_messages`，只传要改的几样并带上刚读到的 `modified`：`{"kinds": [{"key": "evening", "enabled": true, "time": "18:30", "to": [{"user": "账号", "companies": []}]}], "people": [{"user": "账号", "can_ask": true}], "modified": {...}}`。`companies` 空着表示收全部公司；只收几家时填公司 `id` 列表。回来的是存好后重读的整份。
- 先发一条看看：`bizhub_erp.customize.try_message`，args `{"key": "morning"}`，只发给当前登录人自己。
- 加一个微信：`bizhub_erp.customize.start_person` 一次返回加好友码图 `qr`（及其自带附件目标 `qr_doctype` / `qr_docname`，没图时走 `/api/method/upload_file` 传上去，有图也能换）、配对码 `code`、失效时间 `expires_at` 和步骤；`bizhub_erp.customize.person_status`（args `{"code": "..."}`）对上配对码后回 `status="need_remark"` 与唯一备注名 `remark`；管理员在平板改完备注后调 `bizhub_erp.customize.verify_person`（args `{"code": "..."}`）真发一条试发，确认送达才写入名单并返回 `status="paired"`。

## 助手

- 一位助手一张 Flow Agent。每栏怎么填、默认值、现成的三位，照目录里 `assistant` 那一段。
- 答话的是 BizHub 自己的总管，不走官方的助手后台，也不会自己到点报。官方那边型号停用、没有钥匙、没有发信邮箱、官方派发停着，都是正常的：不用去配、不要去打开，也不要告诉人“还用不了”。
- 型号没有特别要求就填“跟全公司一样”。
- 谁能找它只看单子上勾的岗位（老板 BizHub 所有者、会计 BizHub 财务，其余见目录）。不要为了这个给人加 Flow User 岗位、改人的账号。
- 工具只认两样：frappe/read_records（查账）、frappe/update（要改的先给人看）。别的勾上不起作用。

## 目录里没有的，用账本自带的设

先用 `search_doctypes` 找是哪张单，`get_doctype_schema` 看有哪些栏，再读现在的值。照旧先用大白话说清改什么、影响谁，他点头再存，存完读回来。这几样不在下面“改过什么”里，存完把改之前是什么、怎么改回去一起告诉他。

- **日报放假日**：在放假表（Holiday List）填好起止日期，把每周休息的星期天也加进表里，再补节假日，同一天只记一次。到公司（Company）的默认放假表（`default_holiday_list`）选这张表。表内只认列出的休息日，表外或没设表时按星期天休息，收到日报照常计数。每年 11 月国务院发布放假通知后，先和老板核对调休安排，把同一张表的截止日期续到下一年 12 月 31 日，星期天和节假日也补到那天，保留往年的记录。
- **建货品**（Item）：库存单位 `stock_uom` 用卖得最小的那个，拆包卖就用“包”。进出过一次，账本就不许再改，只能另建一个货品。所以建之前先问清拆不拆开卖。
- **按箱进、按包卖**：货品的 `uoms` 加一行 `{"uom": "箱", "conversion_factor": 5}`，就是 1 箱 5 包；原来的行连 `name` 一起带着。进货单位 `purchase_uom` 也填“箱”，不填的话网页“采购下单”只能按包，换不成箱。没有的单位先建（UOM）。
- **价钱**：价目（Item Price），一个货、一个单位、一张价目表一条，包价和箱价各一条。
- **满多少打折**：定价规则（Pricing Rule）。先问清整箱买的算不算：`items` 里的 `uom` 空着，整箱也折成包一起算；写了“包”，只有按包开的才算。再把目录里的“整条销售流程保持同一单价”打开，不然打了折的订单分几次发货，账本会按那一次的数量重新算价，网页报单价不同、入不了账。
- **哪个岗位看不到哪一栏**：先给别的岗位开，再锁，次序不能反。方法都在 `frappe.core.page.permission_manager.permission_manager.` 下面。
  1. `get_permissions`，args `{"doctype": "Item"}`，看现在哪些岗位能看、能改。
  2. 除了要挡的那个，每个能看的都用 `add` 开一级，args `{"parent": "Item", "role": "岗位", "permlevel": 1}`；原来能改的再用 `update`，args `{"doctype": "Item", "role": "岗位", "permlevel": 1, "ptype": "write", "value": 1}`。`BizHub` 开头的有几个是系统自己读单、记账用的，漏了会读不了单。
  3. 建一张 Property Setter 锁上：`{"doctype_or_field": "DocField", "doc_type": "Item", "field_name": "那一栏", "property": "permlevel", "property_type": "Int", "value": "1"}`。要放开就删掉这一张。
  锁的是整个岗位，不是一个人。要他填的栏不能锁，锁了他填的存不进去。
- **订单、收货单、发货单上的单价和金额先别锁**：这一版锁了，网页收货会跟着坏。仓管要看不到进货价，照实说这一版还做不到。

## 连接器

`call_method`，method 写 `bizhub_erp.connectors.listing`，args 空着：每一家要先准备什么、一步步怎么接、断了怎么办。照着一步步念给他听；钥匙请他自己到“定制 → 连接器”那一家的页上贴，接没接通也在那一页看。

## 只能他自己在页面上选的

要在手机上报工、记质检：请他打开“定制 → 插件 → 车间报工、质检”，点“打开”。做买卖的公司用不着，所以装好时关着。

单子认出来以后是直接记，还是每张都先给他看：在“定制 → 规则”最后一步“记账，还是问您”，点“怎么记”下面那一句就能选。您这里改不了，请他自己点。

## 改过什么，怎么撤回

分两步读，菜单那几条很长，一次全要会装不下：

1. `list_documents`，doctype `Version`，fields `["name","ref_doctype","docname","owner","creation"]`，filters `[["ref_doctype","in",["System Settings","Stock Settings","Selling Settings","Buying Settings","Accounts Settings","Custom Sidebar","Flow Agent","Notification","Scheduled Job Type","User"]]]`，order_by `creation desc`，limit 20。
2. 要细看的那几条，再用 `get_document` 一条条读 `data`。

- 系统设置那几条里，规矩没变、只有公司数据地图变的，是夜里自动更新，不用报。
- `data` 里 `changed` 每条是 [栏, 改前, 改后]，`added`、`removed` 是增减的行，`owner` 是谁改的。
- 撤回就是把改前的值照上面的办法再存一次。先看现在的值是不是那次改后的值；不是，就是后来又改过，把两次都告诉他，让他选要哪个，不要直接盖掉。
- 他自己也能撤：页面“定制”右上角“改过什么”。
