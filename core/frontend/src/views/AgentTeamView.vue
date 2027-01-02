<script setup lang="ts">
// 定制 → 助手（自带助手收口为两位）：一栋剖面办公楼，总管跟人说话，记账员在后台干活，
// 企业另加的助手接着排，最后是设备间和一间空房。点进一间是这一位的首页：名字、一句管什么，下面几行分别进入对应二级页面。
// 进了哪间写在地址里：?open=<编号>；?at= 是这一位的哪一页（model 用哪个模型、push 主动发消息、ask 谁能问它、usage 用了多少）；
// ?kind= / ?person= 是主动发消息里的一种消息、一个人；?in=<哪间房> 是从房里点进来的，退回那间。外壳照这些收起页签、写返回。
// 自带的来自后端运行时，老板加的来自账本官方助手单（composables/useAssistants.ts）。实时例外（取数处注明）：“谁正在干什么”是运行时当下的状态，
// 运行状态没有单据推送。打开房间、在房间内收到待办变化时刷新活动，外围状态白天两分钟、夜间五分钟核对一次，隐藏即停。
// 出问题时那间房亮红点、房牌写哪一项出了问题。旧地址（/supervisor、/supervisor/wechat、?agent=）转到对应的房间。
import { computed, defineAsyncComponent, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Button } from 'frappe-ui'
import { BEIJING_TIME_ZONE } from '@bizhub-shared/snapshotFreshness'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { RefreshCw } from '@lucide/vue'
import UiCard from '../components/ui/UiCard.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import AgentOffice, { type OfficeRoom } from '../components/agent-team/AgentOffice.vue'
import AgentModel from '../components/agent-team/AgentModel.vue'
import AgentUsage from '../components/agent-team/AgentUsage.vue'
import AskWho from '../components/agent-team/AskWho.vue'
import AssistantForm from '../components/agent-team/AssistantForm.vue'
import AssistantHead from '../components/agent-team/AssistantHead.vue'
import CustomizeRow from '../components/customize/CustomizeRow.vue'
import NotifyAdd from '../components/agent-team/NotifyAdd.vue'
import NotifyHome from '../components/agent-team/NotifyHome.vue'
import NotifyKind from '../components/agent-team/NotifyKind.vue'
import NotifyPerson from '../components/agent-team/NotifyPerson.vue'
import ReaderTrialRun from '../components/agent-team/ReaderTrialRun.vue'
import ModelRoomCard from '../components/agent-team/ModelRoomCard.vue'
import OpsStatusList from '../components/agent-team/OpsStatusList.vue'
import TeamBoard from '../components/agent-team/TeamBoard.vue'
import { useOpsBoard, type StatusRow } from '../components/agent-team/opsBoard'
import { askSummary, kindOf, loadError as messagesError, loaded as messagesLoaded, loadMessages, person, summary } from '../components/agent-team/notifyMessages'
import {
  ATTENTION_LIST_CHANGED_EVENT, getAgentActivity, getAgentProfile, agentTeamRead,
  type AgentActivity, type AgentProfile, type AgentSummary,
} from '../api'
import { deskRole, getCurrentAccessProfile } from '../stores/auth'
import { assistants, assistantsReady, loadAssistants } from '../composables/useAssistants'
import { useDocumentUpdates } from '../erpnext/realtime'
import { useSharedAttentionBoard } from '../erpnext/attention'
import { loadReceivers } from '../erpnext/handover'
import { may } from '../erpnext/rights'
import { aiBadgeKey, bookName, channelText, countText, roomState, routeText, stepName } from '../components/agent-team/agentTeamDisplay'

const ModuleHistoryView = defineAsyncComponent(() => import('../components/attention/ModuleHistoryList.vue'))

const SUPERVISOR_ID = 'supervisor'
const BOOKKEEPER = 'bookkeeper'
const siteHour = new Intl.DateTimeFormat('en-GB', { timeZone: BEIJING_TIME_ZONE, hour: '2-digit', hourCycle: 'h23' })

