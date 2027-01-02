<script setup lang="ts">
import { periodReceipts } from '@/erpnext/procurement'
import { shortDate, periodLabel, periodOptions, ledgerYears, useEarliestYear } from '@/erpnext/documents'
import UiDetailPanel from './ui/UiDetailPanel.vue'
import VatDocumentForm from '@/erpnext/write/VatDocumentForm.vue'
import PurchaseLineForm from '@/erpnext/write/PurchaseLineForm.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import { useFinancialNumberOrigin } from '@/erpnext/numberOrigin'

// 供应商主页（对象主页形态，照样机）：对象名和办事按钮 → 汇总数 → 分段（款项、应付、历史采购、进项发票、资料）→ 每段按月折叠 → 点一行出右侧抽屉。
// 汇总数都在 ERPNext 服务端数和求和；每段按年读，读不完有“读取更多”。
import UiStatRow from '@/components/ui/UiStatRow.vue'
import { computed, ref } from 'vue'
import { Badge, Button, Checkbox, Combobox, Select, TabButtons, useDoc } from 'frappe-ui'
import { returnFocus } from '@/utils/returnFocus'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import DataView from './DataView.vue'
import MonthFoldList from './MonthFoldList.vue'
import ErpnextOriginals from './ErpnextOriginals.vue'
import { SUPPLIER_HOME_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import SupplierRecordDrawer from './SupplierRecordDrawer.vue'
import { groupByMonth } from '../composables/useMonthFold'
import type { PresentSpec } from '../dataView'
import { siteToday } from '../erpnext/documents'
import { pageWrite } from '../erpnext/session'
import ReadBlock from '../erpnext/ReadBlock.vue'
import { useSupplierHistory, useSupplierPayables } from '../erpnext/supplierHome'
import { purchaseLabel, supplierLink, unbilledPart, useSuppliers, type PurchaseRow, type Supplier, type LedgerDocType } from '../erpnext/procurement'
import { expectsReceipt } from '../erpnext/sayings'
import { displayLedgerName, formatDecimalMoney as money } from '@/utils/salesDisplay'

const props = defineProps<{ supplier: string; year: number; currentYear: number }>()
const emit = defineEmits<{ select: [supplier: string, year: number] }>()
const suppliers = useSuppliers('home')
const supplierSearch = ref('')
const supplierChoices = computed(() => {
  const term = supplierSearch.value.trim().toLocaleLowerCase()
  return term ? (suppliers.records || []).filter(row => row.supplier_name.toLocaleLowerCase().includes(term)
    || row.name.toLocaleLowerCase().includes(term)) : suppliers.data || []
})
function chooseMatch() {
  if (supplierSearch.value.trim() && supplierChoices.value.length === 1 && supplierChoices.value[0])
    emit('select', supplierChoices.value[0].name, props.year)
}

const { supplier, year } = props
const earliest = useEarliestYear('Purchase Invoice')
const years = computed(() => ledgerYears(props.currentYear, earliest.value, year))
const profile = supplier ? useDoc<Supplier>({ doctype: 'Supplier', name: supplier }) : null
const profileRead = computed(() => ({ loading: profile?.loading, error: profile?.error, data: profile?.doc, reload: profile?.reload }))
const history = supplier ? useSupplierHistory(supplier, year) : null
const payables = supplier ? useSupplierPayables(supplier) : null
const origin = useFinancialNumberOrigin()
const date = payables?.date || siteToday()
const directorySpec: PresentSpec = { spec_version: 1, kind: 'table', title: '', columns: [
  { field: 'supplier_name', label: '供应商' }, { field: 'balance', label: '应付余额', align: 'right' },
] }
function openBalance(party: string, partyName: string, expected: number) {
  void origin.open({ kind: 'balance', label: partyName + ' · 应付余额', partyType: 'Supplier', party, partyName, expected, date })
}
const balance = computed(() => payables?.report.data?.result?.find((row) => row?.party === supplier))

type RecordType = LedgerDocType
type Row = { key: string; doctype: RecordType; name: string; date: string; [field: string]: unknown }
const tab = ref('pays')
const search = ref('')
const appliedSearch = ref('')
const received = (row: PurchaseRow) => !expectsReceipt(row) ? '' : row.per_received >= 100 ? '已到货' : row.per_received > 0 ? '部分到货' : ''
const payRows = computed<Row[]>(() => (history?.payments.data || []).map((row) => ({
  key: `Payment Entry:${row.name}`, doctype: 'Payment Entry', name: row.name, date: row.posting_date,
  what: '付款', mode: row.mode_of_payment || '—', amount: Number(row.paid_amount), unallocated: Number(row.unallocated_amount),
})))
// 付清了的上年欠款不算当年采购、也不在未付里，接在后面，不然付完就找不到了。
const dueRows = computed<Row[]>(() => [...payables?.bills.data || [], ...(payables?.settled.data || [])].map((row) => ({
  key: `Purchase Invoice:${row.name}`, doctype: 'Purchase Invoice', name: row.name, date: row.posting_date,
  what: purchaseLabel(row), arrival: received(row), amount: Number(row.grand_total), outstanding: Number(row.outstanding_amount),
})))
const buyRows = computed<Row[]>(() => {
  const term = appliedSearch.value.toLocaleLowerCase()
  return [
    ...(history?.invoices.data || []).map((row) => ({ row, doctype: 'Purchase Invoice' as const, date: row.posting_date })),
    ...(history?.orders.data || []).map((row) => ({ row, doctype: 'Purchase Order' as const, date: row.transaction_date })),
    ...(history?.receipts.data || []).map((row) => ({ row, doctype: 'Purchase Receipt' as const, date: row.posting_date })),
  ].filter(({ row, date }) => !term || [date, purchaseLabel(row), ...(row.items || []).map((line) => line.item_name)]
    .some((value) => value?.toLocaleLowerCase().includes(term)))
    .sort((a, b) => b.date.localeCompare(a.date))
    .map(({ row, doctype, date }) => ({
      key: `${doctype}:${row.name}`, doctype, name: row.name, date, what: purchaseLabel(row),
      arrival: doctype === 'Purchase Receipt' ? '已到货' : received(row),
      // 收货单按没开应付单的部分记（所有者 11-13 到货先开收货单），未付等补了应付单再算。
      amount: doctype === 'Purchase Order' ? null : doctype === 'Purchase Receipt' ? unbilledPart(row) : Number(row.grand_total),
      outstanding: doctype === 'Purchase Invoice' ? Number(row.outstanding_amount) : null,
    }))
})
const vatRows = computed<Row[]>(() => (history?.vats.data || []).map((row) => ({
  key: `VAT Invoice:${row.name}`, doctype: 'VAT Invoice', name: row.name, date: row.posting_date,
  what: '收到增值税发票', amount: Number(row.grand_total), unallocated: Number(row.unallocated_amount),
})))
const tabs = computed(() => [
  { value: 'pays', label: '款项', count: history?.payments.data ? payRows.value.length : null },
  { value: 'due', label: '应付', count: payables?.bills.data && payables.settled.data ? dueRows.value.length : null },
  { value: 'buys', label: '历史采购', count: history?.invoices.data && history.orders.data && history.receipts.data ? buyRows.value.length : null },
  { value: 'vat', label: '进项发票', count: history?.vats.data ? vatRows.value.length : null },
  { value: 'info', label: '资料' },
])
const money2 = (value: unknown) => value == null ? '' : money(Number(value))
// 期间采购＝采购应付单＋还没开完应付单的收货单（没开票部分）。
const currentReceipts = computed(() => periodReceipts(history?.receipts.data || [], year))
const receiptTotal = computed(() => currentReceipts.value.reduce((total, row) => total + unbilledPart(row), 0))
const yearPurchase = computed(() => history?.purchaseTotals.data && history.receipts.data
  ? Number(history.purchaseTotals.data[0]?.total || 0) + receiptTotal.value : null)
const sum = (rows: Row[]) => rows.reduce((total, row) => total + Number(row.amount || 0), 0)
const buyColumns = [
  { field: 'date', label: '日期', width: '92px' }, { field: 'what', label: '品名 × 数量' }, { field: 'arrival', label: '到货', width: '84px' },
  { field: 'amount', label: '金额', align: 'right' as const, width: '120px' }, { field: 'outstanding', label: '未付', align: 'right' as const, width: '120px' },
]
const specs: Record<string, PresentSpec> = {
  pays: { spec_version: 1, kind: 'table', title: '', columns: [
    { field: 'date', label: '日期', width: '92px' }, { field: 'what', label: '业务' }, { field: 'mode', label: '付款方式', width: '88px' },
    { field: 'unallocated', label: '挂接', width: '84px' }, { field: 'amount', label: '金额', align: 'right', width: '120px' },
  ] },
  due: { spec_version: 1, kind: 'table', title: '', columns: buyColumns },
  buys: { spec_version: 1, kind: 'table', title: '', columns: buyColumns },
  vat: { spec_version: 1, kind: 'table', title: '', columns: [
    { field: 'date', label: '日期', width: '92px' }, { field: 'what', label: '业务' }, { field: 'unallocated', label: '挂接', width: '84px' },
    { field: 'amount', label: '价税合计', align: 'right', width: '120px' },
  ] },
}
const months = computed(() => groupByMonth(tab.value === 'pays' ? payRows.value : tab.value === 'buys' ? buyRows.value : vatRows.value, (row) => row.date))

const selected = ref<{ doctype: RecordType; name: string } | null>(null)
const entry = ref<'purchase' | 'vat' | null>(null)
const newPayment = ref(false)
function open(doctype: RecordType, name: string) {
  newPayment.value = false
  selected.value = { doctype, name }
}
function refreshed() {
  window.location.reload()
}
</script>

<template>
  <!-- 名单读到再摆筛选栏：读着时的占位条很宽，会让筛选栏误当成放不下，把年份收起来。 -->
  <ReadBlock :reads="suppliers" label="供应商名单">
    <UiFilterBar label="供应商筛选">
      <template #lead><BusinessSearchField v-model="supplierSearch" placeholder="搜索供应商" @submit="chooseMatch" /></template>
      <Combobox trigger="button" @update:open="returnFocus" size="md" variant="outline" class="supplier-pick" :model-value="supplier || null" aria-label="切换供应商" placeholder="选一家供应商" empty-text="没有这家" @update:model-value="emit('select', String($event || ''), year)"
        :options="[...(supplier && !supplierChoices.some((row) => row.name === supplier) ? [{ value: supplier, label: profile?.doc?.supplier_name || '当前供应商' }] : []), ...supplierChoices.map((row) => ({ value: row.name, label: row.supplier_name }))]" />
      <Checkbox v-model="suppliers.showDormant" label="显示无交易与已归档" />
      <template #end><Select size="md" variant="outline" :options="periodOptions(years)" :model-value="String(year)" aria-label="年份" @update:model-value="emit('select', supplier, Number($event))" /></template>
    </UiFilterBar>
  </ReadBlock>
  <p v-if="!supplier" class="supplier-empty">选一家供应商，看它的款项、应付、历史采购和进项发票。</p>

  <ReadBlock v-if="!supplier" :reads="suppliers" label="供应商应付余额">
    <DataView v-if="suppliers.records" :spec="directorySpec" :rows="supplierChoices" :row-key="row => String(row.name)" compact>
      <template #cell-supplier_name="{ row }"><RouterLink :to="supplierLink(row.name)">{{ row.supplier_name }}</RouterLink>
        <Badge v-if="!row.active" variant="ghost">{{ row.disabled ? '已归档' : '近两年无交易' }}</Badge></template>
      <template #cell-balance="{ row }"><UiNumberOrigin :value="money(row.balance)" :label="row.supplier_name + '应付余额'"
        @open="openBalance(row.name, row.supplier_name, row.balance)" /></template>
    </DataView>
  </ReadBlock>

  <template v-if="profile && history && payables">
    <div class="supplier-head">
      <h2>{{ profile.doc?.supplier_name || supplier }}</h2>
      <Button v-if="pageWrite && profile.doc" variant="solid" size="md" @click="selected = null; newPayment = true">补付款</Button>
    </div>

    <UiStatRow>
      <div class="ui-stat">
        <span>预付</span>
        <ReadBlock :reads="payables.report" label="未分配付款"><b>{{ money(balance?.advance) }}</b></ReadBlock>
      </div>
      <div class="ui-stat">
        <span>{{ periodLabel(year) }}付款</span>
        <ReadBlock :reads="history.paid" label="期间付款合计"><b>{{ money(history.paid.data?.[0]?.total) }}</b></ReadBlock>
        <small>{{ history.paid.data?.[0]?.n ?? 0 }} 笔</small>
      </div>
      <div class="ui-stat">
        <span>未付</span>
        <ReadBlock :reads="payables.unpaid" label="未付金额"><b><UiNumberOrigin :value="payables.unpaid.data ? money(payables.unpaid.data[0]?.total || 0) : null" label="未付金额"
          @open="origin.open({ kind: 'open', doctype: 'Purchase Invoice', label: '未付采购单', filters: payables.filters, expected: Number(payables.unpaid.data?.[0]?.total || 0) })" /></b></ReadBlock>
        <small>{{ payables.unpaid.data?.[0]?.n ?? 0 }} 张采购应付单</small>
      </div>
      <!-- 净欠/多付原来挤在“未付”下面那行小字里（所有者 12-09：数字下面只放一个补充数），单列一格。 -->
      <div class="ui-stat">
        <span>{{ Number(balance?.outstanding || 0) < 0 ? '多付' : '净欠' }}</span>
        <ReadBlock :reads="payables.report" label="应付余额"><b><UiNumberOrigin :value="payables.report.data ? money(Math.abs(balance?.outstanding || 0)) : null" label="应付余额"
          @open="openBalance(supplier, profile.doc?.supplier_name || supplier, Number(balance?.outstanding || 0))" /></b></ReadBlock>
      </div>
      <div class="ui-stat">
        <span>{{ periodLabel(year) }}采购</span>
        <ReadBlock :reads="[history.purchaseTotals, history.receipts]" label="期间采购合计"><b>{{ money(yearPurchase) }}</b></ReadBlock>
        <small>{{ history.purchaseTotals.data?.[0]?.n ?? 0 }} 张采购应付单{{ currentReceipts.length ? ` · ${currentReceipts.length} 张收货单` : '' }}</small>
      </div>
      <div class="ui-stat">
        <span>收到进项发票</span>
        <ReadBlock :reads="history.vatTotals" label="期间进项发票合计"><b>{{ money(history.vatTotals.data?.[0]?.total) }}</b></ReadBlock>
        <small>{{ history.vatTotals.data?.[0]?.n ?? 0 }} 张</small>
      </div>
    </UiStatRow>

    <div class="supplier-controls supplier-tabs-row">
      <TabButtons :options="tabs" :model-value="tab" aria-label="分段" @update:model-value="tab = $event"><template #suffix="{ button }">{{ button.count }}</template></TabButtons>
      <Button v-if="tab === 'vat' && pageWrite" variant="outline" size="md" @click="entry = 'vat'">登记进项发票</Button>
    </div>

    <section v-if="tab === 'info'" class="supplier-section" aria-label="资料">
      <ReadBlock :reads="profileRead" label="供应商资料">
        <dl v-if="profile.doc" class="supplier-facts">
          <dt>全称</dt><dd>{{ profile.doc.supplier_name }}</dd>
          <dt>分组</dt><dd>{{ displayLedgerName(profile.doc.supplier_group || '—') }}</dd>
          <dt>国家</dt><dd>{{ profile.doc.country || '—' }}</dd>
          <dt>账期</dt><dd>{{ profile.doc.payment_terms || '—' }}</dd>
          <dt>税号</dt><dd>{{ profile.doc.tax_id || '—' }}</dd>
        </dl>
        <NativeDocEditPanel doctype="Supplier" :name="supplier" label="改供应商资料" @saved="profile?.reload(); suppliers.reload()" />
      </ReadBlock>
      <!-- 资料核对：挂在供应商上的存档原件（营业执照、合同、开票资料等，第 47 轮起由办公存档带过来）。 -->
      <ErpnextOriginals :key="supplier" doctype="Supplier" :name="supplier" label="资料核对（存档原件）" show-empty
        :source-prefix="SUPPLIER_HOME_CONFIG.archiveSourcePrefix" />
    </section>

    <section v-else class="supplier-section" :aria-label="tabs.find((item) => item.value === tab)?.label">
      <div v-if="tab === 'buys'" class="supplier-controls">
        <BusinessSearchField v-model="search" placeholder="按日期、品名搜采购" @submit="appliedSearch = search.trim()" />
        <Button v-if="pageWrite" variant="outline" size="md" @click="entry = 'purchase'">补采购</Button>
      </div>
      <ReadBlock :reads="tab === 'pays' ? history.payments : tab === 'due' ? [payables.bills, payables.settled] : tab === 'buys' ? [history.invoices, history.orders, history.receipts] : history.vats"
        :label="tab === 'pays' ? '付款记录' : tab === 'due' ? '未付采购应付单' : tab === 'buys' ? '历史采购' : '进项发票'">
        <DataView v-if="tab === 'due'" :spec="specs.due" :rows="dueRows" :row-key="(row) => String(row.key)" :row-clickable="() => true" compact
          empty-text="没有未付的采购应付单" @row-activate="open($event.doctype as RecordType, String($event.name))">
          <template #cell-date="{ row }">{{ shortDate(String(row.date)) }}</template>
          <template #cell-arrival="{ row }"><Badge v-if="row.arrival" :theme="row.arrival === '已到货' ? 'green' : 'amber'" variant="ghost">{{ row.arrival }}</Badge></template>
          <template #cell-amount="{ row }">{{ money2(row.amount) }}</template>
          <template #cell-outstanding="{ row }">{{ money2(row.outstanding) }}</template>
        </DataView>
        <MonthFoldList v-else :key="tab" :groups="months" :reference-year="year" :expand-all="tab === 'buys' && !!appliedSearch"
          :empty-text="tab === 'pays' ? '这一年没有付款记录' : tab === 'buys' ? '没有符合条件的采购记录' : '这一年没有进项发票'">
          <template #summary="{ group }">· {{ group.rows.length }} {{ tab === 'vat' ? '张' : '笔' }} · {{ money(sum(group.rows)) }}</template>
          <template #month="{ group }">
            <DataView :spec="specs[tab]" :rows="group.rows" :row-key="(row) => String(row.key)" :row-clickable="() => true" compact
              @row-activate="open($event.doctype as RecordType, String($event.name))">
              <template #cell-date="{ row }">{{ shortDate(row.date) }}</template>
              <template #cell-mode="{ row }"><span class="supplier-muted">{{ row.mode }}</span></template>
              <template #cell-arrival="{ row }"><Badge v-if="row.arrival" :theme="row.arrival === '已到货' ? 'green' : 'amber'" variant="ghost">{{ row.arrival }}</Badge></template>
              <template #cell-unallocated="{ row }">
                <Badge v-if="Number(row.unallocated)" theme="amber" variant="ghost">{{ tab === 'vat' ? '待挂接' : '预付' }} {{ money(Number(row.unallocated)) }}</Badge>
                <Badge v-else theme="green" variant="ghost">{{ tab === 'vat' ? '已挂接' : '已挂完' }}</Badge>
              </template>
              <template #cell-amount="{ row }">{{ row.amount == null ? '未开采购应付单' : money2(row.amount) }}</template>
              <template #cell-outstanding="{ row }">{{ Number(row.outstanding) ? money2(row.outstanding) : '' }}</template>
            </DataView>
          </template>
        </MonthFoldList>
        <Button v-if="tab === 'pays' && history.payments.hasNextPage" variant="outline" size="md" :disabled="history.payments.loading" @click="history.payments.next()">读取更多付款</Button>
        <Button v-if="tab === 'due' && payables.bills.hasNextPage" variant="outline" size="md" :disabled="payables.bills.loading" @click="payables.bills.next()">读取更多未付单据</Button>
        <Button v-if="tab === 'buys' && (history.invoices.hasNextPage || history.orders.hasNextPage)" variant="outline" size="md" :disabled="history.invoices.loading || history.orders.loading"
          @click="history.invoices.hasNextPage && history.invoices.next(); history.orders.hasNextPage && history.orders.next()">读取更多采购</Button>
        <Button v-if="tab === 'vat' && history.vats.hasNextPage" variant="outline" size="md" :disabled="history.vats.loading" @click="history.vats.next()">读取更多发票</Button>
      </ReadBlock>
    </section>

    <UiDetailPanel v-if="entry" open :title="entry === 'vat' ? '登记进项发票' : '补采购'" @close="entry = null">
      <VatDocumentForm direction="进项" v-if="entry === 'vat'" :supplier="supplier" @close="entry = null" @saved="refreshed" />
      <PurchaseLineForm v-else :supplier="supplier" @close="entry = null" @saved="refreshed" />
    </UiDetailPanel>
    <SupplierRecordDrawer v-if="selected || newPayment" :key="JSON.stringify([selected, newPayment])"
      :supplier="supplier" :supplier-name="profile.doc?.supplier_name || '供应商'" :record="selected" @open="open"
      @close="selected = null; newPayment = false" @saved="refreshed" />
  </template>
  <NumberOriginDrawer :origin="origin" @close="origin.close()" />
</template>

<style scoped>
.supplier-controls { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2) var(--ds-space-3); }
/* 公司名常有十几个字，这一个下拉放宽到二十字。 */
:deep(.supplier-pick.supplier-pick) { max-width: 20em; }
.supplier-tabs-row { justify-content: space-between; }
.supplier-empty { margin: 0; padding: var(--ds-space-8) 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); text-align: center; }
.supplier-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: var(--ds-space-3); }
.supplier-head h2 { margin: 0; font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); }
.supplier-section { display: grid; gap: var(--ds-space-3); min-width: 0; border-top: 1px solid var(--ds-line); padding-top: var(--ds-space-3); font-size: var(--ds-fs-caption); }
.supplier-section a { color: var(--ds-link); }
.supplier-facts { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-4); max-width: 520px; margin: 0 0 var(--ds-space-3); }
.supplier-facts dt { color: var(--ds-muted); }
.supplier-facts dd { margin: 0; overflow-wrap: anywhere; }
.supplier-muted { color: var(--ds-muted); }
</style>
