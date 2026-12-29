import { SALES_DISPLAY_CONFIG } from '@bizhub-desktop-profile/pageConfig'
// 销售模块各页共用的显示格式（W27 销售重排）：只做展示，不改口径。
import { formatSpecText } from './spec'
import { formatDecimalMoney } from '@bizhub-shared/presentationText'
import { maskMoneyText } from '@/privacyMask'

export { formatDecimalMoney }

// 客户简称：正式名里“公司 · 联系人”只取公司段。
export function customerShortName(value: unknown): string {
  const text = String(value ?? '').trim()
  if (!text) return '未标客户'
  return text.split(/\s*[·/]\s*/)[0] || text
}

// 按企业配置从品名识别品类字标。
export function productCrystalType(value: unknown): string {
  const text = String(value ?? '').toUpperCase()
  return SALES_DISPLAY_CONFIG.productTypes.find(type => text.includes(type)) || ''
}

// 有企业简称时先取简称，品类字标已表达的部分省去。
export function productShortName(value: unknown): string {
  const text = String(value ?? '').trim()
  if (!text) return '-'
  const shortName = SALES_DISPLAY_CONFIG.productShortNames.find(({ pattern }) => pattern.test(text))
  if (shortName) return shortName.label
  if (!SALES_DISPLAY_CONFIG.productTypes.length) return text
  const prefix = SALES_DISPLAY_CONFIG.productTypes.find(type => text.toUpperCase().startsWith(type))
  return formatSpecText(prefix ? text.slice(prefix.length).replace(SALES_DISPLAY_CONFIG.productPrefixSuffix, '').trim() : text)
}

export function specText(value: unknown): string {
  return formatSpecText(value)
}

// 金额：和账务金额同一写法，一律两位小数，负数前置“−”（设计规矩“金额两位小数带千分位，负数用−”；
// 12-14 实拍：客户页“¥58,466.2”少一位小数，和同页“¥95,558.45”上下对不齐）。
export function fmtMoney(value: unknown, empty = '-'): string {
  return fmtAmount(value, empty)
}

// 汇总金额（月合计、页头一行、客户合计）：取整到元。
export function fmtYuan(value: unknown, empty = '-'): string {
  if (value == null || value === '') return empty
  const parsed = Number(value)
  if (!Number.isFinite(parsed)) return empty
  const text = Math.abs(Math.round(parsed)).toLocaleString('zh-CN', { maximumFractionDigits: 0 })
  return maskMoneyText(`${Math.round(parsed) < 0 ? '−' : ''}¥${text}`)
}

// 账务金额（采购、发票台账）：一律两位小数，同一页的行、月合计、页头写法一致（#1201/#1197）。
export function fmtAmount(value: unknown, empty = '-'): string {
  if (value == null || value === '') return empty
  const parsed = Number(value)
  if (!Number.isFinite(parsed)) return empty
  const text = Math.abs(parsed).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  return maskMoneyText(`${parsed < 0 && text !== '0.00' ? '−' : ''}¥${text}`)
}

// 合计按分相加：页头、月合计都用明细同一口径求和，不先取整再相加（避免差 ¥1）。
export function sumAmount(values: Iterable<unknown>): number {
  let cents = 0
  for (const value of values) {
    const parsed = Number(value)
    if (Number.isFinite(parsed)) cents += Math.round(parsed * 100)
  }
  return cents / 100
}

export function fmtNumber(value: unknown, digits = 0, empty = '-'): string {
  if (value == null || value === '') return empty
  const parsed = Number(value)
  if (!Number.isFinite(parsed)) return empty
  return parsed.toLocaleString('zh-CN', { maximumFractionDigits: digits })
}

// 固定几位小数（按重贵金属克重固定 2 位：491.00 不写成 491，称重本就有 2 位小数）；负数用“−”。
// 件数、金额不走这里。
export function fmtFixed(value: unknown, digits: number, empty = '-'): string {
  if (value == null || value === '') return empty
  const parsed = Number(value)
  if (!Number.isFinite(parsed)) return empty
  const text = Math.abs(parsed).toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
  return `${parsed < 0 && Number(text.replace(/,/g, '')) !== 0 ? '−' : ''}${text}`
}

// 日期显示成 M/D（今年内）；不是日期原样返回。
export function fmtMonthDay(value: unknown): string {
  const text = String(value ?? '').trim().slice(0, 10)
  const matched = /^\d{4}-(\d{2})-(\d{2})$/.exec(text)
  return matched ? `${Number(matched[1])}/${Number(matched[2])}` : (text || '-')
}

export function monthTitle(month: string): string {
  const matched = /^(\d{4})-(\d{2})$/.exec(month)
  return matched ? `${Number(matched[2])} 月` : month
}

// 只替换账本标准名称，保留科目编号和公司后缀，编辑和提交仍用原值。后三行是货品、客户、供应商的默认分组：
// 装站时账本语言必须是英文，自带的按语言起名就没生效；导入样板和后端都按英文名认，所以不改名，只按自带译名显示。
const ledgerNames: Record<string, string> = {
  Cash: '现金', Creditors: '应付账款', Debtors: '应收账款', Stores: '仓库', 'Finished Goods': '成品仓',
  'Work In Progress': '在制品仓', 'Goods In Transit': '在途仓', 'Print and Stationery': '印刷及文具费',
  'All Item Groups': '所有物料组', 'All Customer Groups': '所有客户组', 'All Supplier Groups': '所有供应商', Products: '产品', 'Raw Material': '原材料',
  Services: '服务', 'Sub Assemblies': '半成品', Consumable: '耗材', Commercial: '商业', Individual: '个人', 'Non Profit': '公益组织', Government: '政府',
  Local: '当地', Electrical: '电气', Hardware: '硬件', Pharmaceutical: '医药', Distributor: '分销商',
  'Standard Selling': '标准销售', 'Standard Buying': '标准采购',
}
export function displayLedgerName(value: string) {
  return value.replace(/^(\d+ - )?([A-Za-z ]+?)(?= - |$)/, (text, prefix, name) =>
    Object.prototype.hasOwnProperty.call(ledgerNames, name) ? (prefix || '') + ledgerNames[name] : text)
}

// 单位说人话：ERPNext 自带的计件单位 Nos 写成“件”，其余照原样（全站单位显示都经这里）。
// 币种说人话：人民币写“元”，外币照原样（全站币种显示都经这里）。
export const sayCurrency = (code?: string | null) => (code === 'CNY' ? '元' : code || '')
export const sayUom = (uom?: string | null) => (uom === 'Nos' ? '件' : uom || '')
