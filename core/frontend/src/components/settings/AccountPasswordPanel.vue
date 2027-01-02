<script setup lang="ts">
// 成员和权限（事项 #241）：读数和每一步修改都交后端 /api/ops/team-accounts/*（管理员本人会话、护栏、防并发、回读）。
// 页面只显示、收输入、弹确认；哪个账号能动、能不能换岗由后端回的 lock_reason / posts 定，这里不另判。
import UiFold from '@/components/ui/UiFold.vue'
import { Avatar, Badge, Button, Checkbox, Password, SettingsBody, SettingsHeader, TextInput, Tooltip } from 'frappe-ui'
import { computed, onMounted, reactive, ref } from 'vue'
import { DESKTOP_ROLE_LANDINGS } from '@bizhub-desktop-profile/routes'
import { getTeamContext, teamAccountsAction, type TeamContext, type TeamMember } from '../../api'
import { requestCardAction } from '../../composables/useCardActions'
import UiCard from '../ui/UiCard.vue'
import UiDetailPanel from '../ui/UiDetailPanel.vue'
import MemberForm from './MemberForm.vue'
import { accountDate, accountRoleLabel, shownRoles, systemAccountUse } from './accountPresentation'
import { settingsSurface } from './settingsSurface'

const props = defineProps<{ readOnly?: boolean }>()
const surface = settingsSurface()
const context = ref<TeamContext>()
const loading = ref(true)
const loadError = ref('')
const editable = computed(() => !props.readOnly && Boolean(context.value?.editable_on_this_surface))
// 系统自己用的账号默认收成一行，点开每个写一句是干什么的（#4795 第 11 条）。真人账号给 AI 开过钥匙的仍算成员，不混进去。
const isSystem = (row: TeamMember) => row.program_account && Boolean(systemAccountUse(row))
const people = computed(() => context.value?.members.filter((row) => !isSystem(row)) ?? [])
const systemAccounts = computed(() => context.value?.members.filter(isSystem) ?? [])
// 电视大屏号只在本企业配了大屏落脚页的站点给选。
const hasScreen = Boolean(DESKTOP_ROLE_LANDINGS.screen_viewer)
// 只读查看员连进价都看得到，选的时候就要知道，给外人看账前好想清楚。
const postOptions = computed(() => (context.value?.posts ?? []).filter((post) => post.key !== 'screen_viewer' || hasScreen)
  .map((post) => (post.key === 'viewer' ? { ...post, label: `${post.label}（看得到进价）` } : post)))
const combinablePostKeys = ['sales_entry', 'warehouse_entry', 'purchase_entry', 'finance']
const entryRolesReady = computed(() => context.value?.entry_roles.status === 'already_done')

function errorText(error: any, fallback: string) {
  const detail = error?.response?.data?.detail
  if (detail && typeof detail === 'object') return String(detail.message || fallback)
  if (typeof detail === 'string') return detail
  if (error?.code === 'ECONNABORTED') return '网络超时，结果待核，请刷新列表核对。'
  return fallback
}

function postLabel(posts: string[] | null) {
  if (!posts) return ''
  return posts.map((key) => context.value?.posts.find((post) => post.key === key)?.label || key).join('、')
}

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    context.value = await getTeamContext(surface)
  } catch (error) {
    loadError.value = errorText(error, '团队账号没读到，请再试一次。')
  } finally {
    loading.value = false
  }
}

function replaceMember(member: TeamMember) {
  if (!context.value) return
  const exists = context.value.members.some((row) => row.name === member.name)
  context.value.members = exists
    ? context.value.members.map((row) => row.name === member.name ? member : row)
    : [...context.value.members, member]
}

// —— 岗位多选：录单三岗和财务能兼任；只读查看员、电视号只能单选 ——
function togglePost(target: string[], key: string) {
  const next = combinablePostKeys.includes(key)
    ? (target.includes(key) ? target.filter((item) => item !== key) : [...target.filter((item) => combinablePostKeys.includes(item)), key])
    : (target.includes(key) ? [] : [key])
  target.splice(0, target.length, ...next)
}

