<script setup lang="ts">
// 总管 → 谁能问它：系统里按账号（成员和权限里管），微信、飞书、钉钉里按“谁在收”那份名单，一人一个开关。
import { computed, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import { Alert, Button, Switch } from 'frappe-ui'
import UiCard from '../ui/UiCard.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import UiPageHeader from '../ui/UiPageHeader.vue'
import CustomizeRow from '../customize/CustomizeRow.vue'
import { openSettings } from '@/composables/settingsWindow'
import { canAsk, canEditMessages, cannotAskText, loaded, loadError, loading, loadMessages, messages, nameOf, saving, staleNotice, toggleAsk, viaText } from './notifyMessages'

const route = useRoute()
const canWrite = computed(canEditMessages)
onMounted(() => { void loadMessages() })
</script>

<template>
  <UiPageHeader title="谁能问它" />
  <Alert v-if="staleNotice" theme="amber" :title="staleNotice" />
  <UiCard v-if="!loaded && loadError">
    <UiEmpty :text="loadError"><Button variant="outline" size="md" @click="loadMessages(true)">再读一次</Button></UiEmpty>
  </UiCard>
  <UiCard v-else-if="!loaded && loading"><UiEmpty text="正在读…" /></UiCard>
  <UiCard v-else class="customize-card">
    <ul>
      <CustomizeRow title="在系统里" note="老板和管理员的账号">
        <Button variant="ghost" size="xs" icon-right="lucide-arrow-right" @click="openSettings('team')">成员和权限</Button>
      </CustomizeRow>
      <CustomizeRow v-for="who in messages.people" :key="who.user" :title="nameOf(who)"
        :note="canAsk(who) ? `在${viaText(who)}里问 · 打开后，他在微信里能问到公司所有的账。` : cannotAskText(who)"
        :side="!canWrite && canAsk(who) ? (who.can_ask ? '能问' : '不能问') : ''">
        <Switch v-if="canWrite && canAsk(who)" :model-value="who.can_ask" :disabled="saving" :aria-label="`${who.name}能不能问`"
          @update:model-value="(on: boolean) => void toggleAsk(who, on)" />
      </CustomizeRow>
      <CustomizeRow v-if="canWrite && messages.channels.length" title="加一个人" :to="{ query: { ...route.query, at: 'push', person: 'new' } }" />
    </ul>
  </UiCard>
</template>
