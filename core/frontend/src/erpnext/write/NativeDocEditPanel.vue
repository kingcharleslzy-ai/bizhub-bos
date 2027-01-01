<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { Button, call, ErrorMessage, Select, Textarea, TextInput, toast } from 'frappe-ui'
import { NATIVE_DOC_RULES } from '@bizhub-desktop-profile/pageConfig'
import UiLinkPicker from '@/components/ui/UiLinkPicker.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import ErpnextDocumentContents from './ErpnextDocumentContents.vue'
import { DOCUMENT_LABELS } from '../attention'
import { askDutyToFix, dutyReceiver, loadReceivers } from '../handover'
import AmendSalesPriceForm from './AmendSalesPriceForm.vue'
import AmendPurchasePriceForm from './AmendPurchasePriceForm.vue'
import { erpnextBoot } from '../session'
import { fmtMoney } from '@/utils/salesDisplay'
import { pageWrite, writeReady } from './gate'
import { focusFirst, useFormGuard, vClamp } from '@/utils/formGuard'
import { blockedByFollowing, bookedAsPair, bookedTogether, canCreate, canEditType, clearableNumber, newDraft, editableStatus, errorText, execute, fieldId, fields, followingDocs, moneyForm, previewSubmitted, numeric, readDoc, readLayoutFor, type Layout, safeText, valueOf,
  type Change, type Field, type Mode, type NativeDoc, type Progress } from './nativeDocOps'

const props = defineProps<{ doctype: string; name?: string; label?: string; view?: boolean; readonly?: boolean
  /** 不画自己的按钮，由外面调 show() 打开；带的字先填进名称。 */
  quiet?: boolean; seed?: string }>()
