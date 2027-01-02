// “定制 → 助手”页的读数说法：数字、时间、状态各一处写法。
import type { ComputedRef, InjectionKey } from 'vue'
import { sharedReadCache } from '@bizhub-shared/readResourceCache'
import type { AgentActivity, AgentChannel, AgentEffort, AgentModelOption, AgentSummary, AgentUsageTotal } from '@/api'
import type { NavBadge } from '@/composables/useNavBadges'
import { dutyReceiver } from '@/erpnext/handover'

export function countText(value: number | null | undefined): string {
  if (value == null) return '—'
  return value.toLocaleString('zh-CN')
}

// 字数按模型计费的词元数计：一万以上写“万”。
export function tokenText(value: number | null | undefined): string {
  if (value == null) return '—'
  if (value >= 100_000_000) return `${(value / 100_000_000).toFixed(2)} 亿`
  if (value >= 10_000) return `${(value / 10_000).toFixed(value >= 1_000_000 ? 0 : 1)} 万`
  return value.toLocaleString('zh-CN')
}

export function totalTokens(total: AgentUsageTotal | null | undefined): number {
  return (total?.input_tokens || 0) + (total?.output_tokens || 0)
}

export function msText(value: number | null | undefined): string {
  if (value == null) return '—'
  return value >= 10_000 ? `${(value / 1000).toFixed(1)} 秒` : `${value.toLocaleString('zh-CN')} 毫秒`
}

export function whenText(value: string | null | undefined, today: string): string {
  if (!value) return '—'
  const day = value.slice(0, 10)
  const time = value.slice(11, 16)
  if (day === today) return `今天 ${time}`
  return `${day.slice(5)} ${time}`.trim()
}

export function modelName(model: AgentModelOption | null | undefined): string {
  return model ? model.label : '不设备用'
}

/** 现在用哪家、备用是哪家、想多久：房间里一行、点进去那一页同一句。 */
export function routeText({ primary, fallback, switchable, reasoning_effort, default_reasoning_effort }: AgentSummary['route']): string {
  const effort = reasoning_effort || default_reasoning_effort
  return [primary?.label || (switchable ? '没选' : '还没干过活'), fallback ? `备用 ${fallback.label}` : switchable && '没有备用', effort && `思考“${effortName(effort)}”`].filter(Boolean).join('，')
}

// 楼里只有两位（所有者 12-25）：总管跟人说话，简报是它写的；其余都是记账员的工序，一类一道，读单底下一种单子一本手册。
const STEP_NAMES: Record<string, string> = { brief: '简报', reader: '读单', duty: '值班台', visual: '复核', office: '给文件归档' }
export const stepName = (agent: AgentSummary) => STEP_NAMES[agent.kind] || agent.name
export const bookName = (agent: AgentSummary) => agent.name.replace(/(识单|读单)?助手$/, '') || '所有单子'

export function channelTone(status: string | undefined): 'done' | 'error' | 'notice' | 'info' {
  if (status === 'ok') return 'done'
  if (status === 'rejected' || status === 'down') return 'error'
  if (status === 'unconfigured') return 'notice'
  return 'info'
}

function checkingText() {
  return sharedReadCache.peek('agent-channels')?.error ? '通道没读到，请再读一次' : '正在核对通道'
}

export function agentState(agent: AgentSummary): { label: string; tone: 'done' | 'error' | 'notice' | 'info' } {
  const primary = agent.route.primary
  if (!primary) return { label: '未设主模型', tone: 'error' }
  if (primary.channel_status === 'checking') return { label: checkingText(), tone: 'info' }
  if (primary.channel_status === 'ok') return { label: '主模型渠道正常', tone: 'done' }
  if (agent.route.fallback?.channel_status === 'ok') return { label: '主模型不通，走备用', tone: 'notice' }
  return { label: `主模型${primary.channel_status_zh || '不通'}`, tone: 'error' }
}

export function channelModels(channel: AgentChannel): string {
  return channel.models.map((model) => model.label).join('、') || '—'
}

