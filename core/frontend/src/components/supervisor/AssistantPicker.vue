<script setup lang="ts">
// 找哪位说话：能找的不止一位时，标题就是一个下拉；只有一位就是一行字。没答完、有没点的确认卡时先不让换。
import { Select } from 'frappe-ui'
import { useSupervisorStore } from '@/composables/useSupervisorStore'

const { assistant, askable, who, busy, unresolved, talkTo } = useSupervisorStore()
</script>

<template>
  <strong v-if="askable.length < 2" class="who">{{ who }}</strong>
  <!-- 左边和没有下拉时的字对齐，上下不把标题行撑高。 -->
  <Select v-else style="max-width: 10em; margin: -4px 0 -4px -8px; font-weight: var(--ds-weight-medium)" variant="ghost" :options="askable.map((name) => ({ value: name, label: name || '总管' }))" aria-label="找哪位" :model-value="assistant" :disabled="busy || unresolved"
    @update:model-value="talkTo(String($event ?? ''))" />
</template>

<style scoped>
.who { font: inherit; font-weight: var(--ds-weight-medium); }
</style>
