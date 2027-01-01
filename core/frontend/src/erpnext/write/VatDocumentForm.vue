<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, reactive, ref, watch } from 'vue'
import { Button, Checkbox, Combobox, ErrorMessage, Select, TextInput, useList } from 'frappe-ui'
import { useCustomers } from '../sales'
import { fmtAmount } from '@/utils/salesDisplay'
import ReadBlock from '../ReadBlock.vue'
import { useDesktopList, siteToday, useOriginalFileInput } from '@/erpnext/documents'
import { useSuppliers } from '../procurement'
import WritePanel from './WritePanel.vue'
import type { MoneyAction } from './gate'
import { useFormGuard } from '@/utils/formGuard'
import { returnFocus } from '@/utils/returnFocus'

export interface VatFace { number: string; date: string; seller_name: string; seller_tax_id: string; buyer_name: string; buyer_tax_id: string
  net: string; tax: string; total: string; original_number: string }
// face：原件上已经认出来的票面，直接带进表里，人核对后再记。
const props = defineProps<{ direction: '进项' | '销项'; supplier?: string; face?: VatFace }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const buying = props.direction === '进项'
const partyLabel = buying ? '供应商' : '客户'
// 办事前现场核对：主体从 ERPNext 当前有效的台账主数据选。
const entities = buying ? useDesktopList<{ name: string; entity_name: string }>({
  doctype: 'Payer Entity', fields: ['name', 'entity_name'], filters: { disabled: 0 }, orderBy: 'entity_name asc', limit: 100,
}) : useList<{ name: string; entity_name?: string }>({ doctype: 'Payer Entity', fields: ['name'], orderBy: 'name asc', limit: 100 })
const form = reactive({
  party: props.supplier || '', payer_entity: '', party_name: (buying ? props.face?.seller_name : props.face?.buyer_name) || '',
  party_tax_id: (buying ? props.face?.seller_tax_id : props.face?.buyer_tax_id) || '', invoice_no: props.face?.number || '',
  posting_date: props.face?.date || siteToday(), grand_total: props.face ? String(Number(props.face.total)) : '',
  net_total: props.face ? String(Number(props.face.net)) : '', tax_amount: props.face ? String(Number(props.face.tax)) : '',
  return_against: props.face?.original_number || '',
})
// 只有一个我方主体就直接用它，不让人再选一次。
watch(() => entities.data, rows => { if (!form.payer_entity && rows?.length === 1) form.payer_entity = rows[0]!.name }, { immediate: true })
const { reading, fileError, readFile, attachments } = useOriginalFileInput(buying ? '原件是空文件。' : '原件没读到，请重新选择。')
// 上传框不用浏览器自带的样子（英文系统下写着“Choose File”，12-14 实拍）：藏起来，按钮点开选文件，旁边写文件名。
const filePicker = ref<HTMLInputElement | null>(null)
const fileName = ref('')
function chooseFile(event: Event) {
  fileName.value = (event.target as HTMLInputElement).files?.[0]?.name || ''
  readFile(event)
}
const suppliers = buying ? useSuppliers('fresh', () => form.party) : null
const customers = buying ? null : useCustomers('fresh')
// 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
const guard = useFormGuard(() => ({
  invoice_no: !form.invoice_no.trim() ? '请填票号。' : '',
  posting_date: !form.posting_date ? '请填开票日期。' : '',
  payer_entity: !form.payer_entity ? '请选我方主体。' : '',
  party_name: !form.party && !form.party_name.trim() ? `请选${partyLabel}或填写票面名称。` : '',
  net_total: !buying && form.net_total === '' ? '请填不含税金额。' : '',
  tax_amount: !buying && form.tax_amount === '' ? '请填税额。' : '',
  grand_total: !Number(form.grand_total) ? '请填价税合计。' : '',
  file: fileError.value || '',
}))
const problem = computed(() => reading.value ? '正在读取原件，读完再点。' : '')
// 输入框里存的是原样的字，交出去时才变成数；没填的照旧交空。
const figure = (value: string) => value === '' ? '' : Number(value)
const action = computed<MoneyAction | null>(() => !problem.value && !guard.invalid ? {
  method: buying ? 'procurement_money.put_vat_invoice' : 'sales_money.put_vat_invoice',
  payload: { ...form, invoice_no: form.invoice_no.trim(),
    grand_total: figure(form.grand_total), net_total: figure(form.net_total), tax_amount: figure(form.tax_amount),
    ...(!buying && { return_against: Number(form.grand_total) < 0 ? form.return_against : '' }),
    ...attachments.value },
} : null)
</script>

