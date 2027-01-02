<script setup lang="ts">
// 手机“经营”：销售、采购、库存三段。
// 销售＝这个月卖了多少和回款 → 近 12 个月各月 → 销售流水（同批归并，点开销售单卡）→ 要发的货（到期没发、还没发完，点开逐行看、再进订单卡）；
// 采购＝近 12 个月采购、付款、还没付的 → 采购流水（点开采购单卡）；库存＝企业登记的每一类库存的在库合计和前几行。
// 读法和单据卡都是电脑版同一份（销售合计、销售流水、未结订单、采购流水、库存页），页面只挑数。
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import MobilePage from '@/components/mobile/MobilePage.vue'
import MobilePageHead from '@/components/mobile/MobilePageHead.vue'
import MobilePager from '@/components/mobile/MobilePager.vue'
import MobileRow from '@/components/mobile/MobileRow.vue'
import MobileSection from '@/components/mobile/MobileSection.vue'
import MobileStats from '@/components/mobile/MobileStats.vue'
import MobileSheet from '@/components/mobile/MobileSheet.vue'
import MobileStockBlock from '@/components/mobile/MobileStockBlock.vue'
import SalesCustomerDetail from '@/components/sales/SalesCustomerDetail.vue'
import SalesDocumentDetail from '@/erpnext/SalesDocumentDetail.vue'
import ProcurementDetail from '@/views/ProcurementDetail.vue'
import { monthDay, useMobileReads, wan, wanText } from '@/components/mobile/mobileRead'
import { monthRange } from '@/erpnext/sales'
import { ledgerMonths, rollingYear, siteToday, useScopedRead, yearRange } from '@/erpnext/documents'
import { lineSummary } from '@/erpnext/lineDetails'
import type { RecordLink } from '@/erpnext/customerSales'
import { salesBatches, type SalesBatch } from '@/erpnext/salesBatches'
import { salesOrderLines, useDueOrders, useOpenPlanOrderHeads, itemLabel, salesDocLabel, useOpenPlanOrders, netSales, useSalesActivityTotals, useSalesDocuments, type SalesDocType, type SalesOrderLine } from '@/erpnext/sales'
import { completeRead, periodReceipts, purchaseBrief, useUnallocatedPayments, usePurchases, useProcurementTotals, useUnpaidTotals, purchaseFlow as purchaseLines, purchaseSummary, purchasePayment, useUnbilledReceipts, type PurchaseSource } from '@/erpnext/procurement'
import { Badge, Button, TabButtons, useList } from 'frappe-ui'
import { authEpoch, hasPermission } from '@/stores/auth'
import { erpnextBoot } from '@/erpnext/session'
import { openErpDocument } from '@/erpnext/documentCard'
import { nativeStockStateText, useNativeStock } from '@/erpnext/nativeStock'
import { canDirectIntake } from '@/erpnext/directIntake'
import DirectIntakePanel from '@/components/intake/DirectIntakePanel.vue'
import { hasProductionProfile } from '@/erpnext/production'
import { inventoryPages } from '@/erpnext/inventoryProfile'
import { formatDecimalMoney as money, sumAmount, fmtNumber, sayCurrency, sayUom } from '@/utils/salesDisplay'
import NumberOriginStatement from '@/components/ui/NumberOriginStatement.vue'
import { originWarehouseLabel, useFinancialNumberOrigin } from '@/erpnext/numberOrigin'

const route = useRoute()
const router = useRouter()
const canSales = computed(() => hasPermission('sales.read'))
const canPurchase = computed(() => hasPermission('procurement.read'))
const canStock = computed(() => hasPermission('inventory.read'))
const visibleSegs = computed(() => [
  ...(canSales.value ? [{ value: 'sales', label: '销售' }] : []),
  ...(canPurchase.value ? [{ value: 'purchase', label: '采购' }] : []),
  ...(canStock.value ? [{ value: 'stock', label: '库存' }] : []),
])
const seg = computed(() => (visibleSegs.value.find((item) => item.value === route.query.seg)?.value || visibleSegs.value[0]?.value || ''))
function choose(key: string) { void router.replace({ query: { ...route.query, seg: key } }) }

