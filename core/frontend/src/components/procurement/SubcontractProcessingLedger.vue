<script setup lang="ts">
import { Badge, Button, TabButtons } from 'frappe-ui'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter, type LocationQuery } from 'vue-router'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import DataView from '@/components/DataView.vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiStatRow from '@/components/ui/UiStatRow.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import type { PresentSpec } from '@/dataView'
import { useTableTransformFilter } from '@/composables/useDatasetColumns'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { ensureErpnextSession } from '@/erpnext/session'
import { shortDate, siteToday } from '@/erpnext/documents'
import { usePartyOfDocuments, type ProcessingDocLine } from '@/erpnext/subcontractProcessing'
import { supplierLink } from '@/erpnext/procurement'
import { fmtFixed, fmtNumber } from '@/utils/salesDisplay'
import SubcontractProcessingDetail from './SubcontractProcessingDetail.vue'
import { day, descriptionLines, unitQuantity, type LedgerConfig, type ProcessingBatch, type ProcessingCommitment, type ProcessingEquation, type ProcessingOrder, type ProcessingRow, type UnitQuantity } from './processingLedger'

const props = defineProps<{
  config: LedgerConfig
  params: Partial<Pick<LocationQuery, 'seg' | 'q' | 'sel' | 't'>>
}>()
const route = useRoute()
const router = useRouter()
const reads = computed(() => {
  const config = props.config
  return config.mode === 'batch' && config.commitments ? [config.batches, config.commitments] : [config.batches]
})
function load() {
  void ensureErpnextSession().then((state) => {
    if (state !== 'ready') return
    for (const read of reads.value) void read.reload()
  })
}
onMounted(load)
// 详情里点开的按件货品：同一层换成页面给的件卡（返回回到这批），不叠第二层。
const piece = ref<ProcessingDocLine | null>(null)
watch(() => props.config.key, () => {
  piece.value = null
  load()
})
const loading = computed(() => !props.config.batches.data && !props.config.batches.error)
const year = computed(() => siteToday().slice(0, 4))
const tableTransform = useTableTransformFilter(() => props.config.transformDatasets)
const activeFilter = computed(() => props.params.t ? tableTransform.active.value : null)

function firstQueryValue(value: unknown): string {
  const raw = Array.isArray(value) ? value[0] : value
  return String(raw ?? '').trim()
}

function writeQuery(patch: Record<string, string | undefined>) {
  const next: Record<string, any> = { ...route.query }
  for (const [key, value] of Object.entries(patch)) {
    if (value) next[key] = value
    else delete next[key]
  }
  void router.replace({ query: next })
}

const segment = computed<'out' | 'back'>(() => {
  const seg = firstQueryValue(props.params.seg)
  return seg === 'back' || seg === 'out' ? seg : props.config.defaultSegment
})
const appliedQuery = computed(() => firstQueryValue(props.params.q))
const query = ref(appliedQuery.value)

watch(appliedQuery, (value) => { query.value = value })

function selectSegment(key: string) {
  writeQuery({ seg: key, sel: undefined })
}

function applySearch() {
  writeQuery({ q: query.value.trim() || undefined })
}

function clearSearch() {
  query.value = ''
  writeQuery({ q: undefined })
}

// 读不到的数写“—”，不写成 0（所有者 12-19：空画成零最误导人）。
function fmtNum(value: unknown) {
  return props.config.fixedDigits ? fmtFixed(value, props.config.digits, '—') : fmtNumber(value, props.config.digits, '—')
}

function fmtWeight(value: unknown) {
  const text = fmtNum(value)
  return text === '—' ? text : `${text} ${props.config.unit}`
}

// 发了什么：照外发单上记的件名（编号、件型），没记就用原单的数量说明；页面不从备注里猜件型件数。
function batchWhat(batch: ProcessingBatch) {
  return batch.dispatch?.item_summary || batch.dispatch?.quantity_text || props.config.defaultItemLabel
}

