from .attention_keys import NOTIFICATION_TODO_RULES as _NOTIFICATION_TODO_RULES

app_name = "bizhub_erp"
app_title = "BizHub ERP"
app_publisher = "BizHub"
app_description = "BizHub extensions for ERPNext"
app_license = "gpl-3.0"
required_apps = ["frappe/erpnext"]

# 页面读的慢报表。新增一张：由应用在这里登记，再在站点打开 prepared_report 开关（站点上的开关不随报表文件同步）。
bizhub_prepared_reports = [
    "Customer Totals Reconciliation",
    # ERPNext 自带报表，站点上本来就开着预先生成；桌面版库存页也读它，同样只留最新一份、不发铃铛。
    "Stock Balance",
]

bizhub_stock_crystal_size = ["bizhub_erp.production_attention.find_crystal_size"]
# 出厂左菜单是哪一份；公司自己的应用另带一份时在它自己的 hooks 里登记，后装的算数（customize.catalog 交给外面的 AI）。
bizhub_menu = ["BizHub Menu"]
# 打印模板里可用的二维码：直接用 Frappe 自带的出码函数（打印格式编辑器的二维码块也是它），批次标签用它把批次号印成码。
jinja = {"methods": ["frappe.utils.print_format_generator.get_qr_code"]}

before_install = "bizhub_erp.production_permissions.prepare_fixtures"
after_install = "bizhub_erp.production_permissions.prepare_fixtures"
before_migrate = "bizhub_erp.production_permissions.prepare_fixtures"
after_migrate = [
    "bizhub_erp.production_permissions.seed_missing_records",
    "bizhub_erp.production_permissions.sync_stocktake_check_permissions",
    "bizhub_erp.production_permissions.allow_stock_balance_report",
    "bizhub_erp.attention_patrol.keep_run_logs",
    "bizhub_erp.money_common.seed_company_basics",
    "bizhub_erp.stock_attention.link_metric_units",
    "bizhub_erp.assistants.prepare",
    "bizhub_erp.outbound_notify.prepare",
]
# 新装时 fixtures 在 after_install 之后才载入；本应用角色由 seed_missing_records 建好后再补报表角色。
after_sync = [
    "bizhub_erp.production_permissions.seed_missing_records",
    "bizhub_erp.production_permissions.close_builtin_assistant",
    "bizhub_erp.production_permissions.let_owner_answer",
    "bizhub_erp.production_permissions.allow_stock_balance_report",
    "bizhub_erp.attention_patrol.keep_run_logs",
    "bizhub_erp.money_common.seed_company_basics",
    "bizhub_erp.stock_attention.link_metric_units",
    "bizhub_erp.assistants.prepare",
    "bizhub_erp.outbound_notify.prepare",
]

