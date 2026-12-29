<script setup lang="ts">
// 读单停下来、等人点的一张单（通用版）：缺什么、读到了什么、点哪个，电脑工作台和手机待办同一份。
// 能改哪几栏、账上有没有这家由后端按这张单现算（待办处理预览的 entry），页面不自己判；记账用点的人本人的账本权限。
import { computed, reactive, ref, watch } from 'vue'
import { toast } from 'frappe-ui'
import UiButton from '@/components/ui/UiButton.vue'
import UiDateField from '@/components/ui/UiDateField.vue'
import UiLinkPicker from '@/components/ui/UiLinkPicker.vue'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import AttentionMessageEvidence from './AttentionMessageEvidence.vue'
import { linkTargets, type LinkTarget } from '@/erpnext/entry'
import { actionError, executeAttentionAction, readReviewEntry, type ReviewEntry } from '@/erpnext/attention'

const props = defineProps<{ itemKey: string }>()
const emit = defineEmits<{ settled: [] }>()

const entry = ref<ReviewEntry | null>(null)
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
    entry.value = read
    for (const values_ of [values, codes]) for (const path of Object.keys(values_)) delete values_[path]
    for (const field of read.fields) (isCode(field) ? codes : values)[field.path] = text(field.value || field.suggested)
  } catch (reason) {
    if (key === props.itemKey) error.value = actionError(reason) || '这张单暂时没读到，请再试一次。'
  }
}
watch(() => props.itemKey, () => { entry.value = null; void load() }, { immediate: true })

const edits = computed(() => Object.fromEntries((entry.value?.fields || []).filter((field) => isCode(field) ? codes[field.path] !== text(field.value)
  : values[field.path] !== text(field.value) || codes[field.path])
  .flatMap((field) => isCode(field) ? [[field.path, codes[field.path] || null]] : [
    [field.path, field.type === 'number' ? Number(values[field.path]) : values[field.path]?.trim() || null],
    ...(field.code_path && codes[field.path] ? [[field.code_path, codes[field.path]]] : []),
  ])))
const isPick = (type: string): type is LinkTarget => (linkTargets as readonly string[]).includes(type)
// 账上没有这家、没有这件货时：没从账上另挑，就是按写着的名字建档。名字读错了先改对再建。
const creating = computed(() => (entry.value?.unknown || []).filter((row) => !codes[row.name_path]))
const changed = computed(() => Object.keys(edits.value).length > 0)
const invalid = computed(() => (entry.value?.fields || []).some((field) => field.type === 'number' && changed.value
  && values[field.path] !== text(field.value) && !/^-?\d+(\.\d{1,6})?$/.test(values[field.path] || '')))

async function settle(action: 'apply_as_is' | 'edit' | 'create_party' | 'ignore_source' | 'reread') {
  if (busy.value) return
  busy.value = action
  error.value = ''
  try {
    const result = await executeAttentionAction(props.itemKey, action, undefined, action === 'edit' || action === 'create_party' ? edits.value : undefined)
    if (result?.status !== 'applied' || !result.readback?.formal_readback_verified) {
      // 待审单跟着改写了的，缺什么重读后在上面；整件撤回的，上面还是旧的，在这里说。对账单再核一遍就是为了往下走，不说没办成。
      const button = entry.value?.confirm ? '' : { apply_as_is: '按原样入账', edit: '按改过的入账', create_party: '建档并记这张单', ignore_source: '不入账', reread: '重读' }[action]
      error.value = (button && `“${button}”没办成：`) + (result?.status === 'still_blocked' && result.reasons?.join('\n') || '还没记上，缺的写在上面，补好再点一次。')
      await load(true)
      return
    }
    toast.success(action === 'reread' ? '已排上重读，一两分钟后再回来看。' : action === 'ignore_source' ? (entry.value?.documents ? '好，收掉了。' : '好，这张不入账。') : entry.value?.confirm && !entry.value.todo ? '已归档，账没有动。' : '已入账，已核对正式记录。')
    emit('settled')
  } catch (reason) {
    error.value = actionError(reason) || '这次没办成，请刷新后再试。'
  } finally {
    busy.value = ''
  }
}
</script>

