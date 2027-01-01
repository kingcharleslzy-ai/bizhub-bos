// 页面读取资源的通用组合式：同一 key 的页面共用一份数据（readResourceCache.ts）。
// key 要包含认证范围、资源和查询参数；返回 null（或 enabled=false）时不读取、不显示数据。
// 语义见 createResourceObserver：有缓存同步显示、标旧后台换新不清屏、失败保旧值、换 key 不串数据。
import { computed, onScopeDispose, ref, shallowRef, toValue, watch, type MaybeRefOrGetter } from 'vue'
import { createResourceObserver, sharedReadCache, type ReadOptions, type ReadResourceCache } from '../readResourceCache'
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

export function useReadResource<T>(options: {
  key: MaybeRefOrGetter<string | null | undefined>
  fetcher: () => Promise<T>
  enabled?: MaybeRefOrGetter<boolean>
  cache?: ReadResourceCache
  // 默认 30 秒内复用；要别的有效期或失败时旧值的去留，在这里写。
  readOptions?: Omit<ReadOptions, 'force'>
  // 只是页面边角的后台读取（没读到也不影响页面主要的数）：失败不盖住整页，自己提示。默认 false。
  background?: boolean
}) {
  const data = shallowRef<T | undefined>(undefined)
  const initialLoading = ref(false)
  const refreshing = ref(false)
  const stale = ref(false)
  const error = shallowRef<unknown>(null)
  const updatedAt = ref<number | null>(null)

  const observer = createResourceObserver<T>(options.cache || sharedReadCache, (state) => {
    data.value = state.data
    initialLoading.value = state.initialLoading
    refreshing.value = state.refreshing
    stale.value = state.stale
    error.value = state.error
    updatedAt.value = state.updatedAt
  }, options.readOptions)

  watch(
    () => (options.enabled === undefined || toValue(options.enabled) ? toValue(options.key) || null : null),
    (key) => observer.setSource(key, options.fetcher),
    { immediate: true, flush: 'sync' },
  )
  onScopeDispose(() => observer.dispose())

  // 读失败、手上又没有上一次读到的数：登记到共用的读失败登记，页面外壳盖住整页显示“读取失败＋重试”，
  // 页面不会把空当成“没有”“0”“暂无”。已有上次的数时只是换新失败，不登记（页面照常显示旧数并提示）。
  const failed = computed(() => Boolean(error.value) && data.value === undefined)
  const failureId = Symbol('read')
  if (!options.background) {
    watch(failed, (value) => reportReadFailure(failureId, value
      ? { message: readErrorText(error.value), retry: () => observer.refresh() }
      : null), { immediate: true })
    onScopeDispose(() => reportReadFailure(failureId, null))
  }

  return { data, initialLoading, refreshing, stale, error, failed, updatedAt, refresh: () => observer.refresh() }
}
