<script setup lang="ts">
// “定制”各页卡片里的一行：左边一句话和小字，右边一个开关或按钮（样图 .row）。
// 给了 to 整行能点进下一页：右边一句现在是什么样（side），行尾一个箭头；开关这类仍放在插槽，点它不进页。
import type { RouteLocationRaw } from 'vue-router'
import { ChevronRight } from '@lucide/vue'
defineProps<{ title: string; note?: string; to?: RouteLocationRaw; side?: string }>()
</script>

<template>
  <li class="customize-row">
    <RouterLink v-if="to" :to="to" class="customize-row__link">
      <div><b>{{ title }}</b><span v-if="note">{{ note }}</span></div>
      <em v-if="side">{{ side }}</em>
      <ChevronRight :size="16" aria-hidden="true" />
    </RouterLink>
    <div v-else><b>{{ title }}</b><span v-if="note">{{ note }}</span></div>
    <slot />
  </li>
</template>

<style scoped>
.customize-row { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-4); min-width: 0; padding: var(--ds-space-3) 0; border-top: 1px solid var(--ds-line); list-style: none; }
.customize-row:last-child { padding-bottom: 0; }
.customize-row div { display: grid; gap: 2px; min-width: 0; overflow-wrap: anywhere; }
.customize-row b { font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.customize-row span { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.customize-row > :deep(:not(div, a)) { flex: none; }
.customize-row__link { display: flex; flex: 1; align-items: center; gap: var(--ds-space-3); min-width: 0; color: inherit; text-decoration: none; }
.customize-row__link > div { flex: 1; }
.customize-row__link em { color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-style: normal; text-align: right; }
.customize-row__link > svg { flex: none; color: var(--ds-muted); }
.customize-row__link:hover b { text-decoration: underline; }
@media (max-width: 639px) {
  .customize-row__link { flex-wrap: wrap; row-gap: 2px; }
  .customize-row__link em { order: 3; flex-basis: 100%; text-align: left; }
}
</style>
