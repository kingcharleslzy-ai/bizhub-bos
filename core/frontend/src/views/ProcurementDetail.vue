<script setup lang="ts">
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { bookedAsPair, sayVatBusinessClassification, useVatDetailClassification, type VatClassifiedRow } from '@/erpnext/write/nativeDocOps'
import { computed, ref } from 'vue'
import { Button, useList } from 'frappe-ui'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import ProcurementAllocationsDetail from './ProcurementAllocationsDetail.vue'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { useDocumentSourceOrigin } from '@/erpnext/sourceOrigin'
import { humanRemarks, useDesktopList, useDocumentFiles, useScopedRead } from '@/erpnext/documents'
import { purchaseAllocationTotal, purchaseGoods, supplierLink, useLedgerDoc, usePurchaseReceipts, usePurchaseRelations, type LedgerDocType, type PurchaseDocType, type PaymentRow, type PurchaseRow, type VatInvoiceRow } from '@/erpnext/procurement'
import { amountOnly, expectsReceipt, openingDebt, purchaseOrderAmount, sayRejected } from '@/erpnext/sayings'
import { writeReady } from '@/erpnext/write/gate'
import AmendPurchasePriceForm from '@/erpnext/write/AmendPurchasePriceForm.vue'
import LedgerDraftButton from '@/erpnext/write/LedgerDraftButton.vue'
import PaymentAllocationForm from '@/erpnext/write/PaymentAllocationForm.vue'
import PurchaseLineForm from '@/erpnext/write/PurchaseLineForm.vue'
import PurchaseReceivedForm from '@/erpnext/write/PurchaseReceivedForm.vue'
import { fmtAmount, fmtNumber, sayUom } from '@/utils/salesDisplay'

const props = defineProps<{ doctype: LedgerDocType; name: string; vatSummary?: VatClassifiedRow }>()
const emit = defineEmits<{ saved: [] }>()
const order = props.doctype === 'Purchase Order'
const purchaseType: PurchaseDocType = order ? 'Purchase Order' : 'Purchase Invoice'
const isPurchase = props.doctype === 'Purchase Invoice'
const receiptDoc = props.doctype === 'Purchase Receipt'
const pay = props.doctype === 'Payment Entry'
const vat = props.doctype === 'VAT Invoice'
const doc = useLedgerDoc<PurchaseRow | PaymentRow | VatInvoiceRow>(props.doctype, props.name)
const sourceOrigin = useDocumentSourceOrigin(() => doc.doc
  ? { doc: doc.doc as unknown as Record<string, unknown>, doctype: props.doctype }
  : null)
const files = useDocumentFiles(props.doctype, props.name, 'procurement')
const receipts = order || isPurchase ? usePurchaseReceipts(order ? 'purchase_order' : 'purchase_invoice', [props.name]) : null
const relatedVat = isPurchase ? usePurchaseRelations<VatInvoiceRow>('VAT Invoice', props.name) : null
const relatedPayments = isPurchase ? usePurchaseRelations<PaymentRow>('Payment Entry', props.name) : null
const purchase = computed(() => order || isPurchase || receiptDoc ? doc.doc as PurchaseRow | null : null)
// 委外采购单的收货进度认对应委外单（委外收货不回写采购单的收货比例，体检 12-19 已收齐的显示 0%）。
const subcontract = order ? useDesktopList<{ name: string; per_received: number }>({
  doctype: 'Subcontracting Order', fields: ['name', 'per_received'], filters: { purchase_order: props.name, docstatus: 1 },
  limit: 20, cacheKey: ['desktop-subcontract-of-order', props.name],
}) : null
const opening = computed(() => purchase.value ? openingDebt(purchase.value) : '')
const receiving = computed(() => Boolean(purchase.value && expectsReceipt(purchase.value)))
const receivedPercent = computed(() => purchase.value?.is_subcontracted && subcontract?.data?.length
  ? Math.min(...subcontract.data.map((row) => Number(row.per_received || 0))) : Number(purchase.value?.per_received || 0))
