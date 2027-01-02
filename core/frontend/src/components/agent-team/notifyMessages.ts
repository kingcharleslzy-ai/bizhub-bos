// 总管主动发消息的真实读写（议题 #5515、#5517）：走约定里的一对口子
// read_messages / save_messages / try_message / start_person / person_status，页面、总管确认卡、外部 AI 共用同一份账本单据。
import { reactive, ref } from 'vue'
import { call, frappeRequest, toast } from 'frappe-ui'
import { publishPageWrite } from '@/api'
import { USER_STATE_CLEARED_EVENT } from '@/clientState'
import { activeReadbacks } from '@/directorSession'
import { may } from '@/erpnext/rights'
import { refusalText } from '@/erpnext/write/gate'
import {
  readMessages, saveError,
  type OutboundKind as Kind, type OutboundMessages as Messages, type OutboundPerson as Person, type OutboundTo as To,
} from '@/erpnext/write/official'
import { savedToast } from '../customize/savedToast'

export type { Kind, Messages, Person, To }
export type KindPatch = { key: string; enabled?: boolean; time?: string; to?: To[] }
export type SavePatch = { kinds?: KindPatch[]; people?: { user: string; can_ask?: boolean; remove?: boolean }[] }
export type PairingStart = { code: string; channel: string; qr: string; qr_doctype?: string; qr_docname?: string; expires_at: string }
export type PairingStatus = {
  status: 'waiting' | 'need_remark' | 'paired' | 'expired'
  code: string; user?: string; name?: string; remark?: string; wechat_title?: string; warning?: string
}

const CHANNELS: Record<string, string> = { wechat: '微信', feishu: '飞书', dingtalk: '钉钉', wecom: '企业微信', email: '邮件' }
const STALE_TEXT = '别人刚改过，已经换成最新的'
const empty = (): Messages => ({ kinds: [], people: [], companies: [], channels: [], me: '', problems: [], modified: {} })

export const messages = reactive<Messages>(empty())
export const loaded = ref(false)
export const loading = ref(false)
export const saving = ref(false)
export const loadError = ref('')
export const staleNotice = ref('')

let inflight: Promise<void> | null = null
const apply = (next?: Partial<Messages> | null) => { Object.assign(messages, empty(), next || {}); loaded.value = true; loadError.value = '' }
export const officialError = (error: unknown) => refusalText(error) || saveError(error).message
const isConflict = (error: unknown) => ((error || {}) as { exc_type?: string }).exc_type === 'TimestampMismatchError'

export function loadMessages(force = false): Promise<void> {
  if (!force && loaded.value) return Promise.resolve()
  if (inflight) return inflight
  loading.value = true
  const run = readMessages()
    .then(apply, (error) => { loadError.value = officialError(error) || '主动发消息设置没读到，请再试一次' })
    .finally(() => { loading.value = false; if (inflight === run) inflight = null })
  return (inflight = run)
}

// 总管确认卡确认或撤回后自动重读，页面当场看到最新值；退出或换人时清状态。
activeReadbacks.add(() => loadMessages(true))
if (typeof window !== 'undefined') {
  window.addEventListener(USER_STATE_CLEARED_EVENT, () => {
    Object.assign(messages, empty()); loaded.value = false; loadError.value = ''; staleNotice.value = ''; inflight = null
  })
}

export const canEditMessages = () => may('System Settings', 'write')
export const manyCompanies = () => messages.companies.length > 1
export const companyName = (id: string) => messages.companies.find((c) => c.id === id)?.name || id
export const channelName = (ch: string) => messages.channels.find((c) => c.channel === ch)?.name || CHANNELS[ch] || ch
export const person = (user: string) => messages.people.find((row) => row.user === user)
export const kindOf = (key: string) => messages.kinds.find((row) => row.key === key)
export const nameOf = (who: Person) => who.name + (who.user === messages.me ? '（我）' : '')
export const viaText = (who: Person) => who.via.map((r) => channelName(r.channel) + (r.ok ? '' : '（掉线了）')).join('、') || '未绑渠道'
export const canAsk = (who: Person) => who.via.some((row) => row.channel !== 'email')
export const cannotAskText = (who: Person) => (who.via.some((row) => row.channel === 'email') ? '邮件不能问' : '还没绑微信，不能问')
export const entry = (kind: Kind, user: string) => kind.to.find((row) => row.user === user)
export const picked = (kind: Kind, user: string) => {
  const row = entry(kind, user)
  if (!row || row.invalid) return []
  return row.companies.length ? row.companies : messages.companies.map((c) => c.id)
}
export const cloneTo = (list: To[], byCompany = false): To[] => list.map((row) => ({
  user: row.user,
  companies: [...row.companies],
  ...(row.invalid ? { invalid: true, ...(row.condition ? { condition: row.condition } : {}) }
    : byCompany && !row.companies.length ? { all_companies: true } : {}),
}))