<template>
  <WritePanel :view="buying ? 'procurement' : 'sales'" :title="'登记' + direction + '发票'" :action="action" :problem="problem" :guard="guard"
    :summary="!buying ? (reading ? '正在读取原件…' : '按票面登记，预览后再确认。') : action ? `${form.posting_date} · 票号 ${form.invoice_no} · ${fmtAmount(form.grand_total)}` : ''"
    @close="emit('close')" @saved="emit('saved')">
    <div class="purchase-fields">
      <label>票号 <TextInput size="md" variant="outline" v-model="form.invoice_no" v-bind="guard.bind('invoice_no')" /><ErrorMessage :id="guard.id('invoice_no')" :message="guard.message('invoice_no')" /></label>
      <label>开票日期 <UiDateField v-model="form.posting_date" v-bind="guard.bind('posting_date')" /><ErrorMessage :id="guard.id('posting_date')" :message="guard.message('posting_date')" /></label>
      <ReadBlock :reads="entities" label="我方主体">
        <label v-bind="guard.bind('payer_entity')">我方主体 <Select v-model="form.payer_entity" size="md" variant="outline" placeholder="请选择" empty-text="还没有我方主体"
          :options="(entities.data || []).map((row) => ({ value: row.name, label: row.entity_name || row.name }))" /><ErrorMessage :id="guard.id('payer_entity')" :message="guard.message('payer_entity')" /></label>
      </ReadBlock>
      <ReadBlock v-if="suppliers" :reads="suppliers" label="供应商">
        <label>供应商 <Combobox trigger="button" @update:open="returnFocus" size="md" variant="outline" :model-value="form.party" placeholder="未挂供应商" empty-text="没有这家"
          :options="[{ value: '', label: '未挂供应商' }, ...(suppliers.data || []).map((row) => ({ value: row.name, label: row.supplier_name }))]" @update:model-value="form.party = String($event || '')" /></label>
        <Checkbox v-if="suppliers.hasDormant" v-model="suppliers.showDormant" label="包含近两年无交易的供应商" />
      </ReadBlock>
      <ReadBlock v-else-if="customers" :reads="customers" label="客户">
        <label>客户<Combobox trigger="button" @update:open="returnFocus" size="md" variant="outline" :model-value="form.party" placeholder="未选" empty-text="没有这家"
          :options="[{ value: '', label: '未选' }, ...(customers.data || []).map((row) => ({ value: row.name, label: row.customer_name }))]" @update:model-value="form.party = String($event || '')" /></label>
      </ReadBlock>
      <label>{{ partyLabel }}票面名称 <TextInput size="md" variant="outline" v-model="form.party_name" v-bind="guard.bind('party_name')" /><ErrorMessage :id="guard.id('party_name')" :message="guard.message('party_name')" /></label>
      <label>{{ partyLabel }}税号 <TextInput size="md" variant="outline" v-model="form.party_tax_id" /></label>
      <label>价税合计 <TextInput size="md" variant="outline" v-model="form.grand_total" type="number" step="0.01" v-bind="guard.bind('grand_total')" /><ErrorMessage :id="guard.id('grand_total')" :message="guard.message('grand_total')" /></label>
      <label>不含税金额 <TextInput size="md" variant="outline" v-model="form.net_total" type="number" step="0.01" v-bind="guard.bind('net_total')" /><ErrorMessage :id="guard.id('net_total')" :message="guard.message('net_total')" /></label>
      <label>税额 <TextInput size="md" variant="outline" v-model="form.tax_amount" type="number" step="0.01" v-bind="guard.bind('tax_amount')" /><ErrorMessage :id="guard.id('tax_amount')" :message="guard.message('tax_amount')" /></label>
      <label v-if="Number(form.grand_total) < 0">原票票号 <TextInput size="md" variant="outline" v-model="form.return_against" /></label>
    </div>
    <label>发票原件
      <span class="vat-file"><Button variant="outline" size="md" v-bind="guard.bind('file')" @click="filePicker?.click()">{{ fileName ? '换一个文件' : '选择文件' }}</Button>{{ fileName || '未选文件' }}</span>
      <input ref="filePicker" type="file" hidden :accept="buying ? 'application/pdf,image/*,.ofd,.xml' : undefined" @change="chooseFile"><ErrorMessage :id="guard.id('file')" :message="guard.message('file')" /></label>
  </WritePanel>
</template>

<style scoped>
.vat-file { display: inline-flex; align-items: center; gap: var(--ds-space-2); color: var(--ds-secondary); overflow-wrap: anywhere; }
</style>
