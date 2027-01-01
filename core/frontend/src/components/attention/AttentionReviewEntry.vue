<script setup lang="ts">
// 读单停下来、等人点的一张单（通用版）：缺什么、读到了什么、点哪个，电脑工作台和手机待办同一份。
// 能改哪几栏、账上有没有这家由后端按这张单现算（待办处理预览的 entry），页面不自己判；记账用点的人本人的账本权限。
import { computed, reactive, ref, watch } from 'vue'
import { Button, Select, TextInput, toast } from 'frappe-ui'
import UiDateField from '@/components/ui/UiDateField.vue'
import UiLinkPicker from '@/components/ui/UiLinkPicker.vue'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import AttentionMessageEvidence from './AttentionMessageEvidence.vue'
import { linkTargets, type LinkTarget } from '@/erpnext/entry'
import { STILL_ASKED, actionError, executeAttentionAction, readReviewEntry, type ReviewEntry } from '@/erpnext/attention'
import { pageWrite } from '@/erpnext/session'

const props = defineProps<{ itemKey: string; readonly?: boolean }>()
const emit = defineEmits<{ settled: [] }>()

const entry = ref<ReviewEntry | null>(null)
const statement = computed(() => Boolean(entry.value?.originals))
const values = reactive<Record<string, string>>({})
const codes = reactive<Record<string, string>>({})
const busy = ref('')
const error = ref('')
const text = (value: unknown) => value == null ? '' : String(value)

// 这一栏存的就是账上的单号、仓名（原单、不良品仓、科目），不是名字：框里的值能删空。
// 为什么：订单挑错了记不进去，这栏只能换不能空，单子就卡在卡上（#4795）。
const isCode = (field: ReviewEntry['fields'][number]) => field.code_path === field.path

async function load(keepError = false) {
  const key = props.itemKey
  if (!keepError) error.value = ''
  try {
    const read = await readReviewEntry(key)
    if (key !== props.itemKey) return
    if (!read) throw new Error('这张待审已经变了，请刷新后再看。')
    entry.value = read
    for (const values_ of [values, codes]) for (const path of Object.keys(values_)) delete values_[path]
    for (const field of read.fields) (isCode(field) ? codes : values)[field.path] = text(field.value) || text(field.suggested)
  } catch (reason) {
    if (key === props.itemKey) error.value = actionError(reason) || '这张单暂时没读到，请再试一次。'
  }
}
watch([() => props.itemKey, pageWrite], () => { entry.value = null; if (pageWrite.value) void load() }, { immediate: true })

const edits = computed(() => Object.fromEntries((entry.value?.fields || []).filter((field) => isCode(field) ? codes[field.path] !== text(field.value)
  : values[field.path] !== text(field.value) || codes[field.path])
  .flatMap((field) => isCode(field) ? [[field.path, codes[field.path] || null]] : [
    [field.path, field.sums === 'part' && !values[field.path] ? null : field.type === 'number' ? Number(values[field.path]) : values[field.path]?.trim() || null],
    ...(field.code_path && codes[field.path] ? [[field.code_path, codes[field.path]]] : []),
  ])))
const isPick = (type: string): type is LinkTarget => (linkTargets as readonly string[]).includes(type)
// 账上没有这家、没有这件货时：没从账上另挑，就是按写着的名字建档。名字读错了先改对再建。
const creating = computed(() => (entry.value?.unknown || []).filter((row) => !codes[row.name_path]))
const changed = computed(() => Object.keys(edits.value).length > 0)
const invalid = computed(() => (entry.value?.fields || []).some((field) => field.type === 'number' && changed.value
  && values[field.path] !== text(field.value) && !(field.sums === 'part' && !values[field.path]) && !/^-?\d+(\.\d{1,6})?$/.test(values[field.path] || '')))
