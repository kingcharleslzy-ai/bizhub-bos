// 左边菜单：只有账本官方那一张菜单单（出厂的随应用装，全公司和每个人改过的各存一层），这里读本人最终该看到的。
// 没读到（刚打开、断网、在线试用）就按随程序带的出厂那份摆，不会空着。
import { computed, effectScope, shallowRef, watch, type EffectScope } from 'vue'
import { useCall } from 'frappe-ui'
import { FACTORY_MENU } from '@bizhub-desktop-profile/generated/viewCatalog'
import { activeReadbacks } from '../directorSession'
import { erpnextBoot } from '../erpnext/session'
import { MENU_LAYER_METHOD, type MenuLayer } from '../erpnext/write/official'
import { isOnlineTrial } from '../productSurface'

const readMenu = () => useCall<MenuLayer, { layer: string; sidebar: string }>({
  url: `/api/v2/method/${MENU_LAYER_METHOD}`,
  params: { layer: 'user', sidebar: FACTORY_MENU.name },
  cacheKey: ['left-menu', FACTORY_MENU.name],
})
const reading = shallowRef<ReturnType<typeof readMenu> | null>(null)
let scope: EffectScope | undefined
let readAt = 0

// 每个登录的人各读各的：换了人就整个重来，不拿上一个人的菜单顶着。
watch(() => erpnextBoot.value?.user, (user) => {
  scope?.stop()
  scope = effectScope(true)
  readAt = Date.now()
  reading.value = user && !isOnlineTrial() ? scope.run(readMenu)! : null
}, { immediate: true })

export async function reloadMenu() {
  readAt = Date.now()
  await reading.value?.reload()
}
// 总管出的卡确认或撤回以后跟着重读；别人给全公司调过的，回到这个窗口时更新（一分钟内不重复读）。
activeReadbacks.add(reloadMenu)
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && Date.now() - readAt > 60_000) void reloadMenu()
})

export const menuRows = computed(() => reading.value?.data?.items ?? FACTORY_MENU.rows)
/** 本人另外调过自己的菜单没有：调过的那几项以自己的为准。 */
export const ownMenuAdjusted = computed(() => {
  const own = reading.value?.data
  const look = (rows: MenuLayer['items']) => JSON.stringify(rows.map((row) => [row.key, row.hidden || 0]))
  return Boolean(own && look(own.items) !== look(own.below))
})
