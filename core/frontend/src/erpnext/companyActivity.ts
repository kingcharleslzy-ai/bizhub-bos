// 公司动态和大屏共享实时业务事件。单据评论、修改记录和原件仍直读 ERPNext。
import { computed, reactive } from 'vue'
import { call, useDoc, useList } from 'frappe-ui'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { liveResourceKey } from '@/api'
import { COLUMN_DICTIONARY } from '@bizhub-desktop-profile/generated/columnDictionary'
import { fieldEntry, isHiddenField } from '@/dataView'
import { DOCUMENT_DETAIL_FIELDS, DOCUMENT_FIELDS, dutyCommentMeta, plainText } from './attention'
import { sayDuty } from '@/utils/businessText'
import { displayLedgerName } from '@/utils/salesDisplay'
import { batchLabel } from '@bizhub-shared/presentationText'
import { maskMoneyText } from '@/privacyMask'
import { humanRemarks, sayStatus, viewListCall, viewSourceCall, type ReportReply } from './documents'
import { SAYINGS, kindOfDelivery, kindOfInvoice, kindOfVat, sayRelated, toEvent, type DocEvent, type EventKind } from './sayings'

export type ActivityVersion = '登记' | '更正' | '作废'

export interface ActivityTable { title: string; columns: string[]; rows: string[][]; more?: number }

export interface ActivityEvent extends DocEvent {
  at: string
  doc: Record<string, any>
  related?: ActivityEvent[]
  /** 同一件事的几张合成一条时，里面的每一张。 */
  parts?: ActivityEvent[]
  version: ActivityVersion
  late: boolean
  facts: ActivityTable[]
  sourceKeys: string[]
}

interface NativeDocument { doctype: string; doc: Record<string, any> }
interface ActivityRow {
  activity_ref: string
  document_type: string | null
  action: string
  business_date: string | null
  recorded_at: string
  title: string
  headline?: string
  tag_label?: string
  belt_amount?: number | null
  native_document?: NativeDocument
  related_documents?: NativeDocument[]
  activity_tags?: string[]
  facts_tables?: ActivityTable[]
  source_keys?: string[]
  /** 报表里补记那一组（1）还是当天（0）。 */
  late?: number
  /** 上一条合成的里面的一张（1）。 */
  indent?: number
  party?: string
}

export function activityKind(doctype: string, doc: Record<string, any>): EventKind {
  switch (doctype) {
    case 'Sales Invoice': return kindOfInvoice(doc as Parameters<typeof kindOfInvoice>[0])
    case 'Delivery Note': return kindOfDelivery(doc as Parameters<typeof kindOfDelivery>[0])
    case 'VAT Invoice': return kindOfVat(doc as Parameters<typeof kindOfVat>[0])
    case 'Payment Entry': return doc.payment_type === 'Pay' ? 'supplierPayment' : 'payment'
    case 'Purchase Invoice': return 'purchase'
    case 'Purchase Receipt': return 'purchaseReceipt'
    case 'Purchase Order': return 'purchaseOrder'
    case 'Stock Reconciliation': return 'stockCount'
    case 'Stock Entry': return 'inventoryAction'
    case 'Subcontracting Order':
    case 'Subcontracting Receipt':
    case 'Processing Task': return 'processingTask'
    case 'Production Run': return 'growthDaily'
    default: return 'projectedActivity'
  }
}

const siteClock = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
})
const siteTime = (value: string) => siteClock.format(new Date(value))

