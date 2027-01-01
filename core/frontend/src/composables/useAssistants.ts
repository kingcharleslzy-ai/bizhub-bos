// 老板另加的助手（账本的官方助手单）。能找哪几位由账本照单子上勾的岗位判，“定制 → 助手”、电脑边栏、手机“问”页共用这一份名单。
import { effectScope, ref, watch } from 'vue'
import { useCall } from 'frappe-ui'
import { erpnextBoot } from '@/erpnext/session'
import { canAccessPath, isAuthenticated, openPath } from '@/stores/auth'
import { sharedReadCache } from '@bizhub-shared/readResourceCache'
import { agentTeamRead, getAgentChannels, type AgentTeamOverview } from '@/api'
import { isPhoneSettingsSurface } from '@/components/settings/settingsSurface'
import { canExposePathOnCurrentSurface, isOnlineTrial } from '@/productSurface'
import router from '@/router'

export interface Assistant {
  name: string; enabled: boolean; instructions: string; model: string; tools: string[]; can_change: boolean
  roles: string[]; creation: string; modified: string
}

const read = effectScope(true).run(() => useCall<Assistant[]>({
  url: '/api/v2/method/bizhub_erp.assistants.mine', method: 'GET', immediate: false,
}))!
export const assistants = ref<Assistant[]>([])
/** 账本认得助手单才让加：账本还没升到带助手的版本、没连上，都不给入口。 */
export const assistantsReady = ref(false)

// 规则页面取名时也读这份名单，不提前读个人档案。
function warmAssistants() {
  const path = router.currentRoute.value.path
  const to = '/customize/assistants'
  if (!owner || !isAuthenticated() || document.hidden || isOnlineTrial() || navigator.maxTouchPoints
    || isPhoneSettingsSurface() || path.startsWith('/mobile') || path.startsWith('/dashboard') || path === '/login'
    || !canExposePathOnCurrentSurface(to) || !canAccessPath(to)
    || (navigator as Navigator & { connection?: { saveData?: boolean } }).connection?.saveData) return
  void sharedReadCache.read(agentTeamRead.key, agentTeamRead.fetcher).catch(() => {})
}

// 只有打开助手页且名单缺通道结果才核对。设备间的同一请求不阻塞名单。
watch(() => router.currentRoute.value.path === '/customize/assistants' && sharedReadCache.peek(agentTeamRead.key)?.value, async value => {
  const team = value as AgentTeamOverview | undefined
  const entry = sharedReadCache.peek(agentTeamRead.key)
  if (!team || team.channels.checked_at || !entry || entry.stale) return
  // 只补读一次。通道和名单可能落在不同进程，第二份名单仍没有核对时间时不能循环再探。
  await sharedReadCache.read('agent-channels', async () => {
    const channels = await getAgentChannels()
    if (entry !== sharedReadCache.peek(agentTeamRead.key) || entry.stale || router.currentRoute.value.path !== '/customize/assistants'
      || (entry.value as AgentTeamOverview)?.channels.checked_at) return channels
    const fresh = await sharedReadCache.read(agentTeamRead.key, agentTeamRead.fetcher, { ttlMs: 0 })
    if (!channels.checked_at || !fresh.channels.checked_at) throw new Error('通道没读到')
    return channels
  }, { ttlMs: 0 }).catch(() => {})
})

let owner = ''
export async function loadAssistants() {
  const user = erpnextBoot.value?.user || ''
  if (user !== owner) {
    owner = user
    if (user) void router.isReady().then(() => (window.requestIdleCallback ?? window.setTimeout)(warmAssistants))
    assistants.value = []
    assistantsReady.value = false
  }
  if (user) {
    const rows = await read.reload().catch(() => null)
    if (owner !== user) return
    assistantsReady.value = Array.isArray(rows) && !read.error
    if (assistantsReady.value) assistants.value = rows as Assistant[]
  }
  // 手机“问”页本来只给能问总管的人；有助手能找的员工也进得来。
  openPath('/mobile/ask', assistants.value.some(row => row.enabled))
}
