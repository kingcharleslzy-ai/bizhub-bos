// 定制的唯一保存口（议题 #4834）：页面上直接拨的、总管出卡确认的、撤回的，都由本人登录调账本官方保存接口。
// 为什么不走 pageApply：那条改单口明确不许碰系统设置、菜单、助手，这道防线留着。这里没有自己的权限和规则，
// 谁能改、能改成什么、留痕，全由官方按这个人判；带上单据改动时间，别人刚改过就拦下，不互相覆盖。
import { call, frappeRequest } from 'frappe-ui'
import { publishPageWrite, reloadBusinessRules } from '@/api'
import type { MenuRow } from '@/profileContract'
import { refusalText } from './gate'

type Values = Record<string, unknown>
export interface OfficialStep {
  /**
   * rename：改名，name 是旧名，新名写在 values.name；挂着它的单据由官方一起换。
   * menu：左边菜单的一层，name 是哪份菜单，values 是 { layer, items }，整份交给官方菜单的保存口。
   * rules：写给助手的规矩，values 是 { rules }（一行一条），只换规矩那一块，不碰同一栏里自动生成的公司地图。
   */
  op: 'create' | 'update' | 'delete' | 'rename' | 'menu' | 'rules' | 'vat' | 'messages'
  doctype: string
  name: string
  /** 出这一步时单据的改动时间 */
  modified: string
  values: Values
  /** 改前的值，撤回用 */
  before: Values
}
type Doc = Values & { name: string; modified: string }

// 官方菜单的读和存。读回的是这一层现在的整份菜单，藏起来的也在里面；below 是没调过时的样子。
const MENU_API = 'frappe.desk.doctype.custom_sidebar.custom_sidebar'
export const MENU_LAYER_METHOD = `${MENU_API}.get_sidebar_layer`
export interface MenuLayer { items: MenuRow[]; below: MenuRow[]; modified: string }
/** site 全公司、user 只我自己；能不能动全公司的由官方判。 */
export const readMenuLayer = (sidebar: string, layer: unknown) => frappeRequest<MenuLayer>({
  url: `/api/method/${MENU_LAYER_METHOD}`, method: 'GET', params: { sidebar, layer } })

export const RULES_METHOD = 'bizhub_erp.customize.read_rules'
export interface RuleLines { rules: string[]; modified: string }
export const readRules = () => frappeRequest<RuleLines>({ url: `/api/method/${RULES_METHOD}`, method: 'GET', params: {} })

export const MESSAGES_METHOD = 'bizhub_erp.customize.read_messages'
export interface OutboundTo { user: string; companies: string[]; name?: string; invalid?: boolean; condition?: string; all_companies?: boolean }
export interface OutboundLastSent { at: string; text: string; to: OutboundTo[] }
export interface OutboundKind {
  key: string; name: string; about: string; enabled: boolean
  when: { text: string; time: string }; by_company: boolean; to: OutboundTo[]; last: OutboundLastSent | null
}
export interface OutboundPerson { user: string; name: string; via: { channel: string; ok: boolean }[]; can_ask: boolean }
export interface OutboundChannelInfo { channel: string; name: string }
export interface OutboundMessages {
  kinds: OutboundKind[]; people: OutboundPerson[]; companies: { id: string; name: string }[]
  channels: OutboundChannelInfo[]; me: string; problems: string[]; modified: Record<string, string>
}
export const readMessages = () => frappeRequest<OutboundMessages>({ url: `/api/method/${MESSAGES_METHOD}`, method: 'GET', params: {} })

function projectMessages(doc: OutboundMessages, sample: Values): Doc {
  const out: Doc = { name: 'messages', modified: JSON.stringify(doc.modified || {}) }
  if (Array.isArray(sample.kinds)) out.kinds = (sample.kinds as Values[]).map((p) => {
    const c = doc.kinds.find(k => k.key === p.key)
    const to = (c?.to || []).map(r => (!r.companies?.length && !r.invalid ? { ...r, all_companies: true } : r))
    return { key: p.key, ...('enabled' in p ? { enabled: Boolean(c?.enabled) } : {}), ...('time' in p ? { time: c?.when?.time || '' } : {}), ...('to' in p ? { to } : {}) }
  })
  if (Array.isArray(sample.people)) out.people = (sample.people as Values[]).map((p) => ({
    user: p.user, ...('can_ask' in p ? { can_ask: Boolean(doc.people.find(x => x.user === p.user)?.can_ask) } : {}),
  }))
  return out
}