function projectedEvent(row: ActivityRow, late: boolean, native = row.native_document): ActivityEvent {
  const date = row.business_date || siteTime(row.recorded_at).slice(0, 10)
  const doctype = native?.doctype || (row.document_type === 'growth_daily_log' ? 'Production Run' : '')
  const doc = native?.doc || {}
  const kind = row.document_type === 'sales_payment' ? 'payment' : activityKind(doctype, doc)
  const base = native ? toEvent(kind, doc) : null
  const tags = row.activity_tags || []
  return {
    key: row.activity_ref, kind, doctype, name: doc.name || '', date, doc,
    customer: base?.customer || '', customerName: base?.customerName || (native ? '' : row.party) || '',
    text: (row.headline || row.title).replace(/[¥$€£] ?-?[\d,.]+/g, (money) => maskMoneyText(money)), detail: tags.length ? tags.join(' · ') : base?.detail || '',
    amount: native === row.native_document ? row.belt_amount ?? null
      : native?.doctype === row.native_document?.doctype ? null : base?.amount ?? null,
    tone: tags.length ? 'done' : base?.tone || 'info', note: tags.join(' · ') || base?.note || row.tag_label || row.title,
    tag2: null, partyPage: base?.partyPage || null, searchText: row.headline || row.title,
    at: siteTime(row.recorded_at), late,
    version: row.action === 'cancelled' ? '作废' : row.action === 'amended' || row.action === 'field_changed' ? '更正' : '登记',
    facts: row.facts_tables || [], sourceKeys: row.source_keys || [],
  }
}

/** 某一天的动态读报表 Company Activity（视图目录 messages.patrol 登记的来源，总管照同一份取数；页面取数合同，#4271）。
 * 报表一次回全天，当天和补记按行里的 late 分两组。缓存按账号和日期隔离，只保留在内存，30 秒内不重读（和原来一样）。 */
export function useDayActivity(day: string, { immediate = true } = {}) {
  const resource = useReadResource<ReportReply<ActivityRow>>({
    key: liveResourceKey('company-activity', { day }), enabled: immediate, background: true,
    readOptions: { ttlMs: 30_000 },
    fetcher: async () => {
      const { report, filters } = viewSourceCall('messages.patrol', 'activity', { day })
      return call<ReportReply<ActivityRow>>('frappe.desk.query_report.run', { report_name: report, filters: JSON.stringify(filters) })
    },
  })
  const grouped = (late: boolean) => {
    const list: ActivityEvent[] = []
    for (const row of resource.data.value?.result || []) {
      if (Boolean(row.late) !== late) continue
      const event = { ...projectedEvent(row, late), related: row.related_documents?.map((native) => projectedEvent(row, late, native)) }
      if (row.indent) (list[list.length - 1]!.parts ||= []).push(event)
      else list.push(event)
    }
    return list
  }
  const events = computed(() => grouped(false))
  const lateEvents = computed(() => grouped(true))
  const read = reactive({
    data: resource.data, loading: resource.initialLoading,
    error: computed(() => resource.error.value || resource.data.value?.message || null),
    reload: resource.refresh,
  })
  return { reads: [read], events, lateEvents }
}

/** 客户端里能直接对准这一张单的页面（打开就选中它）；没有的回 null，在原地弹单据卡。
 * 待办的“打开原单据”、公司动态的“打开这张单”和全站单据卡共用（#4009）。 */
export function pinpointPage(doctype: string, name: string, value: Record<string, unknown>): { path: string; query: Record<string, string> } | null {
  const year = String(value.posting_date || value.transaction_date || value.invoice_date || '').slice(0, 4)
  switch (doctype) {
    case 'Payment Entry':
      return value.party_type === 'Supplier' ? { path: '/procurement', query: { section: 'payments', year, sel: `Payment Entry:${name}` } } : null
    case 'Purchase Invoice':
      // 期初应付不在采购流水里（期初不算当年采购），原地弹单据卡。
      return value.is_opening === 'Yes' ? null : { path: '/procurement', query: { year, sel: `${doctype}:${name}` } }
    case 'Purchase Receipt':
      // 应付已经记全的收货单不在采购流水里（流水认应付单那一行），去了那页选不中，原地弹单据卡（#5268）。
      if (Number(value.per_billed) >= 100) return null
    // falls through
    case 'Purchase Order':
      return { path: '/procurement', query: { year, sel: `${doctype}:${name}` } }
    case 'VAT Invoice':
      return value.direction === '进项' ? { path: '/procurement/invoices', query: { year, sel: name } } : null
    case 'Production Run':
      return { path: '/growth/current', query: { filter: 'all', run: name } }
    default:
      return null
  }
}

