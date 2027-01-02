<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, onMounted, ref, watch } from 'vue'
import { Button, Checkbox, Combobox, ErrorMessage, Select, TextInput, useCall, useList } from 'frappe-ui'
import { fmtMoney, sayUom, sumAmount } from '@/utils/salesDisplay'
import ReceiptForm from '@/erpnext/write/ReceiptForm.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { siteToday, useScopedRead } from '@/erpnext/documents'
import { erpnextBoot } from '@/erpnext/session'
import { company, useCustomers, type SalesDocument, type SalesItem } from '@/erpnext/sales'
import WritePanel from '@/erpnext/write/WritePanel.vue'
import { newConfirmKey, type MoneyAction, type WriteRequest } from '@/erpnext/write/gate'
import UiLinkPicker from '@/components/ui/UiLinkPicker.vue'
import { getEntryBoot, type EntryScene } from '@/api'
import { ENTRY_PERMISSION, hasPermission } from '@/stores/auth'
import { batchesIn, itemDefaults, newLine, type EntryLine, type LinkOption } from '@/erpnext/entry'
import { errorText, readDoc } from '@/erpnext/write/nativeDocOps'
import AdvanceOffsetSwitch from '@/erpnext/write/AdvanceOffsetSwitch.vue'
import { useAdvancePayments } from '@/erpnext/customerDebt'
import { useFormGuard, vClamp } from '@/utils/formGuard'
import { returnFocus } from '@/utils/returnFocus'

const props = withDefaults(defineProps<{
  request?: WriteRequest; customer?: string; customerName?: string; initialCustomer?: string
}>(), { customer: '', customerName: '' })
const emit = defineEmits<{ saved: [name?: string]; busy: [value: boolean]; close: [] }>()
const events = { close: () => emit('close'), saved: () => emit('saved') }
// 记收款：这家客户账上还有没分配完的收款时，抽屉顶上可以改成“用已有未分配收款抵扣”，选一笔去冲欠款单。
// 办事前现场核对：打开时重读一次真实余额（按付款台账，日记账冲掉的不算）。
const advances = props.request?.kind === 'receipt' ? useAdvancePayments(() => props.customer) : null
onMounted(() => { void advances?.reload() })
const receiptMode = ref<'new' | 'offset'>('new')
const offsetPayment = ref('')
const offsetAdvance = computed(() => receiptMode.value === 'offset'
  ? advances?.data?.find((row) => row.name === offsetPayment.value) : undefined)
const service = props.request?.kind === 'serviceInvoice'
const customerView = service && !!props.customerName
const entity = ref('')
const entities = !service ? null : customerView ? useList<{ payer_entity: string; name?: string }>({
  doctype: 'Sales Invoice', fields: ['payer_entity', { COUNT: 'name', as: 'n' }],
  filters: { company: company(), docstatus: 1, payer_entity: ['is', 'set'] }, groupBy: 'payer_entity', orderBy: 'n desc', limit: 50,
}) : useList<{ name: string; payer_entity?: string }>({ doctype: 'Payer Entity', fields: ['name'], orderBy: 'name asc', limit: 100 })
const party = ref(service ? props.customer : props.initialCustomer || '')
const customers = props.request ? null : useCustomers('fresh')
const showDormant = ref(false)
const parties = computed(() => customers?.records?.filter(row => row.active || showDormant.value || row.customer.name === party.value))
const date = ref(siteToday())
const orderNote = ref('')
const mode = ref<'delivery' | 'stock' | 'service'>(service ? 'service' : 'delivery')
const delivery = ref('')
const cashPayment = ref(false)
const submitted = ref('')
const verifying = ref(false)
const verifyError = ref('')

// 办事前现场核对：读取所选客户是否现结，现结客户默认勾选当单登记现金已收款（可手动取消）。
const selectedCustomer = useScopedRead(() => (!props.request && party.value ? party.value : ''), () =>
  !props.request && party.value ? useList<{ name: string; bizhub_cash_settlement?: number }>({
    doctype: 'Customer', fields: ['name', 'bizhub_cash_settlement'], filters: { name: party.value }, limit: 1,
  }) : undefined)
const isCashCustomer = computed(() => Number(selectedCustomer.value?.data?.[0]?.bizhub_cash_settlement || 0) === 1)
watch([party, isCashCustomer], ([customer, isCash], [prevCustomer]) => {
  if (customer !== prevCustomer) cashPayment.value = isCash
  else if (isCash) cashPayment.value = true
}, { immediate: true })

