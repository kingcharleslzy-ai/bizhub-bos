<script setup lang="ts">
import { Button, Checkbox, Dialog } from 'frappe-ui'
import { computed, ref } from 'vue'
import {
  togglePwaNotifications,
  updatePwaNotificationTopics,
  type PwaNotificationState,
  type PwaNotificationTopic,
} from '../pwaNotifications'

const props = defineProps<{ state: PwaNotificationState }>()
const open = ref(false)

const topicMeta: Record<PwaNotificationTopic, { label: string; detail: string }> = {
  system_critical: { label: '系统严重故障', detail: '正式运行健康确认的关键服务中断' },
  urgent_attention: { label: '重要业务风险', detail: '结构冲突、客户交付与高价值资产风险' },
  review_required: { label: '待人工复核', detail: '5 分钟内相关待复核消息合并提醒' },
}

// 客户端里同一个开关和类别，由客户端弹系统通知：只有这两类，说明按客户端的提醒方式写。
const desktopTopicMeta: Partial<Record<PwaNotificationTopic, { label: string; detail: string }>> = {
  review_required: { label: '要你处理', detail: '新增一件要你处理的事时提醒，点通知直接打开' },
  urgent_attention: { label: '紧急异常', detail: '出现紧急异常时提醒，点通知直接打开' },
}

const visibleTopics = computed(() => props.state.allowedTopics.map((key) => ({
  key,
  ...((props.state.desktop && desktopTopicMeta[key]) || topicMeta[key]),
})))

function openDialog() { open.value = true }
// 外壳的账户菜单从菜单项里直接打开这个设置（不一定放触发按钮）。
defineExpose({ open: openDialog })

async function toggle() {
  await togglePwaNotifications()
}

async function changeTopic(topic: PwaNotificationTopic, checked: boolean) {
  const selected = new Set(props.state.topics)
  if (checked) selected.add(topic)
  else selected.delete(topic)
  await updatePwaNotificationTopics([...selected])
}

</script>

<template>
  <slot name="trigger" :open="openDialog" />
  <Dialog v-model:open="open" title="通知设置">
    <p class="text-p-base text-ink-gray-7">{{ state.enabled ? '当前设备已接收所选类别' : '当前设备尚未开启系统通知' }}</p>
    <div class="pwa-notification-master">
      <span><strong>系统通知</strong><small>{{ state.message }}</small></span>
      <Button variant="outline" :disabled="state.busy || state.phase === 'denied' || state.phase === 'unsupported'" @click="toggle">{{ state.busy ? '处理中' : state.enabled ? '关闭' : '开启' }}</Button>
    </div>
    <div class="pwa-notification-topics" :aria-disabled="!state.enabled">
      <Checkbox v-for="topic in visibleTopics" :key="topic.key" :label="topic.label" :description="topic.detail"
        :model-value="state.topics.includes(topic.key)" :disabled="!state.enabled || state.busy" @update:model-value="changeTopic(topic.key, $event)" />
    </div>
  </Dialog>
</template>

<style scoped>
.pwa-notification-master { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 16px 0; border-bottom: 1px solid var(--ds-line); }
.pwa-notification-master span { min-width: 0; display: grid; gap: 3px; }
.pwa-notification-master strong { font-size: 14px; font-weight: 650; }
.pwa-notification-master small { color: var(--ds-muted); font-size: 12px; line-height: 1.45; }
.pwa-notification-topics { display: grid; gap: 18px; padding: 14px 0; }
</style>
