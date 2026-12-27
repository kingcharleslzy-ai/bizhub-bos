<script setup lang="ts">
// 总管弹出来的流程卡。总管只说弹哪一张（连接器的名字），别的都由卡自己去读连接器页那份数：换一个助手引擎，卡不用动。
import { computed, defineAsyncComponent, ref } from 'vue'
import ConnectorFlow from '../connectors/ConnectorFlow.vue'
import ConnectorSteps from '../connectors/ConnectorSteps.vue'
import { useConnectors } from '../connectors/connectors'
import UiButton from '../ui/UiButton.vue'
import { hasPermission } from '@/stores/auth'

const props = defineProps<{ name: string; label: string; fill?: Record<string, unknown> }>()
const data = useConnectors()
const item = computed(() => data.items.value.find(one => one.about.key === props.name))
const closed = ref(false)
// 办事卡（登记里 block 是 guide）：写一份步骤就是一张；要填东西的，再点名用哪一块现成的表单。
const TOOLS = {
  member: defineAsyncComponent(() => import('../settings/MemberForm.vue')),
  opening: defineAsyncComponent(() => import('../opening/OpeningImport.vue')),
  intake: defineAsyncComponent(() => import('../intake/DirectIntakePanel.vue')),
}
</script>

<template>
  <p v-if="closed" class="setup-line">{{ label }}先放着了。<UiButton variant="link" @click="closed = false">接着弄</UiButton></p>
  <p v-else-if="data.loading.value || !data.settled.value" class="setup-line" role="status">正在看{{ label }}现在怎样…</p>
  <section v-else-if="item && (item.about.tool || item.about.block === 'guide')" class="setup-guide" :aria-label="item.about.name">
    <b>{{ item.about.name }}</b>
    <p class="setup-line">{{ item.about.gain }}</p>
    <component :is="TOOLS[item.about.tool]" v-if="item.about.tool" :fill="fill ?? {}" />
    <ConnectorSteps v-else-if="item.about.steps" :steps="item.about.steps" />
    <UiButton variant="link" @click="closed = true">先放着</UiButton>
  </section>
  <!-- 手机上也能办：连接器页在手机上只看不改，是因为整页太长；这里一次一步，放得下。 -->
  <ConnectorFlow v-else-if="item" :item="item" :data="data" :read-only="!hasPermission('operations.write')" @close="closed = true" />
  <p v-else class="setup-line" role="alert">没读到{{ label }}现在怎样。<UiButton variant="link" @click="data.refresh()">再读一次</UiButton></p>
</template>

<style scoped>
.setup-guide { display: grid; gap: var(--ds-space-3); min-width: 0; padding: var(--ds-space-3) var(--ds-space-4) var(--ds-space-4); border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius-card); background: var(--ds-card); }
.setup-guide b { font-weight: var(--ds-weight-medium); }
.setup-guide > .ui-button { justify-self: start; }
.setup-line { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
</style>
