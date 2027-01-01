// 规则页那条链的内容：助手正在用的说明原文（profile.prompts）拆成一条条规矩，账本的防线和开关按单据类型挂上来。
// 为什么从原文拆、不另写一份：12-06 那版地图的资料是手抄的，后来和真在用的对不上，12-12 才整页换掉。
import { RECORD_DOCUMENTS } from '@bizhub-desktop-profile/pageConfig'
import type { AgentProfile } from '@/api'
import { DOCUMENT_LABELS } from '@/erpnext/attention'
import { recordTypeName } from '../wechat-workbench/workbenchUtils'
import type { RuleItem } from './ruleMapTypes'

/** 您能改的 / 必知自带的 / 账本自带的。 */
export type RuleKind = 'yours' | 'ours' | 'official'
export interface ChainRule {
  id: string; kind: RuleKind; title: string; text: string
  /** 谁哪天定的、当时怎么说的、为什么；原文没写就空 */
  from?: string; day?: string
  /** 只管这几种单；空的是每张单都照 */
  types?: string[]
  state?: string
  setting?: RuleItem
}
export interface RuleGroup { title: string; rules: ChainRule[]; fold?: boolean; shared?: boolean }

// 每种单写成哪张单据。读口里没有这一项（只在写账代码里），按正式站真单的来源核过；企业自己的种类登记在企业页面配置里。
const DOCUMENTS: Record<string, string[]> = {
  sales_order: ['Sales Order'], purchase_order: ['Purchase Order'], delivery: ['Delivery Note', 'Sales Invoice'],
  purchase_receipt: ['Purchase Receipt', 'Purchase Invoice'], sales_return: ['Delivery Note', 'Sales Invoice'], allowance: ['Sales Invoice'],
  waybill: ['Delivery Note'], sales_payment: ['Payment Entry'], procurement_payment_evidence: ['Payment Entry'],
  issued_invoice: ['VAT Invoice'], received_invoice: ['VAT Invoice'], ...RECORD_DOCUMENTS,
}
export const documentsOf = (types: string[]) => [...new Set(types.flatMap(type => DOCUMENTS[type] || []))]
export const documentName = (doctype: string) => WORDS[doctype] || doctype

// ERPNext 自带开关各管哪几张单（官方设置本身的含义）；没列的开关不进链条，在页底“其余的数”里。
const SETTING_DOCUMENTS: Record<string, string[]> = {
  allow_negative_stock: ['Delivery Note', 'Stock Entry'], allow_negative_stock_for_batch: ['Delivery Note', 'Stock Entry'],
  stock_frozen_upto: ['Delivery Note', 'Purchase Receipt', 'Stock Entry', 'Subcontracting Receipt'],
  action_if_quality_inspection_is_rejected: ['Delivery Note', 'Purchase Receipt', 'Stock Entry'],
  over_delivery_receipt_allowance: ['Delivery Note', 'Purchase Receipt'],
  so_required: ['Delivery Note', 'Sales Invoice'], dn_required: ['Sales Invoice'],
  validate_selling_price: ['Sales Order', 'Delivery Note', 'Sales Invoice'], maintain_same_sales_rate: ['Delivery Note', 'Sales Invoice'],
  po_required: ['Purchase Receipt', 'Purchase Invoice'], pr_required: ['Purchase Invoice'], maintain_same_rate: ['Purchase Receipt', 'Purchase Invoice'],
  over_billing_allowance: ['Sales Invoice', 'Purchase Invoice'], check_supplier_invoice_uniqueness: ['Purchase Invoice'],
}

