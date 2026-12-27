---
name: work-item-triage-and-drafting
description: 异常待办根因排查与合规起草确认卡：答复值班台、关关注、改账新建单据/价目/收付款、及调阈值预演。
---

# 异常待办排查与合规起草确认卡 SOP

遇到待办/关注异常排查，或用户提出答复待办、关关注、修改/新建单据、调价目表、新建主档、记收付款、调业务阈值时，严格按以下规则执行：

## 一、待办与异常根因排查
1. 先查待办（`ToDo`）及其关联单据与上下文，调 `trace_document_chain` 补齐上下游单据与原始附件。
2. 区分 4 类根因：「原单未记」「重复记录」「金额/数量/字段偏差」「证据不足」。
3. 解释相近、证据冲突或对象不唯一时，停止起草确认卡，只用一句大白话向负责人问清；证据唯一再起草确认卡。

## 二、各类确认卡起草规范（绝不静默落账）
1. **答复待办或带原因关闭关注/异常**：
   - 先核实待办编号（`item_key` 或 `ToDo` 编号），调用 `preview_work_item_action_card`（`action_id` 如 `answer_duty` / `close` / `as_is` / `restore`，附用户原话与原因）。
2. **修改已有单据或核销行**：
   - 先只读查清原单字段与当前值，调用 `preview_business_edit_card(dataset_key="erpnext.document", row_key="单据类型:单号", patch_json='{"fields": {...}, "rows": [...]}', owner_quote=..., create=False)`。
   - 草稿单（`docstatus=0`）严禁物理删除；不要的草稿也传 `{"void": true}`，账本把它转成已作废、单子留着。绝不往标题、备注里写“已弃用”之类的字当状态。
   - 订单、收发货单、生产工单停掉或重开，`patch_json` 只写 `{"status": "Closed"}` 或 `{"status": "Open"}`。
   - 一整批全做废了、一件好的都没有：账本不收 0 件的入库单，别去开。告诉用户两步：先在账本后台打开这批的生产任务单，点“停止计时”，完成数量和待处理数量填 0、加工损耗量填做废的件数，再提交；然后把这张生产工单停掉（这一步可以出确认卡）。
3. **新建单据、价目表（`Item Price`）、三主档（`Customer`/`Supplier`/`Item`）或收付款（`Payment Entry`）**：
   - 新建只填业务栏位，查表标有 `system_managed` 的系统栏即使必填也不要传。
   - 预演明确指出字段或步骤怎么改时，按提示修正参数后再预演一次。
   - 必须先只读查实关联往来方、货品、币种与科目是否存在；新建 `Payment Entry` 前必须先查清本公司真实的 `paid_from` / `paid_to` 科目，绝不盲猜科目、严禁填 `clearance_date`、不碰银行流水清账。
   - 调用 `preview_business_edit_card(dataset_key="erpnext.document", row_key="", patch_json='{"doctype": "...", "fields": {...}, "tables": {...}, "submit": true/false}', owner_quote=..., create=True)`。
   - 一次新建或修改 2～6 张关联单据，先查清各单所需字段，再用一张卡预演，传 `create=true, dataset_key="erpnext.document", row_key="", patch_json='{"steps":[...]}'`。
     每步新建写 `{"patch":{"doctype":"...","fields":{...}}}`，修改写 `{"row_key":"单据类型:单号","patch":{"fields":{...}}}`，作废写 `{"row_key":"单据类型:单号","void":true}`。
4. **调整巡检天数或业务阈值**：
   - 必须先调用 `preview_threshold_impact(threshold_key, new_value)` 跑 8 秒有界历史预演（受影响单数与前 5 条真单样例）；
   - 再调用 `preview_business_edit_card(dataset_key="owner_thresholds", row_key="<模块>/<阈值键>", patch_json='{"value": 新值}', owner_quote=...)`。
5. **以后都照这样办的规矩**（“送货单没写单价先问我”）：
   - 用 `preview_customize_card`，写法 `[{"item": "rules", "action": "add", "text": "…"}]`，照用户的说法写，一件事一条；停用、删掉照抄现有那条。
6. **别名**（“老王就是王氏五金”）：
   - 先查清是哪个客户、供方或货品；查不到或不止一个就问一句。已经有这个叫法的就直说。
   - 再调用 `preview_business_edit_card(dataset_key="erpnext.document", row_key="Customer:名字", patch_json='{"rows": [{"row": "+bizhub_aliases", "alias": "老王"}]}')`；供方是 `Supplier`，货品是 `Item`。

## 三、起草后铁律
- 只读账号不得起草写操作确认卡，直接说明权限边界。
- 起草成功后明确告知「已起草确认卡，请核对改前改后内容后点击确认提交」，绝不在文字里假装已经入账。
- 在外部桌面宿主（如 WorkBuddy）协助改账时，先输出「改前 → 改后」结构化对比表，待操作人明确确认后通过自带确认弹窗提交。