// 合计对不上时问每行实际多少钱：各行加起来等于合计才能点；读错了改别的栏、不填这几格也行。两句现成的填法后端算好。
const amounts = computed(() => {
  const read = (sums: string) => (entry.value?.fields || []).filter((field) => field.sums === sums).map((field) => values[field.path]?.trim() || '')
  const parts = read('part')
  const sum = parts.reduce((total, value) => total + Math.round(Number(value) * 100), 0)
  return entry.value?.answers ? { filled: parts.some(Boolean), blank: parts.includes(''), sum: sum / 100, gap: (Math.round(Number(read('total')[0] || 0) * 100) - sum) / 100 } : null
})
const unsettled = computed(() => Boolean(amounts.value && (amounts.value.filled ? amounts.value.gap || amounts.value.blank : !changed.value)))
// 改了数量、单价、换了订单，前面填的各行金额和两句现成的都是照旧数算的：清掉、不给点，由写账程序拿新数重核。
const recounts = (path: string) => /\/(qty|rate|rejected_qty|original)$/.test(path)
const recounted = computed(() => Object.keys(edits.value).some(recounts))
function retype(path: string) { if (amounts.value && recounts(path)) for (const field of entry.value!.fields) if (field.sums === 'part') values[field.path] = '' }
function fill(answer: Record<string, number>) { for (const [path, value] of Object.entries(answer)) values[path] = text(value) }

async function settle(action: 'apply_as_is' | 'edit' | 'create_party' | 'ignore_source' | 'acknowledge' | 'reread') {
  if (busy.value || !pageWrite.value || props.readonly) return
  busy.value = action
  error.value = ''
  try {
    const result = await executeAttentionAction(props.itemKey, action, undefined,
      action === 'edit' || action === 'create_party' ? edits.value : undefined, entry.value?.modified)
    if (result?.status !== 'applied' || !(result.readback?.verified ?? result.readback?.formal_readback_verified)) {
      // 待审单跟着改写了的，缺什么重读后在上面；整件撤回的，上面还是旧的，在这里说。对账单再核一遍就是为了往下走，不说没办成。
      await load(true)
      if (!error.value && result?.status === 'still_blocked' && result.reasons?.length && entry.value) entry.value.reasons = result.reasons
      error.value ||= statement.value ? '仍有疑问，请核对上面的原件和明细。' : STILL_ASKED
      return
    }
    toast.success(action === 'reread' ? '已排上重读，一两分钟后再回来看。' : action === 'ignore_source' || action === 'acknowledge' ? (entry.value?.documents ? '好，收掉了。' : '好，这张不入账。') : statement.value ? '已归档，账没有动。' : '已入账，已核对正式记录。')
    emit('settled')
  } catch (reason: any) {
    error.value = actionError(reason) || '这次没办成，请刷新后再试。'
    if (entry.value?.modified && reason?.response?.status === 409) await load(true)
  } finally {
    busy.value = ''
  }
}
</script>