function postDisabled(key: string) {
  const option = context.value?.posts.find((post) => post.key === key)
  return !option?.available
}

// —— 准备录单岗位（开箱同一步） ——
const rolesBusy = ref(false)
const rolesMessage = ref('')
async function openEntryRoles(costOnly = false) {
  if (rolesBusy.value || !editable.value) return
  rolesBusy.value = true
  rolesMessage.value = ''
  try {
    const scope = { cost_only: costOnly }
    const preview = await teamAccountsAction<Record<string, any>>(surface, 'entry-roles/preview', scope)
    if (costOnly && preview.cost_only !== true) throw new Error('请刷新后再核对权限。')
    if (preview.status === 'already_done') {
      rolesMessage.value = '权限已生效。'
      await load()
      return
    }
    if (preview.status === 'blocked') {
      rolesMessage.value = (preview.blockers || []).join('；') || '暂时办不了，请在账本后台核对权限。'
      return
    }
    await requestCardAction({
      title: costOnly ? '成本、毛利只给管理员和经理看' : '准备录单岗位',
      description: costOnly
        ? '点了以后，单据上的成本和毛利只有管理员和会计、仓库、货品、销售、采购的经理看得到，其他人看不到。谁能开哪些单不变。'
        : '点了以后，新建成员时能选销售录单员、仓管收发货员、采购录单员，他们只能存草稿，不能入账、不能删。单据上的成本和毛利以后只有管理员和各部门经理看得到。',
      fields: [],
      confirmLabel: costOnly ? '确认' : '确认准备',
      run: async () => {
        const result = await teamAccountsAction<Record<string, any>>(surface, 'entry-roles/apply', { ...scope, expected_preview_hash: preview.preview_hash })
        rolesMessage.value = result.status === 'needs_review'
          ? `有几处要核对：${(result.problems || []).join('；')}`
          : costOnly ? '成本、毛利现在只有管理员和经理看得到。' : '录单岗位准备好了，可以新建录单员。'
      },
    })
    await load()
  } catch (error) {
    rolesMessage.value = errorText(error, '没能办完，请再试一次。')
  } finally {
    rolesBusy.value = false
  }
}

// —— 管理已有成员 ——
const editing = ref<TeamMember>()
const change = reactive({ username: '', posts: [] as string[], next: '', again: '', busy: false, error: '', done: '' })
const nextUsername = computed(() => change.username.trim().toLowerCase())
const postsChanged = computed(() => {
  const current = [...(editing.value?.posts || [])].sort().join(',')
  return change.posts.length > 0 && [...change.posts].sort().join(',') !== current
})

function openMember(row: TeamMember) {
  if (row.lock_reason || !editable.value) return
  editing.value = row
  Object.assign(change, { username: row.username, posts: [...(row.posts || [])], next: '', again: '', error: '', done: '' })
}

function closeMember() {
  if (change.busy) return
  editing.value = undefined
  change.next = change.again = ''
}

async function runChange(title: string, description: string, confirmLabel: string,
  action: () => Promise<{ member: TeamMember }>, done: (member: TeamMember) => string) {
  if (change.busy) return
  change.error = ''
  change.done = ''
  await requestCardAction({
    title, description, fields: [], confirmLabel,
    run: async () => {
      change.busy = true
      try {
        const { member } = await action()
        replaceMember(member)
        editing.value = member
        Object.assign(change, { username: member.username, posts: [...(member.posts || [])] })
        change.done = done(member)
      } catch (error: any) {
        change.error = errorText(error, '修改没能确认，请刷新后核对。')
        if (error?.response?.status === 409) void load()
      } finally {
        change.busy = false
      }
    },
  })
}

function saveUsername() {
  const row = editing.value
  if (!row || !nextUsername.value || nextUsername.value === row.username) return
  void runChange('改登录用户名', `将「${row.full_name}」的登录用户名从「${row.username || '未设置'}」改为「${nextUsername.value}」，之后要用新用户名登录。`,
    '保存用户名', () => teamAccountsAction(surface, 'update', { name: row.name, modified: row.modified, username: nextUsername.value }),
    (member) => `登录用户名已改为「${member.username}」。`)
}

