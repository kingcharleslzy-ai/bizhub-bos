<script setup lang="ts">
import { Button } from 'frappe-ui'
import { useRoute } from 'vue-router'
import UiCard from '../components/ui/UiCard.vue'

defineProps<{ status: 403 | 404; landing: string | null; desk?: string; closed?: boolean }>()
const route = useRoute()
</script>

<template>
  <section class="fallback-page" aria-labelledby="status-title">
    <UiCard class="fallback-card">
      <span>{{ status }}</span>
      <h1 id="status-title">{{ status === 404 ? '页面不存在' : closed ? '这一页没有开放' : '当前账号没有此模块权限' }}</h1>
      <p v-if="status === 404">{{ route.path }}</p>
      <Button v-if="desk" variant="solid" size="md" :href="desk" icon-right="lucide-arrow-right" target="_self">前往底层工作台</Button>
      <Button v-if="landing" :variant="desk ? 'outline' : 'solid'" size="md" :route="landing" icon-right="lucide-arrow-right">{{ status === 403 ? '返回可用模块' : '回首页' }}</Button>
      <Button v-else variant="solid" size="md" route="/login" icon-right="lucide-arrow-right">切换账号</Button>
    </UiCard>
  </section>
</template>

<style scoped>
.fallback-page { display: grid; min-height: 60vh; place-items: center; padding: var(--ds-space-6); }
.fallback-card { width: min(100%, 520px); padding: var(--ds-space-6); text-align: center; }
span, p { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); overflow-wrap: anywhere; }
h1 { margin: var(--ds-space-2) 0; color: var(--ds-text); font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); }
.fallback-card :is(a, button) { margin-top: var(--ds-space-4); }
</style>
