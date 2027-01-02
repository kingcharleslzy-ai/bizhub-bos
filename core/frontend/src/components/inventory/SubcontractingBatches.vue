<script setup lang="ts">
import { erpnextBoot } from '@/erpnext/session'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import UiFold from '@/components/ui/UiFold.vue'
import { computed } from 'vue'
import { Badge, useList } from 'frappe-ui'
import { completeRead } from '@/erpnext/procurement'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { rollingYear, sayDay, yearRange } from '@/erpnext/documents'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'
import { useErpTranslations } from '@/erpnext/inventory'

const props = defineProps<{ warehouses: string[]; date: string; item?: string; title: string; summary?: boolean }>()
interface Order {
  name: string
  supplier_name: string
  status: string
  transaction_date: string
  per_received: number
  items: { item_code: string; item_name: string; qty: number; received_qty: number; stock_uom: string }[]
  supplied_items: { rm_item_code: string; stock_uom: string; supplied_qty: number; returned_qty: number }[]
}

// 列明细与汇总共用同一批。期间之前只补未结单，单件履历仍取截至指定日的所有批次。
const start = yearRange(rollingYear, props.date)[0]
const finished = ['Closed', 'Completed']
function batches(earlier: boolean) {
  const company = erpnextBoot.value?.default_company || ''
  return completeRead(useList<Order>({
    doctype: 'Subcontracting Order',
    fields: ['name', 'supplier_name', 'status', 'transaction_date', 'per_received',
      { items: ['item_code', 'item_name', 'qty', 'received_qty', 'stock_uom'] },
      { supplied_items: ['rm_item_code', 'stock_uom', 'supplied_qty', 'returned_qty'] }],
    filters: {
      company, supplier_warehouse: ['in', props.warehouses], docstatus: 1,
      transaction_date: earlier ? ['<', start] : props.summary ? ['between', [start, props.date]] : ['<=', props.date],
      ...(earlier ? { status: ['not in', finished], per_received: ['<', 100] } : {}),
    } as never,
    orderBy: 'transaction_date desc, name desc', limit: 500,
    cacheKey: ['desktop-inventory-subcontracting-orders', company, props.warehouses.join(), props.date, !!props.summary, earlier],
  }))
}
const orders = props.summary ? [batches(false), batches(true)] : [batches(false)]
const received = (order: Order) => Number(order.per_received) >= 100
const closed = (order: Order) => finished.includes(order.status)
const rows = computed(() => orders.flatMap(read => read.data || [])
  .filter((order) => !props.item
  || order.items?.some((row) => row.item_code === props.item)
  || order.supplied_items?.some((row) => row.rm_item_code === props.item)))
const openCount = computed(() => rows.value.filter(order => !closed(order) && !received(order)).length)
const returned = (order: Order) => (order.items || []).filter((row) => !props.item || row.item_code === props.item)
const quantityText = (rows: { unit: string; qty: number }[]) => {
  const totals = new Map<string, number>()
  for (const row of rows) totals.set(row.unit, (totals.get(row.unit) || 0) + Number(row.qty || 0))
  return [...totals].filter(([, qty]) => qty).map(([unit, qty]) => `${fmtNumber(qty, 2)} ${sayUom(unit)}`).join('、') || '—'
}
const suppliedText = computed(() => quantityText(rows.value.flatMap((order) =>
  (order.supplied_items || []).map((row) => ({ unit: row.stock_uom, qty: row.supplied_qty })),
)))
const finishedText = computed(() => quantityText(rows.value.flatMap((order) =>
  (order.items || []).map((row) => ({ unit: row.stock_uom, qty: row.received_qty })),
)))
const returnedText = computed(() => quantityText(rows.value.flatMap((order) =>
  (order.supplied_items || []).map((row) => ({ unit: row.stock_uom, qty: row.returned_qty })),
)))
const t = useErpTranslations(() => rows.value.map((row) => row.status), JSON.stringify([props.warehouses, props.date, props.item]))
</script>

<template>
  <section class="sub-batches">
    <h4 class="sub-title">{{ title }}</h4>
    <ReadBlock :reads="orders" label="委外订单">
      <p v-if="summary" class="sub-summary">
        <span>待收齐 {{ openCount }} 批</span>
        <span>近 12 个月及未收齐 {{ rows.length }} 批</span>
        <span>已收齐或关闭 {{ rows.length - openCount }} 批</span>
        <span>已发 {{ suppliedText }}</span>
        <span>收回成品 {{ finishedText }}</span>
        <span>退回原料 {{ returnedText }}</span>
      </p>
      <p v-if="!rows.length" class="sub-muted">没有对应的委外订单。</p>
      <UiFold v-else class="sub-details">
        <template #title>查看外发与回收明细（{{ rows.length }} 批）</template>
        <ul class="sub-list">
          <li v-for="order in rows" :key="order.name" class="sub-row">
            <p class="sub-head">
              <span class="sub-date">{{ sayDay(order.transaction_date) }}</span>
              <NativeDocEditPanel view doctype="Subcontracting Order" :name="order.name"
                :label="(order.supplier_name || '加工方') + ' · 打开委外订单'" @saved="orders.forEach(read => read.reload())" />
              <Badge :theme="received(order) ? 'green' : closed(order) ? 'gray' : 'blue'">{{ received(order) ? '已收齐' : t(order.status) }}</Badge>
            </p>
            <p class="sub-meta">
              已发 {{ quantityText((order.supplied_items || []).map((row) => ({ unit: row.stock_uom, qty: row.supplied_qty }))) }}
              · 收回成品 {{ quantityText(returned(order).map((row) => ({ unit: row.stock_uom, qty: row.received_qty }))) }}
              · 退回原料 {{ quantityText((order.supplied_items || []).map((row) => ({ unit: row.stock_uom, qty: row.returned_qty }))) }}
            </p>
          </li>
        </ul>
      </UiFold>
    </ReadBlock>
  </section>
</template>

<style scoped>
.sub-batches { padding: var(--ds-space-2) 0; }
.sub-title { margin: 0; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.sub-summary { display: flex; flex-wrap: wrap; gap: var(--ds-space-1) var(--ds-space-3); margin: var(--ds-space-1) 0 0; color: var(--ds-muted); }
.sub-muted { margin: var(--ds-space-1) 0 0; color: var(--ds-muted); }
.sub-details { margin-top: var(--ds-space-2); }
.sub-details :deep(> summary) { color: var(--ds-muted); }
.sub-list { margin: var(--ds-space-1) 0 0; padding: 0; list-style: none; }
.sub-row { padding: var(--ds-space-2) 0; border-top: 1px solid var(--ds-line); }
.sub-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--ds-space-2); margin: 0; }
.sub-date { color: var(--ds-muted); }
.sub-meta { margin: var(--ds-space-1) 0 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
</style>
