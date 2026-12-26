// 规则一共有哪些：后端现读三类真源合成一张清单，规则页和“看全部”共用这一份。规矩不跟业务版本走，十分钟内复用。
import api, { liveResourceKey } from '@/api'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import type { RuleMap } from './ruleMapTypes'

export const useRuleMap = () => useReadResource<RuleMap>({
  key: () => liveResourceKey('attention/rule-map', {}),
  fetcher: () => api.get('/api/attention/rule-map').then((response) => response.data as RuleMap),
  readOptions: { ttlMs: 600_000 },
})
