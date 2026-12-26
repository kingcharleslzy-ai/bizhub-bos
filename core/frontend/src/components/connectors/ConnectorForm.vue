<script setup lang="ts">
// 填写格子：钥匙只在这里填，存好就清空；存之前后台先试，不通的不存，原因原样写在下面。
import { reactive, ref } from 'vue'
import { saveWebKey } from '../../api'
import UiButton from '../ui/UiButton.vue'
import { errorText, type Field } from './connectors'

const props = defineProps<{ target: string; fields: Field[]; also?: Record<string, string>; fill?: Record<string, string> }>()
const emit = defineEmits<{ start: []; saved: [message: string] }>()
const values = reactive<Record<string, string>>({ ...props.fill })
const busy = ref(false)
const failed = ref('')
async function submit() {
  failed.value = ''
  emit('start')
  busy.value = true
  try {
    const { message } = await saveWebKey(props.target, { ...props.also, ...values })
    for (const field of props.fields) values[field.key] = props.fill?.[field.key] ?? ''
    emit('saved', message)
  } catch (error) { failed.value = errorText(error, '没保存成功，请再试一次') } finally { busy.value = false }
}
</script>

<template>
  <form class="fill" autocomplete="off" @submit.prevent="submit">
    <label v-for="field in fields" :key="field.key">
      <span>{{ field.label }}</span>
      <input v-model="values[field.key]" :type="field.secret ? 'password' : 'text'" :placeholder="field.hint" :disabled="busy" :required="!field.optional" autocomplete="off" spellcheck="false" />
    </label>
    <p v-if="failed" class="fill__failed" role="alert">{{ failed }}</p>
    <UiButton type="submit" variant="primary" :disabled="busy">{{ busy ? '正在试…' : '填好了，试一下' }}</UiButton>
  </form>
</template>

<style scoped>
.fill { display: grid; justify-items: start; gap: var(--ds-space-3); max-width: 460px; margin-top: var(--ds-space-2); }
.fill label { display: grid; gap: var(--ds-space-1); width: 100%; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.fill input { box-sizing: border-box; width: 100%; min-height: 36px; padding: 7px 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); }
.fill input:focus { outline: 2px solid var(--ds-beam); outline-offset: 1px; }
.fill__failed { margin: 0; padding: var(--ds-space-2) var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-danger-bg); color: var(--ds-danger); font-size: var(--ds-fs-caption); overflow-wrap: anywhere; }
</style>
