<script setup lang="ts">
// 拿已办过的旧单只读试跑：不写候选说明就用存下的读数核；写了要先看预计请求数、点头才真重读，什么都不写进账本。
import { computed, onBeforeUnmount, ref } from 'vue'
import { toast } from 'frappe-ui'
import UiButton from '../ui/UiButton.vue'
import UiFold from '../ui/UiFold.vue'
import { trialRunCompanySettings, type TrialRunResult } from '@/api'

const busy = ref(false)
let left = false
onBeforeUnmount(() => { left = true }) // 走开了就不再取，结果在后台留十分钟，回来照样再点就看得到
function errorText(error: any, fallback: string) {
  return error?.response?.data?.detail?.message || error?.response?.data?.detail || error?.message || fallback
}
const trialIds = ref('')
const trialInstructions = ref('')
const trial = ref<TrialRunResult | null>(null)
const trialAsked = ref('')
const trialIdList = computed(() => trialIds.value.split(/[\s,，、]+/).map(Number).filter((id) => Number.isInteger(id) && id > 0).slice(0, 5))
const trialInput = computed(() => JSON.stringify([trialIdList.value, trialInstructions.value.trim()]))
// 报了额度之后又改了消息号或说明：旧的点头作废，要重新试跑看额度。
const costStale = computed(() => trial.value?.status === 'needs_cost_confirmation' && trialAsked.value !== trialInput.value)
async function runTrial(confirm = false) {
  if (!trialIdList.value.length || busy.value) return
  const estimated = trial.value
  if (confirm && (costStale.value || !estimated?.confirm_token || !estimated.messages?.length)) return
  busy.value = true
  try {
    // 点头时照报额度那一批原样送回（不再另抽同群新件），服务端用指纹核同一批、同一段说明。
    const ask = confirm && estimated
      ? { message_ids: estimated.messages || [], instructions: trialInstructions.value.trim(), confirm_token: estimated.confirm_token, sample: 0 }
      : { message_ids: trialIdList.value, instructions: trialInstructions.value.trim() }
    let got = await trialRunCompanySettings(ask)
    while (got.status === 'preparing' && !left) got = await trialRunCompanySettings(ask) // 后台还在读：原样再问，接着等同一趟
    if (left) return
    trial.value = got
    trialAsked.value = trialInput.value
  } catch (error) {
    toast.error(errorText(error, '试跑没做成'))
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <UiFold class="trial-run" title="拿旧单试跑">
    <label><span>消息号</span><input v-model="trialIds" inputmode="numeric" /></label>
    <label><span>候选说明</span><textarea v-model="trialInstructions" rows="3" maxlength="2000"></textarea></label>
    <div class="trial-run__actions">
      <UiButton :disabled="busy || !trialIdList.length" @click="runTrial(false)">试跑</UiButton>
    </div>
    <template v-if="trial">
      <p v-if="trial.status === 'needs_cost_confirmation'" class="trial-run__muted">
        要真重读 {{ trial.estimate?.requests }} 件：您填的，加上同类最近办完的几件（{{ trial.messages?.join('、') }}）
        <UiButton variant="link" :disabled="busy || costStale" @click="runTrial(true)">{{ busy ? '正在重读，要几分钟' : '就读这几件' }}</UiButton>
      </p>
      <ul v-else class="trial-run__diff">
        <li v-for="row in trial.results || []" :key="row.message">
          {{ row.message }}：<template v-if="row.same">和当时一样（备注不比）</template>
          <template v-else>{{ row.changes.map((change) => change.kind).join('；') }}</template>
        </li>
      </ul>
      <p v-for="row in trial.skipped || []" :key="`s${row.message}`" class="trial-run__muted">{{ row.message }}：{{ row.reason }}</p>
    </template>
  </UiFold>
</template>

<style scoped>
.trial-run { margin-bottom: calc(-1 * var(--ds-space-6)); border-top: 1px solid var(--ds-line); font-size: var(--ds-fs-caption); }
.trial-run :deep(.ui-fold__body) { display: grid; gap: var(--ds-space-2); }
.trial-run label { display: grid; grid-template-columns: 6em minmax(0, 1fr); align-items: center; gap: var(--ds-space-3); }
.trial-run label span { color: var(--ds-secondary); }
.trial-run input, .trial-run textarea { min-height: 34px; padding: var(--ds-space-1) var(--ds-space-2); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; }
.trial-run textarea { resize: vertical; }
.trial-run__muted { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.trial-run__actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); }
.trial-run__diff { display: grid; gap: 4px; margin: 0; padding: 0; list-style: none; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
</style>
