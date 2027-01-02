import { defineAsyncComponent, onMounted, ref, type Component } from 'vue'
import { createRouter, createWebHistory, loadRouteLocation, type RouteRecordRaw } from 'vue-router'
import { rememberFailedPath, scheduleAutomaticReload } from '../loadRecovery'
import {
  canAccessPath,
  deskRole,
  ensureSession,
  hasPermission,
  isAuthenticated,
  isEntryOnlyAccount,
  requiredPermissionsForPath,
  roleLanding,
} from '../stores/auth'
import { desktopDeskRole } from '../components/settings/settingsSurface'
import { askMay } from '../erpnext/rights'
import { openSettings } from '../composables/settingsWindow'
import { deskSiteUrl } from '../erpnext/documents'
import { deskLoginReturn, deskReturnPath, safeLoginReturnPath } from '../loginRedirect'
import { getNativeBridge } from '../erpnext/session'
import AppErrorView from '../views/AppErrorView.vue'
import NotFoundView from '../views/NotFoundView.vue'
import { attentionWorkbenchTarget } from '../components/attention/attentionLinks'
import {
  canExposePathOnCurrentSurface,
  hasSelectedDesktopProductForSession,
  preferredProductLandingPath,
  selectControlRoomProduct,
  isBizHubDesktopShell,
} from '../productSurface'
import { deriveModuleNavGroups } from '../viewCatalogNavigation'
import { FACTORY_MENU, VIEW_CATALOG } from '@bizhub-desktop-profile/generated/viewCatalog'
import { DESKTOP_HOME_PATH, DESKTOP_LANDING_PATHS, desktopRoutes, resolveDesktopRoutes } from '@bizhub-desktop-profile/routes'

// 只选当前构建实际登记的业务页，不能把兜底 404 或只需登录的工具页当成获准模块。
function available(path: string) {
  const target = router.resolve(path)
  return target.matched.length > 0 && target.name !== 'not-found' && !target.matched.some(record => record.redirect)
    && canExposePathOnCurrentSurface(path) && canAccessPath(path)
}

// 手机壳最优先，其次是选过的大屏和角色首页；桌面壳和手选电脑版不跟随窄屏。
function prefersMobileProduct() {
  return !isBizHubDesktopShell() && !hasSelectedDesktopProductForSession() && window.innerWidth < 640
}

function productPreference() {
  // 只有录入权的员工：登录直接落到录入页；挂载了手机录入页的档案在手机上进手机录入页（方案 4.2；“今天”页要各模块读权限）。
  if (isAuthenticated() && isEntryOnlyAccount()) {
    return (getNativeBridge() || prefersMobileProduct() || !available('/entry')) && available('/mobile/entry')
      ? '/mobile/entry'
      : '/entry'
  }
  if (hasPermission('desk.open')) return '/settings'
  if (getNativeBridge()) return '/mobile'
  const preferred = preferredProductLandingPath()
  if (preferred && available(preferred)) return preferred
  const role = roleLanding()
  if (role && available(role.path)) return role.path
  return prefersMobileProduct() ? '/mobile' : null
}

function landingPath(preferred = productPreference()): string | null {
  if (!isAuthenticated()) return null
  if (preferred) return preferred === '/mobile' && !available(preferred) ? null : preferred
  const home = [DESKTOP_HOME_PATH, ...DESKTOP_LANDING_PATHS].find(available)
  if (home) return home
  const groups = deriveModuleNavGroups(FACTORY_MENU.rows, VIEW_CATALOG, {
    canAccessPath: path => requiredPermissionsForPath(path).length > 0 && canAccessPath(path),
    canExposePath: available,
  })
  return groups[0]?.items[0]?.to ?? null
}

