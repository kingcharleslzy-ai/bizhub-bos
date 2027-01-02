// 页面读取资源的通用组合式：同一 key 的页面共用一份数据（readResourceCache.ts）。
// 后台原始响应和多步合读。key 包含资源和查询参数，登录范围在读存入口统一处理；返回 null（或 enabled=false）时不读取、不显示数据。
// 有缓存同步显示、标旧后台换新不清屏、失败保旧值、换 key 不串数据。
import { computed, onScopeDispose, shallowReactive, toValue, watch, watchEffect, type MaybeRefOrGetter } from 'vue'
import { noReadPermission, sharedReadCache, type ReadOptions, type ReadResourceCache } from '../readResourceCache'
import { reportReadFailure } from '../readFailures'

// 读失败给人看的一句话：服务器说的中文原话优先；英文报错和带接口地址的不给人看，按情形说成中文。
export function readErrorText(err: any, fallback = '读取失败') {
  const said = [err?.response?.data?.detail, err?.message].find((text) =>
    typeof text === 'string' && /[\u3400-\u9fff]/.test(text) && !/\/api\/|https?:/.test(text))
  if (said) return said
  const status = Number(err?.response?.status || 0)
  if (status === 401) return '登录过期了，请重新登录。'
  if (status === 403) return '这个账号没有权限看这一页的数。'
  if (status) return `服务器没有答上来（${status}）。`
  if (err?.code === 'ECONNABORTED' || /timeout/i.test(String(err?.message || ''))) return '等太久没有回应。'
  if (/network|fetch/i.test(String(err?.message || ''))) return '连不上服务器，请看看网络。'
  return fallback
}

// 同一页面多个读数共用一个提示，失败优先于刷新。
export const readNotices = shallowReactive(new Map<symbol, { at: number; failed: boolean; retry: () => void }>())

export const readNotice = computed(() => [...readNotices.values()].sort((a, b) => Number(b.failed) - Number(a.failed) || a.at - b.at)[0])
export function retryFailedReads() {
  for (const item of [...readNotices.values()]) if (item.failed) item.retry()
}

export function useReadResource<T>(options: {
  key: MaybeRefOrGetter<string | null | undefined>
  fetcher: () => Promise<T>
  enabled?: MaybeRefOrGetter<boolean>
  cache?: ReadResourceCache
  // 默认 30 秒内复用，需每次核对的填 0。
  readOptions?: Omit<ReadOptions, 'force'>
  // 只是页面边角的后台读取（没读到也不影响页面主要的数）：失败不盖住整页，自己提示。默认 false。
  background?: boolean
}) {
  const cache = options.cache ?? sharedReadCache
  const key = computed(() => options.enabled === undefined || toValue(options.enabled) ? toValue(options.key) : null)
  const row = computed(() => key.value ? cache.peek(key.value) : undefined)
  const data = computed(() => row.value?.value as T | undefined)
  // 登录范围被清除后，迟到的请求不能回填，也不能继续显示“正在读”。
  const error = computed(() => key.value && !row.value ? new Error('登录范围已变化，请重新读取。') : row.value?.error)
  const updatedAt = computed(() => row.value?.fetchedAt || null)
  const initialLoading = computed(() => Boolean(row.value?.flight && !updatedAt.value))
  const refreshing = computed(() => Boolean(row.value?.flight && updatedAt.value))
  const stale = computed(() => Boolean(updatedAt.value && row.value?.stale))
  const failed = computed(() => Boolean(error.value) && data.value === undefined)
  function run(force: boolean) {
    if (key.value) return cache.read(key.value, options.fetcher, { ...options.readOptions, force }).then(() => {}, () => {})
  }
  const refresh = () => run(true)
  watch(key, (value, _, cleanup) => {
    if (!value) return
    cleanup(cache.subscribe(value, refresh))
    void run(false)
  }, { immediate: true, flush: 'sync' })

  const id = Symbol('read')
  watchEffect(() => {
    if (updatedAt.value && data.value != null && (error.value || (!options.background && refreshing.value))) {
      readNotices.set(id, { at: updatedAt.value, failed: Boolean(error.value), retry: refresh })
    } else readNotices.delete(id)
    if (!options.background) reportReadFailure(id, failed.value ? { message: readErrorText(error.value), retry: noReadPermission(error.value) ? undefined : refresh } : null)
  })
  onScopeDispose(() => {
    readNotices.delete(id)
    if (!options.background) reportReadFailure(id, null)
  })
  return { data, initialLoading, refreshing, stale, error, failed, updatedAt, refresh }
}
