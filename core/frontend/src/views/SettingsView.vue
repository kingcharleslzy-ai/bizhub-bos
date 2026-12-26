<script setup lang="ts">
// 直接打开 /settings（收藏、旧链接、只能开设置的财务主管账号）时的整页设置；在别的页里点设置走小窗口（App.vue 的 SettingsWindow）。
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import SettingsPanels from '../components/settings/SettingsPanels.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'

const route = useRoute()
const router = useRouter()
const tab = computed(() => String(route.query.tab || 'account'))
</script>

<template>
  <section class="settings-page">
    <UiPageHeader title="设置" />
    <SettingsPanels :tab="tab" @update:tab="router.replace({ path: '/settings', query: { ...route.query, tab: $event } })" />
  </section>
</template>

<style scoped>
.settings-page { display: grid; gap: var(--ds-space-4); max-width: 980px; margin-inline: auto; }
</style>