<template>
  <section class="review-entry" aria-label="等你点的单">
    <template v-if="entry">
      <AttentionMessageEvidence v-for="id in entry.messages" :key="id" :source="{ messageId: id }" />
      <ErpnextOriginals v-if="entry.todo" doctype="ToDo" :name="entry.todo" />
      <p v-for="reason in entry.reasons" :key="reason" class="review-entry__reason">{{ reason }}</p>
      <NativeDocEditPanel v-for="[doctype, name] in entry.documents" :key="name" :doctype="doctype" :name="name" :label="`更正或作废 ${name}`" />
      <div v-if="entry.fields.length" class="review-entry__fields">
        <label v-for="row in creating" :key="row.name_path" class="review-entry__field">
          <span>{{ row.label }}</span>
          <input v-model="values[row.name_path]" :aria-label="row.label" />
        </label>
        <component :is="field.type === 'date' ? 'div' : 'label'" v-for="field in entry.fields" :key="field.path" class="review-entry__field">
          <span>{{ field.label }}</span>
          <UiLinkPicker v-if="isPick(field.type)" v-model="codes[field.path]!" :doctype="field.type" include-services :company="field.company" :party="values['/customer_name'] || values['/supplier_name']"
            :label="values[field.path]" :placeholder="creating.some((row) => row.name_path === field.path) ? `账上已有的，在这里挑` : !isCode(field) && values[field.path] || `搜账上的${field.label}`" :aria-label="field.label"
            @picked="values[field.path] = $event.label" />
          <UiDateField v-else-if="field.type === 'date'" v-model="values[field.path]" :size="36" :aria-label="field.label" />
          <select v-else-if="field.options" v-model="values[field.path]" :aria-label="field.label">
            <option value="">请选一个</option>
            <option v-for="option in field.options" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
          <input v-else v-model="values[field.path]" :inputmode="field.type === 'number' ? 'decimal' : undefined" :aria-label="field.label" />
        </component>
      </div>
      <div class="review-entry__actions">
        <UiButton v-if="entry.read_failed" variant="primary" :disabled="Boolean(busy)" @click="settle('reread')">{{ busy === 'reread' ? '正在排队…' : '重读' }}</UiButton>
        <UiButton v-else-if="creating.length" variant="primary" :disabled="Boolean(busy) || invalid || creating.some((row) => !values[row.name_path]?.trim())" @click="settle('create_party')">
          {{ busy === 'create_party' ? '正在建档…' : '建档并记这张单' }}
        </UiButton>
        <UiButton v-else-if="!entry.nothing_to_record" variant="primary" :disabled="Boolean(busy) || invalid" @click="settle(changed || entry.todo ? 'edit' : 'apply_as_is')">
          {{ busy && busy !== 'ignore_source' ? '正在办…' : entry.confirm ? entry.confirm : changed ? '按改过的入账' : '按原样入账' }}
        </UiButton>
        <UiButton v-if="entry.confirm !== '归档'" :disabled="Boolean(busy)" @click="settle('ignore_source')">{{ entry.documents ? '看过了，收掉' : entry.nothing_to_record ? '知道了，不用记' : entry.todo ? '不同意' : '不入账' }}</UiButton>
        <UiButton v-if="changed && !entry.todo" variant="link" :disabled="Boolean(busy)" @click="load()">改回原样</UiButton>
      </div>
    </template>
    <p v-if="error" class="review-entry__error" role="alert">{{ error }}</p>
    <UiButton v-if="error && !entry" variant="link" @click="load()">再读一次</UiButton>
  </section>
</template>

<style scoped>
.review-entry { display: grid; gap: var(--ds-space-3); width: 100%; }
.review-entry p { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.review-entry__reason { color: var(--ds-text); }
.review-entry__fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: var(--ds-space-2) var(--ds-space-3); }
.review-entry__field { display: grid; gap: 4px; min-width: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.review-entry__field input, .review-entry__field select { box-sizing: border-box; width: 100%; min-height: 36px; padding: 0 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); }
.review-entry__actions { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); }
.review-entry__error { color: var(--ds-danger); font-size: var(--ds-fs-caption); }
</style>
