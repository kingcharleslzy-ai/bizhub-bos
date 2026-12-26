<script setup lang="ts">
// 加工台账点一行出的右侧详情：加工方（点开供应商主页）、这批的数（都照报表，页面只排版），
// 下面逐张列往返单据（库存单、委外收货单），单上每件货可点（件号就在货品名里：按件管理的贵金属逐件一个货品、加工品按规格一个货品，
// 批次号是系统编的，不当编号摆，12-08 真人验收 #3880）：按件货品在同一层换成件卡，按规格货品去库存规格详情。
import { computed } from 'vue'
import { useDoc } from 'frappe-ui'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { humanRemarks } from '@/erpnext/documents'
import { useDocumentSourceOrigin } from '@/erpnext/sourceOrigin'
import { useStockEntryGroup, useSubcontractingOrderDocuments, warehouseName, type ProcessingDoc, type ProcessingDocLine } from '@/erpnext/subcontractProcessing'
import { supplierLink } from '@/erpnext/procurement'
import { fmtFixed, fmtMoney, fmtNumber, sayUom } from '@/utils/salesDisplay'
import { day, descriptionLines, unitQuantity, type ItemTarget, type ProcessingBatch, type ProcessingOrder, type ProcessingRow, type UnitQuantity } from './processingLedger'

const props = defineProps<{
  row: ProcessingRow
  unit: string
  digits: number
  fixedDigits?: boolean
  /** 列表全部行：合并回库时写同一张回库单还有哪几批。 */
  rows?: ProcessingRow[]
  documentWords: { out: string; back: string }
  borrowSettlementLabel?: string
  itemTarget?: ItemTarget
  eventKeyField?: string
}>()
const emit = defineEmits<{ piece: [line: ProcessingDocLine] }>()

const row = props.row
const batch = !row.commitment && 'dispatch' in row.raw ? row.raw as ProcessingBatch : null
const order = !row.commitment && !batch ? row.raw as ProcessingOrder : null

// 往返单据：按重外发一批＝外发主单＋各回库单（同一原事件拆出的几张一起读）；委外单照报表按单号读；借料结算就是那张库存单。
const documents = batch ? useStockEntryGroup([batch.name], (batch.receipts || []).map((receipt) => receipt.name), props.eventKeyField)
  : order?.borrow_settlement ? useStockEntryGroup([order.name], [])
    : order ? useSubcontractingOrderDocuments(order.name) : null
const orderDoc = order && !order.borrow_settlement
  ? useDoc<Record<string, unknown>>({ doctype: 'Subcontracting Order', name: order.name })
  : null
const sourceOrigin = useDocumentSourceOrigin(() => {
  if (row.commitment) {
    return { doc: row.commitment as unknown as Record<string, unknown>, doctype: 'ToDo', todoKey: row.commitment.bizhub_todo_key }
  }
  if (orderDoc) return orderDoc.doc ? { doc: orderDoc.doc, doctype: 'Subcontracting Order' } : null
  const first = documents?.value.data?.[0]
  return first ? { doc: first as unknown as Record<string, unknown>, doctype: first.doctype } : null
})

function fmtWeight(value: unknown) {
  if (value == null || value === '') return ''
  const parsed = Number(value)
  if (!Number.isFinite(parsed)) return ''
  return `${props.fixedDigits ? fmtFixed(parsed, props.digits) : fmtNumber(parsed, props.digits)} ${props.unit}`
}

// 等式里的一项：读不到写“—”（不当 0）。
const term = (value: unknown) => fmtWeight(value) || '—'
const signed = (value: unknown) => Number(value) < 0 ? `− ${term(Math.abs(Number(value)))}` : `+ ${term(value)}`

const quantity = (rows: UnitQuantity[] | undefined) => unitQuantity(rows, props.unit)

