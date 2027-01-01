<script setup lang="ts">
import { Button } from 'frappe-ui'
// 包住路由页面：页面上有读取第一次就失败（手上没有数）时，盖住页面显示失败原因和重试，
// 不让页面把没读到的东西显示成“没有”“0”“暂无”。页面保持挂着（只是不显示），重试读到后原样露出来。
import { computed } from 'vue'
import { pageReadFailures } from '../readFailures'

const messages = computed(() => [...new Set(pageReadFailures.value.filter(item => item.retry).map(item => item.message))])
function retry() {
  for (const item of pageReadFailures.value) item.retry?.()
}
</script>

<template>
  <p v-if="pageReadFailures.some(item => !item.retry)" role="alert">没有权限查看其中一项。</p>
  <div v-show="!messages.length" class="read-failure-gate__page"><slot /></div>
  <section v-if="messages.length" class="read-failure-gate" role="alert">
    <strong>读取失败，这一页的数没有读到</strong>
    <p>页面先不显示，免得把没读到当成“没有”或“0”。</p>
    <ul>
      <li v-for="message in messages" :key="message">{{ message }}</li>
    </ul>
    <Button variant="outline" size="sm" @click="retry">重试</Button>
  </section>
</template>

<style scoped>
.read-failure-gate__page {
  display: contents;
}
.read-failure-gate {
  margin: var(--ds-space-6);
  padding: var(--ds-space-4) var(--ds-space-6);
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-text);
}
.read-failure-gate p,
.read-failure-gate ul {
  margin: var(--ds-space-2) 0;
  color: var(--ds-secondary);
}
.read-failure-gate ul {
  padding-left: var(--ds-space-4);
}
.read-failure-gate button {
  margin-top: var(--ds-space-2);
}
</style>
