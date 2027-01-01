<script setup lang="ts">
import UiFold from '@/components/ui/UiFold.vue'
import { tagTheme } from '@/components/ui/tagMeaning'
import UiDateField from '@/components/ui/UiDateField.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { erpnextBoot } from '@/erpnext/session'
import { computed, onMounted, onScopeDispose, ref } from 'vue'
import { Badge, Button, ErrorMessage, Select, Textarea, TextInput, useCall, useList } from 'frappe-ui'
import { sayUom } from '@/utils/salesDisplay'
import { siteToday as today, useDocumentSubmit } from '@/erpnext/documents'
import { refusalText } from '@/erpnext/write/gate'
import { useFormGuard } from '@/utils/formGuard'
import { discardStockDraft, entryMeta, entryTitle, useStockEntries, type StockDocument, type StockEntry, type EntryType, type Item, type Warehouse } from '@/erpnext/consumables'

const props = defineProps<{
  warehouse: string
  targets: (Warehouse & { label: string })[]
  items: Item[]
  typeNames: string[]
}>()
const emit = defineEmits<{ submitted: [] }>()

const date = ref(today())
const type = ref(props.typeNames[0] || '')
const itemCode = ref('')
const search = ref('')
const quantity = ref('')
const target = ref('')
const remarks = ref('')
const error = ref('')
const notice = ref('')
const saving = ref(false)

// 办事前现场核对：打开登记时读取最新可用凭证类型，库存凭证由 ERPNext 校验并提交。
const types = useList<EntryType>({
  doctype: 'Stock Entry Type',
  fields: ['name', 'purpose'],
  filters: { name: ['in', props.typeNames] } as never,
  limit: props.typeNames.length,
  cacheKey: ['desktop-consumables-entry-types', props.typeNames.join()],
})
const options = computed(() => props.typeNames.flatMap((name) =>
  types.data?.some((row) => row.name === name) ? [{ label: name, value: name }] : [],
))
const items = computed(() => props.items.filter((item) => item.name === itemCode.value || item.item_name.includes(search.value.trim())))
const item = computed(() => props.items.find((entry) => entry.name === itemCode.value))
const purpose = computed(() => types.data?.find((entry) => entry.name === type.value)?.purpose)
const transfer = computed(() => purpose.value === 'Material Transfer')
const form = ref<HTMLElement>()
const guard = useFormGuard(() => ({ target: transfer.value && !target.value ? '请选择调入车间。' : '' }))

const account = erpnextBoot.value!
const company = account.default_company || ''
const prefix = 'consumables-page:'
const { drafts, recent, problem, readFailed, refresh, remember, start, pending, recheck } = useStockEntries(prefix, props.typeNames)
const save = useCall<StockDocument, { doc: object }>({
  url: '/api/v2/method/frappe.client.save', method: 'POST', immediate: false, refetch: false,
})
const submit = useDocumentSubmit<StockDocument>()
let active = true
onScopeDispose(() => { active = false })
const current = () => active && erpnextBoot.value === account && company === account.default_company

function refusal(failure: unknown) {
  const kind = (failure as { type?: string })?.type
  if (kind === 'NegativeStockError') return '库存不足，请核对领用或调拨的数量。'
  if (kind === 'PermissionError') return '当前账号没有办理这项操作的权限。'
  const reason = refusalText(failure)
  return /[一-龥]/.test(reason) && !/Error|Exception|(?:[a-z]+ ){3}/i.test(reason) ? reason : ''
}

async function run(work: () => Promise<void>) {
  if (saving.value || !current()) return
  saving.value = true
  error.value = notice.value = ''
  try {
    await work()
  } catch (failure) {
    if (current() && pending.value) return await reload(failure)
    if (!current() || !await refresh(account.user, company)) return
    error.value = refusal(failure) || '没有收到完整回执。'
    notice.value = '请核对今天的登记和未提交草稿。草稿可继续提交或丢弃后改正。'
  } finally {
    saving.value = false
  }
}

async function reload(failure?: unknown) {
  if (!pending.value) {
    if (await refresh(account.user, company) && current()) {
      notice.value = drafts.value.length ? '草稿尚未登记，请点“继续提交”。' : recent.value.length ? '已核对今天的登记。' : '暂无草稿，今天还没有登记。'
      emit('submitted')
    }
    return
  }
  const doc = await recheck(account.user, company)
  if (!doc || !current()) return
  if (doc.docstatus === 1) return registered(doc)
  error.value = refusal(failure)
  notice.value = '草稿还未登记，请点“继续提交”，或丢弃后改正。'
}
onMounted(() => run(async () => { await refresh(account.user, company) }))

async function post(doc: StockDocument, source: string) {
  if (!current()) return
  if (!doc?.name || doc.doctype !== 'Stock Entry' || doc.bizhub_source_key !== source || doc.owner !== account.user
    || doc.company !== company || !doc.items?.length || !doc.modified) throw new Error()
  if (doc.docstatus === 0) {
    pending.value = { name: doc.name, bizhub_source_key: source }
    const { receipt, failure } = await submit(doc)
    if (!current()) return
    if (!receipt || receipt.bizhub_source_key !== source) return reload(failure)
    doc = receipt
  }
  if (doc.docstatus !== 1) throw new Error()
  registered(doc)
}

function registered(result: StockEntry) {
  pending.value = undefined
  problem.value = ''
  remember(result)
  quantity.value = remarks.value = ''
  guard.reset()
  notice.value = '已登记'
  emit('submitted')
}

function resume(row: StockEntry, discard = false) {
  return run(async () => {
    if (pending.value && pending.value.name !== row.name) return reload()
    if (!discard) {
      const doc = await recheck(account.user, company, row)
      if (doc) await post(doc, row.bizhub_source_key)
      return
    }
    if (!await discardStockDraft(row, account.user, company, current)) return
    pending.value = undefined
    notice.value = '已丢弃草稿，未动库存。'
    await refresh(account.user, company)
  })
}

