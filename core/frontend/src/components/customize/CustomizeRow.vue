<script setup lang="ts">
// “定制”各页卡片里的一行：左边一句话和小字，右边一个开关或按钮（样图 .row）。
defineProps<{ title: string; note?: string }>()
</script>

<template>
  <li class="customize-row">
    <div><b>{{ title }}</b><span v-if="note">{{ note }}</span></div>
    <slot />
  </li>
</template>

<style scoped>
.customize-row { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-4); min-width: 0; padding: var(--ds-space-3) 0; border-top: 1px solid var(--ds-line); list-style: none; }
.customize-row:last-child { padding-bottom: 0; }
.customize-row div { display: grid; gap: 2px; min-width: 0; overflow-wrap: anywhere; }
.customize-row b { font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.customize-row span { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.customize-row > :deep(:not(div)) { flex: none; }
</style>