// 手机上打开电脑版的地址，落到手机页对应的页签，并保留兼容查询参数。
function mobileProductTarget(path: string, query: Record<string, any> = {}) {
  if (path.startsWith('/mobile')) return { path, query }
  const keep = Object.fromEntries(Object.entries(query).filter(([k, v]) => k !== 'seg' && v != null && String(v).trim() !== ''))
  if (path.startsWith('/pages/')) return { path: '/mobile' + path, query: keep }
  if (path.startsWith('/processing')) return { path: '/mobile/production', query: { ...keep, seg: 'processing' } }
  if (path.startsWith('/growth')) return { path: '/mobile/production', query: keep }
  if (path.startsWith('/procurement')) return { path: '/mobile/business', query: { ...keep, seg: 'purchase' } }
  if (path.startsWith('/inventory')) return { path: '/mobile/business', query: { ...keep, seg: 'stock' } }
  if (path.startsWith('/sales')) return { path: '/mobile/business', query: keep }
  if (path.startsWith('/ops/master-data') || path.startsWith('/attention') || path.startsWith('/workbench')) return { path: '/mobile/todo', query: keep }
  if (path === '/messages' || path.startsWith('/messages/review') || path === '/legacy/messages') return { path: '/messages', query }
  return '/mobile'
}


