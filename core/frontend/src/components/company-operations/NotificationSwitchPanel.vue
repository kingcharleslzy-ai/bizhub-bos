<script setup lang="ts">
// 全公司的外发开关现在开没开：只给看得到消息、但开不了“定制 → 连接器”的账号（财务）照旧看一眼。
// 要拨在连接器里“老板微信”那一页，那里和这里读写的是同一份开关。
import { computed } from 'vue'
import { SettingsRow } from 'frappe-ui'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { liveRead } from '../../api'

const read = liveRead('/api/message-platform/notification-switches')
const switches = useReadResource({ key: () => read.key, fetcher: read.fetcher, background: true })
const text = (key: string) => {
  const state = switches.data.value?.data
  return state ? (state[key] ? '开着' : '关着') : switches.initialLoading.value ? '读取中…' : '没读到'
}
</script>

<template>
  <SettingsRow title="运行严重告警" description="全公司的开关，管理员在“定制 → 连接器”里改。">{{ text('runtime_alert') }}</SettingsRow>
</template>
