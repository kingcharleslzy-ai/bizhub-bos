<script setup lang="ts">
import { Button } from 'frappe-ui'
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { inventorySiteDay } from '@/erpnext/inventoryRoute'
import { AS_OF_SHORTCUTS, asOfLabel } from '../utils/inventoryAsOf'

// 库存页头“截至 今天 ▾”：点开选今天 / 上月月底 / 本月月底，或自己填一天。
const props = defineProps<{ modelValue: string }>()
const emit = defineEmits<{ (event: 'update:modelValue', value: string): void }>()

const open = ref(false)
const root = ref<HTMLElement | null>(null)
const draft = ref(props.modelValue)
const businessDay = computed(inventorySiteDay)

function choose(value: string) {
  open.value = false
  if (/^\d{4}-\d{2}-\d{2}$/.test(value) && value !== props.modelValue) emit('update:modelValue', value)
}

function toggle() {
  draft.value = props.modelValue
  open.value = !open.value
}

function onDocumentClick(event: MouseEvent) {
  if (open.value && root.value && !root.value.contains(event.target as Node)) open.value = false
}

onMounted(() => document.addEventListener('click', onDocumentClick))
onBeforeUnmount(() => document.removeEventListener('click', onDocumentClick))
</script>

<template>
  <span ref="root" class="as-of-picker" @keydown.esc="open = false">
    <Button variant="outline" size="md" :aria-expanded="open" aria-haspopup="true" icon-right="lucide-chevron-down" @click="toggle">
      截至 {{ asOfLabel(modelValue, businessDay) }}
    </Button>
    <div v-if="open" class="as-of-picker__menu" role="menu">
      <button
        v-for="item in AS_OF_SHORTCUTS"
        :key="item.code"
        type="button"
        role="menuitem"
        :class="{ 'is-active': item.date(businessDay) === modelValue }"
        @click="choose(item.date(businessDay))"
      >
        {{ item.label }}
      </button>
      <form class="as-of-picker__custom" @submit.prevent="choose(draft)">
        <UiDateField v-model="draft" aria-label="自己选一天" />
        <Button variant="ghost" size="xs" type="submit">看这天</Button>
      </form>
    </div>
  </span>
</template>

<style scoped>
.as-of-picker {
  position: relative;
  display: inline-flex;
}

.as-of-picker__menu {
  position: absolute;
  top: calc(100% + 4px);
  right: 0;
  z-index: 20;
  display: grid;
  min-width: 180px;
  padding: var(--ds-space-1);
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  box-shadow: var(--ds-shadow);
}

.as-of-picker__menu > button {
  padding: 6px 10px;
  border: 0;
  border-radius: var(--ds-radius-tag);
  background: transparent;
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-caption);
  text-align: left;
  cursor: pointer;
}

.as-of-picker__menu > button:hover,
.as-of-picker__menu > button.is-active {
  background: var(--ds-selected);
}

.as-of-picker__custom {
  display: flex;
  gap: var(--ds-space-1);
  margin-top: var(--ds-space-1);
  padding: var(--ds-space-1) 6px 2px;
  border-top: 1px solid var(--ds-line);
}

</style>
