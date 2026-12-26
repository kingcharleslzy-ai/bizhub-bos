<script setup lang="ts">
// 连接器首页：四块，只看接没接、通不通；怎么接、试一下、停用都在点进去的那一页（所有者 12-24 点头的样图）。
import { computed } from 'vue'
import { Plus } from '@lucide/vue'
import CustomizeTile from '../customize/CustomizeTile.vue'
import UiCard from '../ui/UiCard.vue'
import type { Connectors, Live } from './connectors'

const props = defineProps<{ data: Connectors }>()
const nameOf = (key: string) => props.data.items.value.find(item => item.about.key === key)?.about.name
const reading = computed(() => [...new Set(props.data.uses.value.map(use => `${use.what}用 ${nameOf(use.connector) || use.vendor}（${use.model}）`))].join('，'))
const blocks = computed(() => [
  { key: 'model', title: '大模型', note: reading.value ? `现在${reading.value}` : '至少接一家，助手才会动' },
  { key: 'in', title: '从哪收单', note: '' },
  { key: 'out', title: '往哪提醒', note: '' },
  { key: 'plugin', title: '跟着插件来的', note: '' },
].map(block => ({ ...block, items: props.data.items.value.filter(item => item.about.block === block.key) })).filter(block => block.items.length))

function line({ about, state, status, note, use }: Live) {
  if (about.built_in || state === 'empty' || state === 'closed') return about.line
  if (state === 'ok') return use ? `${status}，${use}用它` : status
  return note ? `${status}：${note}` : status
}
const open = (item: Live) => ({ path: '/customize/connectors', query: { open: item.about.key } })
</script>

<template>
  <div class="connectors">
    <UiCard v-for="block in blocks" :key="block.key" :title="block.title" :subtitle="block.note">
      <div class="connectors__grid">
        <CustomizeTile v-for="item in block.items" :key="item.about.key" :to="open(item)" :name="item.about.name" :line="line(item)">
          <template #badge>{{ item.about.badge }}</template>
          <span v-if="item.state === 'empty' || item.state === 'closed'" class="tile__plus"><Plus :size="14" aria-hidden="true" /></span>
          <span v-else class="tile__dot" :class="`tile__dot--${item.state}`" :title="item.status"></span>
        </CustomizeTile>
      </div>
    </UiCard>
  </div>
</template>

<style scoped>
.connectors { display: grid; gap: var(--ds-space-4); min-width: 0; }
.connectors__grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: var(--ds-space-2); }
.tile__plus { display: grid; place-items: center; width: 22px; height: 22px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius-tag); color: var(--ds-secondary); }
.tile__dot { width: 8px; height: 8px; border-radius: 50%; background: var(--ds-muted); }
.tile__dot--ok { background: var(--ds-success); }
.tile__dot--waiting { background: var(--ds-plan); }
.tile__dot--notice { background: var(--ds-warn); }
.tile__dot--error { background: var(--ds-danger); }
@media (max-width: 640px) {
  .connectors__grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .connectors__grid :deep(.tile) { grid-template-columns: minmax(0, 1fr) auto; }
  .connectors__grid :deep(.tile__badge) { display: none; }
  .connectors__grid :deep(.tile small) { grid-column: 1 / 3; }
}
</style>
