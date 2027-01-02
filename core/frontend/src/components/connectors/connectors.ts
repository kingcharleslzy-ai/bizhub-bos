// 连接器页的数：叫什么、怎么接、断了怎么办，读各应用自己的登记（账本 bizhub_erp.connectors）；
// 通不通问后台；钥匙谁填的问后台，只有管理员读得到。插件页也从这里取，不另写一份名单。
import { computed } from 'vue'
import { desktopRead } from '@/readStorage'
import { useCall } from 'frappe-ui'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { getAgentChannels, getWebKeys, liveRead, setConnectorSwitch, type AgentChannel, type WebKey } from '../../api'
import { closedPages } from '../../erpnext/session'
import { deskRole, hasPermission } from '../../stores/auth'
import { isReactivePhoneSurface } from '../settings/settingsSurface'
import type { TagMeaning } from '../ui/tagMeaning'

export type Link = [label: string, address: string]
export type Step = { t: string; d?: string; link?: Link; go?: Link; copy?: string; form?: boolean; register?: boolean; scan?: boolean }
export type Field = { key: string; label: string; hint?: string; secret?: boolean; optional?: boolean }
export type Connector = {
  key: string; name: string; badge: string; by?: string; block: 'model' | 'in' | 'out' | 'plugin' | 'pack' | 'guide'; line: string; gain: string; need?: string
  cost?: { t: string; link?: Link }; ways_title?: string; ways?: { name: string; server?: string; fill?: Record<string, string>; steps: Step[]; note?: { t: string; link?: Link } }[]
  steps?: Step[]; form?: string; hints?: Record<string, string>; fields?: Field[]; try?: string
  broken?: Step[]; use?: Step[]; lost?: string; bank?: string; faq?: [string, string][]; off?: string; built_in?: boolean; only_when_present?: boolean
  pages?: string[]; agents?: string[]
  tool?: 'member' | 'opening' | 'intake'  // 办事卡里要填的那一块；只有步骤的不写
}
export type Group = { id: string; name: string; sender: string; at: string | null; on_server: boolean; enabled: boolean }
export type Row = {
  key: string; label: string; state: State; status_zh: string; note: string; last_success_at: string | null; last_message_at?: string | null
  switch?: string; groups?: Group[] | null; schedule?: string | null; toggles?: { key: string; label: string; enabled: boolean }[]
}
export type State = 'ok' | 'waiting' | 'notice' | 'error' | 'off' | 'empty' | 'closed'
export type Live = { about: Connector; state: State; status: string; note: string; use: string; row?: Row; key?: WebKey; channel?: AgentChannel }
type ModelUse = { what: string; connector: string; vendor: string; model: string }

export const MEANING: Record<State, TagMeaning> = {
  ok: 'done', waiting: 'plan', notice: 'notice', error: 'error', off: 'info', empty: 'info', closed: 'info',
}

// 手机上只看不改；只读账号（电视、只读查看员）看得到，不能拨、不能填。
export const lookOnly = () => isReactivePhoneSurface() || !hasPermission('operations.write')

/** 停用、重新打开。插件带来的页面跟着收起、放回，这个窗口当场就变，别人的下次打开时变。 */
export async function turn({ about, row }: Live, enabled: boolean) {
  await setConnectorSwitch({ key: row!.switch!, enabled })
  closedPages.value = new Set([...closedPages.value].filter(page => !about.pages?.includes(page)).concat(enabled ? [] : about.pages ?? []))
}

export function useConnectors() {
  const status = liveRead('/api/ops/external-sync/status')
  const reads = {
    list: useCall<Connector[]>({ url: '/api/v2/method/bizhub_erp.connectors.listing', ...desktopRead('desktop-connector-list') }),
    status: useReadResource({ key: () => status.key, fetcher: status.fetcher, background: true, readOptions: { ttlMs: 0 } }),
    channels: useReadResource({ key: 'agent-channels', fetcher: getAgentChannels, background: true }),
    // 不是管理员读不到这一份，就不去要；填写、试一下、停用跟着不出现。
    keys: useReadResource({ key: 'web-keys', fetcher: getWebKeys, enabled: () => deskRole.value === 'System Manager', background: true }),
  }
  const hub = computed(() => reads.status.data.value?.data?.connector_hub as { connectors: Row[]; model_use: ModelUse[] } | undefined)
  const uses = computed(() => hub.value?.model_use ?? [])

  function live(about: Connector): Live {
    const row = hub.value?.connectors.find(item => item.key === about.key)
    const key = reads.keys.data.value?.keys.find(item => item.key === about.key)
    const channel = reads.channels.data.value?.channels.find(item => item.channel_id === about.key)
    const use = [...new Set(uses.value.filter(item => item.connector === about.key).map(item => item.what))].join('、')
    const same = { about, use, row, key, channel }
    if (about.built_in) return { ...same, state: 'ok', status: '自带', note: '' }
    if (about.block !== 'model' && !hub.value) return { ...same, state: 'waiting', status: reads.status.error.value ? '状态没读到' : '读取中', note: '' }
    if (about.block !== 'model') return { ...same, state: row?.state ?? 'empty', status: row?.status_zh ?? '还没接', note: row?.note ?? '' }
    if (!channel) return { ...same, state: 'waiting', status: '正在看通不通', note: '' }
    if (channel.status === 'ok') return { ...same, state: 'ok', status: channel.status_zh, note: '' }
    if (channel.status === 'unconfigured') return { ...same, state: 'empty', status: '还没接', note: '' }
    return { ...same, state: 'error', status: '断了', note: channel.detail_zh }
  }
  const items = computed(() => {
    const listed = reads.list.data ?? []
    // 后台报了、哪个应用都没登记的，照样摆出来，免得断了没人看见。
    const strays = (hub.value?.connectors ?? []).filter(row => !listed.some(about => about.key === row.key)).map((row): Connector => (
      { key: row.key, name: row.label, badge: row.label.slice(0, 1), block: 'plugin', line: '', gain: row.label }))
    return [...listed, ...strays].map(live).filter(item => item.row || !item.about.only_when_present)
  })
  return {
    items,
    uses,
    admin: computed(() => Boolean(reads.keys.data.value)),
    loading: computed(() => reads.list.loading && !reads.list.data),
    // 后两份在后台读：流程卡要等它们回了（读不到也算回了）才说得准接没接、能不能填。
    settled: computed(() => [reads.channels, reads.keys].every(read => read.data.value || read.error.value)),
    status: reads.status,
    failed: computed(() => !!reads.list.error && !reads.list.data),
    refresh: () => Promise.all([reads.list.reload(), reads.status.refresh(), reads.channels.refresh(), reads.keys.refresh()]),
  }
}
export type Connectors = ReturnType<typeof useConnectors>

export const errorText = (error: unknown, fallback: string) => {
  const { response, message } = error as { response?: { data?: { detail?: string | { message?: string } } }; message?: string }
  const detail = response?.data?.detail
  return String((typeof detail === 'object' ? detail.message : detail) || message || fallback)
}
