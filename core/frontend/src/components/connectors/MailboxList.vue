<script setup lang="ts">
// 收单的邮箱：账本官方的“邮箱账户”，一个一行。开关就是官方的“收信”，打开时账本会当场登录一遍。
import { computed, ref } from 'vue'
import { Switch, useList } from 'frappe-ui'
import { testWebKey } from '../../api'
import { saveOfficial } from '../../erpnext/write/official'
import UiButton from '../ui/UiButton.vue'
import UiCard from '../ui/UiCard.vue'
import { errorText } from './connectors'

type Mailbox = { name: string; email_id: string; enable_incoming: 0 | 1; modified: string }
const emit = defineEmits<{ changed: [] }>()
const list = useList<Mailbox>({ doctype: 'Email Account', fields: ['name', 'email_id', 'enable_incoming', 'modified'], filters: { use_imap: 1 }, orderBy: 'creation asc', limit: 50 })
const boxes = computed(() => list.data ?? [])
const busy = ref('')
const said = ref<{ name: string; ok: boolean; text: string } | null>(null)

async function run(box: Mailbox, work: () => Promise<string>) {
  busy.value = box.name
  said.value = null
  try { said.value = { name: box.name, ok: true, text: await work() } } catch (error) {
    said.value = { name: box.name, ok: false, text: errorText(error, '没办成，请再试一次') }
  } finally {
    busy.value = ''
    void list.reload()
    emit('changed')
  }
}
const test = (box: Mailbox) => run(box, async () => (await testWebKey('mail', box.name)).message)
const toggle = (box: Mailbox, on: boolean) => run(box, async () => {
  await saveOfficial([{ op: 'update', doctype: 'Email Account', name: box.name, modified: box.modified, values: { enable_incoming: Number(on) }, before: { enable_incoming: box.enable_incoming } }])
  return on ? '重新收了' : '不再收这个邮箱'
})
defineExpose({ reload: () => list.reload() })
</script>

<template>
  <UiCard v-if="boxes.length" title="收哪些邮箱">
    <ul class="boxes">
      <li v-for="box in boxes" :key="box.name">
        <div>
          <span>{{ box.email_id }}</span>
          <small v-if="said?.name === box.name" :class="{ 'boxes__failed': !said.ok }" role="status">{{ said.text }}</small>
        </div>
        <UiButton v-if="box.enable_incoming" :disabled="Boolean(busy)" @click="test(box)">{{ busy === box.name ? '正在试…' : '试一下' }}</UiButton>
        <Switch :model-value="Boolean(box.enable_incoming)" :disabled="Boolean(busy)" :aria-label="`收${box.email_id}`" @update:model-value="toggle(box, $event)" />
      </li>
    </ul>
  </UiCard>
</template>

<style scoped>
.boxes { margin: 0; padding: 0; list-style: none; }
.boxes li { display: flex; align-items: center; gap: var(--ds-space-3); padding: var(--ds-space-3) 0; border-top: 1px solid var(--ds-line); }
.boxes li:first-child { padding-top: 0; border-top: 0; }
.boxes div { flex: 1; display: grid; gap: 2px; min-width: 0; font-size: var(--ds-fs-body); overflow-wrap: anywhere; }
.boxes small { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.boxes .boxes__failed { color: var(--ds-danger); }
.boxes li > :not(div) { flex: none; }
</style>