function appRoutes(): RouteRecordRaw[] {
  return [
    {
      path: '/login',
      name: 'login',
      component: () => import('../views/LoginView.vue'),
      meta: { public: true },
    },
    {
      path: '/error',
      name: 'app-error',
      component: AppErrorView,
      meta: { public: true },
    },
    {
      path: '/settings',
      name: 'settings',
      component: () => import('../views/SettingsView.vue'),
    },
    {
      path: '/access-denied',
      name: 'access-denied',
      component: NotFoundView,
      props: to => ({ status: 403, landing: landingPath(), closed: to.query.closed === '1' }),
    },
    {
      path: '/',
      // 根地址先走登录入口核身份。守卫放行前不挂载登录页，也不预选业务页。
      redirect: '/login',
    },
    // 录单页上的“问某某”点开就到这里：落到本人平常的首页，再打开和那位助手的对话（App.vue 认 ?assistant=）。
    {
      path: '/ask',
      redirect: '/login',
    },
    {
      path: '/index.html',
      redirect: '/',
    },
    { path: '/pages/:slug', name: 'customer-page', component: () => import('../views/CustomerPageView.vue') },
    { path: '/mobile/pages/:slug', name: 'mobile-customer-page', props: { mobile: true }, component: () => import('../views/CustomerPageView.vue') },
    // 视图目录按完整地址校验，校验通过后再把页面装入同一个手机壳。
    {
      path: '/mobile',
      name: 'mobile-today',
      component: () => import('../views/mobile/MobileToday.vue'),
    },
    // 员工手动录入（事项 #220）：电脑录入工作台；每个档案都挂，靠录入权门控（开关关着谁都没有，见 stores/auth.ts）。
    {
      path: '/entry',
      name: 'entry-workbench',
      component: () => import('../views/EntryWorkbenchView.vue'),
      meta: { scrollMode: 'contained' },
    },
    {
      path: '/mobile/todo',
      name: 'mobile-todo',
      component: () => import('../views/mobile/MobileTodo.vue'),
    },
    {
      path: '/mobile/ask',
      name: 'mobile-ask',
      component: () => import('../views/mobile/MobileAsk.vue'),
    },
    {
      path: '/mobile/production',
      name: 'mobile-production',
      component: () => import('../views/mobile/MobileProduction.vue'),
    },
    {
      path: '/mobile/business',
      name: 'mobile-business',
      component: () => import('../views/mobile/MobileBusiness.vue'),
    },
    // 原来手机单有一页智能助手，现在电脑、手机同一页。
    {
      path: '/mobile/agents',
      redirect: to => ({ path: '/customize/assistants', query: to.query }),
    },
    {
      path: '/mobile/review',
      redirect: { path: '/mobile/todo', query: { seg: 'duty' } },
    },
    {
      path: '/mobile/operations',
      redirect: '/mobile',
    },
    {
      path: '/mobile/alerts',
      redirect: '/mobile',
    },
    {
      path: '/sales/customer',
      name: 'sales-customer',
      component: () => import('../views/SalesCustomerView.vue'),
    },
    {
      path: '/sales',
      alias: '/legacy/sales',
      name: 'sales',
      component: () => import('../views/SalesView.vue'),
      meta: { scrollMode: 'contained' },
    },
    {
      path: '/sales/plans',
      alias: '/legacy/sales/plans',
      name: 'sales-plan-orders',
      component: () => import('../views/SalesPlanOrdersView.vue'),
      meta: { scrollMode: 'contained' },
    },
    {
      path: '/sales/customers',
      alias: '/legacy/sales/customers',
      name: 'sales-customers',
      component: () => import('../views/SalesCustomersView.vue'),
    },
    {
      path: '/sales/anomalies',
      alias: '/legacy/sales/anomalies',
      name: 'sales-anomalies',
      component: () => import('../views/SalesAnomalyDetailView.vue'),
    },
    {
      path: '/procurement',
      name: 'procurement',
      component: () => import('../views/ProcurementView.vue'),
      beforeEnter: (to) => to.query.section === 'anomalies'
        ? { path: '/procurement/anomalies', query: { ...to.query, section: undefined } }
        : true,
    },
    {
      path: '/procurement/history',
      redirect: (to) => ({ path: '/procurement', query: to.query, hash: to.hash }),
    },
    {
      path: '/procurement/invoices',
      name: 'procurement-invoices',
      component: () => import('../views/ProcurementView.vue'),
      props: { invoices: true },
    },
    {
      path: '/sales/invoices',
      name: 'sales-invoices',
      component: () => import('../views/SalesGenericInvoiceView.vue'),
      meta: { scrollMode: 'contained' },
    },
    {
      path: '/sales/history',
      alias: '/legacy/sales/history',
      name: 'sales-history',
      redirect: (to) => ({ path: '/sales', query: { ...to.query } }),
    },
    {
      path: '/procurement/anomalies',
      name: 'procurement-anomalies',
      component: () => import('../views/ProcurementAnomalyDetailView.vue'),
    },
    // 通用库存（视图目录 inventory.stock）：没有企业库存页的站，库存首页看原生结存和流水。
    {
      path: '/inventory/balance',
      name: 'inventory-balance',
      component: () => import('../views/InventoryNativeStockView.vue'),
    },
    {
      path: '/inventory/stocktake',
      name: 'inventory-stocktake',
      component: () => import('../views/InventoryStocktakeDemoView.vue'),
    },
    {
      path: '/inventory/anomalies',
      alias: '/legacy/inventory/anomalies',
      name: 'inventory-anomalies',
      component: () => import('../views/InventoryAnomalyDetailView.vue'),
    },
    {
      path: '/inventory/misc',
      alias: '/legacy/inventory/misc',
      name: 'inventory-misc',
      component: () => import('../views/InventoryMiscView.vue'),
    },
    {
      path: '/messages',
      name: 'ai-patrol',
      component: () => import('../views/CompanyOperationsView.vue'),
      meta: { scrollMode: 'contained' },
      beforeEnter: (to) => attentionWorkbenchTarget(to.query) || true,
    },
    // 公司动态的“异常与关注”：异常和关注工作台，不预先筛模块（看全部）。
    {
      path: '/messages/attention',
      name: 'attention-workbench',
      component: () => import('../views/AttentionWorkbenchView.vue'),
    },
    {
      path: '/messages/review',
      alias: '/legacy/messages',
      name: 'messages-review',
      redirect: to => ({ path: '/messages/inbox', query: to.query }),
    },
    {
      path: '/messages/inbox',
      name: 'messages-inbox',
      component: () => import('../views/MessagesView.vue'),
      meta: { scrollMode: 'contained' },
    },
    {
      path: '/attendance',
      alias: '/legacy/attendance',
      name: 'attendance',
      component: () => import('../views/AttendanceView.vue'),
    },
    // W54 考勤记录并进考勤页（每天明细在每个人的详情里）；旧地址带着日期等参数转过去。
    {
      path: '/attendance/records',
      alias: '/legacy/attendance/records',
      name: 'attendance-records',
      redirect: (to) => ({ path: '/attendance', query: { ...to.query } }),
    },
    {
      path: '/office',
      alias: '/legacy/office',
      name: 'office',
      component: () => import('../views/OfficeDailyReportsView.vue'),
    },
    // 12-06 运行预警并进智能助手：运行状态转到设备间，微信推送转到总监室，带着 sel / type / history 等参数。
    {
      path: '/supervisor',
      alias: '/legacy/supervisor',
      name: 'supervisor',
      redirect: (to) => ({ path: '/customize/assistants', query: { ...to.query, agent: to.query.history ? undefined : 'models' } }),
    },
    {
      path: '/supervisor/wechat',
      name: 'supervisor-wechat',
      redirect: (to) => ({ path: '/customize/assistants', query: { ...to.query, agent: 'director' } }),
    },
    // “定制”（所有者 12-24）：助手、规则、连接器、插件四个页签共用一个外壳（withCustomizeFrame）。
    // 落到本人能开的第一个页签；原来的 /agents、/rules 带着参数跳过来。
    {
      path: '/customize',
      name: 'customize',
      redirect: (to) => ({ path: ['assistants', 'rules', 'connectors', 'plugins'].map(tab => `/customize/${tab}`).find(canAccessPath)
        || '/customize/assistants', query: to.query }),
    },
    // 助手：在岗助手（办公楼，含原运行预警）、主备模型、模型渠道与每日用量。
    {
      path: '/customize/assistants',
      name: 'agent-team',
      component: () => import('../views/AgentTeamView.vue'),
    },
    {
      path: '/customize/connectors',
      name: 'customize-connectors',
      component: () => import('../views/CustomizeConnectorsView.vue'),
    },
    {
      path: '/customize/plugins',
      name: 'customize-plugins',
      component: () => import('../views/CustomizePluginsView.vue'),
    },
    // 官方改动记录谁读得到由账本判；能把自己的 AI 接进来的只有管理员。进不了的回“定制”。
    {
      path: '/customize/changes',
      name: 'customize-changes',
      component: () => import('../views/CustomizeChangesView.vue'),
      beforeEnter: async () => await askMay('Version', 'read') || '/customize',
    },
    {
      path: '/customize/own-ai',
      name: 'customize-own-ai',
      component: () => import('../views/CustomizeOwnAiView.vue'),
      beforeEnter: () => deskRole.value === 'System Manager' || '/customize',
    },
    {
      path: '/agents',
      name: 'agent-team-legacy',
      redirect: (to) => ({ path: '/customize/assistants', query: to.query }),
    },
    // W54 起外部同步并进运行状态，12-06 起在智能助手的设备间；旧地址（含 legacy 别名）带参数路由转址。
    {
      path: '/ops/external-sync',
      alias: '/legacy/ops/external-sync',
      name: 'ops-external-sync',
      redirect: to => ({ path: '/customize/assistants', query: { ...to.query, agent: 'models' } }),
    },
    {
      path: '/ops/electricity',
      alias: '/legacy/ops/electricity',
      name: 'ops-electricity',
      component: () => import('../views/OpsElectricityView.vue'),
    },
    {
      path: '/ops/master-data',
      redirect: { path: '/messages/review', query: { status: 'pending' } },
    },
    {
      path: '/legacy',
      redirect: DESKTOP_HOME_PATH,
    },
    {
      path: '/procurement/supplier',
      name: 'procurement-supplier',
      component: () => import('../views/SupplierHomeView.vue'),
    },
    {
      path: '/inventory/crystal/:crystal',
      name: 'crystal-profile',
      component: () => import('../views/CrystalProfileView.vue'),
    },
    {
      path: '/logistics',
      alias: '/legacy/logistics',
      name: 'logistics',
      component: () => import('../views/LogisticsView.vue'),
    },
    {
      path: '/logistics/anomalies',
      alias: '/legacy/logistics/anomalies',
      name: 'logistics-anomalies',
      component: () => import('../views/LogisticsAnomaliesView.vue'),
    },
    // 规则（所有者 12-06）：全站一个规则页；各模块原来的“规则”地址（如 /sales/rules）带着模块跳过来。
    {
      path: '/customize/rules',
      name: 'module-rules',
      component: () => import('../views/CustomizeRulesView.vue'),
    },
    {
      path: '/rules',
      name: 'module-rules-root',
      redirect: (to) => ({ path: '/customize/rules', query: to.query }),
    },
    {
      path: '/:module/rules',
      name: 'module-rules-legacy',
      redirect: (to) => ({ name: 'module-rules', query: { ...to.query, module: String(to.params.module) } }),
    },
    // 企业定制层自己的页面（经 @bizhub-desktop-profile 出口交来；通用页面写在本文件）。
    ...desktopRoutes(),
    {
      path: '/:pathMatch(.*)*',
      name: 'not-found',
      component: NotFoundView,
      props: to => ({ status: 404, landing: landingPath(),
        desk: desktopDeskRole() && deskReturnPath('/desk' + to.path) ? deskSiteUrl('/desk' + to.path) : '' }),
    },
  ]
}

