<script setup lang="ts">
// 头一天录老底子（#5068）：发一张表或照片 → 看一共几行、合计多少、哪几行有毛病 → 点了才录。认、核、录都在后台。
import { computed, ref, watch } from 'vue'
import { useDirectIntake } from '@/erpnext/directIntake'
import { siteToday } from '@/erpnext/documents'
import { downscaleImage } from '@/erpnext/entry'
import { pageWrite } from '@/erpnext/write/gate'
import FileDrop from '@/components/intake/FileDrop.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import { upload, useReview } from './review'

type Kind = 'stock' | 'receivable' | 'payable' | 'customer'
type Outcome = { count: number; total: string; notes: string[] }
const KINDS: Record<Kind, [label: string, unit: string, columns: string[]]> = {
  stock: ['库存', '样货', ['货品名称', '数量', '成本单价', '单位', '仓库']],
  receivable: ['别人欠我的', '笔', ['客户名称', '欠多少', '哪天欠的']],
  payable: ['我欠别人的', '笔', ['供应商名称', '欠多少', '哪天欠的']],
  customer: ['客户名单', '家', ['客户名称', '联系人', '电话', '地址']],
}
const props = defineProps<{ fill?: { what?: Kind; rows?: string[][] } }>()
const kind = ref<Kind>(props.fill?.what ?? 'stock')
const day = ref(siteToday())
const files = ref<File[]>([])
const about = computed(() => KINDS[kind.value])
const { preview, result, error, busy, submit } = useReview<Outcome & { rows: Record<string, string>[]; fresh: string[]; sheet: string; ask: { line: string; field: string; label: string }[]; save: Record<string, string>[] }, Outcome>(() => [kind.value, day.value, files.value], () => ({ action: 'opening/import', data: body() }), pageWrite)
// 核的时候交文件，录的时候带回读出来的那几行，照片不再认第二遍。
function body(): FormData | Record<string, unknown> {
  return preview.value ? { kind: kind.value, day: day.value, rows: preview.value.rows } : upload(files.value, { kind: kind.value, day: day.value })
}
const money = (value: number | string) => `${Number(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} 元`
const sum = (one: Outcome) => `${one.count} ${about.value[1]}${kind.value === 'customer' ? '' : `，${money(one.total)}`}`
// 表上合计和录进账的对不上，当场说差多少；差在哪几行后台逐行列在下面。
const gap = computed(() => {
  const now = result.value ?? preview.value
  if (!now || !preview.value || kind.value === 'customer') return ''
  if (preview.value.ask.length) return `有 ${preview.value.ask.length} 格没写或没看清，那几行没算进来。`
  const short = Number(preview.value.sheet) - Number(now.total)
  return `表上合计 ${money(preview.value.sheet)}，${Math.abs(short) < 0.005 ? '对得上。' : `差 ${money(Math.abs(short))}，差在下面这几行。`}`
})
watch(kind, () => { files.value = [] })
// 手机拍的照片又大，苹果的还是另一种格式：先缩好、转成 JPG 再传。
async function pick([file]: File[]) {
  const small = await downscaleImage(file!)
  files.value = [small instanceof File ? small : new File([small], file!.name.replace(/\.\w+$/, '.jpg'), { type: small.type })]
  void submit()
}
const table = (rows: string[][], name = '您报的.csv') => new File([[[...about.value[2], ...(kind.value === 'stock' ? ['金额'] : [])], ...rows].map(row => row.map(cell => `"${String(cell).replace(/"/g, '""')}"`).join()).join('\n')], name)
// 没写、没看清的那格当场补：连同已经认出来的几格一起再核，照片不再认第二遍。
function fillIn(at: { line: string; field: string }, value: string) {
  pick([table(preview.value!.rows.map(({ line, ...row }) => Object.values(line === at.line ? { ...row, [at.field]: value } : row)), files.value[0]!.name)])
}
// 跟总管说话时带上的那一份、或者他嘴上报的几笔，直接拿来核；带的文件拿走就清掉，免得又当单子交一遍。
const intake = useDirectIntake()
const brought = props.fill && intake.phase.value === 'idle' && intake.files.value.find(file => /\.(csv|xlsx|jpe?g|png|webp|hei[cf])$/i.test(file.name))
if (brought) intake.reset()
if (brought || props.fill?.rows?.length) pick([brought || table(props.fill!.rows!)])
</script>

<template>
  <p v-if="!pageWrite" class="note">录这些要用老板的账号。</p>
  <div v-else class="import">
    <UiTabs v-model="kind" :tabs="Object.entries(KINDS).map(([key, [label]]) => ({ key, label }))" aria-label="录哪一样" />
    <label v-if="kind !== 'customer'">{{ kind === 'stock' ? '这是哪天的数' : '没写日期的按哪天' }} <input v-model="day" type="date" :max="siteToday()" :disabled="busy" /></label>
    <FileDrop accept=".csv,.xlsx,image/jpeg,image/png,image/webp" :disabled="busy" :button="files.length ? '换一份' : '选表格或照片'" @select="pick">
      {{ files[0]?.name || `要有这几样：${about[2].join('、')}` }}
    </FileDrop>
    <p v-if="busy" role="status">{{ preview ? '正在录…' : '正在核…' }}</p>
    <p v-if="error" class="bad" role="alert">{{ error }}</p>
    <template v-if="preview">
      <p v-if="result" role="status">录进去了 {{ sum(result) }}。{{ gap }}</p>
      <p v-else>能录 {{ sum(preview) }}。{{ gap }}<template v-if="preview.fresh.length">账上没有的一起建好：{{ preview.fresh.join('、') }}。</template></p>
      <ul v-if="!result && preview.count"><li v-for="row in preview.save" :key="row.line">{{ [row.name, row.qty && `${row.qty} ${row.uom} × ${row.rate}`, row.place, kind === 'customer' ? '' : money(row.worth!), row.date].filter(Boolean).join('　') }}</li></ul>
      <ul v-if="(result ?? preview).notes.length" class="bad"><li v-for="note in (result ?? preview).notes" :key="note">{{ note }}</li></ul>
      <label v-for="one in result ? [] : preview.ask.slice(0, 20)" :key="one.line + one.field">{{ one.label }} <input :disabled="busy" @change="fillIn(one, ($event.target as HTMLInputElement).value)" /></label>
      <UiButton v-if="!result && preview.count" variant="primary" :disabled="busy" @click="submit(true)">对，录进去</UiButton>
    </template>
    <UiButton v-else-if="files.length && !busy" @click="submit()">再核一遍</UiButton>
  </div>
</template>

<style scoped>
.import { display: grid; justify-items: start; gap: var(--ds-space-3); min-width: 0; }
.import > :deep(.intake__drop) { width: 100%; box-sizing: border-box; }
p, ul { max-height: 240px; margin: 0; overflow: auto; font-size: var(--ds-fs-caption); line-height: 1.6; }
.note, label { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.bad { color: var(--ds-danger); }
input { min-height: 32px; padding: 4px 8px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; }
</style>