<template>
  <section v-if="pageWrite" class="review-entry" aria-label="等你点的单">
    <template v-if="entry">
      <strong v-if="entry.reasons.length && !entry.todo && !entry.documents">要您定什么</strong>
      <p v-for="reason in entry.reasons" :key="reason" class="review-entry__reason">{{ reason }}</p>
      <div v-if="entry.quick && !readonly" class="review-entry__actions">
        <Button v-for="action in entry.quick" :key="action.action_id" :variant="action.action_id === 'apply_as_is' ? 'solid' : 'outline'" size="md" :disabled="Boolean(busy)" @click="settle(action.action_id)">{{ action.label }}</Button>
      </div>
      <template v-else-if="!readonly">
      <ErpnextOriginals v-for="name in entry.originals" :key="name" doctype="File" :name="name" readonly label="所选原件" />
      <AttentionMessageEvidence v-for="id in entry.messages" :key="id" :source="{ messageId: id }" />
      <ErpnextOriginals v-if="entry.todo" doctype="ToDo" :name="entry.todo" />
      <NativeDocEditPanel v-for="[doctype, name] in entry.documents" :key="name" :doctype="doctype" :name="name" :label="`更正或作废 ${name}`" />
      <div v-if="entry.fields.length" class="review-entry__fields">
        <label v-for="row in creating" :key="row.name_path" class="review-entry__field">
          <span>{{ row.label }}</span>
          <TextInput size="md" variant="outline" v-model="values[row.name_path]" :aria-label="row.label" />
        </label>
        <component :is="field.type === 'date' || field.path === '/bank_account' ? 'div' : 'label'" v-for="field in entry.fields" :key="field.path" class="review-entry__field">
          <span>{{ field.label }}</span>
          <UiLinkPicker v-if="isPick(field.type)" v-model="codes[field.path]!" :doctype="field.type" include-services :company="field.company" :party="values['/customer_name'] || values['/supplier_name']"
            :label="values[field.path]" :placeholder="creating.some((row) => row.name_path === field.path) ? `账上已有的，在这里挑` : !isCode(field) && values[field.path] || `搜账上的${field.label}`" :aria-label="field.label"
            @picked="values[field.path] = $event.label; retype(field.path)" />
          <UiDateField v-else-if="field.type === 'date'" v-model="values[field.path]" :aria-label="field.label" />
          <span v-else-if="field.path === '/bank_account'" class="review-entry__actions">
            <Button v-for="option in field.options" :key="option.value" variant="outline" size="md" :disabled="Boolean(busy)"
              @click="values[field.path] = option.value; settle('edit')">{{ option.label }}</Button>
          </span>
          <Select v-else-if="field.options" v-model="values[field.path]" size="md" variant="outline" placeholder="请选一个" :aria-label="field.label" :options="[{ value: '', label: '请选一个' }, ...field.options]" />
          <TextInput v-else size="md" variant="outline" v-model="values[field.path]" :inputmode="field.type === 'number' ? 'decimal' : undefined" :aria-label="field.label" @input="retype(field.path)" />
        </component>
      </div>
      <p v-if="amounts?.filled" :class="{ 'review-entry__error': amounts.gap }">各行加起来 {{ amounts.sum }} 元，{{ amounts.gap ? `和合计差 ${amounts.gap} 元` : amounts.blank ? '还有没填的，白送的填 0' : '和合计一样' }}</p>
      <div v-if="amounts" class="review-entry__actions">
        <Button v-for="(answer, said) in entry.answers!" :key="said" variant="outline" size="md" :disabled="Boolean(busy) || recounted" @click="fill(answer)">{{ said }}</Button>
      </div>
      <div class="review-entry__actions">
        <Button v-if="entry.read_failed" variant="solid" size="md" :disabled="Boolean(busy)" @click="settle('reread')">{{ busy === 'reread' ? '正在排队…' : '重读' }}</Button>
        <Button v-else-if="creating.length" variant="solid" size="md" :disabled="Boolean(busy) || invalid || creating.some((row) => !values[row.name_path]?.trim())" @click="settle('create_party')">
          {{ busy === 'create_party' ? '正在建档…' : '建档并记这张单' }}
        </Button>
        <Button v-else-if="!entry.nothing_to_record && entry.fields[0]?.path !== '/bank_account'" variant="solid" size="md" :disabled="Boolean(busy) || invalid || unsettled" @click="settle(changed || entry.todo ? 'edit' : 'apply_as_is')">
          {{ busy && busy !== 'ignore_source' ? '正在办…' : entry.confirm && changed ? '再核一遍' : entry.confirm || (changed ? '按改过的入账' : '按原样入账') }}
        </Button>
        <Button v-if="entry.confirm !== '归档'" variant="outline" size="md" :disabled="Boolean(busy)" @click="settle('ignore_source')">{{ entry.documents ? '看过了，收掉' : entry.nothing_to_record ? '知道了，不用记' : entry.todo ? '不同意' : '不入账' }}</Button>
        <Button v-if="changed && !entry.todo" variant="ghost" size="xs" :disabled="Boolean(busy)" @click="load()">改回原样</Button>
      </div>
      </template>
    </template>
    <p v-if="error" :class="error === STILL_ASKED ? 'review-entry__reason' : 'review-entry__error'" role="alert">{{ error }}</p>
    <Button v-if="error && !entry" variant="ghost" size="xs" @click="load()">再读一次</Button>
  </section>
</template>

<style scoped>
.review-entry { display: grid; gap: var(--ds-space-3); width: 100%; }
.review-entry p { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.review-entry__reason { color: var(--ds-text); }
.review-entry__fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: var(--ds-space-2) var(--ds-space-3); }
.review-entry__field { display: grid; gap: 4px; min-width: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.review-entry__actions { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); }
.review-entry__error { color: var(--ds-danger); font-size: var(--ds-fs-caption); }
</style>