const payment = computed(() => pay ? doc.doc as PaymentRow | null : null)
const invoice = computed(() => vat ? doc.doc as VatInvoiceRow | null : null)
const vatDetail = vat ? useVatDetailClassification('进项', () => invoice.value, () => props.vatSummary) : null
type Action = 'amend' | 'price' | 'received' | 'payment' | 'putPurchase' | 'vat'
const write = ref<Action | null>(null)
const checking = ref(false)
const supplier = computed(() => purchase.value?.supplier || payment.value?.party || invoice.value?.party || '')
const supplierName = computed(() => purchase.value?.supplier_name || payment.value?.party_name || invoice.value?.party_name || '')
const references = computed(() => (payment.value?.references || invoice.value?.allocations || [])
  .filter((row) => ['Purchase Invoice', 'Journal Entry'].includes(row.reference_doctype)))
const previousOrders = computed(() => [...new Set((purchase.value?.items || []).map((item) => item.purchase_order).filter((name): name is string => Boolean(name)))])
async function openForm(action: Action) {
  if (checking.value || !writeReady.value) return
  checking.value = true
  try {
    // 办事前现场核对：重新读取当前挂接行或收货单，读失败时留在详情重试。
    await Promise.all([doc.reload(), ...(action === 'received' && receipts ? [receipts.reload()] : [])])
    if (doc.error || !doc.doc || (action === 'received' && receipts?.error)) return
    write.value = action
  } finally {
    checking.value = false
  }
}
const externalReference = computed(() => payment.value?.reference_no || purchase.value?.bill_no || '')

function receivingLinks() {
  return [...new Set((purchase.value?.items || []).map((item) => item.purchase_receipt).filter(Boolean))]
}
const linkedReceipts = useScopedRead(() => receivingLinks().join(), () => isPurchase && receivingLinks().length
  ? usePurchaseReceipts('name', receivingLinks() as string[]) : undefined)
const subcontractReceipts = useScopedRead(() => order && purchase.value?.is_subcontracted ? props.name : '', () => order && purchase.value?.is_subcontracted
  ? usePurchaseReceipts('purchase_order', [props.name], 'Subcontracting Receipt') : undefined)
const receiptRows = computed(() => [...(receipts?.data || []),
  ...(linkedReceipts.value?.data || []).filter((row) => !receipts?.data?.some((known) => known.name === row.name)),
  ...(subcontractReceipts.value?.data || [])])
// 这张应付单的货退回去了、还没冲应付的：ERPNext 采购退货不会自己开借项凭证。
const receiptNames = computed(() => isPurchase ? [...new Set([...receivingLinks(), ...(receipts?.data || []).map((row) => row.name)])] : [])
const returns = useScopedRead(() => receiptNames.value.join(), () => receiptNames.value.length ? useList<{ name: string; posting_date: string; grand_total: number }>({
  doctype: 'Purchase Receipt', fields: ['name', 'posting_date', 'grand_total'], limit: 20,
  filters: { docstatus: 1, is_return: 1, per_billed: ['<', 100], return_against: ['in', receiptNames.value as string[]] },
  cacheKey: ['desktop-unbilled-returns', ...receiptNames.value as string[]],
}) : undefined)
function saved() {
  write.value = null
  emit('saved')
}
</script>