const today = computed(() => siteToday())
const sales = useScopedRead(() => (canSales.value ? today.value : ''), () => (canSales.value ? useSalesActivityTotals(rollingYear) : null))
// 销售流水：近 12 个月的销售单（和电脑销售页近期动态同一读法），同客户同日同来源的多块按同批归并成一行。
const flowDates = computed(() => yearRange(rollingYear))
const saleFlow = useScopedRead(() => (canSales.value ? flowDates.value.join(',') : ''), () => (canSales.value ? completeRead(useSalesDocuments('Sales Invoice', flowDates.value)) : null))
// 首屏只读到期订单、未结总数和两个客户名，打开全部订单时再读明细。
const orderSheet = ref<'due' | 'open' | ''>('')
const openRead = useScopedRead(() => (canSales.value ? today.value : ''), () => (canSales.value ? useOpenPlanOrderHeads() : null))
const details = useScopedRead(() => (canSales.value && orderSheet.value === 'open' ? today.value : ''), () => (canSales.value && orderSheet.value === 'open' ? useOpenPlanOrders() : null))
const due = useScopedRead(() => (canSales.value ? today.value : ''), () => (canSales.value ? useDueOrders() : null))
const purchases = useScopedRead(() => (canPurchase.value ? `${today.value}:p` : ''), () => (canPurchase.value ? [...useProcurementTotals(rollingYear, '', 'purchases'), useUnpaidTotals('')] : null))
const unallocated = useScopedRead(() => canPurchase.value ? 'payments' : '', () => canPurchase.value ? useUnallocatedPayments('') : null)
const payments = useScopedRead(() => (canPurchase.value ? `${today.value}:pay` : ''), () => (canPurchase.value ? useProcurementTotals(rollingYear, '', 'payments') : null))
// 采购流水：近 12 个月的采购单和还没开应付的采购订单（和电脑采购页同一读法）。
const purchaseFlow = useScopedRead(() => (canPurchase.value ? today.value : ''), () => (canPurchase.value ? {
  receipts: useUnbilledReceipts(rollingYear, ''),
  invoices: completeRead(usePurchases(rollingYear, '', 'Purchase Invoice')),
  orders: completeRead(usePurchases(rollingYear, '', 'Purchase Order')),
} : null))
// 没有企业库存页（通用商贸站）：读 ERPNext 自带库存余额，和电脑库存页同一份读法与四态（未开账、没权限、没读到、真有账）。
const fallback = computed(() => canStock.value && seg.value === 'stock' && !inventoryPages.value.length && erpnextBoot.value?.default_company)
const company = useScopedRead(() => fallback.value || '', () => fallback.value ? useList<{ default_currency: string }>({
  doctype: 'Company', fields: ['default_currency'], filters: { name: fallback.value }, limit: 1,
  cacheKey: ['mobile-stock-company', location.host, authEpoch.value, erpnextBoot.value?.user, fallback.value],
}) : null)
const currency = computed(() => (fallback.value && company.value?.data?.[0]?.default_currency) || '')
const nativeStock = useNativeStock('balance', () => ({ from: `${today.value.slice(0, 4)}-01-01`, to: today.value }), () => Boolean(fallback.value))
const stockRows = computed(() => nativeStock.balanceRows.value.filter((row) => Number(row.bal_qty) !== 0 || Number(row.bal_val) !== 0))
const intakeOpen = ref(false)
const stockBlocks = ref<InstanceType<typeof MobileStockBlock>[]>([])
const { readAll, readAt, readFailed, reading } = useMobileReads(() => {
  const resources: Record<string, any[]> = {}
  if (canStock.value) {
    resources['Item|Item Group|Warehouse|Bin|Batch|Stock Entry|Stock Reconciliation|Delivery Note|Purchase Receipt|Sales Invoice'] =
      [...stockBlocks.value.flatMap(block => block.stockReads), company.value, ...(fallback.value ? [nativeStock.handle] : [])]
  }
  if (canSales.value) {
    resources['Sales Invoice'] = [sales.value?.monthSales, sales.value?.months, sales.value?.totals, saleFlow.value]
    resources['Sales Order|Delivery Note'] = [openRead.value, details.value, due.value]
  }
  const paymentReads = [
    ...(canSales.value ? [sales.value?.monthPaid] : []),
    ...(canPurchase.value ? [...(payments.value || []), unallocated.value] : []),
  ]
  if (paymentReads.length) resources['Payment Entry'] = paymentReads
  if (canPurchase.value) {
    resources['Purchase Invoice|Purchase Order|Purchase Receipt'] = [
      ...(purchases.value || []),
      purchaseFlow.value?.invoices,
      purchaseFlow.value?.orders, purchaseFlow.value?.receipts,
    ]
  }
  return resources
})

