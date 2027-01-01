import { computed, shallowRef, ref } from 'vue'
import { call, useCall } from 'frappe-ui'
import { sayDay, sayStatus, siteToday } from './documents'
import { sayUom } from '@/utils/salesDisplay'

export interface ConsumablesConfig {
  warehouses: { label: string; name: string }[]
  stockEntryTypes: string[]
}

export interface Warehouse {
  name: string
  warehouse_name: string
}

export interface Item {
  name: string
  item_name: string
  stock_uom: string
  disabled: 0 | 1
}

export interface EntryType {
  name: string
  purpose: 'Material Receipt' | 'Material Issue' | 'Material Transfer'
}

export interface Movement {
  name: string
  item_code: string
  stock_uom: string
  actual_qty: number
  qty_after_transaction: number
  posting_date: string
  posting_time: string
  voucher_type: 'Stock Entry' | 'Stock Reconciliation'
  voucher_no: string
}

export interface CountLine {
  item_code: string
  warehouse: string
  quantity_difference: number
}

type Line = { item_code: string; qty: number; s_warehouse?: string; t_warehouse?: string; batch_no?: string }
export interface StockEntry {
  name: string; docstatus: number; modified: string; posting_date: string
  stock_entry_type: string; bizhub_source_key: string
  items: (Line & { item_name: string; uom: string })[]
}

export type StockDocument = StockEntry & { doctype: string; owner: string; company: string }

type Original = Pick<StockEntry, 'name' | 'bizhub_source_key'> & { modified?: string }

async function readStockEntry(row: Original, owner: string, company: string) {
  const doc = await call<StockDocument>('frappe.client.get', { doctype: 'Stock Entry', name: row.name })
  if (!doc?.name || doc.doctype !== 'Stock Entry' || doc.name !== row.name || doc.owner !== owner || doc.company !== company || !doc.bizhub_source_key
    || doc.bizhub_source_key !== row.bizhub_source_key || !doc.items?.[0]?.item_code || !doc.modified
    || ![0, 1].includes(doc.docstatus) || (doc.docstatus === 0 && row.modified && doc.modified !== row.modified))
    throw new Error('这张单有变化，请核对最新记录。')
  return doc
}

export async function discardStockDraft(row: StockEntry, owner: string, company: string, current: () => boolean) {
  const doc = await readStockEntry(row, owner, company)
  if (doc.docstatus !== 0) throw new Error('这张单已登记。')
  if (!current() || !window.confirm('丢弃这张未提交的草稿？' + entryLabel(row))) return false
  await call('frappe.desk.form.save.discard', { doctype: 'Stock Entry', name: doc.name })
  return true
}

export function entryTitle(row: StockEntry) {
  const item = row.items[0]!
  return `${item.item_name || item.item_code} · ${item.qty} ${sayUom(item.uom)}`
}

export function entryTime(row: Pick<StockEntry, 'posting_date' | 'modified'>) {
  const time = row.modified.slice(11, 16)
  return row.posting_date === siteToday() ? time : `${sayDay(row.posting_date)} ${time}`
}

export function entryMeta(row: StockEntry) {
  const item = row.items[0]!
  const warehouses = [item.s_warehouse, item.t_warehouse].filter(Boolean).join(' → ')
  return [entryTime(row), sayStatus(row.stock_entry_type), warehouses].filter(Boolean).join(' · ')
}

function entryLabel(row: StockEntry) {
  return `${entryTitle(row)} · ${entryMeta(row)}`
}