<template>
  <ReadBlock :reads="{ ...doc, data: doc.doc }" label="单据详情">
    <template v-if="doc.doc">
      <AmendPurchasePriceForm v-if="write === 'amend' || write === 'price'" :key="write" :name="name" :doctype="receiptDoc ? 'Purchase Receipt' : purchaseType"
        :pricing="write === 'price'" @close="write = null" @saved="saved" />
      <PurchaseReceivedForm v-else-if="write === 'received'" :name="name" :doctype="purchaseType" @close="write = null" @saved="saved" />
      <PaymentAllocationForm v-else-if="write === 'payment' && payment" :payment="payment" @close="write = null" @saved="saved" />
      <PurchaseLineForm v-else-if="write === 'putPurchase' && payment" :payment="payment" @close="write = null" @saved="saved" />
      <div v-else class="purchase-detail">
        <p v-if="sourceOrigin"><UiSourceTag :origin="sourceOrigin" /></p>
        <dl>
          <template v-if="opening"><dt>类型</dt><dd>{{ opening }}</dd></template>
          <dt>供应商</dt><dd><RouterLink v-if="supplier" :to="supplierLink(supplier)">{{ supplierName || supplier }}</RouterLink>
            <span v-else>{{ supplierName || '未填' }}</span></dd>
          <dt>{{ order ? '采购日期' : vat ? '开票日期' : '记账日期' }}</dt><dd>{{ purchase?.transaction_date || doc.doc.posting_date }}</dd>
          <template v-if="doc.doc.payer_entity"><dt>我方主体</dt><dd>{{ doc.doc.payer_entity }}</dd></template>
          <template v-if="purchase">
            <dt>合计</dt><dd>{{ order && purchaseOrderAmount(purchase) === null ? '金额未定' : fmtAmount(purchase.grand_total) }}</dd>
            <template v-if="!order && !receiptDoc"><dt>未付</dt><dd>{{ fmtAmount(purchase.outstanding_amount) }}</dd></template>
            <template v-if="receiptDoc"><dt>已开应付单</dt><dd>{{ fmtNumber(purchase.per_billed, 2) }}%</dd></template>
            <template v-else-if="receiving"><dt>收货进度</dt><dd>{{ fmtNumber(receivedPercent, 2) }}%</dd></template>
            <template v-if="purchase.schedule_date"><dt>预计到货</dt><dd>{{ purchase.schedule_date }}</dd></template>
            <template v-if="purchase.bill_date"><dt>开票日</dt><dd>{{ purchase.bill_date }}</dd></template>
          </template>
          <template v-if="payment">
            <dt>付款金额</dt><dd>{{ fmtAmount(payment.paid_amount) }}</dd>
            <dt>未分配</dt><dd>{{ fmtAmount(payment.unallocated_amount) }}</dd>
            <dt>付款方式</dt><dd>{{ payment.mode_of_payment || '未填' }}</dd>
          </template>
          <template v-if="invoice">
            <dt>票号</dt><dd>{{ invoice.invoice_no }}</dd>
            <dt>票种</dt><dd>{{ invoice.invoice_type || '未填' }}</dd>
            <dt>票的状态</dt><dd>{{ invoice.invoice_status || '未标' }}{{ invoice.is_return ? ' · 红字票' : '' }}</dd>
            <dt>挂接状态</dt><dd>{{ vatDetail?.classified.value?.matchLabel || '未挂接' }}</dd>
            <dt>业务标签</dt><dd>{{ sayVatBusinessClassification(invoice.bizhub_business_classification) || '未标' }}</dd>
            <template v-if="invoice.party_tax_id"><dt>供应商税号</dt><dd>{{ invoice.party_tax_id }}</dd></template>
            <dt>不含税金额</dt><dd>{{ fmtAmount(invoice.net_total) }}</dd>
            <dt>税额</dt><dd>{{ fmtAmount(invoice.tax_amount) }}</dd>
            <dt>价税合计</dt><dd>{{ fmtAmount(invoice.grand_total) }}</dd>
            <dt>已分配</dt><dd>{{ fmtAmount(invoice.allocated_total) }}</dd>
            <template v-if="invoice.allocated_before_cutover"><dt>起算日前已分</dt><dd>{{ fmtAmount(invoice.allocated_before_cutover) }}</dd></template>
            <dt>未分配</dt><dd>{{ fmtAmount(invoice.unallocated_amount) }}</dd>
          </template>
          <template v-if="externalReference"><dt>{{ payment ? '对方流水号' : '供应商单号' }}</dt><dd>{{ externalReference }}</dd></template>
          <template v-if="humanRemarks(doc.doc.remarks)"><dt>备注</dt><dd>{{ humanRemarks(doc.doc.remarks) }}</dd></template>
        </dl>

        <section v-if="purchase" class="purchase-detail-section">
          <h3>{{ opening ? '明细' : '货品明细' }}</h3>
          <ul>
            <li v-for="item in purchaseGoods(purchase)" :key="item.name">
              <template v-if="opening || amountOnly(item)">{{ item.item_name }} · {{ fmtAmount(item.amount) }}</template>
              <template v-else>
                {{ item.item_name }} · {{ sayRejected(item) ? `实收 ${fmtNumber(item.received_qty, 3)}` : fmtNumber(item.qty, 3) }} {{ sayUom(item.uom) }}
                <template v-if="sayRejected(item)"> · {{ sayRejected(item) }}</template>
                <template v-if="!order"> · 单价 {{ fmtAmount(item.rate) }}
                  · 小计 {{ fmtAmount(item.amount) }}</template>
              </template>
            </li>
          </ul>
        </section>
        <!-- 加工费、上年欠款没有收货这回事；真挂着收货单、订单的照样能点进去。 -->
        <ReadBlock v-if="receipts && (receiving || receiptRows.length || receivingLinks().length || previousOrders.length)" :reads="subcontractReceipts ? [receipts, subcontractReceipts] : receipts" label="收货单">
          <section class="purchase-detail-section">
            <h3>收货单</h3>
            <ul v-if="receiptRows.length || receivingLinks().length || previousOrders.length">
              <li v-for="receipt in receiptRows" :key="receipt.name">
                <NativeDocEditPanel view :doctype="subcontractReceipts?.data?.includes(receipt) ? 'Subcontracting Receipt' : 'Purchase Receipt'" :name="receipt.name" :label="receipt.posting_date + ' 收货'" @saved="receipts?.reload(); saved()" />
                <span v-for="line in receipt.items?.filter(sayRejected)" :key="line.name"> · {{ line.item_name }} 实收 {{ fmtNumber(line.received_qty, 3) }} {{ sayUom(line.uom || line.stock_uom) }}，{{ sayRejected(line) }}</span>
                <span v-if="humanRemarks(receipt.remarks)"> · {{ humanRemarks(receipt.remarks) }}</span>
                <LedgerDraftButton v-if="isPurchase" label="退货" :from="{ doctype: 'Purchase Receipt', name: receipt.name }" target="Purchase Receipt" :draft="{ return_against: receipt.name }" />
              </li>
              <li v-for="reference in receivingLinks().filter((name) => !receiptRows.some((row) => row.name === name))" :key="reference">
                <NativeDocEditPanel v-if="reference" view doctype="Purchase Receipt" :name="reference" label="查看关联收货单" @saved="saved" />
                <LedgerDraftButton v-if="isPurchase && reference" label="退货" :from="{ doctype: 'Purchase Receipt', name: reference }" target="Purchase Receipt" :draft="{ return_against: reference }" />
              </li>
              <li v-for="reference in previousOrders" :key="reference">
                <NativeDocEditPanel view doctype="Purchase Order" :name="reference" label="查看关联采购订单" @saved="saved" />
              </li>
            </ul>
            <p v-else>暂无收货单。</p>
            <ul v-if="returns?.data?.length">
              <li v-for="row in returns.data" :key="row.name">{{ row.posting_date }} 退货 {{ fmtAmount(Math.abs(row.grand_total)) }}，还没冲应付
                <LedgerDraftButton label="冲应付" :from="{ doctype: 'Purchase Receipt', name: row.name }" target="Purchase Invoice" :draft="{ 'items.purchase_receipt': row.name }" /></li>
            </ul>
          </section>
        </ReadBlock>
        <ReadBlock v-if="relatedVat" :reads="relatedVat" label="采购已挂发票">
          <section class="purchase-detail-section">
            <h3>当前进项发票</h3>
            <ul v-if="relatedVat.data?.length">
              <li v-for="row in relatedVat.data" :key="row.name">
                <RouterLink :to="{ path: '/procurement/invoices', query: { year: row.posting_date.slice(0, 4), sel: row.name } }">
                  {{ row.posting_date }} · {{ row.invoice_no }}
                </RouterLink>
                · 分到本单 {{ fmtAmount(purchaseAllocationTotal(row.allocations, name)) }}
              </li>
            </ul>
            <p v-else>暂无发票挂接。</p>
          </section>
        </ReadBlock>
        <ReadBlock v-if="relatedPayments" :reads="relatedPayments" label="采购已挂付款">
          <section class="purchase-detail-section">
            <h3>当前付款</h3>
            <ul v-if="relatedPayments.data?.length">
              <li v-for="row in relatedPayments.data" :key="row.name">
                <RouterLink :to="{ path: '/procurement', query: { section: 'payments', year: row.posting_date.slice(0, 4), sel: `Payment Entry:${row.name}` } }">
                  {{ row.posting_date }} · 付款 {{ fmtAmount(row.paid_amount) }}
                </RouterLink>
                · 分到本单 {{ fmtAmount(purchaseAllocationTotal(row.references, name)) }}
              </li>
            </ul>
            <p v-else>暂无付款挂接。</p>
          </section>
        </ReadBlock>
        <section v-if="pay || vat" class="purchase-detail-section">
          <h3>挂到的采购应付单</h3>
          <ProcurementAllocationsDetail v-if="references.length" :allocations="references" />
          <p v-else>还没挂到采购应付单。</p>
        </section>
        <ErpnextOriginals :doctype="doctype" :name="name" view="procurement" :files="files" />
        <p v-if="checking" role="status">正在核对单据…</p>
        <div v-if="writeReady" class="purchase-actions">
          <template v-if="purchase && !purchase.is_return && !receiptDoc">
            <Button v-if="!opening" variant="outline" size="md" :disabled="checking" @click="openForm('amend')">{{ bookedAsPair(doc.doc) ? '改单价或日期' : '改单价、数量或日期' }}</Button>
            <Button v-if="order" variant="outline" size="md" :disabled="checking" @click="openForm('price')">订单定价</Button>
            <template v-for="receipt in receipts?.data || []" :key="receipt.name">
              <NativeDocEditPanel doctype="Purchase Receipt" :name="receipt.name" label="改收货单" @saved="receipts?.reload(); saved()" />
            </template>
            <Button v-if="receiving && !receiptRows.length && !receivingLinks().length && !previousOrders.length" variant="outline" size="md" :disabled="checking || !receipts?.data || !!receipts.error" @click="openForm('received')">登记收货</Button>
          </template>
          <Button v-if="purchase && receiptDoc && !purchase.is_return && purchase.status !== 'Closed' && Number(purchase.per_billed || 0) < 100" variant="outline" size="md"
            :disabled="checking" @click="openForm('price')">开应付单</Button>
          <LedgerDraftButton v-if="purchase && receiptDoc && !purchase.is_return && purchase.status !== 'Return Issued'" label="退货" :from="{ doctype, name }"
            :target="doctype" :draft="{ return_against: name }" />
          <template v-if="payment">
            <Button variant="outline" size="md" :disabled="checking" @click="openForm('payment')">改挂或撤挂</Button>
            <Button v-if="payment.unallocated_amount > 0" variant="outline" size="md" :disabled="checking" @click="openForm('putPurchase')">补采购并挂上</Button>
          </template>
          <NativeDocEditPanel :doctype="doctype" :name="name" @saved="doc.reload(); vatDetail?.reloadAux(); saved()" />
        </div>
      </div>
    </template>
  </ReadBlock>
</template>

<style>
/* 详情自己带样式：电脑抽屉、手机卡片、单据卡都直接用这一份，不靠外面的流水页把样式捎进来。 */
.purchase-detail { display: grid; gap: var(--ds-space-4); min-width: 0; overflow-wrap: anywhere; font-size: var(--ds-fs-caption); }
.purchase-detail a { color: var(--ds-link); }
.purchase-detail h3, .purchase-detail p, .purchase-detail ul { margin: 0; }
.purchase-detail h3 { color: var(--ds-muted); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.purchase-detail dl { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-4); margin: 0; }
.purchase-detail dt { color: var(--ds-muted); }
.purchase-detail dd { margin: 0; font-variant-numeric: tabular-nums; }
.purchase-detail-section { display: grid; gap: var(--ds-space-2); }
.purchase-detail-section ul { display: grid; gap: var(--ds-space-1); padding: 0; list-style: none; }
.purchase-detail-section li { padding: var(--ds-space-1) 0; border-bottom: 1px solid var(--ds-line); font-variant-numeric: tabular-nums; }
.purchase-detail .purchase-actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); }
</style>
