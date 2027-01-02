<script setup lang="ts">
// “定制”这一页的外壳：助手、规则、连接器、插件四个页签；右上角“让我的 AI 来改”“改过什么”。
// 每个页签就是原来那一页，权限照旧：看不了的页签不出现，左边“定制”落到本人能开的第一个。
// 点进去的那一层（某一位助手、某个连接器、“改过什么”）都一个样：大标题和页签收起，只留“‹ 返回”，内容收成一栏。
import { Button, TabButtons } from 'frappe-ui'
import { computed, ref, watch } from 'vue'
import { ChevronLeft } from '@lucide/vue'
import { RouterView, useRoute, useRouter } from 'vue-router'
import { useCompositeRead, useScopedRead } from '@/erpnext/documents'
import UiPageHeader from '../ui/UiPageHeader.vue'
import { canExposePathOnCurrentSurface } from '../../productSurface'
import { canAccessPath, deskRole } from '../../stores/auth'
import { may } from '../../erpnext/rights'
import { readChanges } from './changeLog'

const route = useRoute()
const router = useRouter()
const tabs = computed(() => [
  { value: '/customize/assistants', label: '助手' },
  { value: '/customize/rules', label: '规则' },
  { value: '/customize/connectors', label: '连接器' },
  { value: '/customize/plugins', label: '插件' },
].filter(tab => canAccessPath(tab.value) && canExposePathOnCurrentSurface(tab.value)))

const LOG = '/customize/changes'
const OWN_AI = '/customize/own-ai'
const admin = computed(() => deskRole.value === 'System Manager')
const seesLog = computed(() => admin.value && canAccessPath(LOG) && may('Version', 'read'))
const aside = computed(() => [LOG, OWN_AI].includes(route.path))
// 从哪个页签点进这两页，就回哪个页签。
const from = ref('/customize')
watch(() => route.path, (path) => { if (!aside.value) from.value = path }, { immediate: true })
const limit = ref(60)
// 翻页沿用当前读数，保留已显示的行；撤回动作只允许对重读成功后的记录发起。
const log = useScopedRead(() => route.path === LOG && seesLog.value ? LOG : '', () => {
  if (route.path !== LOG || !seesLog.value) return null
  return useCompositeRead(() => readChanges(limit.value), 'customize:changes')
})
const changes = computed(() => log.value?.data?.changes ?? [])
const deep = computed(() => aside.value || ['open', 'all', 'src', 'q', 'history'].some(key => route.query[key]))
// 一层层往回退：主动发消息里的一种、一个人 → 主动发消息；某一位的哪一页（?at=）→ 这一位；从房里点进一道工序的 → 那间房。
const ROOMS: Record<string, string> = { supervisor: '总管', bookkeeper: '记账员', models: '设备间' }
const back = computed(() => {
  const { open, in: room, at, kind, person } = route.query
  if (aside.value) return { to: from.value, label: '定制' }
  if (kind || person) return { to: { path: route.path, query: { open, in: room, at } }, label: '主动发消息' }
  if (at) return { to: { path: route.path, query: { open, in: room } }, label: ROOMS[String(open)] ?? '返回' }
  if (ROOMS[String(room)]) return { to: { path: route.path, query: { open: room } }, label: ROOMS[String(room)] }
  return { to: route.path, label: tabs.value.find(tab => tab.value === route.path)?.label ?? '定制' }
})
</script>

<template>
  <section class="customize" :class="{ 'customize--deep': deep }">
    <RouterLink v-if="deep" class="customize-back" :to="back.to"><ChevronLeft :size="16" aria-hidden="true" />{{ back.label }}</RouterLink>
    <template v-else>
      <UiPageHeader title="定制">
        <template v-if="admin || seesLog" #actions>
          <Button v-if="admin" variant="outline" size="md" @click="router.push(OWN_AI)">让我的 AI 来改</Button>
          <Button v-if="seesLog" variant="outline" size="md" @click="router.push(LOG)">改过什么</Button>
        </template>
      </UiPageHeader>
      <TabButtons :options="tabs" :model-value="route.path" aria-label="定制" @update:model-value="router.push($event)" />
    </template>
    <RouterView v-if="route.path === LOG" :changes="changes" :more="Boolean(log?.data?.more)" :loading="Boolean(log?.loading)" :failed="Boolean(log?.error)"
      @more="limit += 60; log?.reload()" @retry="log?.reload()" />
    <RouterView v-else />
  </section>
</template>

<style scoped>
.customize { display: flex; flex-direction: column; gap: var(--ds-space-3); min-width: 0; }
.customize--deep { max-width: 760px; }
.customize--deep:has(.model-room) { max-width: none; } /* 设备间有一张宽表 */
.customize-back { display: inline-flex; align-items: center; align-self: flex-start; gap: var(--ds-space-1); color: var(--ds-secondary); font-size: var(--ds-fs-caption); text-decoration: none; }
.customize-back:hover { color: var(--ds-text); }
.customize :deep(.customize-card .ui-card__head-text) { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px var(--ds-space-2); }
.customize :deep(.customize-card ul) { margin: 0; padding: 0; }
.customize :deep(.customize-card > .ui-card__body:first-child > ul:first-child > .customize-row:first-child) { padding-top: 0; border-top: 0; }
.customize :deep(.customize-card .ui-card__body > p) { margin: 0; padding: var(--ds-space-3) 0; border-top: 1px solid var(--ds-line); color: var(--ds-secondary); font-size: var(--ds-fs-caption); line-height: 1.6; }
.customize :deep(.customize-card p.is-bad) { color: var(--ds-danger); }
.customize :deep(.customize-card p + p) { padding-top: 0; border-top: 0; }
.customize :deep(.customize-card p button:where(:not(.inline-flex))) { padding: 0; border: 0; background: none; color: var(--ds-text); font: inherit; text-decoration: underline; cursor: pointer; }
.customize :deep(.customize-card a:where(:not(.inline-flex))) { color: var(--ds-secondary); }
</style>