function withMobileFrame(routes: RouteRecordRaw[]): RouteRecordRaw[] {
  const mobile = (route: RouteRecordRaw) => String(route.name || '').startsWith('mobile-')
  const children = routes.filter(mobile).map(route => ({ ...route, path: route.path.slice('/mobile/'.length) }))
  return [
    ...routes.filter(route => !mobile(route)),
    { path: '/mobile', component: () => import('../components/mobile/MobileFrame.vue'), children },
  ]
}

// 视图目录按完整地址校验，校验通过后再把四个页签装进“定制”的外壳。
function withCustomizeFrame(routes: RouteRecordRaw[]): RouteRecordRaw[] {
  const inside = (route: RouteRecordRaw) => route.path.startsWith('/customize/')
  return [
    ...routes.filter(route => !inside(route)),
    { path: '/customize', component: () => import('../components/customize/CustomizeFrame.vue'),
      children: routes.filter(inside).map(route => ({ ...route, path: route.path.slice('/customize/'.length) })) },
  ]
}

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  scrollBehavior: () => ({ top: 0 }),
  routes: withCustomizeFrame(withMobileFrame(resolveDesktopRoutes(appRoutes()))),
})

// 正要去的那一页：点下就记上，页面代码还在下载时菜单和页签先亮过去，不让人以为没点着。
export const headingTo = ref('')

