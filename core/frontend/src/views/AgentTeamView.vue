<script setup lang="ts">
// 定制 → 助手（所有者 12-24 点头的样图；12-25 晚“AI 太多”，自带的合成两位）：一栋剖面办公楼，总管跟人说话，记账员在后台干活，
// 老板另加的接着排，最后是设备间和一间空房。记账员房里是四道工序，一道一行，点进去是整页：换模型、补几句、看它干了什么。
// 进了哪间写在地址里：?open=<编号>，外壳照它收起页签；?in=<哪间房> 是从房里点进来的，退回那间。
// 自带的来自后端运行时，老板加的来自账本官方助手单（composables/useAssistants.ts）。实时例外（取数处注明）：“谁正在干什么”是运行时当下的状态，
// 运行状态没有单据推送。打开房间、在房间内收到待办变化时刷新活动，外围状态白天两分钟、夜间五分钟核对一次，隐藏即停。
// 12-06 所有者定：微信问答、主动推送和推送记录在总管那间，收群消息、后台、外面拉来的数据在设备间；
// 出问题时那间房亮红点、房牌写哪一项出了问题。旧地址（/supervisor、/supervisor/wechat、?agent=）转到对应的房间（?sel= 展开那一行）。
import { computed, defineAsyncComponent, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Button, toast } from 'frappe-ui'
import { BEIJING_TIME_ZONE } from '@bizhub-shared/snapshotFreshness'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { RefreshCw } from '@lucide/vue'
import UiCard from '../components/ui/UiCard.vue'
import UiFold from '../components/ui/UiFold.vue'
import AgentOffice, { type OfficeRoom } from '../components/agent-team/AgentOffice.vue'
import AgentCard from '../components/agent-team/AgentCard.vue'
import AssistantForm from '../components/agent-team/AssistantForm.vue'
import AssistantHead from '../components/agent-team/AssistantHead.vue'
import CustomizeField from '../components/customize/CustomizeField.vue'
import CustomizeRow from '../components/customize/CustomizeRow.vue'
import ReaderTrialRun from '../components/agent-team/ReaderTrialRun.vue'
import ModelRoomCard from '../components/agent-team/ModelRoomCard.vue'
import OpsStatusList from '../components/agent-team/OpsStatusList.vue'
import PushRecords from '../components/agent-team/PushRecords.vue'
import TeamBoard from '../components/agent-team/TeamBoard.vue'
import { useOpsBoard, type StatusRow } from '../components/agent-team/opsBoard'
import {
  ATTENTION_LIST_CHANGED_EVENT, getAgentActivity, getAgentProfile, agentTeamRead, probeAgentChannels,
  getDashboardControlRoom, liveResourceKey, salesLedgerReadOptions,
  type AgentActivity, type AgentProfile, type AgentSummary,
} from '../api'
import { deskRole, getCurrentAccessProfile, hasPermission, requiredPermissionsForPath } from '../stores/auth'
import { assistants, assistantsReady, loadAssistants } from '../composables/useAssistants'
import { useDocumentUpdates } from '../erpnext/realtime'
import { useSharedAttentionBoard } from '../erpnext/attention'
import { loadReceivers } from '../erpnext/handover'
import { may } from '../erpnext/rights'
import { aiBadgeKey, bookName, channelText, roomState, routeText, stepName } from '../components/agent-team/agentTeamDisplay'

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
const probing = ref(false)
const canEdit = computed(() => getCurrentAccessProfile().roles.includes('admin'))
// 换模型和填钥匙只认系统管理员。
const canRoute = computed(() => canEdit.value && deskRole.value === 'System Manager')
// 报错日志账本只给系统管理员看，别人打开设备间不去读，也不写“没读到”。
const canReadErrors = computed(() => deskRole.value === 'System Manager')

// 老板另加的助手：编号带前缀，和后端活动、用量同一个写法。
const OWN = 'assistant:'
const canManage = computed(() => may('Flow Agent', 'create') && confirmed.value && assistantsReady.value && Boolean(overview.value?.assistant_form))
// 总管出的卡、客户自己的 AI 加改的也是这种单，账本一有动静就重读。
useDocumentUpdates(['Flow Agent'], canManage, () => void loadAssistants())
const openId = computed(() => String(route.query.open || ''))
watch(() => [route.query.agent, route.query.tab], ([agent, tab]) => {
  const open = agent === 'director' ? SUPERVISOR_ID : agent || (tab === 'models' ? 'models' : '')
  if (open) void router.replace({ query: { ...route.query, agent: undefined, tab: undefined, open } })
}, { immediate: true })

