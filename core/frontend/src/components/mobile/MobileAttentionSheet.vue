<script setup lang="ts">
// 手机上点开一件事（待办、今天页“等你处理”）：和电脑工作台右边的详情同一套内容和办法。
// 值班台在问你：现成答案点一下就选中，点“自己写一句”才展开一行；“回答”就是在这条待办下记一句话（erpnext/handover.ts 的 tellDuty）。
// 异常可以“转为关注”“让值班台结案”（点了才展开一行写原因）；值班台转成关注的可以“恢复为异常”。都是在待办下回一句话，页面不直接改待办；没别处来关的提醒点结案当场关（ownerCloses）。
import { computed, nextTick, ref, watch } from 'vue'
import { Badge, Button, Textarea, toast } from 'frappe-ui'
import { getSupervisorViews } from '@/api'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import AttentionMessageEvidence from '@/components/attention/AttentionMessageEvidence.vue'
import AttentionReference from '@/components/attention/AttentionReference.vue'
import AttentionReviewEntry from '@/components/attention/AttentionReviewEntry.vue'
import HandOver from '@/components/attention/HandOver.vue'
import { holderOf, tellDuty } from '@/erpnext/handover'
import { DIRECT_INTAKE_DECLARED } from '@/erpnext/directIntake'
import { useAttentionSourceOrigin } from '@/erpnext/sourceOrigin'
import { useHoldToTalk } from '@/composables/useHoldToTalk'
import { useMobileBoard } from './mobileRead'
import { erpnextBoot, pageWrite } from '@/erpnext/session'
import SalesDocumentDetail from '@/erpnext/SalesDocumentDetail.vue'
import { salesDocLabel, type SalesDocType } from '@/erpnext/sales'
import { canAccessPath, hasPermission } from '@/stores/auth'
import { nativeVoiceBridge, releaseVoiceCapture } from '@/voiceCapture'
import MobileSheet from './MobileSheet.vue'
import MobileFacts from './MobileFacts.vue'
import MobileHoldToTalk from './MobileHoldToTalk.vue'
import { ATTENTION_LABELS, readable, actionError, executeAttentionAction, linkedDocumentsOf, messageSourceOf, nativeActionKey, ownStepOf, ownerCloses, reviewActionOf, useDutyReview, isShelveOption, parseDutyComment, readTodoComments, recommendedOption, replyTodoOf, moduleLabel, questionBody, type AttentionItem, type Asking, type DutyWork } from '@/erpnext/attention'

const props = defineProps<{
  item: AttentionItem | null
  asking?: Asking | null
  work?: DutyWork | null
  owner: string
}>()
const emit = defineEmits<{ (event: 'close'): void }>()
const { board, ready, readAll, replies } = useMobileBoard()
const tab = computed(() => props.item && board.value?.tabOf(props.item))
const reviewKey = computed(() => props.item ? reviewActionOf(props.item)?.key : '')
const dutyReview = useDutyReview(() => props.item)
const attentionSource = useAttentionSourceOrigin(() => props.item, () => dutyReview.value?.communication)
const messageSource = computed(() => props.item && (messageSourceOf(props.item)
  || (dutyReview.value?.communication ? { name: dutyReview.value.communication } : null)))
const messageKey = computed(() => JSON.stringify(messageSource.value))
const messageDocs = ref<{ doctype: string; name: string }[]>([])
watch([() => props.item?.key, messageKey], () => { messageDocs.value = [] })
const linkedDocs = computed(() => props.item ? linkedDocumentsOf(props.item, messageDocs.value)
  .filter(d => d.doctype !== 'Communication' && !(sale.value && d.doctype === 'Sales Invoice' && d.name === props.item?.referenceName)) : [])
const target = computed(() => {
  const item = props.item
  if (!item) return
  const asked = props.asking && item.rows.find(row => row.status === 'Open' && row.name === props.asking?.todo)
  if (asked) return asked
  const fallback = replyTodoOf(item, props.owner)
  return item.rows.find(row => row.status === 'Open' && row.name === fallback)
})
const canAct = computed(() => pageWrite.value && ready.value && !board.value?.error)
const writable = computed(() => canAccessPath('/mobile/todo') && canAct.value
  && props.owner === erpnextBoot.value?.user && target.value)
