// 总管确认卡及回读、时间显示和旧会话清理。
import { call } from 'frappe-ui'
import { reloadBusinessRules } from './api'
import { pageApply, refusalText, type PageRequest } from './erpnext/write/gate'
import { officialSaved, saveOfficial, undoOfficial, type OfficialStep } from './erpnext/write/official'
import { erpnextBoot, pageWrite } from './erpnext/session'
import { dutyCommentMeta } from './erpnext/attention'
import type { PresentedView } from './dataView'
import { BEIJING_TIME_ZONE, parseServerTime } from '@bizhub-shared/snapshotFreshness'

export const DOCK_STORAGE_PREFIX = 'bizhub_director_dock:'

// 总管出的“请所有者确认”卡片：只展示要提交的内容；所有者本人点确认后，改账拿卡上的 request 用当前登录身份
// 直接调站内确认口（与业务卡片直提共用），待办处理调现有待办入口。
export type ConfirmChange = { field: string; label: string; before?: unknown; after: unknown; more?: boolean }
export type ConfirmCard = {
  card_version: 1
  title: string
  owner_quote: string
  can_confirm: boolean
  // 出卡助手写的一句建议与理由：只显示，确认时不回传。
  advice?: string
} & (
  | {
    kind: 'business_edit'; dataset_key: string; row_key: string; row_label: string
    request: PageRequest
    changes: ConfirmChange[]; warnings: string[]
    create?: boolean; steps?: number
  }
  | {
    kind: 'work_item_action'; item_key: string; about?: string; note: string; preview_hash: string
    action: { action_id: string; label: string; writes: boolean }
    changes?: { label: string; before: string; after: string }[]
  }
  // 改定制（账本开关、助手这些）：steps 由本人登录按先后走账本官方保存，见 erpnext/write/official.ts。
  | { kind: 'customize'; changes: ConfirmChange[]; warnings: string[]; steps: OfficialStep[] }
)
export type ConfirmState = 'pending' | 'submitting' | 'reading' | 'unverified' | 'done' | 'stale' | 'forbidden' | 'failed' | 'dismissed' | 'partial' | 'undone'
// 卡上和刷新后留下的那一行用同一套说法。
export type CardChip = { text: string; tone: string }
export const CARD_CHIPS: Record<ConfirmState, CardChip> = {
  pending: { text: '等你确认', tone: 'warn' },
  submitting: { text: '提交中…', tone: '' },
  reading: { text: '正在回读', tone: '' },
  unverified: { text: '待核对', tone: 'warn' },
  done: { text: '已改好', tone: 'ok' },
  stale: { text: '没有保存', tone: 'danger' },
  forbidden: { text: '没有权限', tone: 'danger' },
  failed: { text: '没有保存', tone: 'danger' },
  dismissed: { text: '没有提交', tone: '' },
  partial: { text: '只存了一部分', tone: 'danger' },
  undone: { text: '已撤回', tone: '' },
}
// undo：存好以后怎么撤回（只有改定制的卡有）；撤过了就去掉。
export type ConfirmCardView = { action_id: string; card: ConfirmCard; state: ConfirmState; message?: string; acknowledged?: boolean; undo?: OfficialStep[] }

export type DockMessage = {
  role: 'user' | 'assistant'
  content: string
  view?: PresentedView
  confirm?: ConfirmCardView
  id?: number
}

const nonEmpty = (value: unknown) => typeof value === 'string' && value.trim().length > 0
const plainObject = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value)

// 卡片只接受这三种形状；缺少提交所需的轮次或原值就不渲染。
export function validateConfirmCard(card: unknown): { ok: true } | { ok: false; reason: string } {
  const value = card as Partial<ConfirmCard> & Record<string, unknown> | null
  if (!value || typeof value !== 'object' || value.card_version !== 1) return { ok: false, reason: 'invalid_card' }
  if (!nonEmpty(value.title) || !nonEmpty(value.owner_quote) || typeof value.can_confirm !== 'boolean') return { ok: false, reason: 'invalid_card' }
  if (value.kind === 'business_edit') {
    const request = value.request
    return nonEmpty(value.dataset_key) && plainObject(request) && nonEmpty(request.key) && Array.isArray(request.actions)
      && request.actions.length && Array.isArray(value.changes) && value.changes.length && Array.isArray(value.warnings)
      ? { ok: true } : { ok: false, reason: 'invalid_card' }
  }
  if (value.kind === 'customize') {
    return Array.isArray(value.steps) && value.steps.length && Array.isArray(value.changes) && value.changes.length
      && Array.isArray(value.warnings) ? { ok: true } : { ok: false, reason: 'invalid_card' }
  }
  if (value.kind === 'work_item_action') {
    const action = value.action as Record<string, unknown> | undefined
    return nonEmpty(value.item_key) && nonEmpty(value.preview_hash) && plainObject(action)
      && nonEmpty(action.action_id) && nonEmpty(action.label)
      ? { ok: true } : { ok: false, reason: 'invalid_card' }
  }
  return { ok: false, reason: 'invalid_card' }
}