// 运行状态和推送记录（原运行预警）：推送记录只在总管室卡开着时读，报错日志只在设备间卡开着时读。
const board = useOpsBoard({
  pushOn: () => openId.value === SUPERVISOR_ID,
  errorsOn: () => openId.value === 'models' && canReadErrors.value,
  pushType: () => String(route.query.type ?? ''),
})
board.selectedKey.value = String(route.query.sel ?? '')
// 从“工作台”的告警、推送链接点进来的，微信那一段直接展开。
const cameForWechat = Boolean(route.query.sel || route.query.type)
function selectType(key: string) {
  void router.replace({ query: { ...route.query, type: key === 'all' ? undefined : key, sel: undefined } })
}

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
  if (!board.loading.value) void board.loadAll()
  const hour = Number(siteHour.format(new Date()))
  timer = window.setTimeout(refreshOffice, (hour >= 22 || hour < 7 ? 5 : 2) * 60_000)
}
// 刷新小图标：点一下各房间、设备间和简报原地再读一次。
const refreshing = computed(() => loading.value || board.loading.value)
function refreshAll() {
  refreshOffice()
  void controlRoom.refresh()
}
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
const front = computed(() => agents.value.filter((agent) => ['supervisor', 'brief'].includes(agent.kind)))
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
const steps = computed(() => [...new Set(back.value.map(stepName))].map((name) => ({ name, agents: back.value.filter((agent) => stepName(agent) === name) })))
const stepLink = (agent: AgentSummary) => ({ query: { open: agent.agent_id, in: agent.kind === 'brief' ? SUPERVISOR_ID : BOOKKEEPER } })
const stepAction = (agent: AgentSummary) => (canRoute.value && agent.route.switchable ? '换模型' : '看详情')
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
function alertTitle(alert: { title?: string; message?: string } | undefined) {
  return board.plain(alert?.title) || board.plain(alert?.message) || '运行告警'
}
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
const roomJob = computed(() => ({ 'duty-desk': 'duty_desk', 'generic-reader': 'reader' } as const)[openId.value])
const openOwn = computed(() => assistants.value.find((row) => OWN + row.name === openId.value))
const adding = computed(() => openId.value === '+' && canManage.value)
const modelLabels = computed(() => new Map((overview.value?.channels.channels || []).flatMap((channel) => channel.models.map((model) => [model.model_id, model.label]))))
const companyModel = computed(() => overview.value?.agents.find((agent) => agent.agent_id === SUPERVISOR_ID)?.route.primary?.label || '')
const taken = computed(() => [...(overview.value?.agents || []).map((agent) => agent.name), ...assistants.value.map((row) => row.name)])
// 仅在有控制室且有权看的企业打开简报助手时，复用大屏的同一份快照，不另查日志或触发生成。
const briefer = computed(() => (openId.value === SUPERVISOR_ID ? front.value.find((agent) => agent.kind === 'brief') : undefined))
const showBrief = computed(() => Boolean(briefer.value)
  && requiredPermissionsForPath('/dashboard').includes('dashboard.read') && hasPermission('dashboard.read'))
const controlRoom = useReadResource<{ director_summary?: { text: string; generated_at?: string; stale?: boolean } }>({
  enabled: showBrief,
  key: () => liveResourceKey('dashboard-control-room'),
  readOptions: salesLedgerReadOptions,
  fetcher: async () => (await getDashboardControlRoom({ timeout: 30_000 })).data,
  background: true,
})
const brief = computed(() => controlRoom.data.value?.director_summary)

function select(open?: string) {
  board.selectedKey.value = ''
  void router.push({ query: { ...route.query, sel: undefined, type: undefined, open } })
}

const pickedFigure = ref('plain')

const profile = ref<AgentProfile | null>(null)
const profileError = ref('')
async function readProfile(agentId: string) {
  profile.value = null
  profileError.value = ''
  try {
    const loaded = await getAgentProfile(agentId)
    if (openId.value === agentId) profile.value = loaded
  } catch (error) {
    profileError.value = error instanceof Error ? error.message : '没读到'
  }
}
watch(() => openAgent.value?.agent_id, (id) => { if (id) void readProfile(id) }, { immediate: true })

async function afterSave() {
  await load()
  if (openAgent.value) {
    const loaded = await getAgentProfile(openId.value).catch(() => null)
    if (loaded) profile.value = loaded
  }
}
async function probe() {
  probing.value = true
  try {
    await probeAgentChannels()
    await load()
    toast.success('各模型通道已重新测速')
  } catch (error) {
    toast.error(error instanceof Error ? error.message : '测速没做成，请重试')
  } finally {
    probing.value = false
  }
}