const emit = defineEmits<{ saved: [name: string, title?: string] }>()
const open = ref(false)
const viewing = ref(false)
const doc = ref<NativeDoc>()
const busy = ref(false)
const error = ref('')
const reason = ref('')
const preview = ref(false)
const progress = ref<Progress>({})
const mode = ref<Mode>('edit')
const values = ref<Record<string, string>>({})
// 新建看本人在账本里有没有新建权；没有就不出按钮，不让人填完才被拒。手机不办理改账，新建档案不动账，照样能办。
const mayCreate = ref<boolean>()
watch(() => !props.name && canCreate(props.doctype) && pageWrite.value, async ask => {
  mayCreate.value = ask ? Boolean((await call<{ has_permission: boolean }>('frappe.client.has_permission',
    { doctype: props.doctype, docname: '', perm_type: 'create' }).catch(() => null))?.has_permission) : undefined
}, { immediate: true })
const editable = computed(() => !props.readonly && canEditType(props.doctype) && (props.name ? writeReady.value : Boolean(mayCreate.value)))
const denied = computed(() => mayCreate.value === false)
const layout = ref<Layout[]>([])
const definition = computed(() => doc.value ? fields(doc.value, layout.value, values.value) : { result: [], problem: '' })
const form = computed(() => definition.value.result)
const price = ref(false)
const canCancel = computed(() => doc.value?.docstatus === 1 && !['Shipment', 'Processing Task'].includes(props.doctype))
const revision = computed(() => progress.value.revision)
const delegated = computed(() => price.value && mode.value === 'edit' && doc.value?.docstatus === 1 && moneyForm(props.doctype))
const changes = computed<Change[]>(() => form.value.flatMap(f => {
  if (f.readonly) return []
  const before = valueOf(doc.value!, f)
  const after = values.value[fieldId(f)] ?? before
  if (numeric(f) && before !== '' && after !== '' && Number(before) === Number(after)) return []
  return before !== after ? [{ ...f, before, after }] : []
}))
watch([mode, changes], () => { if (!preview.value && !busy.value) progress.value = {} })
const verbs: Record<Mode,string> = { edit: '保存', cancel: '作废', close: '关闭订单', reopen: '重开订单', note: '登记备注', duty: '交给记账员' }
const summary = computed(() => props.label || '更正或作废')
const needsReason = computed(() => mode.value !== 'edit' || revision.value)
const inputErrors = ref(new Map<string, string>())
// 逐栏的错（按 ERPNext 字段的类型：数字、整数、下限，客户/供应商名称必填）：点“预览”后就地标红写原因，改对就消失。
const guard = useFormGuard(() => {
  const errors: Record<string, string> = {}
  if (mode.value === 'edit' && doc.value) {
    for (const f of form.value) {
      const id = fieldId(f)
      if (f.readonly) continue
      if (inputErrors.value.has(id)) errors[id] = inputErrors.value.get(id)!
      else if (f.required && !(values.value[id] ?? valueOf(doc.value, f)).trim()) errors[id] = '请填写' + f.label + '。'
    }
    for (const f of changes.value) {
      if (errors[fieldId(f)] || !numeric(f) || (clearableNumber(f) && f.after === '')) continue
      const n = Number(f.after)
      if (!f.after.trim() || !Number.isFinite(n)) errors[fieldId(f)] = `请填写有效的${f.label}。`
      else if (f.type === 'integer' && !Number.isInteger(n)) errors[fieldId(f)] = `${f.label}须为整数。`
      else if (f.min != null && n < f.min) errors[fieldId(f)] = `${f.label}不能小于 ${f.min}。`
    }
  }
  if (needsReason.value && !reason.value.trim()) errors.reason = mode.value === 'cancel' ? '请写作废原因。' : mode.value === 'note' ? '请写订单备注。' : mode.value === 'duty' ? '请写哪里不对。' : '请写办理依据。'
  return errors
})
// 说不到某一栏上的整单问题（企业规则、没改动），点了以后红字写在按钮上方。
const problem = computed(() => {
  if (mode.value !== 'edit' || !doc.value) return ''
  return definition.value.problem || NATIVE_DOC_RULES.problem(doc.value, changes.value, values.value) || (changes.value.length ? '' : '没有改动：改了上面的栏再预览。')
})
const valid = computed(() => !guard.invalid && !problem.value)
const root = ref<HTMLElement>()
const problemLine = ref<HTMLElement>()
const together = ref<NativeDoc[]>([])
const stillOwed = computed(() => props.doctype !== 'Payment Entry' ? [] : ((doc.value?.references || []) as Record<string, unknown>[])
  .filter(row => row.reference_doctype === 'Purchase Invoice' && !together.value.some(other => other.name === row.reference_name)).map(row => fmtMoney(Number(row.total_amount))))
const say = (rows: NativeDoc[]) => [...new Set(rows.map(row => `${Number(row.is_return) ? '退货的' : ''}${DOCUMENT_LABELS[row.doctype] || '单据'}${
  row.grand_total == null ? '' : ` ${fmtMoney(Math.abs(Number(row.grand_total)))}`}`))].join('、')
