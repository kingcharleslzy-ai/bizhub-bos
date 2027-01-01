<script setup lang="ts">
import { Badge } from 'frappe-ui'
import { tagTheme } from '@/components/ui/tagMeaning'
import { RouterLink } from 'vue-router'
import type { SourceOrigin } from '@/erpnext/sourceOrigin'

withDefaults(defineProps<{
  origin: SourceOrigin | null | undefined
  /** 当前卡下方已有原消息证据卡跳转时可设为 false，避免同卡紧邻出现两处跳转。 */
  linkable?: boolean
}>(), { linkable: true })
</script>

<template>
  <RouterLink
    v-if="origin && linkable && origin.to"
    :to="origin.to"
    class="ui-source-tag ui-source-tag--link"
    :data-source-origin="origin.kind"
    :aria-label="`数据来源：${origin.label}，查看原消息`"
  >
    <Badge :theme="tagTheme[origin.meaning]">来源 · {{ origin.label }}<template #suffix><span class="lucide-chevron-right" /></template></Badge>
  </RouterLink>
  <Badge
    v-else-if="origin"
    class="ui-source-tag"
    :theme="tagTheme[origin.meaning]"
    :data-source-origin="origin.kind"
    :aria-label="`数据来源：${origin.label}`"
  >
    来源 · {{ origin.label }}
  </Badge>
</template>

<style scoped>
.ui-source-tag {
  max-width: 100%;
}

.ui-source-tag--link {
  display: inline-flex;
  text-decoration: none;
  border-radius: 999px;
}

</style>
