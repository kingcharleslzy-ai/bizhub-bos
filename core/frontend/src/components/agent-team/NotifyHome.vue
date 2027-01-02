<script setup lang="ts">
// 总管 → 主动发消息：上面发什么，一种一行（含规则页新增的单据提醒）；下面谁在收，一人一行。
// 只有真出了毛病才在最上面说一句；后台连不上时照常显示毛病和现有设置，只有真没接任何渠道时才提示去连接器。
import { computed, onMounted } from 'vue'
import { Alert, Button, Switch } from 'frappe-ui'
import { useRoute } from 'vue-router'
import UiCard from '../ui/UiCard.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import UiPageHeader from '../ui/UiPageHeader.vue'
import CustomizeRow from '../customize/CustomizeRow.vue'
import { canEditMessages, kindsFor, loaded, loadError, loading, loadMessages, messages, nameOf, saving, staleNotice, toggleKind, viaText, whoText } from './notifyMessages'

const route = useRoute()
const canWrite = computed(canEditMessages)
const to = (extra: Record<string, string>) => ({ query: { ...route.query, ...extra } })
onMounted(() => { void loadMessages() })
</script>

<template>
  <UiPageHeader title="主动发消息" />
  <UiCard v-if="!loaded && loadError">
    <UiEmpty :text="loadError"><Button variant="outline" size="md" @click="loadMessages(true)">再读一次</Button></UiEmpty>
  </UiCard>
  <UiCard v-else-if="!loaded && loading"><UiEmpty text="正在读…" /></UiCard>
  <template v-else>
    <Alert v-if="staleNotice" theme="amber" :title="staleNotice" />
    <Alert v-for="problem in messages.problems" :key="problem" theme="red" :title="problem" />
    <UiCard v-if="!messages.channels.length && !messages.problems.length">
      <UiEmpty text="还没接能主动发消息的渠道，先接上飞书、钉钉或邮件">
        <Button variant="outline" size="md" route="/customize/connectors" icon-right="lucide-arrow-right">去连接器</Button>
      </UiEmpty>
    </UiCard>
    <template v-else>
      <UiCard title="发什么" class="customize-card">
        <ul>
          <CustomizeRow v-for="kind in messages.kinds" :key="kind.key" :title="kind.name" :note="`${kind.when.text} · ${whoText(kind)}`"
            :side="!canWrite ? (kind.enabled ? '发' : '停着') : ''" :to="to({ kind: kind.key })">
            <Switch v-if="canWrite" :model-value="kind.enabled" :disabled="saving" :aria-label="`${kind.name}发不发`"
              @update:model-value="(on: boolean) => void toggleKind(kind, on)" />
          </CustomizeRow>
        </ul>
      </UiCard>
      <UiCard title="谁在收" class="customize-card">
        <ul>
          <CustomizeRow v-for="who in messages.people" :key="who.user" :title="nameOf(who)" :note="viaText(who)" :side="`收 ${kindsFor(who).length} 样`" :to="to({ person: who.user })" />
          <CustomizeRow v-if="canWrite && messages.channels.length" title="加一个人" :to="to({ person: 'new' })" />
        </ul>
      </UiCard>
    </template>
  </template>
</template>