async function failure(e: unknown, current: NativeDoc) {
  const written = progress.value.written
  // 账本不让动，是因为后面还有单：说清是哪几张、怎么办，不只说“没通过”。
  const after = !written && blockedByFollowing(e) ? await followingDocs(current).catch(() => []) : []
  const own = after.length ? await bookedTogether(current).catch(() => []) : []
  const rest = after.filter(row => !own.some(other => other.name === row.name))
  return rest.length ? `后面已经有${say(rest)}，先作废后面的，再来办这张。`
    : (written ? '已执行，请继续核对回读及办理记录。' : '') + errorText(e, revision.value && !written)
}
async function attempt() {
  if (busy.value || !guard.check(root.value)) return
  if (problem.value) { void nextTick(() => focusFirst(root.value, [], problemLine.value)); return }
  error.value = ''
  together.value = []
  const id = generation
  busy.value = true
  try {
    const linked = mode.value === 'cancel' ? await bookedTogether(doc.value!) : []
    if (generation !== id) return
    const plan = await previewSubmitted(doc.value!, mode.value, changes.value, reason.value.trim(), linked)
    if (generation !== id) return
    together.value = linked
    progress.value = plan
    if (guard.check(root.value)) preview.value = true
  } catch (e) {
    const message = doc.value && await failure(e, doc.value)
    if (generation === id && message) error.value = message
  } finally { if (generation === id) busy.value = false }
}
function updateNumber(f: Field, event: Event) {
  const input = event.target as HTMLInputElement
  const key = fieldId(f)
  inputErrors.value.delete(key)
  if (input.validity.badInput) inputErrors.value.set(key, `请填写有效的${f.label}。`)
  else if (f.step && input.validity.stepMismatch && Number(input.value) !== Number(valueOf(doc.value!, f))) {
    inputErrors.value.set(key, `${f.label}请按 ${f.step} 递增填写。`)
  }
  values.value[key] = input.value
}
let generation = 0
function openPanel() {
  if (props.view && props.name && !progress.value.written) {
    error.value = ''
    viewing.value = true
    open.value = true
  } else void show()
}
async function show(seed = props.seed) {
  viewing.value = false
  if (progress.value.written) { open.value = true; return }
  const id = ++generation
  open.value = true
  busy.value = true
  error.value = ''
  preview.value = false
  progress.value = {}
  doc.value = undefined
  reason.value = ''
  mode.value = 'edit'
  inputErrors.value.clear()
  guard.reset()
  void loadReceivers()
  try {
    const fresh = props.name ? await readDoc(props.doctype, props.name) : await newDraft(props.doctype)
    if (generation !== id) return
    const meta = await readLayoutFor(fresh)
    if (generation !== id) return
    layout.value = meta
    viewing.value = !editableStatus(fresh)
    doc.value = fresh
    price.value = moneyForm(fresh.doctype)
    values.value = Object.fromEntries(fields(fresh, meta, {}).result.map(f => [fieldId(f), valueOf(fresh, f)]))
    if (fresh.doctype === 'Journal Entry') mode.value = 'cancel'  // 补记上年欠款的凭证没有能改的栏，只能作废
    if (!props.name && seed) values.value[`doc:${props.doctype.toLowerCase()}_name`] = seed
  } catch (e) { if (generation === id) error.value = errorText(e) }
  finally { if (generation === id) busy.value = false }
}
watch(() => [props.name, props.doctype, erpnextBoot.value], () => { generation++; progress.value = {}; open.value = false; busy.value = false })
const names = ref<Record<string, string>>({})  // 选中的那项在列表里叫什么，预览照着写
function display(f: Field, value: string) {
  if (f.type === 'checkbox' && f.key !== 'disabled') return value === '1' ? '是' : '否'
  if (f.type === 'checkbox') return value === '1' ? '停用归档' : '启用中'
  if (f.options) return f.options[value]?.label || value || f.emptyLabel
  return safeText((f.link && names.value[value]) || value) || '空'
}
// 退货单的数量不能单改（红字是照它减的）：整套作废、照原件重记，由记账员一次办完。
function redo() {
  reason.value = `和红字一起作废，照原件重记：${changes.value.map(c => `${c.label}应为 ${display(c, c.after)}`).join('；')}。${reason.value}`
  error.value = ''
  mode.value = 'duty'
}
async function confirm() {
  if (busy.value || !editable.value || !doc.value || !valid.value || !preview.value) return
  busy.value = true
  error.value = ''
  try {
    if (mode.value === 'duty') {
      await askDutyToFix(doc.value.doctype, doc.value.name, reason.value.trim())
      open.value = false
      toast.success('已交给记账员，改好了在“要你处理”里告诉你')
      return
    }
    if (!progress.value.written && JSON.stringify(await readLayoutFor(doc.value)) !== JSON.stringify(layout.value))
      throw Error('单据定义或权限已变，请重新打开后预览。')
    const saved = await execute(doc.value, mode.value, changes.value, reason.value.trim(), progress.value, mode.value === 'cancel' ? together.value : [])
    progress.value = {}
    open.value = false
    emit('saved', saved.name, String(saved[`${props.doctype.toLowerCase()}_name`] || saved.name))
  } catch (e) {
    error.value = await failure(e, doc.value)
  } finally { busy.value = false }
}
function finished() { open.value = false; emit('saved', props.name || '') }
defineExpose({ editable, denied, show })
</script>

