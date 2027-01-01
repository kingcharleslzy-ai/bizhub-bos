// 后台原始响应和账本多步合读共用同一份在途与结果。单次账本查询由 frappe-ui 自行管理。
import { shallowReactive } from 'vue'

export type ReadOptions = {
  ttlMs?: number
  force?: boolean
}
export type StoredRead = { key: string; value: unknown; fetchedAt: number }
type Store = {
  get(key: string): Promise<StoredRead | null>
  put(row: StoredRead): void
  delete(key: string): void
  clear(): Promise<void>
}
type Entry = {
  value?: unknown
  fetchedAt: number
  stale: boolean
  error: unknown
  flight?: Promise<unknown>
}

export function noReadPermission(error: any) {
  return error?.response?.status === 403 || error?.type === 'PermissionError' || error?.message === 'Forbidden'
}

export function createReadResourceCache() {
  const entries = shallowReactive(new Map<string, Entry>())
  const active = new Map<string, Set<() => void>>()
  let store: Store | null = null

  function subscribe(key: string, reload: () => void) {
    const readers = active.get(key) ?? new Set()
    readers.add(reload)
    active.set(key, readers)
    return () => {
      readers.delete(reload)
      if (!readers.size) active.delete(key)
    }
  }

  function read<T>(key: string, fetcher: () => Promise<T>, options: ReadOptions = {}): Promise<T> {
    const prior = entries.get(key)
    if (prior && !options.force) {
      if (prior.flight) return prior.flight as Promise<T>
      if (!prior.stale && Date.now() - prior.fetchedAt < (options.ttlMs ?? 30_000)) return Promise.resolve(prior.value as T)
    }
    const entry = prior ?? shallowReactive<Entry>({ fetchedAt: 0, stale: true, error: null })
    if (!prior) entries.set(key, entry)
    entry.error = null
    entry.stale = true
    // 只合并普通并读。手动刷新和写后换代都覆盖旧请求，迟到的成功和失败均不能改变新状态。
    const current = () => entries.get(key) === entry && entry.flight === flight
    let request: Promise<T>
    try { request = Promise.resolve(fetcher()) } catch (error) { request = Promise.reject(error) }
    const flight: Promise<T> = request.then(value => {
      if (current()) {
        Object.assign(entry, { value, fetchedAt: Date.now(), stale: false })
        store?.put({ key, value, fetchedAt: entry.fetchedAt })
      }
      return value
    }, reason => {
      if (current()) {
        if (noReadPermission(reason)) {
          Object.assign(entry, { value: undefined, fetchedAt: 0 })
          store?.delete(key)
        }
        entry.error = reason
      }
      throw reason
    }).finally(() => {
      if (current()) entry.flight = undefined
      trim()
    })
    entry.flight = flight
    // 本机副本与联网同时取。已换人、换代或新值已到就丢弃副本。
    if (!prior) void store?.get(key).then(row => {
      if (row && current() && !entry.error) Object.assign(entry, { value: row.value, fetchedAt: row.fetchedAt })
    })
    return flight
  }

  function trim() {
    for (const [old, row] of entries) {
      if (entries.size <= 300) break
      if (!active.has(old) && !row.flight) entries.delete(old)
    }
  }

  async function restore(key: string) {
    if (entries.has(key)) return
    const restoring = { fetchedAt: 0, stale: true, error: null }
    entries.set(key, restoring)
    const row = await store?.get(key)
    if (entries.get(key) !== restoring) return
    if (row) remember(key, row.value, row.fetchedAt)
    else entries.delete(key)
  }

  // 官方资源自己负责请求和换新，只借现有的有界内存保存上一次成功的响应。
  function remember(key: string, value: unknown, at?: number) {
    if (value == null) {
      entries.delete(key)
      store?.delete(key)
    } else {
      const fetchedAt = at ?? Date.now()
      if (at == null) store?.put({ key, value, fetchedAt })
      entries.set(key, { value, fetchedAt, stale: false, error: null })
      trim()
    }
  }

  function invalidate(prefix = '') {
    const affected = [...entries].filter(([key]) => key.startsWith(prefix))
    for (const [, entry] of affected) {
      entry.stale = true
      entry.flight = undefined
    }
    for (const [key, entry] of affected) {
      if (!entry.flight) active.get(key)?.values().next().value?.()
    }
  }

  async function purge() {
    entries.clear()
    await store?.clear()
  }

  return { read, remember, restore, subscribe, invalidate, purge, peek: (key: string) => entries.get(key),
    useStore: (next: Store) => { store = next } }
}
export type ReadResourceCache = ReturnType<typeof createReadResourceCache>
export const sharedReadCache = createReadResourceCache()
