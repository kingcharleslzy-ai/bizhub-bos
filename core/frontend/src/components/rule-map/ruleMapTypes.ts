// 规则地图读口（/api/attention/rule-map）的形状：后端 backend/modules/platform/operations/rule_map_view.py。
// 三类真源：账本自带设置、账本事务防线、AI 技能与阈值。
export type RuleSourceKey = 'official' | 'guard' | 'skill'

export type RuleSource = {
  key: RuleSourceKey
  name_zh: string
  // 这一类这次没读到（账本连不上等）：页面如实说读不到，不当成“没有”。
  unreadable: boolean
}

export type RuleItem = {
  id: string
  source: RuleSourceKey
  title: string
  // 一句说明（防线和技能的原话）；没有就空。
  say: string
  // 当前生效值（开/关、比例、阈值数）；没有就空。
  value: string
  // 出处小标签：库存设置、表单定制、通用扩展包、技能手册……
  tag: string
  // 在 ERPNext 里的去处：有单据类型才给链接；name 为空时是设置单本身或列表。
  doctype: string
  name: string
  // 能在“定制”里直接改的账本设置才有：现存的值、可选项、拨成每个值的后果（定制目录 catalog.json）。
  edit?: RuleEdit
}

export type RuleEdit = {
  key: string
  note: string
  field: string
  type: 'check' | 'yesno' | 'percent' | 'select' | 'date' | 'text'
  options?: Record<string, string> | string[] | null
  impact: Record<string, string>
  featured: boolean
  raw: unknown
  modified: string
}

export type RuleMap = {
  contract: string
  sources: RuleSource[]
  rules: RuleItem[]
}
