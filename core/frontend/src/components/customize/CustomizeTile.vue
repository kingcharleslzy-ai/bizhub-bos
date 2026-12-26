<script setup lang="ts">
// 连接器首页和插件市场共用的一块：左边图标，中间名字和一句话，右边一个状态；点进去才是细的。
import type { RouteLocationRaw } from 'vue-router'

defineProps<{ to: RouteLocationRaw; name: string; line: string }>()
</script>

<template>
  <RouterLink class="tile" :to="to">
    <span class="tile__badge" aria-hidden="true"><slot name="badge" /></span>
    <b>{{ name }}</b>
    <slot />
    <small>{{ line }}<slot name="foot" /></small>
  </RouterLink>
</template>

<style scoped>
.tile { display: grid; grid-template-columns: 32px minmax(0, 1fr) auto; align-content: start; align-items: center; gap: 2px var(--ds-space-3); min-height: 64px; padding: var(--ds-space-3); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); color: var(--ds-text); text-decoration: none; }
.tile:hover { border-color: var(--ds-line-strong); background: var(--ds-hover); }
.tile__badge { grid-row: 1 / 3; align-self: start; margin-top: 4px; display: grid; place-items: center; width: 32px; height: 32px; border-radius: var(--ds-radius); background: var(--ds-card-soft); color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
b { line-height: 22px; font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
small { grid-column: 2 / 4; color: var(--ds-muted); font-size: var(--ds-fs-tag); line-height: 1.4; }
</style>
