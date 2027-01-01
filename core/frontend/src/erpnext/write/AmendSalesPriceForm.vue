<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { Checkbox, ErrorMessage, TextInput, useDoc } from 'frappe-ui'
import ReadBlock from '../ReadBlock.vue'
import { type SalesDocument } from '../sales'
import WritePanel from './WritePanel.vue'
import type { MoneyAction } from './gate'
import { bookedAsPair } from './nativeDocOps'
import { useFormGuard, vClamp } from '@/utils/formGuard'
import { sayUom } from '@/utils/salesDisplay'

const props = defineProps<{ invoice: string }>()
const emit = defineEmits<{ close: []; saved: [] }>()
// 办事前现场核对：按销售单当前明细和估价标记填表。
const invoice = useDoc<SalesDocument>({ doctype: 'Sales Invoice', name: props.invoice })
const rows = reactive<Record<string, { qty: string; rate: string }>>({})
const estimated = ref(false)
watch(() => invoice.doc, (doc) => {
  if (!doc) return
  estimated.value = Boolean(doc.bizhub_estimated)
  for (const item of doc.items || []) rows[item.name] = { qty: String(item.qty), rate: String(item.rate ?? 0) }
}, { immediate: true })
// 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
const guard = useFormGuard(() => Object.fromEntries((invoice.doc?.items || []).flatMap((item) => {
  const row = rows[item.name]
  if (!row) return []
  return [[`qty:${item.name}`, Number(row.qty) <= 0 || row.qty === '' ? '合格数量要大于 0。' : ''],
    [`rate:${item.name}`, row.rate === '' || Number(row.rate) < 0 ? '请填写单价。' : '']]
})))
const ready = computed(() => Boolean(invoice.isFinished && !invoice.error && invoice.doc))
const action = computed<MoneyAction | null>(() => {
  if (!invoice.isFinished || invoice.error || !invoice.doc) return null
  const lines = invoice.doc.items || []
  if (guard.invalid || lines.some((item) => !rows[item.name])) return null
  const items = lines.flatMap((item) => {
    const row = rows[item.name]
    if (!row) return []
    const qty = Number(row.qty)
    const rate = Number(row.rate)
    const qtyChanged = Math.abs(qty - Number(item.qty)) > 0.0005
    const rateChanged = Math.abs(rate - Number(item.rate)) > 0.005
    return qtyChanged || rateChanged ? [{
      row: item.name, ...(qtyChanged ? { qty } : {}), ...(rateChanged ? { rate } : {}),
    }] : []
  })
  const estimateChanged = estimated.value !== Boolean(invoice.doc.bizhub_estimated)
  return items.length || estimateChanged ? { method: 'ledger_apply.page_apply', payload: { actions: [{ op: 'change', row_key: `Sales Invoice:${props.invoice}`, patch: {
    fields: estimateChanged ? { bizhub_estimated: Number(estimated.value) } : {}, rows: items,
  } }] } } : null
})
</script>

<template>
  <WritePanel view="sales" confirm-label="确认改价" :action="action" summary="改价会修订销售单。已挂的收款和发票随新单回挂。" :guard="guard" :ready="ready"
    @close="emit('close')" @saved="emit('saved')">
    <ReadBlock :reads="invoice" label="改价前的销售单">
      <section v-for="item in invoice.doc?.items" :key="item.name">
        <strong>{{ item.item_name }}</strong>
        <template v-if="rows[item.name]">
          <span v-if="bookedAsPair(invoice.doc)">{{ item.qty }} {{ sayUom(item.uom) }}（数量错了改发货单，应收会跟着改）</span>
          <label v-else v-clamp="{ min: 0 }">合格数量（{{ sayUom(item.uom) }}）<TextInput size="md" variant="outline" v-model="rows[item.name]!.qty" type="number" min="0" step="any" v-bind="guard.bind(`qty:${item.name}`)" />
            <ErrorMessage :id="guard.id(`qty:${item.name}`)" :message="guard.message(`qty:${item.name}`)" /></label>
          <label v-clamp="{ min: 0 }">单价<TextInput size="md" variant="outline" v-model="rows[item.name]!.rate" type="number" min="0" step="any" v-bind="guard.bind(`rate:${item.name}`)" />
            <ErrorMessage :id="guard.id(`rate:${item.name}`)" :message="guard.message(`rate:${item.name}`)" /></label>
        </template>
      </section>
      <Checkbox v-model="estimated" class="self-center" label="估价" />
    </ReadBlock>
  </WritePanel>
</template>
