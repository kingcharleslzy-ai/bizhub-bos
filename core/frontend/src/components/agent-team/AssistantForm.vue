<script setup lang="ts">
// 加一位助手、改老板另加的那位（所有者 12-24 点头的样图）。单子是账本的官方助手单，由本人登录走官方保存，存好能撤回；
// 总管出的确认卡、客户自己的 AI 加的也是这种单，这里照样看得到、改得了。
import { computed, onMounted, reactive, ref } from 'vue'
import { call, toast } from 'frappe-ui'
import type { AssistantForm } from '@/api'
import { requestCardAction } from '@/composables/useCardActions'
import { loadAssistants, type Assistant } from '@/composables/useAssistants'
import { deskRole } from '@/stores/auth'
import { saveOfficial, undoOfficial, type OfficialStep } from '@/erpnext/write/official'
import CustomizeField from '../customize/CustomizeField.vue'
import { savedToast } from '../customize/savedToast'
import UiButton from '../ui/UiButton.vue'

const props = defineProps<{
  form: AssistantForm
  /** 改哪一位；空着就是新加 */
  row?: Assistant
  /** 全公司现在用的模型、各型号的叫法 */
  companyModel: string
  modelLabels: Map<string, string>
  /** 已经有人用的名字 */
  taken: string[]
  canEdit: boolean
}>()
const emit = defineEmits<{ done: []; figure: [figure: string] }>()

const AGENT = 'Flow Agent'
const COMPANY_MODEL = '跟全公司一样'
const TOOLS = { read: ['frappe/read_records'], change: ['frappe/read_records', 'frappe/update'] }

type Values = Record<string, unknown>
// 打开这页时单子的样子：存的时候只交改过的栏，别人刚改过由官方拦下。
const base = props.row
const draft = reactive({ title: '', instructions: '', change: true, model: COMPANY_MODEL, roles: [...props.form.fields.roles.default] })
const template = ref('')
function startFrom(title: string) {
  const found = props.form.templates.find(item => item.title === title)
  template.value = title
  Object.assign(draft, { title, instructions: found?.instructions || '', roles: [...(found?.roles || props.form.fields.roles.default)] })
  emit('figure', found?.figure || 'plain')
}
if (base) Object.assign(draft, { title: base.name, instructions: base.instructions, change: base.can_change, model: base.model, roles: [...base.roles] })
else startFrom(props.form.templates[0]?.title || '')

const roleNames = computed(() => {
  const known = props.form.fields.roles.options
  return [...Object.entries(known), ...(base?.roles || []).filter(role => !(role in known)).map(role => [role, role])]
})
// 账本官方规定：不是系统管理员的，只存得进自己也能找的助手，所以“老板”那格点不掉。
const kept = (role: string) => deskRole.value !== 'System Manager' && draft.roles.includes(role) && props.form.fields.roles.default.includes(role)
const toggleRole = (role: string) => {
  draft.roles = draft.roles.includes(role) ? draft.roles.filter(item => item !== role) : [...draft.roles, role]
}

const models = ref<{ name: string; model_id: string }[]>([])
onMounted(async () => {
  if (props.canEdit) models.value = await call<{ name: string; model_id: string }[]>('frappe.client.get_list', { doctype: 'Flow Model', filters: { enabled: 1 }, fields: ['name', 'model_id'] }).catch(() => [])
})
const modelChoices = computed(() => {
  const list = [{ name: COMPANY_MODEL, label: `跟全公司一样${props.companyModel ? `（${props.companyModel}）` : ''}` },
    ...models.value.map(({ name, model_id }) => ({ name, label: props.modelLabels.get(model_id.split('/').slice(1).join('/')) || name }))]
  return list.some(item => item.name === draft.model) ? list : [...list, { name: draft.model, label: draft.model }]
})

const problem = computed(() => {
  const title = draft.title.trim()
  if (!title) return '先写名字'
  if (/[（）、]/.test(title)) return '名字里不要用括号和顿号'
  if (title !== base?.name && props.taken.includes(title)) return '这个名字有人用了'
  return draft.instructions.trim() ? '' : '先写它管什么'
})

const cells = (field: string, list: string[]) => list.map(value => ({ [field]: value }))
function saveSteps(): OfficialStep[] {
  const title = draft.title.trim()
  const values: Values = { title, instructions: draft.instructions.trim(), model: draft.model, enabled: 1,
    tools: cells('tool', draft.change ? TOOLS.change : TOOLS.read), roles: cells('role', draft.roles.length ? draft.roles : props.form.fields.roles.default) }
  if (!base) return [{ op: 'create', doctype: AGENT, name: '', modified: '', values, before: {} }]

  const steps: OfficialStep[] = []
  const agent = { doctype: AGENT, name: base.name, modified: base.modified }
  if (title !== base.name) steps.push({ ...agent, op: 'rename', values: { name: title }, before: { name: base.name } })
  const before = agentValues(base)
  const changed = ['instructions', 'model', 'roles', ...(draft.change === base.can_change ? [] : ['tools'])]
    .filter(field => JSON.stringify(values[field]) !== JSON.stringify(before[field]))
  if (changed.length) {
    const pick = (from: Values) => Object.fromEntries(changed.map(field => [field, from[field]]))
    steps.push({ ...agent, op: 'update', name: title, values: pick(values), before: pick(before) })
  }
  return steps
}
const agentValues = (row: Assistant): Values => ({ title: row.name, instructions: row.instructions, model: row.model, enabled: Number(row.enabled),
  tools: cells('tool', row.tools), roles: cells('role', row.roles) })

