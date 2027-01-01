<script setup lang="ts">
import DataViewTable from '@/components/DataViewTable.vue'
import { Badge, Button } from 'frappe-ui'
import { SALES_CUSTOMER_PAGE_CONFIG, OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { watch } from 'vue'
import UiFold from '@/components/ui/UiFold.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { returnCaseLabel, useReturnCases } from '@/erpnext/customerSales'
import { fmtNumber } from '@/utils/salesDisplay'

// 退货案件过程（老页“拒收事件过程”）：客户提出 → 我方同意 → 寄出 → 签收入库 → 闭合；点开看逐块原发货和实收。
const props = defineProps<{ names: string[] }>()
const emit = defineEmits<{ open: [name: string] }>()
const cases = useReturnCases(() => props.names)
watch(() => props.names.join('|'), () => { if (props.names.some(Boolean)) void cases.reload() }, { immediate: true })
const grams = (value: number | string | null | undefined) => value == null || value === '' ? '—' : `${fmtNumber(Number(value), 1)} 克`
</script>

<template>
  <h3>退货案件</h3>
  <ReadBlock :reads="cases" label="退货案件">
    <p v-if="!cases.data?.length">没有退货案件。</p>
    <div v-else class="sales-customer-scroll">
      <DataViewTable class="sales-customer-table" :headers="['日期', '案件', '进度', '实物', '申报 → 实收', '原发货', '库存', '财务']">
          <template v-for="row in cases.data" :key="row.name">
            <tr>
              <td>{{ row.date || '—' }}</td>
              <td><Button variant="ghost" size="xs" @click="emit('open', row.name)">第 {{ row.case_no }} 件</Button>
                <small v-if="row.po_number">客户采购号 {{ row.po_number }}</small></td>
              <td><Badge :theme="row.lifecycle_status === 'closed' ? 'green' : 'amber'">{{ returnCaseLabel('lifecycle', row.lifecycle_status) }}</Badge></td>
              <td>{{ returnCaseLabel('physical', row.physical_return_mode) }}</td>
              <td>{{ grams(row.claimed_weight_g) }} → {{ grams(row.actual_received_weight_g) }}</td>
              <td>{{ grams(row.original_shipped_weight_g) }}</td>
              <td>{{ returnCaseLabel('inventory', row.inventory_resolution_status) }}</td>
              <td>{{ returnCaseLabel('financial', row.financial_adjustment_status) }}</td>
            </tr>
            <tr v-if="row.items?.length">
              <td colspan="8">
                <UiFold>
                  <template #title>逐块 {{ row.items.length }} 块</template>
                  <DataViewTable class="sales-customer-table" :headers="[SALES_CUSTOMER_PAGE_CONFIG.returnItemIdField ? OBJECT_PROFILE_LABELS.id : null, '品名规格', '原发货', '申报', '实收']"><tr v-for="(item, index) in row.items" :key="index">
                      <td v-if="SALES_CUSTOMER_PAGE_CONFIG.returnItemIdField">{{ item[SALES_CUSTOMER_PAGE_CONFIG.returnItemIdField] || '—' }}</td><td>{{ [item.item_name, item.spec].filter(Boolean).join(' ') || '—' }}</td>
                      <td>{{ grams(item.original_weight_g) }}</td>
                      <td>{{ grams(item.claimed_weight_g) }}</td><td>{{ grams(item.actual_weight_g) }}</td>
                    </tr></DataViewTable>
                </UiFold>
              </td>
            </tr>
          </template>
      </DataViewTable>
    </div>
  </ReadBlock>
</template>
