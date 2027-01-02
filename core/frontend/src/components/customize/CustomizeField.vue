<script setup lang="ts">
// “定制”各页卡片里的一栏：左边叫什么、右边怎么填；窄了叫法摆到上面（样图 .f）。给了 for 就是真的表单标签。
defineProps<{ label: string; for?: string }>()
</script>

<template>
  <div class="customize-field">
    <component :is="$props.for ? 'label' : 'span'" class="customize-field__label" :for="$props.for">{{ label }}</component>
    <div class="customize-field__body"><slot /></div>
  </div>
</template>

<style scoped>
.customize-field { display: grid; grid-template-columns: 7em minmax(0, 1fr); gap: 4px var(--ds-space-3); padding: var(--ds-space-3) 0; border-top: 1px solid var(--ds-line); }
.customize-field:first-child { padding-top: 0; border-top: 0; }
.customize-field__label { padding-top: 6px; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.customize-field__body { display: grid; gap: var(--ds-space-2); align-content: center; min-width: 0; min-height: 32px; overflow-wrap: anywhere; }
.customize-field__body :deep(p) { margin: 0; }
.customize-field__body > :deep([role='combobox']) { justify-self: start; }
@media (max-width: 639px) {
  .customize-field { grid-template-columns: minmax(0, 1fr); }
  .customize-field__label { padding-top: 0; }
  .customize-field__body { min-height: 0; }
}
</style>
