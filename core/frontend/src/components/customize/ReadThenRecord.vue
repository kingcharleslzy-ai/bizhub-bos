<script setup lang="ts">
// 单子认出来以后（规则页最后一步点开）：认得清的直接记，还是先给老板看（所有者 12-24 点头）。先定这一种单，再给一个“每种单都这样”。
import { computed, ref } from 'vue'
import { publishPageWrite, setReaderWriteModes, type ReaderWriteModes } from '../../api'
import { errorText } from '../connectors/connectors'
import { desktopDeskRole } from '../settings/settingsSurface'
import UiButton from '../ui/UiButton.vue'
import { recordTypeName } from '../wechat-workbench/workbenchUtils'
import { savedToast } from './savedToast'

const props = defineProps<{ read: ReaderWriteModes; type: string }>()
const emit = defineEmits<{ changed: [] }>()
// 手机上只看不改，和设置同一口径。
const canEdit = computed(() => desktopDeskRole() === 'System Manager')
const mode = computed(() => props.read.modes.find(row => row.record_type === props.type))
const CHOICES = [
  { direct: true, title: '认得清的直接记，缺东西的停下来问', note: '单价、客户、货对不上时才找您' },
  { direct: false, title: '每张都先给我看', note: '您点了才记账' },
]
const now = computed(() => mode.value?.direct ?? (props.read.modes.every(row => row.direct) ? true : props.read.modes.some(row => row.direct) ? null : false))
const uneven = computed(() => now.value !== null && props.read.modes.some(row => row.direct !== now.value))
const busy = ref(false)
const failed = ref('')
const reread = () => { publishPageWrite(); emit('changed') }

async function save(direct: boolean, every: boolean) {
  const changed = props.read.modes.filter(row => (every || row === mode.value) && row.direct !== direct)
  if (!changed.length || busy.value) return
  failed.value = ''
  busy.value = true
  const set = (value: boolean) => setReaderWriteModes(Object.fromEntries(changed.map(row => [row.record_type, value])))
  try {
    await set(direct)
    savedToast(`${every ? '每种单' : recordTypeName(props.type, mode.value!.label)}都改成：${direct ? '直接记' : '先给您看'}`, () => set(!direct), reread)
  } catch (error) {
    failed.value = errorText(error, '没保存成功，请再试一次')
  }
  reread()
  busy.value = false
}
</script>

<template>
  <fieldset :disabled="!canEdit || busy">
    <label v-for="choice in CHOICES" :key="choice.title">
      <input type="radio" name="read-then-record" :checked="now === choice.direct" @click.prevent="save(choice.direct, !mode)" />
      <span><b>{{ choice.title }}</b><small>{{ choice.note }}</small></span>
    </label>
  </fieldset>
  <UiButton v-if="canEdit && mode && uneven" :disabled="busy" @click="save(mode.direct, true)">每种单都这样</UiButton>
  <p v-if="read.blocked && now !== false" class="is-bad">现在读出来的单都停着等您点，没有直接记。{{ read.blocked }}</p>
  <p v-if="failed" class="is-bad" role="alert">{{ failed }}</p>
</template>

<style scoped>
fieldset { display: grid; gap: var(--ds-space-4); min-width: 0; margin: 0; padding: 0; border: 0; }
label { display: flex; align-items: flex-start; gap: var(--ds-space-3); cursor: pointer; }
fieldset:disabled label { cursor: default; }
input { flex: none; margin: 3px 0 0; accent-color: var(--ds-text); }
span { display: grid; gap: 2px; min-width: 0; }
b { font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
small { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.is-bad { margin: 0; color: var(--ds-danger); }
</style>