interface Line {
  key: string; item: string; label: string; batch?: string; unit: string
  available?: number; qty: string; rate: string
  entry?: EntryLine; batches?: LinkOption[]  // 直接卖货的行：仓库、单位、可卖余量由录入页同一个取价口给；分批次的列出这个仓里的批次
}
const rows = ref<Line[]>([])
watch(party, () => { delivery.value = ''; rows.value = []; orderNote.value = '' })
watch(mode, () => { delivery.value = ''; rows.value = [] })

// 办事前现场核对：实物从本客户尚未记完销售单的发货行开，剩余可记数量取 ERPNext 原生制单结果。
const deliveries = useScopedRead(() => JSON.stringify([party.value, mode.value]), () =>
  party.value && mode.value === 'delivery' ? useList<SalesDocument>({
    doctype: 'Delivery Note', fields: ['name', 'posting_date', 'po_no', { items: ['name', 'item_name', 'batch_no'] }],
    filters: { company: company(), customer: party.value, docstatus: 1, is_return: 0, status: ['!=', 'Closed'], per_billed: ['<', 100] },
    orderBy: 'posting_date desc, name desc', limit: 50,
  }) : undefined)
const note = computed(() => deliveries.value?.data?.find(doc => doc.name === delivery.value))
const mapped = useScopedRead(() => note.value?.name || '', () => note.value ? useCall<SalesDocument, { source_name: string }>({
  url: '/api/v2/method/erpnext.stock.doctype.delivery_note.delivery_note.make_sales_invoice',
  params: { source_name: note.value.name }, method: 'POST',
}) : undefined)
const services = useScopedRead(() => mode.value, () => mode.value === 'service' ? useList<{name: string; item_name: string; stock_uom: string}>({
  doctype: 'Item', fields: ['name', 'item_name', 'stock_uom'], filters: { disabled: 0, is_stock_item: 0, is_sales_item: 1, ...(service && { is_purchase_item: 0 }) },
  orderBy: 'item_name asc, name asc', limit: 100,
}) : undefined)
function deliveryLabel(doc: SalesDocument) {
  return [doc.posting_date, doc.po_no, doc.items?.[0]?.item_name, doc.items?.length > 1 ? `等 ${doc.items.length} 行` : ''].filter(Boolean).join(' · ')
}
function itemOption(line: SalesItem): Line {
  const source = note.value?.items.find(item => item.name === line.dn_detail)
  return { key: line.dn_detail!, item: line.item_code, label: line.item_name || line.item_code, batch: source?.batch_no || line.batch_no,
    unit: sayUom(line.uom), available: line.qty, qty: String(line.qty), rate: String(line.rate ?? '') }
}
const choices = computed<Line[]>(() => mode.value === 'delivery'
  ? (mapped.value?.data?.items || []).filter(line => line.dn_detail && line.qty > 0).map(itemOption)
  : (services.value?.data || []).map(item => ({ key: item.name, item: item.name, label: item.item_name || item.name, unit: sayUom(item.stock_uom), qty: '1', rate: '' })))
