import { MOVEMENT_LABELS } from '@/erpnext/directIntake'
import { PROCESSING_REVIEW_LABELS, SALES_DISPLAY_CONFIG, SUBCONTRACT_REVIEW_LABELS } from '@bizhub-desktop-profile/pageConfig'

// 照老板平常的说法叫（所有者 12-25），不用“批次”“上下文”这类程序里的词；企业自己的说法写在企业页面配置里，盖过这里的。
export const REVIEW_TYPE_LABELS: Record<string, string> = {
  office_daily_report: '办公室日报',
  growth_daily_log: '生产日报',
  growth_crystal_prep: '生产入库',
  procurement_batch: '采购收货',
  sales_batch: '销售发货',
  sales_return_inbound: '销售退货',
  coating_outbound_processing: SALES_DISPLAY_CONFIG.reasonLabels.coating_outbound_processing || '外协加工',
  ...SUBCONTRACT_REVIEW_LABELS,
  no_sales: '当天没有销售',
  processing_pickup: '加工领料',
  processing_slice_count: '切片计数',
  processing_tasks: '加工任务',
  finished_product: '成品入库',
  customer_order: '客户订单',
  po_order: '客户采购单',
  invoice: '客户发票',
  sales_invoice: '开出的发票',
  procurement_invoice: '收到的发票',
  customer_statement: '客户对账单',
  quality_reject: '客户拒收',
  return_case_correction: '退货更正',
  slice_sales_return: '片子退货',
  material_inventory_event: '物料收发',
  return_dispatch: '退货寄出',
  business_note: '日常往来',
  not_relevant: '不相干的',
  unknown: '还看不明白的',
  ...PROCESSING_REVIEW_LABELS,
}
/** 一种单叫什么：两份名单都没有的，用后台给的说明。 */
export const recordTypeName = (type: string, fallback = type) => MOVEMENT_LABELS[type] || REVIEW_TYPE_LABELS[type] || fallback