/** 更正的是哪张旧单：读原单，按说法模板说成“11-08 销售 1,000 片…”，不写单号。 */
export function useAmendedOriginal(doctype: string, name: string) {
  return useDoc<Record<string, any>>({
    doctype, name,
  })
}
export function sayOriginal(event: ActivityEvent, doc: Record<string, any>) {
  if (event.kind === 'inventoryAction') return String(doc.posting_date || '')
  return sayRelated(activityKind(event.doctype, doc), doc)
}

export interface VersionRow { name: string; owner: string; creation: string; data: string }
export interface CommentRow { name: string; comment_email: string | null; comment_by: string | null; creation: string; content: string | null }

/** 这张单谁改过、改了什么（ERPNext 自带修改记录）。跟着单子一起读：修改记录的列表只给系统管理员，看得到这张单的人照账本自带的单据页都看得到它的修改记录。 */
export function useDocVersions(doctype: string, name: string) {
  const read = useReadResource<VersionRow[]>({
    key: liveResourceKey('company-activity-versions', { doctype, name }), background: true,
    fetcher: async () => {
      // 单据页的原生取数口：带着 docs 时 frappe-ui 的 call 才把 docinfo 一起交回来。
      const reply = await call<{ docinfo?: { versions?: VersionRow[] } }>('frappe.desk.form.load.getdoc', { doctype, name })
      if (!reply?.docinfo) throw new Error('修改记录没读到')
      return reply.docinfo.versions || []
    },
  })
  return reactive({ data: read.data, loading: read.initialLoading, error: read.error, reload: read.refresh })
}

/** 这张单上的评论（为什么改、读单留的话）。 */
export function useDocComments(doctype: string, name: string) {
  return useList<CommentRow>({
    doctype: 'Comment', fields: ['name', 'comment_email', 'comment_by', 'creation', 'content'],
    filters: { reference_doctype: doctype, reference_name: name, comment_type: 'Comment' }, orderBy: 'creation desc', limit: 20,
    cacheKey: ['desktop-company-activity-comments', doctype, name],
  })
}

/** 修改记录里改了哪几栏：自带 Version.data 的 changed 是 [栏, 旧值, 新值]；明细表改的行在 row_changed、加的删的在 added／removed。
 * 系统栏（修改时间这类）和内部编号栏不列。 */
export function versionChanges(row: VersionRow, doctype = ''): { field: string; label: string; from: string; to: string }[] {
  try {
    const data = JSON.parse(row.data || '{}') as {
      changed?: [string, unknown, unknown][]
      row_changed?: [string, number, string, [string, unknown, unknown][]][]
      added?: [string, unknown][]
      removed?: [string, unknown][]
    }
    const real = (data.changed || [])
      .filter(([field, from, to]) => !SYSTEM_FIELDS.has(field) && !isHiddenField(COLUMN_DICTIONARY, field) && !sameValue(from, to))
    // 有中文栏名的一栏一栏写“从什么改成什么”；没有中文名的（ERPNext 自带栏本站是英文）只记个数，不把程序栏名摆上页面。
    // 状态栏的值是 ERPNext 自带的英文（Draft、Return、Cancelled……）：走全站那一份状态中文对照。
    const say = (field: string, value: unknown) => (STATUS_FIELDS.has(field) && (typeof value === 'string' || typeof value === 'number')
      ? sayStatus(value, doctype || undefined) || sayValue(value) : sayValue(/remark|description/.test(field) ? humanRemarks(String(value ?? '')) : value))
    const named = real.map(([field, from, to]) => ({ field, label: fieldLabel(doctype, field), from: say(field, from), to: say(field, to) }))
      .filter((change) => change.label !== change.field && change.from !== change.to)
    const others = real.length - named.length
    const rows = (data.row_changed || []).length + (data.added || []).length + (data.removed || []).length
    return [
      ...named,
      ...(rows ? [{ field: '', label: '明细', from: '', to: `改了 ${rows} 行` }] : []),
      ...(others ? [{ field: '', label: '另外', from: '', to: `${others} 处小改动` }] : []),
    ]
  } catch {
    return []
  }
}