// ---- 销售 ----
// 净销售（已减退货），所有者 12-19「全站统一按净销售（已减退货）显示」；各月柱子同口径。
const month = computed(() => netSales(sales.value?.monthSales.data))
const paid = computed(() => sales.value?.monthPaid.data?.[0])
const bars = computed(() => {
  const byMonth = new Map((sales.value?.months.data || []).map((row) => [Number(row.m), Number(row.total || 0)]))
  const values = ledgerMonths(rollingYear).map(({ value: key, month: m }) => ({ key, m, value: byMonth.get(m) || 0 }))
  const max = Math.max(1, ...values.map(bar => bar.value))
  return values.map(bar => ({ ...bar, height: (bar.value / max) * 100, current: bar.key === today.value.slice(0, 7) }))
})
const yearTotal = computed(() => bars.value.reduce((sum, bar) => sum + bar.value, 0))

// 本月销售、回款、各月和期间合计都能点：从底下升起这个数的来源，逐笔翻到最后一笔（审计 P2-8）；柱子本身只作图示。
const origin = useFinancialNumberOrigin()
const originOpen = computed({ get: () => origin.isOpen, set: (value) => { if (!value) origin.close() } })
function openMonthSales() {
  const data = sales.value
  if (!data || !month.value.n) return
  void origin.open({ kind: 'sum', doctype: 'Sales Invoice', label: `${data.end.slice(0, 7)} 销售`, expected: month.value.total,
    filters: data.monthFilters })
}
function openMonthPaid() {
  const data = sales.value
  if (!data || !paid.value?.n) return
  void origin.open({ kind: 'sum', doctype: 'Payment Entry', label: `${data.end.slice(0, 7)} 回款`, expected: Number(paid.value.total || 0),
    filters: data.receiptFilters })
}
function openBar(m?: number) {
  const data = sales.value
  if (!data) return
  if (m == null) {
    void origin.open({ kind: 'sum', doctype: 'Sales Invoice', label: `近 12 个月销售`, expected: yearTotal.value, filters: data.saleFilters })
    return
  }
  const bar = bars.value.find(item => item.m === m)
  if (!bar) return
  const [from, last] = monthRange(bar.key)
  const to = last < data.end ? last : data.end
  void origin.open({ kind: 'sum', doctype: 'Sales Invoice', label: `${bar.key} 销售`, expected: bar.value,
    filters: { ...data.saleFilters, posting_date: ['between', [from, to]] } })
}
const saleRows = computed(() => salesBatches(saleFlow.value?.data || []).map((batch) => ({
  key: batch.name, batch, customer: batch.customer_name || batch.customer, date: batch.posting_date,
  goods: lineSummary(batch.items || []), amount: Number(batch.grand_total || 0),
  label: batch.is_return ? '退货' : batch.members ? `同批 ${batch.members.length} 张` : '',
})))
// 订单逐行：统一消费 sales.ts 通用交货批次行投影。
const dueLines = computed(() => salesOrderLines(due.value?.data || [], 'due')
  .sort((a, b) => a.due.localeCompare(b.due)))
const openLines = computed(() => salesOrderLines(details.value?.data || [], ['due', 'scheduled'])
  .sort((a, b) => (a.due || '9999-99-99').localeCompare(b.due || '9999-99-99')))
const orderSheetOpen = computed({ get: () => Boolean(orderSheet.value), set: (value) => { if (!value) orderSheet.value = '' } })
const sheetLines = computed<SalesOrderLine[]>(() => orderSheet.value === 'due' ? dueLines.value : orderSheet.value === 'open' ? openLines.value : [])
const qtyText = (value: number, uom?: string) => `${fmtNumber(value, 3)} ${sayUom(uom)}`.trim()