const route = useRoute()
const router = useRouter()
// 每次进来都核对运行态。先显示刚看过的房间；权限、表单与模型配置仍等本次读取。
const team = useReadResource({ ...agentTeamRead, background: true, readOptions: { ttlMs: 0 } })
const overview = team.data
const loading = computed(() => team.initialLoading.value || team.refreshing.value)
const load = team.refresh
// 只在本次打开第一次读回前限制详情。此后的定时核对不能卸载正在填写的表单。
const confirmed = ref(false)
watch(loading, busy => { if (!busy && overview.value && !team.error.value) confirmed.value = true })
const canEdit = computed(() => getCurrentAccessProfile().roles.includes('admin'))
// 换模型只认系统管理员；报错日志账本也只给系统管理员看，别人不去读，也不写“没读到”。
const canRoute = computed(() => canEdit.value && deskRole.value === 'System Manager')
const canReadErrors = computed(() => deskRole.value === 'System Manager')

// 老板另加的助手：编号带前缀，和后端活动、用量同一个写法。
const OWN = 'assistant:'
const canManage = computed(() => may('Flow Agent', 'create') && confirmed.value && assistantsReady.value && Boolean(overview.value?.assistant_form))
// 总管出的卡、客户自己的 AI 加改的也是这种单，账本一有动静就重读。
useDocumentUpdates(['Flow Agent'], canManage, () => void loadAssistants())
const openId = computed(() => String(route.query.open || ''))
const at = computed(() => String(route.query.at || ''))
watch(() => [route.query.agent, route.query.tab], ([agent, tab]) => {
  const open = agent === 'director' ? SUPERVISOR_ID : agent || (tab === 'models' ? 'models' : '')
  if (open) void router.replace({ query: { ...route.query, agent: undefined, tab: undefined, open } })
}, { immediate: true })

// 运行状态：报错日志只在设备间“用了多少”开着时读。
const board = useOpsBoard({ errorsOn: () => openId.value === 'models' && at.value === 'usage' && canReadErrors.value })
board.selectedKey.value = String(route.query.sel ?? '')

// 谁正在干什么：后端没有这个读口时（旧版本）退回“两分钟内有过调用”的估计，不再去读。
const activity = ref<Record<string, AgentActivity> | null>(null)
let activityMissing = false
let activityLoading = false
async function readActivity() {
  if (activityMissing || activityLoading || document.hidden) return
  activityLoading = true
  try {
    activity.value = (await getAgentActivity()).agents
  } catch (error) {
    if (error instanceof Error && /404|Not Found/i.test(error.message)) activityMissing = true
  } finally {
    activityLoading = false
  }
}

let timer = 0
function refreshOffice() {
  window.clearTimeout(timer)
  if (document.hidden) return
  void readActivity()
  if (!loading.value) void load()
  void loadAssistants()
  void loadReceivers()
  void loadMessages(true)
  if (!board.loading.value) void board.loadAll()
  const hour = Number(siteHour.format(new Date()))
  timer = window.setTimeout(refreshOffice, (hour >= 22 || hour < 7 ? 5 : 2) * 60_000)
}
const refreshing = computed(() => loading.value || board.loading.value)
function refreshRoom() {
  if (openId.value && openId.value !== 'models') void readActivity()
}
watch(openId, refreshRoom)
onMounted(() => {
  refreshOffice()
  window.addEventListener(ATTENTION_LIST_CHANGED_EVENT, refreshRoom)
  document.addEventListener('visibilitychange', refreshOffice)
})
onBeforeUnmount(() => {
  window.clearTimeout(timer)
  window.removeEventListener(ATTENTION_LIST_CHANGED_EVENT, refreshRoom)
  document.removeEventListener('visibilitychange', refreshOffice)
})

