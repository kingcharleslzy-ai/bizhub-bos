<script setup lang="ts">
// 点一行展开：箭头和按月展开的那种同一个，整行都能点（所有者 12-25：浏览器自带的小黑三角他点不动）。
import { ChevronRight } from '@lucide/vue'

defineProps<{ title?: string; note?: string }>()
</script>

<template>
  <details class="ui-fold">
    <summary><ChevronRight :size="14" :stroke-width="1.75" aria-hidden="true" /><slot name="title">{{ title }}</slot><small v-if="note">{{ note }}</small></summary>
    <div class="ui-fold__body"><slot /></div>
  </details>
</template>

<style scoped>
summary { display: flex; align-items: center; gap: var(--ds-space-2); min-height: 40px; cursor: pointer; list-style: none; }
summary::-webkit-details-marker { display: none; }
summary:hover { background: var(--ds-hover); }
summary svg { flex: none; color: var(--ds-muted); transition: transform var(--ds-motion-mid) var(--ds-ease-out); }
details[open] > summary svg { transform: rotate(90deg); }
small { margin-left: auto; white-space: nowrap; padding-right: var(--ds-space-2); color: var(--ds-muted); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-regular); }
.ui-fold__body { padding: 2px 0 var(--ds-space-3) 22px; }
@media (prefers-reduced-motion: reduce) { summary svg { transition: none; } }
</style>
