<script setup lang="ts">
// 手机扫码办事（第四期 4.1，所有者 12-18 拍板题 3A）：查状态、移库、报工、质检，全屏大按钮一步一步走。
// 企业开了扫码直提、本人在账本有这类单的提交权，大字核对后直提；否则存草稿，可交仓管或主管（不推所有者）。
// 报工、质检默认不出，老板在“定制 → 插件 → 车间报工、质检”打开才有（做买卖的公司用不着）。取码四条路见 useBarcodeScanner；企业码（绑定站点用）和业务码分开，企业码不拿去查账。
// 页面的数：查状态读视图目录 entry.workbench 登记的“可用批次”报表（后端转一手），写单全走 /api/entry/scan/* 的预览→执行→回读。
import { Badge, Button, Checkbox, Select, TabButtons, TextInput, TimePicker } from 'frappe-ui'
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, nextTick, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Camera, ClipboardCheck, PackageSearch, ScanLine, Truck, Wrench } from '@lucide/vue'
import MobilePage from '@/components/mobile/MobilePage.vue'
import MobilePageHead from '@/components/mobile/MobilePageHead.vue'
import MobileSection from '@/components/mobile/MobileSection.vue'
import MobileRow from '@/components/mobile/MobileRow.vue'
import { tagTheme } from '@/components/ui/tagMeaning'
import UiFold from '@/components/ui/UiFold.vue'
import UiLinkPicker from '@/components/ui/UiLinkPicker.vue'
import {
  entryError, getScanBoot, scanApply, scanLookup, scanPreview,
  type ScanBoot, type ScanLookup, type ScanResult, type ScanSceneKey,
} from '@/api'
import { isEnterpriseCode, useBarcodeScanner } from '@/composables/useBarcodeScanner'
import { discardStockDraft, entryTitle, entryMeta, useStockEntries, type StockEntry } from '@/erpnext/consumables'
import { closedPages } from '@/erpnext/session'
import { sayUom } from '@/utils/salesDisplay'
import { isEntryOnlyAccount } from '@/stores/auth'

type Action = 'status' | ScanSceneKey
const router = useRouter()
const boot = shallowRef<ScanBoot | null>(null)
const bootError = ref('')
const action = ref<Action | ''>('')
const problem = ref('')
const busy = ref(false)
const manual = ref('')
const manualInput = ref<InstanceType<typeof TextInput> | null>(null)
const photo = ref<HTMLInputElement | null>(null)
const found = shallowRef<ScanLookup | null>(null)
const preview = shallowRef<Record<string, any> | null>(null)
const result = shallowRef<ScanResult | null>(null)
const requestId = ref('')
const assignTo = ref('')

const production = computed(() => !closedPages.value.has('entry.shopfloor'))
const sceneOf = (key: ScanSceneKey) => boot.value?.scenes.find(scene => scene.key === key)
const actions = computed(() => [
  { key: 'status' as const, label: '查状态', icon: PackageSearch, show: true },
  { key: 'transfer' as const, label: '移库', icon: Truck, show: Boolean(sceneOf('transfer')?.can_create) },
  { key: 'job_card' as const, label: '报工', icon: Wrench, show: production.value && Boolean(sceneOf('job_card')?.can_create) },
  { key: 'quality' as const, label: '质检', icon: ClipboardCheck, show: production.value && Boolean(sceneOf('quality')?.can_create) },
].filter(item => item.show))
const title = computed(() => actions.value.find(item => item.key === action.value)?.label || '扫一扫')
// 直提两样都要：企业开了扫码直提、本人对这类单有提交权（后端提交前还会再问一次账本）。
const canDirect = computed(() => action.value !== 'status' && action.value !== '' && Boolean(boot.value?.direct_submit && sceneOf(action.value)?.can_submit))

