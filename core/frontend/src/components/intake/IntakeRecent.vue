<script setup lang="ts">
// 首页和工作台上“刚投的单”：关了投单窗口、换了页再回来，看到的还是同一个结果。这一天没投过就不出现。
import { computed, watch } from 'vue'
import type { SubmissionLine } from '@/api'
import MobileSection from '@/components/mobile/MobileSection.vue'
import UiButton from '@/components/ui/UiButton.vue'
import { useMySubmissions } from '@/erpnext/directIntake'
import IntakeResult from './IntakeResult.vue'

defineProps<{ mobile?: boolean }>()
/** 这一块现在写着哪几行；页面照它去掉重复的、把数再取一次。没读到的给空。 */
const emit = defineEmits<{ lines: [lines: SubmissionLine[]] }>()
const read = useMySubmissions()
const items = computed(() => read.data.value?.items || [])
watch([read.data, read.missed], ([data, missed]) => { if (data || missed) emit('lines', items.value.flatMap(item => item.lines)) }, { immediate: true })
const clock = (item: (typeof items.value)[number]) => {
  const at = item.source?.received_at ? new Date(item.source.received_at) : null
  return at && !Number.isNaN(+at) ? at.toLocaleTimeString('zh-CN', { timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', hour12: false }) : ''
}
const when = (item: (typeof items.value)[number]) => {
  return [clock(item), item.received > 1 ? `${item.received} 件` : ''].filter(Boolean).join(' · ')
}
</script>

<template>
  <component :is="mobile ? MobileSection : 'section'" v-if="items.length || read.missed.value" class="intake-recent" label="刚投的单" aria-label="刚投的单">
    <h2 v-if="!mobile">刚投的单</h2>
    <article v-for="item in items" :key="item.receipt">
      <IntakeResult :detail="item" :mobile="mobile" :when="when(item)" />
    </article>
    <p v-if="read.data.value?.more">更早投的在消息页里看。</p>
    <p v-if="read.missed.value" class="intake-recent__missed">暂时看不到刚投的单读到哪了，正在自己再试。<UiButton variant="link" @click="read.refresh()">再看一次</UiButton></p>
  </component>
</template>

<style scoped>
.intake-recent { display: grid; gap: var(--ds-space-2); min-width: 0; }
.intake-recent h2 { margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
article + article { padding-top: var(--ds-space-2); border-top: 1px solid var(--ds-line); }
.intake-recent article { min-width: 0; }
.intake-recent.m-section article { padding: 0; }
.intake-recent p { margin: 0; overflow: hidden; color: var(--ds-muted); font-size: var(--ds-fs-caption); text-overflow: ellipsis; white-space: nowrap; }
.intake-recent p.intake-recent__missed { white-space: normal; }
</style>