function batchRow(batch: ProcessingBatch): ProcessingRow {
  const out = !batch.return_date || Boolean(batch.settlement_status && batch.settlement_status !== 'closed')
  return {
    key: `${props.config.rowKeyPrefix}:${batch.name}`,
    date: day(batch.posting_date),
    to: batch.supplier_name || batch.supplier || '',
    supplier: batch.supplier,
    what: batchWhat(batch),
    back: out ? null : batch.returned_g == null ? null : Number(batch.returned_g),
    // 老页“回来 / 发出”的发出是这批的投入（发出的料加上带入的余料），照这个摆。
    sent: (batch.input_g ?? batch.sent_g) == null ? null : Number(batch.input_g ?? batch.sent_g),
    out,
    backDate: day(batch.return_date),
    raw: batch,
    outbound_date: day(batch.posting_date),
    return_event_date: day(batch.return_date),
    customer_name: batch.supplier_name || batch.supplier || '',
    outbound_weight_g: batch.sent_g,
    status: out ? 'open' : 'closed',
    batch_label: out ? `${day(batch.posting_date)} → 未回` : `${day(batch.posting_date)} → ${day(batch.return_date)}`,
    status_label: out ? '加工在途' : '已闭合',
  }
}

function quantity(rows: UnitQuantity[] | undefined) {
  return unitQuantity(rows, props.config.unit)
}

// 晶片加工报表只给加工方名称；点开供应商主页要编号，按单号从委外单（借片结算是库存单）一次读回。
const orderRecords = computed(() => props.config.mode === 'order' ? props.config.batches.data?.result || [] : [])
const orderParties = usePartyOfDocuments('Subcontracting Order', () => orderRecords.value.filter((order) => !order.borrow_settlement).map((order) => order.name))
const borrowParties = usePartyOfDocuments('Stock Entry', () => orderRecords.value.filter((order) => order.borrow_settlement).map((order) => order.name))
const orderSuppliers = computed(() => new Map([...orderParties.value, ...borrowParties.value]))

function orderRow(order: ProcessingOrder): ProcessingRow {
  // 收齐了，或在 ERPNext 里关闭了（差的不再收），算已回来。
  const out = order.status !== 'Completed' && order.status !== 'Closed'
  const sent = quantity(order.supplied)
  // 工序照委外单上的服务行，和老页一样写在加工成什么前面。
  const process = (order.services || []).map((name) => name.replace(/费$/, '')).join('、')
  const items = (order.items || []).join('、') || props.config.defaultItemLabel
  return {
    key: `${props.config.rowKeyPrefix}:${order.name}`,
    date: day(order.transaction_date),
    to: order.supplier_name || '',
    supplier: orderSuppliers.value.get(order.name) || null,
    what: process ? `${process} · ${items}` : items,
    // 回来 = 发出 − 还在外（还在外照扩展包共用读口按外协仓结存分配，和老页同一口径）。
    back: order.borrow_settlement ? quantity(order.accepted) : sent ? Math.max(sent - Number(order.remaining || 0), 0) : (out ? null : 0),
    sent: sent || null,
    out,
    backDate: day(order.received_date),
    raw: order,
  }
}

function commitmentRow(row: ProcessingCommitment, prefix: string): ProcessingRow {
  const lines = descriptionLines(row)
  const asked = lines.filter((line) => line.startsWith('要做：')).map((line) => line.slice(3).trim()).join('、')
  const settled = row.status === 'Closed'
  return {
    key: `${prefix}:${row.bizhub_todo_key.split(':').pop()}`,
    date: day(row.date),
    to: row.reference_name || '',
    supplier: row.reference_type === 'Supplier' ? row.reference_name : null,
    what: `余料追加加工：${asked || lines[0] || '待补'}`,
    back: null,
    sent: null,
    out: !settled,
    backDate: '',
    raw: row,
    commitment: row,
    amountText: settled ? '已由回库单结算' : '余料重量待结算',
  }
}

