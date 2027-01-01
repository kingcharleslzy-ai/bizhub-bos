<script setup lang="ts">
import { computed, reactive, ref, shallowRef, watch } from 'vue'
import { siteToday } from '@/erpnext/documents'
import { fmtFixed, sayCurrency } from '@/utils/salesDisplay'
import { bossFigureOpenable, bossFigureTarget, bossMonth, canSeeBossFigures, useBossFigures } from '@/erpnext/bossFigures'
import { useBossFigureOrigin } from '@/erpnext/numberOrigin'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import { Button, Select, TextInput, useList } from 'frappe-ui'
import UiCard from '@/components/ui/UiCard.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { erpnextBoot } from '@/erpnext/session'
import { writeReady } from '@/erpnext/write/gate'
import { hasPermission } from '@/stores/auth'
import { checkReceipt } from '@/api'
import BatchFiles from './BatchFiles.vue'
import { financeWrite, scope, upload, useReview, failure } from './review'

interface Line {
  row: number; date?: string; direction?: 'in' | 'out'; amount?: string; reference?: string; counterparty?: string
  reason?: string; text?: string; description?: string
}
const counts = { new: '可导入', already: '跳过', dropped: '剔除', pending: '暂不入账' }
const groups = { new: '可导入', already: '已经导过，跳过', dropped: '期初、汇总、说明等已剔除', pending: '处理中或状态待核，不入账' }
type Statement = Record<keyof typeof groups, Line[]> & { bank_account: string; currency: string; open: string }
const month = computed(() => bossMonth(siteToday()))
const figures = useBossFigures(month)
const funds = computed(() => figures.items.value.find(item => item.key === 'funds'))
const origin = useBossFigureOrigin()
const bank = ref('')
const currency = ref('')
const files = ref<File[]>([])
// 办理前直读本人可用的公司账户，具体币种由预览按总账科目复核。
const accounts = useList<{ name: string }>({
  doctype: 'Bank Account', fields: ['name'], orderBy: 'name asc', limit: 100,
  filters: { company: erpnextBoot.value!.default_company!, is_company_account: 1, disabled: 0, account: ['is', 'set'] },
  cacheKey: ['statement-accounts', ...scope()],
})
// 默认本公司的币种，外币账户自己改；不默认的话上传框一直不出来，也看不出缺什么。
const company = useList<{ default_currency: string }>({
  doctype: 'Company', fields: ['default_currency'], filters: { name: erpnextBoot.value!.default_company! }, limit: 1,
  cacheKey: ['statement-currency', ...scope()],
})
watch(() => company.data?.[0]?.default_currency, value => { if (value && !currency.value) currency.value = value }, { immediate: true })
const selected = computed(() => Boolean(bank.value && /^[A-Z]{3}$/.test(currency.value)))
watch([bank, currency], () => { files.value = [] })
const { preview, result, error, busy, submit } = useReview<Statement, Statement>(
  () => [bank.value, currency.value, files.value],
  () => ({ action: 'funds/statement', data: upload(files.value, { bank_account: bank.value, currency: currency.value }) }),
)
const rows = computed(() => {
  const data = preview.value
  return data ? (Object.keys(groups) as (keyof typeof groups)[]).flatMap(key => data[key].map(line => ({ key, line })))
    .sort((a, b) => a.line.row - b.line.row) : []
})
const receipt = reactive({ reference: '', amount: '', direction: 'in' as 'in' | 'out' })
const claim = shallowRef<{ status: string; reason: string; todo?: string }>()
const claimError = ref('')
const checking = ref(false)
watch([bank, currency, receipt], () => { claim.value = undefined; claimError.value = '' }, { deep: true, flush: 'sync' })
async function check(todo = false) {
  if (!selected.value || busy.value || checking.value || !hasPermission('sales.read')) return
  if (todo && (!writeReady.value || !hasPermission('sales.write') || claim.value?.status !== 'amount_mismatch' || claim.value.todo)) return
  checking.value = true
  claimError.value = ''
  try {
    claim.value = (await checkReceipt({ ...receipt, bank_account: bank.value, currency: currency.value }, todo)).data
  } catch (cause) { claim.value = undefined; claimError.value = failure(cause, todo) }
  finally { checking.value = false }
}
</script>

