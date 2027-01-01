<script setup lang="ts">
// 现成答案竖排一项一行：第一个实质选项标“推荐”，“先挂着”不带框（所有者 12-16：横排折行的长按钮一眼看不出区别）。
import { Badge, Button } from 'frappe-ui'
import { isShelveOption, readable, recommendedOption } from '@/erpnext/attention'

defineProps<{ options: string[]; disabled?: boolean }>()
const emit = defineEmits<{ pick: [option: string] }>()
</script>

<template>
  <div v-if="options.length" class="answers" role="group" aria-label="现成的答案">
    <Button v-for="option in options" :key="option" :variant="isShelveOption(option) ? 'ghost' : 'outline'" size="md" :disabled="disabled" @click="emit('pick', option)">
      <span>{{ readable(option) || '采用建议' }}</span>
      <Badge v-if="option === recommendedOption(options)">推荐</Badge>
    </Button>
  </div>
</template>

<style scoped>
.answers { display: flex; flex-direction: column; align-items: stretch; gap: var(--ds-space-2); max-width: 560px; }
/* 答案是整句话：官方按钮默认一行放不下就省略，这里放开折行。 */
.answers button { height: auto; min-height: 40px; justify-content: flex-start; padding-block: var(--ds-space-2); text-align: left; }
.answers :deep(.truncate) { display: flex; flex: 1; align-items: center; justify-content: space-between; gap: var(--ds-space-3); white-space: normal; overflow-wrap: anywhere; line-height: 1.5; }
</style>