// 菜单上各页的代码趁空一页一页先取好，头一次点开不用再等下载；鼠标移上去、手指按下的那页马上取。
// 没取到不报错，真点进去时照常再取。
const preloaded = new Set<string>()
let preloading = Promise.resolve()
function loadPage(path: string) {
  return loadRouteLocation(router.resolve(path)).then(() => undefined, () => { preloaded.delete(path) })
}
export function preloadPage(path: string) {
  preloaded.add(path)
  void loadPage(path)
}
const savesData = () => (navigator as Navigator & { connection?: { saveData?: boolean } }).connection?.saveData
function idleLoad(load: () => Promise<unknown>) {
  preloading = preloading
    .then(() => new Promise<void>(resolve => { (window.requestIdleCallback ?? window.setTimeout)(() => resolve()) }))
    .then(load).then(() => undefined, () => undefined)
}

// 只运行模块加载器，不挂载组件，不触发页面取数。
export function lazyPanel<T extends Component>(load: () => Promise<{ default: T }>) {
  onMounted(() => { if (isAuthenticated() && !savesData()) idleLoad(load) })
  return defineAsyncComponent(load)
}

export function preloadPages(paths: string[]) {
  if (savesData()) return
  // 菜单有时只给父地址（例如定制），把同组能看的页签一并排进空闲时间。
  const queue = new Set(paths)
  for (const path of queue) {
    if (preloaded.has(path)) continue
    for (const parent of router.resolve(path).matched) for (const child of parent.children) {
      if (!child.redirect && !child.path.includes(':')) queue.add(child.path ? `${parent.path}/${child.path}` : parent.path)
    }
    if (!available(path)) continue
    preloaded.add(path)
    idleLoad(() => loadPage(path))
  }
}

