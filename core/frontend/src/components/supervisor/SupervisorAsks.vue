<script setup lang="ts">
// 打开总管先看到的：等您回的事。点一个现成的答案就算答了，也能自己写一句。和工作台读同一份待办、走同一个提交入口。
import { computed, ref, watch } from 'vue'
import { toast } from 'frappe-ui'
import AskingAnswers from '../attention/AskingAnswers.vue'
import AttentionReviewEntry from '../attention/AttentionReviewEntry.vue'
import UiButton from '../ui/UiButton.vue'
import UiFold from '../ui/UiFold.vue'
import { useSupervisorStore } from '@/composables/useSupervisorStore'
import { actionError, attentionLine, readable, reviewActionOf, type AttentionItem, type useAttentionBoard } from '@/erpnext/attention'
import { eventFromAttention } from '@/erpnext/eventCard'
import { bookable, tellDuty } from '@/erpnext/handover'
import { erpnextBoot } from '@/erpnext/session'
import { privacyLocked } from '@/privacyMask'
import { canAccessPath } from '@/stores/auth'

const props = defineProps<{ board?: ReturnType<typeof useAttentionBoard> | null; workbench: string }>()
const { assistant, busy: asking } = useSupervisorStore()
const shown = computed(() => props.board && !assistant.value && !privacyLocked.value && erpnextBoot.value?.bizhub_page_write && canAccessPath(props.workbench))
const items = computed(() => (shown.value ? props.board!.pending.value : []))
const picked = ref('')
const current = computed(() => items.value.find(item => item.key === picked.value) || items.value[0])
// 攒了一堆的只摆最前面三件，别把对话挤没了；其余到工作台办。
const near = computed(() => items.value.filter((item, at) => at < 3 || item === current.value))
const question = (item: AttentionItem) => props.board?.askings.value.get(item.key)
// 是哪一件：和工作台标题一个写法，带上是哪家、多少钱。
function nameOf(item: AttentionItem) {
  const { title } = eventFromAttention(item)
  return item.subject && !title.includes(item.subject) ? `${title} · ${item.subject}` : title
}
// 人就在工作台那页（同一句话左边已经摆着）、或者开口问总管了，就先收成一行；点一下标题再打开。
const folded = ref(location.pathname.endsWith(props.workbench))
watch(asking, on => { if (on) folded.value = true })

const writing = ref(false)
const words = ref('')
const busy = ref(false)
const failed = ref('')
// 摆着的一件被别人先办了：说一声再收走，不悄悄没了。
const note = ref('')
let own = ''
watch(() => props.board?.pending.value || [], (now, before) => {
  const gone = props.board?.ready.value && before.find(item => item.key !== own && !now.some(one => one.key === item.key))
  if (gone) note.value = `“${nameOf(gone)}”刚才已经${props.board!.items.value.some(item => item.key === gone.key) ? '答过' : '办完'}了，不用再回`
})
watch(() => current.value?.key, () => { writing.value = false; words.value = failed.value = '' })
async function answer(item: AttentionItem, text: string) {
  const asked = question(item)
  if (busy.value || !asked || !text.trim()) return
  busy.value = true
  failed.value = note.value = ''
  try {
    await props.board!.reload()
    if (question(item)?.at !== asked.at) { failed.value = question(item) ? '这件刚换了一句问法，看清再答' : ''; return }
    own = item.key
    await tellDuty(item, props.board!.owner.value, text.trim(), asked)
    await props.board!.reload()
    if (question(item)?.at === asked.at) failed.value = '记没记上还没核实，先别再点，到工作台看一眼'
    else toast.success('记下了，接着办')
  } catch (reason) { failed.value = actionError(reason) || '没记上，请再试一次' } finally { busy.value = false }
}
</script>

<template>
  <UiFold v-if="current || (shown && note)" class="asks" :title="current ? `有 ${items.length} 件事等您回` : '没有等您回的了'" :open="!folded" @toggle="folded = !$event.target.open">
    <p v-if="note" role="status">{{ note }}</p>
    <template v-for="item in near" :key="item.key">
      <button v-if="item !== current" type="button" class="asks__row" @click="picked = item.key">{{ nameOf(item) }}<span>{{ attentionLine(item, question(item)) }}</span></button>
      <article v-else>
        <small v-if="!question(item)?.question.startsWith(item.label)">{{ nameOf(item) }}</small>
        <template v-if="question(item)">
          <p>{{ readable(question(item)!.question) || '请核对这件事后回复。' }}</p>
          <AskingAnswers :options="question(item)!.suggestions" :disabled="busy" @pick="answer(item, $event)" />
          <form v-if="writing" @submit.prevent="answer(item, words)">
            <textarea v-model="words" rows="2" placeholder="自己写一句回答" aria-label="你的回答" :disabled="busy" />
            <UiButton type="submit" variant="primary" :disabled="busy || !words.trim()">{{ busy ? '正在记…' : '回答' }}</UiButton>
          </form>
          <UiButton v-else variant="link" :disabled="busy" @click="writing = true">自己写一句</UiButton>
        </template>
        <UiFold v-if="bookable(item, question(item)) && reviewActionOf(item)" title="在这里直接办：按原样入账、改了再记、不入账" :open="!question(item)">
          <AttentionReviewEntry :item-key="reviewActionOf(item)!.key" @settled="own = item.key; board!.reload()" />
        </UiFold>
        <UiButton variant="link" :to="{ path: workbench, query: { sel: item.key } }">看原件、换个办法，到工作台办</UiButton>
        <p v-if="failed" class="asks__failed" role="alert">{{ failed }}</p>
      </article>
    </template>
    <UiButton v-if="items.length > near.length" variant="link" :to="workbench">还有 {{ items.length - near.length }} 件，到工作台办</UiButton>
  </UiFold>
</template>

<style scoped>
.asks { min-width: 0; max-height: 58dvh; padding: var(--ds-space-1) var(--ds-space-4); overflow-y: auto; border-bottom: 1px solid var(--ds-line); background: var(--ds-card); }
.asks :deep(> summary) { font-weight: var(--ds-weight-medium); }
.asks :deep(> .ui-fold__body) { display: grid; gap: var(--ds-space-3); padding-left: 0; }
.asks article { display: grid; justify-items: stretch; gap: var(--ds-space-2); padding: var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-card-soft); }
.asks article > .ui-button--link { justify-self: start; }
.asks small, .asks__row span { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.asks p { margin: 0; line-height: 1.6; white-space: pre-wrap; overflow-wrap: anywhere; }
.asks__row { cursor: pointer; display: grid; gap: 2px; padding: var(--ds-space-2) var(--ds-space-3); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: none; color: inherit; font: inherit; text-align: left; }
.asks__row span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.asks form { display: grid; justify-items: start; gap: var(--ds-space-2); }
.asks textarea { box-sizing: border-box; width: 100%; padding: 8px 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; field-sizing: content; }
.asks .asks__failed { color: var(--ds-danger); font-size: var(--ds-fs-caption); }
</style>
