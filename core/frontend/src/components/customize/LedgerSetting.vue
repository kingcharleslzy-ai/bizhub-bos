<script setup lang="ts">
// 账本自带的一个开关（规则页点开那条里）：拨之前先说后果，存好马上生效、能撤回。
// 名单、叫法、后果都来自定制目录；存和撤回走账本官方保存（erpnext/write/official.ts），带单据改动时间。
import { ref } from 'vue'
import { Switch } from 'frappe-ui'
import { requestCardAction } from '../../composables/useCardActions'
import { saveOfficial, type OfficialStep } from '../../erpnext/write/official'
import { deskSiteUrl } from '../../erpnext/documents'
import { mayEdit } from '../../erpnext/rights'
import { desktopDeskRole } from '../settings/settingsSurface'
import type { RuleEdit, RuleItem } from '../rule-map/ruleMapTypes'
import { savedToast } from './savedToast'

type Item = RuleItem & { edit: RuleEdit }
const props = defineProps<{ item: Item }>()
const emit = defineEmits<{ changed: [] }>()

// 存下来由官方再判一次；这里只决定给不给拨，看的人看到的是现在的值。手机上只看不改，和设置同一口径。
const canEdit = () => mayEdit(props.item.doctype)
const busy = ref('')

const isOn = ({ edit }: Item) => (edit.type === 'yesno' ? edit.raw === 'Yes' : Boolean(Number(edit.raw)))
// 日期、名单去账本后台改；进不了后台的只看现在的值。
const byLedger = ({ edit }: Item) => edit.type === 'date' || edit.type === 'text'
const isSwitch = ({ edit }: Item) => edit.type === 'check' || edit.type === 'yesno'
function choices({ edit }: Item) {
  const list = Array.isArray(edit.options)
    ? edit.options.map(value => ({ value, label: `${value}%` }))
    : Object.entries(edit.options || {}).map(([value, label]) => ({ value, label }))
  const now = String(edit.type === 'percent' ? Number(edit.raw || 0) : edit.raw || '')
  // 现在存的值不在常用几档里（比如 2%）也照样列出来，不显示成空的。
  return list.some(choice => choice.value === now) ? list : [{ value: now, label: edit.type === 'percent' ? `${now}%` : now || '没设' }, ...list]
}
const current = (item: Item) => String(item.edit.type === 'percent' ? Number(item.edit.raw || 0) : item.edit.raw || '')

async function change(item: Item, raw: unknown, label: string) {
  const { edit } = item
  const step: OfficialStep = { op: 'update', doctype: item.doctype, name: item.doctype, modified: edit.modified,
    values: { [edit.field]: raw }, before: { [edit.field]: edit.raw } }
  let undo: OfficialStep[] = []
  busy.value = edit.key
  try {
    const saved = await requestCardAction({
      title: `${item.title}：${label}`, description: edit.impact[String(raw)] || edit.impact['*'], fields: [], confirmLabel: '确认',
      run: async () => { undo = await saveOfficial([step]) },
    })
    emit('changed')
    if (saved) savedToast(`“${item.title}”已改成：${label}`, undo, () => emit('changed'))
  } finally {
    busy.value = ''
  }
}
const toggle = (item: Item, on: boolean) => change(item, item.edit.type === 'yesno' ? (on ? 'Yes' : 'No') : Number(on), on ? '开' : '关')
function pick(item: Item, event: Event) {
  const box = event.target as HTMLSelectElement
  const value = box.value
  // 先退回现在的值，确认存好、重读回来才变：点了取消不会停在没存的那一项上。
  box.value = current(item)
  void change(item, item.edit.type === 'percent' ? Number(value) : value, choices(item).find(choice => choice.value === value)?.label || value)
}
</script>

<template>
  <template v-if="!canEdit()"><b v-if="!isSwitch(item)">{{ item.value }}</b></template>
  <b v-else-if="byLedger(item) && !desktopDeskRole()">{{ item.value || '没设' }}</b>
  <a v-else-if="byLedger(item)" :href="deskSiteUrl(`/desk/${item.doctype.toLowerCase().replace(/ /g, '-')}`)" target="_blank" rel="noopener">{{ item.value || '没设' }}，去账本里改</a>
  <Switch v-else-if="isSwitch(item)" :model-value="isOn(item)" :disabled="Boolean(busy)" :aria-label="item.title" @update:model-value="toggle(item, $event)" />
  <select v-else :value="current(item)" :disabled="Boolean(busy)" :aria-label="item.title" @change="pick(item, $event)">
    <option v-for="choice in choices(item)" :key="choice.value" :value="choice.value">{{ choice.label }}</option>
  </select>
</template>

<style scoped>
select { min-height: 32px; padding: 0 var(--ds-space-2); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; }
</style>
