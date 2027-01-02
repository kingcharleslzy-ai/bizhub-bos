<script setup lang="ts">
// 定制 → 规则（所有者 12-25：回到脑图那种，看得出前后）：挑一位助手、一种单子，看它从消息进来到记进账本照哪些规矩走。
// 规矩现读助手正在用的说明原文、账本防线和开关（components/rule-map/ruleChain.ts），这里只排成一条链；点一条才出细节和开关。
// 画法：六步横着排、每步往下分枝，用浏览器自带的网格；窄了自己变成从上往下一条链。比过的画图组件和理由在议题里。
// 账本全部设定那张长清单在第二层（?all=1），带筛选的老链接直接进那一层。
import { desktopRead } from '@/readStorage'
import { Button, Select, useCall } from 'frappe-ui'
import { noReadPermission } from '@bizhub-shared/readResourceCache'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { getRuleProfile, getRuleTeam, getReaderWriteModes } from '../api'
import AssistantRule from '../components/customize/AssistantRule.vue'
import LedgerSetting from '../components/customize/LedgerSetting.vue'
import ReadThenRecord from '../components/customize/ReadThenRecord.vue'
import { documentName, documentsOf, ledgerRules, promptRules, type ChainRule, type RuleGroup, type RuleKind } from '../components/rule-map/ruleChain'
import { useRuleMap } from '../components/rule-map/useRuleMap'
import UiDetailPanel from '../components/ui/UiDetailPanel.vue'
import UiEmpty from '../components/ui/UiEmpty.vue'
import UiFold from '../components/ui/UiFold.vue'
import { recordTypeName } from '../components/wechat-workbench/workbenchUtils'
import { assistants } from '../composables/useAssistants'
import { useSupervisorStore } from '../composables/useSupervisorStore'
import { activeReadbacks } from '../directorSession'
import { parseRule } from '../erpnext/assistantRules'
import { mayEdit } from '../erpnext/rights'
import { requestCardAction } from '../composables/useCardActions'
import { erpnextBoot } from '../erpnext/session'
import { isReactivePhoneSurface } from '../components/settings/settingsSurface'
import { savedToast } from '../components/customize/savedToast'
import { RULES_METHOD, type RuleLines, saveOfficial, vatPlan } from '../erpnext/write/official'
import { deskRole, getCurrentAccessProfile } from '../stores/auth'
import RuleMapView from './RuleMapView.vue'

const route = useRoute()
const router = useRouter()
const supervisor = useSupervisorStore()
const all = computed(() => Boolean(route.query.all || route.query.src || route.query.q))

const team = useReadResource({ key: JSON.stringify(['本机', 'agent-team']), fetcher: getRuleTeam, background: true, enabled: () => !all.value })
const people = computed(() => [...[...(team.data.value?.agents ?? [])].sort((a, b) => Number(b.kind === 'reader') - Number(a.kind === 'reader')).map(agent => ({ id: agent.agent_id, name: agent.name })),
  ...assistants.value.map(row => ({ id: `assistant:${row.name}`, name: row.name }))])
// 指定了助手可同时读名单和说明。默认岗位由企业配置决定，复开时先用本人的上次名单。
const who = computed(() => !team.data.value && typeof route.query.who === 'string' && /^[\w-]+$/.test(route.query.who)
  ? route.query.who : people.value.find(({ id }) => id === route.query.who)?.id
  || team.data.value?.agents.find(agent => agent.kind === 'reader' && !agent.plugin)?.agent_id || people.value[0]?.id || '')
const added = computed(() => assistants.value.find(row => `assistant:${row.name}` === who.value))
const profile = useReadResource({ key: () => (who.value && !who.value.startsWith('assistant:') && !all.value ? JSON.stringify(['本机', 'agent-profile', who.value]) : null), fetcher: () => getRuleProfile(who.value), background: true })
const unread = computed(() => team.error.value ? team : profile.error.value ? profile : null)
const ledger = useRuleMap()
const own = useCall<RuleLines>({ url: `/api/v2/method/${RULES_METHOD}`, ...desktopRead('desktop-assistant-rules') })
const denied = computed(() => noReadPermission(own.error))
// 只有管理员读得到；别人看到的是两种走法都写着。
const modes = useReadResource({ key: 'reader-write-modes', fetcher: getReaderWriteModes, enabled: () => !all.value && deskRole.value === 'System Manager', background: true, readOptions: { ttlMs: 0 } })
const reread = async () => { await Promise.all([ledger.refresh(), own.reload(), modes.refresh(), tax.refresh()]) }
// 总管出卡改完也叫这页重读，两边看到同一个值。
activeReadbacks.add(reread)
onBeforeUnmount(() => activeReadbacks.delete(reread))