const today = computed(() => overview.value?.usage.today || '')
function problemText(rows: StatusRow[]) {
  const bad = rows.filter((row) => row.level === 'bad')
  return bad.length ? `${bad.map((row) => row.name).join('、')}出问题了` : ''
}
const agents = computed(() => overview.value?.agents || [])
const front = computed(() => agents.value.filter((agent) => agent.kind === 'supervisor'))
const back = computed(() => agents.value.filter((agent) => !front.value.includes(agent)))
const stateOf = (agent: AgentSummary) => roomState(agent, activity.value ? activity.value[agent.agent_id] || null : undefined, today.value)
// 一间房里有一样卡住就亮红点、写是哪一样；没卡住的，写正在干的那一样。
function busiest(list: AgentSummary[]) {
  const states = list.map((agent) => ({ ...stateOf(agent), name: agent.kind === 'supervisor' ? '' : `${stepName(agent)}：` }))
  const one = states.find((row) => row.state === 'stuck') || states.find((row) => row.state === 'work')
  return one && { state: one.state, text: one.name + one.text }
}
// 今天读了几次是用量账上的，停着几件和工作台“要你处理”“值班台在办”两栏是同一份；没读到就不写。
const attention = useSharedAttentionBoard()
const held = computed(() => attention.items.value.map((item) => attention.tabOf(item)).filter((tab) => tab === 'todo' || tab === 'duty'))
const tally = computed(() => {
  return [`读 ${back.value.reduce((sum, agent) => sum + (agent.kind === 'reader' ? agent.usage.today.runs : 0), 0)} 次`,
    attention.ready.value && (held.value.length ? `停着 ${held.value.length} 件` : '没有停着的')].filter(Boolean).join('，')
})
// 门牌上总写着今天的数，在不在忙看绿点和小人；只有卡住了才换成卡在哪。
const bookkeeping = computed(() => {
  const now = busiest(back.value)
  return now?.state === 'stuck' ? now : { state: now?.state || 'idle' as const, text: `今天${tally.value}` }
})
const officeRooms = computed<OfficeRoom[]>(() => [
  ...front.value.slice(0, 1).map((agent): OfficeRoom => {
    const wechatDown = problemText(board.directorProblems.value)
    return { id: agent.agent_id, name: agent.name, role: '跟您说话', figure: agent.figure,
      ...(wechatDown ? { state: 'stuck', text: wechatDown } : busiest(front.value) || stateOf(agent)) }
  }),
  { id: BOOKKEEPER, name: '记账员', role: '在后台干活', figure: 'postman', ...bookkeeping.value },
  ...assistants.value.map((row): OfficeRoom => {
    const now = activity.value?.[OWN + row.name]
    return { id: OWN + row.name, name: row.name, figure: figureFor(row.name), state: now?.busy ? 'work' : 'idle',
      text: now?.busy ? now.text || '正在干活' : !row.enabled ? '停用了' : row.creation.slice(0, 10) === today.value ? '刚来，待命' : '待命' }
  }),
])
const figureFor = (name: string) => overview.value?.assistant_form?.templates.find((item) => item.title === name)?.figure || 'plain'
// 侧栏角标数的那几件事（应用壳同一份读数）：在设备间门牌上点名、卡片顶上逐件列出。
const badge = inject(aiBadgeKey, null)
const badgeAlerts = computed(() => badge?.value.alerts || [])
const syncPending = computed(() => {
  const sync = badge?.value.sync
  if (!sync) return ''
  if (sync.tone === 'unknown') return '外部来源待办没读到'
  if (sync.partial) return `外部来源至少 ${sync.count} 件待处理`
  return sync.count > 0 ? `外部来源 ${sync.count} 件待处理` : ''
})
const badgeFailed = computed(() => Boolean(badge?.value.failed))
const hasPending = computed(() => badgeAlerts.value.length > 0 || Boolean(syncPending.value) || badgeFailed.value)
const alertTitle = (alert: { title?: string; message?: string } | undefined) => board.plain(alert?.title) || board.plain(alert?.message) || '运行告警'
const server = computed<Pick<OfficeRoom, 'state' | 'text'>>(() => {
  const summary = overview.value?.summary
  if (!summary) return { text: '正在读…', state: 'idle' }
  const broken = problemText(board.deviceProblems.value)
  if (broken) return { text: broken, state: 'stuck' }
  const alerts = badgeAlerts.value
  if (alerts.length) {
    const more = alerts.length > 1 ? `等 ${alerts.length} 条` : ''
    return { text: `${alertTitle(alerts[0])}${more}`, state: alerts.some((item) => item.severity === 'critical') ? 'stuck' : 'watch' }
  }
  if (syncPending.value) return { text: syncPending.value, state: 'watch' }
  if (badgeFailed.value) return { text: '告警没读到', state: 'watch' }
  return { text: channelText(summary), state: summary.channels_connected === 0 ? 'stuck' : 'work' }
})