// 只从本人的原单找回草稿。相似的收发不能自动认成同一笔，也不能悄悄再记一笔。
export function useStockEntries(prefix: string, types: string[]) {
  const rows = shallowRef<StockEntry[]>([])
  const drafts = computed(() => rows.value.filter(row => row.docstatus === 0))
  const recent = computed(() => {
    const today = siteToday()
    return rows.value.filter(row => row.docstatus === 1 && row.modified >= today)
  })
  const pending = shallowRef<Original>()
  const readFailed = ref(false)
  const problem = ref('')
  const list = useCall<StockEntry[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list', method: 'POST', immediate: false, refetch: false,
  })
  async function refresh(owner: string, company: string) {
    problem.value = ''
    const timer = setTimeout(() => list.abort(), 30000)
    try {
      const data = await list.submit({
        doctype: 'Stock Entry', order_by: 'modified desc', limit_page_length: 0,
        filters: { owner, company, stock_entry_type: ['in', types], bizhub_source_key: ['like', prefix + '%'], docstatus: ['<', 2] },
        or_filters: [['docstatus', '=', 0], ['modified', '>=', siteToday()]],
        fields: ['name', 'modified', 'docstatus', 'posting_date', 'stock_entry_type', 'bizhub_source_key',
          { items: ['item_code', 'item_name', 'qty', 'uom', 's_warehouse', 't_warehouse', 'batch_no'] }],
      })
      if (!data?.length && !(await call<{ has_permission: boolean }>('frappe.client.has_permission',
        { doctype: 'Stock Entry', docname: '', perm_type: 'read' })).has_permission) {
        problem.value = '只能选择库存单，请联系管理员开通明细查看权。'
        return false
      }
      if (!data || data.some(row => !row.name || !row.bizhub_source_key?.startsWith(prefix) || !row.modified
        || !row.items?.[0]?.item_code || !row.items[0].qty || ![0, 1].includes(row.docstatus))) {
        problem.value = '只能看到部分单据内容，请联系管理员开通库存单明细查看权。'
        return false
      }
      rows.value = data
      return true
    } catch (error) {
      problem.value = (error as { type?: string })?.type === 'PermissionError'
        ? '没有库存单查看权，请联系管理员开通后重新核对。'
        : '暂时连不上账本，无法确认是否已登记。请联网后重试。'
      return false
    } finally {
      readFailed.value = Boolean(problem.value)
      clearTimeout(timer)
    }
  }

  function remember(entry: StockEntry) {
    rows.value = [entry, ...rows.value.filter(row => row.name !== entry.name)]
  }

  // 回执丢失时，昨天已交的原单不会出现在今天的列表里。查不清就保留原号，不能另开一张。
  async function recheck(owner: string, company: string, row = pending.value) {
    if (!row) return
    try {
      const doc = await readStockEntry(row, owner, company)
      remember(doc)
      problem.value = ''
      readFailed.value = false
      if (doc.docstatus === 1) pending.value = undefined
      return doc
    } catch (error) {
      pending.value = { name: row.name, bizhub_source_key: row.bizhub_source_key }
      const { exc_type, status } = error as { exc_type?: string; status?: number }
      problem.value = status === 404 || exc_type === 'DoesNotExistError' ? '找不到原单，请联系管理员核对。'
        : status === 403 || exc_type === 'PermissionError' ? '没有原单查看权，请联系管理员。' : '未能核实原单，请重新核对，不要重填。'
      readFailed.value = true
    }
  }

  // 两个标签同时点，后一个须等前一个办完再看账本。锁不保存单号或表单。
  async function start(owner: string, company: string, type: string, line: Line, save: () => Promise<void>) {
    const seen = rows.value
    const run = async () => {
      if (!await refresh(owner, company)) return
      const prior = rows.value.find(row => {
        const item = row.items[0]!
        return row.stock_entry_type === type && item.item_code === line.item_code && Number(item.qty) === line.qty
          && (item.s_warehouse || '') === (line.s_warehouse || '') && (item.t_warehouse || '') === (line.t_warehouse || '')
          && (item.batch_no || '') === (line.batch_no || '')
      })
      if (prior && !seen.some(row => row.name === prior.name && row.modified === prior.modified)) {
        problem.value = prior.docstatus ? '刚刚已登记过相同的收发，请先核对今天的登记。' : '刚刚有同样的草稿，请先核对上面的草稿。'
        return
      }
      if (prior && !window.confirm(`${prior.docstatus ? '今天已登记' : '已有草稿'}：${entryLabel(prior)}。如果是刚才那笔，请取消并核对原单。确定另外登记一笔吗？`)) return
      await save()
    }
    if (navigator.locks) await navigator.locks.request(prefix + company + ':' + owner, run)
    else await run()
  }
  return { drafts, recent, problem, readFailed, refresh, remember, start, pending, recheck }
}
