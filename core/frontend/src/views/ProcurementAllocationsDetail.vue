<script setup lang="ts">
import { Button } from 'frappe-ui'
import { computed } from 'vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { pinpointPage } from '@/erpnext/companyActivity'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { sayPurchase, usePurchaseTargets, type Allocation } from '@/erpnext/procurement'
import { useLinkedDocuments } from '@/erpnext/documents'
import { fmtAmount } from '@/utils/salesDisplay'

const props = defineProps<{ allocations: Allocation[]; open?: (name: string) => void }>()  // open：供应商抽屉里点一张应付，就在抽屉里换过去
const names = (doctype: string) => [...new Set(props.allocations.filter((row) => row.reference_doctype === doctype).map((row) => row.reference_name))]
const targets = usePurchaseTargets(names('Purchase Invoice'))
const byName = computed(() => new Map((targets.data || []).map((row) => [row.name, row])))
// 期初应付不在采购流水里，去了选不中，原地看原单（和“打开原单据”同一套去向）。
const page = (name: string) => pinpointPage('Purchase Invoice', name, { ...byName.value.get(name)! })
const vouchers = useLinkedDocuments<{ name: string; user_remark?: string; bizhub_source_key?: string }>('Journal Entry', ['user_remark', 'bizhub_source_key'], () => names('Journal Entry'), names('Journal Entry').join())
const said = computed(() => new Map((vouchers.data || []).map((row) => [row.name, `${row.bizhub_source_key?.includes(':expense:') ? '上年欠款' : '记账凭证'}${row.user_remark ? ` · ${row.user_remark}` : ''}`])))
</script>

<template>
  <ReadBlock :reads="targets" label="分配到的采购应付单">
    <ul>
      <li v-for="(row, index) in allocations" :key="index">
        <template v-if="byName.get(row.reference_name)">
          <Button v-if="open" variant="outline" size="md" @click="open(row.reference_name)">{{ sayPurchase(byName.get(row.reference_name)!) }}</Button>
          <RouterLink v-else-if="page(row.reference_name)" :to="page(row.reference_name)!">{{ sayPurchase(byName.get(row.reference_name)!) }}</RouterLink>
          <NativeDocEditPanel v-else view doctype="Purchase Invoice" :name="row.reference_name" :label="sayPurchase(byName.get(row.reference_name)!)" />
        </template>
        <NativeDocEditPanel v-else-if="row.reference_doctype === 'Journal Entry'" view doctype="Journal Entry" :name="row.reference_name" :label="said.get(row.reference_name) || '记账凭证'" />
        <span v-else>关联的采购应付单</span>
        · 分配 {{ fmtAmount(row.allocated_amount) }}
      </li>
    </ul>
  </ReadBlock>
</template>