// 点一笔：同批的先列同批各张，再进单据卡；卡里的关联单同一层切换，“返回上一张”回到先前那张。
type Card = { kind: 'sale'; doctype: SalesDocType; name: string }
  | { kind: 'order'; name: string; customer: string; customerName?: string; itemName?: string; itemIndex?: number }
  | { kind: 'purchase'; doctype: PurchaseSource; name: string }
  | { kind: 'batch'; batch: SalesBatch }
const card = ref<Card | null>(null)
const trail = ref<Card[]>([])
const cardOpen = computed({ get: () => Boolean(card.value), set: (value) => { if (!value) back() } })
function show(next: Card) {
  if (card.value) trail.value.push(card.value)
  card.value = next
}
function back() { card.value = trail.value.pop() || null }
function openSale(batch: SalesBatch) {
  orderSheet.value = ''
  show(batch.members ? { kind: 'batch', batch } : { kind: 'sale', doctype: 'Sales Invoice', name: batch.name })
}
function openLinked(record: RecordLink) {
  if (record.doctype === 'Sales Order') {
    show({
      kind: 'order',
      name: record.name,
      customer: card.value?.kind === 'order' ? card.value.customer : '',
      customerName: card.value?.kind === 'order' ? card.value.customerName : undefined,
      itemName: record.itemName,
      itemIndex: record.itemIndex,
    })
  } else {
    show({ kind: 'sale', doctype: record.doctype as SalesDocType, name: record.name })
  }
}
function openOrder(line: SalesOrderLine) {
  show({
    kind: 'order',
    name: line.order.name,
    customer: line.order.customer,
    customerName: line.order.customer_name || line.order.customer,
    itemName: line.item.name || undefined,
    itemIndex: line.index,
  })
}
const cardTitle = computed(() => {
  const current = card.value
  if (!current) return ''
  if (current.kind === 'batch') return `${current.batch.customer_name || current.batch.customer} 同批销售`
  if (current.kind === 'order') return '销售订单'
  if (current.kind === 'purchase') return current.doctype === 'Purchase Order' ? '采购订单' : current.doctype === 'Purchase Receipt' ? '采购收货单' : '采购单'
  return salesDocLabel[current.doctype]
})

// ---- 采购 ----
const purchaseTotals = computed(() => {
  const invoices = purchases.value?.[0]?.data?.[0], receipts = purchaseFlow.value?.receipts
  return invoices && receipts?.data ? purchaseSummary(invoices, periodReceipts(receipts.data, rollingYear)) : null
})
const unbilledOrders = computed(() => purchases.value?.[1]?.data?.[0])
const unpaidTotals = computed(() => purchases.value?.[2]?.data?.[0])
const paymentTotals = computed(() => payments.value?.[0]?.data?.[0])
const purchaseRows = computed(() => {
  const flow = purchaseFlow.value
  return purchaseLines(flow?.invoices.data || [], flow?.orders.data || [], flow?.receipts.data || []).map(({ doc, type, key, date, amount }) => {
    return { key, doctype: type, name: doc.name, supplier: doc.supplier_name || doc.supplier, date,
      goods: purchaseBrief(doc), amount,
      label: doc.is_return ? '退给供应方' : type === 'Purchase Order' ? '订单' : type === 'Purchase Receipt' ? '收货未开应付' : purchasePayment(doc) }
  })
})
</script>

