// 改过什么：把账本官方的改动记录（Version）和删掉的单子（Deleted Document）念成人话，再算出怎么退回去。
// 没有自己的记录表；能改哪几样、叫什么、落在哪一栏都从定制目录来。只列这个账号自己也能改的那几样，谁读得到由官方判。
// 撤回就是把改前的值再走一次官方保存，只退那一次动过的几处，后来改的别处不动；动过的那几处后来又变了，先说清楚再让人选。
import { call, frappeRequest } from 'frappe-ui'
import { FACTORY_MENU } from '@bizhub-desktop-profile/generated/viewCatalog'
import { getReaderWriteModes, setReaderWriteModes } from '@/api'
import { parseRule } from '@/erpnext/assistantRules'
import { currentUser } from '@/erpnext/accounts'
import { askMay } from '@/erpnext/rights'
import { deskRole } from '@/stores/auth'
import { readMenuLayer, readNow, readRules, saveError, saveOfficial, type OfficialStep } from '@/erpnext/write/official'
import { reloadMenu } from '@/composables/leftMenu'
import { recordTypeName } from '../wechat-workbench/workbenchUtils'

/** since：撤回前发现后来又变过，说给人听；空的就是没变过。 */
export interface Back { since: string; run: () => Promise<unknown> }
/** who 是账号；从笔记里认出来的是人名。 */
export interface Change { id: string; at: string; who: string; text: string; back?: () => Promise<Back> }

type Row = Record<string, any>
interface Spec { label: string; type?: string; options?: Record<string, string> | string[]; row_field?: string }
interface RecordKind { key: string; label: string; doctype: string; fields: Record<string, Spec> }
interface Catalog {
  settings: (Spec & { doctype: string; field: string })[]
  records: RecordKind[]
  rules: Record<'begin' | 'end' | 'map_begin' | 'map_end', string>
}
interface Version { name: string; ref_doctype: string; docname: string; owner: string; creation: string; data: string }
interface Diff { changed: [string, unknown, unknown][]; added: [string, Row][]; removed: [string, Row][] }

const RULES = 'System Settings'
const MENU = 'Custom Sidebar'
const list = <T>(doctype: string, fields: string[], filters: unknown, limit = 200) => call<T[]>('frappe.client.get_list',
  { doctype, fields, filters, order_by: 'creation desc', limit_page_length: limit })
const without = <T>(rows: T[], out: T[]) => rows.filter(row => !out.includes(row))
const untouched = (yes: boolean) => { if (yes) throw new Error('现在已经是改之前的样子，不用撤回') }
const plain = (value: unknown) => (typeof value === 'string' ? value.replace(/<br\s*\/?>/g, '\n') : value)

function say(spec: Spec, raw: unknown): string {
  const text = String(raw ?? '')
  if (spec.type === 'check') return Number(raw) ? '开' : '关'
  if (spec.type === 'yesno') return text === 'Yes' ? '开' : '关'
  if (spec.type === 'percent') return `${Number(raw)}%`
  if (!text) return '没设'
  const named = Array.isArray(spec.options) ? '' : spec.options?.[text]
  return named || (text.length > 60 ? `“${text.slice(0, 60)}…”` : text)
}

