<script setup lang="ts">
// 流程卡里的一步步：步骤、扫码、填写、选群全是连接器页的零件，这里只管走到第几步、什么时候算通了。
import { computed, onMounted, ref, watch } from 'vue'
import UiButton from '../ui/UiButton.vue'
import UiFold from '../ui/UiFold.vue'
import UiTabs from '../ui/UiTabs.vue'
import UiTag from '../ui/UiTag.vue'
import ConnectorSteps from './ConnectorSteps.vue'
import IntakeGroups from './IntakeGroups.vue'
import MailboxList from './MailboxList.vue'
import { MEANING, type Connectors, type Live, type Step } from './connectors'
import { useConnectorSetup } from './connectorSetup'

const props = defineProps<{ item: Live; data: Connectors; readOnly: boolean }>()
const emit = defineEmits<{ close: [] }>()
const setup = useConnectorSetup(props)
const { about, row, state, linked, canEdit, canFill, way, walk, tip, busy, said, newest, waiting, waitForOne, test, off, on, canStop } = setup

// 关掉、刷新以后接着办：本机只记哪种接法、走到第几步，填过的一样不记；接没接上以现在读到的为准。
const PLACE = `bizhub.setup-card.${about.value.key}.v1`
let place: { way: number; at: number } | null = null
try { place = JSON.parse(localStorage.getItem(PLACE) || 'null') } catch { /* 读不到就从头来 */ }
// 能扫码的先摆扫码：三家 12-25 都真扫通了，不用抄编号和密钥（#4825）。
way.value = place?.way ?? Math.max(about.value.ways?.findIndex(one => one.steps.some(step => step.scan)) ?? 0, way.value)

const title = computed(() => `连接${/^\w/.test(about.value.name) ? ' ' : ''}${about.value.name}`)
const steps = computed<Step[]>(() => [...walk.value, ...(about.value.try ? [{ t: '发一张试试', d: about.value.try }] : [])])
const keyAt = computed(() => walk.value.findIndex(step => step.form || step.scan))
// 登记的最后一步都是把机器人拉进群、或者先发一条，群就是这时候冒出来的，选群摆在同一屏。
const groupsAt = computed(() => (about.value.try ? walk.value.length - 1 : -1))
const at = ref(!linked.value ? Math.min(place?.at ?? 0, keyAt.value)
  : place && place.at > keyAt.value ? place.at : newest.value || !about.value.try ? steps.value.length : keyAt.value + 1)
const done = computed(() => at.value >= steps.value.length || (linked.value && !canFill.value))
function go(step: number) {
  at.value = step
  try {
    if (step < steps.value.length) localStorage.setItem(PLACE, JSON.stringify({ way: way.value, at: step }))
    else localStorage.removeItem(PLACE)
  } catch { /* 隐私模式：只在这次打开里记住 */ }
  if (linked.value && about.value.try && step >= groupsAt.value && step < steps.value.length) waitForOne()
}
const move = (step: number) => { said.value = null; go(step) }
const saved = (message: string) => { setup.stored(message); go(keyAt.value + 1) }
watch(way, () => { if (at.value <= keyAt.value) go(0) })
// 收到一条、又不是从没打开的群里来的，才算真的通了。
watch(newest, now => {
  if (now && linked.value && about.value.try && !row.value?.groups?.some(group => group.at === now && !group.enabled)) move(steps.value.length)
})
onMounted(() => go(at.value))
</script>