async function savePosts() {
  const row = editing.value
  if (!row || !postsChanged.value || change.busy) return
  const selection = { name: row.name, modified: row.modified, posts: [...change.posts] }
  change.busy = true
  change.error = ''
  let preview: { added: string[]; removed: string[]; legacy: boolean; preview_hash: string }
  try {
    preview = await teamAccountsAction(surface, 'update', { ...selection, preview: true })
  } catch (error) {
    change.error = errorText(error, '没能核对岗位权限，请刷新后再试。')
    return
  } finally {
    change.busy = false
  }
  const description = [
    `将「${row.full_name}」从「${postLabel(row.posts)}」换成「${postLabel(selection.posts)}」。`,
    preview.legacy ? '这次会改用账本的岗位包，以后权限随岗位包调整。' : '',
    preview.removed.length ? `将失去${preview.removed.map(accountRoleLabel).join('、')}。` : '没有减少权限。',
    preview.added.length ? `将增加${preview.added.map(accountRoleLabel).join('、')}。` : '没有增加权限。',
  ].join('')
  void runChange('调换岗位', description, '确认调换',
    () => teamAccountsAction(surface, 'update', { ...selection, expected_preview_hash: preview.preview_hash }),
    (member) => `岗位已换成「${postLabel(member.posts)}」。`)
}

function toggleEnabled() {
  const row = editing.value
  if (!row) return
  const enable = !row.enabled
  void runChange(enable ? '重新启用账号' : '停用账号',
    enable ? `「${row.full_name}」重新启用后可以照常登录。` : `「${row.full_name}」停用后不能再登录，正在用的页面下一次操作就会被拒。账号和记录都保留，随时可以重新启用。`,
    enable ? '确认启用' : '确认停用',
    () => teamAccountsAction(surface, 'toggle-enabled', { name: row.name, modified: row.modified, enabled: enable }),
    (member) => member.enabled ? '账号已重新启用。' : '账号已停用。')
}

function resetPassword() {
  const row = editing.value
  if (!row) return
  if (!change.next) {
    change.error = '请填写新密码。'
    return
  }
  if (change.next !== change.again) {
    change.error = '两次输入的新密码不一样。'
    return
  }
  const password = change.next
  void runChange('重置密码', `「${row.full_name}」会在所有设备上退出，之后用新密码登录。请提醒员工登录后在“我的账号”改成自己的密码。`,
    '确认重置', async () => {
      const result = await teamAccountsAction<{ member: TeamMember }>(surface, 'reset-password', { name: row.name, modified: row.modified, new_password: password })
      change.next = change.again = ''
      return result
    }, () => '密码已重置。')
}

// —— 新建成员 ——
const creating = ref(false)
function memberCreated(member: TeamMember) {
  replaceMember(member)
  void load()
}

onMounted(() => void load())
</script>