const STATUS_FIELDS = new Set(['status', 'docstatus', 'tracking_status'])
// 后四样跟着挂接算出来，改挂时中间会空一下，单列出来看着像有款没分。
const SYSTEM_FIELDS = new Set(['modified', 'modified_by', 'creation', 'owner', 'idx', '_user_tags', '_comments', '_assign', '_liked_by',
  'unallocated_amount', 'allocated_total', 'total_allocated_amount', 'base_total_allocated_amount'])

/** 栏名说成中文：先看这类单据挂待办时登记的中文栏名，再看列名字典；都没有才写原名（ERPNext 自带栏名本站是英文，没有中文）。 */
export function fieldLabel(doctype: string, field: string) {
  const own = DOCUMENT_FIELDS[doctype]?.find(([name]) => name === field)?.[1]
    || DOCUMENT_DETAIL_FIELDS[doctype]?.find(([name]) => name === field)?.[1]
  return own || fieldEntry(COLUMN_DICTIONARY, field)?.entry.label || field
}

/** 内部编码（小写字母打头、带下划线或冒号，或只是一个英文词；网址、邮箱不算）当空的说，认法和账本动态那份 `_said_changes` 一样。 */
const sayable = (value: unknown) => {
  const text = String(value ?? '')
  // 批次只说编号；人民币不写 CNY；自带的英文分组说中文。为什么：修改记录里存的是原值，不说一遍就把内部编码摆上卡片（#5196）。
  if (/^BOS-INV-|^\S+@\d+$/.test(text)) return batchLabel({ name: text }, '')
  return /^(?:[a-z][\w%./=-]*[_:](?!\/\/)[^\s@]*|[a-z]{3,})$/.test(text) ? '' : displayLedgerName(text.replace(/^CNY (?=-?[\d,.]+$)/, ''))
}

/** 0、空、没填算一样；“0:00:00”和“00:00:00”这类只差补零的时刻算一样。 */
function sameValue(from: unknown, to: unknown) {
  const norm = (value: unknown) => {
    const text = sayable(value).trim()
    if (text === '' || /^0+(?:\.0+)?$/.test(text)) return ''
    return /^\d{1,2}:\d{2}(?::\d{2})?/.test(text) ? text.replace(/^(\d):/, '0$1:') : text
  }
  return norm(from) === norm(to)
}

function sayValue(value: unknown) {
  const text = sayable(value) || '空'
  return text.length > 30 ? `${text.slice(0, 30)}…` : text
}

// ---- 记录：值班台交过的结果（筛选的结果标记写在登记 messages.patrol.records 里）----
const OUTCOMES: Record<string, { label: string; tone: DocEvent['tone'] }> = {
  done: { label: '已办结', tone: 'done' },
  not_needed: { label: '已不需要', tone: 'info' },
  shelved: { label: '先放着', tone: 'watch' },
  dev: { label: '交开发', tone: 'notice' },
}

export interface DutyRecord {
  name: string
  todo: string
  at: string
  outcome: { label: string; tone: DocEvent['tone'] }
  summary: string
  text: string
}