const usageRows = computed(() => (overview.value?.usage.rows || []).filter((row) => (
  openId.value === SUPERVISOR_ID ? (row.agent_id === SUPERVISOR_ID || row.agent_id === 'director') : row.agent_id === openId.value
)))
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
      <Button variant="ghost" :icon="RefreshCw" class="agent-team__again" label="再读一次" tooltip="再读一次" :disabled="refreshing" @click="refreshAll" />
    </template>
    <template v-else-if="overview && confirmed">
      <UiCard v-if="openOwn || (adding && overview.assistant_form)">
        <AssistantHead v-if="openOwn" :name="openOwn.name" :figure="figureFor(openOwn.name)" :from="openOwn.enabled ? '' : '停用了'" />
        <AssistantHead v-else name="加一位助手" :figure="pickedFigure" />
        <AssistantForm v-if="overview.assistant_form" :key="openId" :form="overview.assistant_form" :row="openOwn" :company-model="companyModel" :model-labels="modelLabels"
          :taken="taken" :can-edit="canManage" @figure="pickedFigure = $event" @done="select()" />
      </UiCard>
      <UiCard v-else-if="openId === 'models'" title="设备间"><ModelRoomCard :overview="overview" :can-edit="canEdit" :probing="probing" @probe="probe">
        <section v-if="hasPending" class="agent-team__ops" aria-label="要处理">
          <h3>要处理<Button v-if="badgeAlerts.length" variant="ghost" size="xs" class="agent-team__more" route="/messages/attention?m=system" icon-right="lucide-arrow-right">去处理</Button></h3>
          <ul class="agent-team__pending">
            <li v-for="(alert, index) in badgeAlerts" :key="`${alert.title}-${index}`" :class="{ 'is-danger': alert.severity === 'critical' }">
              <strong>{{ alertTitle(alert) }}</strong>
              <small v-if="alert.detected_at">{{ board.when(board.serverTime(alert.detected_at)) }}</small>
              <p v-if="alert.message && board.plain(alert.message) !== alertTitle(alert)">{{ board.plain(alert.message) }}</p>
            </li>
            <li v-if="syncPending">
              <strong>{{ syncPending }}</strong>
              <Button variant="ghost" size="xs" route="/messages/attention?m=external_sync" icon-right="lucide-arrow-right">去处理</Button>
            </li>
            <li v-if="badgeFailed"><strong>告警没读到</strong></li>
          </ul>
        </section>
        <section class="agent-team__ops" aria-label="运行状态">
          <h3>运行状态<small v-if="board.checkedAt.value">{{ board.when(board.checkedAt.value) }}</small>
            <Button variant="ghost" size="xs" class="agent-team__more" :route="{ query: { history: 'system' } }" icon-right="lucide-arrow-right">以前的告警</Button></h3>
          <p v-if="board.loading.value && !board.loaded.value" class="agent-team__muted">正在读取</p>
          <OpsStatusList v-else :board="board" :groups="board.deviceGroups.value" :show-errors="canReadErrors" />
          <p v-if="board.syncError.value" class="agent-team__muted">{{ board.syncError.value }}，只列了运行检查里的几项。</p>
        </section>
      </ModelRoomCard></UiCard>
      <template v-else-if="openId === BOOKKEEPER">
        <UiCard>
          <AssistantHead name="记账员" figure="postman" from="在后台干活" />
          <CustomizeField label="管什么"><p>单子、消息、邮件、办公文件来了，它读、查、复核、记账、归档。拿不准的停下来问您，在工作台“要你处理”里。</p></CustomizeField>
          <CustomizeField label="今天"><p>{{ tally }} <Button v-if="held.length" variant="ghost" size="xs" :route="`/messages/attention?tab=${held.includes('duty') ? 'duty' : 'todo'}`" icon-right="lucide-arrow-right">去工作台看停着的</Button></p></CustomizeField>
        </UiCard>
        <UiCard v-for="(step, index) in steps" :key="step.name" class="customize-card" :title="`${index + 1}　${step.name}`" :subtitle="step.agents.length > 1 ? '一种单子一本手册' : step.agents[0]!.duty">
          <ul>
            <CustomizeRow v-for="agent in step.agents" :key="agent.agent_id" :title="agent.kind === 'reader' ? bookName(agent) : routeText(agent.route)"
              :note="agent.kind === 'reader' ? `${routeText(agent.route)} · ${stateOf(agent).text}` : stateOf(agent).text">
              <span class="agent-team__links">
                <Button v-if="['reader', 'duty'].includes(agent.kind)" variant="ghost" size="xs" :route="{ path: '/customize/rules', query: { who: agent.agent_id } }" icon-right="lucide-arrow-right">看规则</Button>
                <Button variant="ghost" size="xs" :route="stepLink(agent)" icon-right="lucide-arrow-right">{{ stepAction(agent) }}</Button>
              </span>
            </CustomizeRow>
          </ul>
        </UiCard>
      </template>
      <AgentCard v-else-if="openAgent" :key="openAgent.agent_id" :agent="openAgent" :profile="profile" :profile-error="profileError"
        :activity="activity ? activity[openAgent.agent_id] || null : undefined" :today="today" :usage-rows="usageRows"
        :can-edit="canRoute" @saved="afterSave">
        <TeamBoard v-if="roomJob" :job="roomJob" :can-edit="canEdit" :when="board.when" />
        <ReaderTrialRun v-if="openAgent.agent_id === 'generic-reader' && canEdit" />
        <section v-if="briefer" class="agent-team__ops" aria-label="简报">
          <h3>简报<small v-if="brief?.generated_at">{{ board.when(board.serverTime(brief.generated_at)) }}</small>
            <small v-if="brief?.stale || controlRoom.stale.value">待更新</small>
            <Button variant="ghost" size="xs" class="agent-team__more" :route="stepLink(briefer)" icon-right="lucide-arrow-right">{{ stepAction(briefer) }}</Button></h3>
          <p class="agent-team__muted">{{ routeText(briefer.route) }}。{{ briefer.trigger }}</p>
          <template v-if="showBrief">
            <p v-if="controlRoom.failed.value" class="agent-team__error">简报没读到<Button variant="ghost" size="xs" @click="controlRoom.refresh()">重试</Button></p>
            <p v-else-if="brief?.text" class="agent-team__brief">{{ brief.text }}</p>
            <p v-else class="agent-team__muted">{{ controlRoom.initialLoading.value ? '正在读取' : '暂无简报' }}</p>
          </template>
        </section>
        <template v-if="openAgent.agent_id === SUPERVISOR_ID">
          <UiFold class="agent-team__wechat" title="微信问答，发出去的微信" :note="problemText(board.directorProblems.value) || '正常'" :open="cameForWechat">
            <p v-if="board.loading.value && !board.loaded.value" class="agent-team__muted">正在读取</p>
            <OpsStatusList v-else :board="board" :groups="[{ group: '问答和主动发', rows: board.directorRows.value }]" />
            <p class="agent-team__alert" :class="{ 'is-danger': board.alertCard.value.tone === 'danger' }">
              告警：{{ board.alertCard.value.text }}
              <Button v-if="board.typeFilter.value !== 'alert'" variant="ghost" size="xs" @click="selectType('alert')">只看告警</Button>
            </p>
            <PushRecords :board="board" @type="selectType" />
          </UiFold>
        </template>
      </AgentCard>
      <p v-else class="agent-team__muted">这位助手不在了。</p>
    </template>
  </div>
