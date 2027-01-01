// frappe-ui 1.2.0 的 useDoc 无条件写本机，useList/useCall 有键就写；三者共用这一实例，
// 公开入口没有存储配置。只在这里限定它能存的范围，不替换官方取数、序列化和单据更新次序。
import { IDBStore, idbStore } from '@frappe-idb'
export * from 'frappe-ui'
import { docStore } from '@frappe-doc'
import { computed, effectScope, onScopeDispose, reactive, ref, toRefs, watch, watchEffect } from 'vue'
import { useCall as callRead, useList as listRead } from 'frappe-ui'
import { readNotices } from '@bizhub-shared/composables/useReadResource'
import { canExposePathOnCurrentSurface } from './productSurface'
import type { Router } from 'vue-router'
import { noReadPermission, sharedReadCache, type StoredRead } from '@bizhub-shared/readResourceCache'
import { authScopeKey, handleDenied } from './api'
import { isPhoneSettingsSurface } from './components/settings/settingsSurface'
import { erpnextBoot } from './erpnext/session'
import { canAccessPath, hasPermission, isAuthenticated, deskRole } from './stores/auth'

const WEEK = 7 * 86400_000
const disk = new IDBStore()
const ignore = () => null
const remove = (key: string) => disk.delete(key).catch(ignore)
const official = /^(?:ns:[^:]+:)?(?:doc:v\d+:|\["use(?:List|Call):v\d+",)/

// 仅接受调用处明确标出的键；其余键（包括工资、毛利）只留在内存。
function mayKeep(key: string) {
  return key.startsWith('["本机",')
}

let scope = ''
export const generation = ref(0)
const latest = new Map<string, symbol>()

export const desktopRead = (...parts: string[]) => ({ cacheKey: ['本机', ...parts] })
export const sessionRead = (...parts: string[]) => ({ cacheKey: parts })

// 官方读数只管当前请求。完成后的同一份结果进共用内存，只有标明「本机」才同时落盘。
export const useCall: typeof callRead = options => retain(callRead({ ...options, cacheKey: undefined }), options.cacheKey, 'call')
export const useList: typeof listRead = options => retain(listRead({ ...options, cacheKey: undefined }), options.cacheKey, 'list')

export function retain<T extends { url?: string; params?: unknown; data: unknown; error: unknown; loading: boolean; isFinished?: boolean; hasNextPage?: boolean; reload: () => unknown; abort?: () => void }>(
  read: T, key: unknown, kind = 'display',
): T {
  if (!key) return read
  const started = generation.value
  const parts = Array.isArray(key) ? key : [key]
  const name = computed(() => JSON.stringify([...parts, kind, read.url?.replace(/([?&])start=\d+/, '$1start='), read.params]))
  const row = computed(() => sharedReadCache.peek(name.value))
  const saved = computed(() => row.value?.value as { data?: unknown; more?: boolean } | undefined)
  const id = Symbol()
  const pending = () => read.loading || read.isFinished === false
  // 以发包顺序为准。预读、同页两处读取和离页后重开都不能让早发晚到的回复盖掉新值。
  watch(name, (value, _, cleanup) => {
    if (mayKeep(value)) void sharedReadCache.restore(value)
    cleanup(() => { if (latest.get(value) === id) latest.delete(value) })
  }, { immediate: true, flush: 'sync' })
  watch([() => read.loading, name], ([loading]) => {
    if (loading && started === generation.value) latest.set(name.value, id)
  }, { immediate: true, flush: 'sync' })
  watch(() => [read.loading, read.isFinished, read.data, read.error], () => {
    if (!scope || started !== generation.value || latest.get(name.value) !== id || pending()) return
    if (noReadPermission(read.error)) sharedReadCache.remember(name.value, null)
    else if (!read.error && read.data != null && !(read.hasNextPage && saved.value?.more === false))
      sharedReadCache.remember(name.value, { data: read.data, more: read.hasNextPage })
  })
  watchEffect(() => {
    if (started === generation.value && row.value && saved.value?.data != null && (read.error || read.loading) && !noReadPermission(read.error)) {
      readNotices.set(id, { at: row.value.fetchedAt, failed: !!read.error, retry: read.reload })
    } else readNotices.delete(id)
  })
  onScopeDispose(() => {
    read.abort?.()
    readNotices.delete(id)
  })
  const restoring = () => read.error || pending()
  return reactive({ ...toRefs(read),
    data: computed(() => noReadPermission(read.error) || started !== generation.value ? null : restoring() ? saved.value?.data ?? null : read.data),
    hasNextPage: computed(() => restoring() ? saved.value?.more ?? read.hasNextPage : read.hasNextPage),
  }) as unknown as T
}

// 登录后先备常用的两张表和规矩。只读登记来源，不排算，也不为已经打开的页面重取。
async function warmHome(router: Router, prefix: string) {
  const { hasViewSource, viewSourceCall } = await import('./erpnext/documents')
  const current = () => scope === prefix && isAuthenticated() && !document.hidden
  const path = () => router.currentRoute.value.path
  const allowed = (to: string) => current() && path() !== to && canAccessPath(to) && canExposePathOnCurrentSurface(to)
  if (!current() || path().startsWith('/dashboard')
    || (navigator as Navigator & { connection?: { saveData?: boolean } }).connection?.saveData) return
  if (allowed('/customize/rules')) {
    const { warmRuleMap } = await import('./components/rule-map/useRuleMap')
    if (allowed('/customize/rules')) await warmRuleMap().catch(ignore)
  }
  const company = erpnextBoot.value?.default_company || ''
  async function report(view: string, source: string, ...key: string[]) {
    if (!hasViewSource(view, source)) return
    const { report, filters } = viewSourceCall(view, source)
    const task = effectScope()
    try {
      const transform = view === 'logistics.overview' ? (await import('./erpnext/logistics')).shipmentRows : undefined
      if (!current()) return
      const read = task.run(() => useCall({
        url: '/api/v2/method/frappe.desk.query_report.run', method: 'GET', immediate: false, transform,
        params: { report_name: report, filters: JSON.stringify({ company, ...filters }) }, ...desktopRead(...key),
      }))
      await read?.reload()
    } finally { task.stop() }
  }
  const mobile = path().startsWith('/mobile')
  if (path() !== '/mobile' && allowed(mobile ? '/mobile/production' : '/growth') && hasPermission('growth.read')) {
    await report('growth.overview', 'board', 'desktop-growth-board', company).catch(ignore)
  }
  if (!mobile && allowed('/logistics')) {
    await report('logistics.overview', 'shipments', 'desktop-shipment-rows')
  }
}

export function setupReadStorage(router: Router) {
  const trial = import.meta.env.BASE_URL !== '/app/'
  // 旧库按裸键写过完整后台响应，不沿用里面的任何值。
  if (!trial) try { indexedDB.deleteDatabase('bizhub-read-cache') } catch { /* 浏览器禁用本机存储 */ }
  const enabled = () => scope && !trial && !navigator.maxTouchPoints
    && !isPhoneSettingsSurface() && !router.currentRoute.value.path.startsWith('/mobile')
  const get = async (key: string) => {
    if (!enabled() || !mayKeep(key)) return null
    const prefix = scope
    const row = await disk.get(prefix + key).catch(ignore) as StoredRead | null
    return enabled() && scope === prefix && row && row.fetchedAt >= Date.now() - WEEK ? row : null
  }
  const put = (row: StoredRead) => enabled() && mayKeep(row.key)
    ? disk.set(scope + row.key, row).catch(ignore) : Promise.resolve(null)
  async function prune(prefix: string) {
    if (trial) return
    const keys = await disk.keys().catch(() => [])
    const drops: string[] = []
    if (prefix && prefix !== scope) return
    const kept: [string, number][] = []
    for (const key of keys) {
      if (typeof key !== 'string') continue
      if (official.test(key) || (key.startsWith('bizhub:') && (!prefix || !key.startsWith(prefix)))) drops.push(key)
      else if (prefix && key.startsWith(prefix)) {
        const row = await disk.get(key).catch(ignore) as StoredRead | null
        if (scope !== prefix) return
        if (row && mayKeep(row.key) && row.fetchedAt >= Date.now() - WEEK) kept.push([key, row.fetchedAt])
        else drops.push(key)
      }
    }
    for (const [key] of kept.sort((a, b) => b[1] - a[1]).slice(300)) drops.push(key)
    await Promise.all(drops.map(remove))
  }

  // 官方单据和列表的原始响应不另存一份。写盘和读盘都走上面同一个白名单。
  idbStore.get = idbStore.set = idbStore.setMany = idbStore.delete = async () => null
  idbStore.keys = async () => []
  function clearDocs() {
    const mounted = [...docStore.docs.values()]
    const clearing = docStore.clearAll()
    for (const doc of mounted) doc.value = null
    return clearing
  }
  sharedReadCache.useStore({
    get, put, delete: key => remove(scope + key),
    async clear() {
      scope = ''
      generation.value++
      latest.clear()
      await Promise.all([prune(''), clearDocs()])
    },
  })
  // frappe-ui 的直读走浏览器 fetch，不经过后台请求拦截器；只接同站账本响应。
  const request = window.fetch.bind(window)
  window.fetch = async (input, init) => {
    const started = generation.value
    const response = await request(input, init)
    if (started !== generation.value || response.status === 401 || response.status === 403) {
      const url = new URL(input instanceof Request ? input.url : input, location.href)
      if (url.origin !== location.origin || !/^\/api\/(v2|method|resource)\//.test(url.pathname)
        || /\/(login|logout|bizhub_erp\.api\.(desktop_boot|device_login))$/.test(url.pathname)) return response
      if (started === generation.value && response.status === 403) {
        await clearDocs()
        // HTTP/2 没有 statusText，非 JSON 的拒绝也必须让官方读取认出无权。
        return new Response(response.body, { status: 403, statusText: 'Forbidden', headers: response.headers })
      }
      if (started === generation.value) await handleDenied(response.status)
      else if ((init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase() === 'GET') {
        throw new DOMException('登录范围已变化', 'AbortError')
      }
    }
    return response
  }
  router.beforeResolve(async to => { if (to.name === 'login') await sharedReadCache.purge() })
  router.afterEach((to, _from, failure) => {
    if (!failure && to.path !== _from.path) readNotices.clear()
    if (failure || to.name === 'login' || scope || !isAuthenticated() || !erpnextBoot.value?.user) return
    const { user, default_company } = erpnextBoot.value
    scope = 'bizhub:' + JSON.stringify([import.meta.url, user, default_company, deskRole.value, authScopeKey()]) + '|'
    void prune(enabled() ? scope : '')
    const prefix = scope
    if (!trial) (window.requestIdleCallback ?? window.setTimeout)(() => void warmHome(router, prefix).catch(ignore))
  })
}