/** 值班台交过的结果，最新的在前；一次读 limit 条，往前翻就加大 limit（页面用 useScopedRead 按条数重建）。 */
export function useDutyRecords(limit: number) {
  // 照登记读（页面取数合同 #4271，公司动态 records）；条数随“再看更早的”加大，第一页就是登记的 60 条。
  const { doctype, fields, filters, orderBy } = viewListCall('messages.patrol', 'records')
  const read = useList<CommentRow & { reference_name: string }>({
    doctype, fields: fields as never, filters: filters as never,
    orderBy,
    limit,
    cacheKey: ['desktop-company-duty-records', limit],
  })
  const records = computed<DutyRecord[]>(() => (read.data || []).map((row) => {
    const content = String(row.content || '')
    const meta = dutyCommentMeta(content) || {}
    const outcome = OUTCOMES[String(meta.outcome || '')] || { label: '值班结果', tone: 'info' as const }
    const text = sayDuty(plainText(content).replace(/^值班台结果：/, ''))
    return {
      name: row.name, todo: row.reference_name, at: String(meta.at || row.creation || ''), outcome,
      summary: sayDuty(String(meta.summary || '')) || text.split('\n')[0] || '', text,
    }
  }))
  return { read, records }
}

/** 记录挂的那条待办：说明第一行就是这件事（如“群消息待审：某群 客户对账”）。 */
export function useRecordTodo(name: string) {
  return useList<{ name: string; description: string | null; reference_type: string | null; reference_name: string | null; status: string }>({
    doctype: 'ToDo', fields: ['name', 'description', 'reference_type', 'reference_name', 'status'],
    filters: { name }, limit: 1, cacheKey: ['desktop-company-duty-record-todo', name],
  })
}

/** 12-24 以前改单口的留言把署名、会话、防重键、快照名都写在正文里，新建的还把每一栏抄一遍：只留为什么、改了什么。
 *  现在写的已经没有这些（扩展包 document_change，#4863），这里只管旧留言。 */
function sayOldChange(text: string): string {
  const match = /^【通用更正】[^（]*（([\s\S]*?)；会话 [^）]*）：([\s\S]*)$/.exec(text) || /^【通用更正】[^（]*（([\s\S]*)）：([\s\S]*)$/.exec(text)
  if (!match) return text
  const why = match[1]!.replace(/^\S+ 凭来源[^：]*核对后(?:更正|补记|作废)：/, '看了原件：')
    .replace(/^所有者经 \S+ 会话(?:更正|补记|作废)，原话：/, '老板说：')
    .replace(/^(.{1,40}?)的单子，由 \S+ 会话执行(?:更正|补记|作废)：/, '$1提的：').replace(/[。；]+$/, '')
  const what = match[2]!.startsWith('单据类型 ') ? '' : match[2]!.replace(/；?改前原样见附件 \S+/g, '')
    .replace(/；?(?:整批)?重放键 \w+/g, '').replace(/（[a-z_0-9]+） ?/g, ' ').replace(/(?:明细 )?\b[a-z_]+ (?=第 \d+ 行)/g, '').replace(/\bqty\b/g, '数量')
  return `${why}${what && `。${what}`}`
}

/** 读单、值班台写的说明给人看：一行一行过共用去杂字（documents.ts 的 humanRemarks），内部单号、来源标记、程序代号不上页面。
 *  改单留言里“栏名 从→成”的内部编码当空的说，两头都空的那一栏不说。 */
export function eventPlainText(html: string | null | undefined) {
  const text = sayDuty(sayOldChange(plainText(String(html || ''))))
    .replace(/(Stores|Main|[\u4e00-\u9fff]) - [A-Z]{2,5}(?![\w-])/g, (_, name) => displayLedgerName(name)) // 仓库、科目后面的公司代号
    .replace(/(?<= )([^\s；→]+)→([^\s；]+)/g, (_, from, to) => `${sayable(from) || '空'}→${sayable(to) || '空'}`).replace(/[^；。\n]* 空→空(?:；|$)/gm, '')
  return text.split('\n').map((line) => humanRemarks(line)).filter(Boolean).join('\n')
}