const allRows = computed<ProcessingRow[]>(() => {
  const config = props.config
  const rows = config.mode === 'order'
    ? (config.batches.data?.result || []).map(orderRow)
    : [
        ...(config.batches.data?.result || []).map(batchRow),
        ...(config.commitments?.data || []).map((row) => commitmentRow(row, config.commitmentKeyPrefix)),
      ]
  return rows.sort((left, right) => right.date.localeCompare(left.date) || left.key.localeCompare(right.key))
})

const filteredRows = computed(() => {
  const transform = activeFilter.value
  const needle = appliedQuery.value.toLowerCase()
  const hit = (row: ProcessingRow) => {
    if (transform && !tableTransform.apply([row]).length) return false
    if (!needle) return true
    const dispatch = 'dispatch' in row.raw ? row.raw.dispatch : null
    return [row.to, row.what, dispatch?.quantity_text, dispatch?.remarks, row.commitment?.description]
      .some((value) => String(value || '').toLowerCase().includes(needle))
  }
  // 合并回库的一条等式整组显示：搜到其中一批，同组几批一起出来（右边只写在最后一批上）。
  const matched = new Set(allRows.value.filter(hit).map((row) => equationOf(row)?.group || row.key))
  return allRows.value.filter((row) => matched.has(equationOf(row)?.group || row.key))
})

const outRows = computed(() => filteredRows.value.filter((row) => row.out))
const backRows = computed(() => filteredRows.value.filter((row) => !row.out))
const segmentTabs = computed(() => [
  { value: 'out', label: '在外面', count: outRows.value.length },
  { value: 'back', label: '已回来', count: backRows.value.length },
])
const filtering = computed(() => Boolean(appliedQuery.value || activeFilter.value))

// 两栏都按发出月份折叠（通用台账骨架：默认展开最近一个月，搜索/筛选时和“在外面”一栏全部展开）。
// 合并回库的几批挨在一起、归到最后一批的月份，排在那批的位置（一条等式不跨月拆开）。
const groups = computed(() => {
  const rows = segment.value === 'out' ? outRows.value : backRows.value
  const lead = new Map<string, ProcessingRow>()
  for (const row of rows) {
    const group = equationOf(row)?.group
    if (group && (!lead.has(group) || row.date > lead.get(group)!.date)) lead.set(group, row)
  }
  const anchor = (row: ProcessingRow) => lead.get(equationOf(row)?.group || '') || row
  // 组内照等式里的先后（第一批在上、最后一批在下，括号和右边才对得上）。
  const order = (row: ProcessingRow) => equationOf(row)?.batches.indexOf(String(row.raw.name)) ?? -1
  const ordered = [...rows].sort((left, right) => anchor(right).date.localeCompare(anchor(left).date)
    || anchor(left).key.localeCompare(anchor(right).key) || order(left) - order(right)
    || right.date.localeCompare(left.date) || left.key.localeCompare(right.key))
  const grouped = new Map<string, ProcessingRow[]>()
  for (const row of ordered) {
    const date = anchor(row).date
    const month = /^\d{4}-\d{2}/.test(date) ? date.slice(0, 7) : '未标日期'
    if (!grouped.has(month)) grouped.set(month, [])
    grouped.get(month)!.push(row)
  }
  return [...grouped.entries()].map(([month, rows]) => ({ key: month, rows }))
})

function equationOf(row: ProcessingRow): ProcessingEquation | null {
  return !row.commitment && 'equation' in row.raw ? (row.raw as ProcessingBatch).equation || null : null
}

// 一条等式里这批排第几（合并回库按发出先后，括号从第一批画到最后一批）。
function equationPlace(row: ProcessingRow) {
  const equation = equationOf(row)
  const batches = equation?.batches || []
  const index = batches.indexOf(String(row.raw.name))
  if (batches.length < 2 || index < 0) return ''
  return index === 0 ? 'first' : index === batches.length - 1 ? 'last' : 'middle'
}

// 左边：这批的发货 + 上次余料（各批写自己的）。
function equationLeft(row: ProcessingRow) {
  const equation = equationOf(row)
  if (!equation) return backSentText(row)
  return `${fmtNum(equation.dispatch_g)} + ${fmtNum(equation.prior_residual_g)}`
}

