// 加工台账（按重贵金属加工、委外规格加工）的行和配置：列表和右侧详情共用。
import type { RouteLocationRaw } from 'vue-router'
import type { ReportReply } from '@/erpnext/documents'
import type { ProcessingDoc, ProcessingDocLine } from '@/erpnext/subcontractProcessing'

export interface ProcessingBatch {
  name: string
  posting_date: string
  supplier: string | null
  supplier_name: string | null
  sent_g: number | null
  input_g: number | null
  observed_input_g: number | null
  returned_g: number | null
  returned_product_g: number | null
  returned_residual_g: number | null
  retained_g: number | null
  reported_loss_g: number | null
  independent_loss_g: number | null
  difference_g: number | null
  return_date: string | null
  settlement_status?: string | null
  external_direct?: boolean
  input_components: { component_role: string; weight_g: number | null }[]
  receipts: { name: string; posting_date: string }[]
  dispatch: { item_summary: string | null; quantity_text: string | null; remarks?: string | null } | null
  equation?: ProcessingEquation
}

/**
 * 一次回库一条等式（报表给数，页面只排版）：发货 + 上次余料 = 收货 + 这次余料 + 损耗 + 称重差异。
 * 几批共用一张回库单时同一个 group，右边整张回库单的数每批都带着、页面只写一次；读不到的项是 null，页面写“—”。
 */
export interface ProcessingEquation {
  group: string
  batches: string[]
  return_name: string | null
  return_date: string | null
  dispatch_g: number | null
  ledger_dispatch_g: number | null
  prior_residual_g: number | null
  dispatch_total_g: number | null
  prior_residual_total_g: number | null
  received_g: number | null
  residual_g: number | null
  loss_g: number | null
  delivered_g: number | null
  weighing_diff_g: number | null
  left_g: number | null
  right_g: number | null
  difference_g: number | null
  missing: string[]
}

export type UnitQuantity = { unit: string; qty: number }

export interface ProcessingOrder {
  name: string
  supplier_name: string | null
  transaction_date: string
  status: string
  items: string[]
  received_date: string | null
  remaining: number
  direct_ship_offset: number
  services?: string[]
  fee_amount?: number
  per_billed?: number | null
  supplied: UnitQuantity[]
  accepted: UnitQuantity[]
  rejected: UnitQuantity[]
  loss: UnitQuantity[]
  returned: UnitQuantity[]
  borrow_settlement?: boolean
}

export interface ProcessingCommitment {
  name: string
  bizhub_todo_key: string
  status: 'Open' | 'Closed' | 'Cancelled'
  date: string | null
  reference_type?: string | null
  reference_name: string | null
  description: string | null
}

interface Reader<T> {
  data: T | null
  error: unknown
  reload: () => unknown
}

/** 详情里点单据上的一件货去哪：页面地址（如晶片规格的库存详情）；'piece' 在同一层换成页面给的件卡；null 不可点。 */
export type ItemTarget = (line: ProcessingDocLine, doc: ProcessingDoc) => RouteLocationRaw | 'piece' | null

export type LedgerConfig = {
  key: string
  title: string
  unit: string
  digits: number
  /** 克重固定小数位（如 2 位：491.00 不写成 491）；不填按“最多 digits 位”。 */
  fixedDigits?: boolean
  /** 一次回库一条等式两边差多少以内不标红（企业参数）。 */
  equationTolerance?: number
  /** 页头汇总按报表 report_summary 的说法取（{year} 换成今年），title 是格上的字，pending 是挂在这格上的待核说明。 */
  summaryCards?: { label: string; title: string; pending?: string }[]
  groupCountUnit: string
  defaultSegment: 'out' | 'back'
  defaultItemLabel: string
  rowKeyPrefix: string
  summaryLabel?: string
  transformDatasets: readonly string[]
  borrowSettlementLabel?: string
  columns: { date: string; what: string; side: string }
  /** 详情里单据标题的说法：发出那一头、收回那一头。 */
  documentWords: { out: string; back: string }
  itemTarget?: ItemTarget
} & (
  | {
      mode: 'batch'
      batches: Reader<ReportReply<ProcessingBatch>>
      commitments?: Reader<ProcessingCommitment[]>
      commitmentKeyPrefix: string
      eventKeyField?: string
    }
  | { mode: 'order'; batches: Reader<ReportReply<ProcessingOrder>> }
)

export type ProcessingRow = {
  key: string
  date: string
  to: string
  /** 加工方在 ERPNext 的供应商编号（点开供应商主页用）；读不到就只写名字。 */
  supplier: string | null
  what: string
  back: number | null
  sent: number | null
  out: boolean
  backDate: string
  raw: ProcessingBatch | ProcessingOrder | ProcessingCommitment
  commitment?: ProcessingCommitment
  amountText?: string
  [field: string]: unknown
}

/** 待办说明按行写（<br> 分行）：原摘要、“数量：…”、“要做：品名 × 数量”（逐条）、“原备注：…”，最后一行是结算情况。 */
export function descriptionLines(row: ProcessingCommitment) {
  return String(row.description || '').split(/<br\s*\/?>|\n/i)
    .map((line) => line.replace(/<[^>]+>/g, '').trim()).filter(Boolean)
}

export function day(value: unknown) {
  return String(value || '').slice(0, 10)
}

/** 一种单位的数量合计（报表按单位分好的发出、收回、报废……）。 */
export function unitQuantity(rows: UnitQuantity[] | undefined, unit: string) {
  return (rows || []).filter((row) => row.unit === unit).reduce((sum, row) => sum + Number(row.qty || 0), 0)
}
