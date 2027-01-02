<script setup lang="ts">
// 助手 → 用哪个模型：主模型、备用模型、思考等级，保存后当场回读。只给系统管理员改，别人只看。
import { computed, ref, watch } from 'vue'
import { Button, Combobox, TabButtons, toast } from 'frappe-ui'
import { returnFocus } from '@/utils/returnFocus'
import { snapshotClock } from '@bizhub-shared/snapshotFreshness'
import { useSupervisorStore } from '@/composables/useSupervisorStore'
import UiCard from '../ui/UiCard.vue'
import UiPageHeader from '../ui/UiPageHeader.vue'
import CustomizeField from '../customize/CustomizeField.vue'
import { resetAgentRoute, saveAgentRoute, type AgentEffort, type AgentModelOption, type AgentProfile, type AgentSummary } from '@/api'
import { effortName, modelEffortOptions, modelName, nearestEffort, routeText, whenText } from './agentTeamDisplay'

const props = defineProps<{ agent: AgentSummary; profile: AgentProfile | null; today: string; canEdit: boolean }>()
const emit = defineEmits<{ (event: 'saved'): void }>()
const routeView = computed(() => props.profile?.route || props.agent.route)
const options = computed(() => routeView.value.options || [])
const optionGroups = computed(() => ['海外', '国内'].map((region) => ({
  group: region, options: options.value.filter((option) => option.region === region),
})).filter((group) => group.options.length))
const optionById = computed(() => new Map(options.value.map((option) => [option.model_id, option])))
const draftPrimary = ref('')
const draftFallback = ref('')
const draftEffort = ref<AgentEffort | ''>('')
const saving = ref(false)
const readback = ref('')
const editable = computed(() => props.canEdit && routeView.value.switchable)
const effortReady = computed(() => routeView.value.reasoning_effort !== undefined)
const currentEffort = computed<AgentEffort | ''>(() => routeView.value.reasoning_effort || routeView.value.default_reasoning_effort || '')
// 思考等级只列所选主模型真支持的档位。
const efforts = computed(() => modelEffortOptions(optionById.value.get(draftPrimary.value) || routeView.value.primary))
watch(() => [props.agent.agent_id, routeView.value], () => {
  draftPrimary.value = routeView.value.primary?.model_id || ''
  draftFallback.value = routeView.value.fallback?.model_id || ''
  draftEffort.value = currentEffort.value ? nearestEffort(currentEffort.value, efforts.value) : ''
}, { immediate: true })
watch(efforts, (list) => {
  draftEffort.value = !list.length ? '' : list.some((item) => item.key === draftEffort.value) ? draftEffort.value : nearestEffort(draftEffort.value || currentEffort.value, list)
}, { immediate: true })
const canSwitchEffort = computed(() => editable.value && effortReady.value && routeView.value.effort_switchable !== false)
const dirty = computed(() => editable.value && (draftPrimary.value !== (routeView.value.primary?.model_id || '')
  || draftFallback.value !== (routeView.value.fallback?.model_id || '') || (effortReady.value && draftEffort.value !== currentEffort.value)))
const problem = computed(() => !draftPrimary.value ? '先选主模型' : draftFallback.value && draftFallback.value === draftPrimary.value ? '备用模型要和主模型不同' : '')
const choices = (skip = '') => optionGroups.value.map((group) => ({ group: group.group, options: group.options.map((option: AgentModelOption) => ({
  value: option.model_id, label: option.selectable === false ? `${option.label}（${option.channel_status_zh || '未接通'}）` : option.label,
  disabled: option.selectable === false || option.model_id === skip })) }))

async function run(message: string, work: () => Promise<{ route: typeof routeView.value }>) {
  saving.value = true
  try {
    const { route } = await work()
    const effort = route.reasoning_effort !== undefined ? `，思考“${effortName(route.reasoning_effort || route.default_reasoning_effort)}”` : ''
    readback.value = `${snapshotClock(new Date())} 回读：主模型 ${route.primary?.label || '—'}，备用 ${modelName(route.fallback)}${effort}${route.customized ? '' : '（默认）'}`
    if (props.agent.kind === 'supervisor') void useSupervisorStore().refreshModelCapabilities()
    toast.success(message)
    emit('saved')
  } catch (error) {
    toast.error(error instanceof Error ? error.message : '没保存上，请重试')
  } finally {
    saving.value = false
  }
}
const save = () => run('已保存，下一次干活起生效', () => saveAgentRoute(props.agent.agent_id, {
  expected_digest: routeView.value.digest, primary_model: draftPrimary.value, fallback_model: draftFallback.value || null,
  ...(canSwitchEffort.value ? { reasoning_effort: draftEffort.value || null } : {}),
}))
const restore = () => run('已恢复默认', () => resetAgentRoute(props.agent.agent_id, routeView.value.digest))
</script>

<template>
  <UiPageHeader title="用哪个模型" />
  <UiCard>
    <template v-if="editable">
      <CustomizeField label="主模型">
        <Combobox v-model="draftPrimary" trigger="button" @update:open="returnFocus" size="md" variant="outline" aria-label="主模型" placeholder="选一个模型" empty-text="没有这个模型" :options="choices()" />
      </CustomizeField>
      <CustomizeField label="备用模型">
        <Combobox v-model="draftFallback" trigger="button" @update:open="returnFocus" size="md" variant="outline" aria-label="备用模型" placeholder="不设备用" empty-text="没有这个模型"
          :options="[{ value: '', label: '不设备用' }, ...choices(draftPrimary)]" />
      </CustomizeField>
      <CustomizeField label="思考等级">
        <TabButtons v-if="canSwitchEffort && efforts.length" v-model="draftEffort" aria-label="思考等级" :options="efforts.map((item) => ({ value: item.key, label: item.label }))" />
        <p v-else>{{ effortName(currentEffort) }}</p>
      </CustomizeField>
      <CustomizeField v-if="routeView.customized" label="默认">
        <p>{{ routeView.default_primary_model }}{{ routeView.default_fallback_model ? `，备用 ${routeView.default_fallback_model}` : '' }} · {{ whenText(routeView.updated_at, today) }} {{ routeView.updated_by || '所有者' }}改过
          <Button variant="ghost" size="xs" :disabled="saving" @click="restore">换回默认</Button></p>
      </CustomizeField>
      <div class="agent-model__actions">
        <Button variant="solid" size="md" :disabled="saving || !dirty || Boolean(problem)" @click="save">{{ saving ? '正在保存…' : '保存修改' }}</Button>
        <span v-if="dirty && problem" class="agent-model__problem">{{ problem }}</span>
        <span v-if="readback" role="status">{{ readback }}</span>
      </div>
    </template>
    <CustomizeField v-else label="现在用"><p>{{ routeText(routeView) }}</p></CustomizeField>
  </UiCard>
</template>

<style scoped>
.agent-model__actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.agent-model__problem { color: var(--ds-danger); }
</style>