// “陈会计（样板配件厂）”：只收其中几家的写上是哪几家；认不出来的条件绝不显示成全收；历史只读 last.to 时只显示在名单里的真人，不露旧编号或程序账号邮箱。
export function listToText(list: To[], emptyText = '还没选人', knownOnly = false) {
  const names = list.flatMap((row) => {
    const who = person(row.user)
    const label = who ? nameOf(who) : knownOnly ? '' : (row.name || row.user)
    if (!label) return []
    const scope = row.invalid ? '（条件有误，请重选）' : row.companies.length && manyCompanies() ? `（${row.companies.map(companyName).join('、')}）` : ''
    return [label + scope]
  })
  return names.length ? names.join('、') : emptyText
}
export const isRuleKind = (kind: Kind) => kind.key.startsWith('notif:')
export const RULE_WHO_TEXT = '发给谁在规则页定'
export const whoText = (kind: Kind) => listToText(kind.to, isRuleKind(kind) ? RULE_WHO_TEXT : '还没选人')
export const kindsFor = (who: Person) => messages.kinds.filter((kind) => entry(kind, who.user))

export function summary() {
  if (!loaded.value) return loading.value ? '正在读…' : loadError.value ? '没读到' : ''
  if (!messages.channels.length && !messages.problems.length) return '还没接能发消息的渠道'
  // 只数开着且真有人收的种类，避免把按岗位发、这里没另选人的规则提醒混进总数。
  const on = messages.kinds.filter((kind) => kind.enabled && kind.to.length > 0)
  if (!on.length) return messages.kinds.some((kind) => kind.enabled) ? '还没选收件人' : '都停着'
  const timed = on.filter((kind) => kind.when.time).slice(0, 2).map((kind) => `${kind.name} ${kind.when.time}`)
  const people = new Set(on.flatMap((kind) => kind.to.map((row) => row.user))).size
  return `${timed.join('、')}${on.length > timed.length ? `${timed.length ? ' 等 ' : ''}${on.length} 种` : ''}，发给 ${people} 人`
}
export function askSummary() {
  if (!loaded.value) return loading.value ? '正在读…' : loadError.value ? '没读到' : ''
  const asking = messages.people.filter((who) => who.can_ask && canAsk(who))
  const chs = [...new Set(asking.flatMap((who) => who.via.filter((r) => r.channel !== 'email').map((r) => channelName(r.channel))))]
  return `${asking.length ? `${asking.map((who) => who.name).join('、')}在${chs.join('、') || '微信'}里问，` : ''}系统里老板和管理员`
}

// 统一存口：只传改的那几样；417 冲突自动换回最新并说明，不吞改动；没权限按官方拒绝原话说清。
async function runSave(patch: SavePatch) {
  staleNotice.value = ''
  try {
    const after = await call<Messages>('bizhub_erp.customize.save_messages', {
      ...(patch.kinds?.length ? { kinds: patch.kinds } : {}),
      ...(patch.people?.length ? { people: patch.people } : {}),
      modified: messages.modified,
    })
    apply(after)
    publishPageWrite()
    const missed = (patch.people || []).some((p) => p.can_ask !== undefined && Boolean(person(p.user)?.can_ask) !== p.can_ask)
      || (patch.kinds || []).some((k) => {
        const cur = kindOf(k.key)
        return (k.enabled !== undefined && cur?.enabled !== k.enabled) || (Boolean(k.time) && cur?.when.time !== k.time)
      })
    if (missed) throw new Error('没改上，账本回读仍是原样')
  } catch (error) {
    if (isConflict(error)) {
      await loadMessages(true).catch(() => {})
      staleNotice.value = STALE_TEXT
      throw Object.assign(new Error(STALE_TEXT), { conflict: true })
    }
    throw new Error(officialError(error))
  }
}