const related = ref<{ doctype: SalesDocType; name: string }[]>([])
const doc = computed(() => related.value[related.value.length - 1])
const sale = computed(() => props.item?.referenceType === 'Sales Invoice' && props.item.referenceName && hasPermission('sales.read'))

const open = computed({ get: () => Boolean(props.item), set: (value) => { if (!value) emit('close') } })
const shortTime = (value: string) => value ? value.slice(5, 16) : ''
const facts = computed<[string, string][]>(() => {
  const item = props.item
  if (!item) return []
  const rows: [string, string][] = []
  if (item.subject) rows.push(['对象', item.subject])
  for (const [name, value] of Object.entries(item.fields)) if (name !== '原因' && name !== '对象' && value) rows.push([name, value])
  if (item.watchReason) rows.push(['为什么只关注', readable(item.watchReason)])
  rows.push(['出现', shortTime(item.since)], ['最后变化', shortTime(item.modified)])
  return rows
})

const reply = ref('')
const note = ref('')
const busy = ref(false)
const voiceAllowedByServer = ref(true)
let checkedVoiceConfig = false
const liveVoiceText = ref('')
const voiceBase = ref('')
const activeVoiceField = ref<'reply' | 'note'>('reply')

const canUseVoice = computed(() =>
  (voiceAllowedByServer.value || Boolean(nativeVoiceBridge())) && hasPermission('alerts.read'),
)

function composeVoiceValue(base: string, spoken: string): string {
  const clean = spoken.trim()
  if (!clean) return base
  if (!base) return clean
  return /[，。！？；,.!?;:：\s]$/.test(base) ? `${base}${clean}` : `${base}，${clean}`
}

function setFieldValue(target: 'reply' | 'note', value: string) {
  if (target === 'reply') reply.value = value
  else note.value = value
}

function voiceContext() {
  return {
    pageTitle: `${moduleLabel(props.item?.module || '')}待办`,
  }
}

const voice = useHoldToTalk({
  available: () => canUseVoice.value && !busy.value,
  context: voiceContext,
  onPartial: (text) => {
    liveVoiceText.value = text
    setFieldValue(activeVoiceField.value, composeVoiceValue(voiceBase.value, text))
  },
  onFinal: (text) => {
    liveVoiceText.value = ''
    setFieldValue(activeVoiceField.value, composeVoiceValue(voiceBase.value, text))
  },
  onReset: () => {
    liveVoiceText.value = ''
  },
})

function startVoice(target: 'reply' | 'note') {
  activeVoiceField.value = target
  voiceBase.value = (target === 'reply' ? reply.value : note.value).trim()
  liveVoiceText.value = ''
  void voice.start()
}

function cancelVoice() {
  voice.cancel()
  setFieldValue(activeVoiceField.value, voiceBase.value)
}

watch(open, async (isOpen) => {
  if (!isOpen) {
    if (voice.state.value !== 'idle') voice.cancel()
    void releaseVoiceCapture()
    return
  }
  if (writable.value && !checkedVoiceConfig) {
    checkedVoiceConfig = true
    try {
      const payload = await getSupervisorViews()
      if (payload && typeof payload.director_voice_enabled === 'boolean') {
        voiceAllowedByServer.value = payload.director_voice_enabled
      }
    } catch {
      // 接口瞬时未返回时保留按住说话入口，按下连接时再由语音网关给出明确提示。
    }
  }
})

watch(() => props.item?.key, () => {
  if (voice.state.value !== 'idle') voice.cancel()
  reply.value = ''
  note.value = ''
  voiceBase.value = ''
  liveVoiceText.value = ''
  related.value = []
  composing.value = props.asking && writable.value ? 'reply' : null
})