// —— 各动作的表 ——
const transfer = reactive({ item_code: '', item_name: '', batch_no: '', uom: '', source: '', target: '', qty: '' })
const job = reactive({ job_card: '', operation: '', employee: '', employee_name: '', from_time: '', to_time: '', completed_qty: '', loss_qty: '', finish: false })
const quality = reactive({ reference_type: '', reference_name: '', item_code: '', batch_no: '', sample_size: '1', status: 'Accepted', remarks: '' })
const readings = ref<{ specification: string; value: string; status: string }[]>([])
const stock = computed(() => found.value?.stock || [])
const num = (value: unknown) => Number(value || 0).toLocaleString('zh-CN', { maximumFractionDigits: 3 })

function nowLocal(offsetMinutes = 0) {
  const at = new Date(Date.now() + offsetMinutes * 60000)
  return new Date(at.getTime() - at.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

function newRequest() { requestId.value = crypto.randomUUID ? crypto.randomUUID() : boot.value?.request_id || '' }

function resetForms() {
  Object.assign(transfer, { item_code: '', item_name: '', batch_no: '', uom: '', source: '', target: '', qty: '' })
  Object.assign(job, { job_card: '', operation: '', from_time: nowLocal(-60), to_time: nowLocal(), completed_qty: '', loss_qty: '', finish: false })
  Object.assign(quality, { reference_type: '', reference_name: '', item_code: '', batch_no: '', sample_size: '1', status: 'Accepted', remarks: '' })
  if (boot.value?.employee) Object.assign(job, { employee: boot.value.employee.name, employee_name: boot.value.employee.employee_name || '' })
  readings.value = []
  found.value = null
  preview.value = null
  problem.value = ''
}

const { drafts, recent, problem: historyError, readFailed, refresh, start, pending, recheck } = useStockEntries('page:scan:', ['Material Transfer'])
const selected = shallowRef<StockEntry>()
async function transfers() {
  if (!boot.value || action.value !== 'transfer' || !canDirect.value) return
  const { user, company } = boot.value
  if (!pending.value) return refresh(user, company)
  const doc = await recheck(user, company)
  if (!doc || action.value !== 'transfer') return
  if (doc.docstatus === 1) {
    resetForms()
    selected.value = undefined
    result.value = { status: 'recorded', doctype: doc.doctype, name: doc.name, docstatus: 1 }
  } else if (!selected.value) problem.value = '草稿还未登记，请点“继续核对”。'
}
async function discard(row: StockEntry) {
  const account = boot.value
  if (!account || busy.value) return
  busy.value = true
  try {
    if (!await discardStockDraft(row, account.user, account.company, () => boot.value === account && action.value === 'transfer')) return
    if (pending.value?.name === row.name) pending.value = undefined
    if (selected.value?.name === row.name) {
      selected.value = undefined
      clearPreview()
    }
    problem.value = ''
  } catch {
    problem.value = '未能确认草稿是否已丢弃，请重新核对我的移库。'
  } finally {
    await transfers()
    busy.value = false
  }
}
async function resume(row: StockEntry) {
  const item = row.items[0]!
  Object.assign(transfer, { item_code: item.item_code, item_name: item.item_name, batch_no: item.batch_no || '',
    source: item.s_warehouse, target: item.t_warehouse, qty: String(item.qty), uom: sayUom(item.uom) })
  await nextTick()
  selected.value = row
  await check()
}

function choose(key: Action) {
  action.value = key
  result.value = null
  resetForms()
  selected.value = undefined
  newRequest()
  void transfers()
  void nextTick(() => manualInput.value?.focus())
}

// —— 取码：认出来按当前动作填到该填的格子 ——
// 读码时只读，不能禁用失焦，否则输入框的 change 会把刚清掉的码填回去。
async function enterCode() {
  if (busy.value) return
  await onCode(manual.value)
  await nextTick()
  manualInput.value?.focus()
}
async function onCode(raw: string) {
  const code = raw.trim()
  manual.value = ''
  if (!code) return
  if (isEnterpriseCode(code)) {
    problem.value = '这是企业绑定码，请回手机首页绑定企业；这里只扫货品、批次、仓库和单据上的码'
    return
  }
  problem.value = ''
  busy.value = true
  try {
    const hit = await scanLookup(code)
    preview.value = null
    if (action.value === 'status' || action.value === '') {
      found.value = hit
    } else if (action.value === 'transfer') {
      if (hit.kind === 'warehouse') {
        if (!transfer.source) transfer.source = hit.warehouse || ''
        else transfer.target = hit.warehouse || ''
      } else if (hit.item_code) {
        found.value = hit
        Object.assign(transfer, { item_code: hit.item_code, item_name: hit.item_name || '', batch_no: hit.batch_no || '', uom: sayUom(hit.uom) })
        if (hit.has_batch_no && !hit.batch_no) problem.value = '这件货按批次管，请扫批次码'
        const rows = hit.stock || []
        if (rows.length === 1 && rows[0]) transfer.source = rows[0].warehouse
      } else problem.value = '移库请扫货品、批次或仓库的码'
    } else if (action.value === 'job_card') {
      if (hit.kind === 'document' && hit.doctype === 'Job Card') pickJobCard(hit.name || '', hit.operation || '')
      else if (hit.kind === 'document' && hit.doctype === 'Work Order') {
        found.value = hit
        const cards = hit.job_cards || []
        if (cards.length === 1 && cards[0]) pickJobCard(cards[0].name, cards[0].operation)
        else if (!cards.length) problem.value = '这张工单还没有工序卡，请在电脑端从工单生成'
      } else problem.value = '报工请扫工单或工序卡上的码'
    } else if (action.value === 'quality') {
      if (hit.kind === 'document' && hit.doctype && hit.doctype !== 'Work Order') {
        Object.assign(quality, { reference_type: hit.doctype, reference_name: hit.name || '' })
        if (hit.doctype === 'Job Card' && hit.production_item) quality.item_code = hit.production_item
      } else if (hit.item_code) Object.assign(quality, { item_code: hit.item_code, batch_no: hit.batch_no || quality.batch_no })
      else problem.value = '质检请扫收货单、发货单、库存单、工序卡，或货品、批次的码'
    }
  } catch (error) {
    problem.value = entryError(error).message
  } finally {
    busy.value = false
  }
}
const scanner = useBarcodeScanner(text => { void onCode(text) })

function pickJobCard(name: string, operation: string) {
  Object.assign(job, { job_card: name, operation })
}

async function onPhoto(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (file) await scanner.decodeImage(file)
}

// —— 核对：后端预览，出大字核对条 ——
const ready = computed(() => {
  if (action.value === 'transfer') return Boolean(transfer.item_code && transfer.source && transfer.target && Number(transfer.qty) > 0)
  if (action.value === 'job_card') return Boolean(job.job_card && job.employee && job.from_time.length === 16 && job.to_time.length === 16)
  if (action.value === 'quality') return Boolean(quality.reference_type && quality.reference_name && quality.item_code && Number(quality.sample_size) > 0)
  return false
})
const apiAction = computed(() => (action.value === 'job_card' ? 'job-card' : action.value) as 'transfer' | 'job-card' | 'quality')
function payload(): Record<string, unknown> {
  if (action.value === 'transfer') {
    const { item_name: _name, uom: _uom, ...rest } = transfer
    return rest
  }
  if (action.value === 'job_card') {
    const { operation: _op, employee_name: _who, ...rest } = job
    return { ...rest, completed_qty: rest.completed_qty || '0', loss_qty: rest.loss_qty || '0' }
  }
  return { ...quality, readings: readings.value.filter(row => row.value) }
}

async function check() {
  problem.value = ''
  busy.value = true
  try {
    if (action.value === 'transfer' && pending.value && selected.value?.name !== pending.value.name) return await transfers()
    preview.value = await scanPreview(apiAction.value, payload())
    if (action.value === 'quality' && !readings.value.length) {
      readings.value = (preview.value.parameters || []).map((row: { specification: string }) => ({ specification: row.specification, value: '', status: 'Accepted' }))
    }
  } catch (error) {
    problem.value = entryError(error).message
  } finally {
    busy.value = false
  }
}

function clearPreview() { preview.value = null }

async function confirm() {
  const view = preview.value
  if (!view || busy.value || !boot.value) return
  problem.value = ''
  busy.value = true
  result.value = null
  const mode = apiAction.value
  const data = { ...payload(), request_id: requestId.value, expected_preview_hash: view.preview_hash,
    submit: canDirect.value, assign_to: canDirect.value ? '' : assignTo.value }
  try {
    if (mode === 'transfer' && data.submit) {
      // 扫码后台按原单来源号认回草稿，并复核提交权和余量；不能绕过扫码预览直接交账本。
      if (selected.value) {
        pending.value = selected.value
        data.request_id = selected.value.bizhub_source_key.split(':')[2] || ''
        await transfers()
        if (!pending.value || readFailed.value) return
      } else if (pending.value) return await transfers()
      else await start(boot.value.user, boot.value.company, 'Material Transfer', {
        item_code: view.item_code, qty: Number(view.qty), s_warehouse: view.source, t_warehouse: view.target, batch_no: view.batch_no,
      }, async () => {
        if (view !== preview.value) return
        const draft = await scanApply('transfer', { ...data, submit: false })
        if (draft.doctype === 'Stock Entry' && draft.docstatus === 0) {
          pending.value = { name: draft.name, bizhub_source_key: draft.source_key || '' }
        } else if (draft.docstatus === 1) result.value = draft
      })
      if (pending.value && data.request_id && view === preview.value) {
        const done = await scanApply('transfer', data)
        if (done.name !== pending.value.name) throw new Error('请重新核对移库单。')
        result.value = done
      }
      if (!result.value) return
      if (result.value.docstatus === 1) {
        pending.value = undefined
        resetForms()
      }
    } else result.value = await scanApply(mode, data)
    clearPreview()
    selected.value = undefined
    newRequest()
  } catch (error) {
    const reason = entryError(error)
    if (mode === 'transfer' && data.submit) {
      problem.value = /[一-龥]/.test(reason.message) ? reason.message : '请先核对我的移库，没交完的可点“继续核对”。'
      clearPreview()
      selected.value = undefined
      newRequest()
    } else {
      problem.value = reason.message
      if (reason.current) clearPreview()
    }
  } finally {
    if (mode === 'transfer' && data.submit && !historyError.value) await transfers()
    busy.value = false
  }
}
const confirmLine = computed(() => {
  const view = preview.value
  if (!view) return ''
  if (action.value === 'transfer') return `从 ${view.source} 移到 ${view.target}：${view.item_name || view.item_code}${view.batch_no ? ` · 批次 ${view.batch_no}` : ''} · ${view.qty} ${view.uom || ''}`
  if (action.value === 'job_card') return `${view.operation} · ${view.log.from_time.slice(5, 16)} 至 ${view.log.to_time.slice(11, 16)} · 完成 ${view.log.completed_qty}${Number(view.loss_qty) ? ` · 损耗 ${view.loss_qty}` : ''}${view.finish ? ' · 本工序做完' : ''}`
  return `${view.item_name || view.item_code}${view.batch_no ? ` · 批次 ${view.batch_no}` : ''} · 抽 ${view.sample_size} · ${view.status === 'Rejected' ? '不合格' : '合格'}`
})
const resultLine = computed(() => {
  const done = result.value
  if (!done) return ''
  const word = done.status === 'recorded' ? '已提交' : done.status === 'logged' ? '已记上' : done.status === 'needs_review' ? '已交，请在电脑端核对' : '已存草稿'
  return `${word}：${done.name}${done.assigned_to ? `，已交 ${boot.value?.supervisors.find(row => row.user === done.assigned_to)?.name || done.assigned_to}` : ''}${done.reason ? `（${done.reason}）` : ''}`
})

watch(() => [transfer.batch_no, transfer.item_code, transfer.source, transfer.target, transfer.qty, job.job_card, job.employee, job.from_time, job.to_time,
  job.completed_qty, job.loss_qty, job.finish, quality.reference_name, quality.item_code, quality.status, quality.sample_size], () => { preview.value = null; selected.value = undefined })

async function loadBoot() {
  bootError.value = ''
  try {
    boot.value = await getScanBoot()
    newRequest()
  } catch (error) {
    bootError.value = entryError(error).message
  }
}
onMounted(loadBoot)
</script>

<template>
  <MobilePage class="m-scan">
    <MobilePageHead :title="title" back @back="action ? (action = '', scanner.stop()) : router.push(isEntryOnlyAccount() ? '/mobile/entry' : '/mobile')" />
    <p v-if="bootError" class="m-scan__error" role="alert">{{ bootError }} <Button variant="ghost" size="xs" @click="loadBoot">再读一次</Button></p>

    <div v-else-if="boot && !action" class="m-scan__actions">
      <button v-for="item in actions" :key="item.key" type="button" class="m-scan__big" @click="choose(item.key)">
        <component :is="item.icon" :size="28" aria-hidden="true" /><span>{{ item.label }}</span>
      </button>
    </div>

    <template v-else-if="boot">
      <MobileSection v-if="action === 'transfer' && canDirect && (historyError || drafts.length || recent.length)" class="m-scan__history" label="我的移库">
        <p v-if="historyError" class="m-scan__retry" role="alert">
          {{ historyError }}
          <Button v-if="readFailed" variant="outline" size="md" :disabled="busy" @click="transfers">重新核对</Button>
        </p>
        <template v-if="drafts.length">
          <h3>没交完的 <Badge :theme="tagTheme.notice">{{ drafts.length }}</Badge></h3>
          <MobileRow v-for="row in drafts" :key="row.name" wrap :title="entryTitle(row)" :sub="entryMeta(row)">
            <template #below>
              <span class="m-scan__draft-actions">
                <Button variant="outline" size="md" :disabled="busy" @click="discard(row)">丢弃</Button>
                <Button variant="subtle" size="md" :disabled="busy" @click="resume(row)">继续核对</Button>
              </span>
            </template>
          </MobileRow>
        </template>
        <template v-if="recent.length">
          <h3>今天已登记 <Badge :theme="tagTheme.done">{{ recent.length }}</Badge></h3>
          <MobileRow v-for="row in recent.slice(0, 3)" :key="row.name" wrap :title="entryTitle(row)" :sub="entryMeta(row)" />
          <UiFold v-if="recent.length > 3" :title="`查看全部 ${recent.length} 条`">
            <MobileRow v-for="row in recent.slice(3)" :key="row.name" wrap :title="entryTitle(row)" :sub="entryMeta(row)" />
          </UiFold>
        </template>
      </MobileSection>
      <!-- 取码：摄像头（自带识别或 jsQR）、拍照识别、扫码枪或手输 -->
      <section class="m-scan__reader">
        <video v-show="scanner.live.value" :ref="el => { scanner.video.value = el as HTMLVideoElement | null }" class="m-scan__video" muted playsinline />
        <div class="m-scan__tools">
          <Button v-if="!scanner.live.value" variant="outline" size="md" class="m-scan__tool" @click="scanner.start()" :icon-left="ScanLine">开摄像头</Button>
          <Button v-else variant="outline" size="md" class="m-scan__tool" @click="scanner.stop()">关摄像头</Button>
          <Button variant="outline" size="md" class="m-scan__tool" @click="photo?.click()" :icon-left="Camera">拍照识别</Button>
        </div>
        <input ref="photo" type="file" accept="image/*" capture="environment" hidden @change="onPhoto" />
        <label class="m-scan__field">扫码枪或手输，回车查
          <TextInput size="lg" variant="outline" ref="manualInput" v-model="manual" enterkeyhint="search" autocomplete="off" :readonly="busy" @keydown.enter.prevent="enterCode" />
        </label>
        <p v-if="scanner.problem.value" class="m-scan__mute" role="status">{{ scanner.problem.value }}</p>
      </section>
      <p v-if="problem" class="m-scan__error" role="alert">{{ problem }}</p>

      <!-- 查状态 -->
      <MobileSection v-if="action === 'status' && found" :label="found.item_name || found.warehouse || found.name || found.code"
        :aside="found.batch_no ? `批次 ${found.batch_no}` : found.doctype || ''">
        <template v-if="found.stock">
          <MobileRow v-for="row in found.stock" :key="row.warehouse" :title="row.warehouse" :right="`${num(row.qty)} ${sayUom(found.uom)}`" />
          <p v-if="!found.stock.length" class="m-scan__mute">各仓都没有现货</p>
        </template>
        <MobileRow v-else-if="found.kind === 'document'" :title="`${found.doctype} ${found.name}`" :sub="found.operation || found.production_item || ''" :right="String(found.status || '')" />
        <MobileRow v-else-if="found.kind === 'warehouse'" title="仓库" :right="found.warehouse" />
      </MobileSection>

      <!-- 移库 -->
      <MobileSection v-if="action === 'transfer'" label="移库">
        <MobileRow title="货品" :right="transfer.item_name || transfer.item_code || '先扫货品或批次'" :sub="transfer.batch_no ? `批次 ${transfer.batch_no}` : ''" />
        <div v-if="stock.length > 1" class="m-scan__chips">
          <button v-for="row in stock" :key="row.warehouse" type="button" class="m-scan__chip" :class="{ 'm-scan__chip--on': transfer.source === row.warehouse }" @click="transfer.source = row.warehouse">
            {{ row.warehouse }} · {{ num(row.qty) }}
          </button>
        </div>
        <div class="m-scan__field">来源仓<UiLinkPicker v-model="transfer.source" doctype="Warehouse" :company="boot.company" :label="transfer.source" aria-label="来源仓" placeholder="扫仓库码或搜仓库" /></div>
        <div class="m-scan__field">目的仓<UiLinkPicker v-model="transfer.target" doctype="Warehouse" :company="boot.company" :label="transfer.target" aria-label="目的仓" placeholder="扫仓库码或搜仓库" /></div>
        <label class="m-scan__field">数量{{ transfer.uom ? `（${transfer.uom}）` : '' }}<TextInput size="lg" variant="outline" v-model="transfer.qty" inputmode="decimal" /></label>
      </MobileSection>

      <!-- 报工 -->
      <MobileSection v-if="action === 'job_card'" label="报工">
        <MobileRow title="工序卡" :right="job.job_card ? `${job.operation} · ${job.job_card}` : '先扫工单或工序卡'" />
        <div v-if="found?.job_cards && found.job_cards.length > 1" class="m-scan__chips">
          <button v-for="card in found.job_cards" :key="card.name" type="button" class="m-scan__chip" :class="{ 'm-scan__chip--on': job.job_card === card.name }" @click="pickJobCard(card.name, card.operation)">
            {{ card.operation }} · {{ num(card.total_completed_qty) }}/{{ num(card.for_quantity) }}
          </button>
        </div>
        <div class="m-scan__field">人员<UiLinkPicker v-model="job.employee" doctype="Employee" :label="job.employee_name" aria-label="人员" :placeholder="boot?.employee ? '搜员工' : '没有您？请老板在员工档案填您的账号'" @picked="job.employee_name = $event.label || ''" /></div>
        <div v-for="(label, key) in { from_time: '开始', to_time: '结束' }" :key="key" class="m-scan__field">
          <label :for="key">{{ label }}时间</label>
          <div class="m-scan__pair m-scan__time">
            <UiDateField :aria-label="label + '日期'" :model-value="job[key].split('T')[0]" @update:model-value="job[key] = $event + 'T' + (job[key].split('T')[1] || '')" />
            <TimePicker size="lg" variant="outline" :id="key" placeholder="选时间" :model-value="job[key].split('T')[1]" @update:model-value="job[key] = job[key].split('T')[0] + 'T' + $event.slice(0, 5)" />
          </div>
        </div>
        <div class="m-scan__pair">
          <label class="m-scan__field">完成数<TextInput size="lg" variant="outline" v-model="job.completed_qty" inputmode="decimal" /></label>
          <label class="m-scan__field">损耗数<TextInput size="lg" variant="outline" v-model="job.loss_qty" inputmode="decimal" /></label>
        </div>
        <Checkbox v-model="job.finish" size="md" class="m-scan__check" label="这道工序做完了" />
      </MobileSection>

      <!-- 质检 -->
      <MobileSection v-if="action === 'quality'" label="质检">
        <MobileRow title="参考单" :right="quality.reference_name ? `${quality.reference_type} ${quality.reference_name}` : '先扫收货单、库存单或工序卡'" />
        <div class="m-scan__field">货品<UiLinkPicker v-model="quality.item_code" doctype="Item" :label="quality.item_code" aria-label="货品" placeholder="扫货品码或搜货品" /></div>
        <label class="m-scan__field">批次<TextInput size="lg" variant="outline" v-model="quality.batch_no" /></label>
        <label class="m-scan__field">抽样数<TextInput size="lg" variant="outline" v-model="quality.sample_size" inputmode="decimal" /></label>
        <TabButtons v-model="quality.status" aria-label="判定" :options="[{ label: '合格', value: 'Accepted' }, { label: '不合格', value: 'Rejected' }]" />
        <label v-for="row in readings" :key="row.specification" class="m-scan__field">{{ row.specification }}<TextInput size="lg" variant="outline" v-model="row.value" /></label>
        <label class="m-scan__field">备注<TextInput size="lg" variant="outline" v-model="quality.remarks" maxlength="500" /></label>
      </MobileSection>

      <!-- 大字核对条：人点确认才交 -->
      <section v-if="preview" class="m-scan__confirm" aria-live="polite">
        <p class="m-scan__confirm-line">{{ confirmLine }}</p>
        <p v-if="preview.impact" class="m-scan__mute">{{ preview.impact }}</p>
        <p v-if="preview.already" class="m-scan__mute">这一条已经记过，确认只会认回原来那条</p>
        <p v-for="text in preview.blockers" :key="text" class="m-scan__error" role="alert">{{ text }}</p>
        <label v-if="!canDirect && boot.supervisors.length" class="m-scan__field">交给谁（可不选）
          <Select v-model="assignTo" size="lg" variant="outline" placeholder="先不交" empty-text="没有可选的人" :options="[{ value: '', label: '先不交' }, ...boot.supervisors.map(row => ({ value: row.user, label: row.name }))]" />
        </label>
        <p class="m-scan__mute">{{ canDirect ? '你有提交权，确认后直接提交' : '确认后存成草稿，由有提交权的人提交' }}</p>
      </section>
      <p v-if="resultLine" class="m-scan__done" role="status">{{ resultLine }}</p>

      <div v-if="action !== 'status'" class="m-scan__dock">
        <Button v-if="!preview" variant="solid" size="md" class="m-scan__go" :disabled="busy || !ready" @click="check">{{ busy ? '正在核对…' : '核对' }}</Button>
        <Button v-else variant="solid" size="md" class="m-scan__go" :disabled="busy || preview.blockers?.length" @click="confirm">
          {{ busy ? '正在办理…' : canDirect ? '确认提交' : '存草稿' }}
        </Button>
      </div>
    </template>
    <p v-else class="m-scan__mute">正在读取…</p>
  </MobilePage>
</template>

<style scoped>
.m-scan { display: grid; align-content: start; gap: 12px; padding: 0 16px var(--m-tail); }
.m-scan__history { min-width: 0; overflow-wrap: anywhere; }
.m-scan__history h3 { display: flex; align-items: center; gap: var(--ds-space-2); margin: var(--ds-space-3) 0 0; font-weight: var(--ds-weight-medium); }
.m-scan__history :deep(.m-row__title--wrap > span:last-child), .m-scan__history :deep(.m-row__sub--wrap) { display: block; overflow: visible; }
.m-scan__history :deep(summary), .m-scan__history button { min-height: 44px; }
.m-scan__draft-actions, .m-scan__retry { display: flex; align-items: center; justify-content: flex-end; gap: var(--ds-space-3); margin-top: var(--ds-space-2); }
.m-scan__retry { margin-bottom: var(--ds-space-2); font-size: var(--ds-fs-caption); }
.m-scan__retry button { flex: none; }
.m-scan__actions { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.m-scan__big { display: grid; justify-items: center; align-content: center; gap: 8px; min-height: 120px; border: 0; border-radius: 18px; background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: 20px; font-weight: var(--ds-weight-medium); }
.m-scan__big:active { background: var(--ds-selected); }
.m-scan__reader { display: grid; gap: 10px; padding: 14px; border-radius: 18px; background: var(--ds-card); }
.m-scan__video { width: 100%; max-height: 40vh; border-radius: 12px; background: #000; object-fit: cover; }
.m-scan__tools { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.m-scan__tool { min-height: 48px; }
.m-scan__field { display: grid; gap: 4px; padding: 6px 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-scan :deep(input[data-slot='control']:not([type=checkbox])), .m-scan__field :deep([data-slot='trigger']), .m-scan__pair :deep(.ui-date) { min-height: 44px; font-size: 16px; }
.m-scan :deep(.entry-picker [data-slot='trigger']) { min-height: 44px; border-radius: var(--ds-radius); }
.m-scan :deep(.entry-picker [data-slot='input']) { font-size: 16px; }
.m-scan__pair { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.m-scan__check { display: flex; align-items: center; gap: 8px; min-height: 44px; color: var(--ds-text); font-size: var(--ds-fs-body); }
.m-scan__time { display: flex; flex-wrap: wrap; }
.m-scan__time > :first-child { flex: 1 1 202px; }
.m-scan__time > :last-child { flex: 1 1 104px; min-width: 0; }
.m-scan__chips { display: flex; flex-wrap: wrap; gap: 8px; padding: 6px 0; }
.m-scan__chip { min-height: 44px; padding: 0 14px; border: 1px solid var(--ds-line-strong); border-radius: 22px; background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); }
.m-scan__chip--on { border-color: var(--ds-text); background: var(--ds-selected); font-weight: var(--ds-weight-medium); }
.m-scan__confirm { display: grid; gap: 8px; padding: 16px; border: 2px solid var(--ds-text); border-radius: 18px; background: var(--ds-card); }
.m-scan__confirm-line { margin: 0; color: var(--ds-text); font-size: 22px; font-weight: var(--ds-weight-strong); line-height: 1.4; overflow-wrap: anywhere; }
.m-scan__done { margin: 0; padding: 12px 14px; border-radius: 14px; background: var(--ds-success-bg); color: var(--ds-text); font-size: var(--ds-fs-body); }
.m-scan__mute { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-scan__error { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.m-scan__dock { position: sticky; bottom: 0; padding: 8px 0 var(--m-clear); background: linear-gradient(transparent, var(--ds-bg) 30%); }
.m-scan__go { width: 100%; min-height: 56px; font-size: 18px; }
</style>