const EVERY = 'every'
const records = computed(() => profile.data.value?.records ?? [])
const type = computed(() => (route.query.type === EVERY ? undefined : records.value.find(row => row.record_type === route.query.type)
  || records.value.find(row => documentsOf([row.record_type]).includes('Delivery Note')) || records.value.find(row => documentsOf([row.record_type]).length)))
const typeName = computed(() => (type.value ? recordTypeName(type.value.record_type, type.value.label) : ''))
const pick = (query: Record<string, string | undefined>) => router.replace({ query: { ...route.query, ...query } })

interface Node extends Partial<ChainRule> { title: string; go?: () => unknown; at?: number; outcome?: boolean }
interface Branch { title?: string; kind?: RuleKind; nodes: Node[]; fold?: boolean; tail?: string }
const KIND: Record<RuleKind, string> = { yours: '您能改', ours: '必知自带', official: '账本自带' }

const asBranch = (group: RuleGroup): Branch => ({ title: group.title, kind: group.rules[0]!.kind, nodes: group.rules, fold: group.fold })
const rules = computed<Branch[]>(() => {
  const name = profile.data.value?.name || added.value?.name || ''
  const mine = (own.data?.rules ?? []).map((line, at) => ({ ...parseRule(line), at })).filter(rule => !rule.to || rule.to === name)
    .map(({ text, at, off, to }): Node => ({ id: `own:${at}`, at, kind: 'yours', title: text, text, state: off ? '停用了' : '', from: to ? `只给${to}` : '给所有助手' }))
  const groups = added.value ? [{ title: '您交代它的', rules: added.value.instructions.split('\n').map(line => line.trim()).filter(Boolean)
    .map((text, index): ChainRule => ({ id: `told:${index}`, kind: 'yours', title: text, text })) }] : profile.data.value ? promptRules(profile.data.value) : []
  const only = type.value ? groups.flatMap(group => group.rules).filter(rule => rule.types?.includes(type.value!.record_type))
    // 一条里连着说几种单怎么分的，只摘讲这一种的那半句当题目。
    .map(rule => ({ ...rule, title: rule.text.split(/[；。]/).find(part => part.includes(`→${typeName.value}`)) || rule.title })) : []
  // 一位助手的规矩超过二十条，只摆开头一组，别的收着，点开再看。
  const first = groups.find(group => !group.fold && !group.shared), long = groups.flatMap(group => group.rules).length > 20
  return [
    ...(mine.length ? [{ title: '您后来加的', kind: 'yours' as const, nodes: mine }] : []),
    ...(only.length ? [asBranch({ title: `专管${typeName.value}`, rules: only })] : []),
    ...groups.map(group => ({ ...group, rules: type.value ? group.rules.filter(rule => !rule.types?.length) : group.rules,
      // 看一种单子时，每张单都照的那些先收着；看一位助手时，摆开它自己的，几位共用的收着。
      fold: group.fold || only.length > 0 || group.shared || (long && group !== first) }))
      .filter(group => group.rules.length).map(asBranch),
  ]
})
const steps = computed<{ title: string; branches: Branch[] }[]>(() => {
  const about = profile.data.value
  // 岗位尚未确定时，只展示给所有助手的规矩和账本原有的防线，不猜适用单据。
  if (!about && !added.value) {
    const items = ledger.data.value?.rules ?? []
    const guards = ledgerRules(items, items.filter(row => row.source === 'guard').map(row => row.id.split(':')[1]!))
      .filter(rule => rule.id.startsWith('guard:'))
    return [
      ...(rules.value.length ? [{ title: '给所有助手', branches: rules.value }] : []),
      ...(guards.length ? [{ title: '账本把关', branches: [{ nodes: guards }] }] : []),
    ]
  }
  const start = [
    { title: about?.records.length ? '消息来了' : '什么时候动', branches: [{ nodes: [{ title: about?.trigger || '您找它的时候' }] }] },
    { title: '谁来看', branches: [{ nodes: [{ title: about?.name || added.value!.name, text: about?.model,
      go: () => router.push({ path: '/customize/assistants', query: { open: who.value } }) }] }] },
    { title: '照哪些规矩', branches: rules.value.length ? rules.value : [{ nodes: [], tail: '它自己那份规矩，这里还读不到' }] },
  ]
  if (!about?.records.length) return [...start, { title: '办成什么', branches: [{ nodes: [{ title: about?.duty || '回您的话' }] }] }]
  const kinds = type.value ? [type.value.record_type] : about.records.map(row => row.record_type)
  const documents = documentsOf(kinds)
  const written = { title: '写成哪张单', branches: [type.value
    ? { nodes: documents.map(doctype => ({ title: documentName(doctype) })), tail: documents.length ? '' : '不写单据，只留作参考' }
    : { nodes: about.records.map(row => ({ title: recordTypeName(row.record_type, row.label), state: documentsOf([row.record_type]).map(documentName).join('、') || '只作参考',
      go: () => pick({ type: row.record_type }) })) }] }
  if (!documents.length) return [...start, written]
  const gates = ledgerRules(ledger.data.value?.rules ?? [], documents)
  const mode = modes.data.value?.modes.find(row => row.record_type === type.value?.record_type)
  const duty = team.data.value?.agents.some(agent => agent.kind === 'duty')
  return [...start, written,
    { title: '账本把关', branches: [
      ...([['ours', '不对就拦下，一直开着', undefined], ['official', '能开能关', true], ['official', '其余的', false]] as const).map(([kind, title, featured]): Branch =>
        ({ kind, title, fold: featured === false || !type.value, nodes: gates.filter(rule => rule.kind === kind && rule.setting?.edit?.featured === featured) }))
        .filter(branch => branch.nodes.length),
      { nodes: [], tail: ledger.data.value ? '其余照账本自带的来' : ledger.failed.value ? '账本这几道关没读到' : '正在读取' }] },
    { title: '记账，还是问您', branches: [{ title: '怎么记', kind: 'yours', nodes: mode && !mode.direct
      ? [{ title: '每张先给您看，您点了才记', outcome: true }]
      : [{ title: '认得清的，直接记进账', outcome: true }, { title: duty ? '拿不准的停下来，记账员先查，还不清楚才问您' : '拿不准的停下来问您', outcome: true }] }] },
  ]
})

