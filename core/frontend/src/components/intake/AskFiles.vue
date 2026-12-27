<script setup lang="ts">
// 跟总管说话时带上文件：和“投一张”同一份状态、同一条上传。这里只是先拿着，总管看他说的是什么事弹出那张卡，他点了才交。
import { ref } from 'vue'
import { Paperclip, X } from '@lucide/vue'
import { INTAKE_ACCEPT, canDirectIntake, useDirectIntake } from '@/erpnext/directIntake'

defineProps<{ disabled?: boolean; big?: boolean }>()
const intake = useDirectIntake()
const picker = ref<HTMLInputElement>()
const held = ref(false)
function add(list?: FileList | null) {
  if (!canDirectIntake.value || !list?.length) return
  if (!held.value) intake.reset()
  held.value = true
  intake.add([...list])
}
/** 发出去的那句话：他打的字，加上带了哪几个文件。原话一起记在这批原件上，读单看得到。 */
function say(text: string) {
  if (!held.value || !intake.files.value.length) return text
  held.value = false
  intake.note.value = text
  return `${text}\n（带了 ${intake.files.value.length} 个文件：${intake.files.value.map(file => file.name).join('、')}）`.trim()
}
defineExpose({ add, say, held })
</script>

<template>
  <template v-if="canDirectIntake">
    <input ref="picker" type="file" multiple hidden :accept="INTAKE_ACCEPT" @change="add(picker?.files); picker!.value = ''">
    <button type="button" class="clip" :class="{ big }" aria-label="带上照片或表格" :disabled="disabled" @click="picker?.click()"><Paperclip :size="big ? 22 : 16" aria-hidden="true" /></button>
    <Teleport v-if="held && intake.files.value.length" defer to="[data-ask-files]">
      <button v-for="(file, index) in intake.files.value" :key="index" type="button" class="held" :aria-label="`不带 ${file.name}`" @click="intake.remove(index)">{{ file.name }}<X :size="12" aria-hidden="true" /></button>
      <p v-if="intake.problem.value" role="alert">{{ intake.problem.value }}</p>
    </Teleport>
  </template>
</template>

<style scoped>
.clip { display: grid; flex: none; place-items: center; width: 28px; height: 28px; border-radius: var(--ds-radius); color: var(--ds-secondary); }
.clip.big { width: 44px; height: 44px; color: var(--ds-text); }
.clip:hover { background: var(--ds-hover); color: var(--ds-text); }
.clip:disabled { opacity: .5; }
.held { display: inline-flex; align-items: center; gap: 4px; max-width: 100%; margin: 0 4px 4px 0; padding: 2px 8px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); color: var(--ds-secondary); font-size: var(--ds-fs-caption); overflow-wrap: anywhere; }
p { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
</style>