router.afterEach((to, _from, failure) => {
  headingTo.value = ''
  if (!failure && isAuthenticated() && to.matched.length > 1) preloadPages([to.matched[0]!.path])
})
router.onError((error, to) => {
  headingTo.value = ''
  console.error('Router navigation failed', error)
  if (to.name === 'app-error') return
  if (scheduleAutomaticReload(error)) return
  const reference = `route-${Date.now().toString(36)}`
  window.sessionStorage.setItem('bizhub.frontend.last-error-ref', reference)
  rememberFailedPath()
  void router.replace({ name: 'app-error', query: { ref: reference } }).catch((navigationError) => {
    console.error('Failed to open route error page', navigationError)
  })
})

router.beforeEach(async (to, from) => {
  headingTo.value = to.path
  if (to.name === 'dashboard-marvis' && window.innerWidth > 900 && !isBizHubDesktopShell() && !getNativeBridge()
    && (navigator.maxTouchPoints > 0 || window.matchMedia('(pointer: coarse)').matches)) {
    selectControlRoomProduct()
  } else if (to.path === '/mobile' || to.path.startsWith('/mobile/')) {
    selectControlRoomProduct(false)
  }
  if (to.name === 'app-error') return true
  const home = to.name === 'login' && to.redirectedFrom && ['/', '/index.html', '/ask'].includes(to.redirectedFrom.path)
    ? to.redirectedFrom : null
  const status = await ensureSession()
  if (status === 'site_staged') {
    if (router.hasRoute('opening')) {
      return to.name === 'opening' && !Object.keys(to.query).length ? true : { path: '/opening', replace: true }
    }
    return to.name === 'access-denied' && !Object.keys(to.query).length ? true : { name: 'access-denied', replace: true }
  }
  if (status !== 'ok') {
    if (to.meta.public && (!home || status === 'unauthorized')) return true
    if (status === 'forbidden') return to.name === 'access-denied' || { name: 'access-denied' }
    if (status === 'transient_error') return { name: 'app-error', query: { retry: home?.fullPath || to.fullPath }, replace: true }
    return { path: '/login', query: { returnTo: to.fullPath } }
  }
  if (to.name === 'access-denied') return true
  // 已登录时扫别人出的登录码：留在确认页，不吞码。
  if (to.name === 'login' && typeof to.query.device_key === 'string' && to.query.device_key) return true
  const preferred = productPreference()
  const desk = to.name === 'login' && deskLoginReturn(to.hash)
  if (desk) {
    window.location.replace(desk)
    return false
  }
  // 地址写错就停在“页面不存在”上说清楚，由人自己点回首页，不悄悄换成别的页。
  if (to.name === 'not-found') return true
  if (home) return { path: landingPath(preferred) || '/access-denied', query: to.query, hash: to.hash }
  if (to.name === 'login') {
    // 换了账号登录，上一个人停的那页这个账号开不了，或那页已经没了：回自己的首页。
    const back = safeLoginReturnPath(to.query.returnTo)
    return back && router.resolve(back).name !== 'not-found' && canAccessPath(router.resolve(back).path) ? back : landingPath(preferred) || true
  }
  if (to.name === 'settings') {
    // 连接器搬到“定制”了；在别的页里点设置只开小窗口、不离开那一页，直接打开地址才是整页。
    if (to.query.tab === 'connectors' && canAccessPath('/customize/connectors')) return '/customize/connectors'
    if (from.matched.length && from.name !== 'settings' && !from.meta.public && canAccessPath('/settings')) {
      openSettings(String(to.query.tab || 'account'))
      return false
    }
  }
  if (!canExposePathOnCurrentSurface(to.path)) return { name: 'access-denied', query: { closed: '1' } }
  // “定制”四个页签手机上也能直接看，旧的智能助手地址也就照常跳过去。
  if (preferred === '/mobile' && !to.path.startsWith('/mobile') && !to.path.startsWith('/customize/') && to.name !== 'settings' && to.name !== 'dashboard-marvis' && to.name !== 'ai-patrol' && to.name !== 'messages-inbox') {
    return mobileProductTarget(to.path, to.query)
  }
  return canAccessPath(to.path) || { name: 'access-denied' }
})

export default router
