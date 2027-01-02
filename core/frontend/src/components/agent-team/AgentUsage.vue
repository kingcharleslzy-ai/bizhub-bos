<script setup lang="ts">
// 助手 → 用了多少：现在在干什么、今天和近 7 天干了几次、最近几次；会用的工具、记住的经验（有才出）收着；按天按模型的明细在设备间，不在这里再放一份；
// 用字、耗时、费用等面向开发的诊断明细默认折叠，不直接在业务主页面展开。
import { computed } from 'vue'
import { Badge } from 'frappe-ui'
import UiCard from '../ui/UiCard.vue'
import UiFold from '../ui/UiFold.vue'
import UiPageHeader from '../ui/UiPageHeader.vue'
import CustomizeField from '../customize/CustomizeField.vue'
import type { AgentActivity, AgentProfile, AgentSummary } from '@/api'
import { countText, msText, roomState, tokenText, totalTokens, whenText } from './agentTeamDisplay'

const props = defineProps<{ agent: AgentSummary; profile: AgentProfile | null; activity: AgentActivity | null | undefined; today: string }>()
const now = computed(() => roomState(props.agent, props.activity, props.today))
const usage = computed(() => (props.profile || props.agent).usage)
const runs = computed(() => props.profile?.usage.recent || [])
// 经验里改过的栏位是程序里的路径（如 entries.0.furnace_nos），只说第几行。
const rowOf = (path: string) => { const index = /(?:\.|\[)(\d+)\]?(?:\.|$)/.exec(path); return index ? `第 ${Number(index[1]) + 1} 行 ` : '' }
</script>

<template>
  <UiPageHeader title="用了多少" />
  <UiCard class="agent-usage">
    <CustomizeField label="现在"><p>{{ now.text }}<template v-if="now.state === 'work' && activity?.steps?.length"> · {{ activity.steps[activity.step ?? 0] }}</template></p></CustomizeField>
    <CustomizeField label="干了几次">
      <p>今天 {{ countText(usage.today.runs) }} 次，近 7 天 {{ countText(usage.week.runs) }} 次</p>
    </CustomizeField>
    <CustomizeField v-if="runs.length" label="最近几次">
      <ol class="agent-usage__list"><li v-for="run in runs" :key="`${run.at}-${run.ref}`">{{ whenText(run.at, today) }} · {{ run.ok ? '成功' : '没办成' }}{{ run.fallback ? '（用了备用）' : '' }} · {{ run.model_label }}</li></ol>
    </CustomizeField>
    <UiFold v-if="agent.kind !== 'duty'" title="会用的工具" :note="`${countText(profile ? profile.tools.length : agent.tool_count)} 件`">
      <ul class="agent-usage__list">
        <li v-for="tool in profile?.tools || []" :key="tool.name">{{ tool.label }} <Badge :theme="tool.access === '只读' ? 'gray' : 'amber'" variant="ghost">{{ tool.access }}</Badge></li>
        <li v-for="record in profile?.records || []" :key="record.record_type">能交：{{ record.label }}</li>
      </ul>
    </UiFold>
    <UiFold v-if="profile?.memory.items.length" title="记住的经验" :note="`${countText(profile?.memory.total ?? agent.memory_count)} 条`">
      <ol class="agent-usage__list">
        <li v-for="item in profile?.memory.items || []" :key="item.event_id">
          {{ whenText(item.at, today) }} {{ item.truth_zh }}：<template v-for="change in item.changes" :key="change.field">{{ rowOf(change.field) }}读成 {{ change.value }}{{ change.before ? `（原来 ${change.before}）` : '' }}；</template>{{ item.more ? `另有 ${item.more} 处` : '' }}
        </li>
      </ol>
    </UiFold>
    <UiFold title="用字和耗时" :note="`今天 ${tokenText(totalTokens(usage.today))} 字`">
      <ol class="agent-usage__list">
        <li>近 7 天平均一次 {{ msText(usage.week.avg_ms) }}</li>
        <li v-for="run in runs" :key="`t${run.at}-${run.ref}`">{{ whenText(run.at, today) }} · {{ msText(run.elapsed_ms) }} · {{ tokenText(run.input_tokens + run.output_tokens) }} 字{{ run.cost_usd == null ? '' : ` · 约 $${run.cost_usd.toFixed(4)}` }}</li>
      </ol>
    </UiFold>
  </UiCard>
</template>

<style scoped>
.agent-usage :deep(.ui-fold) { border-top: 1px solid var(--ds-line); font-size: var(--ds-fs-caption); }
.agent-usage__list { display: grid; gap: var(--ds-space-1); margin: 0; padding: 0 0 var(--ds-space-2); list-style: none; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
</style>
