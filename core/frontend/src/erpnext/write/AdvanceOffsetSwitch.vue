<script setup lang="ts">
// 记收款 / 记付款抽屉顶上的二选一：新到（新付）一笔款，或用这家往来方账上已有、还没分配完的收付款去冲欠款单。
// 候选只认 useAdvancePayments 按付款台账算出的真实余额（日记账冲掉的不算），选中后下面的表单就走原来的“改挂”办理，
// 底层仍是 sales_money / procurement_money 的 set_payment_allocations，不另开接口（所有者 12-14 拍板）。
import { Radio, RadioGroup } from 'frappe-ui'
import { computed, watch } from 'vue'
import type { AdvancePayment } from '../customerDebt'
import { fmtMoney, sumAmount } from '@/utils/salesDisplay'

const props = defineProps<{ advances: AdvancePayment[]; side: 'customer' | 'supplier' }>()
const mode = defineModel<'new' | 'offset'>('mode', { required: true })
const payment = defineModel<string>('payment', { required: true })
const total = computed(() => sumAmount(props.advances.map((row) => row.unallocated_amount)))
const words = computed(() => props.side === 'customer'
  ? { fresh: '新到一笔款', offset: '用已有未分配收款抵扣', target: '欠款单' }
  : { fresh: '新付一笔款', offset: '用已有未分配付款抵扣', target: '应付单' })
// 只有一笔就直接选上；选中的那笔不在候选里了（刚被用完）就清掉。
watch(() => props.advances, (rows) => {
  if (payment.value && rows.some((row) => row.name === payment.value)) return
  payment.value = rows.length === 1 ? rows[0]!.name : ''
}, { immediate: true })
const reference = (row: AdvancePayment) =>
  [row.mode_of_payment, row.reference_no && `流水 ${row.reference_no}`].filter(Boolean).join(' · ')
</script>

<template>
  <div class="advance-offset">
    <RadioGroup v-model="mode" size="md" :aria-label="side === 'customer' ? '这笔收款从哪来' : '这笔付款从哪来'">
      <Radio value="new" :label="words.fresh" />
      <Radio value="offset" :label="`${words.offset}（${advances.length} 笔 · ${fmtMoney(total)}）`" />
    </RadioGroup>
    <RadioGroup v-if="mode === 'offset'" v-model="payment" size="md" :label="`选一笔去冲下面的${words.target}`">
      <Radio v-for="row in advances" :key="row.name" :value="row.name" :label="`${row.posting_date} · 可抵 ${fmtMoney(row.unallocated_amount)}`" :description="reference(row)" />
      <p v-if="!payment" class="advance-offset__hint">选中一笔后，下面列出能冲的{{ words.target }}。</p>
    </RadioGroup>
  </div>
</template>

<style scoped>
.advance-offset { display: grid; gap: var(--ds-space-3); min-width: 0; font-size: var(--ds-fs-caption); }
.advance-offset__hint { margin: 0; color: var(--ds-muted); }
</style>
