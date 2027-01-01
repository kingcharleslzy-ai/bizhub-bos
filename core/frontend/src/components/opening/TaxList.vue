<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button, call } from 'frappe-ui'
import UiCard from '@/components/ui/UiCard.vue'
import { useReview } from './review'
import { writeReady } from '@/erpnext/write/gate'
import { hasPermission } from '@/stores/auth'
import { fmtAmount } from '@/utils/salesDisplay'
import BatchFiles from './BatchFiles.vue'

// 税局导出的表和每月自动取的走账本同一个入口，这里只选文件、看预览、点确认。
interface Line { number: string; date: string; direction: string; entity: string; party: string; total: number; why?: string }
interface Seen { new: Line[]; updated: Line[]; existing: number; differs: Line[]; others: Line[] }
const groups = { new: '要新增', updated: '补充或更新', differs: '对不上', others: '不记' }
const files = ref<File[]>([])
// 一张表里进项、销项都会有，两边都能记的人才用得了。
const allowed = computed(() => writeReady.value && hasPermission('sales.write') && hasPermission('procurement.write'))
const { preview: seen, result: done, busy, error: problem, submit } = useReview<Seen, Seen>(
  () => files.value, () => async confirm => call('bizhub_erp.tax_list.intake', {
    payload: { files: await Promise.all(files.value.map(read)), confirm },
  }), allowed,
)
const shown = computed(() => done.value ?? seen.value)
const rows = computed(() => shown.value ? (Object.keys(groups) as (keyof typeof groups)[]).flatMap(key => shown.value![key].map(line => ({ key, line }))) : [])
const read = (file: File) => new Promise<{ name: string; content: string }>((resolve, reject) => {
  const reader = new FileReader()
  reader.onload = () => resolve({ name: file.name, content: String(reader.result).split(',')[1] ?? '' })
  reader.onerror = () => reject(new Error('文件没读到，请重新选择'))
  reader.readAsDataURL(file)
})
</script>

<template>
  <UiCard v-if="allowed" title="税局发票清单"
    :subtitle="shown ? `${done ? '已新增' : '要新增'} ${shown.new.length} 张 · 已有 ${shown.existing} 张 · 对不上 ${shown.differs.length} 张` : '电子税务局“全量发票查询”导出的表，进项、销项都认'">
    <div class="flow">
      <BatchFiles v-model="files" :tables="4" :disabled="busy" />
      <Button :disabled="busy || !files.length" :variant="shown ? 'outline' : 'solid'" size="md" @click="submit()">
        {{ busy ? '正在核对…' : shown ? '重新预览' : '预览清单' }}
      </Button>
      <p v-if="problem" role="alert">{{ problem }}</p>
      <div v-if="rows.length" class="sheet">
        <table><thead><tr><th>处理</th><th>开票日期</th><th>票号</th><th>我方</th><th>对方</th><th>价税合计</th><th>差什么</th></tr></thead>
          <tbody><tr v-for="({ key, line }, index) in rows" :key="index">
            <td>{{ done && key === 'new' ? '已新增' : groups[key] }}</td><td>{{ line.date }}</td><td>{{ line.number }}</td>
            <td>{{ [line.direction, line.entity].filter(Boolean).join(' · ') }}</td><td>{{ line.party }}</td>
            <td>{{ fmtAmount(line.total) }}</td><td>{{ line.why }}</td>
          </tr></tbody>
        </table>
      </div>
      <Button v-if="seen && (seen.new.length || seen.updated.length || seen.differs.length) && !done" variant="solid" size="md" :disabled="busy" @click="submit(true)">确认记入并处理差异</Button>
      <p v-else-if="shown" role="status">{{ done ? '记完了' : '没有要新增的票' }}</p>
    </div>
  </UiCard>
</template>