const company = computed(() => erpnextBoot.value?.default_company)
const tax = useReadResource({ key: () => company.value && getCurrentAccessProfile().roles.includes('admin') ? `vat-plan:${company.value}` : null,
  fetcher: () => vatPlan(company.value!) })
async function chooseTax(enabled: boolean) {
  const plan = tax.data.value
  if (!plan || company.value !== plan.company) return
  await requestCardAction({
    title: `${plan.company} · ${enabled ? '单独记增值税' : '停止单独记增值税'}`,
    confirmLabel: "确认保存",
    description: enabled ? '库存、成本和收入按不含税价记，应收应付仍是含税价。小规模纳税人请保持关闭。免税和出口客户请在本公司设零税率规则。' : '新业务不再分税。已分税的单据仍按原单结清。',
    fields: enabled ? [{ key: 'rate', label: '销售默认税率（%）', value: String(plan.rate ?? ''), placeholder: '请填写销售税率', inputmode: 'decimal' }] : [],
    run: async ({ rate }) => {
      if (enabled && !/^([0-9]{1,2}|100)$/.test(rate ?? "")) throw new Error('请填写 0 到 100 之间的整数')
      const undo = await saveOfficial([{ op: 'vat', doctype: 'Tax Rule', name: plan.company, modified: plan.modified,
        before: plan, values: { enabled, rate: rate ? Number(rate) : plan.rate } }])
      savedToast('增值税规则已保存', undo, () => tax.refresh())
    },
  })
  await tax.refresh()
}