<template>
  <NumberOriginDrawer :origin="origin" @close="origin.close()" />
  <Button v-if="canSeeBossFigures && funds" variant="outline" size="md" :disabled="!bossFigureOpenable(funds)"
    @click="origin.open(bossFigureTarget(funds, month, figures.payload.value?.currency))">账上资金 {{ funds.text }} · 看来源</Button>
  <UiCard title="银行、微信与支付宝商户明细" subtitle="用带“余额”一栏的明细；有一行接不上，整份不导">
    <div class="flow">
      <div class="fields">
        <label>资金账户<Select size="md" variant="outline" v-model="bank" :disabled="busy || checking" placeholder="选择公司账户" empty-text="还没有公司账户" :options="(accounts.data || []).map(row => row.name)" /></label>
        <Button v-if="accounts.hasNextPage" variant="outline" size="md" :disabled="accounts.loading" @click="accounts.next()">更多账户</Button>
        <label>币种<TextInput size="md" variant="outline" :model-value="sayCurrency(currency)" maxlength="3" placeholder="如 元、USD" :disabled="busy || checking"
          @update:model-value="currency = $event.trim().toUpperCase().replace('元', 'CNY')" /></label>
        <NativeDocEditPanel v-if="financeWrite && bank" :key="bank" doctype="Bank Account" :name="bank" label="改账号" />
        <NativeDocEditPanel v-if="financeWrite" doctype="Bank Account" label="新建银行账户" @saved="bank = $event; accounts.reload()" />
      </div>
      <p v-if="accounts.error" role="alert">资金账户没读到。<Button variant="outline" size="md" @click="accounts.reload()">重读</Button></p>
      <p v-else-if="!accounts.loading && !accounts.data?.length">暂无可用的公司资金账户。</p>
      <template v-if="financeWrite && selected">
        <BatchFiles v-model="files" :disabled="busy || checking" />
        <div class="actions">
          <Button :disabled="!files.length || busy || checking" :variant="preview ? 'outline' : 'solid'" size="md" @click="submit()">
            {{ busy ? '正在核对…' : preview ? '重新预览' : '预览流水' }}
          </Button>
          <template v-if="preview">
            <span v-for="(label, key) in counts" :key="key">{{ label }} {{ preview[key].length }}</span>
          </template>
        </div>
        <p v-if="error" role="alert">{{ error }}</p>
        <template v-if="preview">
          <div class="sheet">
            <table><thead><tr><th>行</th><th>处理</th><th>日期</th><th>机构流水号</th><th>收支</th><th>对方与摘要</th><th>核对</th></tr></thead>
              <tbody><tr v-for="({ key, line }, i) in rows" :key="i">
                <td>{{ line.row }}</td><td>{{ groups[key] }}</td><td>{{ line.date }}</td><td>{{ line.reference }}</td>
                <td>{{ line.direction === 'in' ? '收入' : line.direction === 'out' ? '支出' : '' }} {{ fmtFixed(line.amount, 2) }}</td>
                <td>{{ line.counterparty }} {{ line.description || line.text }}</td>
                <td>{{ line.reason }}</td>
              </tr></tbody>
            </table>
          </div>
          <Button v-if="!result && preview.new.length" variant="solid" size="md" :disabled="busy || checking"
            @click="claim = undefined; submit(true)">确认导入 {{ preview.new.length }} 笔</Button>
          <p v-else-if="!result" role="status">本次没有需要新增的流水。</p>
          <p v-if="result" role="status">已新增 {{ result.new.length }} 笔</p>
          <p v-if="preview.open" role="status">{{ preview.open }} 还没有日终余额，导下一张时补上</p>
        </template>
      </template>
    </div>
  </UiCard>
  <UiCard v-if="selected && hasPermission('sales.read')" title="核对回单" subtitle="只核对，不新增收付款">
    <div class="flow">
      <div class="fields">
        <label>机构流水号<TextInput size="md" variant="outline" v-model.trim="receipt.reference" maxlength="140" :disabled="checking || busy" /></label>
        <label>方向<Select size="md" variant="outline" v-model="receipt.direction" :disabled="checking || busy" :options="[{ value: 'in', label: '收入' }, { value: 'out', label: '支出' }]" /></label>
        <label>回单金额<TextInput size="md" variant="outline" v-model.trim="receipt.amount" inputmode="decimal" :disabled="checking || busy" /></label>
        <Button variant="outline" size="md" :disabled="checking || busy || !receipt.amount" @click="check()">核对金额</Button>
      </div>
      <p v-if="claimError" role="alert">{{ claimError }}</p>
      <div v-if="claim" class="actions">
        <span>{{ claim.reason }}</span>
        <span v-if="claim.todo">已留待办</span>
        <Button v-else-if="claim.status === 'amount_mismatch' && writeReady && hasPermission('sales.write')" variant="outline" size="md" :disabled="checking || busy" @click="check(true)">确认留差额待办</Button>
      </div>
    </div>
  </UiCard>
</template>
