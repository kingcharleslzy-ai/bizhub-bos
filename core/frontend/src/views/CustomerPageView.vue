<script setup lang="ts">
import { computed, h, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { Badge, Button, Select } from 'frappe-ui'
import { registeredTagMeaning, tagTheme } from '@/components/ui/tagMeaning'
import { authEpoch, canAccessPath, customerPage } from '@/stores/auth'
import { privacyLocked } from '@/privacyMask'
import { erpnextBoot } from '@/erpnext/session'
import { useScopedRead, thisYear } from '@/erpnext/documents'
import { openErpDocument } from '@/erpnext/documentCard'
import { useNumberOrigin } from '@/erpnext/numberOrigin'
import { groupLines, readCustomerPage, type PageGroup } from '@/erpnext/customerPage'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import UiStatRow from '@/components/ui/UiStatRow.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiCard from '@/components/ui/UiCard.vue'
import UiSplit from '@/components/ui/UiSplit.vue'
import UiEmpty from '@/components/ui/UiEmpty.vue'
import MobileRow from '@/components/mobile/MobileRow.vue'
import MobilePage from '@/components/mobile/MobilePage.vue'
import MobilePageHead from '@/components/mobile/MobilePageHead.vue'
import ObjectHomeSection from '@/components/ObjectHomeSection.vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import MonthlyStatsReport from '@/components/stats/MonthlyStatsReport.vue'
import WorkQueueWorkspace from '@/components/queue/WorkQueueWorkspace.vue'
import StageSequenceInline from '@/components/production/StageSequenceInline.vue'
import BigScreenCards from '@/components/bigscreen/BigScreenCards.vue'
import { DEFAULT_BIG_SCREEN_CONFIG as screen } from '@/components/bigscreen/bigScreenConfig'

const route = useRoute()
defineProps<{ mobile?: boolean }>()
const view = computed(() => canAccessPath(route.path) ? customerPage(route.path) : undefined)
const layout = computed(() => view.value?.page?.layout)
const company = computed(() => erpnextBoot.value?.default_company?.trim())
const scope = computed(() => JSON.stringify([view.value, authEpoch.value, company.value, erpnextBoot.value?.user]))
const result = useScopedRead(() => scope.value, () => company.value && view.value?.page ? readCustomerPage(view.value, view.value.page) : null)
const incomplete = computed(() => result.value?.issue.value || '数据没读全，请核对来源、栏位和查看权限。暂不显示合计。')
const reads = computed(() => result.value?.reads || [])
const data = computed(() => reads.value.map(r => r.data))
const busy = computed(() => reads.value.some(r => r.loading))
const lines = computed(() => result.value?.lines.value)
const selected = ref('')
const segment = ref('all')
type Cell = PageGroup['cells'][number]
const origin = useNumberOrigin(async (target: Cell) => target.statement!)
function openCell(cell: Cell) {
  if (cell.voucher) openErpDocument(cell.voucher.doctype, cell.voucher.name)
  else if (cell.statement) void origin.open(cell)
}
watch(scope, () => { selected.value = ''; segment.value = 'all'; origin.close() }, { flush: 'sync' })
watch(lines, () => origin.close())
function refresh() {
  for (const read of reads.value) void read.reload()
}

const groups = computed(() => lines.value ? groupLines(result.value!.page.value, lines.value, line => line.group) : [])
const current = computed(() => groups.value.find(group => group.key === selected.value) || groups.value[0])
const ledger = computed(() => ['对象主页', '工作台'].includes(layout.value || '') ? current.value?.items : lines.value)
const total = computed(() => ledger.value && groupLines(result.value!.page.value, ledger.value, () => '合计')[0])
const months = computed(() => !ledger.value ? [] : groupLines(result.value!.page.value, ledger.value, line => line.at.slice(0, 7))
  .map(month => ({ ...month, rows: groupLines(result.value!.page.value, month.items,
    (line, i) => layout.value === '按月统计' ? line.group : String(i), layout.value !== '按月统计') })))
// 同一张图只画一个币种。日期列不画金额图。
const chart = computed(() => total.value?.cells[0]?.statement && total.value.cells.length === view.value!.page!.columns.length ? ({
  rows: months.value.map(m => ({ month: m.key, values: [m.cells[0]!.statement!.total] as [number] })),
  label: view.value!.page!.columns[0]!.label, digits: total.value.cells[0].statement.money ? 2 : 3,
}) : undefined)
const queue = computed(() => groupLines(result.value!.page.value, lines.value || [], (_, i) => String(i), true).map(group => {
  const line = group.items[0]!
  return { ...group, queueId: line.name, segment: line.status, searchText: line.group, changedOn: line.at, line }
}))
const segments = computed(() => ['all', ...new Set(queue.value.map(row => row.segment))].map(value => ({ value, label: value === 'all' ? '全部' : value })))
const cards = computed(() => total.value!.cells.map((cell, index) => ({
  key: String(index), title: cell.label, shortTitle: '', status: '', statusText: '', primaryLabel: cell.statement?.source || '',
  primaryValue: cell.value || '—', primaryUnit: cell.statement?.unit || '', summary: cell.statement ? `${cell.statement.lines.length} 笔` : '', isPrimary: true, metrics: [], alertLabel: '',
  facts: {}, masked: privacyLocked.value, openable: Boolean(cell.value),
})))

// 固定的栏目。不同骨架用同一批来源，不接受客户给的组件名、模板或事件。
function Figures({ group, summary }: { group: PageGroup; summary?: boolean }) {
  const values = group.cells.map(cell =>
    h('div', { class: summary ? 'ui-stat' : 'page-figure' }, [
      h('span', cell.label), h('b', [
        cell.statement ? h(UiNumberOrigin, { value: cell.value, label: cell.label, onOpen: () => openCell(cell) })
          : cell.voucher ? h(Button, { variant: 'ghost', size: 'xs', label: cell.value || '—', title: '查看单据', onClick: () => openCell(cell) }) : cell.value || '—',
        cell.value && cell.statement && h('small', cell.statement.unit),
      ]),
    ]))
  return !values.length ? null : summary ? h(UiStatRow, {}, () => values) : h('div', { class: 'page-figures' }, values)
}
</script>

<template>
  <p v-if="view && !company" role="alert">请先选择公司。</p>
  <component v-else-if="view && result" :is="mobile ? MobilePage : 'div'" class="customer-page">
    <MobilePageHead v-if="mobile" :title="view.title" back :reading="busy" @back="$router.push('/mobile')" @refresh="refresh" />
    <UiPageHeader v-else-if="layout !== '在制队列'" :title="view.title" :computed-from="data" refresh :refreshing="busy" @refresh="refresh" />
    <WorkQueueWorkspace v-if="layout === '在制队列'" :mobile="mobile" :title="view.title" :reads="reads" :computed-from="data"
      :rows="queue" :loaded="Boolean(lines)" :segment="segment" :segments="lines || busy ? segments : []" @segment="segment = $event">
      <template #default="{ rows }">
        <p v-if="!lines" role="alert">{{ incomplete }}</p>
        <UiEmpty v-else-if="!rows.length" text="没有符合条件的记录" />
        <div v-for="row in rows" v-else :key="row.key" class="customer-line">
          <strong>{{ row.line.group }}</strong>
          <StageSequenceInline :stages="row.line.source.stages" :current="row.line.source.stages?.indexOf(row.line.status)" />
          <Badge :theme="tagTheme[registeredTagMeaning(row.line.source.doctype, row.line.status) || 'info']">{{ row.line.status }}</Badge>
          <Figures :group="row" />
        </div>
      </template>
    </WorkQueueWorkspace>
    <ReadBlock v-else :reads="reads" :label="view.title">
      <p v-if="!lines" role="alert">{{ incomplete }}</p>
      <UiEmpty v-else-if="!lines.length" text="没有符合条件的记录" />
      <template v-else-if="total">
        <Figures v-if="['卡片看板', '台账', '按月统计'].includes(layout || '')" :group="total" :summary="true" />
        <div v-if="layout === '卡片看板'" class="customer-cards">
          <UiCard v-for="group in groups" :key="group.key" :title="group.key"><Figures :group="group" /></UiCard>
        </div>
        <UiSplit v-else-if="layout === '工作台' && current">
          <template #list>
            <button v-for="group in groups" :key="group.key" :aria-pressed="current.key === group.key" @click="selected = group.key">{{ group.key }}</button>
          </template>
          <UiCard :key="current.key" :title="current.key"><Figures :group="current" /></UiCard>
        </UiSplit>
        <BigScreenCards v-else-if="layout === '大屏'" class="customer-screen" aria-label="四项合计" :cards="cards" :words="screen.words" :stage-tones="screen.stageTones"
          @open="card => openCell(total!.cells[Number(card.key)]!)" />
        <template v-else>
          <template v-if="layout === '对象主页' && current">
            <Select :model-value="current.key" :options="groups.map(g => ({ label: g.key, value: g.key }))" @update:model-value="selected = String($event)" />
            <Figures :group="current" :summary="true" />
          </template>
          <component :is="layout === '对象主页' ? ObjectHomeSection : 'div'" :title="layout === '对象主页' ? current?.key : undefined">
            <MonthlyStatsReport v-if="chart && layout === '按月统计' && !privacyLocked" :series="chart" />
            <MonthFoldList :groups="months" :reference-year="thisYear()" :reset-key="scope + selected">
              <template #summary="{ group }">{{ group.items.length }} 笔</template>
              <template #month="{ group }">
                <Figures v-if="layout === '按月统计'" :group="group" />
                <MobileRow v-for="row in group.rows" :key="row.key" :data-scroll-key="row.key" :title="row.items[0]!.group" wrap>
                  <template v-if="layout !== '按月统计'" #tag><time>{{ row.items[0]!.at }}</time></template>
                  <template #fields><Figures :group="row" /></template>
                </MobileRow>
              </template>
            </MonthFoldList>
          </component>
        </template>
      </template>
    </ReadBlock>
    <NumberOriginDrawer :origin="origin" @close="origin.close" />
  </component>
</template>

<style scoped>
.customer-page { display: flex; flex-direction: column; gap: var(--ds-space-4); min-width: 0; }
.customer-cards { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,330px),1fr)); gap: var(--ds-space-3); }
.customer-line { display: flex; align-items: center; flex-wrap: wrap; gap: var(--ds-space-3); border-bottom: 1px solid var(--ds-line); padding-block: var(--ds-space-3); }
.customer-line :deep(.page-figures) { flex: 1; }
.customer-page :deep(.page-figures) { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,var(--row-field-width,130px)),1fr)); gap: var(--ds-space-2); }
.customer-page :deep(.page-figure) { display: grid; gap: 4px; font-variant-numeric: tabular-nums; }
.customer-page :deep(.page-figure > span), .customer-page :deep(.page-figure small) { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.customer-page :deep(.page-figure b) { font-size: 18px; overflow-wrap: anywhere; }
.customer-page :deep(.ui-split__list button) { display: block; width: 100%; text-align: left; padding: var(--ds-space-3); }
.customer-page :deep([aria-pressed=true]) { background: var(--ds-hover); }
.customer-screen { grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr)); gap: var(--ds-space-4); }
.customer-screen :deep(.touch-module) { container-type: inline-size; padding: var(--ds-space-4); border: 1px solid var(--ds-line); border-radius: var(--ds-radius-card); }
.customer-screen :deep(.touch-module__viz), .customer-screen :deep(.touch-module__metrics) { display: none; }
.customer-screen :deep(.touch-module__title) { font-size: 22px; }
.customer-screen :deep(.touch-module__number strong) { font: 600 clamp(20px, 16cqi, 64px)/1.2 var(--ds-font); }
.customer-screen :deep(.touch-module__number small), .customer-screen :deep(.touch-module__summary), .customer-screen :deep(.touch-module__label) { font-size: var(--ds-fs-body); color: var(--ds-muted); }
@media (max-width: 639px) {
  .customer-page :deep(.ui-stats) { grid-template-columns: repeat(2,minmax(0,1fr)); }
  .customer-page :deep(.ui-number-origin) { min-height: 44px; align-items: center; }
}
</style>
