<script setup lang="ts">
// 办事表单外壳（销售、客户主页、采购、供应商主页共用这一份）：填 → 预览 → 确认，样子和说法只有一种。
// view 只决定走哪条办理路线、依据要不要必填；页面放进来的只有要填的几栏（插槽）。
// ready：页面自己的现场核对（候选单读完了没有）；closable：嵌在抽屉里、不需要“返回”的传 false。
// guard：页面各栏的校验（useFormGuard）。按钮只在办理中、还没读完时不能点；点了才校验，错的栏就地标红写原因，
// 滚到第一个错栏聚焦（所有者 12-14：不再把按钮灰掉让人猜）。problem 是说不到某一栏上的整张表的问题，点了以后红字写在按钮上方。
import { Button, ErrorMessage, TextInput } from 'frappe-ui'
import { computed, inject, nextTick, ref } from 'vue'
import { focusFirst, useFormGuard, type FormGuard } from '@/utils/formGuard'
import { useMoneyPreview, writeReady, type MoneyAction } from './gate'

const props = withDefaults(defineProps<{
  view?: 'sales' | 'customer' | 'procurement' | 'supplier'; title?: string; action: MoneyAction | null
  problem?: string; summary?: string; ready?: boolean; closable?: boolean
  basisLabel?: string; confirmLabel?: string; guard?: FormGuard
}>(), { view: 'procurement', ready: true, closable: true, guard: undefined })
const emit = defineEmits<{ close: []; saved: [name?: string]; busy: [value: boolean] }>()
// 放在右侧抽屉里时抽屉已有标题，这里不再写一遍。
const inDrawer = inject('ui-detail-panel', false)
const guard = props.guard || useFormGuard()
const { alike, another, basis, result, error, busy, completed, previewed, enabled, submit } = useMoneyPreview(
  props.view, () => props.action, () => props.ready && !props.problem && !guard.invalid, name => emit('saved', name), (value) => emit('busy', value),
)
// 采购这边依据必填（为什么这么办）；销售这边可不填，不填记“页面办理”。
const basisRequired = props.view === 'procurement' || props.view === 'supplier'
guard.extend(() => ({
  basis: basisRequired && !basis.value.trim() && !props.action?.payload.basis ? '请写一句为什么这么办。' : '',
}))
const root = ref<HTMLElement>()
const problemLine = ref<HTMLElement>()
const notice = ref('')
// 点“预览 / 确认”：先逐栏校验，再看整张表的问题；都没有才真去办。
function attempt(preview: boolean) {
  notice.value = ''
  if (!guard.check(root.value)) return
  if (props.problem) { void nextTick(() => focusFirst(root.value, [], problemLine.value)); return }
  if (!enabled.value) { notice.value = props.action ? '暂时不能办理，请稍候再点。' : '没有要办理的改动。'; return }
  void submit(preview)
}
const previewText = computed(() => {
  if (!previewed.value) return ''
  if (result.value?.status === 'already_done') return '这件已经办过，再确认也不会重复写。'
  if (props.action?.method === 'ledger_apply.page_apply' && result.value?.changes?.length) {
    return result.value.changes.map(({ label, before, after }) => label + ' ' + (before === '' || before == null ? '空' : before) + ' → ' + (after === '' || after == null ? '空' : after)).join('；')
  }
  return ((basisRequired || props.action?.method === 'sales_money.receive_payment') && result.value?.summary) || '预览通过，可以确认。'
})
</script>

<template>
  <section ref="root" class="write-panel" :aria-label="title">
    <h3 v-if="title && !inDrawer">{{ title }}</h3>
    <fieldset class="write-panel__fields" :disabled="busy || completed">
      <slot />
      <label>{{ basisLabel || (basisRequired && !action?.payload.basis ? '办理依据（为什么这么办，必填）' : '办理依据（可不填）') }}<TextInput size="md" variant="outline" v-model="basis" v-bind="guard.bind('basis')" />
        <ErrorMessage :id="guard.id('basis')" :message="guard.message('basis')" /></label>
    </fieldset>
    <p v-if="!completed && summary">{{ summary }}</p>
    <p v-if="!completed && problem && guard.attempted" ref="problemLine" class="write-panel__error" role="alert">{{ problem }}</p>
    <p v-if="!completed && notice" class="write-panel__error" role="alert">{{ notice }}</p>
    <p v-if="error" class="write-panel__error" role="alert">{{ error }}</p>
    <p v-if="!completed && previewText" role="status">{{ previewText }}</p>
    <p v-if="completed" role="status">{{ result?.status === 'already_done' ? '这件已经办过。' : '已办理，正在重读。' }}</p>
    <div class="write-panel__actions">
      <template v-if="writeReady && !completed">
        <Button v-if="previewed" variant="solid" size="md" :disabled="busy || !ready" @click="attempt(false)">{{ confirmLabel || `确认${title}` }}</Button>
        <Button v-else-if="alike.length" variant="outline" size="md" :disabled="busy || !ready" @click="another">是另一单，照记</Button>
        <Button v-else variant="solid" size="md" :disabled="busy || !ready" @click="attempt(true)">预览</Button>
      </template>
      <Button v-if="closable" variant="outline" size="md" :disabled="busy" @click="emit('close')">{{ completed ? '关闭' : '返回' }}</Button>
      <span v-if="busy" class="write-panel__busy" role="status">正在处理…</span>
    </div>
  </section>
</template>

<style src="./forms.css"></style>