const opened = ref<Node | null>(null)
const adding = ref(false)
const shown = computed<Node | null>(() => rules.value.flatMap(branch => branch.nodes).find(node => node.id && node.id === opened.value?.id)
  || ledgerRules(ledger.data.value?.rules ?? [], documentsOf(records.value.map(row => row.record_type))).find(rule => rule.id === opened.value?.id) || opened.value)
const close = () => { opened.value = null; adding.value = false }
watch(denied, forbidden => {
  if (!forbidden) return
  if (opened.value?.at !== undefined || adding.value) close()
})
const open = (node: Node) => (node.go ? node.go() : opened.value = node)
const tell = () => { supervisor.tell(`规矩“${shown.value!.title}”，我想改成：`); close() }
const canOpen = (node: Node) => Boolean(node.go || node.id || node.outcome)
const fixed = computed(() => /^(guard|auto):/.test(shown.value?.id || ''))
const by = computed(() => (shown.value?.at !== undefined ? '您后来加的' : shown.value?.kind === 'official' ? '账本自带的' : shown.value?.kind === 'ours' ? '必知自带的'
  : shown.value?.day ? `老板，${shown.value.day}` : '公司的规矩，没写哪天定的'))
</script>

<template>
  <RuleMapView v-if="all" />
  <template v-else>
    <p v-if="denied" role="alert">没有权限查看您加的规矩。</p>
    <p v-else-if="own.error && !own.data" role="alert">您加的规矩没读到。<Button variant="ghost" size="xs" @click="own.reload()">再读一次</Button></p>
    <nav class="chain-pick" aria-label="挑一位助手、一种单子">
      <label>助手<Select size="md" variant="outline" :options="people.map((person) => ({ value: person.id, label: person.name }))" :model-value="who" placeholder="正在读" empty-text="还没读到" @update:model-value="pick({ who: String($event), type: undefined })" /></label>
      <label v-if="records.length">单子<Select size="md" variant="outline" :model-value="type ? type.record_type : EVERY" @update:model-value="pick({ type: String($event) })"
        :options="[{ value: EVERY, label: '全部单子' }, ...records.map((row) => ({ value: row.record_type, label: recordTypeName(row.record_type, row.label) }))]" /></label>
      <template v-if="tax.data.value && !isReactivePhoneSurface()">
        <Button size="sm" @click="chooseTax(!tax.data.value.enabled)">增值税单独记 · {{ tax.data.value.enabled ? '已开' : '已关' }}</Button>
        <Button v-if="tax.data.value.enabled" size="sm" variant="ghost" @click="chooseTax(true)">销售税率 {{ tax.data.value.rate == null ? '待选' : tax.data.value.rate + '%' }}</Button>
      </template>
    </nav>

    <p v-if="unread" role="alert">
      <template v-if="noReadPermission(unread.error.value)">没有权限查看助手规矩。</template>
      <template v-else>助手规矩没更新成功。<Button variant="ghost" size="xs" @click="unread.refresh()">重试</Button></template>
    </p>
    <UiEmpty v-if="!steps.length" :text="unread ? '规矩没读到' : '正在读取'" />
    <div v-else class="chain-box">
      <ol class="chain" :class="{ 'chain--short': steps.length < 6 }">
        <li v-for="(step, index) in steps" :key="step.title" class="chain__step">
          <h2><i>{{ index + 1 }}</i>{{ step.title }}</h2>
          <component :is="branch.fold ? UiFold : 'section'" v-for="(branch, at) in step.branches" :key="`${who}:${type && type.record_type}:${at}`" class="chain__branch" :class="branch.kind && `is-${branch.kind}`" :note="branch.fold ? `${branch.nodes.length} 条` : undefined">
            <template v-if="branch.fold" #title><span class="chain__kind">{{ KIND[branch.kind!] }}</span>{{ branch.title }}</template>
            <header v-if="branch.title && !branch.fold"><span class="chain__kind">{{ KIND[branch.kind!] }}</span>{{ branch.title }}</header>
            <ul v-if="branch.nodes.length">
              <li v-for="node in branch.nodes" :key="node.id || node.title" :class="{ 'customize-row': node.at !== undefined }">
                <component :is="canOpen(node) ? 'button' : 'div'" class="chain__node" :type="canOpen(node) ? 'button' : undefined" @click="canOpen(node) && open(node)">
                  <b>{{ node.title }}</b><small v-if="node.state || (node.go && node.text)">{{ node.state || node.text }}</small>
                </component>
              </li>
            </ul>
            <p v-if="branch.tail">{{ branch.tail }}</p>
          </component>
          <Button v-if="index === 2 && own.data && !own.loading && !own.error && mayEdit('System Settings')" variant="ghost" size="xs" @click="adding = true">加一条</Button>
        </li>
      </ol>
    </div>
    <Button v-if="ledger.data.value" variant="ghost" size="xs" class="chain-all" :route="{ query: { all: '1' } }" icon-right="lucide-arrow-right">账本全部 {{ ledger.data.value.rules.length }} 项设定</Button>

    <UiDetailPanel :open="Boolean(opened) || adding" :title="adding ? '加一条规矩' : shown?.outcome ? '认出来以后怎么记' : shown?.title || ''" :subtitle="shown?.kind && KIND[shown.kind]" @close="close">
      <AssistantRule v-if="adding && own.data && !own.loading && !own.error" :read="own.data" :people="people.map(person => person.name)" @changed="reread" @done="close" />
      <template v-else-if="shown?.outcome">
        <ReadThenRecord v-if="modes.data.value" :read="modes.data.value" :type="type ? type.record_type : ''" @changed="reread" />
        <p v-else>现在是直接记还是先看，管理员能看也能改。</p>
      </template>
      <template v-else-if="shown">
        <p v-for="part in (shown.setting?.edit?.impact[String(shown.setting.edit.raw)] || shown.text || '').split(/(?<=。)(?!$)/)" :key="part" class="chain-said">{{ part }}</p>
        <dl class="chain-facts">
          <dt>谁定的</dt><dd>{{ by }}</dd>
          <template v-if="shown.from"><dt>{{ shown.at === undefined ? '当时怎么说' : '给谁' }}</dt><dd>{{ shown.from }}</dd></template>
          <template v-if="shown.setting?.edit"><dt>现在</dt><dd class="chain-now"><LedgerSetting :item="{ ...shown.setting, edit: shown.setting.edit }" @changed="reread" /><span v-if="/着$/.test(shown.state || '')">{{ shown.state }}</span></dd></template>
          <template v-else-if="shown.at !== undefined && own.data && !own.loading && !own.error"><dt>现在</dt><dd><AssistantRule :read="own.data" :people="[]" :at="shown.at" @changed="reread" /></dd></template>
          <template v-else-if="shown.kind === 'ours' && shown.id?.startsWith('guard:')"><dt>现在</dt><dd>{{ shown.state || '一直开着' }}</dd></template>
          <dt>怎么改</dt><dd>{{ fixed ? '不能改，专防账记错' : shown.kind === 'ours' ? '这条本身不能改。想换个做法，跟总管说一句，会记在“您后来加的”里' : `跟总管说一句就行，${shown.setting ? '您确认了就生效' : '下一件就照新的来'}` }}</dd>
        </dl>
        <Button v-if="supervisor.canAsk.value && !fixed" variant="outline" size="md" @click="tell">跟总管说</Button>
      </template>
    </UiDetailPanel>
  </template>
