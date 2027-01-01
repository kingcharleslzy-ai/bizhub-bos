<script setup lang="ts">
// 一件事交给财务或值班台（可以带一句话）、收回来自己办；电脑工作台和手机待办同一份。没有人可交就什么都不显示。
import { computed, onMounted, ref, watch } from 'vue'
import { Button, Textarea, toast } from 'frappe-ui'
import type { Receiver } from '@/api'
import { actionError, type AttentionItem } from '@/erpnext/attention'
import { handOver, holderOf, loadReceivers, receivers } from '@/erpnext/handover'

const props = defineProps<{ item: AttentionItem }>()
const emit = defineEmits<{ done: [] }>()
const picked = ref<Receiver>()
const words = ref('')
const busy = ref(false)
const error = ref('')
const holder = computed(() => holderOf(props.item))
onMounted(loadReceivers)
watch(() => props.item.key, () => { picked.value = undefined; words.value = ''; error.value = '' })

function pick(row: Receiver) {
  picked.value = row
  error.value = row.gap ? `${row.gap}，现在交过去没人接。` : ''
}
async function send(to?: Receiver) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await handOver(props.item, to, words.value.trim())
    toast.success(to ? `已交给${to.label}` : '已收回')
    picked.value = undefined
    words.value = ''
    emit('done')
  } catch (reason) {
    error.value = actionError(reason) || '没交成，请刷新后再试。'
  } finally { busy.value = false }
}
</script>

<template>
  <div v-if="receivers.length && item.rows.length" class="hand-over">
    <p v-if="holder" class="hand-over__holder">现在在{{ holder.label }}手上</p>
    <div class="hand-over__line">
      <Button v-if="holder" variant="outline" size="md" :disabled="busy" @click="send()">收回来自己办</Button>
      <Button v-for="row in receivers.filter((row) => row.user !== holder?.user)" :key="row.user" variant="outline" size="md" :disabled="busy" @click="pick(row)">交给{{ row.label }}</Button>
    </div>
    <template v-if="picked">
      <Textarea v-if="!picked.gap" v-model="words" :rows="2" size="md" variant="outline" :disabled="busy" aria-label="带一句话" placeholder="带一句话，也可以不写。例如：这张数量是 5 不是 7" />
      <div class="hand-over__line">
        <Button v-if="!picked.gap" variant="solid" size="md" :disabled="busy" @click="send(picked)">{{ busy ? '正在交…' : `确定交给${picked.label}` }}</Button>
        <Button variant="ghost" size="xs" :disabled="busy" @click="picked = undefined; error = ''">取消</Button>
      </div>
    </template>
    <p v-if="error" class="hand-over__error" role="alert">{{ error }}</p>
  </div>
</template>

<style scoped>
.hand-over { display: grid; gap: var(--ds-space-2); }
.hand-over p { margin: 0; }
.hand-over__holder { color: var(--ds-secondary); }
.hand-over__line { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); }
.hand-over__error { color: var(--ds-danger); }
</style>
