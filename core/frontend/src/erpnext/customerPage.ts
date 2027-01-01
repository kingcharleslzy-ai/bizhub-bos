import { computed } from 'vue'
import type { CustomerPage, ViewCatalogEntry } from '@/profileContract'
import { useViewList, useViewSource, type ReportReply } from './documents'
import { useCompleteList } from './sales'
import { maskPageNumber } from '@/privacyMask'
import { fmtFixed, fmtNumber, sayCurrency } from '@/utils/salesDisplay'
import type { OriginQuantityLine } from './numberOrigin'

type Row = Record<string, unknown>
type PageReport = ReportReply<Row> & {
  columns?: { fieldname: string; fieldtype: string; options?: string }[]
  add_total_row?: boolean; skip_total_row?: boolean; truncated?: boolean; has_more?: boolean; total_count?: number
}
type Source = CustomerPage['sources'][number]
type Line = { group: string; at: string; source: Source; name: string; values: Row; status: string }
export type PageGroup = ReturnType<typeof groupLines>[number]

/** 列表沿用全量翻页，报表只收带原单的明细。来源缺一份或栏位没读到时不出部分合计。 */
export function readCustomerPage(view: ViewCatalogEntry, page: CustomerPage) {
  const sources = page.sources.map(source => {
    if (source.kind === 'list') {
      const read = useCompleteList(useViewList<Row>(view, source.id, undefined, { cacheKey: ['customer-page', source.id] }))
      return { source, read, rows: () => read.data }
    }
    const read = useViewSource<PageReport>(view, source.id)
    return { source, read, rows: () => {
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
  const rowsOrIssue = computed(() => {
    const result: Line[] = []
    for (const { source, rows } of sources) {
      const records = rows()
      if (!Array.isArray(records)) return null
      const fields = page.columns.filter(col => col.source === source.id).map(col => col.field)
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
          || fields.some(f => !((typeof row[f] === 'number' || (typeof row[f] === 'string' && row[f].trim())) && Number.isFinite(Number(row[f]))))) return null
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
export function groupLines(page: CustomerPage, lines: Line[], by: (line: Line, index: number) => string) {
  const groups = new Map<string, Line[]>()
  lines.forEach((line, i) => {
    const key = by(line, i)
    if (!groups.has(key)) groups.set(key, [])
    groups.get(key)!.push(line)
  })
  return Array.from(groups, ([key, items]) => ({
    key, items,
    cells: page.columns.map(col => {
      const money = /^[A-Z]{3}$|元/.test(col.unit)
      const details: OriginQuantityLine[] = []
      let total = 0
      for (const item of items) {
        if (item.source.id !== col.source) continue
        const qty = Number(item.values[col.field])
        total += qty
        details.push({ key: String(details.length), at: item.at, qty, action: item.group, groupAction: item.source.title,
          voucher: { doctype: item.source.doctype, name: item.name } })
      }
      const source = page.sources.find(s => s.id === col.source)!
      return { label: col.label, value: details.length ? maskPageNumber(money ? fmtFixed(total, 2) : fmtNumber(total, 3)) : null,
        statement: { kind: 'sum' as const, unit: sayCurrency(col.unit), money, total, source: source.title, lines: details } }
    }),
  }))
}