# 我们自己的栏位、会计维度、提醒进版本库；装应用或 migrate 时载入（Frappe 每次整条重写），ERPNext 升级不丢。
# 客户可能自己改的角色、权限行、属性设置（单价精度、提交后可改等）在 seed/，只在站点上没有时建，见
# production_permissions.seed_missing_records；三份各行的用途见 fixtures 下面那段说明。
fixtures = [
    # 包含销售单的 bizhub_no_vat_invoice（不开票）。
    # 来源键、来源行号、来源消息这类对账用的内部栏 report_hide=1：Frappe 报表和总监出的表都不出（#3994）。
    {"dt": "Custom Field", "filters": [["fieldname", "like", "bizhub%"], ["module", "=", "BizHub ERP"]]},
    {"dt": "Accounting Dimension", "filters": [["document_type", "=", "Payer Entity"]]},
    {"dt": "Notification", "filters": [["name", "in", list(_NOTIFICATION_TODO_RULES)]]},
]
# seed/ 三份各行的用途（原 fixtures 里的说明原样留在这里）：
# BizHub 页面写账：新前端写入页（补收款、改挂、撤挂）点得动按钮的角色，先只给所有者（角色名在 ledger_apply.PAGE_WRITER_ROLE，直写方法按它放行）。
# 买卖两边带单价的明细行（报价、销售订单、发货单、销售单、POS、请购、供应商报价、采购订单、采购入库、采购发票），
# 单价和价目单价一律 9 位：按原生“数量×单价”记，1000 元 3 件的单价要乘回 1000.00；按克含税、三位以上小数的单价也存得下。
# 发货单的运单号、寄件日、承运方：原生提交后不能改，运单常比出货晚到，放开（不作废重开发货单）。
# 发货单的说明栏同样放开：物流要求（不走顺丰、自提）记在这一栏的固定标记里，搬迁漏带的要补（总管 11-30）。
# 批次原生最多挂 5 个附件；一个批次的原据（单据版本、加工片数等）常多于 5 份，放开不限。
# 批次原生不许改名；批号写错又已出库开单时，用 ERPNext 自带改名把批次包、发货、销售、入库、生产轮次上的批号一次改对，
# 数量金额不动。老式流水和合并由批次改名钩子挡（stock_batch_rules.guard_batch_rename）。
# 销售单明细数量留 9 位（同单价）：一块分几张税票开时折出的块数（如 0.2563… 块）照样存下，金额不差分。
# 销售单行的物料批次：原生提交后不能改；不开库存的销售单上批次只作追溯（从批次页能看到卖给谁），不动库存和钱。
# 整库搬迁的销售单行没带上（发货单行带了），放开后照发货单行补上；长期放开，以后发现漏带也照这样补。
# 增值税发票的不含税金额、税额，收付款的付款方式，销售单备注：原生提交后不能改；长期放开（总管 11-28 定，
# 以后页面上要能改）。不进账、不改应收应付，改了不会重过账；补搬迁漏带的这几栏也走这里（migration_backfill 包）。
# 库存单（外协外发、回库、损耗）的加工方和备注：原生提交后不能改；加工方常在运单回来后才确认，读单漏带也要补，
# 作废重开会让下游回库、损耗单挂着的批次变负被拦（总管 12-08：补漏带加工方及清理重复备注）。
# 库存单总账不记往来方，加工方和备注不进账，改了不重过账；加工方名称随加工方一起带出，同样放开。
# 链接栏显示名称（Frappe 自带“链接栏显示标题”）：货品号是内部编号（BH-M-…）、仓库名带公司缩写后缀，
# ERPNext 桌面、总监出的表照 frappe.desk.link_title 显示货品名、仓库名（所有者 12-09 嫌总监表里有内部用语，#3994）。
# 评论不留修改记录：读单和值班台报平安是反复改写同一条评论，官方每改一次记一条，样板机一小时近百条、一年上百万条（#4795）。
# 评论被人改过，仍看得到最后谁改的、几时改的，只是不留改前的字。
# 备注、说明、暂停付款原因、打印语言打印时不出：读单写给自己人看的话会交到客户、供应商手上（#4795）。发票、委外单的备注官方本来就不印。
# 财务、销售、采购、仓管四个岗位先有名字、不带权限：助手单“谁能找它”要能勾到；权限仍由老板第一次给人选岗位时开（#4835）。
# 老板岗位也先有名字：装机时 let_owner_answer 要在它上面补权限，安装程序建它在后面。


scheduler_events = {
    "daily": [
        "bizhub_erp.ledger_apply.refresh_sales_delivery_todos",
        "bizhub_erp.ledger_apply.refresh_zero_amount_order_billing",
        "bizhub_erp.production_runs.expire_wechat_plans",
        "bizhub_erp.processing_attention.settle_seed_rough",
    ],
    "cron": {
        "*/5 * * * *": [
            "bizhub_erp.prepared_reports.refresh_recent",
        ],
        # 软提醒巡检：整轮一个任务，不挂单据事件（逐单入队曾压满后台队列，#4704）。
        "*/10 * * * *": [
            "bizhub_erp.attention_patrol.subcontracting",
            "bizhub_erp.attention_patrol.stock",
            "bizhub_erp.bank_proof_attention.patrol",
        ],
        "*/10 8-20 * * *": ["bizhub_erp.tax_fetch.tick"],
    },
}

# 谁看过、下过什么的访问记录，官方支持清但默认不清，会一直长；留 90 天，和官方的操作记录一样长（#5240）。
default_log_clearing_doctypes = {"Access Log": 90}

