import { sharedReadCache } from '@bizhub-shared/readResourceCache'

export const STOCKTAKE_DRAFT_KEY = 'bizhub.inventory-stocktake-demo.v1'
export const USER_STATE_CLEARED_EVENT = 'bizhub:user-state-cleared'

export async function clearReadState(clearDraft = false) {
  if (typeof window === 'undefined') return
  if (clearDraft) window.localStorage.removeItem(STOCKTAKE_DRAFT_KEY)
  window.dispatchEvent(new Event(USER_STATE_CLEARED_EVENT))
  await sharedReadCache.purge()
}
