import { computed } from 'vue'
import type { CustomerPage, ViewCatalogEntry } from '@/profileContract'
import { shortDate, useViewList, useViewSource, type ReportReply } from './documents'
import { erpnextBoot } from './session'
import { useCompleteList } from './sales'
import { maskPageNumber } from '@/privacyMask'
import { formatCell } from '@/dataView'
import { sayCurrency, formatDecimalMoney, sumAmount } from '@/utils/salesDisplay'
import type { NumberOriginStatement, OriginQuantityLine, OriginVoucher } from './numberOrigin'

type Row = Record<string, unknown>
type PageReport = ReportReply<Row> & {
  columns?: { fieldname: string; fieldtype: string; options?: string }[]
  add_total_row?: boolean; skip_total_row?: boolean; truncated?: boolean; has_more?: boolean; total_count?: number
}
type Source = CustomerPage['sources'][number]
type Column = CustomerPage['columns'][number]
const numeric = (col: Column) => ['Currency', 'Int', 'Float', 'Long Int'].includes(col.fieldtype || '')
function unit(col: Column, source: Source, row: Row) {
  if (col.fieldtype !== 'Currency') return col.unit || ''
  const ref = col.options
  const code = !ref || ref === 'Company:company:default_currency' ? source.company_currency
    : /^[A-Z]{3}$/.test(ref) ? ref : row[ref]
  return typeof code === 'string' && /^[A-Z]{3}$/.test(code) ? code : ''
}
type Line = { group: string; at: string; source: Source; name: string; values: Row; status: string }
type Cell = { label: string; value: string | null; voucher?: OriginVoucher; statement?: Extract<NumberOriginStatement, { kind: 'sum' }> }
export type PageGroup = ReturnType<typeof groupLines>[number]

/** 列表沿用全量翻页，报表只收带原单的明细。来源缺一份或栏位没读到时不出部分合计。 */
export function readCustomerPage(view: ViewCatalogEntry, config: CustomerPage) {
  const sources = config.sources.map(source => {
    const cacheKey = ['customer-page', view.view_id, erpnextBoot.value?.default_company, erpnextBoot.value?.user, source.id]
    if (source.kind === 'list') {
      const read = useCompleteList(useViewList<Row>(view, source.id, undefined, { cacheKey }))
      return { source, read, rows: () => read.data }
    }
    const read = useViewSource<PageReport>(view, source.id, undefined, { cacheKey })
    return { source, read, columns: () => read.data?.columns, rows: () => {
      const data = read.data
      if (!data || data.error || data.message || data.truncated || data.has_more || read.preparedError
        || (data.total_count != null && data.result?.length !== data.total_count)) return null
      // Frappe 标明另加了总计时，最后一行是数组，明细是带字段名的对象。标记和形状都对才移除。
      const rows = data.add_total_row && !data.skip_total_row && Array.isArray(data.result?.[data.result.length - 1])
        ? data.result?.slice(0, -1) : data.result
      const link = data.columns?.find(c => c.fieldname === source.document)
      if (link?.fieldtype === 'Link' && link.options === source.doctype) return rows
      if (link?.fieldtype === 'Dynamic Link' && link.options && rows?.every(row => row?.[link.options!] === source.doctype)) return rows
      return null
    } }
  })
  const page = computed(() => ({ ...config, columns: config.columns.map(col => {
    const report = sources.find(s => s.source.id === col.source)?.columns?.()
    const field = report?.find(f => f.fieldname === col.field)
    return field ? { ...col, fieldtype: field.fieldtype, options: field.options } : col
  }) }))
  const rowsOrIssue = computed(() => {
    const result: Line[] = []
    for (const { source, rows } of sources) {
      const records = rows()
      if (!Array.isArray(records)) return null
      const fields = page.value.columns.filter(col => col.source === source.id)
      for (const col of fields) {
        if (!col.fieldtype) return `${source.title} 找不到栏目 ${col.field}`
        if (col.aggregate && !['最近一次', '最早一次'].includes(col.aggregate)) return `${col.field} 的 aggregate 请选择最近一次或最早一次`
        if (col.aggregate && !['Date', 'Datetime'].includes(col.fieldtype)) return `${col.field} 不是日期栏，请去掉 aggregate`
        if (!numeric(col) && !col.aggregate && ['卡片看板', '工作台', '按月统计', '大屏'].includes(config.layout)) {
          return `${source.title}的「${col.label}」不能直接归并。日期请选择最近一次或最早一次，其他请改用台账逐单查看。`
        }
        if (col.fieldtype !== 'Currency') continue
        const missing = records.filter(row => row && !unit(col, source, row))
        if (missing.length) return `${source.title}的「${col.label}」缺少币种，请核对 ${col.options || '公司本币'}：${missing.map(row => row[source.document || 'name']).join('、')}。暂不合计。`
      }
      const seen = new Set<string>()
      for (const row of records) {
        if (!row || typeof row !== 'object' || Array.isArray(row)) return null
        const name = row[source.document || 'name'], group = row[source.group], date = row[source.date]
        const status = source.status ? row[source.status] : ''
        if (source.stages && (typeof status !== 'string' || !source.stages.includes(status))) {
          return `${source.title}的状态栏 ${source.status} 读到「${status || '空值'}」，请核对 status，把可能出现的状态原值列入这个来源的 stages。`
        }
        if (typeof name !== 'string' || !name || typeof group !== 'string' || !group
          || typeof date !== 'string' || !/^\d{4}-\d{2}-\d{2}/.test(date) || typeof status !== 'string'
          || (source.kind === 'list' && seen.has(name))
          || fields.some(col => {
            const value = row[col.field]
            if (!numeric(col)) return source.kind === 'list' && !(col.field in row)
            return !(typeof value === 'number' || (typeof value === 'string' && value.trim())) || !Number.isFinite(Number(value))
          })) return null
        seen.add(name)
        result.push({ group, at: date.slice(0, 10), source, name, values: row, status })
      }
    }
    return result.sort((a, b) => b.at.localeCompare(a.at))
  })
  const lines = computed(() => Array.isArray(rowsOrIssue.value) ? rowsOrIssue.value : null)
  const issue = computed(() => typeof rowsOrIssue.value === 'string' ? rowsOrIssue.value : null)
  return { reads: sources.map(item => item.read), lines, issue, page }
}

