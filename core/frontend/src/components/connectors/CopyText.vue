<script setup lang="ts">
// 要抄到别处去的一段：点一下就复制；浏览器不让自动复制时把它选中，按键盘复制。
import { ref } from 'vue'
import UiButton from '../ui/UiButton.vue'

const props = defineProps<{ text: string; label?: string }>()
const box = ref<HTMLElement | null>(null)
const said = ref('复制')
async function copy() {
  try {
    await navigator.clipboard.writeText(props.text)
    said.value = '复制好了'
  } catch {
    window.getSelection()?.selectAllChildren(box.value!)
    said.value = document.execCommand('copy') ? '复制好了' : '选中了，按 Ctrl+C'
  }
  window.setTimeout(() => { said.value = '复制' }, 2400)
}
</script>

<template>
  <div class="copy">
    <span v-if="label">{{ label }}</span>
    <div><code ref="box">{{ text }}</code><UiButton @click="copy">{{ said }}</UiButton></div>
  </div>
</template>

<style scoped>
.copy { display: grid; gap: var(--ds-space-1); min-width: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.copy div { display: flex; align-items: flex-start; gap: var(--ds-space-2); min-width: 0; }
.copy code { flex: 1; min-width: 0; max-height: 96px; overflow-y: auto; padding: 7px 10px; border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card-soft); color: var(--ds-text); font-size: var(--ds-fs-tag); line-height: 1.5; overflow-wrap: anywhere; white-space: pre-wrap; }
.copy .ui-button { flex: none; }
</style>
