// “投一张”直投（Wave 1，接 #4279 的正式收件口）：本人登录把原件（图片、PDF、XML、OFD、表格、录音）交给读单，
// 回执只说“已收到，等待读单”和收件编号，绝不说成已入库、已记账。
// 同一次投递认同一个请求号：网断了、没拿到回执点“重试”时复用原请求号，后端按“本人＋请求号”认出是同一批，不会重投；
// 换了文件才换新请求号。
import * as profilePage from '@bizhub-desktop-profile/pageConfig'
import { computed, ref, shallowRef } from 'vue'
import {
  getSubmission, liveRead, liveResourceKey, recallSubmission, submitOriginals, type SubmissionReceipt,
} from '@/api'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { hasPermission, isAuthenticated } from '@/stores/auth'
import { useOpeningProgress } from './opening'
import { useDocumentUpdates } from './realtime'
import { erpnextBoot, onErpnextSessionReset } from './session'

// 收件口只在通用档案的后端开着（走微信群和邮件收件的企业档案，后端回“未启用通用收件”）。
// 企业档案在自己的页面配置里写 DIRECT_INTAKE_CONFIG = { enabled: true } 才出入口；没写的档案不出，免得给一个点了必错的按钮。
const declared = Reflect.get(profilePage, 'DIRECT_INTAKE_CONFIG') as { enabled?: boolean } | undefined
export const DIRECT_INTAKE_DECLARED = declared?.enabled === true
// 投原件要用本人账号在账本里存附件：没有页面写账资格的只读账号不出入口（否则选完文件才被后端拒）。
// 投原件不是记账，手机上也能投。
export const canDirectIntake = computed(() => DIRECT_INTAKE_DECLARED && isAuthenticated()
  && Boolean(erpnextBoot.value?.default_company) && Boolean(erpnextBoot.value?.bizhub_page_write))

// 和后端收件口同一份限额与格式（message_store.submit_originals、MAX_SUBMISSION_BYTES）。
export const INTAKE_MAX_FILES = 10
export const INTAKE_MAX_FILE_BYTES = 10 * 1024 * 1024
export const INTAKE_MAX_TOTAL_BYTES = 40 * 1024 * 1024
export const INTAKE_EXTENSIONS = ['.jpg', '.jpeg', '.png', '.webp', '.heic', '.gif', '.bmp', '.tif', '.tiff',
  '.pdf', '.xml', '.ofd', '.xls', '.xlsx', '.csv', '.wav', '.doc', '.docx', '.wps', '.rtf', '.ppt', '.pptx'] as const
export const INTAKE_ACCEPT = ['image/*', ...INTAKE_EXTENSIONS].join(',')

function newRequestId(): string {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return `web-${[...bytes].map((byte) => byte.toString(16).padStart(2, '0')).join('')}`
}

const extensionOf = (name: string) => (name.match(/\.[^.]+$/)?.[0] || '').toLowerCase()

/** 挑出不能投的文件，说清是哪一件、为什么。 */
export function intakeProblem(files: File[]): string {
  if (!files.length) return ''
  if (files.length > INTAKE_MAX_FILES) return `一次最多 ${INTAKE_MAX_FILES} 件，这次选了 ${files.length} 件`
  const bad = files.find((file) => !(INTAKE_EXTENSIONS as readonly string[]).includes(extensionOf(file.name)))
  if (bad) return `“${bad.name}”的格式收不了：只收图片、PDF、XML、OFD、表格和 wav 录音`
  const big = files.find((file) => file.size > INTAKE_MAX_FILE_BYTES || !file.size)
  if (big) return big.size ? `“${big.name}”超过 10 MB` : `“${big.name}”是空文件`
  const total = files.reduce((sum, file) => sum + file.size, 0)
  if (total > INTAKE_MAX_TOTAL_BYTES) return '这一批合计超过 40 MB，请分两次投'
  return ''
}

export type IntakePhase = 'idle' | 'sending' | 'received' | 'failed' | 'recalling' | 'recalled'

function failureText(error: any, fallback: string) {
  const detail = error?.response?.data?.detail
  const text = typeof detail === 'string' ? detail : detail?.message
  if (text) return String(text)
  if (!error?.response) return `${fallback}：网络没连上，点“重试”会用同一个请求号再交一次，不会重投`
  return fallback
}

// 这一次投递的状态整页共用一份：关掉抽屉再打开（电脑侧栏、手机底部抽屉都一样）还是同一批、同一个请求号和回执，
// 不会因为关了面板丢掉请求号、重开后按新一批再投；换账号或退出时清掉。
const files = shallowRef<File[]>([])
const note = ref('')
const requestId = ref('')
const phase = ref<IntakePhase>('idle')
const receipt = shallowRef<SubmissionReceipt | null>(null)
const error = ref('')
const problem = computed(() => intakeProblem(files.value))
const busy = computed(() => phase.value === 'sending' || phase.value === 'recalling')