// 每一格与抽屉从同一组原单取数，不能把发货和应收按客户连表后重复累计。
export function groupLines(page: CustomerPage, lines: Line[], by: (line: Line, index: number) => string, detail = false) {
  const groups = new Map<string, Line[]>()
  lines.forEach((line, i) => {
    const key = by(line, i)
    if (!groups.has(key)) groups.set(key, [])
    groups.get(key)!.push(line)
  })
  return Array.from(groups, ([key, items]) => ({
    key, items,
    cells: page.columns.flatMap<Cell>(col => {
      const source = page.sources.find(s => s.id === col.source)!
      const rows = items.filter(item => item.source.id === col.source)
      const { label, field, fieldtype: kind, options } = col
      if (!numeric(col)) {
        if (!detail && !col.aggregate) return []
        const item = rows.reduce<Line | undefined>((best, row) => {
          const value = row.values[field]
          if (value == null || value === '') return best
          if (!best) return row
          const order = String(value).localeCompare(String(best.values[field]))
          return (col.aggregate === '最近一次' ? order > 0 : order < 0) ? row : best
        }, undefined)
        const raw = item?.values[field]
        const value = kind === 'Date' && item ? shortDate(raw, item.at)
          : formatCell(kind === 'Check' && item ? Boolean(Number(raw)) : raw, kind === 'Datetime' ? 'datetime' : 'text')
        const link = kind === 'Dynamic Link' && options ? item?.values[options] : kind === 'Link' ? options : null
        const voucher = item && link ? { doctype: String(link), name: String(raw) } : item && (kind === 'Date' || kind === 'Datetime') ? { doctype: source.doctype, name: item.name } : undefined
        return [{ label, value, voucher }]
      }
      const money = kind === 'Currency'
      const units = new Map<string, OriginQuantityLine[]>()
      for (const [i, item] of rows.entries()) {
        const code = unit(col, source, item.values)
        if (!units.has(code)) units.set(code, [])
        units.get(code)!.push({
          key: String(i), at: item.at, qty: Number(item.values[field]), action: item.group, groupAction: source.title,
          voucher: { doctype: source.doctype, name: item.name },
        })
      }
      if (!units.size) units.set('', [])
      return Array.from(units, ([code, lines]) => {
        const total = money ? sumAmount(lines.map(l => l.qty)) : lines.reduce((sum, l) => sum + l.qty, 0)
        return { label, value: lines.length ? money ? formatDecimalMoney(total) : maskPageNumber(formatCell(total)) : null,
          statement: { kind: 'sum' as const, unit: sayCurrency(code), money, total, source: source.title, lines } }
      })
    }),
  }))
}
