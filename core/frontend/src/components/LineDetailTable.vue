<script setup lang="ts">
import DataViewTable from '@/components/DataViewTable.vue'
// 流水表一行点开后的逐块小表（品类、实物编号（整张单都没有就不列）、克重或数量、运单号或发货编号、金额），各台账页共用。
import { Button } from 'frappe-ui'
import { OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { computed } from 'vue'
import { lineDetails, type DocLine } from '../erpnext/lineDetails'

// showRate：原来逐行写过单价的页（客户主页）展开时照旧列单价，不丢老功能。
const props = defineProps<{ lines: DocLine[]; showRate?: boolean }>()
const emit = defineEmits<{ invoice: [name: string]; delivery: [name: string] }>()
// 同批销售逐块带原销售单，同批发货逐块带原发货单；单张单不列原单。
const sources = computed(() => props.lines.some(line => line.sourceInvoice || line.sourceDelivery))
const rows = computed(() => lineDetails(props.lines))
const hasCrystal = computed(() => rows.value.some((row) => row.crystal))
const hasReference = computed(() => rows.value.some((row) => row.reference))
const hasAmount = computed(() => rows.value.some((row) => row.amount))
</script>

<template>
  <DataViewTable class="line-detail" :headers="['品类', hasCrystal ? OBJECT_PROFILE_LABELS.id : null, { label: '数量', class: 'num' }, showRate ? { label: '单价', class: 'num' } : null, hasReference ? '运单 / 发货编号' : null, hasAmount ? { label: '金额', class: 'num' } : null, sources ? '原单' : null]">
      <tr v-for="(row, index) in rows" :key="index">
        <td>{{ row.kind }}</td>
        <td v-if="hasCrystal" class="line-detail__crystal" :class="{ 'line-detail__muted': !row.crystal }">{{ row.crystal || '未写' + OBJECT_PROFILE_LABELS.id }}</td>
        <td class="num">{{ row.quantity }}</td>
        <td v-if="showRate" class="num">{{ row.rate }}</td>
        <td v-if="hasReference" :class="{ 'line-detail__muted': !row.reference }">{{ row.reference || '—' }}</td>
        <td v-if="hasAmount" class="num">{{ row.amount }}</td>
        <td v-if="sources" class="line-detail__sources">
          <Button v-if="lines[index]?.sourceInvoice" variant="ghost" size="xs" :title="lines[index]?.sourceInvoice" @click.stop="emit('invoice', lines[index]!.sourceInvoice!)">销售单</Button>
          <Button v-if="lines[index]?.sourceDelivery || lines[index]?.delivery_note" variant="ghost" size="xs"
            @click.stop="emit('delivery', (lines[index]!.sourceDelivery || lines[index]!.delivery_note)!)">发货单</Button>
        </td>
      </tr>
  </DataViewTable>
</template>

<style scoped>
.line-detail { width: 100%; border-collapse: collapse; font-size: var(--ds-fs-caption); }
.line-detail :deep(th) { padding: 3px var(--ds-space-2); color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-medium); text-align: left; }
.line-detail td { padding: 3px var(--ds-space-2); border-top: 1px solid var(--ds-line); color: var(--ds-secondary); }
.line-detail__crystal { color: var(--ds-text); font-weight: var(--ds-weight-medium); }
.line-detail :deep(.num) { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.line-detail__muted { color: var(--ds-muted) !important; font-weight: var(--ds-weight-regular) !important; }
.line-detail__sources { white-space: nowrap; }
.line-detail__sources :deep(button + button) { margin-left: var(--ds-space-3); }
</style>