const fields = computed(() => {
  const list: { label: string; value: string }[] = []
  const add = (label: string, value: string | null | undefined) => { if (value) list.push({ label, value }) }
  if (row.commitment) {
    const lines = descriptionLines(row.commitment)
    add('要做', row.what)
    add('约定日期', day(row.commitment.date))
    // 已结算的，待办最后一行写着哪天的回库单结的，照原话带上。
    add('结算', !row.out && lines.length > 1 ? lines[lines.length - 1] : row.amountText)
    return list
  }
  if (batch) {
    add('发了什么', row.what)
    add('件数', batch.dispatch?.quantity_text)
    add('发出', row.date)
    add('回库', (batch.receipts || []).map((receipt) => day(receipt.posting_date)).filter(Boolean).join('、') || '还没回库')
    // 从外面直接进加工的（老系统按加工方对账表补录，原单上没有公司发出仓），和公司发出的批次算法不一样。
    if (batch.external_direct) add('料从哪来', '外面直接进的加工方，原单上没有公司发出仓')
    // 一次回库一条等式（所有者 12-19）：发货 + 上次余料 = 收货 + 这次余料 + 损耗 + 称重差异，数都照报表。
    const equation = batch.equation
    if (!equation) return list
    const dispatch = term(equation.dispatch_g)
    const booked = equation.ledger_dispatch_g
    // 发货按实称或加工方单据（含按件器具的净重）；和账上发出不一样时两个数都写。
    add('发货', booked != null && equation.dispatch_g != null && Math.abs(Number(booked) - Number(equation.dispatch_g)) >= 0.005
      ? `${dispatch}（账上 ${term(booked)}）` : dispatch)
    add('上次余料', term(equation.prior_residual_g))
    const others = (props.rows || []).filter((other) => equation.batches.includes(String(other.raw.name)) && other.key !== row.key)
    if (others.length) {
      add('合并回库', `同一张回库单还收了 ${others.map((other) => `${other.date.slice(5)} 发出的 ${other.what}`).join('、')}`)
      add('几批合计', `发货 ${term(equation.dispatch_total_g)} + 上次余料 ${term(equation.prior_residual_total_g)}`)
    }
    if (equation.return_name) {
      add('收货', term(equation.received_g))
      add('这次余料', term(equation.residual_g))
      add('损耗', term(equation.loss_g))
      if (equation.delivered_g != null) add('加工方交付', term(equation.delivered_g))
      if (equation.weighing_diff_g != null) add('称重差异', signed(equation.weighing_diff_g).replace(/^\+ /, ''))
      const weighing = equation.weighing_diff_g == null ? '' : ` ${signed(equation.weighing_diff_g)}`
      add('等式', `${term(equation.dispatch_total_g)} + ${term(equation.prior_residual_total_g)} = ${term(equation.received_g)} + ${term(equation.residual_g)} + ${term(equation.loss_g)}${weighing}`)
      if (equation.difference_g != null && Math.abs(Number(equation.difference_g)) >= 0.005) add('两边差', term(equation.difference_g))
      if (equation.missing.length) add('读不到', equation.missing.join('、'))
    } else if (equation.missing.length) add('读不到', equation.missing.join('、'))
    return list
  }
  if (!order) return list
  add('加工成什么', row.what)
  add('下单', row.date)
  if (order.borrow_settlement) {
    const repaid = quantity(order.accepted)
    const lost = quantity(order.loss)
    add('事项', props.borrowSettlementLabel ?? '借料结算')
    add('先借', fmtWeight(repaid))
    add('发出抵还', fmtWeight(quantity(order.supplied)))
    add('实损', lost ? fmtWeight(lost) : '')
    return list
  }
  for (const [label, rows] of [['发出', order.supplied], ['收回良品', order.accepted], ['次品', order.rejected], ['损耗', order.loss], ['退回', order.returned]] as const) {
    const count = quantity(rows)
    if (count) add(label, fmtWeight(count))
  }
  if (order.direct_ship_offset) add('在途直发客户', `回货里扣掉 ${fmtWeight(order.direct_ship_offset)}`)
  if (row.out && order.remaining) add('还在外面', fmtWeight(order.remaining))
  // 加工费照委外单服务行金额；对账进度照对应采购订单的已开票比例。记成 0 的明写“未定价”，不藏起来
  // （所有者 11-22 缺价不按 0 记；体检 12-19 有两张委外单记 0 看不出漏了）。
  const billed = order.per_billed == null ? '' : order.per_billed >= 100 ? '，已对账' : order.per_billed > 0 ? '，部分对账' : '，未对账'
  add('加工费', order.fee_amount ? `${fmtMoney(order.fee_amount)}${billed}` : `未定价（${fmtMoney(0)}）`)
  add('最近一次收回', row.backDate)
  return list
})

// 单据入口写成“日期＋谁办了什么事”。
function documentTitle(doc: ProcessingDoc) {
  const who = row.to || '加工方'
  const what = order?.borrow_settlement ? `${who} ${props.borrowSettlementLabel ?? '借料结算'}`
    : doc.side === 'out' ? `${props.documentWords.out}给 ${who}` : `${who} ${props.documentWords.back}`
  return `${day(doc.posting_date).slice(5)} ${what}`
}

