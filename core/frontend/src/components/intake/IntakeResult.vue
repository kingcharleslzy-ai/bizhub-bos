<script setup lang="ts">
// 投一次走到哪一步。投单窗口、首页、工作台、手机都用这一块；每行说什么由后台一处判好（submission_results.py），这里只显示。
import { Badge, Button } from 'frappe-ui'
import { tagTheme } from '@/components/ui/tagMeaning'
import { computed, ref } from 'vue'
import type { SubmissionDetail } from '@/api'
import { ATTENTION_WORKBENCH_PATH } from '@/components/attention/attentionLinks'
import { openErpDocument } from '@/erpnext/documentCard'

const props = defineProps<{ detail: SubmissionDetail; mobile?: boolean; when?: string }>()
const MEANING = { done: 'done', ask: 'notice', waiting: 'info', failed: 'error', reading: 'info', none: 'info' } as const
const lines = computed(() => props.detail.lines)
// 一次投几十张时别把首页撑长：先列几行，其余点开看。
const FEW = 3
const whole = ref(false)
const shown = computed(() => whole.value || lines.value.length <= FEW + 1 ? lines.value : lines.value.slice(0, FEW))
const answerAt = (key: string) => ({ path: props.mobile ? '/mobile/todo' : ATTENTION_WORKBENCH_PATH, query: { sel: key } })
</script>

<template>
  <ul class="intake-result" :class="{ 'intake-result--mobile': mobile }" aria-live="polite">
    <li v-for="(line, index) in shown" :key="index">
      <Badge :theme="tagTheme[MEANING[line.state]]">{{ line.word }}</Badge>
      <div :class="{ 'intake-result__ask': line.state === 'ask' }">
        <button v-if="line.doctype && line.name" type="button" @click="openErpDocument(line.doctype, line.name)">{{ line.text }}</button>
        <RouterLink v-else-if="mobile && line.key" :to="answerAt(line.key)">{{ line.text }}</RouterLink>
        <template v-else>{{ line.text }}</template>
      </div>
      <Button v-if="!mobile && line.key" variant="ghost" size="xs" :route="answerAt(line.key)" icon-right="lucide-arrow-right">{{ line.state === 'ask' ? '去回答' : '去处理' }}</Button>
      <small v-if="when && !index">{{ when }}</small>
    </li>
    <li v-if="shown.length < lines.length"><Button variant="ghost" size="xs" @click="whole = true">还有 {{ lines.length - shown.length }} 张，都列出来</Button></li>
    <li v-if="detail.note" class="intake-result__count">{{ detail.note }}</li>
  </ul>
</template>

<style scoped>
.intake-result { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; font-size: var(--ds-fs-body); }
.intake-result li { display: flex; align-items: center; gap: 10px; min-width: 0; overflow-wrap: anywhere; }
.intake-result li > div { min-width: 0; }
.intake-result small { margin-left: auto; color: var(--ds-muted); font-size: var(--ds-fs-caption); white-space: nowrap; }
.intake-result div > :is(a, button) { color: inherit; text-decoration: underline; text-decoration-color: var(--ds-line-strong); text-underline-offset: 3px; }
.intake-result div > button { padding: 0; border: 0; background: none; font: inherit; text-align: left; overflow-wrap: anywhere; cursor: pointer; }
.intake-result__ask { display: -webkit-box; overflow: hidden; -webkit-box-orient: vertical; -webkit-line-clamp: 2; }
.intake-result .intake-result__count { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.intake-result--mobile { gap: 0; --ds-success: var(--ds-landed); --ds-success-bg: var(--ds-landed-bg); }
.intake-result--mobile li { min-height: 44px; }
</style>
