<script setup lang="ts">
// 装 frappe-ui 设置页零件（SettingsHeader / SettingsBody / SettingsRow）的那张卡：标题带、内边距统一在这里。
</script>

<template>
  <div class="settings-sheet"><slot /></div>
</template>

<style scoped>
.settings-sheet {
  min-width: 0;
  color: var(--ds-text);
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius-card);
  background: var(--ds-card);
  --settings-inset: var(--ds-space-6);
}
.settings-sheet :deep(.settings-heading) {
  padding: var(--ds-space-6) var(--settings-inset) var(--ds-space-4);
  border-bottom: 1px solid var(--ds-line);
}
.settings-sheet :deep(.settings-heading h2) {
  margin: 0;
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
}
.settings-sheet :deep(.settings-body [data-slot="scroll-area-viewport"]) {
  box-sizing: border-box;
  padding: var(--ds-space-3) var(--settings-inset) var(--ds-space-6);
}
.settings-sheet :deep(.settings-body [data-slot="scroll-area-viewport"] > div) {
  display: block !important;
}
@media (max-width: 639px) {
  .settings-sheet { --settings-inset: var(--ds-space-4); }
}
</style>
