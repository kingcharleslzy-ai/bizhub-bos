<script setup lang="ts">
// 退货、冲应付：用 ERPNext 自带的“从原单生成”存一张草稿（原单、货品、数量、仓库都带好），接着在它自带的页面改数量、提交，不另写表单。
// 只在自带页面和这里同一网址时给：不同网址要再登录一次，那种外跳所有者 12-02 已清退。
import { computed, ref } from 'vue'
import { useCall, useList } from 'frappe-ui'
import UiButton from '@/components/ui/UiButton.vue'
import { deskDocument, deskInSite } from '../documents'
import { newConfirmKey, pageApply, refusalText, writeReady } from './gate'

const props = defineProps<{
  label: string; from: { doctype: string; name: string }; target: string
  /** 已存过的草稿怎么认：点第二次接着办那一张，不再生成。 */
  draft: Record<string, unknown>
  values?: Record<string, unknown>
}>()
const usable = deskInSite && writeReady.value
const allowed = useCall<{ has_permission: boolean }, { doctype: string; docname: string; perm_type: string }>({
  url: '/api/v2/method/frappe.client.has_permission', method: 'GET',
  params: { doctype: props.target, docname: '', perm_type: 'create' }, immediate: usable,
})
const drafts = useList<{ name: string }>({
  doctype: props.target, fields: ['name'], filters: { docstatus: 0, ...props.draft } as never, limit: 1, immediate: false,
})
const busy = ref(false)
const problem = ref('')
const shown = computed(() => usable && allowed.data?.has_permission)

async function open() {
  busy.value = true
  problem.value = ''
  try {
    await drafts.reload()
    if (!drafts.error && !drafts.data?.length) {
      const key = newConfirmKey()
      await pageApply({ key, actions: [
        { op: 'create', ref: 'draft', key, doctype: props.target, from: props.from, submit: false, ...(props.values && { doc: props.values }) },
        { op: 'comment', doctype: props.target, name: '$draft', note: `从原单带出的${props.label}草稿` },
      ] }, false)
      await drafts.reload()
    }
    const name = drafts.data?.[0]?.name
    if (drafts.error || !name) throw drafts.error || Error('草稿没读到，请再点一次。')
    window.location.assign(deskDocument(props.target, name))
  } catch (error) {
    problem.value = refusalText(error) || '没有办成，请再点一次。'
    busy.value = false
  }
}
</script>

<template>
  <UiButton v-if="shown" :disabled="busy" @click="open">{{ busy ? '正在带出原单…' : label }}</UiButton>
  <p v-if="problem" class="write-panel__error" role="alert">{{ problem }}</p>
</template>

<style src="./forms.css"></style>