# 换账本会清整站缓存；已发到微信、还没填的验证链接只存在缓存里，也不会再发一条，清缓存时留着，到期照样失效（#5321）。
persistent_cache_keys = ["bizhub_tax_code:*"]

has_permission = {
    "Prepared Report": "bizhub_erp.prepared_reports.has_permission",
    "ToDo": "bizhub_erp.api.readonly_side_table_permission",
    "Note": "bizhub_erp.api.readonly_side_table_permission",
    "File": "bizhub_erp.api.readonly_side_table_permission",
}

permission_query_conditions = {
    "Prepared Report": "bizhub_erp.prepared_reports.list_conditions",
}

extend_doctype_class = {
    "Prepared Report": "bizhub_erp.prepared_reports.PreparedReportMixin",
    "Notification Log": "bizhub_erp.prepared_reports.PreparedReportNotificationMixin",
    "Shipment": ["bizhub_erp.shipment.CarrierObservation"],
    "Serial and Batch Bundle": "bizhub_erp.stock_batch_rules.RevisionBatchBundle",
    "Email Account": "bizhub_erp.mail_receive.EmailAccountMixin",
    "Sales Order Item": "bizhub_erp.native_attention.SalesOrderLine",
    "Payment Entry": "bizhub_erp.money_common.AllocationReminder",
    "Purchase Invoice": "bizhub_erp.money_common.SparedAdvances",
    "Sales Invoice": "bizhub_erp.money_common.SparedAdvances",
    "VAT Invoice": "bizhub_erp.money_common.AllocationReminder",
}

before_request = ["bizhub_erp.files.keep_archive_cache_partition"]
after_request = ["bizhub_erp.files.cache_archive_image"]
# 外面的 AI 自助登记：官方照旧，只改拒绝时的错误名，WorkBuddy 才接得上（#4834）。
override_whitelisted_methods = {
    "frappe.integrations.oauth2.register_client": "bizhub_erp.customize.register_client",
    # 看不到成本栏的人换个接口也要不到成本，原因在 cost_access。packed_item 那条是官方取价的另一个叫法。
    "erpnext.stock.get_item_details.get_item_details": "bizhub_erp.cost_access.get_item_details",
    "erpnext.stock.doctype.packed_item.packed_item.get_item_details": "bizhub_erp.cost_access.get_item_details",
    "erpnext.stock.get_item_details.get_valuation_rate": "bizhub_erp.cost_access.get_valuation_rate",
    "erpnext.stock.utils.get_incoming_rate": "bizhub_erp.cost_access.get_incoming_rate",
    "erpnext.stock.utils.get_stock_balance": "bizhub_erp.cost_access.get_stock_balance",
    "erpnext.stock.doctype.quick_stock_balance.quick_stock_balance.get_stock_item_details":
        "bizhub_erp.cost_access.get_stock_item_details",
    "frappe.desk.form.load.getdoc": "bizhub_erp.cost_access.getdoc",
    "frappe.desk.form.load.get_docinfo": "bizhub_erp.cost_access.get_docinfo",
    "frappe.desk.form.save.savedocs": "bizhub_erp.cost_access.savedocs",
    "frappe.desk.form.save.cancel": "bizhub_erp.cost_access.cancel",
    "frappe.desk.form.save.discard": "bizhub_erp.cost_access.discard",
}

