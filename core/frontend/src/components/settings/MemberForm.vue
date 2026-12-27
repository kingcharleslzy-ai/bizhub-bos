<script setup lang="ts">
// 新建一个成员：设置页的抽屉和总管弹的卡共用。岗位名和那句人话都由后端给，这里不另写。
// 初始密码只在建好这一刻显示，关掉就没了；总管那边看不到，也不进聊天记录。
import { Password, TextInput } from 'frappe-ui'
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { DESKTOP_ROLE_LANDINGS } from '@bizhub-desktop-profile/routes'
import { getTeamContext, teamAccountsAction, type TeamContext, type TeamMember } from '../../api'
import { requestCardAction } from '../../composables/useCardActions'
import { errorText } from '../connectors/connectors'
import UiButton from '../ui/UiButton.vue'
import { settingsSurface } from './settingsSurface'

const props = defineProps<{ context?: TeamContext; fill?: { full_name?: string; username?: string; posts?: string[] } }>()
const emit = defineEmits<{ created: [member: TeamMember]; stale: []; close: [] }>()
const router = useRouter()
const surface = settingsSurface()
const own = ref<TeamContext>()
const context = computed(() => props.context ?? own.value)
const draft = reactive({ fullName: props.fill?.full_name ?? '', username: props.fill?.username ?? '', email: '', posts: [...(props.fill?.posts ?? [])], password: '', busy: false, error: '' })
const created = ref<{ name: string; login: string; password: string; url: string } | null>(null)
const copied = ref(false)
// 电视大屏号只在本企业配了大屏落脚页的站点给选。
const posts = computed(() => (context.value?.posts ?? []).filter(post => post.key !== 'screen_viewer' || DESKTOP_ROLE_LANDINGS.screen_viewer))
const label = (keys: string[]) => keys.map(key => posts.value.find(post => post.key === key)?.label || key).join('、')
const same = computed(() => (props.fill && !created.value ? context.value?.members.find(row => row.full_name === draft.fullName.trim()) : undefined))
// 录单三岗装好时还没有：选了就在建号时一起开通，不用老板先去点另一个按钮。
const opening = computed(() => Boolean(props.fill) && context.value?.entry_roles.status !== 'already_done' && draft.posts.some(key => key.endsWith('_entry')))

async function load() {
  try { own.value = await getTeamContext(surface) } catch (error) { draft.error = errorText(error, '团队账号没读到，请再试一次。') }
}
// 录单三岗和财务能兼任；只读查看员、电视号只能单选。
function toggle(key: string) {
  const alone = (one: string) => ['viewer', 'screen_viewer'].includes(one)
  draft.posts = draft.posts.includes(key) ? draft.posts.filter(one => one !== key) : alone(key) ? [key] : [...draft.posts.filter(one => !alone(one)), key]
}
function generatePassword() {
  const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789'
  draft.password = Array.from(crypto.getRandomValues(new Uint8Array(12)), value => alphabet[value % alphabet.length]).join('')
}
async function submit() {
  if (draft.busy) return
  const username = draft.username.trim().toLowerCase()
  draft.error = !draft.fullName.trim() || !username || !draft.posts.length ? '请填写员工姓名、登录用户名和岗位。'
    : !/^[a-z0-9][a-z0-9._-]{1,30}$/.test(username) ? '登录用户名只能用小写字母、数字和 . _ -，2 到 31 位。' : ''
  if (draft.error) return
  if (!draft.password) generatePassword()
  // 卡上点一下就建；设置页照旧先弹一次确认。
  if (props.fill) await create(username)
  else await requestCardAction({ title: '新建团队成员', description: `为「${draft.fullName.trim()}」新建「${label(draft.posts)}」账号，登录用户名「${username}」。`,
    fields: [], confirmLabel: '确认新建', run: () => create(username) })
}
async function create(username: string) {
  draft.busy = true
  try {
    if (opening.value) {
      const preview = await teamAccountsAction(surface, 'entry-roles/preview')
      if (preview.status === 'blocked') throw new Error((preview.blockers || []).join('；') || '录单岗位暂时开不了，请在账本后台核对权限。')
      if (preview.status !== 'already_done') {
        const { status, problems } = await teamAccountsAction(surface, 'entry-roles/apply', { expected_preview_hash: preview.preview_hash })
        if (status === 'needs_review') throw new Error(`录单岗位有几处要核对：${(problems || []).join('；')}`)
      }
    }
    const { member, login_name } = await teamAccountsAction<{ member: TeamMember; login_name: string }>(surface, 'create', {
      full_name: draft.fullName.trim(), username, email: draft.email.trim(), posts: draft.posts, password: draft.password })
    created.value = { name: member.full_name, login: login_name, password: draft.password, url: new URL(router.resolve('/login').href, window.location.origin).href }
    draft.password = ''
    emit('created', member)
  } catch (error) {
    draft.error = errorText(error, '新建没能完成，请刷新列表核对。')
    emit('stale')
  } finally { draft.busy = false }
}
async function copy() {
  const info = created.value!
  try {
    await navigator.clipboard.writeText(`登录网址：${info.url}\n登录名：${info.login}\n初始密码：${info.password}\n登录后请在“我的账号”里改成自己的密码。`)
    copied.value = true
  } catch { draft.error = '没能复制，请直接选中文字复制。' }
}
onMounted(() => { if (!props.context) void load() })
</script>

