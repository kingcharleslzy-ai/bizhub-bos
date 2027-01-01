<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, ref, shallowRef, useId, watch } from 'vue'
import { call, Checkbox, Combobox, ErrorMessage, Select, TextInput, useList } from 'frappe-ui'
import { fmtAmount, sayUom } from '@/utils/salesDisplay'
import ReadBlock from '../ReadBlock.vue'
import { useSuppliers, type PaymentRow } from '../procurement'
import { siteToday } from '@/erpnext/documents'
import WritePanel from './WritePanel.vue'
import type { MoneyAction } from './gate'
import NativeDocEditPanel from './NativeDocEditPanel.vue'
import { useFormGuard, vClamp } from '@/utils/formGuard'
import { returnFocus } from '@/utils/returnFocus'

const props = defineProps<{ supplier?: string; payment?: PaymentRow }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const supplier = ref(props.payment?.party || props.supplier || '')
const suppliers = props.payment ? null : useSuppliers('fresh', () => supplier.value)
interface Item { name: string; item_name: string; stock_uom: string }
const selected = ref<Item>()
const search = ref('')
const qty = ref('1')
const unit = ref('')
const unitListId = useId()
const units = computed(() => new Set([sayUom(selected.value?.stock_uom), '片', '块', '克', '条', '件', '支', '套', '千克', '项'].filter(Boolean)))
const amount = ref('')
const unpriced = ref(false)
const date = ref(siteToday())
const billDate = ref('')
const receivedDate = ref('')
const allocated = ref('')

// 办事前现场核对：货品名单与默认单位取 ERPNext 当前值。
const items = useList<Item>({
  doctype: 'Item',
  fields: ['name', 'item_name', 'stock_uom'],
  filters: () => ({ disabled: 0, is_purchase_item: 1, name: ['not like', 'BH-N-%'], item_name: ['like', search.value.trim()] }),
  orderBy: 'item_name asc',
  limit: 50,
})
const itemOptions = computed(() => {
  const rows = items.data || []
  return selected.value && !rows.some((row) => row.name === selected.value?.name) ? [selected.value, ...rows] : rows
})
function choose(name: string) {
  if (name === selected.value?.name) return
  selected.value = itemOptions.value.find((item) => item.name === name)
  unit.value = sayUom(selected.value?.stock_uom)
}
// 办事前现场核对：同一家、同一种货已经收过、还没开应付的，先说出来——在这里再补一笔会把同一批货记两遍。
const unbilled = shallowRef<{ purchase_receipt: string; posting_date: string; qty: number; uom: string }[]>([])
watch([supplier, () => selected.value?.name], async ([party, item], _, stale) => {
  let current = true
  stale(() => { current = false })
  unbilled.value = []
  if (!party || !item) return
  const found = await call<{ candidates?: typeof unbilled.value }>('bizhub_erp.procurement_money.purchase_receipt_candidates',
    { payload: JSON.stringify({ supplier: party, item_code: item }) }).catch(() => null)
  if (current) unbilled.value = found?.candidates || []
})
const rate = computed(() => unpriced.value ? 0 : Number((Number(amount.value) / Number(qty.value)).toFixed(9)))
// 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
const guard = useFormGuard(() => ({
  supplier: !supplier.value ? '请选择供应商。' : '',
  item: !selected.value ? '请选择货品。' : '',
  qty: !(Number(qty.value) > 0) ? '数量要大于零。' : '',
  unit: !unit.value.trim() ? '请填写单位。' : '',
  amount: unpriced.value ? '' : amount.value === '' || !Number.isFinite(Number(amount.value)) || Number(amount.value) < 0 ? '请填金额，或勾选金额未定。'
    : Math.abs(rate.value * Number(qty.value) - Number(amount.value)) >= 0.005 ? '这个数量除出来的单价乘不回这个金额，请换个单位或数量。' : '',
  date: !date.value ? '请填写采购日期。' : '',
  allocated: props.payment && !(Number(allocated.value) > 0) ? '请填写这笔付款要挂上的金额。' : '',
}))
// 金额未定的记订单，定了的记应付；到货日、挂付款跟着一次办，一步不成都不动。
const action = computed<MoneyAction | null>(() => {
  if (!selected.value || guard.invalid) return null
  const doctype = unpriced.value ? 'Purchase Order' : 'Purchase Invoice'
  const ordered = receivedDate.value && receivedDate.value < date.value ? receivedDate.value : date.value  // 货比订单早到的，订单日跟到货日
  const item = {
    item_code: selected.value.name, qty: Number(qty.value), rate: rate.value, price_list_rate: rate.value,
    uom: unit.value.trim() === sayUom(selected.value.stock_uom) ? selected.value.stock_uom : unit.value.trim(),
  }
  return { method: 'ledger_apply.page_apply', payload: { actions: [
    { op: 'change', patch: { doctype, tables: { items: [unpriced.value ? { ...item, schedule_date: ordered } : item] }, fields: {
      supplier: supplier.value, ignore_pricing_rule: 1,
      ...(unpriced.value ? { transaction_date: ordered, schedule_date: ordered } : { posting_date: date.value, ...(billDate.value ? { bill_date: billDate.value } : {}) }),
      ...(props.payment ? { allocate_advances_automatically: 0 } : {}),  // 点名了拿哪笔付的，别的预付不动
    } } },
    ...(receivedDate.value ? [{ op: 'change', patch: { doctype: 'Purchase Receipt', from: { doctype, name: '$1' }, fields: { posting_date: receivedDate.value },
      ...(unpriced.value ? { only: 'goods', tables: { items: [{ row: selected.value.name, allow_zero_valuation_rate: 1 }] } } : {}) } }] : []),  // 价没定先收货的，账本要写明许 0 元入库
    ...(props.payment ? [{ op: 'change', row_key: `Payment Entry:${props.payment.name}`, patch: { rows: [
      { row: '+references', reference_doctype: doctype, reference_name: '$1', allocated_amount: Number(allocated.value) }] } }] : []),
  ] } }
})
</script>

