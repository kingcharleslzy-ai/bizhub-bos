// 老板另加的助手（账本的官方助手单）。能找哪几位由账本照单子上勾的岗位判，“定制 → 助手”、电脑边栏、手机“问”页共用这一份名单。
import { effectScope, ref } from 'vue'
import { useCall } from 'frappe-ui'
import { erpnextBoot } from '@/erpnext/session'
import { isOnlineTrial } from '@/productSurface'
import { openPath } from '@/stores/auth'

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

let owner = ''
export async function loadAssistants() {
  const user = erpnextBoot.value?.user || ''
  if (user !== owner) {
    owner = user
    assistants.value = []
    assistantsReady.value = false
  }
  if (user && !isOnlineTrial()) {
    const rows = await read.reload().catch(() => null)
    if (owner !== user) return
    assistantsReady.value = Array.isArray(rows) && !read.error
    if (assistantsReady.value) assistants.value = rows as Assistant[]
  }
  // 手机“问”页本来只给能问总管的人；有助手能找的员工也进得来。
  openPath('/mobile/ask', assistants.value.some(row => row.enabled))
}
