<script setup lang="ts">
// 主动发消息 → 一种消息：发不发、几点发（有事才发的不能改点）、发给谁（勾人；跟公司有关的再勾收哪几家），
// 上一次发出去的原文（读历史收件人不随当前设置变），先发一条给我看看（只发给点的人自己）。
import { computed, ref } from 'vue'
import { Alert, Button, Checkbox, Switch, TimePicker } from 'frappe-ui'
import UiCard from '../ui/UiCard.vue'
import UiFold from '../ui/UiFold.vue'
import UiPageHeader from '../ui/UiPageHeader.vue'
import CustomizeField from '../customize/CustomizeField.vue'
import {
  canEditMessages, entry, isRuleKind, listToText, manyCompanies, messages, nameOf, pickCompany, picked, retimeKind,
  RULE_WHO_TEXT, saving, sendTo, staleNotice, toggleKind, tryKind, viaText, whoText, type Kind,
} from './notifyMessages'

const props = defineProps<{ kind: Kind }>()
const canWrite = computed(canEditMessages)
const trying = ref(false)
const year = String(new Date().getFullYear())
const lastAt = computed(() => {
  const raw = props.kind.last?.at || ''
  return raw.startsWith(`${year}-`) ? raw.slice(5) : raw
})
const lastTo = computed(() => listToText(props.kind.last?.to || [], '', true))
const readOnlyWho = computed(() => (isRuleKind(props.kind) && props.kind.to.length ? `${RULE_WHO_TEXT}；另发给 ${whoText(props.kind)}` : whoText(props.kind)))
function retime(at: string) {
  const time = at.slice(0, 5)
  if (time && time !== props.kind.when.time) void retimeKind(props.kind, time)
}
async function previewSend() {
  if (trying.value) return
  trying.value = true
  try { await tryKind(props.kind) } finally { trying.value = false }
}
</script>

<template>
  <UiPageHeader :title="kind.name" />
  <Alert v-if="staleNotice" theme="amber" :title="staleNotice" />
  <UiCard>
    <CustomizeField label="讲什么"><p>{{ kind.about }}</p></CustomizeField>
    <CustomizeField label="发不发">
      <Switch v-if="canWrite" :model-value="kind.enabled" :disabled="saving" :label="kind.enabled ? '发' : '不发'"
        @update:model-value="(on: boolean) => void toggleKind(kind, on)" />
      <p v-else>{{ kind.enabled ? '发' : '不发' }}</p>
    </CustomizeField>
    <CustomizeField label="什么时候发" :for="canWrite && kind.when.time ? 'notify-when' : undefined">
      <TimePicker v-if="canWrite && kind.when.time" id="notify-when" size="md" variant="outline" placeholder="选时间" :disabled="saving" :model-value="kind.when.time" @update:model-value="retime" />
      <p v-else>{{ kind.when.text }}</p>
    </CustomizeField>
    <CustomizeField label="发给谁">
      <template v-if="canWrite && messages.people.length">
        <p v-if="isRuleKind(kind)" class="notify-rule-note">{{ RULE_WHO_TEXT }}，也可以在这里再加人</p>
        <ul class="notify-pick">
          <li v-for="who in messages.people" :key="who.user">
            <Checkbox :model-value="Boolean(entry(kind, who.user))" :disabled="saving"
              :label="`${nameOf(who)} · ${viaText(who)}${entry(kind, who.user)?.invalid ? '（条件有误，请重选）' : ''}`"
              @update:model-value="(on: boolean) => void sendTo(kind, who, on)" />
            <span v-if="(manyCompanies() || entry(kind, who.user)?.invalid) && kind.by_company && entry(kind, who.user)">
              <Checkbox v-for="company in messages.companies" :key="company.id" :label="company.name" :disabled="saving" :model-value="picked(kind, who.user).includes(company.id)"
                @update:model-value="(on: boolean) => void pickCompany(kind, who, company.id, on)" />
            </span>
          </li>
        </ul>
      </template>
      <p v-else>{{ readOnlyWho }}</p>
    </CustomizeField>
    <CustomizeField label="上一次">
      <UiFold v-if="kind.last" :title="lastTo ? `${lastAt} 发给 ${lastTo}` : lastAt" note="看原文"><p class="notify-text">{{ kind.last.text }}</p></UiFold>
      <p v-else>还没发过</p>
    </CustomizeField>
    <div v-if="canWrite" class="notify-actions">
      <Button variant="outline" size="md" :disabled="trying" @click="previewSend">{{ trying ? '正在发…' : '先发一条给我看看' }}</Button>
    </div>
  </UiCard>
</template>

<style scoped>
.notify-pick { display: grid; gap: var(--ds-space-3); margin: 0; padding: 0; list-style: none; }
.notify-pick li > span { display: flex; flex-wrap: wrap; gap: var(--ds-space-1) var(--ds-space-4); padding: var(--ds-space-1) 0 0 var(--ds-space-6); }
.notify-rule-note { margin: 0 0 var(--ds-space-2); color: var(--ds-secondary); }
.notify-text { margin: 0; color: var(--ds-secondary); white-space: pre-line; }
.notify-actions { padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); }
</style>
