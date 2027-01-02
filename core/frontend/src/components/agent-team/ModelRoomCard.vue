<script setup lang="ts">
// 设备间 → 用了多少：按天、助手、模型的真实调用明细（用字、耗时这些给开发看的都在这一页，平时看不见）。
// 模型通道通不通、试一下在“连接器 → 大模型”，这里不再放一份（12-06 盘点：两边各一份、口径不一）。
import { Select, TabButtons } from 'frappe-ui'
import { computed, ref } from 'vue'
import DataView from '../DataView.vue'
import type { AgentTeamOverview } from '@/api'
import type { PresentRow, PresentSpec } from '../../dataView'
import { countText, msText, tokenText } from './agentTeamDisplay'

const props = defineProps<{ overview: AgentTeamOverview }>()
const range = ref('today')
const agentFilter = ref('')
const rangeTabs = [{ value: 'today', label: '今天' }, { value: 'week', label: '近 7 天' }]
// 筛选照表里真有的列：旧单回放、其他后台调用也在里面。
const agentOptions = computed(() => [{ value: '', label: '全部' },
  ...[...new Map(props.overview.usage.rows.map((row) => [row.agent_id, row.agent_name])).entries()].map(([value, label]) => ({ value, label }))])
const rows = computed<PresentRow[]>(() => props.overview.usage.rows
  .filter((row) => range.value === 'week' || row.day === props.overview.usage.today)
  .filter((row) => !agentFilter.value || row.agent_id === agentFilter.value)
  .map((row) => ({ ...row, key: `${row.day}|${row.agent_id}|${row.model_id}` })))
const spec: PresentSpec = {
  spec_version: 1, kind: 'table', title: '',
  columns: [
    { field: 'day', label: '日期' },
    { field: 'agent_name', label: '谁' },
    { field: 'model_label', label: '模型' },
    { field: 'runs', label: '干了几次', align: 'right' },
    { field: 'input_tokens', label: '读了多少字', align: 'right' },
    { field: 'output_tokens', label: '写了多少字', align: 'right' },
    { field: 'fallback', label: '换备用', align: 'right' },
    { field: 'failed', label: '没办成', align: 'right' },
    { field: 'avg_ms', label: '平均一次', align: 'right' },
  ],
}
</script>

<template>
  <div class="model-room">
    <div class="model-room__head">
      <TabButtons v-model="range" :options="rangeTabs" aria-label="用量期间" />
      <Select size="md" variant="outline" v-model="agentFilter" aria-label="按谁看" placeholder="全部" :options="agentOptions" />
    </div>
    <DataView :spec="spec" :rows="rows" compact :row-key="(row) => String(row.key)" :empty-text="range === 'today' ? '今天还没干活' : '近 7 天还没干活'">
      <template #cell-day="{ row }"><span class="model-room__num">{{ String(row.day).slice(5) }}</span></template>
      <template #cell-runs="{ row }"><span class="model-room__num">{{ countText(row.runs as number) }}</span></template>
      <template #cell-input_tokens="{ row }"><span class="model-room__num">{{ tokenText(row.input_tokens as number) }}</span></template>
      <template #cell-output_tokens="{ row }"><span class="model-room__num">{{ tokenText(row.output_tokens as number) }}</span></template>
      <template #cell-fallback="{ row }"><span class="model-room__num">{{ countText(row.fallback as number) }}</span></template>
      <template #cell-failed="{ row }"><span class="model-room__num" :class="{ 'is-error': (row.failed as number) > 0 }">{{ countText(row.failed as number) }}</span></template>
      <template #cell-avg_ms="{ row }"><span class="model-room__num">{{ msText(row.avg_ms as number | null) }}</span></template>
    </DataView>
    <slot />
  </div>
</template>

<style scoped>
.model-room { display: grid; gap: var(--ds-space-3); min-width: 0; font-size: var(--ds-fs-caption); }
.model-room__head { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); }
.model-room__num { font-variant-numeric: tabular-nums; white-space: nowrap; }
.model-room__num.is-error { color: var(--ds-danger); }
</style>