// 右边：整张回库单的收货 + 这次余料 + 损耗 ± 称重差异，合并回库只在最后一批写一次；还在外面的写“在外”。
function equationRight(row: ProcessingRow) {
  const equation = equationOf(row)
  if (!equation) return ''
  if (!equation.return_name) return '在外'
  const place = equationPlace(row)
  if (place === 'first' || place === 'middle') return ''
  const weighing = equation.weighing_diff_g
  const tail = weighing == null ? '' : ` ${Number(weighing) < 0 ? '−' : '+'} ${fmtNum(Math.abs(Number(weighing)))}`
  return `${fmtNum(equation.received_g)} + ${fmtNum(equation.residual_g)} + ${fmtNum(equation.loss_g)}${tail}`
}

// 两边差超过企业容差才标红，写差多少；读不到的项在详情里说缺什么，这里不猜。
function equationGap(row: ProcessingRow) {
  const equation = equationOf(row)
  const tolerance = props.config.equationTolerance
  if (!equation?.return_name || tolerance == null || equation.difference_g == null || equationPlace(row) === 'first' || equationPlace(row) === 'middle') return ''
  return Math.abs(Number(equation.difference_g)) > tolerance ? `差 ${fmtNum(equation.difference_g)}` : ''
}

function backSentText(row: ProcessingRow) {
  if (row.sent == null && row.back == null) return row.amountText || '—'
  return `${fmtNum(row.back)} / ${fmtNum(row.sent)} ${props.config.unit}`
}

function daysOut(row: ProcessingRow) {
  const started = Date.parse(row.date)
  if (!Number.isFinite(started)) return ''
  const days = Math.floor((Date.parse(siteToday()) - started) / 86400000)
  return days > 0 ? `已 ${days} 天` : '今天发出'
}

function rowSide(row: ProcessingRow) {
  if (row.out) return row.sent == null && !equationOf(row) ? '' : daysOut(row)
  const place = equationPlace(row)
  if (place === 'first' || place === 'middle') return ''
  const back = row.backDate ? shortDate(row.backDate, row.date) : ''
  return back ? (place === 'last' ? `${back} 合并回库` : `${back} 回来`) : ''
}

const batchSummary = computed(() => {
  if (!props.config.summaryLabel || loading.value) return null
  const summary = props.config.batches.data?.report_summary || []
  const value = (label: string) => summary.find((item) => item.label === label)?.value
  // 批数只数加工批次；余料追加加工待结算是一笔约定，单列不算批（照老页）。
  const pending = outRows.value.filter((row) => row.commitment).length
  return {
    out: outRows.value.length - pending,
    pending,
    // 报表没给的格不摆；待核说明挂在对应格下（如有报损待核的回库单）。
    cards: (props.config.summaryCards || []).map((card) => ({
      title: card.title,
      value: value(card.label),
      pending: card.pending ? String(value(card.pending) || '') : '',
    })).filter((card) => card.value != null).map((card) => ({ ...card, value: fmtWeight(card.value) })),
  }
})

// 给谁加工：列表里只有一家加工方就不出这一列（详情标题仍写加工方），出现第二家自动显出来。
const showParty = computed(() => new Set(allRows.value.filter((row) => !row.commitment).map((row) => row.supplier || row.to)).size > 1)

const selectedName = computed(() => firstQueryValue(props.params.sel))
const selected = computed(() => {
  const sel = selectedName.value
  return sel ? allRows.value.find((row) => row.key === sel || row.raw.name === sel) || null : null
})

function openRow(row: ProcessingRow) {
  piece.value = null
  writeQuery({ sel: row.raw.name })
}

function backToBatch() {
  piece.value = null
}

function closeDetail() {
  piece.value = null
  writeQuery({ sel: undefined })
}

