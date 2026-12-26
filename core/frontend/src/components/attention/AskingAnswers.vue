<script setup lang="ts">
// 现成答案竖排一项一行：第一个实质选项标“推荐”，“先挂着”画成文字链接（所有者 12-16：横排折行的长按钮一眼看不出区别）。
import UiButton from '../ui/UiButton.vue'
import UiTag from '../ui/UiTag.vue'
import { isShelveOption, readable, recommendedOption } from '@/erpnext/attention'

defineProps<{ options: string[]; disabled?: boolean }>()
const emit = defineEmits<{ pick: [option: string] }>()
</script>

<template>
  <div v-if="options.length" class="answers" role="group" aria-label="现成的答案">
    <UiButton v-for="option in options" :key="option" :variant="isShelveOption(option) ? 'link' : 'secondary'" :disabled="disabled" @click="emit('pick', option)">
      <span>{{ readable(option) || '采用建议' }}</span>
      <UiTag v-if="option === recommendedOption(options)">推荐</UiTag>
    </UiButton>
  </div>
</template>

<style scoped>
.answers { display: flex; flex-direction: column; align-items: stretch; gap: var(--ds-space-2); max-width: 560px; }
.answers .ui-button--secondary { justify-content: space-between; gap: var(--ds-space-3); min-height: 40px; padding: var(--ds-space-2) var(--ds-space-3); font-size: var(--ds-fs-body); line-height: 1.5; text-align: left; white-space: normal; overflow-wrap: anywhere; }
.answers .ui-button--link { align-self: flex-start; color: var(--ds-secondary); }
.answers .ui-tag { flex: none; }
</style>
