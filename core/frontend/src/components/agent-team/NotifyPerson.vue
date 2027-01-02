<script setup lang="ts">
// 主动发消息 → 一个人：名字、从哪儿收、收哪几样（跟公司有关的下面直接勾哪几家）、能不能问总管、不再发给他。
// 名字、收法跟着他的账号和配对走，这页只看；要改名去成员和权限。
import { computed } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { Alert, Button, Checkbox, Switch } from 'frappe-ui'
import UiCard from '../ui/UiCard.vue'
import UiPageHeader from '../ui/UiPageHeader.vue'
import CustomizeField from '../customize/CustomizeField.vue'
import { requestCardAction } from '@/composables/useCardActions'
import {
  canAsk, canEditMessages, cannotAskText, companyName, entry, kindsFor, manyCompanies, messages, nameOf, pickCompany,
  picked, removePerson, saving, sendTo, staleNotice, toggleAsk, viaText, type Kind, type Person,
} from './notifyMessages'

const props = defineProps<{ who: Person }>()
const route = useRoute()
const router = useRouter()
const canWrite = computed(canEditMessages)
const readOnlyKind = (kind: Kind) => {
  const row = entry(kind, props.who.user)
  if (row?.invalid) return `${kind.name}（条件有误，请重选）`
  const only = manyCompanies() && kind.by_company ? (row?.companies || []).map(companyName) : []
  return only.length ? `${kind.name}（${only.join('、')}）` : kind.name
}
async function drop() {
  const { who } = props
  const kinds = kindsFor(who).map((kind) => kind.name).join('、')
  const done = await requestCardAction({
    title: `不再发给${who.name}`, description: kinds ? `${kinds}以后都不发给他${who.can_ask ? '，他也不能再问总管' : ''}。` : '以后不再发消息给他。',
    fields: [], confirmLabel: '不再发给他',
    run: () => removePerson(who),
  })
  if (done) void router.replace({ query: { ...route.query, person: undefined } })
}
</script>

<template>
  <UiPageHeader :title="nameOf(who)" />
  <Alert v-if="staleNotice" theme="amber" :title="staleNotice" />
  <UiCard>
    <CustomizeField label="从哪儿收"><p>{{ viaText(who) }}</p></CustomizeField>
    <CustomizeField label="收哪几样">
      <ul v-if="canWrite" class="notify-pick">
        <li v-for="kind in messages.kinds" :key="kind.key">
          <Checkbox :model-value="Boolean(entry(kind, who.user))" :disabled="saving" :label="entry(kind, who.user)?.invalid ? `${kind.name}（条件有误，请重选）` : kind.name" :description="kind.enabled ? kind.when.text : '这一种停着'"
            @update:model-value="(on: boolean) => void sendTo(kind, who, on)" />
          <span v-if="(manyCompanies() || entry(kind, who.user)?.invalid) && kind.by_company && entry(kind, who.user)">
            <Checkbox v-for="company in messages.companies" :key="company.id" :label="company.name" :disabled="saving" :model-value="picked(kind, who.user).includes(company.id)"
              @update:model-value="(on: boolean) => void pickCompany(kind, who, company.id, on)" />
          </span>
        </li>
      </ul>
      <p v-else>{{ kindsFor(who).map(readOnlyKind).join('、') || '没选' }}</p>
    </CustomizeField>
    <CustomizeField label="能问总管">
      <Switch v-if="canWrite && canAsk(who)" :model-value="who.can_ask" :disabled="saving" :label="who.can_ask ? '能问' : '不能问'"
        @update:model-value="(on: boolean) => void toggleAsk(who, on)" />
      <p v-else>{{ canAsk(who) ? (who.can_ask ? '能问' : '不能问') : cannotAskText(who) }}</p>
      <p v-if="canAsk(who)" class="notify-ask-note">打开后，他在微信里能问到公司所有的账。</p>
    </CustomizeField>
    <div v-if="canWrite" class="notify-actions">
      <Button variant="outline" size="md" theme="red" :disabled="saving" @click="drop">不再发给他</Button>
    </div>
  </UiCard>
</template>

<style scoped>
.notify-pick { display: grid; gap: var(--ds-space-3); margin: 0; padding: 0; list-style: none; }
.notify-pick li > span { display: flex; flex-wrap: wrap; gap: var(--ds-space-1) var(--ds-space-4); padding: var(--ds-space-1) 0 0 var(--ds-space-6); }
.notify-actions { padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); }
.notify-ask-note { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
</style>
