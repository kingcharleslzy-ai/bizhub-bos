<script setup lang="ts">
// 把一批旧文件一次交进来：选文件、选文件夹、直接拖都行。
import { Button } from 'frappe-ui'
import { ref } from 'vue'
import { uploadOfficeDropFiles } from '../../api'
import UiCard from '../ui/UiCard.vue'
import { errorText } from './connectors'

const emit = defineEmits<{ sent: [] }>()
const LIMIT = 32
const busy = ref(false)
const over = ref(false)
const said = ref<{ ok: boolean; text: string } | null>(null)
const picker = ref<HTMLInputElement | null>(null)
const folder = ref<HTMLInputElement | null>(null)

async function send(list?: FileList | null) {
  over.value = false
  const files = Array.from(list ?? []).filter(file => file.size > 0)
  if (busy.value || !files.length) return
  if (files.length > LIMIT) {
    said.value = { ok: false, text: `选了 ${files.length} 份，一次最多 ${LIMIT} 份，这次一份都没交。请分几次选` }
    return
  }
  busy.value = true
  said.value = null
  try {
    const { received, processed, failed } = await uploadOfficeDropFiles(files)
    const ok = !failed && received === files.length
    said.value = { ok, text: `选了 ${files.length} 份，收到 ${received} 份，办好 ${processed} 份${failed ? `，没办成 ${failed} 份` : ''}` }
    emit('sent')
  } catch (error) { said.value = { ok: false, text: errorText(error, '没交成，请再试一次') } } finally {
    busy.value = false
    for (const input of [picker.value, folder.value]) if (input) input.value = ''
  }
}
</script>

<template>
  <UiCard title="交一批旧文件">
    <div class="drop" :class="{ 'drop--over': over }" @dragover.prevent="over = true" @dragleave.prevent="over = false" @drop.prevent="send($event.dataTransfer?.files)">
      <Button variant="outline" size="md" :disabled="busy" @click="picker?.click()">{{ busy ? '正在交…' : '选文件' }}</Button>
      <Button variant="outline" size="md" :disabled="busy" @click="folder?.click()">选文件夹</Button>
      <span>也可以拖进来，一次最多 {{ LIMIT }} 份</span>
      <input ref="picker" type="file" multiple hidden @change="send(($event.target as HTMLInputElement).files)" />
      <input ref="folder" type="file" webkitdirectory multiple hidden @change="send(($event.target as HTMLInputElement).files)" />
    </div>
    <p v-if="said" class="drop__said" :class="{ 'drop__said--failed': !said.ok }" role="status">{{ said.text }}</p>
  </UiCard>
</template>

<style scoped>
.drop { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); padding: var(--ds-space-3); border: 1px dashed var(--ds-line-strong); border-radius: var(--ds-radius); color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.drop--over { border-color: var(--ds-accent); background: var(--ds-hover); }
.drop__said { margin: var(--ds-space-2) 0 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.drop__said--failed { color: var(--ds-danger); }
</style>
