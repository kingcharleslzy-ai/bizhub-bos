import { NATIVE_DOC_FIELDS, NATIVE_DOC_RULES, PROCUREMENT_CATEGORY_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { call, frappeRequest, useDoc, useList, type UseListResponse } from 'frappe-ui'
import { computed, reactive, ref, shallowRef, watch } from 'vue'
import { vatNumber } from '@bizhub-shared/presentationText'
import type { TagMeaning } from '@/components/ui/tagMeaning'
import { DOCUMENT_DETAIL_FIELDS, DOCUMENT_FIELDS } from '../attention'
import { processingStages } from '../processingQueue'
import { batchLabel } from '../inventory'
import { sayDuty } from '@/utils/businessText'
import { displayLedgerName, fmtNumber, formatDecimalMoney, sayUom } from '@/utils/salesDisplay'
import { erpnextBoot } from '../session'
import { humanRemarks, yearRange, periodRows, sayStatus, useScopedRead, useViewList } from '../documents'
import { amountOnly, expectsReceipt, openingDebt, sayRejected } from '../sayings'
import { readCurrentRoles } from '../accounts'
import { linkTargets, type LinkTarget } from '../entry'
import { dependsOn } from './dependsOn'
import { newConfirmKey, pageConfirmation, pageWrite, writeReady, type PageRequest } from './gate'

type Row = Record<string, unknown>
export interface NativeDoc extends Row { doctype: string; name: string; docstatus: number; modified: string; items?: Row[] }
export type Mode = 'edit' | 'cancel' | 'close' | 'reopen' | 'note' | 'duty'
export interface Field {
  key: string; label: string
  type?: 'text' | 'textarea' | 'integer' | 'number' | 'date' | 'checkbox' | 'datetime-local'
  row?: number; min?: number; step?: string; placeholder?: string
  options?: Record<string, { label: string }>
  emptyLabel?: string; remarks?: boolean
  link?: LinkTarget; readonly?: boolean; direct?: boolean; required?: boolean; extra?: boolean; hint?: string
}
export interface Change extends Field { before: string; after: string }
export type VatCanonicalClassification = '' | 'ordinary' | 'expense' | 'platinum' | 'processing' | 'internal' | 'pre_cutover' | 'totals_reconciled'

const VAT_CLASSIFICATION_LABELS: Record<Exclude<VatCanonicalClassification, ''>, string> = {
  ordinary: '普通货款',
  expense: '日常费用',
  platinum: PROCUREMENT_CATEGORY_LABELS.platinum,
  processing: '外协加工',
  internal: '内部往来',
  pre_cutover: '起算前老票',
  // 早先只按往来总额核对时留在票上的标签；现在哪家客户都逐张挂，挂没挂完照实算（所有者 12-28）。
  totals_reconciled: '按总额核对',
}

export function normalizeVatClassification(raw?: string | null): VatCanonicalClassification | 'custom' {
  const text = String(raw || '').trim()
  if (!text) return ''
  if (Object.prototype.hasOwnProperty.call(VAT_CLASSIFICATION_LABELS, text)) {
    return text as Exclude<VatCanonicalClassification, ''>
  }
  return 'custom'
}

export function sayVatBusinessClassification(raw?: string | null): string {
  const text = String(raw || '').trim()
  if (!text) return ''
  const normalized = normalizeVatClassification(text)
  if (normalized === '') return ''
  if (normalized === 'custom') return safeText(text)
  return VAT_CLASSIFICATION_LABELS[normalized]
}

// 只登记办理范围。类型、只读、权限和提交后可改以本站定义为准，金额更正仍由专用表单办理。
const editableKeys: Record<string, string> = {
  Customer: 'customer_name tax_id disabled customer_details', Supplier: 'supplier_name tax_id disabled supplier_details',
  Item: 'item_name item_group stock_uom disabled description', Warehouse: 'warehouse_name',
  Employee: 'first_name date_of_joining', Bank: 'bank_name', Account: 'account_name', 'Bank Account': 'account_name bank account bank_account_no',
  Batch: 'manufacturing_date description', 'Processing Task': 'business_date operation spec target_thickness_mm operator remarks',
  'Production Run': 'remarks', 'Subcontracting Order': 'title', Shipment: 'awb_number',
  'Stock Entry': 'posting_date supplier remarks', 'Stock Reconciliation': 'posting_date',
  'Delivery Note': 'posting_date lr_no lr_date transporter_name po_no remarks',
  'Purchase Receipt': 'posting_date remarks', 'Payment Entry': 'posting_date reference_no user_remark remarks',
  'VAT Invoice': 'posting_date invoice_no', 'Sales Order': '', 'Sales Invoice': 'remarks', 'Purchase Order': '', 'Purchase Invoice': '', 'Journal Entry': '',
}
const labels: Record<string, string> = {
  customer_name: '客户名称', supplier_name: '供应商名称', item_name: '货品名称', warehouse_name: '仓库名称', item_group: '货品分组', stock_uom: '库存单位',
  first_name: '姓名', date_of_joining: '入职日期', bank_name: '开户行名称', account_name: '账户名称', bank: '开户行', account: '记到哪个科目', bank_account_no: '银行账号',
  disabled: '启停状态', tax_id: '税号', customer_details: '客户备注', supplier_details: '供应商备注',
  manufacturing_date: '生产/入库日期', description: '批次备注说明', title: '订单标题', awb_number: '快递单号', posting_date: '过账日期',
  lr_no: '快递运单号', lr_date: '寄件日', transporter_name: '承运方', supplier: '供应商', invoice_no: '税票号',
  reference_no: '对方流水/参考号', user_remark: '办理备注', remarks: '备注', po_no: '客户订单号',
  warehouse: '退回仓库', qty: '数量', rate: '单价', basic_rate: '基本单价', valuation_rate: '估价', delivery_date: '交期',
  expected_delivery_date: '预计交付日',
}
const PROTECTED_COST_FIELDS: Record<string, ReadonlySet<string>> = {
  Item: new Set(['valuation_rate', 'last_purchase_rate', 'standard_rate']),
  'Sales Order Item': new Set(['valuation_rate', 'gross_profit']),
  'Delivery Note Item': new Set(['incoming_rate']),
}
function profileCustomFields(doctype: string): string[] {
  const pack = erpnextBoot.value?.bizhub_profile_pack as { customFormFields?: Record<string, unknown> } | undefined
  const list = pack?.customFormFields?.[doctype]
  if (!Array.isArray(list)) return []
  const blocked = PROTECTED_COST_FIELDS[doctype]
  return list.map(item => String(item || '').trim()).filter(key => Boolean(key) && !blocked?.has(key))
}
const countUnits = new Set(['片', '条', '块', '件', '个', '支', '套', '台', 'Nos'])
export const clearableNumber = (f: Field) => ['target_thickness_mm', 'crystal_weight_g'].includes(f.key)
export const numeric = (f: Field) => f.type === 'number' || f.type === 'integer'
export const editableStatus = (doc: NativeDoc) => doc.docstatus !== 2 && (doc.doctype !== 'Production Run' || doc.docstatus === 0)
  && (doc.doctype !== 'Journal Entry' || String(doc.bizhub_source_key || '').includes(':expense:'))  // 工资、税、结转这些凭证只看，付款补记的上年欠款才能在这里作废（#5342）
export const canEditType = (dt: string) => Object.prototype.hasOwnProperty.call(editableKeys, dt)
export const moneyForm = (dt: string) => ['Sales Invoice', 'Purchase Invoice', 'Purchase Order'].includes(dt)
export const safeText = (value: unknown) => String(value ?? '').replace(/<[^>]*>/g, '')
  .replace(/\b(?:MAT|ACC|SAL|SINV|PUR|STO|BOS|VAT|PROC|LOG|PAY|SHIP)-[\w:@.-]+/gi, '单据').trim()
export function errorText(error: unknown, amendment = false) {
  const e = error as { messages?: string[]; message?: string; exc_type?: string; status?: number; response?: Response }
  const status = e?.status ?? e?.response?.status
  const validation = e?.exc_type === 'ValidationError' || status === 417 || status === 422
  const denied = e?.exc_type === 'PermissionError' || status === 403
  if (e?.exc_type !== 'NegativeStockError' && !validation && !denied &&
      ((status ?? 0) >= 500 || (status == null && e?.exc_type))) {
    return '服务器处理单据时出错，请重新打开单据确认状态。'
  }
  const text = sayDuty(safeText(e?.messages?.join('；') || e?.message || error))
  const shortage = text.match(/([\d.]+)\s+units\s+of\s+.+?\s+needed\s+in\s+(?:Warehouse\s+)?(.+?)\s+on\s+(\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}:\d{2})/i)
  if (shortage) {
    const [, qty, warehouse, time] = shortage
    return `库存不足：仓库「${warehouse}」在 ${time} 至少还需要 ${qty} 单位（已被后续单据领用或发出），本次未改动原单。`
  }
  if (/NegativeStockError|insufficient stock|has negative stock/i.test(`${e?.exc_type || ''} ${text}`)) {
    return '库存不足，请核对仓库余量和后续出库单据，本次未改动原单。'
  }
  if (/[\u3400-\u9fff]/.test(text) && !/[A-Za-z]{3,}(?:\s+[A-Za-z]{2,}){2,}/.test(text)) return text
  if (denied) return '当前账号没有办理这项操作的权限。'
  return amendment && validation
    ? '修订未通过单据校验，原单未改动。请核对修改内容和单据状态。'
    : '操作未确认，请重读单据核对状态、权限和关联单据。'
}
export const readDoc = (doctype: string, name: string) => call<NativeDoc>('frappe.client.get', { doctype, name })
// 从这张单往后已经入账的单（开好的应收应付、退货）。清单用账本自带的；收付款不在里面，作废后自动退成预收预付。
export async function followingDocs({ doctype, name }: NativeDoc): Promise<NativeDoc[]> {
  const { docs } = await call<{ docs: { doctype: string; name: string }[] }>('frappe.desk.form.linked_with.get_submitted_linked_docs', { doctype, name })
  return Promise.all(docs.map(row => readDoc(row.doctype, row.name)))
}
// 收货、发货、退货由系统连应收应付一次记成的，几张的来源键沿用账本的 _PAIR_KEY 和 CARD_PAIR。
// 付款也认：没发票的费用付款时一起记了费用，单独作废付款，费用还在。为什么要一起认：单独作废应收，货不回库存。改数量时账本自己会带着应收应付一起改（ledger_apply 的 bills_to_redo）。
// 发货单、退货单和退货红字不看键（期初带进来的没有），都问账本和哪几张是一起的。
export const bookedAsPair = (doc: object | null | undefined) => /^(?:bos:(?:fulfillment|inventory:move)|ai_dialog_agent:erpnext_document:pair):/.test(String((doc as Row | null)?.bizhub_source_key || ''))
  || (doc as Row | null)?.doctype === 'Delivery Note' || (doc as Row | null)?.doctype === 'Sales Invoice' && !!Number((doc as Row).is_return)