/** 一张单上改了几栏：开关、助手。子表（谁能找它）按加了谁、去掉谁算。 */
function fieldChange(row: Version, diff: Diff, title: string, specs: Record<string, Spec>): Change | null {
  const edits = Object.entries(specs).flatMap(([field, spec]) => {
    const cells = (rows: [string, Row][]) => rows.filter(([name]) => name === field).map(([, cell]) => String(cell[spec.row_field!]))
    if (spec.row_field) {
      const [added, removed] = [cells(diff.added), cells(diff.removed)]
      const [plus, minus] = [without(added, removed), without(removed, added)]
      return plus.length || minus.length ? [{ field, spec, plus, minus, from: null as unknown, to: null as unknown }] : []
    }
    const found = diff.changed.find(([name]) => name === field)
    return found ? [{ field, spec, plus: [], minus: [], from: plain(found[1]), to: plain(found[2]) }] : []
  })
  if (!edits.length) return null
  const names = (spec: Spec, cells: string[]) => cells.map(cell => say(spec, cell)).join('、')
  const text = edits.map(({ spec, plus, minus, from, to }) => (spec.row_field
    ? `${spec.label} ${[plus.length ? `加上${names(spec, plus)}` : '', minus.length ? `去掉${names(spec, minus)}` : ''].filter(Boolean).join('，')}`
    : `${spec.label} ${say(spec, from)} → ${say(spec, to)}`)).join('；')
  return { id: row.name, at: row.creation, who: row.owner, text: `${title}：${text}`, back: async () => {
    const doc = await readNow(row.ref_doctype, row.docname) as Row
    const values: Row = {}
    const before: Row = {}
    const since: string[] = []
    let same = true
    for (const { field, spec, plus, minus, from, to } of edits) {
      if (spec.row_field) {
        const cells = (doc[field] as Row[]).map(cell => String(cell[spec.row_field!]))
        same &&= !without(plus, without(plus, cells)).length && !without(minus, cells).length
        const wrap = (all: string[]) => all.map(cell => ({ [spec.row_field!]: cell }))
        if (without(plus, cells).length || without(minus, cells).length < minus.length) since.push(`“${spec.label}”现在是${names(spec, cells)}`)
        values[field] = wrap([...without(cells, plus), ...without(minus, cells)])
        before[field] = wrap(cells)
      } else {
        same &&= say(spec, doc[field]) === say(spec, from)
        if (say(spec, doc[field]) !== say(spec, to)) since.push(`“${spec.label}”现在是${say(spec, doc[field])}，撤回会变成${say(spec, from)}`)
        values[field] = from
        before[field] = doc[field]
      }
    }
    untouched(same)
    return { since: since.join('；'), run: () => saveOfficial([{ op: 'update', doctype: row.ref_doctype, name: row.docname, modified: doc.modified, values, before }]) }
  } }
}

/** “给 AI 的说明”一整栏里只看规矩那一块；没带记号的老写法，自动生成那段以外都算规矩（和账本那边的读法一样）。 */
function rulesIn(value: unknown, marks: Catalog['rules']): string[] {
  const text = String(plain(value) ?? '')
  const own = text.split(marks.begin)[1]?.split(marks.end)[0]
    ?? [text.split(marks.map_begin)[0], text.split(marks.map_end)[1]].join('\n')
  return own.split('\n').map(line => line.trim()).filter(Boolean)
}
function rulesChange(row: Version, diff: Diff, marks: Catalog['rules']): Change | null {
  const found = diff.changed.find(([field]) => field === 'agent_instructions')
  if (!found) return null
  const [from, to] = [rulesIn(found[1], marks), rulesIn(found[2], marks)]
  const [plus, minus] = [without(to, from), without(from, to)]
  if (!plus.length && !minus.length) return null
  const bare = (line: string) => { const { to: who, text } = parseRule(line); return `${who}\n${text}` }
  // 停用、再用上是同一条换了行首的记号，不念成删一条加一条。
  const swapped = new Map(plus.flatMap(line => minus.filter(old => bare(old) === bare(line)).map(old => [line, old] as const)))
  const added = plus.filter(line => !swapped.has(line))
  const dropped = without(minus, [...swapped.values()])
  const shown = (line: string) => { const rule = parseRule(line); return rule.to ? `${rule.text}（给${rule.to}）` : rule.text }
  const text = [...[...swapped.keys()].map(line => `${shown(line)} ${parseRule(line).off ? '用着 → 停用' : '停用 → 用着'}`),
    ...added.map(line => `加一条 ${shown(line)}`), ...dropped.map(line => `删掉 ${shown(line)}`)].join('；')
  return { id: row.name, at: row.creation, who: row.owner, text: `规则：${text}`, back: async () => {
    const { rules, modified } = await readRules()
    // 加上以后又停用的也是同一条，撤回照样要拿掉。
    const among = (line: string, all: string[]) => all.some(other => bare(other) === bare(line))
    if (swapped.size && ![...swapped.keys()].some(line => among(line, rules))) throw new Error('这一条后来删掉了，要它回来就撤回“删掉”那一条')
    const next = rules.filter(line => !among(line, added)).map(line => swapped.get(line) ?? line)
    for (const line of dropped.filter(line => !among(line, rules))) next.splice(from.indexOf(line), 0, line)
    untouched(JSON.stringify(next) === JSON.stringify(rules))
    const moved = [...without(plus, rules), ...dropped.filter(line => among(line, rules))]
    return { since: moved.length ? `${moved.map(line => `“${shown(line)}”`).join('、')}后来又改过` : '',
      run: () => saveOfficial([{ op: 'rules', doctype: RULES, name: RULES, modified, values: { rules: next }, before: { rules } }]) }
  } }
}