const busy = ref(false)
async function run(steps: OfficialStep[], done: string) {
  busy.value = true
  try {
    const undo = steps.length ? await saveOfficial(steps) : []
    savedToast(done, undo, loadAssistants)
    // 先回楼里再重读：名单一变这张卡就撤了，后面再说“回去”没人听。
    emit('done')
    await loadAssistants()
  } catch (error) {
    // 几步里断在中间：前面存进去的退回去，不留半截。
    const { message, undo = [] } = error as Error & { undo?: OfficialStep[] }
    const left = undo.length ? await undoOfficial(undo).then(() => false, () => true) : false
    toast.error(left ? `${message}前面几项已经存进去了，回到上一页看看现在的样子。` : message)
    await loadAssistants()
  } finally {
    busy.value = false
  }
}
const save = () => run(saveSteps(), base ? `“${draft.title.trim()}”改好了` : `“${draft.title.trim()}”来上班了`)
const setOnDuty = (row: Assistant) => run([{ op: 'update', doctype: AGENT, name: row.name, modified: row.modified,
  values: { enabled: Number(!row.enabled) }, before: { enabled: Number(row.enabled) } }], row.enabled ? `“${row.name}”先停用了` : `“${row.name}”回来上班了`)
const remove = (row: Assistant) => requestCardAction({
  title: `删掉“${row.name}”`, description: '和它说过的话就找不回来了；只是先不用，点“先停用”。', fields: [], confirmLabel: '删掉',
  run: () => run([{ op: 'delete', doctype: AGENT, name: row.name, modified: row.modified, values: {}, before: agentValues(row) }], `“${row.name}”删掉了`),
})
</script>

<template>
  <fieldset class="assistant" :disabled="!canEdit || busy">
    <CustomizeField v-if="!base" label="从哪开始">
      <div class="assistant__chips">
        <button v-for="item in [...form.templates.map(({ title }) => title), '']" :key="item" type="button" :aria-pressed="template === item" @click="startFrom(item)">{{ item || '自己写' }}</button>
      </div>
    </CustomizeField>
    <CustomizeField label="名字" for="assistant-title"><input id="assistant-title" v-model="draft.title" type="text" maxlength="20" placeholder="比如：售后助手" /></CustomizeField>
    <CustomizeField label="管什么" for="assistant-duty">
      <textarea id="assistant-duty" v-model="draft.instructions" placeholder="用平常说话的写法，写清它盯什么、怎么回答"></textarea>
    </CustomizeField>
    <CustomizeField label="能做什么">
      <label class="assistant__can"><input v-model="draft.change" type="radio" name="assistant-can" :value="false" />只查账、回答</label>
      <label class="assistant__can"><input v-model="draft.change" type="radio" name="assistant-can" :value="true" /><span>查账；要改的先给我看<small>您点了才改</small></span></label>
    </CustomizeField>
    <CustomizeField label="用哪个模型" for="assistant-model">
      <select id="assistant-model" v-model="draft.model"><option v-for="item in modelChoices" :key="item.name" :value="item.name">{{ item.label }}</option></select>
    </CustomizeField>
    <CustomizeField label="谁能找它">
      <div class="assistant__chips">
        <button v-for="[role, name] in roleNames" :key="role" type="button" :aria-pressed="draft.roles.includes(role!)" :disabled="kept(role!)" :title="kept(role!) ? '您自己得能找到它' : undefined" @click="toggleRole(role!)">{{ name }}</button>
      </div>
    </CustomizeField>
    <div v-if="canEdit" class="assistant__foot">
      <UiButton variant="primary" :disabled="busy || Boolean(problem)" @click="save">{{ base ? '保存' : '加上' }}</UiButton>
      <template v-if="row">
        <UiButton :disabled="busy" @click="setOnDuty(row)">{{ row.enabled ? '先停用' : '重新上岗' }}</UiButton>
        <UiButton :disabled="busy" @click="remove(row)">删掉</UiButton>
      </template>
      <span v-if="problem" class="assistant__muted">{{ problem }}</span>
    </div>
  </fieldset>
</template>

<style scoped>
.assistant { min-width: 0; margin: 0; padding: 0; border: 0; }
.assistant__chips { display: flex; flex-wrap: wrap; gap: 6px; }
.assistant__chips button { min-height: 32px; padding: 0 12px; border: 1px solid var(--ds-line-strong); border-radius: 16px; background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); cursor: pointer; }
.assistant__chips button:hover { background: var(--ds-hover); }
.assistant__chips button[aria-pressed='true'] { border-color: var(--ds-accent); background: var(--ds-accent); color: var(--ds-accent-contrast); }
.assistant__can { display: flex; align-items: flex-start; gap: var(--ds-space-2); padding: 4px 0; cursor: pointer; }
.assistant__can input { flex: none; margin-top: 4px; accent-color: var(--ds-accent); }
.assistant__can small { display: block; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.assistant__muted { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.assistant__foot { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); }
</style>