// 原文是写给模型的，夹着栏名和程序词：认得的换成中文，认不得的栏名说成“对应的栏”，不把英文摆给老板看。
const WORDS: Record<string, string> = {
  ...DOCUMENT_LABELS, Customer: '客户档案', Supplier: '供应商档案', Item: '货品档案', Batch: '批次', Note: '笔记', Contact: '联系人', Communication: '来往消息', File: '附件', 'payment_method': '付款方式',
  item_code: '货品编码', customer_code: '客户编号', supplier_code: '供应商编号', formal_refs: '关联的单', reason_zh: '理由', notes: '备注',
  write: '照记', context: '只作参考', ignore: '不用记', review: '停下来问', null: '空着', unknown: '不确定', action: '处理办法', record_type: '单子种类', like: '模糊', ask: '先',
}
const BLANK = '对应的栏'
const CODE = /`[^`]*`|\{[^{}]*\}|\b_?[A-Za-z]+(?:_[A-Za-z]+)+(?:\[\d+\])?(?:\.\w+)*(?:\s*=\s*\w+)?|\b[a-z]{4,}\b(?:\[\d+\])?(?:\s*=\s*['"]\w+['"])?/g
type Names = Record<string, string>
const word = (text: string) => `(?<![\\w.])${text}(?!\\w)`
export function plain(text: string, names: Names = {}) {
  let said = text.replace(/^[A-Za-z]+：/, '').replace(/\*\*/g, '').replace(/[，、]?\s*#\d{3,}/g, '').replace(/（同上）/g, '')
  // 单子和单据的程序名前面多半已经写了中文（“客户订单 customer_order”“采购（procurement_batch）”），那种直接去掉；没写的才换成中文。
  for (const [code, name] of Object.entries({ ...names, ...WORDS })) {
    const spoken = code in names || /^[A-Z]/.test(code) ? `|(?<=[一-龥/])(?<![记成交写填为是到条查在按从用把]) ${word(code)}` : ''
    said = said.replace(new RegExp(`（${code}）${spoken}`, 'g'), '').replace(new RegExp(word(code), 'g'), name)
  }
  return said.replace(/`([^`A-Za-z]*)`/g, '$1').replace(CODE, BLANK).replace(/（[^（）]*对应的栏[^（）]*）/g, '').replace(/(?:对应的栏[和、/ ]*){2,}|对应的栏 ?栏/g, BLANK).replace(/(?:填进|填到|填|写进|写) ?对应的栏(?: (?=[一-龥]))?/g, '记下来').replace(/记下来(?=[一-龥])/g, '记下').replace(/对应的栏的/g, '').replace(/(?<=[一-龥]) +(?=[一-龥])/g, '').replace(/的对应的栏(?=里分)/g, '').replace(/的对应的栏/g, '的那一栏')
    .replace(/(?:交|记|写)(?=不用记|照记|只作参考|停下来问)/g, '').replace(/([^\s，、]{2,6})填进\1/g, '$1填好')
    .replace(/所有者/g, '老板').replace(/负责方/g, '账本').replace(/你/g, '它').trim()
}

/** 从规矩里摘出“（所有者 12-07 定。为什么：…）”这一段；括号可以套括号。 */
function takeFrom(line: string): [text: string, from: string] {
  const at = line.search(/（(?:所有者|\d{1,2}-\d{1,2} 所有者)/)
  if (at < 0) return [line, '']
  let depth = 0, end = at
  do depth += line[end] === '（' ? 1 : line[end] === '）' ? -1 : 0
  while (++end < line.length && depth)
  const [rest, more] = takeFrom(line.slice(end))
  return [line.slice(0, at) + rest, [line.slice(at + 1, end - 1), more].filter(Boolean).join('。')]
}
// 链上摆完整的头一句，点开才是全文（12-26 前切在头一个逗号、后面加省略号，老板看不出说的是什么）。
const headline = (text: string) => text.replace(/（[^（）]*）/g, '').split(/[。；]/)[0]!.replace(/：$/, '')

function ruleOf(line: string, id: string, kind: RuleKind, names: Names): ChainRule {
  const [body, from] = takeFrom(line)
  const text = plain(body, names)
  return { id, kind, title: headline(text), text, from: plain(from, names), day: /\d{1,2}-\d{1,2}/.exec(from)?.[0],
    // 通用版的规矩不写程序名，只在头一句说“客户退货：”“……是销售发货”，照中文名认。
    types: Object.keys(names).filter(type => new RegExp(word(type)).test(line) || line.split('。')[0]!.includes(names[type]!)) }
}