function lineQty(line: ProcessingDocLine) {
  const same = sayUom(line.uom) === props.unit
  const show = (value: unknown) => same && props.fixedDigits ? fmtFixed(value, props.digits) : fmtNumber(value, same ? props.digits : 3)
  const extra = [line.rejected ? `次品 ${show(line.rejected)}${line.rejectedTo ? ` 进 ${warehouseName(line.rejectedTo)}` : ''}` : '', line.loss ? `损耗 ${show(line.loss)}` : '']
    .filter(Boolean).join('，')
  return `${show(line.qty)} ${sayUom(line.uom)}${extra ? `（${extra}）` : ''}`
}

function lineWhere(line: ProcessingDocLine) {
  const from = warehouseName(line.from)
  const to = warehouseName(line.to)
  return from && to ? `${from} → ${to}` : from ? `出 ${from}` : to ? `进 ${to}` : ''
}

const target = (line: ProcessingDocLine, doc: ProcessingDoc) => props.itemTarget?.(line, doc) ?? null
</script>

<template>
  <div class="processing-detail">
    <p v-if="sourceOrigin" class="processing-tags"><UiSourceTag :origin="sourceOrigin" /></p>
    <dl class="processing-fields">
      <dt>加工方</dt>
      <dd>
        <!-- 晶片加工的供应商编号是列表另读回来的，详情先开着时读到了也要换成链接，所以照当前那一行写。 -->
        <RouterLink v-if="props.row.supplier" :to="supplierLink(props.row.supplier)">{{ props.row.to || props.row.supplier }}</RouterLink>
        <span v-else>{{ props.row.to || '—' }}</span>
      </dd>
      <template v-for="field in fields" :key="field.label"><dt>{{ field.label }}</dt><dd>{{ field.value }}</dd></template>
    </dl>

    <ReadBlock v-if="documents" :reads="documents" label="往返单据">
      <p v-if="!documents.data?.length" class="processing-muted">没有对应的单据。</p>
      <section v-for="doc in documents.data || []" :key="doc.name" class="processing-doc">
        <h3>{{ documentTitle(doc) }}</h3>
        <div v-if="doc.lines.length" class="processing-table">
          <table>
            <thead><tr><th scope="col">货品</th><th scope="col">数量</th><th scope="col">进出</th></tr></thead>
            <tbody>
              <tr v-for="line in doc.lines" :key="line.key">
                <td>
                  <button v-if="target(line, doc) === 'piece'" type="button" class="processing-link" @click="emit('piece', line)">{{ line.item_name || line.item_code }}</button>
                  <RouterLink v-else-if="target(line, doc)" :to="target(line, doc)!">{{ line.item_name || line.item_code }}</RouterLink>
                  <span v-else>{{ line.item_name || line.item_code }}</span>
                </td>
                <td class="processing-num">{{ lineQty(line) }}</td>
                <td class="processing-muted">{{ lineWhere(line) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="humanRemarks(doc.remarks)" class="processing-remarks">{{ humanRemarks(doc.remarks) }}</p>
        <ErpnextOriginals :doctype="doc.doctype" :name="doc.name" view="inventory" />
        <div class="processing-doc__actions"><NativeDocEditPanel view :doctype="doc.doctype" :name="doc.name" @saved="documents.reload()" /></div>
      </section>
    </ReadBlock>
  </div>
</template>

<style scoped>
/* 抽屉里的详情照供应商单据详情：栏位表、小节标题、明细表，全部用 tokens.css 的变量。 */
.processing-detail { display: grid; gap: var(--ds-space-4); min-width: 0; font-size: var(--ds-fs-caption); overflow-wrap: anywhere; }
.processing-tags { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-1); margin: 0; }
.processing-fields { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-4); margin: 0; }
.processing-fields dt { color: var(--ds-muted); }
.processing-fields dd { margin: 0; font-variant-numeric: tabular-nums; }
.processing-detail a, .processing-link { color: var(--ds-link); }
.processing-link { padding: 0; border: 0; background: transparent; font: inherit; text-align: left; cursor: pointer; }
.processing-link:hover, .processing-link:focus-visible { text-decoration: underline; }
.processing-doc { display: grid; gap: var(--ds-space-2); padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); }
.processing-doc h3 { margin: 0; font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.processing-table { overflow-x: auto; }
.processing-table table { width: 100%; border-collapse: collapse; text-align: left; }
.processing-table th { height: 28px; padding: 0 var(--ds-space-2) 0 0; border-bottom: 1px solid var(--ds-line); color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); }
.processing-table td { padding: 7px var(--ds-space-2) 7px 0; border-bottom: 1px solid var(--ds-line); vertical-align: top; }
.processing-num { font-variant-numeric: tabular-nums; white-space: nowrap; }
.processing-muted { color: var(--ds-muted); }
.processing-remarks { margin: 0; color: var(--ds-secondary); }
.processing-doc__actions { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); }
</style>
