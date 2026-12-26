<script setup lang="ts">
// 老板后来加的规矩（规则页里点开）：给了 at 是那一条，能停能用；没给是加一条。一行一条平常话，能只给某一位。
// 存在账本“给 AI 的说明”里单独一块，走官方保存（议题 #4834）；总管出的卡、客户自己的 AI 加的也是这一份。
import { computed, ref } from 'vue'
import { Switch, toast } from 'frappe-ui'
import { parseRule, ruleLine } from '../../erpnext/assistantRules'
import { saveOfficial, type RuleLines } from '../../erpnext/write/official'
import { desktopDeskRole } from '../settings/settingsSurface'
import UiButton from '../ui/UiButton.vue'
import { savedToast } from './savedToast'

const props = defineProps<{ read: RuleLines; people: string[]; at?: number }>()
const emit = defineEmits<{ changed: []; done: [] }>()
const canEdit = computed(() => desktopDeskRole() === 'System Manager')
const rule = computed(() => (props.at === undefined ? null : parseRule(props.read.rules[props.at] || '')))
const EVERYONE = '所有助手'
const text = ref('')
const to = ref(EVERYONE)
const busy = ref(false)

async function save(rules: string[], done: string) {
  busy.value = true
  try {
    const { rules: before, modified } = props.read
    savedToast(done, await saveOfficial([{ op: 'rules', doctype: 'System Settings', name: 'System Settings', modified, values: { rules }, before: { rules: before } }]), () => emit('changed'))
    if (!rule.value) emit('done')
  } catch (error) {
    toast.error((error as Error).message)
  }
  emit('changed')
  busy.value = false
}
function add() {
  const line = ruleLine({ off: false, to: to.value === EVERYONE ? '' : to.value, text: text.value.trim() })
  if (props.read.rules.includes(line)) toast.error('这一条已经有了')
  else void save([...props.read.rules, line], '规矩加上了')
}
const use = (on: boolean) => save(props.read.rules.map((line, index) => (index === props.at ? ruleLine({ ...rule.value!, off: !on }) : line)),
  `“${rule.value!.text}”${on ? '又用上了' : '先停用了'}`)
</script>

<template>
  <Switch v-if="rule && canEdit" :model-value="!rule.off" :disabled="busy" :aria-label="rule.text" @update:model-value="use" />
  <b v-else-if="rule">{{ rule.off ? '停用了' : '在用' }}</b>
  <form v-else @submit.prevent="add">
    <input v-model="text" type="text" maxlength="300" placeholder="比如：老王就是王氏五金" aria-label="规矩" autofocus />
    <select v-model="to" aria-label="给谁"><option v-for="name in [EVERYONE, ...people]" :key="name">{{ name }}</option></select>
    <UiButton type="submit" variant="primary" :disabled="busy || !text.trim()">加上</UiButton>
  </form>
</template>

<style scoped>
form { display: grid; gap: var(--ds-space-3); }
input, select { min-width: 0; min-height: 34px; padding: 6px 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background-color: var(--ds-card); color: var(--ds-text); font: inherit; }
select { padding-right: 32px; }
form > :last-child { justify-self: start; }
</style>