<template>
  <section class="flow" :aria-label="title">
    <header>
      <b>{{ done ? about.name : title }}</b>
      <UiTag v-if="done" :meaning="MEANING[state]">{{ state === item.state ? item.status : '正在连' }}</UiTag>
      <span v-else>第 {{ at + 1 }} 步，共 {{ steps.length }} 步</span>
    </header>
    <div v-if="!done" class="flow__bar" aria-hidden="true"><i v-for="n in steps.length" :key="n" :class="{ on: n <= at + 1 }"></i></div>
    <p v-if="item.note && about.block !== 'pack'" :class="{ bad: item.state === 'error' }">{{ item.note }}</p>
    <p v-if="said" :class="{ bad: !said.ok }" role="status">{{ said.text }}</p>

    <template v-if="linked && !waiting && (state === 'error' || said && !said.ok)">
      <UiButton v-if="item.key" :disabled="Boolean(busy)" @click="test">{{ busy === 'try' ? '正在试…' : '试一下' }}</UiButton>
      <UiFold v-if="about.broken" title="断了怎么办"><ConnectorSteps :steps="about.broken" /></UiFold>
      <UiFold v-if="about.faq?.length" title="常见问题"><p v-for="[question, answer] in about.faq" :key="question"><b>{{ question }}</b> {{ answer }}</p></UiFold>
    </template>

    <template v-if="!done">
      <div v-if="about.ways && !at" class="flow__ways">
        <span>{{ about.ways_title }}</span>
        <UiTabs v-if="about.ways.length < 3" :tabs="about.ways.map((one, index) => ({ key: String(index), label: one.name }))" :model-value="String(way)" :aria-label="about.ways_title" @update:model-value="way = Number($event)" />
        <select v-else v-model="way" :aria-label="about.ways_title"><option v-for="(one, index) in about.ways" :key="one.name" :value="index">{{ one.name }}</option></select>
      </div>
      <p v-if="tip && !at">{{ tip.t }} <UiButton v-if="tip.link" :href="tip.link[1]" target="_blank" rel="noopener">{{ tip.link[0] }}</UiButton></p>
      <ConnectorSteps :steps="steps.slice(at, at + 1)" :setup="setup" @saved="saved" />
      <IntakeGroups v-if="linked && row?.groups && at === groupsAt" :channel="about.key" :groups="row.groups" :can-edit="canEdit" @changed="data.refresh()" />
      <p v-if="waiting && at >= groupsAt" role="status">正在等您发的这一条，收到了这里会说…</p>
      <footer>
        <UiButton v-if="at < steps.length - 1 && (at !== keyAt || linked)" :variant="at === keyAt ? 'secondary' : 'primary'" @click="move(at + 1)">{{ at === keyAt ? '不换，下一步' : '做好了，下一步' }}</UiButton>
        <UiButton v-if="at" variant="link" @click="move(at - 1)">上一步</UiButton>
        <UiButton variant="link" @click="emit('close')">先放着</UiButton>
      </footer>
    </template>
    <template v-else>
      <p v-if="about.block === 'pack'">{{ about.gain }}</p>
      <p v-if="item.use">现在用来：{{ item.use }}</p>
      <IntakeGroups v-if="row?.groups" :channel="about.key" :groups="row.groups" :can-edit="canEdit" @changed="data.refresh()" />
      <MailboxList v-if="about.key === 'mail' && canFill" @changed="data.refresh()" />
      <p v-if="canStop">想停：点“停用”，或者跟我说一声。{{ about.off }}</p>
      <footer>
        <UiButton v-if="item.state === 'off' && canEdit" variant="primary" :disabled="Boolean(busy)" @click="on">{{ about.block === 'pack' ? '打开' : '重新打开' }}</UiButton>
        <UiButton v-if="canStop" @click="off">停用</UiButton>
        <UiButton v-if="canFill && steps.length" variant="link" @click="move(0)">{{ about.key === 'mail' ? '再加一个邮箱' : linked ? '换钥匙' : '重新接上' }}</UiButton>
      </footer>
    </template>
  </section>
</template>

<style scoped>
.flow { display: grid; gap: var(--ds-space-3); min-width: 0; padding: var(--ds-space-3) var(--ds-space-4) var(--ds-space-4); border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius-card); background: var(--ds-card); }
.flow header, .flow footer { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2) var(--ds-space-4); }
.flow header { justify-content: space-between; }
.flow header span, .flow__ways { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.flow b { font-weight: var(--ds-weight-medium); }
.flow p { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); line-height: 1.6; overflow-wrap: anywhere; }
.flow p.bad { color: var(--ds-danger); }
.flow__bar { display: flex; gap: 4px; }
.flow__bar i { flex: 1; height: 3px; border-radius: 2px; background: var(--ds-line); }
.flow__bar i.on { background: var(--ds-accent); }
.flow__ways { display: grid; justify-items: start; gap: var(--ds-space-2); }
.flow select { max-width: 100%; min-height: 36px; padding: 0 var(--ds-space-2); border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; }
/* 一次只有一步，圆圈里的序号和里层的框都省掉。 */
.flow > :deep(.steps li) { grid-template-columns: minmax(0, 1fr); }
.flow > :deep(.steps li::before) { display: none; }
.flow > :deep(.ui-card) { padding: 0; border: 0; }
</style>
