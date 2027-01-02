import { computed, ref, watch } from 'vue'
import { call, useCall } from 'frappe-ui'
import type { Allocation } from '../procurement'
import { pageWrite } from '../session'
import router from '@/router'
import { hasPermission } from '@/stores/auth'
import { publishPageWrite } from '@/api'

// 页面写账唯一门禁。手机页（/mobile 下各页签）只看不改：卡里的更正、改价、挂款、作废入口都跟着隐藏；
// 待办回复走工作台待办动作，不经这里。路由切换时随当前路径响应式变化（路径不含 /app 前缀）。
const onMobilePage = computed(() => {
  const current = router.currentRoute.value
  const path = current.path.toLowerCase()
  return path === '/mobile' || path.startsWith('/mobile/') || String(current.name || '').startsWith('mobile-')
})

// 总管弹给他、他本人点的那张卡不分手机电脑（所有者 12-11：本人可以在手机上直接点确认），认 pageWrite。
export { pageWrite }
export const writeReady = computed(() => pageWrite.value && !onMobilePage.value)
export const operationsWrite = computed(() => writeReady.value && hasPermission('operations.write'))

type SalesMethod = 'receive_payment'
  | 'set_vat_allocations' | 'put_vat_invoice' | 'create_sales_invoice'
type ProcurementMethod = 'pay_supplier' | 'put_vat_invoice' | 'set_vat_allocations'
type MoneyMethod = `sales_money.${SalesMethod}` | `procurement_money.${ProcurementMethod}`
  | 'ledger_apply.page_apply'  // 改单、作废、从来源单生成的共用入口：payload 只写 actions，编号和预览指纹这里带

export interface MoneyAction {
  method: MoneyMethod
  payload: Record<string, unknown>
}

export function allocatePayment(name: string, field: 'payment_allocations' | 'purchase_payment_allocations', rows: unknown[]): MoneyAction {
  return { method: 'ledger_apply.page_apply', payload: { actions: [
    { op: 'change', row_key: 'Payment Entry:' + name, patch: { [field]: rows } },
  ] } }
}

export type WriteRequest =
  | { kind: 'receipt' }
  | { kind: 'serviceInvoice' }
  | { kind: 'relink'; payment: string }
  | { kind: 'unlink'; payment: string; invoice: string }

export function salesInvoiceAmounts(lines?: Allocation[], amountOf: (amount: number) => number = Number) {
  const totals = new Map<string, number>()
  for (const line of lines || []) {
    if (line.reference_doctype !== 'Sales Invoice') continue
    totals.set(line.reference_name, (totals.get(line.reference_name) || 0) + amountOf(line.allocated_amount))
  }
  return totals
}

// 站内确认口（总管确认卡与业务卡片直提共用）：预览和确认交同一份内容，权限、版本冲突、重复提交都由站内按本人判。
export interface PageRequest { key: string; actions: Record<string, unknown>[]; reason?: string; expect?: string }
export const newConfirmKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
  (byte) => byte.toString(16).padStart(2, '0')).join('')

export async function pageConfirmation(request: PageRequest, preview: boolean) {
  const result = await call<{ status: 'preview' | 'applied' | 'already_done'; expect?: string; documents?: { doctype: string; name: string }[] }>('bizhub_erp.ledger_apply.page_apply',
    { payload: JSON.stringify({ ...request, preview }) })
  if (preview) request.expect ??= result.expect
  else publishPageWrite()
  return result
}

export async function pageApply(request: PageRequest, preview: boolean) {
  return (await pageConfirmation(request, preview)).status
}

export const refusalText = (error: unknown) => plain(resultMessage(error, '')).trim()

interface MoneyResult {
  status: 'preview' | 'applied' | 'already_done' | 'needs_review'
  docs?: Record<string, unknown>
  cancelled?: string[]
  name?: string
  expect?: string
  names?: string[]  // needs_review：像是记过的那几张，答“是另一单”时带回去
  summary?: string
  changes?: { label: string; before?: string | number; after?: string | number }[]
  error?: string
}

export function positiveAllocations(
  amounts: Iterable<readonly [string, number | string]>,
  field: 'purchase_invoice' | 'sales_invoice',
) {
  return [...amounts].flatMap(([name, value]) => {
    const amount = Number(value)
    return amount > 0 ? [{ [field]: name, amount }] : []
  })
}

/** 补付款的办理依据：挂了应付单就写付的是哪几张，不让人再写一遍；没挂（预付）才要人写。 */
export function payBasis(rows: { key: string; text: string; plain?: string }[], allocations: Record<string, unknown>[]) {
  const first = rows.find((row) => row.key === allocations[0]?.purchase_invoice)
  return first ? { basis: `付 ${first.plain ?? first.text}${allocations.length > 1 ? ` 等 ${allocations.length} 张应付单` : ''}` } : {}
}

function plain(text: string) {
  return text.replace(/<[^>]+>/g, '').replace(/&nbsp;/g, ' ')
}

function resultMessage(error: unknown, fallback: string) {
  const details = error as { messages?: string[]; message?: string } | null
  // 账本回的话前面常带一截英文错误类名（ValidationError: …），给人看时去掉。
  const said = (details?.messages?.length ? details.messages : [details?.message || ''])
    .map(text => text.replace(/^(?:[\w.]+(?:Error|Exception|Rejected):\s*)+/, ''))
  return said.filter(Boolean).join('；') || fallback
}