const read = (step: OfficialStep): Promise<Doc> => {
  if (step.op === 'menu') {
    return readMenuLayer(step.name, step.values.layer).then(({ items, modified }) => ({ name: step.name, modified, layer: step.values.layer, items }))
  }
  if (step.op === 'vat') return vatPlan(step.name).then(plan => ({ name: step.name, ...plan }))
  if (step.op === 'messages') return readMessages().then(found => projectMessages(found, Object.keys(step.before).length ? step.before : step.values))
  return step.op === 'rules' ? readRules().then(found => ({ name: step.name, ...found }))
    : call<Doc>('frappe.client.get', { doctype: step.doctype, name: step.name })
}
const STALE = '刚刚有人改过这一项，没有保存。先看一眼现在的样子，再改。'

/** 账本里现在的值是不是就是 wanted（子表只比交过的那几栏；0 和 "0"、空和没填算一样）。 */
function same(stored: unknown, wanted: unknown): boolean {
  if (Array.isArray(wanted)) {
    return Array.isArray(stored) && stored.length === wanted.length
      && wanted.every((row, index) => (row && typeof row === 'object'
        ? Object.entries(row as Values).every(([key, value]) => same((stored[index] as Values)[key], value)) : same(stored[index], row)))
  }
  const plain = (value: unknown) => (value === null || value === undefined || value === '' ? '' : String(value))
  return plain(stored) === plain(wanted) || (plain(wanted) !== '' && Number(stored) === Number(wanted))
}
const holds = (doc: Doc, values: Values) => Object.entries(values).every(([key, value]) => same(doc[key], value))

export function saveError(error: unknown) {
  const { exc_type: type, status } = error as { exc_type?: string; status?: number }
  const text = type === 'TimestampMismatchError' ? STALE
    : type === 'DuplicateEntryError' ? '这个名字已经有了，换一个再存。'
    : status === 404 ? '这一条已经不在了，没有保存。'
    : type === 'PermissionError' || status === 403 ? refusalText(error) || '您的账号没有改这一项的权限，没有保存。'
      : (!status || status >= 500) ? '没连上账本，请再试一次。' : refusalText(error) || '没保存成功，请再试一次。'
  return Object.assign(new Error(text), { status })
}

/** 现在的样子，读不到的说成人话。 */
export const readNow = (doctype: string, name: string) => read({ op: 'update', doctype, name, modified: '', values: {}, before: {} })
  .catch((error) => { throw saveError(error) })