// 菜单单子里只存和出厂不一样的那几行，每次保存整份重写：删掉的几行就是改前，加上的几行就是改后。
const menuKey = (row: Row) => String(row.key || row.url)
const menuNames = new Map(FACTORY_MENU.rows.map(row => [row.key || row.url, row.label]))
const look = (row?: Row) => (row ? JSON.stringify([Number(row.hidden || 0), row.anchors || '[]']) : '')
const HOUSEKEEPING = ['name', 'idx', 'owner', 'creation', 'modified', 'modified_by', 'docstatus', 'doctype', 'parent', 'parentfield', 'parenttype', '__unsaved']
function menuChange(id: string, at: string, who: string, doc: Row, from: Row[], to: Row[]): Change | null {
  const [old, now] = [from, to].map(rows => new Map(rows.map(row => [menuKey(row), row]))) as [Map<string, Row>, Map<string, Row>]
  const touched = [...new Set([...now.keys(), ...old.keys()])].filter(key => look(old.get(key)) !== look(now.get(key)))
  if (!touched.length) return null
  const text = !to.length && from.length > 1 ? '整个菜单 恢复出厂' : touched.map((key) => {
    const [was, is] = [old.get(key), now.get(key)]
    const label = menuNames.get(key) || String((is || was)!.label || '一页')
    if ((is || was)!.added && !(is && was)) return `${is ? '加一页' : '拿掉'} ${label}`
    const hidden = [was, is].map(row => Boolean(Number(row?.hidden || 0)))
    return hidden[0] === hidden[1] ? `${label} 挪了位置` : `${label} ${hidden[1] ? '显示 → 藏起来' : '藏起来 → 显示'}`
  }).join('；')
  return { id, at, who, text: `左边菜单 · ${doc.user ? '只您自己' : '全公司'}：${text}`, back: async () => {
    const current = await readNow(MENU, doc.name) as Row
    const rows = current.sidebar_items as Row[]
    const lookNow = (key: string) => look(rows.find(row => menuKey(row) === key))
    untouched(touched.every(key => lookNow(key) === look(old.get(key))))
    const later = touched.filter(key => lookNow(key) !== look(now.get(key)))
    const next = [...rows.filter(row => !touched.includes(menuKey(row))), ...from.filter(row => touched.includes(menuKey(row)))]
      .map(row => Object.fromEntries(Object.entries(row).filter(([field]) => !HOUSEKEEPING.includes(field))))
    return { since: later.length ? '这几项后来又动过' : '', run: async () => {
      await saveOfficial([{ op: 'update', doctype: MENU, name: doc.name, modified: current.modified, values: { sidebar_items: next }, before: { sidebar_items: rows } }])
      await reloadMenu()
    } }
  } }
}