<template>
  <Button v-if="!quiet && (editable || view)" variant="outline" size="md" @click="openPanel">{{ view ? label || '查看原单' : summary }}</Button>
  <UiDetailPanel v-if="open" open :title="viewing ? DOCUMENT_LABELS[doctype] || '查看原单' : view ? '更正或作废' : summary" @close="!busy && (open = false)">
    <ErpnextDocumentContents v-if="viewing && name" :doctype="doctype" :name="name" :can-edit="editable" @edit="show()" />
    <p v-if="busy" role="status">正在处理…</p>
    <p v-if="error" class="write-panel__error" role="alert">{{ error }}</p>
    <Button v-if="error && mode === 'edit' && dutyReceiver && Number(doc?.is_return) && changes.some(c => c.key === 'qty')" variant="outline" size="md" @click="redo">交给记账员按原件重记</Button>
    <Button v-if="!viewing && !doc && !busy" variant="outline" size="md" @click="show()">重新读取</Button>
    <section v-if="!viewing && doc && editable" ref="root" class="write-panel">
      <p v-if="doc.name">{{ ['已保存', '已提交', '已作废'][doc.docstatus] }}</p>
      <fieldset v-if="editable && canCancel && !preview" :disabled="busy">
        <label>办理事项<Select size="md" variant="outline" v-model="mode" :options="[
          ...(doctype !== 'Journal Entry' ? [{ value: 'edit', label: '更正单据' }] : []),
          ...(doctype === 'Sales Order' ? [{ value: 'note', label: '登记订单备注' }, doc.status === 'Closed' ? { value: 'reopen', label: '重开订单' } : { value: 'close', label: '关闭订单' }] : []),
          { value: 'cancel', label: '作废单据' }, ...(dutyReceiver ? [{ value: 'duty', label: '交给记账员改' }] : [])]" /></label>
      </fieldset>
      <Button v-if="moneyForm(doctype) && canCancel && mode === 'edit' && !preview && form.some(f => !f.readonly)" variant="outline" size="md"
        @click="price = !price">{{ price ? '补充单据信息' : '更正数量和单价' }}</Button>
      <AmendSalesPriceForm v-if="delegated && doctype === 'Sales Invoice'" :invoice="doc.name" @close="open = false" @saved="finished" />
      <AmendPurchasePriceForm v-else-if="delegated && (doctype === 'Purchase Order' || doctype === 'Purchase Invoice')"
        :name="doc.name" :doctype="doctype" @close="open = false" @saved="finished" />
      <template v-else>
        <fieldset v-if="!preview" :disabled="busy">
          <template v-if="mode === 'edit'">
            <label v-for="f in form" :key="fieldId(f)" v-bind="f.options || f.type === 'checkbox' ? guard.bind(fieldId(f)) : {}" v-clamp="numeric(f) ? { min: f.min, decimals: 6 } : null">{{ f.extra ? '企业必填补充项 · ' : '' }}{{ f.label }}
              <span v-if="f.readonly">{{ display(f, valueOf(doc, f)) }}（只读）</span>
              <UiLinkPicker v-else-if="f.link" :model-value="values[fieldId(f)] ?? valueOf(doc, f)" @update:model-value="values[fieldId(f)] = $event" @picked="names[$event.value] = $event.label" :doctype="f.link" include-services :money="doctype === 'Bank Account'" :company="String(doc.company || erpnextBoot?.default_company || '')" :aria-label="f.label" v-bind="guard.bind(fieldId(f))" />
              <Select v-else-if="f.type === 'checkbox'" v-model="values[fieldId(f)]" size="md" variant="outline" :options="['0', '1'].map((value) => ({ value, label: display(f, value)! }))" />
              <Select v-else-if="f.options" v-model="values[fieldId(f)]" size="md" variant="outline" :placeholder="f.emptyLabel || '未指定'" :options="[{ value: '', label: f.emptyLabel || '未指定' },
                ...(valueOf(doc, f) && !Object.prototype.hasOwnProperty.call(f.options, valueOf(doc, f)) ? [valueOf(doc, f)] : []), ...Object.entries(f.options).map(([value, tag]) => ({ value, label: tag.label }))]" />
              <Textarea v-else-if="f.type === 'textarea' || f.remarks" v-model="values[fieldId(f)]" size="md" variant="outline" :rows="2" :placeholder="f.placeholder" v-bind="guard.bind(fieldId(f))" />
              <TextInput v-else-if="numeric(f)" size="md" variant="outline" type="number" :inputmode="f.type === 'integer' ? 'numeric' : 'decimal'"
                :min="f.min" :step="f.type === 'integer' ? '1' : f.step || 'any'" :model-value="values[fieldId(f)]" v-bind="guard.bind(fieldId(f))"
                @input="updateNumber(f, $event)" />
              <TextInput v-else size="md" variant="outline" :type="f.type || 'text'" v-model="values[fieldId(f)]" :placeholder="f.placeholder"
                :step="f.type === 'datetime-local' ? '1' : undefined" v-bind="guard.bind(fieldId(f))" />
              <span v-if="f.hint">{{ f.hint }}</span>
              <ErrorMessage :id="guard.id(fieldId(f))" :message="guard.message(fieldId(f))" />
            </label>
          </template>
          <p v-if="problem && guard.attempted" ref="problemLine" class="write-panel__error" role="alert">{{ problem }}</p>
          <label>{{ mode === 'cancel' ? '作废原因（必填）' : mode === 'duty' ? '哪里不对（必填），例如：数量是 5 不是 7' : mode === 'note' ? '订单备注' : needsReason ? '办理依据（必填）' : '办理依据（可选）' }}<Textarea v-model="reason" size="md" variant="outline" :rows="2" v-bind="guard.bind('reason')" />
            <ErrorMessage :id="guard.id('reason')" :message="guard.message('reason')" /></label>
        </fieldset>
        <template v-else>
          <p v-if="mode === 'cancel'">确认后原单作废，{{ doctype === 'Journal Entry' ? '这笔付款会退回预付' : '相应库存或往来账由系统冲回' }}。<template v-if="together.length">一起记的{{ say(together) }}也一起作废{{ doctype === 'Payment Entry' ? '' : '，已经收付的款留作预收预付' }}。</template><template
            v-if="stillOwed.length">这笔钱付的应付 {{ stillOwed.join('、') }} 还留着、变回没付；那笔账也不要了，请再去作废那张。</template></p>
          <p v-else-if="mode === 'duty'">确认后交给记账员：它对着原图查清、改好，再告诉你一声。</p>
          <p v-else-if="revision">确认后将在同一笔操作内作废原单并提交修订版。若库存或关联校验未通过，原单保持不变。<template
            v-if="bookedAsPair(doc) && ['Delivery Note', 'Purchase Receipt'].includes(doctype)">一起记的应收应付会跟着改，已经收付的款挂回来。</template></p>
          <p v-else-if="mode !== 'edit'">{{ verbs[mode] }}</p>
          <ul v-if="mode === 'edit'"><li v-for="c in changes" :key="fieldId(c)">{{ c.label }}：{{ display(c,c.before) }} → {{ display(c,c.after) }}</li></ul>
          <p v-if="reason">办理依据：{{ safeText(reason) }}</p>
        </template>
        <div class="write-panel__actions">
          <Button v-if="!preview" variant="solid" size="md" :disabled="busy" @click="attempt">预览{{ mode === 'edit' ? '变更' : verbs[mode] }}</Button>
          <template v-else>
            <Button variant="solid" size="md" :disabled="busy" @click="confirm">确认{{ verbs[mode] }}</Button>
            <Button v-if="!progress.written" variant="outline" size="md" :disabled="busy" @click="preview = false; progress = {}">返回修改</Button>
          </template>
        </div>
      </template>
    </section>
  </UiDetailPanel>
</template>
<style src="./forms.css"></style>