export const bookedTogether = async (doc: NativeDoc): Promise<NativeDoc[]> => bookedAsPair(doc) || doc.doctype === 'Payment Entry' ? Promise.all(
  (await call<{ doctype: string; name: string }[]>('bizhub_erp.ledger_apply.booked_with', { doctype: doc.doctype, name: doc.name })).map(row => readDoc(row.doctype, row.name))) : []
export const blockedByFollowing = (error: unknown) => {
  const e = error as { messages?: string[]; message?: string; exc_type?: string }
  return e?.exc_type === 'LinkExistsError' || /has already been submitted/.test([...(e?.messages || []), e?.message].join())
}
// 能从页面新建的档案：照账本各自“设置”里的默认值起一份（分组、单位、地区）。设置没定就空着，ERPNext 允许空的照空，要填的由人选。
const DRAFTS: Record<string, [settings: string, defaults: string[], blank: Row]> = {
  Customer: ['Selling Settings', ['customer_group', 'territory'], { customer_type: 'Company', customer_name: '', tax_id: '', customer_details: '', disabled: 0 }],
  Supplier: ['Buying Settings', ['supplier_group'], { supplier_type: 'Company', supplier_name: '', tax_id: '', supplier_details: '', disabled: 0 }],
  Item: ['Stock Settings', ['item_group', 'stock_uom'], { item_name: '', description: '', disabled: 0 }],
  Warehouse: ['', [], { warehouse_name: '' }],
  Employee: ['', [], { first_name: '', date_of_joining: '', status: 'Active' }],
  Bank: ['', [], { bank_name: '' }],
  // 只用来给银行账户开科目：挂在账本自带的银行科目那一组下面。
  Account: ['', [], { account_name: '', account_type: 'Bank', is_group: 0 }],
  'Bank Account': ['', [], { account_name: '', bank: '', account: '', bank_account_no: '', is_company_account: 1 }],
}
export const canCreate = (dt: string) => Object.prototype.hasOwnProperty.call(DRAFTS, dt)
export async function newDraft(doctype: string): Promise<NativeDoc> {
  const [settings, defaults, blank] = DRAFTS[doctype]!
  const set = settings ? await call<Record<string, string> | null>('frappe.client.get_value', { doctype: settings, fieldname: defaults }).catch(() => null) : null
  const company = erpnextBoot.value?.default_company
  const group = doctype === 'Account' ? (await call<{ name: string } | null>('frappe.client.get_value', { doctype, fieldname: 'name',
    filters: { company, account_type: 'Bank', is_group: 1, disabled: 0, root_type: 'Asset' } }))?.name : undefined
  if (doctype === 'Account' && !group) throw Error('科目表里没有银行科目那一组，请管理员先在科目表里加上。')
  return { doctype, name: '', modified: '', docstatus: 0, ...blank, ...(group && { parent_account: group }), ...Object.fromEntries(defaults.filter(key => set?.[key]).map(key => [key, set![key]])),
    ...(['Warehouse', 'Employee', 'Account', 'Bank Account'].includes(doctype) && { company }) }
}

const inputTypes: Record<string, Field['type']> = { Data: 'text', Date: 'date', Datetime: 'datetime-local', Int: 'integer',
  Currency: 'number', Percent: 'number', Float: 'number', Check: 'checkbox', Select: 'text', Link: 'text' }
