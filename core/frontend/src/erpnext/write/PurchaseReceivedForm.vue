<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, ref } from 'vue'
import { siteToday } from '@/erpnext/documents'
import type { PurchaseDocType } from '../procurement'
import WritePanel from './WritePanel.vue'
import type { MoneyAction } from './gate'

const props = defineProps<{ name: string; doctype: PurchaseDocType }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const date = ref(siteToday())
// 账本自带的“从采购单生成收货单”；已经有收货单的，改到货日就改那张收货单。
const action = computed<MoneyAction | null>(() => date.value ? {
  method: 'ledger_apply.page_apply',
  payload: { actions: [{ op: 'change', patch: { doctype: 'Purchase Receipt', from: { doctype: props.doctype, name: props.name }, fields: { posting_date: date.value } } }] },
} : null)
</script>

<template>
  <WritePanel title="登记收货" :action="action"
    :summary="date ? `把到货日记为 ${date}` : ''" :problem="action ? '' : '请填写到货日。'"
    @close="emit('close')" @saved="emit('saved')">
    <label>到货日 <UiDateField v-model="date" /></label>
  </WritePanel>
</template>