<template>
  <MobilePage>
    <MobilePageHead title="经营" :read-at="readAt" :read-failed="readFailed" :reading="reading" @refresh="readAll" />
    <TabButtons fluid v-if="visibleSegs.length > 1" class="m-segs" :options="visibleSegs" :model-value="seg" @update:model-value="choose" />

    <template v-if="seg === 'sales' && canSales">
      <ReadBlock :reads="[sales?.monthSales || {}, sales?.monthPaid || {}]" label="这个月的销售" reserve="110px">
        <div class="m-big">
          <span>本月销售</span>
          <button :disabled="!month.n" type="button" class="m-big__num" :aria-label="`这个月卖了 ${wanText(month.total)}，看来源`" @click="openMonthSales">
            <b>{{ wan(month.total).value }}<small>{{ wan(month.total).unit }}</small></b>
          </button>
          <em v-if="sales?.months.data">上月销售 {{ wanText(bars[bars.length - 2]?.value || 0) }}</em>
          <em><template v-if="month.n">{{ month.n }} 笔　</template><button v-if="paid?.n" type="button" class="m-big__link" @click="openMonthPaid">{{ '回款 ' + wanText(paid.total) + '（' + paid.n + ' 笔）' }}</button><template v-else>暂无回款</template></em>
        </div>
      </ReadBlock>

      <MobileSection v-if="(sales?.months.loading && !sales?.months.data) || sales?.months.data?.length || sales?.months.error" label="近 12 个月各月">
        <ReadBlock :reads="sales?.months || {}" label="各月销售" reserve="122px">
          <button type="button" class="m-big__link m-bars-total" :aria-label="`近 12 个月合计 ${wanText(yearTotal)}，看来源`" @click="openBar()">合计 {{ wanText(yearTotal) }}</button>
          <div class="m-bars" aria-hidden="true">
            <div v-for="bar in bars" :key="bar.m" :class="{ 'm-bars--cur': bar.current }"><i :style="{ height: `${bar.height}%`, '--j': bar.m }"></i></div>
          </div>
          <div class="m-bars-x">
            <button v-for="bar in bars" :key="bar.m" type="button" :class="{ 'm-bars--cur': bar.current }"
              :aria-label="`${bar.key} 销售 ${wanText(bar.value)}，看来源`" @click="openBar(bar.m)">{{ bar.m }}</button>
          </div>
        </ReadBlock>
      </MobileSection>

      <MobileSection title="销售流水">
        <ReadBlock :reads="saleFlow || {}" label="销售流水" reserve="128px">
          <p v-if="!saleRows.length" class="m-mute">近 12 个月没有销售单</p>
          <MobilePager :items="saleRows" :page-size="8" v-slot="{ rows }">
            <MobileRow v-for="row in rows" :key="row.key" :title="row.customer" :sub="[monthDay(row.date), row.goods].filter(Boolean).join(' · ')"
              :right="money(row.amount)" :right-sub="row.label" clickable @select="openSale(row.batch)" />
          </MobilePager>
        </ReadBlock>
      </MobileSection>

      <MobileSection v-if="hasProductionProfile() || openRead?.count || dueLines.length || due?.error || openRead?.error" title="要发的货">
        <ReadBlock :reads="[openRead || {}, due || {}]" label="订单">
          <MobileRow title="到期没发" :sub="dueLines.slice(0, 2).map((line) => `${line.order.customer_name || line.order.customer} 交期 ${monthDay(line.due, line.order.transaction_date)}`).join('；')" clickable @select="orderSheet = 'due'">
            <template #right><Badge v-if="dueLines.length" theme="amber">{{ dueLines.length }} 批</Badge><span v-else>0</span></template>
          </MobileRow>
          <MobileRow title="还没发完的订单" :sub="(openRead?.data || []).map((order) => order.customer_name || order.customer).join('、')" :right="`${openRead?.count || 0} 单`" clickable @select="orderSheet = 'open'" />
        </ReadBlock>
      </MobileSection>
    </template>

    <template v-else-if="seg === 'purchase' && canPurchase">
      <ReadBlock :reads="[...(purchases || []), ...(payments || []), unallocated || {}, purchaseFlow?.receipts || {}]" label="近 12 个月的采购" reserve="150px">
        <p v-if="!purchaseTotals" class="m-mute">正在核对采购</p>
        <p v-else-if="!hasProductionProfile() && !purchaseTotals?.n && !paymentTotals?.n && !unbilledOrders?.n && !unpaidTotals?.n && !unallocated?.data?.length" class="m-mute">近 12 个月还没有采购和付款</p>
        <template v-else>
        <MobileStats :stats="[
          { label: '近 12 个月采购', ...wan(purchaseTotals?.total), note: `${purchaseTotals?.n || 0} 笔` },
          { label: '近 12 个月付款', ...wan(paymentTotals?.total), note: `${paymentTotals?.n || 0} 笔` },
        ]" />
        <MobileRow title="还没付的" :right="wanText(unpaidTotals?.total)" />
        <MobileRow title="付了还没挂到采购上的" :right="wanText(sumAmount((unallocated?.data || []).map(row => row.unallocated_amount)))" />
        <MobileRow title="还没开应付单的订单" :right="`${unbilledOrders?.n || 0} 张`" :right-sub="wanText(unbilledOrders?.total)" />
        </template>
      </ReadBlock>
      <MobileSection title="采购流水">
        <ReadBlock :reads="[purchaseFlow?.invoices || {}, purchaseFlow?.orders || {}, purchaseFlow?.receipts || {}]" label="采购流水" reserve="128px">
          <p v-if="!purchaseRows.length" class="m-mute">近 12 个月还没有采购</p>
          <MobilePager :items="purchaseRows" :page-size="8" v-slot="{ rows }">
            <MobileRow v-for="row in rows" :key="row.key" :title="row.supplier" :sub="[monthDay(row.date), row.goods].filter(Boolean).join(' · ')"
              :right="money(row.amount)" :right-sub="row.label" clickable @select="show({ kind: 'purchase', doctype: row.doctype, name: row.name })" />
          </MobilePager>
        </ReadBlock>
      </MobileSection>
    </template>

    <template v-else-if="seg === 'stock' && canStock">
      <MobileSection v-if="!inventoryPages.length" label="库存结存" :aside="today">
        <p v-if="!fallback" class="m-mute">尚未设置公司</p>
        <ReadBlock v-else :reads="nativeStock.readState.value" label="库存结存">
          <div v-if="nativeStock.state.value !== 'ok'" class="m-stock-state" role="status">
            <p class="m-mute">{{ nativeStockStateText(nativeStock.state.value, 'balance') }}</p>
            <Button v-if="nativeStock.state.value === 'failed'" variant="outline" size="md" @click="nativeStock.refresh()">再读一次</Button>
            <Button v-if="nativeStock.state.value === 'unopened' && canDirectIntake" variant="solid" size="md" @click="intakeOpen = true">投一张送货单</Button>
          </div>
          <MobilePager v-else :items="stockRows" v-slot="{ rows }">
            <MobileRow v-for="row in rows" :key="JSON.stringify([row.item_code, row.warehouse])"
              :title="row.item_name || row.item_code" :sub="originWarehouseLabel(row.warehouse || '')"
              :right="fmtNumber(Number(row.bal_qty), 6) + ' ' + sayUom(row.stock_uom)"
              :right-sub="currency ? money(Number(row.bal_val)) + ' ' + sayCurrency(currency) : ''" wrap clickable @select="openErpDocument('Item', row.item_code)" />
          </MobilePager>
        </ReadBlock>
      </MobileSection>
      <MobileStockBlock v-for="page in inventoryPages" ref="stockBlocks" :key="page.key" :page="page" />
    </template>

    <MobileSheet v-model:open="originOpen" title="数字来源" :subtitle="origin.target?.label">
      <NumberOriginStatement :statement="origin.statement" :loading="origin.loading" :error="origin.error" :reload="origin.reload"
        :more="origin.more" :more-loading="origin.moreLoading" :more-error="origin.moreError" inline />
    </MobileSheet>

    <MobileSheet v-if="canDirectIntake" v-model:open="intakeOpen" title="投一张">
      <DirectIntakePanel mobile />
    </MobileSheet>

    <MobileSheet v-model:open="orderSheetOpen" :title="orderSheet === 'due' ? `到期没发 ${dueLines.length} 批` : `还没发完的订单 ${openRead?.count || 0} 单`">
      <ReadBlock :reads="(orderSheet === 'due' ? due : details) || { loading: true }" label="订单明细">
        <p v-if="!sheetLines.length" class="m-mute">{{ orderSheet === 'due' ? '没有到期没发的' : '订单都发完了' }}</p>
        <MobilePager :items="sheetLines" :page-size="8" v-slot="{ rows }">
          <MobileRow v-for="line in rows" :key="line.key" :title="line.order.customer_name || line.order.customer"
            :sub="[itemLabel(line.item), line.order.po_no ? `订单号 ${line.order.po_no}` : '', line.due ? `交期 ${monthDay(line.due, line.order.transaction_date)}` : '交期未定'].filter(Boolean).join(' · ')"
            :right="`还剩 ${qtyText(line.remaining, line.item.uom)}`"
            :right-sub="`计划 ${qtyText(line.planned, line.item.uom)} · 已发 ${qtyText(line.shipped, line.item.uom)}`"
            wrap clickable @select="openOrder(line)" />
        </MobilePager>
      </ReadBlock>
    </MobileSheet>

    <MobileSheet v-model:open="cardOpen" :depth="trail.length" :title="cardTitle" :subtitle="card?.kind === 'order' ? card.customerName : undefined">
      <Button v-if="trail.length || orderSheet" variant="ghost" size="xs" @click="back">返回上一张</Button>
      <template v-if="card?.kind === 'batch'">
        <MobileRow v-for="member in card.batch.members || []" :key="member.name" :title="lineSummary(member.items || [])" :sub="monthDay(member.posting_date)"
          :right="money(Number(member.grand_total || 0))" clickable @select="show({ kind: 'sale', doctype: 'Sales Invoice', name: member.name })" />
      </template>
      <SalesDocumentDetail v-else-if="card?.kind === 'sale'" :key="`${card.doctype}:${card.name}`" :doctype="card.doctype" :name="card.name"
        @open="(doctype, name) => show({ kind: 'sale', doctype, name })" @saved="readAll" />
      <SalesCustomerDetail v-else-if="card?.kind === 'order'"
        :key="`order:${card.name}:${card.itemName ?? card.itemIndex ?? ''}`"
        :record="{ doctype: 'Sales Order', name: card.name, itemName: card.itemName, itemIndex: card.itemIndex }"
        :customer="card.customer"
        @open="openLinked" @saved="readAll" @close="cardOpen = false" />
      <ProcurementDetail v-else-if="card?.kind === 'purchase'" :key="`${card.doctype}:${card.name}`" :doctype="card.doctype" :name="card.name" @saved="readAll" />
    </MobileSheet>
  </MobilePage>