export function fields(doc: NativeDoc, bundle: Layout[], values: Record<string, string>) {
  const result: Field[] = []
  let problem = ''
  const head = bundle.find(m => m.name === doc.doctype)!
  const keys = editableKeys[doc.doctype]!.split(' ').filter(Boolean)
  const customKeys = new Set(profileCustomFields(doc.doctype))
  const profile = NATIVE_DOC_FIELDS[doc.doctype] || []
  const current = { ...doc }
  for (const m of head.fields) {
    const v = values['doc:' + m.fieldname]
    if (v != null && v !== String(doc[m.fieldname] ?? '')) current[m.fieldname] = numericTypes.has(m.fieldtype) || m.fieldtype === 'Check' ? Number(v) : v
  }
  function add(meta: DocField, f: Field, row: Row = current) {
    const visible = !meta.depends_on || dependsOn(meta.depends_on, row, current)
    if (visible === undefined && meta.reqd) problem = '单据含复杂条件必填项，请交管理员核对。'
    if (!visible || !NATIVE_DOC_RULES.showField(doc, f)) return
    const mandatory = meta.mandatory_depends_on && dependsOn(meta.mandatory_depends_on, row, current)
    f.required = !!(meta.reqd || mandatory || ['customer_name', 'supplier_name', 'item_name'].includes(f.key))
    if (mandatory === undefined && meta.mandatory_depends_on) f.hint = '必填条件请在预览时核对。'
    f.readonly = !!meta.read_only || (!!meta.read_only_depends_on && dependsOn(meta.read_only_depends_on, row, current) !== false)
    f.direct = !!meta.allow_on_submit && f.row == null && f.key !== 'batch_no'
    if (doc.docstatus === 1 && (moneyForm(doc.doctype) || doc.doctype === 'Sales Order') && f.row == null && !f.direct) f.readonly = true
    result.push(f)
  }
  for (const meta of head.fields) {
    const key = meta.fieldname, configured = profile.find(f => f.key === key)
    const inCustomPack = customKeys.has(key) && Number(meta.permlevel || 0) === 0
    const extra = !configured && !keys.includes(key) && !inCustomPack
    if (extra && !(meta.is_custom_field && meta.reqd && !meta.default)) continue
    const type = textTypes.has(meta.fieldtype) ? 'textarea' : inputTypes[meta.fieldtype]
    const link = meta.fieldtype === 'Link' ? linkTargets.find(dt => dt === meta.options) : undefined
    if (!type || (meta.fieldtype === 'Link' && !link && !inCustomPack)) {
      if (extra && !doc[key]) problem = '单据含暂不支持的必填栏，请交管理员核对。'
      continue
    }
    const baseLabel = doc.doctype === 'Item' && key === 'description' ? '规格说明' : doc.doctype === 'Account' && key === 'account_name' ? '科目名称（如：建行一般户）' : labels[key]
    const f: Field = { key, label: baseLabel || meta.label || key, type, extra, link,
      remarks: ['customer_details','supplier_details','remarks','user_remark'].includes(key), ...configured }
    if (key === 'target_thickness_mm') Object.assign(f, { min: 0, step: '0.01' })
    let options = meta.fieldtype === 'Select' ? meta.options?.split('\n').filter(Boolean) : undefined
    if (doc.doctype === 'Processing Task' && key === 'operation') {
      const pack = erpnextBoot.value?.bizhub_profile_pack as { production?: { processing?: { stages?: string[] } } } | undefined
      options = pack?.production?.processing?.stages || processingStages()
      f.emptyLabel = '请选择'
    }
    if (options?.length && !f.options) f.options = Object.fromEntries(options.map(label => [label, { label }]))
    add(meta, f)
  }
  const itemTable = head.fields.find(f => f.fieldname === 'items')
  const items = bundle.find(m => m.name === itemTable?.options)
  if (!items || moneyForm(doc.doctype) || (itemTable?.depends_on && !dependsOn(itemTable.depends_on, current))) return { result, problem }
  const tableLocked = itemTable?.read_only || (itemTable?.read_only_depends_on && dependsOn(itemTable.read_only_depends_on, current) !== false)
  const childCustomKeys = profileCustomFields(items.name)
  for (const [i, row] of (doc.items || []).entries()) {
    const visible = (key: string) => items.fields.some(f => f.fieldname === key && (!f.depends_on || dependsOn(f.depends_on, row, current))) && row[key]
    const columns = doc.doctype === 'Subcontracting Order' ? ['expected_delivery_date'] : doc.doctype === 'Sales Order' ? ['delivery_date', 'qty', 'rate'] :
      ['qty', doc.doctype === 'Stock Entry' ? 'basic_rate' : doc.doctype === 'Stock Reconciliation' ? 'valuation_rate' : 'rate', ...(doc.doctype === 'Delivery Note' && Number(doc.is_return) ? ['warehouse'] : [])]
    const item = safeText(visible('item_name') || visible('item_code') || '')
    for (const key of columns.filter(key => key in row)) {
      const slice = doc.doctype === 'Stock Entry' && NATIVE_DOC_RULES.sliceLabel(doc, item)
      if (key === 'basic_rate' && (slice || doc.purpose === 'Repack' || !(Number(row.basic_rate) > 0 || row.t_warehouse))) continue
      const unit = safeText(sayUom(String(visible('uom') || visible('stock_uom') || '')))
      const qty = key === 'qty'
      const label = qty && slice && row.t_warehouse ? slice
        : `第 ${i + 1} 行 ${item} · ${labels[key]}${qty && unit ? `（${unit}）` : ''}`
      const returns = qty && Number(doc.is_return) === 1 && ['Delivery Note', 'Purchase Receipt'].includes(doc.doctype)
      const meta = items.fields.find(m => m.fieldname === key)
      if (meta) add(tableLocked ? { ...meta, read_only: 1 } : meta, { key, row: i, label, link: key === 'warehouse' ? 'Warehouse' : undefined, type: key === 'warehouse' ? 'text' : key.endsWith('_date') ? 'date' : qty && countUnits.has(String(row.uom || row.stock_uom)) ? 'integer' : 'number',
        min: returns ? undefined : 0, step: key === 'valuation_rate' ? '0.01' : undefined }, row)
    }
    for (const key of childCustomKeys) {
      if (columns.includes(key)) continue
      const meta = items.fields.find(m => m.fieldname === key && Number(m.permlevel || 0) === 0)
      if (!meta) continue
      const type = textTypes.has(meta.fieldtype) ? 'textarea' : inputTypes[meta.fieldtype]
      if (!type) continue
      const link = meta.fieldtype === 'Link' ? linkTargets.find(dt => dt === meta.options) : undefined
      const options = meta.fieldtype === 'Select' ? meta.options?.split('\n').filter(Boolean) : undefined
      const locked = tableLocked || (doc.docstatus === 1 && doc.doctype === 'Sales Order' && !meta.allow_on_submit)
      add(locked ? { ...meta, read_only: 1 } : meta, {
        key,
        row: i,
        label: `第 ${i + 1} 行 ${item} · ${labels[key] || meta.label || key}`,
        type,
        link,
        ...(options?.length ? { options: Object.fromEntries(options.map(opt => [opt, { label: opt }])) } : {}),
      }, row)
    }
  }
  return { result, problem }
}
export const fieldId = (f: Field) => `${f.row ?? 'doc'}:${f.key}`
export function valueOf(doc: NativeDoc, f: Field) {
  const row = f.row == null ? doc : doc.items?.[f.row]
  const value = row?.[f.key]
  if (f.type === 'checkbox') return Number(value) ? '1' : '0'
  if (f.type === 'datetime-local') return String(value || '').replace(' ', 'T').slice(0, 19).replace(/^(.*T\d{2}:\d{2}):00$/, '$1')
  if (f.remarks) return humanRemarks(String(value ?? ''))
  return String(value ?? '')
}
function applyChanges(doc: NativeDoc, changes: Change[]) {
  for (const f of changes) {
    const row = f.row == null ? doc : doc.items![f.row]!
    if (f.key === 'basic_rate') row.set_basic_rate_manually = 1
    if (f.key === 'posting_date' && 'set_posting_time' in doc) doc.set_posting_time = 1
    row[f.key] = numeric(f) ? (f.after === '' ? null : Number(f.after)) : f.type === 'checkbox' ? Number(f.after)
      : f.type === 'datetime-local' ? f.after.replace('T', ' ') : f.after
  }
}
function cleanRow(row: Row): Row {
  const result: Row = {}
  for (const [key, value] of Object.entries(row)) {
    if (key.startsWith('_') || ['name','docstatus','creation','modified','modified_by','owner','workflow_state',
      'parent','parenttype','parentfield','amended_from','bizhub_source_key'].includes(key)) continue
    result[key] = Array.isArray(value) ? value.map(child => child && typeof child === 'object' ? cleanRow(child) : child) : value
  }
  return result
}
export interface Progress { written?: string; commented?: boolean; request?: PageRequest; revision?: boolean }
export async function previewSubmitted(original: NativeDoc, mode: Mode, changes: Change[], reason: string, together: NativeDoc[]): Promise<Progress> {
  if (original.docstatus !== 1 || mode === 'note' || mode === 'duty') return {}
  const proposed: NativeDoc = JSON.parse(JSON.stringify(original))
  applyChanges(proposed, changes)
  const fields: Row = {}, rows: Record<string, Row> = {}
  for (const { row, key } of changes) {
    if (row == null) fields[key] = proposed[key]
    else {
      const item = proposed.items![row]!
      const id = String(item.name)
      const line = rows[id] ??= { row: id }
      line[key] = item[key]
    }
  }
  if (mode === 'edit' && original.doctype === 'Sales Order' && Object.keys(fields).length && Object.keys(rows).length)
    throw Error('请将订单表头和明细分开办理。')
  const patch = mode === 'edit' ? { fields, rows: Object.values(rows) } : { status: mode === 'close' ? 'Closed' : 'Open' }
  const versions = Object.fromEntries([original, ...together].map(row => [row.doctype + ':' + row.name, row.modified]))
  const request = { key: newConfirmKey(), reason, actions: [{ op: 'change', row_key: original.doctype + ':' + original.name,
    versions, ...(mode === 'cancel' ? { void: true } : { patch }) }] }
  const result = await pageConfirmation(request, true)
  if (result.status !== 'preview') throw Error('原单已变化，请重新打开并预览。')
  return { request, revision: mode === 'edit' && result.documents?.[0]?.name !== original.name }
}
export async function execute(original: NativeDoc, mode: Mode, changes: Change[], reason: string, step: Progress, together: NativeDoc[] = []) {
  if (!(original.name ? writeReady : pageWrite).value || !canEditType(original.doctype) || !editableStatus(original)) throw Error('当前账号不可办理。')
  const { doctype, name } = original
  if (mode === 'edit' && changes.some(f => f.readonly || (doctype === 'Sales Invoice' && Number(original.update_stock) === 1 && f.key === 'batch_no')))
    throw Error('不能直接修改只读栏或已出库批次。')
  if (!name && !canCreate(doctype)) throw Error('请从对应单据入口新建。')
  const amend = step.revision
  if (!step.written && original.docstatus === 1 && mode !== 'note') {
    if (!step.request || (amend && !reason)) throw Error('请填写办理依据并重新预览。')
    const result = await pageConfirmation(step.request, false)
    step.written = result.documents?.find(row => row.doctype === doctype)?.name || name
  }
  if (!step.written) {
    const proposed: NativeDoc = JSON.parse(JSON.stringify(original))
    applyChanges(proposed, changes)
    const current = name ? await readDoc(doctype, name) : null
    if (current && current.modified !== original.modified) throw Error('原单已变化，请重新打开并预览。')
    if (!name) {
      // 货品编码就用名称，和读单建档同一个做法；账本设成按编号规则起的，ERPNext 自己换成编号。
      step.written = (await call<NativeDoc>('frappe.client.insert', { doc: cleanRow({ ...proposed, ...(doctype === 'Item' && { item_code: proposed.item_name }) }) })).name
    } else {
      if (mode === 'edit') {
        const rowsChanged = changes.some(f => f.row != null)
        if (rowsChanged) await call('frappe.client.save', { doc: proposed })
        else {
          const fieldname = Object.fromEntries(changes.map(f => [f.key, proposed[f.key]]))
          if (doctype === 'Processing Task') fieldname.human_confirmed = 1
          await call('frappe.client.set_value', { doctype, name, fieldname })
        }
      }
      step.written = name
    }
  }
  const saved = await readDoc(doctype, step.written)
  const expected = mode === 'cancel' ? 2 : amend ? 1 : original.docstatus
  if (Number(saved.docstatus) !== expected || (mode === 'close' && saved.status !== 'Closed') ||
      (mode === 'reopen' && saved.status === 'Closed') || (amend && saved.amended_from !== name))
    throw Error('单据状态或关联原单与预览不一致，请核对。')
  if (mode === 'cancel' && (await Promise.all(together.map(row => readDoc(row.doctype, row.name)))).some(row => Number(row.docstatus) !== 2))
    throw Error('一起记的单没有都作废，请核对。')
  if (mode === 'edit') {
    compare(saved, changes)
    if (doctype === 'Processing Task' && Number(saved.human_confirmed) !== 1) throw Error('回读未确认人工更正标记。')
  }
  if (reason && !step.request && !step.commented) {
    const user = erpnextBoot.value!.user
    for (const row of [saved, ...together]) await call('frappe.desk.form.utils.add_comment', { reference_doctype: row.doctype, reference_name: row.name,
      comment_email: user, comment_by: user, content: reason.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;') })
    step.commented = true
  }
  return saved
}
function compare(doc: NativeDoc, changes: Change[]) {
  if (changes.some(f => numeric(f) ? Number(valueOf(doc, f)) !== Number(f.after) :
    valueOf(doc, f) !== f.after)) throw Error('回读与预览不一致，请核对单据。')
}
export async function loadMore(reads: {hasNextPage?: boolean; next: () => unknown}[]) {
  await Promise.all(reads.filter(r => r.hasNextPage).map(r => r.next()))
}

interface DocField {
  reqd?: number; default?: string; is_custom_field?: number; allow_on_submit?: number; read_only?: number; permlevel?: number
  read_only_depends_on?: string; depends_on?: string; mandatory_depends_on?: string
  fieldname: string; fieldtype: string; options?: string; mask?: number
  label?: string; hidden?: number; report_hide?: number; print_hide?: number; in_list_view?: number
}
interface Permission { role: string; permlevel?: number; if_owner?: number; read?: number; write?: number; create?: number }
export interface Layout { name: string; fields: DocField[]; permissions?: Permission[]; masked_fields?: string[] }
// 仅合并同一登录会话同时进行的读取。每次重新打开或确认都取本站最新定义。
const loading = new Map<string, Promise<Layout[]>>()
watch(erpnextBoot, () => loading.clear(), { flush: 'sync' })
export async function readLayoutFor(doc: NativeDoc) {
  const boot = erpnextBoot.value, doctype = doc.doctype
  const key = JSON.stringify([location.origin, boot?.user, doctype, doc.owner, !doc.name])
  const pending = loading.get(key)
  if (pending) return pending
  const request = Promise.all([frappeRequest<{ docs: Layout[] }>({ url: '/api/method/frappe.desk.form.load.getdoctype',
    method: 'GET', params: { doctype } }), readCurrentRoles()]).then(([{ docs }, roles]) => {
    const head = docs?.find(d => d.name === doctype)
    if (!boot || erpnextBoot.value !== boot || !head?.fields) throw Error('请重新读取单据。')
    const perms = head.permissions?.filter(p => roles.includes(p.role) && (!p.if_owner || !doc.name || doc.owner === boot.user)) || []
    const allowed = (level: number, action: 'write' | 'read' | 'create') => boot.user === 'Administrator' ||
      perms.some(p => Number(p.permlevel || 0) === level && Number(p[action]) === 1)
    const write = allowed(0, doc.name ? 'write' : 'create')
    return docs.map(m => ({ name: m.name, fields: m.fields.filter(f => !f.hidden && !f.mask && !internalTypes.has(f.fieldtype) && !f.fieldtype.endsWith(' Break') && !m.masked_fields?.includes(f.fieldname)
      && allowed(Number(f.permlevel || 0), 'read')).map(f => ({ ...f,
        read_only: !write || (f.permlevel && !allowed(Number(f.permlevel), 'write')) ? 1 : f.read_only })) }))
  })
  loading.set(key, request)
  try { return await request } finally { if (loading.get(key) === request) loading.delete(key) }
}
// 照 Frappe 的 no_value_fields：分栏、标题、按钮这类没有值可显示的栏。
const noValueTypes = new Set(['Section Break', 'Column Break', 'Tab Break', 'HTML', 'Button', 'Image', 'Fold', 'Heading'])
// BizHub 页面一律中文（前端数字格式也固定 zh-CN）；Frappe 的 Language 记录名。
const DISPLAY_LANGUAGE = 'zh'

/** ERPNext 原词按 Frappe 自带翻译翻成中文（扩展包读口 bizhub_erp.api.translate，即 frappe._(词, context)）。
 * 带 Frappe 自带的 _lang：正式站和多数账号的语言是 en，站点语言又不能改中文（后端按 ERPNext 英文报错原话认错），
 * 和总监出表同一个做法（#4003）。读不到就回空，调用方照原词显示。 */
export async function translateErpWords(words: string[], context?: string | null): Promise<Record<string, string>> {
  const list = [...new Set(words.filter(Boolean))].sort().slice(0, 200)
  if (!list.length) return {}
  try {
    const result = await call<Record<string, string>>('bizhub_erp.api.translate', {
      texts: JSON.stringify(list), ...(context ? { context } : {}), _lang: DISPLAY_LANGUAGE })
    return result && typeof result === 'object' ? result : {}
  } catch { return {} }
}
const tableTypes = new Set(['Table', 'Table MultiSelect'])
const internalTypes = new Set(['Password', 'HTML', 'Button', 'Code', 'JSON'])
const numericTypes = new Set(['Currency', 'Float', 'Int', 'Percent'])
const textTypes = new Set(['Text Editor', 'Small Text', 'Long Text', 'Text'])
// 选择栏的取值，和普通文字栏里存的程序词（一个小写英文词或下划线连着的，如加工任务的需求类别），都过账本那份译名表；照存的词摆出来员工看不懂（#5196）。
const isLedgerWord = (field: { fieldtype: string }, value: unknown): value is string => typeof value === 'string'
  && (field.fieldtype === 'Select' || field.fieldtype === 'Data' && /^[a-z]{3,}(?:_[a-z]+)*$/.test(value))
const batchKeys = new Set(['batch', 'batch_no', 'crystal_batch'])
const statusLinkOptions = new Set(['DocType', 'Stock Entry Type'])

function registeredFields(rowType: string, isHeader = false): [string, string][] {
  const list = isHeader
    ? [...(DOCUMENT_FIELDS[rowType] || []), ...(DOCUMENT_DETAIL_FIELDS[rowType] || [])]
    : (DOCUMENT_DETAIL_FIELDS[rowType] || [])
  const seen = new Set<string>()
  return list.filter(([key]) => !seen.has(key) && seen.add(key))
}

export function useNativeDocContents(doctype: string, name: string) {
  const original = useDoc<NativeDoc>({ doctype, name })
  const layout = shallowRef<Layout[]>()
  const layoutFailed = shallowRef(false)
  async function readLayout() {
    layoutFailed.value = false
    try {
      // 每次都换一份新数组：重新读取时，下面翻栏名那一步跟着重来。
      if (original.doc) layout.value = [...await readLayoutFor(original.doc)]
    } catch { layoutFailed.value = true }
  }
  watch(() => original.doc, readLayout, { immediate: true })
  const fieldsByType = computed(() => new Map(layout.value?.map(m => [m.name, new Map(m.fields.map(f => [f.fieldname, f]))])))
  // 未登记的栏照标准打印格式过滤，子表优先只列 in_list_view。
  const words = shallowRef(new Map<string, Record<string, string>>())
  // 栏名靠翻译的单据：翻译没到、没取到时，值照样摆出来，只是栏名空着，不拿英文顶上（#5393）。
  const wording = shallowRef<'waiting' | 'ready' | 'missed'>('waiting')
  const nameOf = (said: Record<string, string>, label?: string) => said[label || '']
    || (wording.value === 'ready' || /[\u4e00-\u9fff]/.test(label || '') ? label || '' : '')
  const registered = (rowType: string, isHeader = false) => registeredFields(rowType, isHeader).length > 0
  function shownFields(entry: Layout, isHeader: boolean) {
    const visible = entry.fields.filter(f => f.fieldname && !Number(f.report_hide)
      && !Number(f.print_hide) && !noValueTypes.has(f.fieldtype)
      && f.options !== 'Currency' && (isHeader || !tableTypes.has(f.fieldtype)))
    const listed = isHeader ? visible : visible.filter(f => Number(f.in_list_view))
    return listed.length ? listed : visible
  }
  function metaFields(rowType: string, isHeader: boolean): [string, string][] {
    const entry = layout.value?.find(item => item.name === rowType)
    if (!entry) return []
    const said = words.value.get(rowType) || {}
    return shownFields(entry, isHeader).map(f => [f.fieldname, nameOf(said, f.label)])
  }
  function appendCustomFields(rowType: string, base: [string, string][]): [string, string][] {
    const extras = profileCustomFields(rowType)
    if (!extras.length) return base
    const entry = layout.value?.find(item => item.name === rowType)
    if (!entry) return base
    const said = words.value.get(rowType) || {}
    const seen = new Set(base.map(([k]) => k))
    const out = [...base]
    for (const key of extras) {
      if (seen.has(key)) continue
      const meta = entry.fields.find(f => f.fieldname === key && Number(f.permlevel || 0) === 0 && !tableTypes.has(f.fieldtype) && !noValueTypes.has(f.fieldtype))
      if (!meta) continue
      seen.add(key)
      out.push([key, nameOf(said, meta.label)])
    }
    return out
  }
  const fieldList = (rowType: string, isHeader = false) =>
    appendCustomFields(rowType, registered(rowType, isHeader) ? registeredFields(rowType, isHeader) : metaFields(rowType, isHeader))
  // 一次翻齐：没登记的类型翻要显示的栏名，所有类型翻选择栏（Select）的取值（共用说法 sayStatus 没收的英文原值）。
  watch([() => original.doc, layout], async ([doc, entries]) => {
    if (!doc || !entries) return
    const byType = new Map<string, Set<string>>()
    const add = (rowType: string, word: unknown) => {
      if (typeof word !== 'string' || !word) return
      if (!byType.has(rowType)) byType.set(rowType, new Set())
      byType.get(rowType)!.add(word)
    }
    const rows: [Row, string][] = [[doc, doctype]]
    for (const field of fieldsByType.value.get(doctype)?.values() || []) {
      const value = doc[field.fieldname]
      if (tableTypes.has(field.fieldtype) && field.options && Array.isArray(value)) rows.push(...value.map(row => [row as Row, field.options!] as [Row, string]))
    }
    for (const entry of entries) {
      const isHeader = entry.name === doctype
      if (!registered(entry.name, isHeader)) shownFields(entry, isHeader).forEach(f => add(entry.name, f.label))
      for (const key of profileCustomFields(entry.name)) {
        const meta = entry.fields.find(f => f.fieldname === key)
        if (meta?.label) add(entry.name, meta.label)
      }
    }
    for (const [row, rowType] of rows) {
      for (const field of fieldsByType.value.get(rowType)?.values() || []) {
        if (isLedgerWord(field, row[field.fieldname])) add(rowType, row[field.fieldname])
      }
    }
    wording.value = 'waiting'
    const results = await Promise.all([...byType].map(async ([context, list]) =>
      [context, await translateErpWords([...list], context)] as const))
    if (original.doc !== doc) return
    words.value = new Map(results)
    wording.value = results.some(([rowType, said]) => !registered(rowType, rowType === doctype) && !Object.keys(said).length) ? 'missed' : 'ready'
  }, { immediate: true })
  function saySelect(rowType: string, value: string) {
    const said = sayStatus(value, rowType)
    return said !== value ? said : words.value.get(rowType)?.[value] || (wording.value === 'ready' || registered(rowType, rowType === doctype) ? value : '')
  }

  // 批次栏给人看批次说明里的编号（坩埚号、晶体号），不看 ERPNext 自动生成的批次号；一次读齐本单用到的批次。
  const batches = shallowRef(new Map<string, { name: string; description?: string }>())
  watch(() => original.doc, async (doc) => {
    if (!doc) return
    const rows = [doc, ...Object.values(doc).flatMap(value => Array.isArray(value) ? value as Row[] : [])]
    const names = [...new Set(rows.flatMap(row => [...batchKeys].map(key => row[key]).filter((v): v is string => typeof v === 'string' && Boolean(v))))]
    if (!names.length) return
    try {
      const list = await call<{ name: string; description?: string }[]>('frappe.client.get_list', {
        doctype: 'Batch', fields: ['name', 'description'], filters: { name: ['in', names] }, limit_page_length: names.length })
      batches.value = new Map(list.map(batch => [batch.name, batch]))
    } catch { /* 读不到说明就按批次名认，自动批次号下面不显示 */ }
  }, { immediate: true })
  function sayBatch(value: string) {
    const label = batchLabel(batches.value.get(value) || { name: value }, '')
    // ERPNext 自动生成的批次号（一长串数字）对人没有意义，没有说明编号时不显示。
    return /^\d{10,}$/.test(label) ? '' : label
  }

  /** 单据卡上不列的栏：上年欠款和只有总额的加工费没有数量、单价，也没有收货进度（#5342）。 */
  function needless(key: string, row: Row) {
    const doc = original.doc as Parameters<typeof expectsReceipt>[0] | null
    if (!doc || (doctype !== 'Purchase Invoice' && doctype !== 'Purchase Order')) return false
    return key === 'per_received' ? !expectsReceipt(doc)
      : ['qty', 'uom', 'rate'].includes(key) && Boolean(openingDebt(doc) || amountOnly(row as unknown as Parameters<typeof amountOnly>[0]))
  }
  type Cell = { key: string; label: string; text: string }
  function cells(row: Row, rowType: string, list = fieldList(rowType)): Cell[] {
    const schema = fieldsByType.value.get(rowType)
    if (!schema) return []
    const rejected = [row, ...(Array.isArray(row.items) ? row.items as Row[] : [])].some(line => Number(line.rejected_qty))
    return list.flatMap(([fieldname, said]) => {
      if (needless(fieldname, row)) return []
      const field = schema.get(fieldname)
      const value = row[fieldname]
      // 收货行分良品、次品两栏，有次品时“数量”就是良品数；没有次品时实收和它一样，不重复列一行（#4863）。
      const label = said === '数量' && rejected ? '良品' : said
      if (fieldname === 'received_qty' && schema.has('rejected_qty') && Number(value) === Number(row.qty)) return []
      if (!field || (field.depends_on && !dependsOn(field.depends_on, row, original.doc!)) || tableTypes.has(field.fieldtype) || value == null || value === '' || typeof value === 'object') return []
      // 按元数据补出的栏一长串勾选框，没勾的不列（登记过的栏照旧写“否”）。
      if (field.fieldtype === 'Check') return !Number(value) && !registered(rowType, rowType === doctype) ? []
        : [{ key: fieldname, label, text: Number(value) ? '是' : '否' }]
      if (numericTypes.has(field.fieldtype)) {
        const num = Number(value)
        if (!Number.isFinite(num) || num === 0) return []
        // 金额、单价走全站金额总阀门（隐私态定长 ****），数量和重量最多四位，免得露出 418.75998606 这种算出来的长尾数。
        const text = field.fieldtype === 'Currency'
          ? formatDecimalMoney(num)
          : fmtNumber(num, field.fieldtype === 'Percent' ? 2 : 4, '')
        return text ? [{ key: fieldname, label, text }] : []
      }
      const text = batchKeys.has(fieldname) ? sayBatch(String(value))
        : fieldname === 'bizhub_business_classification' ? sayVatBusinessClassification(String(value))
        : textTypes.has(field.fieldtype) ? humanRemarks(String(value))
        : fieldname === 'invoice_no' ? safeText(vatNumber(String(value)))
        : field.options === 'UOM' ? safeText(sayUom(String(value)))
        // ERPNext 仓库名自带“ - 公司缩写”后缀，给人看只留仓库名；自带的英文仓名（Stores 这类）说中文。
        : field.options === 'Warehouse' ? safeText(displayLedgerName(String(value).replace(/ - [^\s-]+$/, '')))
        : field.options?.endsWith(' Group') ? safeText(displayLedgerName(String(value)))
        : isLedgerWord(field, value) ? safeText(saySelect(rowType, value))
        : (fieldname === 'status' || fieldname === 'tracking_status'
          || fieldname === 'carrier' || statusLinkOptions.has(field.options || ''))
          ? safeText(sayStatus(String(value), rowType))
        : safeText(value)
      return text ? [{ key: fieldname, label, text }] : []
    })
  }
  // 单头登记顺序里排在第一张子表之后的栏（运单号、客户订单号、税票号这类）放到明细下面，详情底部。
  const split = computed(() => {
    const list = fieldList(doctype, true)
    const schema = fieldsByType.value.get(doctype)
    const at = list.findIndex(([key]) => tableTypes.has(schema?.get(key)?.fieldtype || ''))
    return at < 0 ? [list, []] : [list.slice(0, at), list.slice(at)]
  })
  // 同一张单两个栏说的是同一件事（类型和用途都是“改包装”）只留第一个；数字不算，数量和金额碰巧相同照列。
  const headCells = computed(() => {
    if (!original.doc) return [[], []] as Cell[][]
    const said = new Set<string>()
    return split.value.map(list => cells(original.doc!, doctype, list).filter(cell => {
      const kind = fieldsByType.value.get(doctype)?.get(cell.key)?.fieldtype || ''
      if (numericTypes.has(kind)) return true
      if (said.has(cell.text)) return false
      said.add(cell.text)
      return true
    }))
  })
  const header = computed(() => headCells.value[0] || [])
  const footer = computed(() => headCells.value[1] || [])
  const tables = computed(() => {
    const schema = fieldsByType.value.get(doctype)
    if (!schema || !original.doc) return []
    return fieldList(doctype, true).flatMap(([fieldname, tableLabel]) => {
      const field = schema.get(fieldname)
      const rows = original.doc?.[fieldname]
      if (!field || (field.depends_on && !dependsOn(field.depends_on, original.doc!)) || !tableTypes.has(field.fieldtype) || !field.options || !Array.isArray(rows) || !rows.length) return []
      const detailRows = rows.flatMap((row: Row, i: number) => {
        const details = cells(row, field.options!)
        if (!details.length) return []
        return [{ key: String(row.name || i), cells: details,
          title: [details.find(cell => ['item_name', 'printed_item_name', 'description', 'account', 'stage', 'reference_doctype', 'event_time', 'specification'].includes(cell.key))?.text, sayRejected(row)].filter(Boolean).join(' · ') }]
      })
      return detailRows.length ? [{ key: fieldname, label: tableLabel, rows: detailRows }] : []
    })
  })
  return reactive({ original, header, tables, footer, readLayout, wording, layoutFailed })
}

// ---- 销项与进项增值税发票共用读取与六档挂接状态判定 ----
export type VatDirection = '销项' | '进项'
export type VatMatchState = 'matched' | 'partial' | 'unmatched' | 'exempt' | 'offset'
export type VatExemptReason = '' | '内部往来' | '日常费用' | '起算前老票'

export interface VatAllocationLine {
  reference_doctype: string
  reference_name: string
  allocated_amount: number
}

export interface VatFaceItemLine {
  printed_item_name?: string | null
}

export interface VatLedgerRow {
  name: string
  company: string
  posting_date: string
  invoice_no: string
  payer_entity?: string
  party?: string | null
  party_name: string
  party_tax_id?: string
  invoice_status?: string
  invoice_type?: string
  is_return?: number
  return_against?: string | null
  grand_total: number
  net_total?: number
  tax_amount?: number
  allocated_total?: number
  allocated_before_cutover?: number
  unallocated_amount?: number
  bizhub_business_classification?: string | null
  allocations?: VatAllocationLine[]
  face_lines?: VatFaceItemLine[]
}

export interface VatClassifiedRow extends VatLedgerRow {
  matchState: VatMatchState
  exemptReason: VatExemptReason
  matchLabel: string
  matchMeaning: TagMeaning
  businessLabel: string
}

export const VAT_MATCH_STATES: { key: 'all' | VatMatchState; value: '' | VatMatchState; label: string }[] = [
  { key: 'all', value: '', label: '期间流水' },
  { key: 'matched', value: 'matched', label: '已挂完' },
  { key: 'partial', value: 'partial', label: '部分挂接（跨年）' },
  { key: 'unmatched', value: 'unmatched', label: '未挂接（跨年）' },
  { key: 'exempt', value: 'exempt', label: '免挂接' },
  { key: 'offset', value: 'offset', label: '已冲红抵消' },
]

export function normalizeVatStateParam(raw?: string | null): '' | VatMatchState {
  const value = String(raw || '').trim()
  if (value === 'matched' || value === 'linked') return 'matched'
  if (value === 'partial') return 'partial'
  if (value === 'unmatched' || value === 'open') return 'unmatched'
  if (value === 'exempt') return 'exempt'
  if (value === 'offset') return 'offset'
  return ''
}

export function isVatOpenTodo(state: VatMatchState): boolean {
  return state === 'unmatched' || state === 'partial'
}

const VAT_COMPANION_FIELDS = [
  'name', 'posting_date', 'payer_entity', 'party_name', 'party_tax_id', 'invoice_status',
  'is_return', 'return_against', 'grand_total', 'allocated_total', 'allocated_before_cutover', 'unallocated_amount',
]

const vatCents = (value: unknown) => Math.round(Number(value || 0) * 100)

export function isVatZeroAllocated(row: Partial<VatLedgerRow>): boolean {
  if (vatCents(row.allocated_total) !== 0 || vatCents(row.allocated_before_cutover) !== 0) return false
  if (Array.isArray(row.allocations) && row.allocations.some((line) => vatCents(line.allocated_amount) !== 0)) return false
  return true
}

function pairVatOffsets(rows: Partial<VatLedgerRow>[]): Map<string, Partial<VatLedgerRow>> {
  const dedup = new Map<string, Partial<VatLedgerRow>>()
  for (const row of rows) {
    if (row.name && !dedup.has(row.name)) dedup.set(row.name, row)
  }
  const pool = [...dedup.values()].filter((row) => row.invoice_status !== '已作废' && isVatZeroAllocated(row))
  const byOrder = (a: Partial<VatLedgerRow>, b: Partial<VatLedgerRow>) =>
    String(a.posting_date || '').localeCompare(String(b.posting_date || ''))
    || String(a.name || '').localeCompare(String(b.name || ''))
  const blues = pool.filter((row) => !Number(row.is_return) && vatCents(row.grand_total) > 0).sort(byOrder)
  const reds = pool.filter((row) => Boolean(Number(row.is_return)) && vatCents(row.grand_total) < 0).sort(byOrder)
  const blueByName = new Map(blues.map((row) => [String(row.name), row]))
  const usedBlues = new Set<string>()
  const partners = new Map<string, Partial<VatLedgerRow>>()

  // 只认明确填写的 return_against 一对一精确冲抵（双方零分配且正负金额相抵到分）。
  for (const red of reds) {
    const redName = String(red.name || '')
    const targetName = String(red.return_against || '').trim()
    if (!redName || !targetName) continue
    const blue = blueByName.get(targetName)
    if (!blue || usedBlues.has(targetName)) continue
    if (vatCents(blue.grand_total) + vatCents(red.grand_total) !== 0) continue
    usedBlues.add(targetName)
    partners.set(redName, blue)
    partners.set(targetName, red)
  }
  return partners
}

function classifySingleVatRow(
  row: VatLedgerRow,
  offsetPartner: Partial<VatLedgerRow> | undefined,
  tail = 0,
): VatClassifiedRow {
  const rawClass = normalizeVatClassification(row.bizhub_business_classification)
  const businessLabel = sayVatBusinessClassification(row.bizhub_business_classification)

  let matchState: VatMatchState = 'unmatched'
  let exemptReason: VatExemptReason = ''

  if (offsetPartner) {
    matchState = 'offset'
  } else if (vatCents(row.unallocated_amount) === 0) {
    matchState = 'matched'
  } else if (!isVatZeroAllocated(row)) {
    matchState = Math.abs(vatCents(row.unallocated_amount)) <= vatCents(tail) ? 'matched' : 'partial'
  } else if (!Number(row.is_return) && row.invoice_status !== '已作废') {
    if (rawClass === 'internal') {
      matchState = 'exempt'
      exemptReason = '内部往来'
    } else if (rawClass === 'expense') {
      matchState = 'exempt'
      exemptReason = '日常费用'
    } else if (rawClass === 'pre_cutover') {
      matchState = 'exempt'
      exemptReason = '起算前老票'
    }
  }

  const matchLabel = matchState === 'offset' ? '已冲红抵消'
    : matchState === 'matched' ? '已挂完'
    : matchState === 'partial' ? '部分挂接'
    : matchState === 'exempt' ? `免挂接 · ${exemptReason}`
    : '未挂接'

  const matchMeaning: TagMeaning = matchState === 'matched' ? 'done'
    : matchState === 'offset' || matchState === 'exempt' ? 'info'
    : matchState === 'partial' ? 'notice'
    : (Boolean(Number(row.is_return)) || row.invoice_status === '已作废') ? 'error' : 'notice'

  return {
    ...row,
    matchState,
    exemptReason,
    matchLabel,
    matchMeaning,
    businessLabel,
  }
}

export function classifyVatInvoices(
  yearRows: VatLedgerRow[],
  crossYearCompanions: Partial<VatLedgerRow>[] = [],
  tails?: Map<string, number> | null,
): VatClassifiedRow[] {
  const offsetPartners = pairVatOffsets([...yearRows, ...crossYearCompanions])
  return yearRows.map((row) => classifySingleVatRow(row, offsetPartners.get(row.name), tails?.get(String(row.party))))
}

// 挂过的票差在客户“金额尾差”以内算挂完，和账本挂票读同一栏（money_common._tail）；供应方没有这一栏，一分也算。没读完是 null。
function useVatTails(direction: VatDirection) {
  const customers = useScopedRead(() => '', () => direction === '销项' ? useViewList<{ name: string; bizhub_amount_tolerance?: number }>(
    'sales.invoices', 'customer_tails', undefined, { cacheKey: ['desktop-customer-tails'] }) : null)
  return computed(() => direction === '销项' && !customers.value?.isFinished ? null
    : new Map((customers.value?.data || []).map((row) => [row.name, Number(row.bizhub_amount_tolerance || 0)])))
}

function drainListPages(list: Pick<UseListResponse<unknown>, 'isFinished' | 'loading' | 'error' | 'hasNextPage' | 'next'>) {
  watch(() => list.isFinished && !list.loading && !list.error && list.hasNextPage, (more) => {
    if (more) void list.next()
  }, { immediate: true })
}

// 同一张票可能在下一年冲红。先跨年认挂接、尾差和红蓝抵消，只有流水和已办状态按所选期间展示。
export function vatRows(rows: VatClassifiedRow[], year: number, state: VatMatchState | '') {
  return state && isVatOpenTodo(state) ? rows : periodRows(rows, year)
}

async function fetchVatChunk(filters: unknown[][], limit = 500): Promise<Partial<VatLedgerRow>[]> {
  const res = await frappeRequest<Partial<VatLedgerRow>[] | { data?: Partial<VatLedgerRow>[] }>({
    url: '/api/v2/document/VAT Invoice',
    method: 'GET',
    params: {
      fields: JSON.stringify(VAT_COMPANION_FIELDS),
      filters: JSON.stringify(filters),
      limit,
    },
  })
  return Array.isArray(res) ? res : (res?.data || [])
}

function chunkItems<T>(items: T[], size = 80): T[][] {
  const chunks: T[][] = []
  for (let i = 0; i < items.length; i += size) chunks.push(items.slice(i, i + size))
  return chunks
}

function createVatLedgerScope(direction: VatDirection, year: number) {
  // 页面取数合同（#4271）：税票台账按取得发票页、开出发票页的登记读（procurement.invoices、sales.invoices 的
  // vat_ledger），总管照同一份取数。
  const view = direction === '进项' ? 'procurement.invoices' : 'sales.invoices'
  const invoices = useViewList<VatLedgerRow>(view, 'vat_ledger', () => ({ year }),
    { cacheKey: ['desktop-vat-ledger', direction, ...yearRange(year)] })
  const open = useViewList<VatLedgerRow>(view, 'vat_open', () => ({}),
    { cacheKey: ['desktop-vat-open', direction] })
  const sources = [invoices, open]
  sources.forEach(drainListPages)
  const candidates = computed(() => [...new Map(sources.flatMap(list => list.data || []).map(row => [row.name, row])).values()])
  const tails = useVatTails(direction)

  const companions = shallowRef<Partial<VatLedgerRow>[]>([])
  const companionLoading = ref(false)
  const companionError = shallowRef<unknown>(null)
  const companionDoneKey = ref('')
  let companionGen = 0

  const baseComplete = computed(() => Boolean(
    sources.every(list => list.data && !list.hasNextPage && !list.loading && !list.error),
  ))

  const rowSignature = () => 'ready:' + candidates.value.map((row) =>
    `${row.name}:${row.return_against || ''}:${row.invoice_status || ''}:${row.allocated_total || 0}`).join('|')

  watch(() => baseComplete.value ? rowSignature() : '', async (signature) => {
    if (!baseComplete.value) return
    const yearRows = candidates.value
    if (!yearRows.length) {
      companions.value = []
      companionDoneKey.value = signature
      return
    }
    const inYearNames = new Set(yearRows.map((row) => row.name))
    const intraPartners = pairVatOffsets(yearRows)

    const missingBlueNames = [...new Set(yearRows
      .filter((row) => Boolean(Number(row.is_return)) && isVatZeroAllocated(row) && row.invoice_status !== '已作废'
        && row.return_against && !inYearNames.has(row.return_against))
      .map((row) => String(row.return_against)))]

    const unpairedZeroBlueNames = [...new Set(yearRows
      .filter((row) => !Number(row.is_return) && isVatZeroAllocated(row) && row.invoice_status !== '已作废'
        && !intraPartners.has(row.name))
      .map((row) => row.name))]

    if (!missingBlueNames.length && !unpairedZeroBlueNames.length) {
      companions.value = []
      companionError.value = null
      companionDoneKey.value = signature
      return
    }

    const gen = ++companionGen
    companionLoading.value = true
    companionError.value = null
    try {
      const tasks: Promise<Partial<VatLedgerRow>[]>[] = []
      for (const chunk of chunkItems(missingBlueNames)) {
        tasks.push(fetchVatChunk([['docstatus', '=', 1], ['direction', '=', direction], ['name', 'in', chunk]], chunk.length))
      }
      for (const chunk of chunkItems(unpairedZeroBlueNames)) {
        tasks.push(fetchVatChunk([
          ['docstatus', '=', 1], ['direction', '=', direction], ['is_return', '=', 1],
          ['return_against', 'in', chunk],
        ]))
      }
      const batches = await Promise.all(tasks)
      if (gen !== companionGen) return
      companions.value = batches.flat().filter((row) => Boolean(row.name) && !inYearNames.has(String(row.name)))
      companionDoneKey.value = signature
    } catch (err) {
      if (gen !== companionGen) return
      companionError.value = err
    } finally {
      if (gen === companionGen) companionLoading.value = false
    }
  }, { immediate: true })

  const ready = computed(() => Boolean(
    baseComplete.value && tails.value
    && !companionLoading.value && !companionError.value
    && companionDoneKey.value === rowSignature(),
  ))

  const rows = computed<VatClassifiedRow[]>(() => {
    const classified = classifyVatInvoices(candidates.value, companions.value, tails.value)
    const period = new Set((invoices.data || []).map(row => row.name))
    return classified.filter(row => period.has(row.name) || isVatOpenTodo(row.matchState)).sort((a, b) => b.posting_date.localeCompare(a.posting_date) || b.name.localeCompare(a.name))
  })

  const byName = computed(() => new Map(rows.value.map((row) => [row.name, row])))

  const error = computed(() => invoices.error || open.error || companionError.value || null)
  const loading = computed(() => Boolean(
    invoices.loading || open.loading || companionLoading.value || (!ready.value && !error.value),
  ))

  async function reload() {
    companionDoneKey.value = ''
    await Promise.all(sources.map(list => list.reload()))
  }

  return reactive({
    data: computed(() => ready.value ? rows.value : null),
    rows,
    byName,
    ready,
    loading,
    error,
    hasNextPage: computed(() => sources.some(list => list.hasNextPage)),
    next: () => sources.find(list => list.hasNextPage)?.next(),
    reload,
  })
}

export function useVatLedger(direction: VatDirection, year: () => number) {
  return useScopedRead(() => `${direction}:${yearRange(year())}`, () => createVatLedgerScope(direction, year()))
}

export function useVatDetailClassification(
  direction: VatDirection,
  docGetter: () => Partial<VatLedgerRow> | null | undefined,
  summaryGetter?: () => VatClassifiedRow | undefined,
) {
  const tails = useVatTails(direction)
  const linkedCompanions = useScopedRead(() => {
    const doc = docGetter()
    if (!doc?.name || !isVatZeroAllocated(doc) || doc.invoice_status === '已作废') return ''
    return `${direction}:${doc.name}:${doc.return_against || ''}:${doc.invoice_status || ''}`
  }, () => {
    const doc = docGetter()
    if (!doc?.name || !isVatZeroAllocated(doc) || doc.invoice_status === '已作废') return null
    if (Number(doc.is_return) && doc.return_against) {
      return useList<Partial<VatLedgerRow>>({
        doctype: 'VAT Invoice',
        fields: VAT_COMPANION_FIELDS as never,
        filters: { docstatus: 1, direction, name: doc.return_against } as never,
        limit: 5,
        cacheKey: ['desktop-vat-detail-companion', direction, doc.return_against],
      })
    }
    if (!Number(doc.is_return)) {
      return useList<Partial<VatLedgerRow>>({
        doctype: 'VAT Invoice',
        fields: VAT_COMPANION_FIELDS as never,
        filters: { docstatus: 1, direction, is_return: 1, return_against: doc.name } as never,
        limit: 5,
        cacheKey: ['desktop-vat-detail-returned', direction, doc.name],
      })
    }
    return null
  })

  const classified = computed<VatClassifiedRow | null>(() => {
    const doc = docGetter()
    const summary = summaryGetter?.()
    if (!doc?.name) return summary || null
    const sameLabel = summary && String(summary.bizhub_business_classification || '') === String(doc.bizhub_business_classification || '')
      && String(summary.invoice_status || '') === String(doc.invoice_status || '')
      && vatCents(summary.unallocated_amount) === vatCents(doc.unallocated_amount)
    if (sameLabel) return summary
    const normalized: VatLedgerRow = {
      name: String(doc.name),
      company: String(doc.company || ''),
      posting_date: String(doc.posting_date || ''),
      invoice_no: String(doc.invoice_no || ''),
      payer_entity: doc.payer_entity,
      party: doc.party,
      party_name: String(doc.party_name || ''),
      party_tax_id: doc.party_tax_id,
      invoice_status: doc.invoice_status,
      invoice_type: doc.invoice_type,
      is_return: doc.is_return,
      return_against: doc.return_against,
      grand_total: Number(doc.grand_total || 0),
      net_total: doc.net_total,
      tax_amount: doc.tax_amount,
      allocated_total: doc.allocated_total,
      allocated_before_cutover: doc.allocated_before_cutover,
      unallocated_amount: doc.unallocated_amount,
      bizhub_business_classification: doc.bizhub_business_classification,
      allocations: doc.allocations,
      face_lines: doc.face_lines,
    }
    return classifyVatInvoices([normalized], linkedCompanions.value?.data || [], tails.value)[0] || null
  })

  function reloadAux() {
    void linkedCompanions.value?.reload()
  }

  return { classified, reloadAux }
}
