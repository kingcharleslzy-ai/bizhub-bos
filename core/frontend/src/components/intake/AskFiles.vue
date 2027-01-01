<script setup lang="ts">
// 跟总管说话时带上文件：和“投一张”同一份状态、同一条上传。这里只是先拿着，总管看他说的是什么事弹出那张卡，他点了才交。
import { Button } from 'frappe-ui'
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
    <Button variant="ghost" :size="big ? 'lg' : 'sm'" :class="{ big }" :icon="Paperclip" label="带上照片或表格" :disabled="disabled" @click="picker?.click()" />
    <Teleport v-if="held && intake.files.value.length" defer to="[data-ask-files]">
      <Button variant="outline" v-for="(file, index) in intake.files.value" :key="index" size="xs" class="held" :icon-right="X" :label="`不带 ${file.name}`" @click="intake.remove(index)">{{ file.name }}</Button>
      <p v-if="intake.problem.value" role="alert">{{ intake.problem.value }}</p>
    </Teleport>
  </template>
</template>

<style scoped>
/* 手机上点按要够 44。 */
.big { width: 44px; height: 44px; }
.held { max-width: 100%; margin: 0 4px 4px 0; }
p { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
</style>