const ITEM = /^(?:- |\d+\. )/
/** 说明原文按“## 小标题”和行首的“- ”“1. ”拆开；栏位清单、数据地图是给程序看的，不列。 */
export function promptRules(profile: Pick<AgentProfile, 'prompts' | 'records'>): RuleGroup[] {
  const names = Object.fromEntries(profile.records.map(row => [row.record_type, recordTypeName(row.record_type, row.label.split('，')[0])]))
  const reader = profile.records.length > 0
  const groups = profile.prompts.flatMap((prompt, part) => {
    const [head = '', ...sections] = prompt.text.split(/^#{1,2} /m)
    // 通用版读单员的规矩直接写在开头，一行一条；企业版开头只有一句“你是谁”；复核、档案整份就是一段话，一句算一条。
    const opening = head.trim().split('\n').filter(Boolean)
    const items = opening.filter(line => ITEM.test(line)).map(line => line.replace(ITEM, ''))
    return [{ title: '', lines: reader && opening.length > 1 ? opening : items.length || sections.length ? items : opening.flatMap(line => line.split(/(?<=。)/)).filter(line => !/^你是/.test(line)) }, ...sections.map((section) => {
      const [title = '', ...rest] = section.split('\n')
      // 缩进的小条单独算一条，缩进的其余行是上一条没写完的，接回去。
      const lines = rest.reduce<string[]>((done, line) => {
        if (ITEM.test(line.trim())) done.push(line.trim().replace(ITEM, ''))
        else if (/^\s+\S/.test(line) && done.length) done.push(done.pop() + line.trim())
        return done
      }, []).filter(line => !/^.{0,12}：$/.test(line))
      return { title: title.replace(/（.*/, '').trim(), lines }
    })].filter(({ title, lines }) => lines.length && !/字段|数据地图/.test(title)).flatMap(({ title, lines }, index): RuleGroup[] => {
      const steps = title === '怎么做', shared = /所有者/.test(title), company = /企业/.test(title + prompt.title)
      // “怎么做”是我们写的读单步骤，别的岗位说明也是我们写的；其余是公司自己的规矩，跟总管说一句就能改。
      const kind: RuleKind = company || (reader && title && !steps) ? 'yours' : 'ours'
      // 步骤里“用哪个工具”那半句去掉，只留做什么。
      const rules = lines.map((line, row) => ruleOf(steps ? line.replace(/[用在] [a-z_]+(?:、[a-z_]+)*(?:（[^（）]*）)?(?: 的 [a-z_]+ 里| )?/g, '') : line, `${part}.${index}.${row}`, kind, names))
      const named = { title: steps ? '读单的步骤' : shared ? '老板定过的' : company ? '公司的说法和口径' : !reader ? '岗位规矩' : title ? '这位助手自己的' : '读单的规矩', fold: steps, shared }
      if (reader || company) return [{ ...named, rules }]
      // 不读单的几位，说明里有几条是教程序用哪个查账工具的，单独收起来。
      const tools = (rule: ChainRule) => rule.text.includes(BLANK)
      const said = (text: string) => text.replace(new RegExp(`${BLANK} ?工具|(?<=[调用]) ?${BLANK}`, 'g'), '查账工具')
      return [{ ...named, rules: rules.filter(rule => !tools(rule)) },
        { title: '写给程序的做法', fold: true, rules: rules.filter(tools).map(rule => ({ ...rule, title: said(rule.title), text: said(rule.text) })) }]
    })
  })
  // 手册分好多节的，同一组的并在一起；收着的排最后。
  const joined = [...new Set(groups.map(group => group.title))].map(title => groups.filter(group => group.title === title))
    .map(same => ({ ...same[0]!, rules: same.flatMap(group => group.rules) })).filter(group => group.rules.length)
  return reader ? joined : joined.sort((a, b) => Number(Boolean(a.fold)) - Number(Boolean(b.fold)) || Number(b.rules[0]!.kind === 'yours') - Number(a.rules[0]!.kind === 'yours'))
}

const ON_OFF: Record<string, string> = { 开: '开着', 关: '关着' }
/** 账本把哪几道关：我们写的防线，和 ERPNext 自带、各家会调的那几个开关。 */
export function ledgerRules(rules: RuleItem[], doctypes: string[]): ChainRule[] {
  // 同一道关挂在两种单上（作废销售单、作废应付单）只列一次。
  const guards = rules.filter((rule, at) => rule.source === 'guard' && doctypes.includes(rule.id.split(':')[1]!)
    && !rules.slice(0, at).some(other => other.say === rule.say && doctypes.includes(other.id.split(':')[1]!))).map((rule): ChainRule => {
    return { id: rule.id, kind: 'ours', title: headline(rule.say.replace(/(?:提交|保存|之)?[前时]核对：/, '：')), text: rule.say, state: /未启用/.test(rule.value) ? '现在没开' : '' }
  })
  const settings = rules.filter(rule => rule.edit && SETTING_DOCUMENTS[rule.edit.field]?.some(doctype => doctypes.includes(doctype)))
    .map((rule): ChainRule => ({ id: rule.id, kind: 'official', title: rule.title, text: rule.edit!.note, state: ON_OFF[rule.value] || rule.value, setting: rule }))
  const billed: ChainRule[] = doctypes.includes('Subcontracting Receipt') ? [{ id: 'auto:subcontract-bill', kind: 'ours', title: '外协货一收回来，就记应付', text: '按采购单上的单价，只算这一趟做好的片，不等对方的对账单。没有单价的先不记，提醒补单价。' }] : []
  return [...guards, ...billed, ...settings]
}
