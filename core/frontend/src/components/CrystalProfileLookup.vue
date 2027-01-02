<script setup lang="ts">
import { OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { computed } from 'vue'
import { Select } from 'frappe-ui'
import { batchLabel } from '../erpnext/inventory'
import { useCrystalBatches } from '../erpnext/crystalProfile'
import ReadBlock from '../erpnext/ReadBlock.vue'
import CrystalProfileContent from './CrystalProfileContent.vue'

const props = defineProps<{ crystal: string; step: string; selectedBatch: string; readonly?: boolean }>()
const emit = defineEmits<{ select: [name: string] }>()
const batches = useCrystalBatches(props.crystal)
const matches = computed(() => (batches.data || []).filter((row) =>
  row.name === props.crystal || batchLabel(row).toUpperCase() === props.crystal.toUpperCase(),
))
const batch = computed(() => matches.value.find((row) => row.name === props.selectedBatch)
  || (matches.value.length === 1 ? matches.value[0] : undefined))
</script>

<template>
  <ReadBlock :reads="batches" :label="OBJECT_PROFILE_LABELS.object + '批次'">
    <p v-if="!matches.length">没有找到这个{{ OBJECT_PROFILE_LABELS.object }}的批次。</p>
    <Select v-if="matches.length > 1" size="md" variant="outline" label="选择批次" :model-value="batch?.name || null" placeholder="请选择" @update:model-value="emit('select', String($event || ''))"
      :options="matches.map((row, index) => ({ value: row.name, label: `${index + 1}. ${row.item_name} ${row.manufacturing_date || ''}` }))" />
    <CrystalProfileContent v-if="batch" :key="batch.name" :batch="batch" :step="step" :readonly="readonly" @batch-saved="batches.reload()" />
  </ReadBlock>
</template>