</template>

<style scoped>
.m-segs.m-segs { display: flex; align-self: stretch; }
.m-big { padding: 18px; background: var(--ds-card); border-radius: var(--ds-radius-card); box-shadow: var(--m-card-shadow); display: flex; flex-direction: column; gap: 2px; }
.m-big span { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-big b { font-size: var(--ds-fs-stat); font-weight: var(--ds-weight-strong); line-height: 1.15; letter-spacing: -0.02em; }
.m-big b small { margin-left: 4px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-regular); letter-spacing: 0; }
.m-big em { color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-style: normal; }
.m-bars { display: flex; align-items: flex-end; gap: 6px; height: 96px; padding-top: 4px; border-bottom: 1px solid var(--ds-line); }
.m-bars div { display: flex; flex: 1; align-items: flex-end; height: 100%; min-width: 0; }
.m-bars i { width: 100%; border-radius: 3px 3px 0 0; background: var(--ds-line-strong); transform-origin: 50% 100%; animation: m-up var(--ds-motion-count) var(--ds-ease-out) both; animation-delay: calc(var(--j) * 30ms); }
.m-bars .m-bars--cur i { background: var(--m-blue); }
@keyframes m-up { from { transform: scaleY(0); } }
.m-bars-x { display: flex; gap: 6px; padding-top: 4px; }
.m-bars-x button { flex: 1; min-width: 0; min-height: 44px; margin-top: -4px; padding: 0; border: 0; background: none; color: var(--ds-muted); font: inherit; font-size: var(--ds-fs-tag); text-align: center; cursor: pointer; -webkit-tap-highlight-color: transparent; }
.m-bars-x button:focus-visible, .m-big__num:focus-visible, .m-big__link:focus-visible { outline: 2px solid var(--m-blue); outline-offset: 2px; border-radius: 6px; }
.m-big__num { align-self: flex-start; padding: 0; border: 0; background: none; color: inherit; font: inherit; text-align: left; cursor: pointer; }
.m-big__link { padding: 0; border: 0; background: none; color: var(--ds-link); font: inherit; cursor: pointer; }
.m-bars-total { display: block; min-height: 32px; margin-left: auto; font-size: var(--ds-fs-caption); }
.m-bars-x .m-bars--cur { color: var(--ds-text); font-weight: var(--ds-weight-medium); }
.m-mute { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-stock-state { display: grid; justify-items: start; gap: var(--ds-space-3); padding: 14px 16px; background: var(--ds-card); border-radius: var(--ds-radius-card); box-shadow: var(--m-card-shadow); }
@media (prefers-reduced-motion: reduce) { .m-bars i { animation: none; } }
</style>
