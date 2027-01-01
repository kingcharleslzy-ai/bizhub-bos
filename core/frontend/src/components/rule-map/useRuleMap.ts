// 规则一共有哪些：后端现读三类真源合成一张清单，规则页和“看全部”共用这一份。规矩不跟业务版本走，十分钟内复用。
import { reloadBusinessRules } from '@/api'
import { sharedReadCache } from '@bizhub-shared/readResourceCache'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import type { RuleMap } from './ruleMapTypes'

const map = {
  key: JSON.stringify(['本机', 'attention/rule-map']),
  fetcher: () => reloadBusinessRules().then((response) => response.data as RuleMap),
  readOptions: { ttlMs: 600_000 },
}

export const useRuleMap = () => useReadResource<RuleMap>(map)
export const warmRuleMap = () => sharedReadCache.read(map.key, map.fetcher, map.readOptions)