const openAgent = computed(() => overview.value?.agents.find((agent) => agent.agent_id === openId.value) || null)
const leads = computed(() => openAgent.value?.agent_id === SUPERVISOR_ID)
const roomJob = computed(() => ({ 'duty-desk': 'duty_desk', 'generic-reader': 'reader' } as const)[openId.value])
const openOwn = computed(() => assistants.value.find((row) => OWN + row.name === openId.value))
const adding = computed(() => openId.value === '+' && canManage.value)
const openKind = computed(() => kindOf(String(route.query.kind || '')))
const openPerson = computed(() => person(String(route.query.person || '')))
const modelLabels = computed(() => new Map((overview.value?.channels.channels || []).flatMap((channel) => channel.models.map((model) => [model.model_id, model.label]))))
const companyModel = computed(() => overview.value?.agents.find((agent) => agent.agent_id === SUPERVISOR_ID)?.route.primary?.label || '')
const taken = computed(() => [...(overview.value?.agents || []).map((agent) => agent.name), ...assistants.value.map((row) => row.name)])
const page = (query: Record<string, string>) => ({ query: { ...route.query, ...query } })
// 这一位首页的几行：左边叫什么，右边一句现在是什么样，点进下一页。规矩只在规则页，不在这里再放一份。
const rows = computed(() => {
  const agent = openAgent.value
  if (!agent) return []
  return [
    { title: '用哪个模型', side: routeText(agent.route), to: page({ at: 'model' }) },
    ...(leads.value ? [{ title: '主动发消息', side: summary(), to: page({ at: 'push' }) }, { title: '谁能问它', side: askSummary(), to: page({ at: 'ask' }) }] : []),
    { title: '要守的规矩', side: '', to: { path: '/customize/rules', query: { who: agent.agent_id } } },
    { title: '用了多少', side: `今天 ${countText(agent.usage.today.runs)} 次`, to: page({ at: 'usage' }) },
  ]
})
const stepTitle = (agent: AgentSummary) => (agent.kind === 'reader' ? `${stepName(agent)} · ${bookName(agent)}` : stepName(agent))

function select(open?: string) {
  board.selectedKey.value = ''
  void router.push({ query: { open } })
}
const pickedFigure = ref('plain')

const profile = ref<AgentProfile | null>(null)
async function readProfile(agentId: string) {
  profile.value = null
  const loaded = await getAgentProfile(agentId).catch(() => null)
  if (openId.value === agentId) profile.value = loaded
}
watch(() => openAgent.value?.agent_id, (id) => { if (id) void readProfile(id) }, { immediate: true })
async function afterSave() {
  await load()
  if (openAgent.value) await readProfile(openAgent.value.agent_id)
}
</script>

