<script setup lang="ts">
// 业务卡片操作框：标题、说明、几项输入和一个确认按钮；保存走正式接口，失败原样显示原因。
import { Button, Dialog, ErrorMessage, Textarea, TextInput } from 'frappe-ui'
import { ref, watch } from 'vue'
import { activeCardAction, finishCardAction } from '../composables/useCardActions'

const values = ref<Record<string, string>>({})
const saving = ref(false)
const error = ref('')

watch(activeCardAction, (action) => {
  values.value = Object.fromEntries((action?.fields || []).map((field) => [field.key, field.value || '']))
  saving.value = false
  error.value = ''
}, { immediate: true })

function close() {
  if (!saving.value) finishCardAction(false)
}

async function submit() {
  const action = activeCardAction.value
  if (!action || saving.value) return
  const missing = action.fields.find((field) => field.required && !String(values.value[field.key] || '').trim())
  if (missing) {
    error.value = `请填写${missing.label}`
    return
  }
  saving.value = true
  error.value = ''
  try {
    await action.run({ ...values.value })
    saving.value = false
    finishCardAction(true)
  } catch (reason: any) {
    const detail = reason?.response?.data?.detail
    error.value = (typeof detail === 'string' ? detail : detail?.message) || reason?.message || '没保存成功，再试一次'
    saving.value = false
  }
}
</script>

<template>
  <Dialog :open="Boolean(activeCardAction)" :title="activeCardAction?.title" size="md" :show-close-button="false" :dismissible="!saving" @update:open="close">
    <form v-if="activeCardAction" class="card-action" novalidate @submit.prevent="submit">
      <p v-if="activeCardAction.description">{{ activeCardAction.description }}</p>
      <template v-for="field in activeCardAction.fields" :key="field.key">
        <Textarea v-if="field.type === 'textarea'" v-model="values[field.key]" size="md" variant="outline" :label="field.label" :required="field.required" :readonly="field.readonly" :placeholder="field.placeholder" />
        <TextInput v-else v-model="values[field.key]" size="md" variant="outline" :label="field.label" :required="field.required" :type="field.type === 'date' || field.type === 'password' ? field.type : 'text'" :autocomplete="field.type === 'password' ? 'new-password' : undefined" :inputmode="field.inputmode" :readonly="field.readonly" :placeholder="field.placeholder" />
      </template>
      <ErrorMessage :message="error" />
      <footer>
        <Button variant="outline" size="md" :disabled="saving" @click="close">取消</Button>
        <Button type="submit" variant="solid" size="md" :loading="saving" loading-text="保存中…">{{ activeCardAction.confirmLabel }}</Button>
      </footer>
    </form>
  </Dialog>
</template>

<style>
/* 官方弹窗的层级是 50，设置小窗、手机抽屉比它高；这个框要盖在它们上面。 */
.dialog-overlay, .dialog-scroll-container { z-index: 2200; }
/* 官方标题行高写死 24 像素，字号调大、标题折成两行时会挤在一起。 */
[data-dialog] h3 { line-height: 1.35; }
.card-action { display: grid; gap: var(--ds-space-3); }
.card-action p { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); line-height: 1.6; }
.card-action footer { display: flex; justify-content: flex-end; gap: var(--ds-space-2); padding-top: var(--ds-space-2); }
</style>