function procurementSummary(text: string, request: MoneyAction, result?: MoneyResult) {
  const allocations = (request.payload.allocations || []) as Record<string, unknown>[]
  const identifiers = ['purchase_invoice', 'purchase_order', 'payment_entry', 'vat_invoice']
  const names = [result?.name, ...Object.values(result?.docs || {}), ...(result?.cancelled || []),
    ...[request.payload, ...allocations].flatMap((row) => identifiers.map((key) => row[key]))]
    .filter((name): name is string => typeof name === 'string' && Boolean(name))
  let summary = plain(text)
  for (const name of [...new Set(names)].sort((left, right) => right.length - left.length)) {
    summary = summary.split(name).join('')
  }
  return summary.replace(/\b(?:ACC-(?:PINV|PAY)|PUR-(?:ORD|REC)|VAT(?:-INV)?)-[\w-]*\d[\w-]*/gi, '')
    .replace(/\b(?:bizhub|bos):[^\s，；]+/gi, '')
    .replace(/[「“(（]\s*[」”)）]/g, '').replace(/ +/g, ' ').trim()
}

export function useMoneyPreview(
  view: 'sales' | 'customer' | 'procurement' | 'supplier',
  action: () => MoneyAction | null,
  canSubmit: () => boolean,
  saved: (name?: string) => void,
  changeBusy?: (value: boolean) => void,
) {
  const customer = view === 'customer'
  const sales = view === 'sales' || customer
  const basis = ref('')
  const phase = ref<'edit' | 'preview' | 'confirm' | 'apply' | 'done'>('edit')
  const result = ref<MoneyResult>()
  const error = ref('')
  const busy = computed(() => phase.value === 'preview' || phase.value === 'apply')
  const completed = computed(() => phase.value === 'done')
  const confirmed = ref('')
  const reason = computed(() => [action()?.payload.basis, basis.value.trim()].filter(Boolean).join('\n') || (sales ? '页面办理' : ''))
  // 账本说像是记过的那几张；人看过、答了“是另一单”才放进 distinct 再试。改了内容就重新问。
  const alike = ref<string[]>([])
  const distinct = ref<string[]>([])
  const input = computed(() => JSON.stringify([action(), distinct.value, customer ? basis.value.trim() : reason.value]))
  const previewed = computed(() => Boolean(confirmed.value) && confirmed.value === input.value)
  const enabled = computed(() => writeReady.value && action() && reason.value && canSubmit() && !busy.value && !completed.value)
  const activeMethod = ref<MoneyMethod>()
  let ticket = { key: '', expect: '' }
  const resource = view === 'supplier' || customer ? null : useCall<MoneyResult, { payload: string }>({
    url: computed(() => activeMethod.value ? `/api/v2/method/bizhub_erp.${activeMethod.value}` : ''),
    method: 'POST', immediate: false, refetch: false,
  })
  watch(() => JSON.stringify(action()), () => { alike.value = []; distinct.value = [] })
  watch(input, () => {
    if (phase.value === 'confirm') phase.value = 'edit'
    confirmed.value = ''
    if (!customer && (!sales || !busy.value)) error.value = ''
  })

  async function submit(preview: boolean) {
    const request = action()
    if (!enabled.value || !request || (!preview && !previewed.value)) return
    const snapshot = input.value
    const change = request.method === 'ledger_apply.page_apply'
    if (change && preview) ticket = { key: newConfirmKey(), expect: '' }
    const payload = JSON.stringify(change ? { ...request.payload, ...ticket, reason: reason.value, preview } : { ...request.payload, basis: reason.value, preview, expect: preview ? undefined : ticket.expect, ...(distinct.value.length && { distinct_from: distinct.value }) })
    activeMethod.value = request.method
    phase.value = preview ? 'preview' : 'apply'
    changeBusy?.(true)
    error.value = ''
    alike.value = []
    let response: MoneyResult | undefined
    try {
      response = resource
        ? await resource.submit({ payload })
        : await call<MoneyResult>(`bizhub_erp.${request.method}`, { payload })
      if (sales && response?.status === 'needs_review' && response.names?.length) {
        confirmed.value = ''
        if (input.value !== snapshot) return
        alike.value = response.names
        error.value = plain(response.summary || '')
        return
      }
      if (sales) {
        const accepted = preview ? 'preview' : 'applied'
        if (!response || (response.status !== accepted && response.status !== 'already_done')) {
          throw new Error('没有收到办理结果，请重读单据后确认。')
        }
      } else if (view === 'procurement' && (!response || !['preview', 'applied', 'already_done'].includes(response.status))) {
        throw new Error(response?.error || '这笔需要核对，请重新读取单据确认。')
      }
      result.value = sales || !response ? response : {
        ...response, summary: procurementSummary(response.summary || '', request, response),
      }
      if (!preview) {
        if (sales) phase.value = 'done'
        saved(response?.name)
      } else if (input.value === snapshot) {
        ticket.expect = response?.expect || ''
        confirmed.value = snapshot
        phase.value = 'confirm'
      }
    } catch (cause) {
      confirmed.value = ''
      const text = resultMessage(cause, view === 'sales' ? '办理失败' : '没写成')
      error.value = customer ? plain(text).trim() || '没写成'
        : sales ? plain(text).replace(/\b(?:ACC-(?:SINV|PAY)|VAT|BOS)-[\w-]+/gi, '').trim() || '办理失败'
        : procurementSummary(text, request, view === 'procurement' ? response : undefined) || '没写成'
    } finally {
      if (busy.value) phase.value = 'edit'
      changeBusy?.(false)
    }
  }

  function another() {
    distinct.value = [...distinct.value, ...alike.value]
    void submit(true)
  }

  return { alike, another, basis, phase, result, error, busy, completed, previewed, enabled, submit }
}
