// 运行状态（12-06 所有者定并进智能助手页）：设备间看后台和近 7 天出过的错；总管那间只借微信两项判断房牌亮不亮红点。
// “当下健康”（运行快照）走后端实时接口——声明的例外：本来就要实时；出过的错直读 ERPNext 报错日志（口径见 erpnext/supervisor.ts），只在设备间“用了多少”开着时读。
// 收群消息、外面拉来的数据在“连接器”里看，这里不再放一份（01-02 盘点：两处各一份、口径不一）；发出去的微信记录并进“主动发消息”每一种的“上一次”。
import { MESSAGE_SOURCE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { computed, ref } from 'vue'
import { parseServerTime } from '@bizhub-shared/snapshotFreshness'
import { getSupervisorWechat } from '@/api'
import { siteToday, useScopedRead } from '@/erpnext/documents'
import { useErrorLog, useErrorLogGroups, useLatestErrorLog } from '@/erpnext/supervisor'

export type AnyRow = Record<string, any>
export type Level = 'ok' | 'busy' | 'watch' | 'bad'
export type StatusRow = { key: string; group: string; name: string; scope: string; last: string; level: Level; lines: string[]; evidence: string[] }

export function useOpsBoard(options: { errorsOn: () => boolean }) {
  // 一张卡里同时只展开一行。
  const selectedKey = ref('')
  const wechat = ref<AnyRow | null>(null)
  const loading = ref(false)
  const error = ref('')

  // 时刻一律经共用 parseServerTime 读（全站北京时间口径，不带时区的当北京时间，#3880）。
  const serverTime = (value: unknown): Date | null => parseServerTime(value)
  function bj(date: Date) {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
    }).formatToParts(date).reduce<Record<string, string>>((acc, part) => ({ ...acc, [part.type]: part.value }), {})
    return { day: `${parts.year}-${parts.month}-${parts.day}`, md: `${Number(parts.month)}/${Number(parts.day)}`, hm: `${parts.hour === '24' ? '00' : parts.hour}:${parts.minute}` }
  }
  const todayKey = bj(new Date()).day
  const hm = (date: Date | null) => (date ? bj(date).hm : '')
  // 今天只写时分，别的日子写 M/D 时分。
  function when(date: Date | null) {
    if (!date) return ''
    const parts = bj(date)
    return parts.day === todayKey ? parts.hm : `${parts.md} ${parts.hm}`
  }

  function plain(value: unknown) {
    return String(value ?? '')
      .replace(/\*\*([^*]+)\*\*/g, '$1').replace(/`([^`]+)`/g, '$1').replace(/【[^】]*】/g, '')
      .replace(/\b(REV|OBS)-\d+\b/g, '').replace(/ClawBot\s*/gi, '').replace(/WorkTool\s*/gi, '')
      .replace(/企业微信\s*ingest/gi, '群消息同步').replace(/\bCLIProxyAPI\b/g, '模型代理').replace(/\bVPS\b/g, '服务器')
      .replace(/\bagents?\b/gi, '自动处理').replace(/bridge ready/gi, '发送通道已就绪')
      .replace(/\bruntime\s*health\b/gi, '运行检查').replace(/\bruntime\b/gi, '运行')
      .replace(/Freshness[：:]\s*\w+[，,]?\s*(约\s*[\d.]+\s*分钟)?。?/gi, '').replace(/[，,]?\s*最新游标\s*seq=\d+/gi, '').replace(/\bseq=\d+/gi, '')
      .replace(/(状态|说明)[：:]\s*/g, '').replace(/\s+/g, ' ').replace(/([\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])/g, '$1').trim()
  }
  const sentences = (value: unknown) => plain(value).split(/(?<=[。；])\s*/).map((item) => item.trim()).filter(Boolean)

  const snapshot = computed<AnyRow>(() => wechat.value?.snapshot || {})
  const digests = computed<AnyRow>(() => snapshot.value.module_digests || {})
  function levelOf(status: unknown): Level {
    const text = String(status ?? '').toLowerCase()
    if (['critical', 'error', 'blocked', 'failed'].includes(text)) return 'bad'
    return ['warning', 'watch', 'stale', 'needs_human'].includes(text) ? 'watch' : 'ok'
  }

  const AGENT_GROUPS: Array<[string, string]> = [['growth', '生长群'], ['processing', '加工群'], ['trade', '采购销售群']]
  function agentsRow(item: AnyRow): StatusRow {
    const agents = digests.value.group_agents?.agents || {}
    let level = levelOf(item.status)
    const busy: string[] = []
    const lines: string[] = []
    for (const [key, label] of AGENT_GROUPS) {
      const agent = agents[key]
      if (!agent) continue
      const pending = Number(agent.pending_count || 0)
      const failures = Number(agent.backoff?.consecutive_failures || 0)
      const since = serverTime(agent.oldest_pending_at)
      if (pending > 0) busy.push(`${label}还有 ${pending} 条在处理`)
      lines.push(pending > 0 ? `${label}：还有 ${pending} 条在处理${since ? `，最早一条 ${when(since)} 收到` : ''}${failures ? `，连续失败 ${failures} 次` : ''}。` : `${label}：空着。`)
    }
    if (level === 'ok' && busy.length) level = 'busy'
    if (levelOf(item.status) !== 'ok') lines.unshift(...sentences(item.detail))
    return { key: 'agents', group: '后台', name: '群消息自动处理', scope: busy.length ? busy.join('；') : '现在都空着', last: '', level, lines, evidence: [plain(item.detail)].filter(Boolean) }
  }

  // 后台行自带正式站的名字（站点配置）；微信两项只用来点总管房牌。
  const BASIC: Array<{ key: string, match: RegExp, group: string, name: string }> = [
    { key: 'private-qa', match: /私聊/, group: '微信', name: '微信里问系统' },
    { key: 'push', match: /主动|WorkTool|发送/i, group: '微信', name: '主动发微信' },
    { key: 'backend', match: /^$/, group: '后台', name: '' },
  ]
  // 外面拉来的数据、收群消息：连接器里有，这里跳过。
  const elsewhere = (item: AnyRow) => Boolean(item.source_key) || item.key === 'ingest'
    || /ingest|消息同步|顺丰|考勤|电网|用电/i.test(String(item.name || '')) || String(item.name || '').includes(MESSAGE_SOURCE_CONFIG.mail.keyword)

  const statusRows = computed<StatusRow[]>(() => (wechat.value?.health_coverage || []).flatMap((item: AnyRow): StatusRow[] => {
    const name = String(item.name || '')
    if (/三群|群\s*agent|agent/i.test(name)) return [agentsRow(item)]
    if (elsewhere(item)) return []
    const meta = BASIC.find((entry) => (item.key ? entry.key === item.key : entry.match.test(name)))
    const level = levelOf(item.status)
    const lines = meta?.key === 'backend' ? sentences(snapshot.value.status_text) : []
    if (level !== 'ok') lines.push(...sentences(item.detail))
    return [{ key: meta?.key || `other:${name}`, group: meta?.group || '后台', name: meta?.name || plain(name), scope: '', last: '', level, lines, evidence: [plain(item.detail)].filter(Boolean) }]
  }))
  const checkedAt = computed(() => serverTime(snapshot.value.generated_at))

  // 出过的错：近 7 天的报错日志，服务器按标题分组计数，另数最近 24 小时。读报错日志要系统管理员权限。
  const errorSince = computed(() => {
    const day = new Date(`${siteToday()}T12:00:00+08:00`)
    day.setDate(day.getDate() - 6)
    return `${bj(day).day} 00:00:00`
  })
  const errorReads = useScopedRead(() => (options.errorsOn() ? errorSince.value : ''), () => {
    if (!options.errorsOn()) return null
    const recent = bj(new Date(Date.now() - 24 * 3600 * 1000))
    return { week: useErrorLogGroups(errorSince, 'week'), day: useErrorLogGroups(ref(`${recent.day} ${recent.hm.slice(0, 2)}:00:00`), 'day'), latest: useLatestErrorLog(errorSince) }
  })
  type ErrorGroup = { key: string, title: string, count: number, recent: number, last: string }
  const errorGroups = computed<ErrorGroup[]>(() => {
    const recent = new Map<string, number>()
    for (const row of errorReads.value?.day.data || []) {
      const title = plain(row.method || '') || '没写标题的出错'
      recent.set(title, (recent.get(title) || 0) + (Number(row.n) || 0))
    }
    const groups = new Map<string, ErrorGroup>()
    for (const row of errorReads.value?.week.data || []) {
      const title = plain(row.method || '') || '没写标题的出错'
      const at = String(row.last || '').slice(5, 16)
      const group = groups.get(title)
      if (group) {
        group.count += Number(row.n) || 0
        if (at > group.last) group.last = at
      } else groups.set(title, { key: `err:${title}`, title, count: Number(row.n) || 0, recent: recent.get(title) || 0, last: at })
    }
    return [...groups.values()].sort((x, y) => y.last.localeCompare(x.last))
  })
  const errorsUnread = computed(() => Boolean(errorReads.value?.week.error))
  const errorTotal = computed(() => errorGroups.value.reduce((sum, group) => sum + group.count, 0))
  const errorRecent = computed(() => errorGroups.value.reduce((sum, group) => sum + group.recent, 0))
  const errorRecentKinds = computed(() => errorGroups.value.filter((group) => group.recent > 0).length)
  const errorLatest = computed(() => errorGroups.value.map((group) => group.last).sort().pop() || '')
  const ERROR_KEY = 'err:summary'
  const selectedError = computed(() => (selectedKey.value === ERROR_KEY && errorGroups.value.length ? { latest: errorReads.value?.latest.data?.[0]?.name || '' } : null))
  const errorDetail = useScopedRead(() => selectedError.value?.latest || '', () => (selectedError.value?.latest ? useErrorLog(selectedError.value.latest) : null))

  async function loadAll() {
    loading.value = true
    error.value = ''
    try {
      wechat.value = await getSupervisorWechat() as AnyRow
    } catch {
      error.value = '运行状态读取失败，稍后再试。'
    }
    loading.value = false
  }

  // 分房间：微信两项归总管（只点房牌），其余归设备间。出事的（红）和要人确认的（黄）亮红点。
  const isProblem = (row: StatusRow) => row.level === 'bad' || row.level === 'watch'
  const directorProblems = computed(() => statusRows.value.filter((row) => row.group === '微信' && isProblem(row)))
  const deviceRows = computed(() => statusRows.value.filter((row) => row.group !== '微信'))
  const deviceProblems = computed(() => deviceRows.value.filter(isProblem))

  return {
    selectedKey, loading, error, loaded: computed(() => Boolean(wechat.value)),
    deviceRows, directorProblems, deviceProblems, checkedAt,
    errorGroups, errorsUnread, errorTotal, errorRecent, errorRecentKinds, errorLatest, ERROR_KEY, selectedError, errorDetail,
    loadAll, todayKey, hm, when, plain, serverTime,
  }
}

export type OpsBoard = ReturnType<typeof useOpsBoard>
