<script setup lang="ts">
import { computed, ref } from 'vue'
import FileDrop from '@/components/intake/FileDrop.vue'

const files = defineModel<File[]>({ required: true })
const props = defineProps<{ invoices?: boolean; disabled?: boolean; tables?: number }>()
const problem = ref('')
const accept = computed(() => props.invoices ? '.xml,.pdf,.ofd' : props.tables ? '.xlsx,.pdf' : '.csv,.xlsx')
function pick(batch: File[]) {
  const formats = accept.value.split(',')
  const sheets = props.tables ? batch.filter(file => /\.xlsx$/i.test(file.name)).length : 0
  const invalid = batch.some(file => !file.size || !formats.some(ext => file.name.toLowerCase().endsWith(ext)))
  problem.value = invalid ? props.tables ? '请选择非空的税局 XLSX 表和对应 PDF 原件' : props.invoices ? '文件为空或格式不支持' : '文件是空的，或不是 .csv、.xlsx。老格式 .xls 请先在表格软件里另存为 .xlsx'
    : props.tables && (!sheets || sheets > props.tables) ? `请选择 1 至 ${props.tables} 张税局表`
    : !props.tables && !props.invoices && batch.length > 1 ? '一次只选一张表'
    : batch.length - sheets > 20 ? '一次最多 20 份原件'
    : batch.reduce((n, file) => n + file.size, 0) > 12 * 1024 * 1024 ? '整批不能超过 12 MB' : ''
  files.value = problem.value ? [] : batch
}
</script>

<template>
  <FileDrop :multiple="invoices || !!tables" :accept="accept" :disabled="disabled"
    :button="files.length ? '更换文件' : '选文件'" @select="pick">
    {{ files.length ? files.map(file => file.name).join('、') : invoices ? '拖入 XML、PDF 或 OFD 原件' : tables ? '拖入税局 XLSX 表和对应 PDF 原件' : '拖入 CSV 或 XLSX 表格' }}
  </FileDrop>
  <p v-if="problem" role="alert">{{ problem }}</p>
</template>