// 每种单先记还是先看，存在后台的一张笔记里（那一栏是编码过的）：官方记录留着改前改后两份，谁点的写在笔记里。
const SWITCH = 'agent_runtime/confirm_first:'
type Note = { overrides?: Record<string, unknown>; last_edits?: Record<string, { actor?: string }> }
const unpack = (value: unknown): Note => JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(String(value)), char => char.charCodeAt(0))))
function switchChange(row: Version, diff: Diff, types: string[]): Change | null {
  const found = diff.changed.find(([field]) => field === 'content')
  if (!found) return null
  const [from, to] = [unpack(found[1]), unpack(found[2])]
  const first = (note: Note, type: string) => Boolean(Number(note.overrides?.[SWITCH + type] || 0))
  const touched = types.filter(type => first(from, type) !== first(to, type))
  if (!touched.length) return null
  const words = (note: Note) => {
    const firsts = types.filter(type => first(note, type)).length
    return firsts === 0 ? '认得清的直接记，缺东西的停下来问' : firsts === types.length ? '每张都先给我看' : ''
  }
  const text = words(from) && words(to) && touched.length > 1 ? ` ${words(from)} → ${words(to)}`
    : ` ${touched.map(type => `${recordTypeName(type)} ${first(to, type) ? '直接记 → 先给我看' : '先给我看 → 直接记'}`).join('；')}`
  return { id: row.name, at: row.creation, who: to.last_edits?.[SWITCH + touched[0]]?.actor || row.owner, text: `规则：单子认出来以后${text}`, back: async () => {
    const { modes } = await getReaderWriteModes()
    const here = modes.filter(mode => touched.includes(mode.record_type))
    untouched(here.every(mode => mode.direct !== first(from, mode.record_type)))
    const later = here.filter(mode => mode.direct === first(to, mode.record_type))
    return { since: later.length ? `${later.map(mode => recordTypeName(mode.record_type)).join('、')}后来又改过` : '',
      run: () => setReaderWriteModes(Object.fromEntries(touched.map(type => [type, !first(from, type)]))) }
  } }
}

/** 新建不留改动记录，照单子自己的“谁、什么时候建的”念；撤回就是删掉。 */
function created(kind: RecordKind, name: string, owner: string, at: string, canDelete: boolean): Change {
  const id = `${kind.doctype}|${name}|${at}`
  const change = { id, at, who: owner, text: `${kind.label}：加一位 ${name}` }
  return !canDelete ? change : { ...change, back: async () => {
    const doc = await readNow(kind.doctype, name) as Row
    return { since: doc.modified !== at ? '加上以后又改过，撤回就是整个删掉' : '',
      run: () => saveOfficial([{ op: 'delete', doctype: kind.doctype, name, modified: doc.modified, values: {}, before: {} }]) }
  } }
}

/** 全公司那张和自己那张菜单单。全公司的官方不让列，能改的人按条件单取；没人调过就没有这张单。 */
async function readMenus(): Promise<Row[]> {
  const sidebar = FACTORY_MENU.name
  const [own, site] = await Promise.all([list<Row>(MENU, ['name', 'user', 'owner', 'creation'], { sidebar, user: currentUser() }), readMenuLayer(sidebar, 'site').catch(denied(null))])
  return [...own, ...(site?.modified ? [await call<Row>('frappe.client.get', { doctype: MENU, filters: { sidebar, user: ['is', 'not set'] } })] : [])]
}