<template>
  <SettingsHeader class="settings-heading" title="成员和权限">
    <template v-if="editable && context?.can_create" #actions>
      <Button variant="solid" size="md" @click="creating = true">新建成员</Button>
    </template>
  </SettingsHeader>
  <SettingsBody class="settings-body">
    <div class="team-accounts">
      <p v-if="loading && !context" class="account-note" role="status">正在读取团队账号…</p>
      <div v-else-if="loadError && !context" class="account-actions">
        <p class="account-error" role="alert">{{ loadError }}</p>
        <Button variant="outline" size="md" @click="load">再读一次</Button>
      </div>
      <template v-else-if="context">
        <UiCard aria-label="员工录单">
          <div class="entry-status">
            <p>员工自己录单：<strong>{{ context.manual_entry_enabled ? '开着' : '没开' }}</strong></p>
            <template v-if="context.manual_entry_enabled && !entryRolesReady">
              <p class="account-note">要给员工开录单账号，先点一次“准备录单岗位”：系统刚装好时没有这几种岗位。录单的人只能存草稿，不能入账。</p>
              <Button v-if="editable" variant="outline" size="md" :disabled="rolesBusy" @click="openEntryRoles()">准备录单岗位</Button>
            </template>
            <!-- “准备录单岗位”会连成本、毛利一起收好，两个按钮不同时摆；那一步卡住时才单独给这个。 -->
            <template v-if="context.entry_roles.cost_pending && (!context.manual_entry_enabled || ['already_done', 'blocked'].includes(context.entry_roles.status))">
              <p class="account-note">成本和毛利还没单独收起来，能看单据的人可能都看得到。</p>
              <Button v-if="editable" variant="outline" size="md" :disabled="rolesBusy" @click="openEntryRoles(true)">只给管理员和经理看</Button>
            </template>
            <p v-if="rolesBusy" class="account-note" role="status">正在核对…</p>
            <p v-if="rolesMessage" class="account-note" role="status">{{ rolesMessage }}</p>
            <p v-if="readOnly" class="account-note">手机上只能查看，请到电脑上办理。</p>
          </div>
        </UiCard>
        <section aria-label="成员">
          <p v-if="!people.length" class="account-note">还没有成员</p>
          <ul v-else class="account-list">
            <li v-for="row in people" :key="row.name" class="member-row">
              <Avatar :label="row.full_name" size="lg" shape="square" />
              <div class="member-info">
                <div class="member-name">{{ row.full_name }}<Badge v-if="row.is_me">当前账号</Badge></div>
                <p class="account-note">{{ row.email || row.name }}<template v-if="row.username"> · {{ row.username }}</template></p>
                <div class="account-tags">
                  <Badge v-if="row.posts">{{ postLabel(row.posts) }}</Badge>
                  <template v-else>
                    <Badge v-for="role in shownRoles(row.roles).slice(0, 2)" :key="role" :theme="role === 'System Manager' ? 'blue' : 'gray'">{{ accountRoleLabel(role) }}</Badge>
                    <Tooltip v-if="shownRoles(row.roles).length > 2" :text="shownRoles(row.roles).slice(2).map(accountRoleLabel).join('、')">
                      <Badge tabindex="0" :aria-label="shownRoles(row.roles).slice(2).map(accountRoleLabel).join('、')">+{{ shownRoles(row.roles).length - 2 }}</Badge>
                    </Tooltip>
                    <span v-if="!shownRoles(row.roles).length" class="account-note">未分配角色</span>
                  </template>
                </div>
                <div class="account-tags">
                  <Badge :theme="row.enabled ? 'green' : 'gray'" variant="ghost">{{ row.enabled ? '已启用' : '已停用' }}</Badge>
                  <span class="account-note">最近登录 {{ accountDate(row.last_login) }}</span>
                </div>
              </div>
              <span v-if="row.lock_reason" class="account-note member-action">{{ row.lock_reason }}</span>
              <Button v-else-if="editable" variant="outline" size="md" class="member-action" @click="openMember(row)">管理</Button>
            </li>
          </ul>
        </section>
        <UiFold v-if="systemAccounts.length" class="system-accounts">
          <template #title>系统自己用的账号 {{ systemAccounts.length }} 个</template>
          <ul class="account-list">
            <li v-for="row in systemAccounts" :key="row.name" class="member-row">
              <Avatar :label="row.full_name" size="lg" shape="square" />
              <div class="member-info">
                <div class="member-name">{{ systemAccountUse(row) }}<Badge v-if="!row.enabled" variant="ghost">已停用</Badge></div>
                <p class="account-note">{{ row.full_name }} · {{ row.name }}</p>
              </div>
              <span class="account-note member-action">{{ row.lock_reason || '程序在用' }}</span>
            </li>
          </ul>
        </UiFold>
        <p class="account-note">新增系统管理员、特殊权限请到底层账本管理后台办理。</p>
      </template>
    </div>
  </SettingsBody>

  <UiDetailPanel :open="Boolean(editing)" :title="editing?.full_name || ''" :subtitle="editing?.email || editing?.name" @close="closeMember">
    <template v-if="editing">
      <section class="account-form" aria-label="账号状态">
        <h3>账号状态</h3>
        <div class="account-actions">
          <Badge :theme="editing.enabled ? 'green' : 'gray'" variant="ghost">{{ editing.enabled ? '已启用' : '已停用' }}</Badge>
          <Button variant="outline" size="md" :disabled="change.busy" @click="toggleEnabled">{{ editing.enabled ? '停用账号' : '重新启用' }}</Button>
        </div>
      </section>
      <form class="account-form section-form" @submit.prevent="saveUsername">
        <TextInput v-model="change.username" label="登录用户名" size="md" :disabled="change.busy" />
        <div class="account-actions">
          <Button variant="outline" size="md" type="submit" :disabled="change.busy || !nextUsername || nextUsername === editing.username">保存用户名</Button>
        </div>
      </form>
      <section class="account-form section-form" aria-label="岗位">
        <h3>岗位</h3>
        <template v-if="context?.can_change_post && editing.posts">
          <div class="post-options">
            <Checkbox v-for="post in postOptions" :key="post.key" :label="post.label" :model-value="change.posts.includes(post.key)" :disabled="change.busy || postDisabled(post.key)"
              @update:model-value="togglePost(change.posts, post.key)" />
          </div>
          <div class="account-actions">
            <Button variant="outline" size="md" :disabled="change.busy || !postsChanged" @click="savePosts">保存岗位</Button>
          </div>
        </template>
        <p v-else class="account-note">{{ editing.posts ? postLabel(editing.posts) : '自定义权限（在账本后台维护）' }}</p>
      </section>
      <form class="account-form section-form" aria-label="重置密码" @submit.prevent="resetPassword">
        <h3>重置密码</h3>
        <Password v-model="change.next" label="新密码" autocomplete="new-password" size="md" :disabled="change.busy" />
        <Password v-model="change.again" label="确认新密码" autocomplete="new-password" size="md" :disabled="change.busy" />
        <div class="account-actions">
          <Button variant="outline" size="md" type="submit" :disabled="change.busy">重置密码</Button>
        </div>
      </form>
      <p v-if="change.error" class="account-error" role="alert">{{ change.error }}</p>
      <p v-if="change.done" class="account-done" role="status">{{ change.done }}</p>
    </template>
  </UiDetailPanel>

  <UiDetailPanel :open="creating" title="新建团队成员" @close="creating = false">
    <MemberForm v-if="context" :context="context" @created="memberCreated" @stale="load" @close="creating = false" />
  </UiDetailPanel>