export function useDirectIntake() {

  function choose(list: File[]) {
    if (busy.value) return
    files.value = list
    // 换了文件就是新的一次投递；没换文件的重试一直沿用原请求号。
    requestId.value = ''
    receipt.value = null
    phase.value = 'idle'
    error.value = ''
  }
  function add(list: File[]) { choose([...files.value, ...list]) }
  function remove(index: number) { choose(files.value.filter((_, at) => at !== index)) }

  async function submit() {
    if (busy.value || !files.value.length || problem.value || phase.value === 'received' || phase.value === 'recalled') return
    if (!requestId.value) requestId.value = newRequestId()
    phase.value = 'sending'
    error.value = ''
    const form = new FormData()
    form.append('request_id', requestId.value)
    if (note.value.trim()) form.append('note', note.value.trim())
    for (const file of files.value) form.append('files', file, file.name)
    try {
      receipt.value = (await submitOriginals(form)).data
      phase.value = receipt.value.media_status === 'recalled' ? 'recalled' : 'received'
    } catch (failure) {
      error.value = failureText(failure, '这次没交上')
      phase.value = 'failed'
    }
  }

  async function recall() {
    if (busy.value || !requestId.value || phase.value !== 'received') return
    phase.value = 'recalling'
    error.value = ''
    try {
      receipt.value = (await recallSubmission(requestId.value)).data
      phase.value = receipt.value.media_status === 'recalled' ? 'recalled' : 'received'
    } catch (failure) {
      error.value = failureText(failure, '这次没撤回')
      phase.value = 'received'
    }
  }

  function reset() {
    if (busy.value) return
    files.value = []
    note.value = ''
    requestId.value = ''
    receipt.value = null
    phase.value = 'idle'
    error.value = ''
  }

  return { files, note, requestId, phase, receipt, error, problem, busy, choose, add, remove, submit, recall, reset }
}

onErpnextSessionReset(() => {
  files.value = []
  note.value = ''
  requestId.value = ''
  receipt.value = null
  phase.value = 'idle'
  error.value = ''
})

/** 回执最上面那句：还没读的说“已收到，等待读单”，读过了照最新的读单状态说。 */
export function receiptHeadline(receipt: SubmissionReceipt | null, status = ''): string {
  if (!receipt) return ''
  if (receipt.media_status === 'recalled') return '已撤回'
  if (receipt.media_status !== 'ready') return '原件没收齐'
  return status && status !== 'agent_pending' ? SUBMISSION_STATUS_LABELS[status] || '处理中' : '已收到，等待读单'
}

// ---- 收件详情 ----
export const MOVEMENT_LABELS: Record<string, string> = {
  purchase_receipt: '采购收货', delivery: '销售发货', sales_return: '销售退货', allowance: '销售折让', waybill: '补快递单号',
  sales_order: '客户订单', purchase_order: '采购订单', sales_payment: '客户收款', procurement_payment_evidence: '对外付款',
  issued_invoice: '开出的发票', received_invoice: '收到的发票', account_statement: '对账单',
}
export const SUBMISSION_STATUS_LABELS: Record<string, string> = {
  pending: '没读完', agent_pending: '等待读单', pending_review: '要人确认，在待办里点', imported: '已入账', parsed: '已读完', reviewed: '已办完',
  skipped: '不用记', recalled: '已撤回', recalled_review: '已撤回',
}

/** 读单一次一张：在排队的说清前面还有几张，免得以为坏了又投一次。没在排队的回空。 */
export const queueWord = (ahead?: number | null, gap = '') => (ahead == null ? '' : gap ? '等接上大模型' : ahead ? `前面还有 ${ahead} 张` : '轮到这一张了')

/** 读单没接上能看图的大模型时照实说一句；接上了、读不到都回空。为什么：没接上排多久都不会读，写“轮到这一张了”是骗人（#5011）。
 *  认连接器页那份“读单用哪一家”；看不了连接器的（财务）认开箱进度里的“读单模型”，`told` 是投单回执当时说的。 */
export function useReaderGap(watching: () => boolean, told: () => boolean = () => false) {
  const status = liveRead('/api/ops/external-sync/status')
  const sees = () => hasPermission('operations.read')
  const hub = useReadResource({ key: () => DIRECT_INTAKE_DECLARED && watching() && sees() ? status.key : null, fetcher: status.fetcher, background: true })
  const setup = useOpeningProgress(() => DIRECT_INTAKE_DECLARED && watching() && !sees())
  const canConnect = computed(() => hasPermission('operations.write'))
  const gap = computed(() => {
    const uses = hub.data.value?.data?.connector_hub?.model_use as { what: string }[] | undefined
    const lacking = sees() ? uses && !uses.some(use => use.what === '读单')
      : told() || setup.progress.value?.steps.some(step => step.missing.includes('读单模型'))
    return lacking ? `单子收好了，接上能看图的大模型才会读${canConnect.value ? '' : '，请管理员接上'}。` : ''
  })
  return { gap, canConnect, refresh: hub.refresh }
}

/** 这一批读到哪了：交完就读一次，账本里的收件一有变化再读。 */
export function useSubmissionDetail(receipt: () => number | undefined) {
  const read = useReadResource({
    key: () => receipt() ? liveResourceKey('submission', { receipt: receipt() }) : null,
    fetcher: () => getSubmission(receipt()!), background: true, readOptions: { ttlMs: 0 },
  })
  // 投的人多半没有收件读权，收不到收件的变动；停下来问时开的待办谁都收得到。
  useDocumentUpdates(['Communication', 'ToDo'], canDirectIntake, read.refresh)
  return {
    detail: computed(() => read.data.value?.data), refresh: read.refresh,
    loading: computed(() => read.initialLoading.value || read.refreshing.value),
    error: computed(() => read.error.value ? failureText(read.error.value, '收件详情没读到') : ''),
  }
}