// 选了发货单，没记完的货品和数量全部带出来，人只改数、删行；几张发货单合开一张时接着往下加。
watch(() => mapped.value?.data, (doc) => {
  if (doc) rows.value.push(...choices.value.filter((line) => !rows.value.some((row) => row.key === line.key)).map((line) => ({ ...line })))
})
function add(key: string) {
  const line = choices.value.find(choice => choice.key === key)
  if (service && line) rows.value = [{ ...line }]
  else if (line && !rows.value.some(row => row.key === line.key)) rows.value.push({ ...line })
}
// 直接卖货：一张销售单自己减库存（账本自带）。站点开了录入、本人能记发货的才有这一项；企业参数配了发货核对的没有，货只从发货单出，账本那头也拦。
const directKey = newConfirmKey()
const shipping = ref<EntryScene>()
if (!props.request && hasPermission(ENTRY_PERMISSION)) onMounted(async () => {
  const scenes = (await getEntryBoot().catch(() => null))?.scenes
  const rules = erpnextBoot.value?.bizhub_profile_pack as { nativeAttention?: { sales?: unknown } } | null | undefined
  if (!rules?.nativeAttention?.sales) shipping.value = scenes?.find(scene => scene.key === 'delivery' && scene.can_submit)
})
const pickError = ref('')
async function fill(row: Line) {
  const line = row.entry!
  const details = await itemDefaults(shipping.value!, line, party.value, '', '')
  if (!details) return
  row.batches = details.has_batch_no ? await batchesIn(line.item_code, line.warehouse) : undefined
  if (!row.batches?.some(option => option.value === line.batch_no)) line.batch_no = ''
  Object.assign(row, { label: line.item_name || row.label, unit: sayUom(line.uom), rate: row.rate === '' ? String(line.rate || '') : row.rate })
}
async function pickGoods(option: { value: string; label: string }) {
  pickError.value = ''
  const key = `${option.value}#${newConfirmKey()}`  // 同一件货从两个仓、两批出，或两档价，可以分两行
  rows.value.push({ key, item: option.value, label: option.label, unit: '', qty: '1', rate: '', entry: newLine({ item_code: option.value, item_name: option.label }) })
  const row = rows.value[rows.value.length - 1]!
  try { await fill(row) } catch (error) { pickError.value = errorText(error); rows.value = rows.value.filter(item => item.key !== key) }
}
async function moveTo(row: Line, warehouse: string) {
  Object.assign(row.entry!, { warehouse, manualWarehouse: true, sellable_qty: null, batch_no: '' })
  row.batches = undefined
  if (warehouse) await fill(row).catch(error => { pickError.value = errorText(error) })
}
function amount(row: Line) { return Math.round(Number(row.qty) * Number(row.rate) * 100) / 100 }
// 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
function qtyError(row: Line) {
  const qty = Number(row.qty)
  if (row.qty === '' || !Number.isFinite(qty) || qty <= 0) return '数量要大于 0。'
  if (service && !Number.isInteger(qty)) return '数量写整数，一般记 1。'
  if (row.available !== undefined && qty > row.available) return `这张发货单剩余只能记 ${row.available} ${row.unit}。`
  return ''
}
function rateError(row: Line) {
  if (row.rate === '' || !Number.isFinite(Number(row.rate)) || Number(row.rate) < 0) return '请填写单价。'
  return mode.value === 'service' && Number(row.rate) === 0 ? '收费项的单价要大于零。' : ''
}
const guard = useFormGuard(() => ({
  party: !party.value || (!service && !parties.value?.some(row => row.customer.name === party.value)) ? '请选择客户。' : '',
  date: !date.value ? '请填写过账日期。' : '',
  delivery: party.value && !rows.value.length && mode.value === 'delivery' && !delivery.value ? '请先选发货单。' : '',
  lines: !rows.value.length && (mode.value !== 'delivery' || delivery.value) ? '请添加货品。' : '',
  ...Object.fromEntries(rows.value.filter(row => row.entry).flatMap(row => [
    [`warehouse:${row.key}`, row.entry!.warehouse ? '' : '请选从哪个仓库出。'],
    [`batch:${row.key}`, !row.batches || row.entry!.batch_no ? '' : row.batches.length ? '请选发的是哪一批。' : '这个仓里没有它的批次，请换仓库。'],
  ])),
  ...Object.fromEntries(rows.value.flatMap(row => [[`qty:${row.key}`, qtyError(row)], [`rate:${row.key}`, rateError(row)]])),
}))
const totalAmount = computed(() => sumAmount(rows.value.map(amount)))
const ready = computed(() => !service || Boolean(services.value?.data && !services.value.error && (!customerView || (entities?.data && !entities.error))))
const action = computed<MoneyAction | null>(() => guard.invalid || !ready.value ? null : ({
  method: 'sales_money.create_sales_invoice',
  payload: { customer: party.value, posting_date: date.value,
    ...(entity.value && { entity: entity.value }),
    ...(orderNote.value.trim() && { basis: '客户单号 ' + orderNote.value.trim() }),
    ...(cashPayment.value && totalAmount.value > 0 && { cash_payment: { mode_of_payment: '现金', amount: totalAmount.value } }),
    ...(mode.value === 'stock' && { source_key: `bizhub:sales_money:direct:${directKey}`, po_no: orderNote.value.trim() }),
    [{ delivery: 'lines', stock: 'stock_items', service: 'items' }[mode.value]]: rows.value.map(row => ({
      ...(mode.value === 'delivery' ? { dn_detail: row.key } : { item_code: row.item }), qty: Number(row.qty), rate: Number(row.rate),
      ...(row.entry && { uom: row.entry.uom, warehouse: row.entry.warehouse, batch_no: row.entry.batch_no }),
    })) },
}))
async function verify(name?: string) {
  if (verifying.value) return
  submitted.value = name || submitted.value
  verifying.value = true
  verifyError.value = ''
  emit('busy', true)
  try {
    if (!submitted.value) throw Error('尚未收到单据编号，请回销售流水核对。')
    const doc = await readDoc('Sales Invoice', submitted.value)
    if (doc.docstatus !== 1 || doc.customer !== party.value || doc.posting_date !== date.value) throw Error('单据状态、客户或过账日期与这次提交不符，请核对。')
    emit('saved', doc.name)
  } catch (error) {
    verifyError.value = errorText(error)
  } finally {
    verifying.value = false
    emit('busy', false)
  }
}
</script>