// 账本不许这个账号读的当没有；连不上、出错照样报。
const denied = <T>(none: T) => (error: { status?: number; exc_type?: string; response?: { status?: number } }): T => {
  if ((error.status ?? error.response?.status) === 403 || error.exc_type === 'PermissionError') return none
  throw error
}
/** 最近的改动，新的在前；more 是更早的还有没有。 */
export async function readChanges(limit: number): Promise<{ changes: Change[]; more: boolean }> {
  const [catalog, { modes, note }] = await Promise.all([
    frappeRequest<Catalog>({ url: '/api/method/bizhub_erp.customize.catalog', method: 'GET', params: {} }), getReaderWriteModes().catch(denied({ modes: [], note: '' }))])
  const mine = async <T extends { doctype: string }>(rows: T[]) => { const ok = await Promise.all(rows.map(row => askMay(row.doctype))); return rows.filter((_, at) => ok[at]) }
  const [records, settings, rules] = await Promise.all([mine(catalog.records), mine(catalog.settings), mine([{ doctype: RULES }])])
  const kinds = new Map(records.map(kind => [kind.doctype, kind]))
  const menus = await readMenus()
  const FIELDS = ['name', 'ref_doctype', 'docname', 'owner', 'creation', 'data']
  const [versions, switches, gone, ...made] = await Promise.all([
    list<Version>('Version', FIELDS, { ref_doctype: ['in', [...new Set([...settings, ...rules].map(item => item.doctype)), MENU, ...kinds.keys()]] }, limit),
    note ? list<Version>('Version', FIELDS, { ref_doctype: 'Note', docname: note }, limit) : [],
    list<Row>('Deleted Document', ['name', 'deleted_doctype', 'deleted_name', 'owner', 'creation', 'restored', 'data'], { deleted_doctype: ['in', [...kinds.keys()]] }, limit).catch(denied([])),
    ...records.map(async kind => { const canDelete = await askMay(kind.doctype, 'delete'); return list<Row>(kind.doctype, ['name', 'owner', 'creation'], { owner: ['!=', 'Administrator'] })
      .then(rows => rows.map(row => created(kind, row.name, row.owner, row.creation, canDelete))) }),
  ])
  // 哪一种读满了，比它最早那条还早的就先不摆，免得中间缺一段。
  const full = ([versions, switches, gone] as Row[][]).filter(rows => rows.length >= limit)
  const floor = full.map(rows => String(rows[rows.length - 1]!.creation)).sort().reverse()[0] || ''

  const parse = (row: Version): Diff => ({ changed: [], added: [], removed: [], ...JSON.parse(row.data || '{}') })
  const changes: (Change | null)[] = made.flat()
  const firstRows = new Map<string, Row[]>()
  for (const row of versions) {
    const diff = parse(row)
    const kind = kinds.get(row.ref_doctype)
    const menu = menus.find(item => item.name === row.docname)
    if (row.ref_doctype === RULES) changes.push(rulesChange(row, diff, catalog.rules))
    else if (menu) {
      const [added, removed] = [diff.added, diff.removed].map(rows => rows.map(([, cell]) => cell)) as [Row[], Row[]]
      firstRows.set(menu.name, removed)
      changes.push(menuChange(row.name, row.creation, row.owner, menu, removed, added))
    } else if (kind) changes.push(fieldChange(row, diff, `${kind.label} · ${row.docname}`, kind.fields))
    else changes.push(fieldChange(row, diff, '规则 · 账本怎么管', Object.fromEntries(catalog.settings.filter(item => item.doctype === row.ref_doctype).map(item => [item.field, item]))))
  }
  for (const row of switches) changes.push(switchChange(row, parse(row), modes.map(mode => mode.record_type)))
  for (const menu of menus) {
    // 第一次调菜单是新建那张单，不留改动记录：后来头一次改之前的样子就是它。
    const rows = firstRows.get(menu.name) ?? (await readNow(MENU, menu.name) as Row).sidebar_items as Row[]
    changes.push(menuChange(`${MENU}|${menu.name}`, menu.creation, menu.owner, menu, [], rows))
  }
  for (const row of gone) {
    // 找回删掉的，账本官方只许系统管理员。
    const kind = kinds.get(row.deleted_doctype)!
    const doc = JSON.parse(row.data) as Row
    if (doc.owner !== 'Administrator') changes.push(created(kind, row.deleted_name, doc.owner, doc.creation, false))
    changes.push({ id: row.name, at: row.creation, who: row.owner, text: `${kind.label}：删掉 ${row.deleted_name}`,
      back: row.restored || deskRole.value !== 'System Manager' ? undefined : async () => {
        const there = async (doctype: string, name: string) => (await list(doctype, ['name'], { name }, 1)).length > 0
        if (await there(kind.doctype, row.deleted_name)) throw new Error(`现在已经有“${row.deleted_name}”了，不用撤回`)
        return { since: '', run: () => call('frappe.core.doctype.deleted_document.deleted_document.restore', { name: row.name, alert: false })
          .catch((error) => { throw saveError(error) }) }
      } })
  }
  const seen = new Set<string>()
  return {
    more: Boolean(floor),
    changes: changes.filter((change): change is Change => Boolean(change && change.at >= floor && !seen.has(change.id) && seen.add(change.id)))
      .sort((a, b) => b.at.localeCompare(a.at)),
  }
}