<template>
  <ModuleHistoryView v-if="route.query.history === 'system'" />
  <div v-else class="agent-team">
    <p v-if="team.error.value" class="agent-team__error" role="alert">
      助手没读到{{ team.error.value instanceof Error ? '：' + team.error.value.message : '' }}
      <Button variant="ghost" size="xs" @click="load">重试</Button>
    </p>
    <p v-else-if="loading || (overview && !openId && board.loading.value)" class="agent-team__muted" role="status">{{ overview ? '正在更新…' : '正在读…' }}</p>
    <p v-if="board.error.value" class="agent-team__error" role="alert">{{ board.error.value }} <Button variant="ghost" size="xs" @click="board.loadAll">再试一次</Button></p>

    <template v-if="overview && !openId">
      <AgentOffice :rooms="officeRooms" :server="server" :can-add="canManage" @select="select" />
      <Button variant="ghost" :icon="RefreshCw" class="agent-team__again" label="再读一次" tooltip="再读一次" :disabled="refreshing" @click="refreshOffice" />
    </template>
    <template v-else-if="overview && confirmed">
      <UiCard v-if="openOwn || (adding && overview.assistant_form)">
        <AssistantHead v-if="openOwn" :name="openOwn.name" :figure="figureFor(openOwn.name)" :from="openOwn.enabled ? '' : '停用了'" />
        <AssistantHead v-else name="加一位助手" :figure="pickedFigure" />
        <AssistantForm v-if="overview.assistant_form" :key="openId" :form="overview.assistant_form" :row="openOwn" :company-model="companyModel" :model-labels="modelLabels"
          :taken="taken" :can-edit="canManage" @figure="pickedFigure = $event" @done="select()" />
      </UiCard>
      <template v-else-if="openId === 'models' && at === 'usage'">
        <UiPageHeader title="用了多少" />
        <UiCard><ModelRoomCard :overview="overview"><OpsStatusList :board="board" :show-errors="canReadErrors" /></ModelRoomCard></UiCard>
      </template>
      <UiCard v-else-if="openId === 'models'" class="customize-card">
        <AssistantHead name="设备间" figure="plain" />
        <section v-if="hasPending" class="agent-team__ops" aria-label="要处理">
          <h3>要处理<Button v-if="badgeAlerts.length" variant="ghost" size="xs" class="agent-team__more" route="/messages/attention?m=system" icon-right="lucide-arrow-right">去处理</Button></h3>
          <ul class="agent-team__pending">
            <li v-for="(alert, index) in badgeAlerts" :key="`${alert.title}-${index}`" :class="{ 'is-danger': alert.severity === 'critical' }">
              <strong>{{ alertTitle(alert) }}</strong>
              <small v-if="alert.detected_at">{{ board.when(board.serverTime(alert.detected_at)) }}</small>
            </li>
            <li v-if="syncPending"><strong>{{ syncPending }}</strong>
              <Button variant="ghost" size="xs" route="/messages/attention?m=external_sync" icon-right="lucide-arrow-right">去处理</Button></li>
            <li v-if="badgeFailed"><strong>告警没读到</strong></li>
          </ul>
        </section>
        <section class="agent-team__ops" aria-label="后台">
          <h3>后台<small v-if="board.checkedAt.value">{{ board.when(board.checkedAt.value) }}</small>
            <Button variant="ghost" size="xs" class="agent-team__more" :route="{ query: { history: 'system' } }" icon-right="lucide-arrow-right">以前的告警</Button></h3>
          <p v-if="board.loading.value && !board.loaded.value" class="agent-team__muted">正在读取</p>
          <OpsStatusList v-else :board="board" :rows="board.deviceRows.value" />
        </section>
        <ul><CustomizeRow title="用了多少" :side="`今天 ${countText(overview.summary.today_runs)} 次`" :to="page({ at: 'usage' })" /></ul>
      </UiCard>
      <UiCard v-else-if="openId === BOOKKEEPER" class="customize-card">
        <AssistantHead name="记账员" figure="postman" from="在后台干活" />
        <p>单子、消息、邮件、办公文件来了，它读、查、复核、记账、归档。拿不准的停下来问您，在工作台“要你处理”里。</p>
        <p>今天{{ tally }} <Button v-if="held.length" variant="ghost" size="xs" :route="`/messages/attention?tab=${held.includes('duty') ? 'duty' : 'todo'}`" icon-right="lucide-arrow-right">去工作台看停着的</Button></p>
        <ul><CustomizeRow v-for="agent in back" :key="agent.agent_id" :title="stepTitle(agent)" :side="stateOf(agent).text" :to="{ query: { open: agent.agent_id, in: BOOKKEEPER } }" /></ul>
      </UiCard>
      <template v-else-if="openAgent">
        <AgentModel v-if="at === 'model'" :agent="openAgent" :profile="profile" :today="today" :can-edit="canRoute" @saved="afterSave" />
        <AgentUsage v-else-if="at === 'usage'" :agent="openAgent" :profile="profile" :today="today" :activity="activity ? activity[openAgent.agent_id] || null : undefined" />
        <template v-else-if="at === 'push' && leads">
          <NotifyAdd v-if="route.query.person === 'new'" />
          <template v-else-if="route.query.kind || route.query.person">
            <p v-if="!messagesLoaded && messagesError" class="agent-team__error" role="alert">{{ messagesError }} <Button variant="ghost" size="xs" @click="loadMessages(true)">再读一次</Button></p>
            <p v-else-if="!messagesLoaded" class="agent-team__muted" role="status">正在读…</p>
            <NotifyKind v-else-if="openKind" :kind="openKind" />
            <NotifyPerson v-else-if="openPerson" :key="openPerson.user" :who="openPerson" />
            <p v-else class="agent-team__muted">{{ route.query.kind ? '这种消息不在了。' : '这个人不在名单里了。' }}</p>
          </template>
          <NotifyHome v-else />
        </template>
        <AskWho v-else-if="at === 'ask' && leads" />
        <UiCard v-else class="customize-card">
          <AssistantHead :name="leads ? openAgent.name : stepTitle(openAgent)" :figure="openAgent.figure || 'postman'" :from="leads ? '跟您说话' : openAgent.plugin ? `跟着“${openAgent.plugin}”插件来的` : ''" />
          <p>{{ openAgent.duty }}</p>
          <ul><CustomizeRow v-for="row in rows" :key="row.title" v-bind="row" /></ul>
          <TeamBoard v-if="roomJob" :job="roomJob" :can-edit="canEdit" :when="board.when" />
          <ReaderTrialRun v-if="openAgent.agent_id === 'generic-reader' && canEdit" />
        </UiCard>
      </template>
      <p v-else class="agent-team__muted">这位助手不在了。</p>
    </template>
  </div>
</template>

<style scoped>
.agent-team { display: grid; gap: var(--ds-space-3); min-width: 0; }
:deep(.agent-team__again) { justify-self: end; }
.agent-team__error { display: flex; align-items: center; gap: var(--ds-space-2); margin: 0; color: var(--ds-danger); }
.agent-team__ops { display: grid; gap: var(--ds-space-2); min-width: 0; padding: var(--ds-space-3) 0; border-top: 1px solid var(--ds-line); }
.agent-team__ops h3 { display: flex; align-items: baseline; gap: var(--ds-space-2); margin: 0; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.agent-team__ops h3 small { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); }
.agent-team__muted { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.agent-team__more { margin-left: auto; font-weight: var(--ds-weight-regular); }
.agent-team__pending { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; }
.agent-team__pending li { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--ds-space-2); padding: var(--ds-space-2) var(--ds-space-3); border-radius: var(--ds-radius-tag); background: var(--ds-warn-bg); color: var(--ds-warn); font-size: var(--ds-fs-caption); }
.agent-team__pending li.is-danger { background: var(--ds-danger-bg); color: var(--ds-danger); }
.agent-team__pending strong { font-weight: var(--ds-weight-medium); }
.agent-team__pending small { color: var(--ds-muted); }
</style>
