<script setup lang="ts">
import { Button } from 'frappe-ui'
import { snapshotClock } from '@bizhub-shared/snapshotFreshness'
import { readNotice as notice, retryFailedReads as retry } from '@bizhub-shared/composables/useReadResource'
defineProps<{ compact?: boolean }>()
</script>

<template>
  <p v-if="notice" class="restored-notice" role="status">
    <template v-if="compact">{{ snapshotClock(new Date(notice.at)) }} {{ notice.failed ? '没更新' : '更新中' }}</template>
    <template v-else>{{ notice.failed ? '没更新成功' : '正在更新' }}，显示的是 {{ snapshotClock(new Date(notice.at)) }} 的内容</template>
    <Button v-if="notice.failed" variant="ghost" size="xs" @click="retry">再读一次</Button>
  </p>
  <slot v-else />
</template>

<style scoped>
.restored-notice {
  position: fixed;
  top: 10px;
  left: 50%;
  z-index: 60;
  transform: translateX(-50%);
  margin: 0;
  padding: 4px 12px;
  border-radius: 999px;
  background: var(--ds-warn-bg);
  color: var(--ds-warn);
  font-size: var(--ds-fs-tag);
}
</style>