<template>
  <WritePanel :title="payment ? '补采购并挂付款' : '补记采购行'" :action="action" :guard="guard"
    :summary="action ? `${date} · ${selected?.item_name} × ${Number(qty)} ${unit} · ${unpriced ? '金额未定' : fmtAmount(amount)}` : ''"
    @close="emit('close')" @saved="emit('saved')">
    <strong v-if="payment">{{ payment.party_name }}</strong>
    <ReadBlock v-else-if="suppliers" :reads="suppliers" label="供应商">
      <label v-bind="guard.bind('supplier')">供应商 <Combobox trigger="button" @update:open="returnFocus" size="md" variant="outline" :model-value="supplier || null" placeholder="请选择" empty-text="没有这家"
        :options="(suppliers.data || []).map((row) => ({ value: row.name, label: row.supplier_name }))" @update:model-value="supplier = String($event || '')" /><ErrorMessage :id="guard.id('supplier')" :message="guard.message('supplier')" /></label>
      <Checkbox v-if="suppliers.hasDormant" v-model="suppliers.showDormant" label="包含近两年无交易的供应商" />
    </ReadBlock>
    <label>搜索货品 <TextInput size="md" variant="outline" v-model="search" type="search" /></label>
    <ReadBlock :reads="items" label="采购货品">
      <label v-bind="guard.bind('item')">货品 <Select size="md" variant="outline" :model-value="selected?.name || null" placeholder="请选择" empty-text="没有这种货品"
        :options="itemOptions.map((row) => ({ value: row.name, label: row.item_name }))" @update:model-value="choose(String($event || ''))" /><ErrorMessage :id="guard.id('item')" :message="guard.message('item')" /></label>
    </ReadBlock>
    <div v-if="unbilled.length" role="alert">
      <p>这家的这种货已经收过、还没开应付单。是同一批货，就打开收货单点“开应付单”，不要在这里再记一笔。</p>
      <NativeDocEditPanel v-for="row in unbilled.slice(0, 3)" :key="row.purchase_receipt" view readonly doctype="Purchase Receipt"
        :name="row.purchase_receipt" :label="`${row.posting_date} 收货 ${row.qty} ${sayUom(row.uom)}`" />
    </div>
    <div class="purchase-fields">
      <label v-clamp="{ min: 0 }">数量 <TextInput size="md" variant="outline" v-model="qty" type="number" min="0" step="any" v-bind="guard.bind('qty')" /><ErrorMessage :id="guard.id('qty')" :message="guard.message('qty')" /></label>
      <label>单位 <TextInput size="md" variant="outline" v-model="unit" :list="unitListId" v-bind="guard.bind('unit')" /><ErrorMessage :id="guard.id('unit')" :message="guard.message('unit')" /></label>
      <datalist :id="unitListId"><option v-for="u in units" :key="u" :value="u" /></datalist>
      <label v-clamp="{ min: 0 }">金额 <TextInput size="md" variant="outline" v-model="amount" type="number" min="0" step="0.01" :disabled="unpriced" v-bind="guard.bind('amount')" /><ErrorMessage :id="guard.id('amount')" :message="guard.message('amount')" /></label>
      <Checkbox v-if="!payment" v-model="unpriced" class="self-center" label="金额未定" />
      <label>采购日期 <UiDateField v-model="date" v-bind="guard.bind('date')" /><ErrorMessage :id="guard.id('date')" :message="guard.message('date')" /></label>
      <label>开票日 <UiDateField v-model="billDate" /></label>
      <label>到货日 <UiDateField v-model="receivedDate" /></label>
      <label v-if="payment" v-clamp="{ min: 0, max: payment.unallocated_amount }">挂上金额（未分配 {{ fmtAmount(payment.unallocated_amount) }}）
        <TextInput size="md" variant="outline" v-model="allocated" type="number" min="0" step="0.01" :max="payment.unallocated_amount" v-bind="guard.bind('allocated')" />
        <ErrorMessage :id="guard.id('allocated')" :message="guard.message('allocated')" />
      </label>
    </div>
  </WritePanel>
</template>