const equationMode = computed(() => allRows.value.some((row) => equationOf(row)))
const spec = computed<PresentSpec>(() => ({ spec_version: 1, kind: 'table', title: '', columns: [
  { field: 'date', label: props.config.columns.date, width: '92px' },
  ...(showParty.value ? [{ field: 'to', label: '给谁加工' }] : []),
  { field: 'what', label: props.config.columns.what },
  ...(equationMode.value
    ? [{ field: 'left', label: '发货 ＋ 上次余料', align: 'right' as const, width: '168px' },
       { field: 'right', label: '＝ 收货 ＋ 这次余料 ＋ 损耗 ± 称重差异', width: '300px' }]
    : [{ field: 'num', label: '回来 / 发出', align: 'right' as const, width: '128px' }]),
  { field: 'side', label: props.config.columns.side, width: '112px' },
] }))
const tableRows = (rows: ProcessingRow[]) => rows.map((row) => ({
  ...row, num: backSentText(row), left: equationLeft(row), right: equationRight(row), gap: equationGap(row),
  place: equationPlace(row), side: rowSide(row),
}))

const waitingForReads = computed(() => reads.value.some((read) => read.data == null && !read.error))
// 链接或书签带的 sel 指到的那一行要在当前一栏里看得见：在外面的切到“在外面”，回来了的切到“已回来”；找不到就去掉 sel。
watch([selectedName, allRows, waitingForReads], ([sel]) => {
  if (!sel || !allRows.value.length || waitingForReads.value) return
  const row = selected.value
  if (!row) { writeQuery({ sel: undefined }); return }
  if (row.out !== (segment.value === 'out')) writeQuery({ seg: row.out ? 'out' : 'back' })
}, { immediate: true })
</script>