</template>

<style scoped>
.team-accounts { display: grid; gap: var(--ds-space-6); }
h3 { margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.entry-status { display: grid; gap: var(--ds-space-2); justify-items: start; }
.entry-status p { margin: 0; }
.system-accounts { color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.account-list { margin: var(--ds-space-2) 0 0; padding: 0; list-style: none; }
.member-row { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: start; gap: var(--ds-space-3); padding-block: var(--ds-space-4); border-bottom: 1px solid var(--ds-line); }
.member-info { display: grid; gap: var(--ds-space-1); min-width: 0; overflow-wrap: anywhere; }
.member-name { display: flex; align-items: center; flex-wrap: wrap; gap: var(--ds-space-2); font-weight: var(--ds-weight-medium); }
.member-action { align-self: center; }
.account-tags, .account-actions { display: flex; align-items: center; flex-wrap: wrap; gap: var(--ds-space-2); }
.account-note, .account-error, .account-done { margin: 0; font-size: var(--ds-fs-caption); }
.account-note { color: var(--ds-muted); }
.account-error { color: var(--ds-danger); }
.account-done { color: var(--ds-success); }
.account-form { display: grid; gap: var(--ds-space-3); }
.section-form { padding-block-start: var(--ds-space-4); border-top: 1px solid var(--ds-line); }
.post-options { display: flex; flex-wrap: wrap; gap: var(--ds-space-2) var(--ds-space-4); }
@media (max-width: 480px) {
  .member-row { grid-template-columns: auto minmax(0, 1fr); }
  .member-action { grid-column: 2; justify-self: start; }
}
</style>