<template>
  <template v-if="request && request.kind !== 'serviceInvoice'">
      <AdvanceOffsetSwitch v-if="advances?.data?.length" v-model:mode="receiptMode" v-model:payment="offsetPayment" :advances="advances.data" side="customer" />
      <ReceiptForm v-if="offsetAdvance" :key="offsetAdvance.name" :party="customer" :customer-name="customerName" :payment="offsetAdvance.name"
        :advance-room="offsetAdvance.unallocated_amount" v-on="events" />
      <ReceiptForm v-else-if="receiptMode === 'new' || request.kind !== 'receipt'" :party="customer" :customer-name="customerName"
        :payment="request.kind === 'receipt' ? undefined : request.payment" :unlink="request.kind === 'unlink' ? request.invoice : undefined" v-on="events" />
  </template>
  <section v-else-if="submitted || verifyError" class="write-panel" aria-live="polite">
    <p>{{ verifying ? '正在回读销售单…' : verifyError }}</p>
    <Button v-if="submitted && !verifying" variant="outline" size="md" @click="verify()">重新回读</Button>
  </section>
  <WritePanel v-else :view="customerView ? 'customer' : 'sales'" :title="service ? '补销售单（不出货）' : '记销售单'"
    :basis-label="service ? undefined : '备注（可不填）'" :confirm-label="service ? undefined : '保存并提交'"
    :action="action" :guard="guard" :ready="ready" :closable="service"
    :summary="service ? (customerName ? '给' + customerName + '开单，' : '') + '只记应收，不动库存。合计 ' + fmtMoney(totalAmount)
      : rows.length ? '合计 ' + fmtMoney(totalAmount) + (cashPayment && totalAmount > 0 ? ' · 当单登记现金已收款' : '') : ''"
    @busy="value => emit('busy', value || verifying)" @close="emit('close')" @saved="verify">
    <ReadBlock v-if="entities" :reads="entities" label="我方主体">
      <label>我方主体<Select size="md" variant="outline" v-model="entity" placeholder="未选" :options="[{ value: '', label: '未选' }, ...(entities.data || []).map(row => String(row.payer_entity || row.name))]" /></label>
    </ReadBlock>
    <ReadBlock v-if="customers" :reads="customers" label="客户">
      <label v-bind="guard.bind('party')">客户<Combobox trigger="button" @update:open="returnFocus" size="md" variant="outline" :model-value="party || null" placeholder="选择客户" empty-text="没有这家"
        :options="(parties || []).map(row => ({ value: row.customer.name, label: row.customer_name || row.customer.name }))" @update:model-value="party = String($event || '')" /><ErrorMessage :id="guard.id('party')" :message="guard.message('party')" /></label>
      <Checkbox v-if="customers?.records?.some(row => !row.active)" v-model="showDormant" label="包含近两年无交易的客户" />
    </ReadBlock>
    <div class="purchase-fields">
      <label>过账日期<UiDateField v-model="date" v-bind="guard.bind('date')" /><ErrorMessage :id="guard.id('date')" :message="guard.message('date')" /></label>
      <label v-if="!service">单据来源<Select size="md" variant="outline" v-model="mode" :disabled="rows.length > 0" :options="[
        { value: 'delivery', label: '已发货货品' }, ...(shipping ? [{ value: 'stock', label: '直接卖货，同时出库' }] : []), { value: 'service', label: '不出货收费项' }]" /></label>
    </div>
    <ReadBlock v-if="deliveries" :reads="deliveries" label="待记销售的发货单">
      <label v-bind="guard.bind('delivery')">发货单<Select size="md" variant="outline" v-model="delivery" placeholder="选择发货单" empty-text="没有待记的发货单"
        :options="(deliveries.data || []).map(doc => ({ value: doc.name, label: deliveryLabel(doc) }))" /><ErrorMessage :id="guard.id('delivery')" :message="guard.message('delivery')" /></label>
      <span v-if="deliveries.data && !deliveries.data.length">这家客户暂无待记销售的发货单。{{ shipping ? '还没记过发货的，把“单据来源”换成“直接卖货，同时出库”。' : '' }}</span>
      <Button v-if="deliveries.hasNextPage && deliveries.data" variant="ghost" size="xs" :disabled="deliveries.loading" @click="deliveries.next()">更多发货单</Button>
    </ReadBlock>
    <ReadBlock v-if="(mapped || services) && (!service || !rows.length)" :reads="(mapped || services)!" label="货品">
      <label v-bind="guard.bind('lines')">{{ service ? '收费项' : '添加货品' }}<Combobox trigger="button" @update:open="returnFocus" size="md" variant="outline" :model-value="null" :placeholder="service ? '请选择' : '选择货品及批号'" empty-text="没有能加的货品" @update:model-value="$event && add(String($event))"
        :options="choices.map(option => ({ value: option.key, disabled: rows.some(row => row.key === option.key),
          label: [option.label, option.batch, option.available !== undefined ? option.available + ' ' + option.unit : ''].filter(Boolean).join(' · ') }))" /><ErrorMessage :id="guard.id('lines')" :message="guard.message('lines')" /></label>
      <Button v-if="services?.hasNextPage && services.data" variant="ghost" size="xs" :disabled="services.loading" @click="services.next()">更多收费项</Button>
    </ReadBlock>
    <label v-if="mode === 'stock' && party">添加货品<UiLinkPicker model-value="" doctype="Item" placeholder="搜货品" aria-label="添加货品" v-bind="guard.bind('lines')" @picked="pickGoods" />
      <ErrorMessage :id="guard.id('lines')" :message="guard.message('lines')" /><span v-if="pickError" role="alert">{{ pickError }}</span></label>
    <div v-for="(row, index) in rows" :key="row.key" class="invoice-line">
      <div class="invoice-line__head"><strong>{{ [row.label, row.batch].filter(Boolean).join(' · ') }}</strong>
        <Button variant="ghost" size="xs" :aria-label="'移除' + row.label" @click="rows.splice(index, 1)">移除</Button></div>
      <div class="purchase-fields">
        <label v-clamp="{ min: 0, max: row.available, decimals: 6 }">数量（{{ row.unit }}）<TextInput v-model="row.qty" size="md" variant="outline" type="number" step="any" min="0" :max="row.available"
          v-bind="guard.bind(`qty:${row.key}`)" /><ErrorMessage :id="guard.id(`qty:${row.key}`)" :message="guard.message(`qty:${row.key}`)" /></label>
        <label v-clamp="{ min: 0 }">单价<TextInput v-model="row.rate" size="md" variant="outline" type="number" step="any" min="0" v-bind="guard.bind(`rate:${row.key}`)" />
          <ErrorMessage :id="guard.id(`rate:${row.key}`)" :message="guard.message(`rate:${row.key}`)" /></label>
        <label v-if="row.entry">从哪个仓库出<UiLinkPicker :model-value="row.entry.warehouse" doctype="Warehouse" :company="company()" aria-label="从哪个仓库出" v-bind="guard.bind(`warehouse:${row.key}`)" @update:model-value="moveTo(row, $event)" />
          <ErrorMessage :id="guard.id(`warehouse:${row.key}`)" :message="guard.message(`warehouse:${row.key}`)" /><span v-if="row.entry.sellable_qty != null">可卖 {{ row.entry.sellable_qty }}</span></label>
        <label v-bind="guard.bind(`batch:${row.key}`)" v-if="row.batches">哪一批<Select size="md" variant="outline" v-model="row.entry!.batch_no" placeholder="选择批次" empty-text="这个仓里没有批次"
          :options="row.batches.map(option => ({ value: option.value, label: `${option.value}（还有 ${Number(option.description?.split(',')[0]) || 0}）` }))" /><ErrorMessage :id="guard.id(`batch:${row.key}`)" :message="guard.message(`batch:${row.key}`)" /></label>
      </div>
      <span>金额 {{ fmtMoney(amount(row)) }}</span>
    </div>
    <Checkbox v-if="party && !service" v-model="cashPayment" :label="`当单登记现金已收款${isCashCustomer ? '（现结客户默认勾选）' : ''}`" />
    <label v-if="!service">客户单号（{{ mode === 'stock' ? '可不填' : '可补记到备注' }}）<TextInput v-model="orderNote" size="md" variant="outline" /></label>
  </WritePanel>
</template>

<style scoped>
.invoice-line { display: grid; gap: var(--ds-space-2); padding-block: var(--ds-space-2); border-top: 1px solid var(--ds-line); }
.invoice-line__head { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-2); }
</style>