// 各模型思考等级的统一中文说法（与后端 agent_model_routing.EFFORT_LABELS_ZH 同源）。
export const EFFORT_LABELS: Record<AgentEffort, string> = {
  none: '不思考',
  low: '快',
  medium: '标准',
  high: '深',
  xhigh: '最深',
  max: '最深',
}
const EFFORT_RANK: Record<AgentEffort, number> = {
  none: 0,
  low: 1,
  medium: 2,
  high: 3,
  xhigh: 4,
  max: 4,
}
const FALLBACK_EFFORTS: Array<{ key: AgentEffort; label: string }> = [
  { key: 'low', label: EFFORT_LABELS.low },
  { key: 'medium', label: EFFORT_LABELS.medium },
  { key: 'high', label: EFFORT_LABELS.high },
  { key: 'xhigh', label: EFFORT_LABELS.xhigh },
]
export function effortName(value: string | null | undefined): string {
  if (!value) return '—'
  return EFFORT_LABELS[value as AgentEffort] || '—'
}
export function modelEffortOptions(
  model: Pick<AgentModelOption, 'efforts' | 'effort_options'> | null | undefined,
): Array<{ key: AgentEffort; label: string }> {
  if (model?.effort_options?.length) {
    return model.effort_options.map((item) => ({ key: item.key, label: item.label || effortName(item.key) }))
  }
  if (model?.efforts?.length) {
    return model.efforts.map((key) => ({ key, label: effortName(key) }))
  }
  return FALLBACK_EFFORTS
}
export function nearestEffort(
  current: AgentEffort | '' | null | undefined,
  options: Array<{ key: AgentEffort; label: string }>,
): AgentEffort | '' {
  if (!options.length) return ''
  if (current && options.some((item) => item.key === current)) return current
  const targetRank = current && current in EFFORT_RANK ? EFFORT_RANK[current] : 3
  let best = options[0]!
  for (const item of options.slice(1)) {
    const bestRank = EFFORT_RANK[best.key] ?? 0
    const itemRank = EFFORT_RANK[item.key] ?? 0
    const diff = Math.abs(itemRank - targetRank) - Math.abs(bestRank - targetRank)
    if (diff < 0 || (diff === 0 && itemRank > bestRank)) best = item
  }
  return best.key
}

// 房间牌子上的实话：卡住（主模型不通又没有可用的备用）、正在干活、待命。
// 后端还没给“正在干什么”时，两分钟内有过调用就算在干活。
const RECENT_MS = 2 * 60 * 1000
export type RoomState = { state: 'work' | 'idle' | 'stuck'; text: string }
export function roomState(agent: AgentSummary, activity: AgentActivity | null | undefined, today: string, now = Date.now()): RoomState {
  // 值班台暂停着、没在运行、没登录：和工作台交活前问的是同一句。
  const gap = agent.kind === 'duty' && dutyReceiver.value?.gap
  if (gap) return { state: 'stuck', text: gap.replace(/^记账员/, '') }
  const health = agentState(agent)
  if (health.tone === 'error') return { state: 'stuck', text: `卡住了：${health.label}` }
  const last = agent.usage.week.last_at
  if (activity) {
    if (activity.busy) return { state: 'work', text: activity.text || '正在干活' }
  } else if (last && now - Date.parse(last) < RECENT_MS) {
    return { state: 'work', text: '正在干活' }
  }
  if (!last) return { state: 'idle', text: '待命' }
  const time = last.slice(0, 10) === today ? last.slice(11, 16) : whenText(last, today)
  return { state: 'idle', text: `待命 · ${time}` }
}

// 设备间房牌：接过的模型通道通不通（“5 条通道，5 条通”读着像没写完，改成都通 / 几条不通）。
export function channelText(summary: { channels_total: number; channels_connected: number | null }): string {
  if (summary.channels_connected == null) return checkingText()
  if (!summary.channels_total) return '还没接模型'
  const down = summary.channels_total - summary.channels_connected
  return down > 0 ? `${summary.channels_total} 条通道，${down} 条不通` : `${summary.channels_total} 条通道都通`
}

// 侧栏“智能助手”角标数的是哪几件事：应用壳读到什么就把同一份交给智能助手页，
// 页面在设备间门牌和卡片里逐件列出来，不另读一份，免得角标亮着页面上找不到（所有者 12-06）。
export type AiBadgeAlert = { severity?: string; module?: string; title?: string; message?: string; detected_at?: string }
export type AiBadgeReasons = {
  // 运行检查里还在响的告警（严重和提醒两级），角标的数就是它们的条数。
  alerts: AiBadgeAlert[]
  // 外部来源在“异常和关注”里待处理的件数。
  sync: NavBadge | null
  // 告警没读到：角标显示“!”。
  failed: boolean
}
export const aiBadgeKey: InjectionKey<ComputedRef<AiBadgeReasons>> = Symbol('aiBadge')
