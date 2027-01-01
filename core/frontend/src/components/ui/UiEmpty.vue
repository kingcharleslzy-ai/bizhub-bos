<script setup lang="ts">
// 空状态；`done` 放一个绿勾，只给“事都办完了”用（官方零件库没有单独的空状态，图标用它自带的）。
withDefaults(defineProps<{ text?: string; done?: boolean }>(), { text: '暂无数据' })
</script>

<template>
  <div class="ui-empty">
    <span v-if="done" class="lucide-check size-5" aria-hidden="true" />
    <p>{{ text }}</p>
    <slot />
  </div>
</template>

<style scoped>
.ui-empty {
  display: grid;
  justify-items: center;
  gap: var(--ds-space-2);
  padding: var(--ds-space-8) var(--ds-space-4);
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
  text-align: center;
}

.ui-empty > .lucide-check {
  color: var(--ds-success);
}

.ui-empty p {
  margin: 0;
}
</style>
