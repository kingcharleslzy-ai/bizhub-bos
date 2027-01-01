<script setup lang="ts">
// 收起来的搜索：平时只是一个放大镜图标，点开才是搜索框（回车或“搜索”提交，Esc 清掉）。
// 用在筛选栏放不下整条搜索框的页（库存各页、两张发票页）。为什么：筛选栏只许一行（所有者 12-09 批），
// 分段切换本身就宽的页，整条搜索框一摆就挤到第二行。搜着东西时框一直开着，看得见在搜什么。
import { Button } from 'frappe-ui'
import { nextTick, ref, watch } from 'vue'
import { Search } from '@lucide/vue'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'

const props = withDefaults(defineProps<{
  /** 图标的说明，例如“搜索晶体号” */
  label: string
  placeholder?: string
  /** 已经在搜的词（地址里的）；有词时框一直开着，旁边带“清除” */
  applied?: string
  busy?: boolean
  live?: boolean
}>(), { placeholder: '搜索', applied: '', busy: false })

const emit = defineEmits<{ submit: []; clear: [] }>()
const query = defineModel<string>({ default: '' })
const open = defineModel<boolean>('open', { default: false })
const box = ref<HTMLElement | null>(null)

watch(() => props.applied, (value) => { if (value) open.value = true }, { immediate: true })

async function toggle() {
  open.value = !open.value
  if (open.value) {
    await nextTick()
    box.value?.querySelector('input')?.focus()
  }
}
</script>

<template>
  <span class="ui-search-toggle">
    <span v-if="open" ref="box" class="ui-search-toggle__field" @keydown.esc="emit('clear')">
      <BusinessSearchField v-model="query" :placeholder="placeholder" :busy="busy" :live="live" @submit="emit('submit')" />
      <Button v-if="applied" variant="ghost" size="xs" class="ui-search-toggle__clear" @click="emit('clear')">清除</Button>
    </span>
    <Button variant="ghost" :icon="Search" :label="label" :tooltip="label" :aria-pressed="open" @click="toggle" />
  </span>
</template>

<style scoped>
.ui-search-toggle,
.ui-search-toggle__field { display: inline-flex; align-items: center; gap: var(--ds-space-2); min-width: 0; }
/* 不往右多占，免得和放大镜挨上。 */
.ui-search-toggle__clear { margin-right: 0; }
</style>