<template>
  <div class="outsourcing-page">
    <UiPageHeader :title="config.title" />

    <UiStatRow v-if="batchSummary" :label="config.summaryLabel" class="outsourcing-strip">
      <!-- 数字下面只放数（所有者 12-09）：余料待结算、带入余料原来写成“另有…”小字，有数时各占一格。 -->
      <div class="ui-stat"><span>在外面</span><b>{{ fmtNumber(batchSummary.out) }}<small>{{ config.groupCountUnit }}</small></b></div>
      <div v-if="batchSummary.pending" class="ui-stat"><span>余料追加加工待结算</span><b>{{ fmtNumber(batchSummary.pending) }}<small>笔</small></b></div>
      <div v-for="card in batchSummary.cards" :key="card.title" class="ui-stat">
        <span>{{ card.title }}</span><b class="outsourcing-num">{{ card.value }}</b>
        <Badge v-if="card.pending" theme="amber" variant="ghost">有待核</Badge>
      </div>
    </UiStatRow>

    <!-- 筛选栏只占一行（所有者 12-09 批，共用 UiFilterBar）：左边在外面或已回来和搜索。 -->
    <UiFilterBar :label="`${config.title}筛选`" refresh :refreshing="loading" @keydown.esc="clearSearch" @refresh="load">
      <template #lead>
        <TabButtons :options="segmentTabs" :model-value="segment" aria-label="在外面或已回来" @update:model-value="selectSegment"><template #suffix="{ button }">{{ button.count }}</template></TabButtons>
        <BusinessSearchField v-model="query" placeholder="搜索加工方、编号或物品" :busy="loading" @submit="applySearch" />
        <Button v-if="appliedQuery" variant="ghost" size="xs" @click="clearSearch">清除搜索</Button>
      </template>
    </UiFilterBar>
    <p v-if="activeFilter" class="outsourcing-filter">
      <span>按筛选：{{ tableTransform.description.value }}</span>
      <Button variant="ghost" size="xs" @click="tableTransform.clear">去掉筛选</Button>
    </p>

    <ReadBlock :reads="reads" :label="config.title">
      <section class="outsourcing-card" :aria-label="`${config.title}批次`">
        <MonthFoldList
          :groups="groups"
          :reference-year="Number(year)"
          :reset-key="segment + appliedQuery"
          :expand-all="filtering || segment === 'out'"
          :empty-text="segment === 'out' ? (appliedQuery ? `没有和“${appliedQuery}”相关的在外批次` : '现在没有在外面加工的')
            : (appliedQuery ? `没有和“${appliedQuery}”相关的批次` : '还没有回来的批次')"
          :aria-label="segment === 'out' ? '在外面按月' : '已回来按月'"
        >
          <template #summary="{ group }">· {{ fmtNumber(group.rows.length) }} {{ config.groupCountUnit }}</template>
          <template #month="{ group }">
            <DataView :spec="spec" :rows="tableRows(group.rows)" :row-key="(row) => String(row.key)" :row-clickable="() => true" compact
              :selected-key="selected?.key || null"
              @row-activate="openRow($event as unknown as ProcessingRow)">
              <template #cell-date="{ row }"><time :datetime="String(row.date)">{{ shortDate(row.date, row.backDate) }}</time></template>
              <template #cell-to="{ row }">
                <RouterLink v-if="row.supplier" class="outsourcing-to" :to="supplierLink(String(row.supplier))" @click.stop @keydown.stop>{{ row.to || row.supplier }}</RouterLink>
                <span v-else class="outsourcing-to">{{ row.to || '—' }}</span>
              </template>
              <template #cell-left="{ row }">
                <span class="outsourcing-num outsourcing-left" :class="row.place ? `outsourcing-left--${row.place}` : ''">{{ row.left }}</span>
              </template>
              <template #cell-right="{ row }">
                <span v-if="row.right === '在外'" class="outsourcing-muted">在外</span>
                <span v-else-if="row.right" class="outsourcing-num">＝ {{ row.right }}</span>
                <!-- 合并回库前几批右边留空（整张回库单的数写在最后一批）；插槽全空会被表格换成“—”，像读不到。 -->
                <span v-else />
                <Badge v-if="row.gap" theme="red" variant="ghost">{{ row.gap }}</Badge>
              </template>
              <template #cell-side="{ row }">
                <Badge v-if="row.commitment" :theme="row.out ? 'amber' : 'green'" variant="ghost">{{ row.out ? '余料待结算' : '已结算' }}</Badge>
                <Badge v-else-if="row.out && row.side" theme="blue" variant="ghost">{{ row.side }}</Badge>
                <span v-else class="outsourcing-muted">{{ row.side }}</span>
              </template>
            </DataView>
          </template>
        </MonthFoldList>
      </section>
    </ReadBlock>

    <UiDetailPanel :open="Boolean(selected) && !piece" :title="selected?.to || config.title" :subtitle="selected ? `${config.title} · ${selected.date}` : undefined" @close="closeDetail">
      <SubcontractProcessingDetail v-if="selected" :key="selected.key" :row="selected" :unit="config.unit" :digits="config.digits"
        :fixed-digits="config.fixedDigits" :rows="allRows"
        :document-words="config.documentWords" :borrow-settlement-label="config.borrowSettlementLabel" :item-target="config.itemTarget"
        :event-key-field="config.mode === 'batch' ? config.eventKeyField : undefined"
        @piece="piece = $event" />
    </UiDetailPanel>
    <slot v-if="selected && piece" name="piece" :piece="piece!" :back-label="selected.to || config.title" :back="backToBatch" :close="closeDetail" />
  </div>
</template>

<style scoped>
.outsourcing-page { display: flex; min-width: 0; flex-direction: column; gap: var(--ds-space-4); }
.outsourcing-strip { margin-bottom: var(--ds-space-2); }
.outsourcing-filter { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.outsourcing-card { min-width: 0; border-top: 1px solid var(--ds-line); }
.outsourcing-to { font-weight: var(--ds-weight-medium); }
.outsourcing-muted { color: var(--ds-muted); }
.outsourcing-num { font-variant-numeric: tabular-nums; white-space: nowrap; }
/* 合并回库：几批的左边用一道右括号连成一条等式。 */
.outsourcing-left { display: inline-block; padding-right: var(--ds-space-2); }
.outsourcing-left--first, .outsourcing-left--middle, .outsourcing-left--last { border-right: 1px solid var(--ds-secondary); }
.outsourcing-left--first { border-top: 1px solid var(--ds-secondary); }
.outsourcing-left--last { border-bottom: 1px solid var(--ds-secondary); }
</style>
