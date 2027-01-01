<script setup lang="ts">
// 规则页的“看全部”（所有者 12-12 的规则地图，12-24 收成第二层）：账本自带设置、账本事务防线、AI 技能与阈值三类，
// 数全由后端现读（/api/attention/rule-map），页面只按类分、按词搜，不另算。
import { TabButtons } from 'frappe-ui'
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import CustomizeRow from '../components/customize/CustomizeRow.vue'
import UiCard from '../components/ui/UiCard.vue'
import UiEmpty from '../components/ui/UiEmpty.vue'
import UiFilterBar from '../components/ui/UiFilterBar.vue'
import type { RuleItem } from '../components/rule-map/ruleMapTypes'
import { useRuleMap } from '../components/rule-map/useRuleMap'
import { accountRoleLabel } from '@/components/settings/accountPresentation'
import { desktopDeskRole } from '@/components/settings/settingsSurface'
import { deskDocument, deskSiteUrl } from '@/erpnext/documents'

const route = useRoute()
const router = useRouter()
const read = useRuleMap()
const sources = computed(() => read.data.value?.sources ?? [])

const note = (rule: RuleItem) => [rule.tag, rule.say].filter(Boolean).join('　')

// 地址上的筛选：src 哪一类，q 搜索词。
const chosen = computed(() => String(route.query.src || 'all'))
const applied = computed(() => String(route.query.q || '').trim())
const draft = ref(applied.value)
watch(applied, (value) => { draft.value = value })
const setQuery = (patch: Record<string, string | undefined>) => router.replace({ query: { ...route.query, all: '1', ...patch } })
const tabs = computed(() => [{ value: 'all', label: '全部' }, ...sources.value.map(source => ({ value: source.key, label: source.name_zh }))])
const sections = computed(() => {
  const words = applied.value.toLowerCase().split(/\s+/).filter(Boolean)
  return sources.value.filter(source => ['all', source.key].includes(chosen.value)).map(source => ({ source,
    items: read.data.value!.rules.filter(rule => rule.source === source.key
      && words.every(word => `${rule.title} ${rule.value} ${note(rule)}`.toLowerCase().includes(word))) }))
})
function deskHref(rule: RuleItem) {
  if (!desktopDeskRole() || !rule.doctype) return ''
  return rule.name ? deskDocument(rule.doctype, rule.name) : deskSiteUrl(`/desk/${rule.doctype.toLowerCase().replace(/ /g, '-')}`)
}
</script>

<template>
  <UiEmpty v-if="!read.data.value" :text="read.error.value ? '规则没读到，稍后再试' : '正在读取'" />
  <template v-else>
    <UiFilterBar label="规则筛选" :clearable="chosen !== 'all' || Boolean(applied)" refresh :refreshing="read.refreshing.value"
      @clear="setQuery({ src: undefined, q: undefined })" @refresh="read.refresh()">
      <template #lead>
        <TabButtons :options="tabs" :model-value="chosen" aria-label="按哪一类看" @update:model-value="setQuery({ src: $event === 'all' ? undefined : $event })" />
        <BusinessSearchField v-model="draft" placeholder="搜规则、设置或阈值" @submit="setQuery({ q: draft.trim() || undefined })" />
      </template>
    </UiFilterBar>
    <UiCard v-for="{ source, items } in sections" :key="source.key" class="customize-card" :title="source.name_zh" :subtitle="`${items.length} 条`">
      <ul v-if="items.length">
        <CustomizeRow v-for="rule in items" :key="rule.id" :title="rule.title" :note="note(rule)">
          <span>{{ accountRoleLabel(rule.value) }} <a v-if="deskHref(rule)" :href="deskHref(rule)" target="_blank" rel="noopener">在账本里看</a></span>
        </CustomizeRow>
      </ul>
      <p v-else>{{ source.unreadable ? '这一类没读到，稍后再试' : applied ? '没有对上的' : '这一类还没有' }}</p>
    </UiCard>
  </template>
</template>