<template>
  <p v-if="!context && !draft.error" class="note" role="status">正在读取团队账号…</p>
  <p v-else-if="context && !context.can_create" class="note">本站的账号由管理员在账本后台新建。</p>
  <section v-else-if="created" class="form" aria-label="登录信息">
    <h3>「{{ created.name }}」的账号已建好</h3>
    <dl>
      <dt>登录网址</dt><dd>{{ created.url }}</dd>
      <dt>登录名</dt><dd>{{ created.login }}</dd>
      <dt>初始密码</dt><dd>{{ created.password }}</dd>
    </dl>
    <p class="note">密码只显示这一次。请员工登录后在“我的账号”改成自己的。</p>
    <div class="row">
      <UiButton variant="primary" @click="copy">{{ copied ? '已复制' : '复制登录信息' }}</UiButton>
      <UiButton v-if="!fill" @click="emit('close')">完成</UiButton>
    </div>
  </section>
  <form v-else-if="context" class="form" @submit.prevent="submit">
    <TextInput v-model="draft.fullName" label="员工姓名" size="md" :disabled="draft.busy" />
    <TextInput v-model="draft.username" label="登录用户名（小写字母、数字）" size="md" autocomplete="off" :disabled="draft.busy" />
    <TextInput v-if="!fill" v-model="draft.email" label="邮箱（选填）" type="email" size="md" autocomplete="off" :disabled="draft.busy" />
    <fieldset :disabled="draft.busy">
      <legend>岗位</legend>
      <label v-for="post in posts" :key="post.key">
        <input type="checkbox" :checked="draft.posts.includes(post.key)" :disabled="!post.available && !(fill && post.key.endsWith('_entry'))" @change="toggle(post.key)" />
        <span>{{ post.label }}<small>{{ post.what }}</small></span>
      </label>
    </fieldset>
    <div v-if="!fill" class="password">
      <Password v-model="draft.password" label="初始密码" autocomplete="new-password" size="md" :disabled="draft.busy" />
      <UiButton :disabled="draft.busy" @click="generatePassword">随机生成</UiButton>
    </div>
    <p v-if="!fill" class="note">录单的三种岗位要先点“准备录单岗位”。要给最高权限的系统管理员，请到底层账本管理后台办理。</p>
    <p v-if="opening" class="note">第一次开录单的号，会一起把录单岗位开通，要等十几秒。成本和毛利以后只有管理员和各部门经理看得到。</p>
    <p v-if="same" class="note">已经有一位「{{ same.full_name }}」，登录名是 {{ same.username || same.name }}。</p>
    <UiButton type="submit" variant="primary" :disabled="draft.busy">{{ draft.busy ? '正在新建…' : '新建' }}</UiButton>
  </form>
  <p v-if="draft.error" class="bad" role="alert">{{ draft.error }}</p>
</template>

<style scoped>
.form { display: grid; justify-items: start; gap: var(--ds-space-3); }
.form > :not(.ui-button, .note) { width: 100%; }
h3 { margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.note, .bad { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.bad { color: var(--ds-danger); }
fieldset { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; border: 0; }
legend { margin-bottom: var(--ds-space-1); color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
fieldset label { display: grid; grid-template-columns: auto minmax(0, 1fr); align-items: baseline; gap: var(--ds-space-2); font-size: var(--ds-fs-body); }
small { display: block; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.password { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: end; gap: var(--ds-space-2); }
.row { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); }
dl { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-4); margin: 0; font-size: var(--ds-fs-caption); }
dt { color: var(--ds-muted); }
dd { margin: 0; overflow-wrap: anywhere; user-select: all; }
</style>
