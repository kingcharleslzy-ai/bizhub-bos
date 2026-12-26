<script setup lang="ts">
// 找哪位说话：能找的不止一位时，标题就是一个下拉；只有一位就是一行字。没答完、有没点的确认卡时先不让换。
import { useSupervisorStore } from '@/composables/useSupervisorStore'

const { assistant, askable, who, busy, unresolved, talkTo } = useSupervisorStore()
</script>

<template>
  <strong v-if="askable.length < 2" class="who">{{ who }}</strong>
  <select v-else class="who" aria-label="找哪位" :value="assistant" :disabled="busy || unresolved"
    @change="talkTo(($event.target as HTMLSelectElement).value)">
    <option v-for="name in askable" :key="name" :value="name">{{ name || '总管' }}</option>
  </select>
</template>

<style scoped>
.who { min-width: 0; max-width: 10em; font: inherit; font-weight: var(--ds-weight-medium); }
select.who { padding: 2px 0; border: 0; background: none; color: var(--ds-text); cursor: pointer; text-overflow: ellipsis; }
</style>