</template>

<style scoped>
[role="alert"] { color: var(--ds-danger); }
.chain-pick { display: flex; flex-wrap: wrap; gap: var(--ds-space-3) var(--ds-space-6); }
.chain-pick label { display: flex; align-items: center; gap: var(--ds-space-3); color: var(--ds-secondary); font-size: var(--ds-fs-caption); white-space: nowrap; }

/* 六步横着走：规矩和把关两列放宽；每步的线从圆点往下，枝子从线上伸出来。 */
.chain-box { container-type: inline-size; }
.chain { --line: var(--ds-line-strong); display: grid; grid-template-columns: 1fr 1fr 2.3fr 1fr 1.9fr 1.4fr; gap: var(--ds-space-6); margin: var(--ds-space-3) 0 0; padding: 0; list-style: none; }
.chain--short { grid-template-columns: 1fr 1fr 2.6fr 1.6fr; }
.chain__step { position: relative; display: grid; align-content: start; gap: var(--ds-space-4); min-width: 0; }
.chain__step h2 { display: flex; align-items: center; gap: var(--ds-space-2); margin: 0; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-strong); white-space: nowrap; }
.chain__step h2::after { content: ''; flex: 1; height: 1px; margin-right: calc(-1 * var(--ds-space-6)); background: var(--line); }
.chain__step:last-child h2::after { display: none; }
.chain__step i { display: grid; flex: none; place-items: center; width: 22px; height: 22px; border-radius: 50%; background: var(--ds-text); color: var(--ds-accent-contrast); font-size: var(--ds-fs-tag); font-style: normal; }
.chain__branch { --tone: var(--ds-line-strong); min-width: 0; font-size: var(--ds-fs-caption); }
.is-yours { --tone: var(--ds-layer-enterprise); --tint: var(--ds-layer-enterprise-bg); }
.is-ours { --tone: var(--ds-layer-generic); --tint: var(--ds-layer-generic-bg); }
.is-official { --tone: var(--ds-layer-official); --tint: var(--ds-layer-official-bg); }
.chain__branch > header { margin-bottom: var(--ds-space-2); color: var(--ds-secondary); line-height: 1.7; }
.chain__branch.ui-fold + .ui-fold { margin-top: calc(-1 * var(--ds-space-3)); }
.chain__branch :deep(summary) { min-height: 34px; color: var(--ds-secondary); }
.chain__branch :deep(summary) .chain__kind { margin: 0; }
.chain__branch :deep(.ui-fold__body) { padding-left: 0; }
.chain__kind { margin-right: 6px; padding: 2px 6px; border-radius: var(--ds-radius-tag); background: var(--tint); color: var(--tone); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-medium); white-space: nowrap; }
.chain__branch ul { display: grid; gap: 6px; margin: 0; padding: 0 0 0 14px; border-left: 2px solid var(--tone); list-style: none; }
.chain__branch li { position: relative; padding: 0; border: 0; }
.chain__branch li::before { content: ''; position: absolute; top: 17px; left: -14px; width: 12px; height: 1px; background: var(--tone); }
/* 收起的几组挨着放，别拉成一条长空。 */
.chain__step > button:not(.chain__node) { justify-self: start; }
.chain__branch p { margin: 0; color: var(--ds-muted); }
.chain__node { display: grid; gap: 2px; width: 100%; padding: 7px 10px; border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; line-height: 1.45; text-align: left; overflow-wrap: anywhere; }
button.chain__node { cursor: pointer; }
button.chain__node:hover { border-color: var(--tone); }
.chain__node b { font-weight: var(--ds-weight-regular); }
.chain__node small { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.chain-all { align-self: flex-start; margin-top: var(--ds-space-3); }

/* 窄了：从上往下一条链，左边一根线串着六个圆点。 */
@container (max-width: 1000px) {
  .chain, .chain--short { grid-template-columns: minmax(0, 1fr); gap: 0; }
  .chain__step { padding: 0 0 var(--ds-space-6) 34px; }
  .chain__step h2 { margin-left: -34px; gap: var(--ds-space-3); }
  .chain__step h2::after { display: none; }
  .chain__step:not(:last-child)::before { content: ''; position: absolute; top: 22px; bottom: 0; left: 10px; width: 1px; background: var(--line); }
}
@media (max-width: 640px) { .chain-pick label { flex-basis: 100%; } }

.chain-said { margin: 0; font-size: var(--ds-fs-body); line-height: 1.7; }
.chain-facts { display: grid; grid-template-columns: 76px minmax(0, 1fr); gap: var(--ds-space-3); margin: 0; font-size: var(--ds-fs-caption); line-height: 1.7; }
.chain-facts dt { color: var(--ds-muted); }
.chain-facts dd { margin: 0; }
.chain-now { display: flex; align-items: center; gap: var(--ds-space-2); }
</style>