doc_events = {
    "Employee": dict.fromkeys(("on_update", "after_delete"), "bizhub_erp.office_attendance.refresh_unlinked_user"),
    "*": {"on_cancel": "bizhub_erp.native_attention.close_cancelled_document_todos",
          "before_insert": "bizhub_erp.ledger_apply.require_assistant_source_key"},
    "Payment Entry": {"validate": "bizhub_erp.money_common.check_duplicate_payment", "on_cancel": "bizhub_erp.ledger_apply.cancel_expense",
                      **dict.fromkeys(("on_submit", "on_update_after_submit"), "bizhub_erp.money_common.ask_overpaid")},
    "Journal Entry": {"on_submit": "bizhub_erp.procurement_money.tell_opening_debt"},
    "VAT Invoice": {"on_submit": "bizhub_erp.vat_split.follow",
                    **dict.fromkeys(("on_update_after_submit", "on_cancel"), ["bizhub_erp.tax_list.list_loose", "bizhub_erp.vat_split.follow"])},
    **{kind: dict.fromkeys(("validate", "on_trash", "before_rename"), "bizhub_erp.vat_split.guard")
       for kind in ("Tax Rule", "Account", "Purchase Taxes and Charges Template", "Sales Taxes and Charges Template")},
    "Company": {"on_update": "bizhub_erp.money_common.ensure_company_basics"},
    "Version": {"before_insert": "bizhub_erp.document_change.tell_why"},
    "Unreconcile Payment": {"before_submit": "bizhub_erp.ledger_apply.recount_unlinked_advances",
        "on_submit": ["bizhub_erp.ledger_apply.recount_unlinked_advances", "bizhub_erp.document_change.note_unlinked"]},
    # 助手改名：写给它的规矩“（只给某某）”在这里跟着改，页面、总管、外面的 AI 改名都走到（#4835）。
    "Flow Agent": {"after_rename": "bizhub_erp.assistants.follow_rename"},
    # 外面的 AI 用本人账号登录：登记时只收跳回本人电脑的地址，原因写在函数里（所有者 12-24，#4834）。
    "OAuth Client": {"validate": "bizhub_erp.customize.only_back_to_own_computer"},
    "File": {"after_insert": "bizhub_erp.files.queue_thumbnail",
             "on_trash": "bizhub_erp.files.remove_thumbnail"},
    "Shipment": {"on_update": "bizhub_erp.shipment.record_manual_event"},
    # 管库存的货单位折算查不到就停，不当一比一（买卖、库存、配方各单据同一道）；中文单位一建就接上自带的换算表（#5087）。
    "UOM": {"after_insert": "bizhub_erp.stock_attention.link_metric_units"},
    "Quotation": {"before_validate": "bizhub_erp.stock_attention.settle_unit_factor"},
    "Supplier Quotation": {"before_validate": "bizhub_erp.stock_attention.settle_unit_factor"},
    "Material Request": {"before_validate": "bizhub_erp.stock_attention.settle_unit_factor"},
    "Purchase Order": {"before_validate": ["bizhub_erp.stock_attention.settle_unit_factor", "bizhub_erp.vat_split.carry"]},
    "Purchase Receipt": {"before_validate": ["bizhub_erp.stock_attention.settle_unit_factor", "bizhub_erp.vat_split.carry"]},
    "BOM": {"before_validate": "bizhub_erp.stock_attention.settle_unit_factor"},
    # 附件坏了的信账本收不下，只存进这里，没人会去翻：给老板列一条待办（#5070）。
    "Unhandled Email": {"after_insert": "bizhub_erp.native_attention.queue_lost_mail"},
    # 批次打开了改名（属性设置 Batch-main-allow_rename）：改名前挡合并和老式流水引用（#4590）。
    "Batch": {"before_rename": "bizhub_erp.stock_batch_rules.guard_batch_rename"},
    # 只在库存单“作废＋修订”提交时生效：同一时刻的流水保持原单的先后（#4698）。
    "Stock Ledger Entry": {"before_insert": "bizhub_erp.stock_batch_rules.restore_ledger_position"},
    "Work Order": {"on_change": "bizhub_erp.company_activity.note_stop"},
    "Production Run": {
        "validate": [
            "bizhub_erp.production_runs.validate_production_run",
            "bizhub_erp.production_attention.validate_run",
        ],
        "on_update": "bizhub_erp.production_attention.on_run_changed",
        "on_cancel": "bizhub_erp.production_attention.on_run_changed",
    },
    "Processing Task": {
        "validate": [
            "bizhub_erp.bizhub_erp.doctype.production_run.production_run.set_manual_source_key",
            "bizhub_erp.stock_attention.validate_processing",
        ],
        "on_update": "bizhub_erp.processing_attention.reconcile_seed_rough",
    },
    "Sales Invoice": {
        "before_validate": ["bizhub_erp.stock_attention.settle_unit_factor", "bizhub_erp.vat_split.carry"],
        "before_cancel": ["bizhub_erp.ledger_apply.guard_invoice_cancel_vat_allocations", "bizhub_erp.ledger_apply.recount_unlinked_advances"],
        "on_submit": ["bizhub_erp.return_claims.credit_changed", "bizhub_erp.ledger_apply.no_vat_follows", "bizhub_erp.money_common.hang_waiting"],
        "on_update_after_submit": "bizhub_erp.ledger_apply.no_vat_follows",
        "on_cancel": ["bizhub_erp.ledger_apply.recount_unlinked_advances", "bizhub_erp.return_claims.credit_changed"],
    },
    "Purchase Invoice": {
        "before_validate": ["bizhub_erp.stock_attention.settle_unit_factor", "bizhub_erp.native_attention.follow_lent_bill", "bizhub_erp.vat_split.carry"],
        "on_submit": ["bizhub_erp.native_attention.follow_lent_bill", "bizhub_erp.money_common.hang_waiting"],
        "on_cancel": ["bizhub_erp.ledger_apply.recount_unlinked_advances", "bizhub_erp.native_attention.follow_lent_bill"],
        "before_submit": ["bizhub_erp.subcontract_attention.validate_invoice", "bizhub_erp.procurement_money.one_receipt"],
        "before_cancel": ["bizhub_erp.ledger_apply.guard_invoice_cancel_vat_allocations", "bizhub_erp.subcontract_attention.reopen_finished", "bizhub_erp.ledger_apply.recount_unlinked_advances"],
    },
    "Stock Entry": {
        "before_validate": "bizhub_erp.stock_attention.settle_unit_factor",
        "before_cancel": "bizhub_erp.subcontract_attention.reopen_finished",
        "validate": "bizhub_erp.stock_attention.validate_receipt",
        "before_submit": [
            "bizhub_erp.ledger_apply.validate_stock_entry_opening",
            "bizhub_erp.production_attention.validate_secondary_receipt",
        ],
        "on_submit": "bizhub_erp.production_attention.on_receipt_changed",
        "on_cancel": "bizhub_erp.production_attention.on_receipt_changed",
        "on_update_after_submit": "bizhub_erp.production_attention.on_receipt_changed",
    },
    # 期初货放在哪个仓，以后到货、发货就默认走哪个仓（#4795）。
    "Stock Reconciliation": {"on_submit": "bizhub_erp.stock_attention.keep_opening_warehouse"},
    "Delivery Note": {
        "before_validate": ["bizhub_erp.stock_attention.settle_unit_factor", "bizhub_erp.vat_split.carry"],
        "before_submit": "bizhub_erp.stock_attention.validate_delivery",
        "on_submit": "bizhub_erp.subcontract_attention.bill_good_pieces",
        "before_cancel": "bizhub_erp.ledger_apply.guard_invoice_cancel_vat_allocations",
        "on_cancel": "bizhub_erp.subcontract_attention.cancel_good_piece_bills",
        "on_change": "bizhub_erp.return_claims.delivery_changed",
    },
    "Subcontracting Receipt": {"before_validate": "bizhub_erp.vat_split.plain_service",
                               "on_submit": "bizhub_erp.subcontract_attention.bill_good_pieces", "on_cancel": "bizhub_erp.subcontract_attention.cancel_good_piece_bills",
                               **dict.fromkeys(("before_submit", "before_cancel"), "bizhub_erp.subcontract_attention.reopen_finished")},
    "Notification Log": {"after_insert": ["bizhub_erp.ledger_apply.remind_from_notification", "bizhub_erp.outbound_notify.deliver_from_log"]},
    # 发货单提交／作废、关闭、少发结清都经原生 set_status 落到订单 on_change：当场关掉已发完行的交期关注（所有者 12-07）。
    "Sales Order": {"before_validate": ["bizhub_erp.stock_attention.settle_unit_factor", "bizhub_erp.vat_split.carry"],
                    "on_change": "bizhub_erp.ledger_apply.sales_order_delivery_changed"},
    # on_update 同时覆盖插入和重开，在提交前核验编号、经办人和原生分类标签。
    "ToDo": {"validate": "bizhub_erp.native_attention.note_assigner",
             "on_update": ["bizhub_erp.native_attention.tag_todo", "bizhub_erp.native_attention.hold_lent_bill", "bizhub_erp.outbound_notify.notify_business_issue"],
             "on_trash": "bizhub_erp.native_attention.hold_lent_bill"},
}