</template>

<style scoped>
.agent-team { display: grid; gap: var(--ds-space-3); min-width: 0; }
:deep(.agent-team__again) { justify-self: end; }
.agent-team__wechat { margin-bottom: calc(-1 * var(--ds-space-6)); border-top: 1px solid var(--ds-line); font-size: var(--ds-fs-caption); }
.agent-team__wechat :deep(.ui-fold__body) { display: grid; gap: var(--ds-space-3); padding-left: 0; }
.agent-team__error { display: flex; align-items: center; gap: var(--ds-space-2); margin: 0; color: var(--ds-danger); }
.agent-team__ops { display: grid; gap: var(--ds-space-2); min-width: 0; }
.agent-team__brief { margin: 0; white-space: pre-wrap; font-size: var(--ds-fs-caption); }
.agent-team__ops h3 { display: flex; align-items: baseline; gap: var(--ds-space-2); margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.agent-team__ops h3 small { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); }
.agent-team__muted { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.agent-team__links { display: flex; gap: var(--ds-space-4); }
.agent-team__more { margin-left: auto; font-weight: var(--ds-weight-regular); }
.agent-team__alert { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--ds-space-2); margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.agent-team__alert.is-danger { color: var(--ds-danger); }
.agent-team__pending { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; }
.agent-team__pending li { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--ds-space-2); padding: var(--ds-space-2) var(--ds-space-3); border-radius: var(--ds-radius-tag); background: var(--ds-warn-bg); color: var(--ds-warn); font-size: var(--ds-fs-caption); }
.agent-team__pending li.is-danger { background: var(--ds-danger-bg); color: var(--ds-danger); }
.agent-team__pending strong { font-weight: var(--ds-weight-medium); }
.agent-team__pending small { color: var(--ds-muted); }
.agent-team__pending p { flex-basis: 100%; margin: 0; color: var(--ds-secondary); }
</style>