// 入口拒绝 → 卡片状态：待办刚变过、单据刚被改过都不盖掉别人的修改（站内拦下回 417，待办入口回 409）。
export function confirmOutcome(
  kind: ConfirmCard['kind'],
  error: { status?: number; detail?: unknown },
): { state: ConfirmState; message: string } {
  const detail = plainObject(error.detail) ? String(error.detail.message || '') : String(error.detail || '')
  if (error.status === 403) return { state: 'forbidden', message: '当前账号没有这项权限，没有写入任何数据。' }
  if ([404, 409, 417].includes(Number(error.status))) {
    const fallback = kind === 'work_item_action' ? '这条待办刚变过或已经处理了。' : '这条记录刚被改过。'
    return {
      state: 'stale',
      message: `${detail || fallback}请再问一次总管，按最新情况重新出卡。`,
    }
  }
  return { state: 'failed', message: detail || '提交失败，没有写入任何数据，请稍后重试。' }
}

export function newDockId(prefix: string) {
  const random = typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID().replace(/-/g, '')
    : `${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`
  return `${prefix}_${random.slice(0, 24)}`
}

export const activeReadbacks = new Set<() => Promise<void>>()

export function directorCards(
  messages: () => DockMessage[],
  isStreaming: () => boolean,
  persist: () => void,
  scrollToEnd: () => void,
  applyWorkItemAction: typeof import('./api').applyWorkItemAction,
) {
  function insertCard(content: { confirm: ConfirmCardView }) {
    const thread = messages()
    const last = thread[thread.length - 1]
    const card: DockMessage = { role: 'assistant', content: '', ...content }
    if (isStreaming() && last?.role === 'assistant' && !last.confirm) {
      thread.splice(thread.length - 1, 0, card)
    } else {
      thread.push(card)
    }
    persist()
    scrollToEnd()
  }

  function updateConfirm(actionId: string, patch: Partial<ConfirmCardView>) {
    const message = messages().find((item) => item.confirm?.action_id === actionId)
    if (!message?.confirm) return
    message.confirm = { ...message.confirm, ...patch }
    persist()
  }

  // 回执只在当前卡片的生命周期内使用。结果不明时只允许重读，绝不再次调用写口。
  const receipts = new WeakMap<ConfirmCard, Record<string, any>>()
  const latest = (view: ConfirmCardView) => messages().find(m => m.confirm?.action_id === view.action_id)?.confirm

  async function verify(card: Extract<ConfirmCard, { kind: 'work_item_action' }>) {
    const result = receipts.get(card)
    if (result?.item_key !== card.item_key || result?.action?.action_id !== card.action.action_id) return false
    const read = result.readback
    // 通用版交件时服务端已当场回读过待办和那句话；它是普通评论，没有下面要比的标记（#4823）。
    if (result.status === 'handed_off' && read?.owner_words?.verified === true) return true
    if (result.status === 'handed_off' && read?.owner_words?.feedback_id) {
      const reply = await call<{ content: string }>('frappe.client.get', {
        doctype: 'Comment', name: read.owner_words.feedback_id,
      })
      const meta = dutyCommentMeta(reply.content)
      return !!result.actor && meta?.actor === result.actor && meta?.item_key === card.item_key
        && meta?.event_key === read.owner_words.event_key && meta?.text === card.note.trim()
    }
    return result.status === 'applied' && (read?.verified === true || read?.formal_readback_verified === true)
  }

  async function confirmCard(view: ConfirmCardView, acknowledged: boolean) {
    const confirm = latest(view)
    if (!confirm || confirm !== view || !confirm.card.can_confirm || !erpnextBoot.value?.user) return
    const { action_id: id, card } = confirm
    const retryRead = confirm.state === 'unverified'
    // 改定制由官方按本人权限把关，不看“页面写账”那个角色。
    if (!retryRead && card.kind !== 'customize' && !pageWrite.value) return
    if (!retryRead && confirm.state !== 'pending' && confirm.state !== 'failed') return
    if (!retryRead && card.kind !== 'work_item_action' && card.warnings.length && !acknowledged) return
    const account = erpnextBoot.value
    const current = () => erpnextBoot.value === account && latest(view)?.card === card
    const refresh = () => Promise.all(Array.from(activeReadbacks, (read) => read()))
    if (card.kind === 'customize') {
      updateConfirm(id, { state: retryRead ? 'reading' : 'submitting', acknowledged, message: '正在回读…' })
      try {
        const saved = retryRead ? await officialSaved(card.steps) : true
        const undo = retryRead ? undefined : await saveOfficial(card.steps)
        await refresh().catch(() => {})
        if (!current()) return
        updateConfirm(id, saved ? { state: 'done', message: '已保存。', undo }
          : saved === null ? { state: 'unverified', message: '没收到结果，请到那一页看有没有新加出来，没有再重新说一次。' }
            : { state: 'failed', message: '核过了，刚才没有存进去，可以再点一次。' })
      } catch (reason) {
        if (!current()) return
        const { status, message, undo } = reason as { status?: number; message: string; undo?: OfficialStep[] }
        if (status === 417) void refresh().catch(() => {})
        // 几步里断在中间：前面存进去的如实说，给“撤回”，不让人再点一次把前面的重复存一遍。
        updateConfirm(id, undo?.length ? { state: 'partial', undo, message: `前 ${undo.length} 步存好了，后面没存成：${message}` }
          : status && status < 500 ? { state: status === 403 ? 'forbidden' : status === 417 || status === 404 ? 'stale' : 'failed', message }
            : { state: 'unverified', message: '没收到结果，点“重新核对”看存进去没有，先别另外再改一次。' })
      }
      return
    }
    if (card.kind === 'business_edit') {
      // 站内同一事务里写完并逐栏回读过，回“已办”就是写成了。没收到回执时只试办不写：写成过的会认出这张卡。
      updateConfirm(id, { state: retryRead ? 'reading' : 'submitting', acknowledged, message: '正在回读…' })
      try {
        const status = await pageApply(card.request, retryRead)
        if (status === 'preview') {
          if (current()) updateConfirm(id, { state: 'failed', message: '核过了，刚才没有写进去，可以再点一次。' })
          return
        }
        if (card.dataset_key === 'owner_thresholds') await reloadBusinessRules().catch(() => {})
        await refresh().catch(() => {})
        if (current()) updateConfirm(id, { state: 'done', message: '已保存，结果已核对。' })
      } catch (reason) {
        if (!current()) return
        const status = (reason as { status?: number }).status
        updateConfirm(id, status && status < 500 ? confirmOutcome(card.kind, { status, detail: refusalText(reason) })
          : { state: 'unverified', message: '没收到结果，点“重新核对”看写成没有，切勿另外再办一次。' })
      }
      return
    }
    if (!retryRead) {
      updateConfirm(id, { state: 'submitting', acknowledged })
      try {
        const response = await applyWorkItemAction({
          item_key: card.item_key, action_id: card.action.action_id, note: card.note || null,
          expected_preview_hash: card.preview_hash,
        })
        if (!current()) return
        receipts.set(card, response.data)
      } catch (reason: any) {
        if (!current()) return
        const status = reason?.response?.status
        if ([400, 403, 409, 422].includes(status)) {
          updateConfirm(id, confirmOutcome(card.kind, { status, detail: reason.response.data?.detail }))
          return
        }
      }
    }
    if (!current()) return
    updateConfirm(id, { state: 'reading', message: '正在回读…' })
    let verified = false
    try {
      const [matches] = await Promise.all([verify(card), refresh()])
      verified = matches
    } catch { /* 保持待核对，重读不触发提交 */ }
    if (!current()) return
    if (verified) {
      receipts.delete(card)
      updateConfirm(id, { state: 'done', message: '已处理，结果已核对。' })
    } else updateConfirm(id, { state: 'unverified', message: '结果待核对' })
  }

  async function undoCard(confirm: ConfirmCardView) {
    const { action_id: id, state } = confirm
    if (latest(confirm) !== confirm || (state !== 'done' && state !== 'partial') || !confirm.undo?.length) return
    updateConfirm(id, { state: 'reading', message: '正在撤回…' })
    try {
      await undoOfficial(confirm.undo)
      await Promise.all(Array.from(activeReadbacks, (read) => read())).catch(() => {})
      updateConfirm(id, { state: 'undone', undo: undefined, message: '已撤回，和改之前一样。' })
    } catch (reason) {
      updateConfirm(id, { state, message: (reason as Error).message })
    }
  }

  function dismissCard(confirm: ConfirmCardView) {
    if (latest(confirm) !== confirm || !confirm.card.can_confirm || (confirm.state !== 'pending' && confirm.state !== 'failed')) return
    updateConfirm(confirm.action_id, { state: 'dismissed', message: '你选了不提交，没有写入任何数据。' })
  }

  return { insertCard, confirmCard, undoCard, dismissCard }
}

type DockStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem' | 'key' | 'length'>

export function dockStorageKey(account: string) {
  return `${DOCK_STORAGE_PREFIX}${account}`
}

// Logout clears legacy per-account dock cache cleanly.
export function clearDockStorage(storage: DockStorage, keepAccount: string | null = null) {
  const keep = keepAccount === null ? null : dockStorageKey(keepAccount)
  const keys: string[] = []
  for (let index = 0; index < storage.length; index += 1) {
    const key = storage.key(index)
    if (key && key.startsWith(DOCK_STORAGE_PREFIX) && key !== keep) keys.push(key)
  }
  keys.forEach((key) => storage.removeItem(key))
}

// 北京时间到分钟：2026-09-25 10:00（全站北京时间口径，不随电脑时区变，#3880）。
const BEIJING_MINUTE = new Intl.DateTimeFormat('sv-SE', {
  timeZone: BEIJING_TIME_ZONE, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})
export function formatMinute(iso: string) {
  const value = parseServerTime(iso)
  return value ? BEIJING_MINUTE.format(value) : ''
}

export function snapshotLabel(generatedAt: string) {
  const text = formatMinute(generatedAt)
  return text ? `截至 ${text}（快照）` : '快照'
}