/** 按先后存几步，回“怎么撤回”的几步（倒着来）。中途断了把已经存进去的那几步带在错误上。 */
export async function saveOfficial(steps: OfficialStep[]): Promise<OfficialStep[]> {
  const undo: OfficialStep[] = []
  try {
    for (const step of steps) {
      const { values } = step
      if (step.op === 'rename') {
        const fresh = String(values.name)
        await call('frappe.client.rename_doc', { doctype: step.doctype, old_name: step.name, new_name: fresh })
        undo.unshift({ ...step, name: fresh, values: { name: step.name }, before: { name: fresh } })
        continue
      }
      if (step.op === 'delete') {
        if ((await read(step)).modified !== step.modified) throw Object.assign(new Error(STALE), { status: 417 })
        await call('frappe.client.delete', { doctype: step.doctype, name: step.name })
        undo.unshift({ ...step, op: 'create', values: step.before, before: {} })
        continue
      }
      if (step.op === 'menu') {
        await call(`${MENU_API}.${values.layer === 'site' ? 'save_site_sidebar' : 'save_sidebar_customization'}`,
          { sidebar: step.name, items: JSON.stringify(values.items), modified: step.modified })
        undo.unshift({ ...step, values: step.before, before: values })
        continue
      }
      if (step.op === 'vat') {
        const now = await vatPlan(step.name, step.before as VatPlan, Boolean(values.enabled), values.rate as number | undefined)
        undo.unshift({ ...step, modified: now.modified, values: { enabled: step.before.enabled, rate: step.before.rate }, before: now })
        continue
      }
      if (step.op === 'rules') {
        await call('bizhub_erp.customize.save_rules', { rules: values.rules, modified: step.modified })
        undo.unshift({ ...step, values: step.before, before: values })
        continue
      }
      if (step.op === 'messages') {
        const withAll = (target: unknown, ref: unknown) => (Array.isArray(target) && Array.isArray(ref)
          ? (target as Values[]).map((tk) => {
            const rk = (ref as Values[]).find((k) => k.key === tk.key)
            if (!Array.isArray(tk.to) || !Array.isArray(rk?.to)) return tk
            return { ...tk, to: (tk.to as OutboundTo[]).map((row) => (!row.companies?.length && !row.invalid
              && (rk.to as OutboundTo[]).find((r) => r.user === row.user)?.companies?.length ? { ...row, all_companies: true } : row)) }
          }) : target)
        const nextKinds = withAll(values.kinds, step.before.kinds)
        const after = await call<OutboundMessages>('bizhub_erp.customize.save_messages',
          { ...values, ...(nextKinds !== undefined ? { kinds: nextKinds } : {}), modified: step.modified })
        const beforeKinds = withAll(step.before.kinds, values.kinds)
        undo.unshift({ ...step, modified: JSON.stringify(after.modified || {}),
          values: { ...step.before, ...(beforeKinds !== undefined ? { kinds: beforeKinds } : {}) }, before: values })
        continue
      }
      const doc = step.op === 'create'
        ? await call<Doc>('frappe.client.insert', { doc: { ...values, doctype: step.doctype } })
        : await call<Doc>('frappe.client.set_value', {
          doctype: step.doctype, name: step.name, fieldname: { ...values, modified: step.modified } })
      undo.unshift({ op: step.op === 'create' ? 'delete' : 'update', doctype: step.doctype, name: doc.name, modified: doc.modified,
        values: step.op === 'create' ? {} : step.before, before: step.op === 'create' ? {} : values })
    }
  } catch (error) {
    throw Object.assign(saveError(error), { undo })
  } finally {
    if (undo.length) publishPageWrite()
    // 总管把“给 AI 的说明”记着十分钟：规矩存好了叫它马上重读。
    if (undo.some(step => step.op === 'rules')) void reloadBusinessRules().catch(() => {})
  }
  return undo
}

/** 撤回：把改前的值再存一次。这几栏后来又被改成别的，就不撤，免得盖掉后来那次；同一张单上别的栏改过不碍事。 */
export async function undoOfficial(steps: OfficialStep[]): Promise<OfficialStep[]> {
  const fresh: OfficialStep[] = []
  for (const step of steps) {
    if (step.op === 'create' || step.op === 'rename') { fresh.push(step); continue }
    const doc = await read(step).catch((error) => { throw saveError(error) })
    if (step.op === 'delete' ? doc.modified !== step.modified : !holds(doc, step.before)) {
      throw new Error('这一项后来又改过，没有撤回。先看一眼现在的样子，再改。')
    }
    fresh.push({ ...step, modified: doc.modified })
  }
  return saveOfficial(fresh)
}

/** 没收到回执时核一眼存进去没有：改的看值，删的看还在不在；新建的没有单号可核，回 null。 */
export async function officialSaved(steps: OfficialStep[]): Promise<boolean | null> {
  if (steps.some(step => step.op === 'create')) return null
  for (const step of steps) {
    const now = step.op === 'rename' ? { ...step, name: String(step.values.name) } : step
    const doc = await read(now).catch((error) => {
      if ((error as { status?: number }).status === 404) return null
      throw saveError(error)
    })
    if (step.op === 'delete' ? doc : !doc || !holds(doc, step.values)) return false
  }
  return true
}

interface VatPlan extends Values { company: string; enabled: boolean; rate: number | null; modified: string }
export const vatPlan = (company: string, preview?: VatPlan, enabled?: boolean, rate?: number) =>
  call<VatPlan>('bizhub_erp.vat_split.configure', { company, ...(preview ? { preview, enabled, rate } : {}) })