// 点了“自己写一句”（回答）或要写原因的按钮（转为关注、结案）才展开的多行回复框。
const composing = ref<'reply' | 'watch' | 'close' | null>(null)
const lineInput = ref<InstanceType<typeof Textarea> | null>(null)
function resizeLineInput() {
  const el = lineInput.value?.inputElement
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(Math.max(el.scrollHeight, 76), 200)}px`
}
watch([reply, note, composing], () => { void nextTick(resizeLineInput) })
function openLine(kind: 'reply' | 'watch' | 'close') {
  if (composing.value !== kind && kind !== 'reply') note.value = ''
  composing.value = kind
  void nextTick(() => {
    resizeLineInput()
    lineInput.value?.focus()
  })
}

const ownStep = computed(() => props.item && ownStepOf(props.item))
const uncertain = computed(() => replies.value.has(props.item?.key || ''))
async function checkReply(key: string) {
  const expected = replies.value.get(key)
  if (!expected) return false
  await readAll()
  if (replies.value.get(key) !== expected || !ready.value || board.value?.error || expected.actor !== props.owner) return false
  const matches = (await readTodoComments(expected.todo)).some(row => {
    const reply = parseDutyComment(row, expected.actor)
    return !expected.before.has(row.name) && row.reference_name === expected.todo
      && reply?.author === expected.actor && reply.tag === 'owner' && reply.text.trim() === expected.text
  })
  if (matches) replies.value.delete(key)
  return Boolean(matches)
}

async function recheck() {
  if (busy.value || !props.item) return
  busy.value = true
  const key = props.item.key
  try {
    if (!await checkReply(key)) { toast.error('尚未查到这次回复'); return }
    toast.success('已核对回复')
    if (props.item?.key === key) emit('close')
  } finally { busy.value = false }
}

async function send(todo: string, text: string, done: string) {
  if (busy.value || !writable.value || !board.value || uncertain.value || todo !== target.value?.name) return
  const current = board.value
  const key = props.item!.key
  const round = props.asking?.at
  busy.value = true
  try {
    await readAll()
    if (!writable.value || current !== board.value || key !== props.item?.key || round !== props.asking?.at
      || target.value?.name !== todo || uncertain.value) {
      toast.error('待办已变化，请重新核对')
      return
    }
    const before = new Set((await readTodoComments(todo)).map(row => row.name))
    replies.value.set(key, { todo, text, before, actor: props.owner })
    try { await tellDuty(props.item!, props.owner, text, props.asking || undefined) } catch (error) {
      const refused = actionError(error) // 明说没交成的（值班台暂停着）照说，还能再答；没说原因的可能只丢了回执，先重读评论
      if (refused) replies.value.delete(key)
      if (refused || !await checkReply(key)) {
        toast.error(refused || '回复还没核实，请重读待办')
        return
      }
    }
    replies.value.delete(key)
    await readAll()
    toast.success(done)
    if (key === props.item?.key) emit('close')
  } finally {
    busy.value = false
  }
}
function answer() {
  if (props.asking && reply.value.trim()) void send(props.asking.todo, reply.value.trim(), '回答了，记账员接着办')
}
async function act(kind: 'watch' | 'close' | 'restore') {
  if (!target.value || busy.value) return
  if (kind !== 'restore' && !note.value.trim()) { openLine(kind); return }
  if (kind === 'close' && ownerCloses(props.item!)) {
    busy.value = true
    try {
      const result = await executeAttentionAction(nativeActionKey(props.item!, false, true), 'close', note.value.trim())
      if (!result?.readback?.verified) throw new Error('正式记录还没确认处理结果。')
      toast.success('已结案')
      await readAll()
      emit('close')
    } catch (error) { toast.error(actionError(error) || '这次没办成，请刷新后再试。') } finally { busy.value = false }
    return
  }
  const text = kind === 'watch' ? `转为关注，原因：${note.value.trim()}` : kind === 'close' ? `结案，原因：${note.value.trim()}` : '恢复为异常'
  void send(target.value.name, text, '已交给记账员办')
}

function confirmLine() {
  if (composing.value === 'watch' || composing.value === 'close') void act(composing.value)
}
</script>

<template>
  <MobileSheet v-model:open="open" :locked="busy" :title="item?.label" :subtitle="item ? [moduleLabel(item.module), shortTime(item.since)].filter(Boolean).join(' · ') : ''">
    <template #tag>
      <Badge v-if="tab" :theme="tab === 'watch' ? 'violet' : tab === 'duty' ? 'blue' : 'amber'">{{ ATTENTION_LABELS[tab] }}</Badge>
      <UiSourceTag v-if="attentionSource" :origin="attentionSource" />
    </template>
    <template v-if="item">
      <section v-if="asking" class="m-ask">
        <p class="m-ask__kicker">记账员问你 · {{ shortTime(asking.at) }}</p>
        <p class="m-ask__question">{{ questionBody(item, asking) }}</p>
        <div v-if="writable && asking.suggestions.length" class="m-ask__picks" role="radiogroup" aria-label="现成的答案">
          <button v-for="option in asking.suggestions" :key="option" type="button" role="radio" :aria-checked="reply === option" class="m-ask__pick" :class="{ 'm-ask__pick--on': reply === option, 'm-ask__pick--quiet': isShelveOption(option) }" @click="reply = option">
            <span class="m-ask__pick-text">{{ option }}</span>
            <Badge v-if="option === recommendedOption(asking.suggestions)">推荐</Badge>
          </button>
        </div>
      </section>
      <section v-else-if="work" class="m-ask">
        <p class="m-ask__kicker">{{ work.state === 'dev' ? '程序在修' : work.state === 'working' && !work.until ? '交给记账员' : '记账员在办' }} · {{ shortTime(work.at) }} 起</p>
        <p class="m-ask__question">{{ work.text || '记账员还没记进度。' }}</p>
      </section>
      <AttentionReviewEntry v-if="item.status === 'Open' && !asking && reviewKey && hasPermission('messages.review')" :key="reviewKey + item.modified" :item-key="reviewKey" :readonly="!canAct || holderOf(item)?.duty" @settled="void readAll(); emit('close')" />
      <p v-else-if="item.reason || !item.review" class="m-reason">{{ item.reason || '这条没有写说明，看下面挂的单据。' }}</p>
      <MobileFacts :facts="facts" />
      <Button v-if="sale" variant="ghost" size="xs" @click="related.push({ doctype: 'Sales Invoice', name: item.referenceName! })">查看销售单</Button>
      <AttentionMessageEvidence v-if="messageSource" :key="messageKey" :source="messageSource" :pick="DIRECT_INTAKE_DECLARED && item.review ? item.reason : ''" @documents="messageDocs = $event" />
      <AttentionReference v-for="linked in linkedDocs" :key="`${linked.doctype}:${linked.name}`" v-bind="linked" />
      <HandOver v-if="canAct && item.status === 'Open'" :item="item" @done="void readAll(); emit('close')" />
      <!-- 点了“自己写一句”或要写原因的按钮才展开的多行回复框（也能按住说话）。 -->
      <div v-if="writable && composing && item.status === 'Open'" class="m-note-box">
        <Textarea
          v-if="composing === 'reply'"
          ref="lineInput"
          v-model="reply"
          :rows="3"
          size="md"
          variant="outline"
          class="m-field"
          placeholder="自己写一句回答"
          aria-label="你的回答"
          @input="resizeLineInput"
        />
        <Textarea
          v-else
          ref="lineInput"
          v-model="note"
          :rows="3"
          size="md"
          variant="outline"
          class="m-field"
          :placeholder="composing === 'watch' ? '写一句为什么只关注' : '写一句为什么结案'"
          aria-label="原因"
          @input="resizeLineInput"
        />
        <MobileHoldToTalk
          v-if="canUseVoice"
          compact
          label="按住说话"
          :state="voice.state.value"
          :text="liveVoiceText"
          :disabled="busy"
          @press="startVoice(composing === 'reply' ? 'reply' : 'note')"
          @release="voice.stop"
          @cancel="cancelVoice"
        />
        <p v-if="voice.error.value" class="m-voice-err" role="alert">{{ voice.error.value }}</p>
      </div>
    </template>
    <template v-if="writable && item && item.status === 'Open' && (asking || !item.review || ownerCloses(item))" #footer>
      <Button v-if="ownStep" variant="solid" size="md" class="m-btn" :href="ownStep.href" icon-right="lucide-arrow-right">{{ ownStep.label }}</Button>
      <Button v-if="uncertain" variant="outline" size="md" :disabled="busy" @click="recheck">重新核对回复</Button>
      <template v-else-if="composing === 'watch' || composing === 'close'">
        <Button variant="solid" size="md" class="m-btn" :disabled="busy || !note.trim()" @click="confirmLine">{{ busy ? '正在记…' : composing === 'watch' ? '确认转为关注' : '确认结案' }}</Button>
        <Button variant="ghost" size="xs" class="m-btn m-btn--link" :disabled="busy" @click="composing = null">取消</Button>
      </template>
      <template v-else-if="asking">
        <Button v-if="reply.trim()" variant="solid" size="md" class="m-btn" :disabled="busy" @click="answer">{{ busy ? '正在记…' : '回答' }}</Button>
        <Button v-if="composing !== 'reply'" variant="ghost" size="xs" class="m-btn m-btn--link" :disabled="busy" @click="openLine('reply')">自己写一句</Button>
        <Button v-if="ownerCloses(item)" variant="outline" size="md" class="m-btn" :disabled="busy" @click="openLine('close')">结案</Button>
      </template>
      <div v-else class="m-btn-row">
        <Button v-if="item.watchReason" variant="outline" size="md" class="m-btn" :disabled="busy" @click="act('restore')">恢复为异常</Button>
        <Button v-else-if="!item.watched && !item.review && !holderOf(item)?.duty" variant="outline" size="md" class="m-btn" :disabled="busy" @click="openLine('watch')">转为关注</Button>
        <Button v-if="ownerCloses(item) || !item.watchReason && !holderOf(item)?.duty" variant="outline" size="md" class="m-btn" :disabled="busy" @click="openLine('close')">{{ ownerCloses(item) ? '结案' : '让记账员结案' }}</Button>
      </div>
    </template>
  </MobileSheet>
  <MobileSheet :open="Boolean(doc)" :title="doc ? salesDocLabel[doc.doctype] : ''" :depth="related.length" @update:open="related.pop()">
    <Button variant="ghost" size="xs" @click="related.pop()">返回上一张</Button>
    <SalesDocumentDetail v-if="doc" :key="doc.doctype + doc.name" v-bind="doc" @open="(doctype, name) => related.push({ doctype, name })" />
  </MobileSheet>
</template>

<style scoped>
.m-ask { display: flex; flex-direction: column; gap: var(--ds-space-3); }
.m-ask__kicker { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-ask__question { margin: calc(var(--ds-space-2) * -1) 0 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; }
.m-ask__picks { display: flex; flex-direction: column; gap: var(--ds-space-2); }
.m-ask__pick { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-3); min-height: 46px; padding: 10px 14px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); text-align: left; overflow-wrap: anywhere; cursor: pointer; -webkit-tap-highlight-color: transparent; transition: border-color var(--ds-motion-mid) var(--ds-ease-out), background var(--ds-motion-mid) var(--ds-ease-out); }
.m-ask__pick:active { background: var(--ds-card-soft); }
.m-ask__pick::after { flex: none; width: 18px; height: 18px; border: 1.5px solid var(--ds-line-strong); border-radius: 50%; content: ''; transition: border var(--ds-motion-mid) var(--ds-ease-out); }
.m-ask__pick--on { border-color: var(--ds-accent); background: var(--ds-card-soft); }
.m-ask__pick--on::after { border: 5.5px solid var(--ds-accent); }
/* “先挂着”画轻：不铺底、淡边淡字，和要他定的几项分开；推荐标签不被挤窄。 */
.m-ask__pick--quiet { min-height: 40px; border-color: var(--ds-line); background: transparent; color: var(--ds-secondary); }
.m-ask__pick-text { flex: 1 1 auto; min-width: 0; }
.m-ask__pick .rounded-full { flex: none; }
.m-reason { margin: 0; color: var(--ds-secondary); white-space: pre-wrap; }
:deep(.m-field) { min-height: 76px; max-height: 200px; font-size: 16px; overflow-y: auto; field-sizing: content; }
.m-note-box { display: flex; flex-direction: column; gap: var(--ds-space-3); }
.m-voice-err { margin: calc(var(--ds-space-1) * -1) 0 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.m-btn { width: 100%; min-height: 48px; font-size: var(--ds-fs-body); }
.m-btn--link { min-height: 40px; margin: 0; }
.m-btn-row { display: flex; gap: var(--ds-space-2); }
.m-btn-row .m-btn { flex: 1 1 0; min-width: 0; }
</style>