export async function savePatch(done: string, patch: SavePatch, undoPatch?: SavePatch): Promise<boolean> {
  if (saving.value) return false
  saving.value = true
  try {
    await runSave(patch)
    if (undoPatch) savedToast(done, () => runSave(undoPatch), () => undefined)
    else toast.success(done)
    return true
  } catch (error) {
    const err = error as Error & { conflict?: boolean }
    if (err.conflict) toast.warning(err.message)
    else toast.error(err.message)
    return false
  } finally {
    saving.value = false
  }
}

export const toggleKind = (kind: Kind, on: boolean) => savePatch(`${kind.name}${on ? '打开了' : '停了'}`,
  { kinds: [{ key: kind.key, enabled: on }] }, { kinds: [{ key: kind.key, enabled: kind.enabled }] })
export const retimeKind = (kind: Kind, time: string) => savePatch(`${kind.name}改到 ${time} 发`,
  { kinds: [{ key: kind.key, time }] }, kind.when.time ? { kinds: [{ key: kind.key, time: kind.when.time }] } : undefined)
export const sendTo = (kind: Kind, who: Person, on: boolean) => {
  const wasInvalid = Boolean(entry(kind, who.user)?.invalid)
  const before = cloneTo(kind.to, kind.by_company)
  const next = on
    ? [...before.filter((r) => r.user !== who.user), { user: who.user, companies: [], ...(kind.by_company ? { all_companies: true } : {}) }]
    : before.filter((r) => r.user !== who.user)
  return savePatch(`${kind.name}${on ? '会发给' : '不再发给'}${who.name}`, { kinds: [{ key: kind.key, to: next }] },
    wasInvalid ? undefined : { kinds: [{ key: kind.key, to: before }] })
}
export const pickCompany = (kind: Kind, who: Person, id: string, on: boolean) => {
  const ids = [...new Set(on ? [...picked(kind, who.user), id] : picked(kind, who.user).filter((item) => item !== id))]
  if (!ids.length) return sendTo(kind, who, false)
  const wasInvalid = Boolean(entry(kind, who.user)?.invalid)
  const all = ids.length === messages.companies.length && manyCompanies()
  const before = cloneTo(kind.to, kind.by_company)
  const next = before.map((r) => (r.user === who.user
    ? { user: r.user, companies: all ? [] : ids, ...(all ? { all_companies: true } : {}) }
    : r))
  return savePatch(`${who.name}的${kind.name}改成${all ? '全部公司都收' : `只收${ids.map(companyName).join('、')}的`}`,
    { kinds: [{ key: kind.key, to: next }] }, wasInvalid ? undefined : { kinds: [{ key: kind.key, to: before }] })
}
export const toggleAsk = (who: Person, on: boolean) => savePatch(`${who.name}${on ? '能' : '不能'}问总管了`,
  { people: [{ user: who.user, can_ask: on }] }, { people: [{ user: who.user, can_ask: who.can_ask }] })
export async function removePerson(who: Person) {
  if (saving.value) return
  saving.value = true
  try { await runSave({ people: [{ user: who.user, remove: true }] }); toast.success(`不再发给${who.name}`) }
  finally { saving.value = false }
}
export async function tryKind(kind: Kind) {
  try {
    const res = await call<{ message?: string }>('bizhub_erp.customize.try_message', { key: kind.key })
    toast.success(res?.message || `已发一条${kind.name}给你自己`)
  } catch (error) { toast.error(officialError(error)) }
}
export const startPerson = (channel: string, name = '') =>
  call<PairingStart>('bizhub_erp.customize.start_person', { channel, user: '', name })
export const personStatus = (code: string) =>
  frappeRequest<PairingStatus>({ url: '/api/method/bizhub_erp.customize.person_status', method: 'GET', params: { code } })
export const verifyPerson = (code: string) =>
  call<PairingStatus & { ok?: boolean }>('bizhub_erp.customize.verify_person', { code })