async function register() {
  if (saving.value || !current() || !account.bizhub_page_write || !item.value || !purpose.value) return
  if (pending.value) return run(reload)
  error.value = ''
  notice.value = ''
  if (!date.value || date.value > today()) {
    error.value = '请选择启用当天至今天之间的日期。'
    return
  }
  if (!Number.isFinite(Number(quantity.value)) || Number(quantity.value) <= 0) {
    error.value = '数量须大于零。'
    return
  }
  if (!guard.check(form.value)) return

  const doc = {
    doctype: 'Stock Entry',
    company: account.default_company,
    stock_entry_type: type.value,
    purpose: purpose.value,
    posting_date: date.value,
    set_posting_time: 1,
    remarks: remarks.value.trim(),
    items: [{
      item_code: item.value.name,
      qty: Number(quantity.value),
      uom: item.value.stock_uom,
      conversion_factor: 1,
      s_warehouse: purpose.value === 'Material Receipt' ? undefined : props.warehouse,
      t_warehouse: transfer.value ? target.value : purpose.value === 'Material Receipt' ? props.warehouse : undefined,
      allow_zero_valuation_rate: 1,
      basic_rate: 0,
      set_basic_rate_manually: 1,
    }],
  }
  await run(() => start(account.user, company, doc.stock_entry_type, doc.items[0]!, async () => {
    if (!current()) return
    const source = prefix + crypto.randomUUID()
    const timer = setTimeout(() => save.abort(), 30000)
    const draft = await save.submit({ doc: { ...doc, docstatus: 0, bizhub_source_key: source } }).finally(() => clearTimeout(timer))
    if (!draft) throw new Error()
    await post(draft, source)
  }))
}
</script>

<template>
  <ReadBlock :reads="types" label="耗材登记类型">
    <p v-if="types.data && options.length !== typeNames.length" class="inv-alert">本站的耗材凭证类型尚未装齐。</p>
    <form v-else ref="form" class="inventory-form" @submit.prevent="register">
      <section v-if="problem || error || notice || drafts.length || recent.length" class="inv-history" aria-label="我的耗材登记">
        <div v-if="problem || error" class="inv-alert inv-history-line" role="alert">
          {{ problem || error }}
          <Button v-if="problem && readFailed" variant="outline" size="md" type="button" :disabled="saving" @click="run(reload)">重新核对</Button>
        </div>
        <p v-if="notice" class="inv-history-line" role="status">{{ notice }}</p>
        <section v-if="drafts.length">
          <h3 class="inv-history-title">没交完的 <Badge :theme="tagTheme.notice">{{ drafts.length }}</Badge></h3>
          <div v-for="row in drafts" :key="row.name" class="inv-row inv-history-line">
            <div>{{ entryTitle(row) }}<span class="inventory-row-note">{{ entryMeta(row) }}</span></div>
            <Button type="button" variant="outline" size="md" :disabled="saving" @click="resume(row, true)">丢弃</Button>
            <Button type="button" variant="subtle" size="md" :disabled="saving" @click="resume(row)">继续提交</Button>
          </div>
        </section>
        <section v-if="recent.length">
          <h3 class="inv-history-title">今天已登记 <Badge :theme="tagTheme.done">{{ recent.length }}</Badge></h3>
          <div v-for="row in recent.slice(0, 3)" :key="row.name" class="inv-row inv-history-line">
            <div>{{ entryTitle(row) }}<span class="inventory-row-note">{{ entryMeta(row) }}</span></div>
          </div>
          <UiFold v-if="recent.length > 3" :title="`查看全部 ${recent.length} 条`">
            <div v-for="row in recent.slice(3)" :key="row.name" class="inv-row inv-history-line">
              <div>{{ entryTitle(row) }}<span class="inventory-row-note">{{ entryMeta(row) }}</span></div>
            </div>
          </UiFold>
        </section>
      </section>
      <label class="inventory-field">日期<UiDateField v-model="date" :max="today()" :disabled="saving" required /></label>
      <label class="inventory-field">类型
        <Select size="md" variant="outline" v-model="type" :options="options" :disabled="saving || !types.data" />
      </label>
      <label class="inventory-field">搜索物料<TextInput size="md" variant="outline" v-model="search" type="search" :disabled="saving" /></label>
      <label class="inventory-field">物料
        <Select size="md" variant="outline" v-model="itemCode" :disabled="saving" placeholder="选择物料" empty-text="没有这种物料"
          :options="items.map((row) => ({ value: row.name, label: `${row.item_name} · ${sayUom(row.stock_uom)}` }))" />
      </label>
      <label class="inventory-field">{{ item ? `数量（${sayUom(item.stock_uom)}）` : '数量' }}
        <TextInput size="md" variant="outline" v-model="quantity" type="number" min="0" step="any" :disabled="saving" required />
      </label>
      <label v-if="transfer" v-bind="guard.bind('target')" class="inventory-field">调入车间
        <Select size="md" variant="outline" v-model="target" :disabled="saving" placeholder="选择调入车间" empty-text="没有别的车间" :options="targets.map((row) => ({ value: row.name, label: row.label }))" />
        <ErrorMessage :id="guard.id('target')" :message="guard.message('target')" />
      </label>
      <label class="inventory-field">备注<Textarea v-model="remarks" size="md" variant="outline" maxlength="1000" :disabled="saving" /></label>
      <Button variant="solid" size="md" type="submit" :disabled="saving || !item || !purpose">{{ saving ? '正在登记…' : '提交登记' }}</Button>
    </form>
  </ReadBlock>
</template>
