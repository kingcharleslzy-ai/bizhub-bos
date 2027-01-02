<script setup lang="ts">
import { Badge } from 'frappe-ui'
import { completeRead } from '@/erpnext/procurement'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { erpnextBoot } from '@/erpnext/session'
import { computed } from 'vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import { groupByMonth } from '@/composables/useMonthFold'
import { sayDay, thisYear, useViewList } from '@/erpnext/documents'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'
import type { Movement } from '@/erpnext/consumables'

const props = defineProps<{
  warehouse: string
  from: string
  to: string
  itemNames: Record<string, string>
  search: string
}>()
const emit = defineEmits<{ select: [movement: Movement] }>()

// 整库搬迁的站没有单独的起算单，逐月盘点都是原生盘点单，照流水原样列。
const start = `${props.from} 00:00:00`
// 页面取数合同（#4271）：流水按耗材页（inventory.misc）的 movements 登记读，总管照同一份取数。
const moves = completeRead(useViewList<Movement>('inventory.misc', 'movements',
  () => ({ warehouse: props.warehouse, from: props.from, to: props.to }),
  { cacheKey: ['desktop-consumables-movements', erpnextBoot.value?.default_company || '', props.warehouse, start, props.to] }))
const shown = computed(() => (moves.data || []).filter((row) => !props.search || (props.itemNames[row.item_code] || '').toLowerCase().includes(props.search.toLowerCase())))
const groups = computed(() => groupByMonth(shown.value, row => row.posting_date))
defineExpose({ refresh: () => moves.reload() })
</script>


<template>
  <ReadBlock :reads="moves" label="耗材流水">
    <MonthFoldList :groups="groups" :reference-year="thisYear()" :expand-all="Boolean(search)" empty-text="没有符合条件的库存流水。">
      <template #summary="{ group }">{{ group.rows.length }} 笔</template>
      <template #month="{ group }">
        <div class="inv-head inventory-flow-row"><span>日期</span><span>物料</span><span>类型</span><span class="inv-num">数量</span></div>
        <ul class="inv-rows">
          <li v-for="row in group.rows" :key="row.name">
            <button class="inv-row inventory-flow-row" type="button" @click="emit('select', row)">
              <span class="inv-row__date">{{ sayDay(row.posting_date) }}</span>
              <span>{{ itemNames[row.item_code] || '物料' }}</span>
              <span>
                <Badge v-if="row.voucher_type === 'Stock Reconciliation'" theme="amber">盘点</Badge>
                <Badge v-else :theme="row.actual_qty > 0 ? 'green' : 'blue'">{{ row.actual_qty > 0 ? '入库' : '出库' }}</Badge>
              </span>
              <span class="inv-num">{{ fmtNumber(row.actual_qty, 3) }} {{ sayUom(row.stock_uom) }}</span>
            </button>
          </li>
        </ul>
      </template>
    </MonthFoldList>
  </ReadBlock>
</template>
