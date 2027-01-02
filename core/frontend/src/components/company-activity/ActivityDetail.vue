<script setup lang="ts">
import DataViewTable from '@/components/DataViewTable.vue'
// 公司动态详情复用业务事件的明细，凭证、原件和修改记录按当前账号直读 ERPNext。
// 内部单号不上页面，只写对外的号（客户订单号、运单号、票号这类，说法模板里登记）。
import { OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { computed, reactive } from 'vue'
import { Badge, Button, useList } from 'frappe-ui'
import { tagTheme } from '@/components/ui/tagMeaning'
import UiFold from '@/components/ui/UiFold.vue'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import EventCard from '@/components/event/EventCard.vue'
import type { EventCardModel } from '@/erpnext/eventCard'
import { useDocumentSourceOrigin } from '@/erpnext/sourceOrigin'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { humanRemarks } from '@/erpnext/documents'
import { SAYINGS, money, sayRejected, type GoodsLine, type Saying } from '@/erpnext/sayings'
import {
  eventPlainText, sayOriginal, useAmendedOriginal, useDocComments, useDocVersions, versionChanges, type ActivityEvent,
} from '@/erpnext/companyActivity'
import { usePeople } from '@/erpnext/documents'
import { openErpDocument } from '@/erpnext/documentCard'
import { sayUom } from '@/utils/salesDisplay'
import { maskMoneyText } from '@/privacyMask'
import { batchSuffixLabel } from '@bizhub-shared/presentationText'

const props = defineProps<{ event: ActivityEvent }>()
const opened = reactive(new Set<string>())
const activitySource = useDocumentSourceOrigin(() => ({
  doc: props.event.doc,
  doctype: props.event.doctype,
  sourceKeys: props.event.sourceKeys,
}))
// 更正出的新版本：读原单，说清改的是哪一张（日期和要点）。
const original = props.event.doc.amended_from ? useAmendedOriginal(props.event.doctype, String(props.event.doc.amended_from)) : null
const originalText = computed(() => (original?.doc ? sayOriginal(props.event, original.doc) : ''))
const saying = computed<Saying>(() => SAYINGS[props.event.kind])
const versions = props.event.name ? useDocVersions(props.event.doctype, props.event.name) : null
const comments = props.event.name ? useDocComments(props.event.doctype, props.event.name) : null
const history = [versions, comments].filter((read) => read !== null)
const originals = !props.event.name && props.event.sourceKeys.length ? useList<{ name: string }>({
  doctype: 'Communication', fields: ['name'], filters: { bizhub_source_key: ['in', props.event.sourceKeys] },
  limit: props.event.sourceKeys.length * 2, cacheKey: ['desktop-company-activity-sources', ...props.event.sourceKeys],
}) : null
const communicationOriginals = computed(() => (originals?.data || []).map(({ name }) => ({ doctype: 'Communication', name })))

// 谁记的、谁改的：读用户全名（读单、值班台这类服务账号的全名就是人话），不写账号名。
const people = usePeople(() => [...new Set([props.event.doc.owner, props.event.doc.modified_by,
  ...(versions?.data || []).map((row) => row.owner), ...(comments?.data || []).map((row) => row.comment_email)]
  .filter((value): value is string => Boolean(value)))])
const person = people.say
const clock = (at?: string | null) => String(at || '').slice(5, 16)
interface ActivityGoods extends GoodsLine {
  batch?: string
  spec?: string
  rate?: number | null
  amount?: number | null
  weight_g?: number
  received_qty?: number
  rejected_qty?: number
  warehouse?: string
  rejected_warehouse?: string
}
const goods = computed<ActivityGoods[]>(() => props.event.doc.items || [])
const priced = computed(() => goods.value.some((line) => line.rate != null))
const quantity = (line: ActivityGoods) => {
  if (line.qty == null) return '—'
  const qty = Math.abs(Number(line.received_qty ?? line.qty)).toLocaleString('zh-CN', { maximumFractionDigits: 6 })
  const weight = line.weight_g == null ? '' : ` · ${line.weight_g.toLocaleString('zh-CN')} 克`
  return `${line.rejected_qty ? '实收 ' : ''}${qty} ${sayUom(line.uom)}${weight}`.trim()
}
const numbers = computed(() => saying.value.outsideNumbers(props.event.doc))
const remarks = computed(() => humanRemarks(props.event.doc.remarks as string | undefined))
const comparable = (text: string) => text.normalize('NFKC').trim().replace(/^[\s，,。；;：:]+|[\s，,。；;：:！!.]+$/gu, '')
const remarkText = computed(() => comparable(remarks.value))
function repeatsRemark(text: string) {
  const value = comparable(text)
  return Boolean(value && remarkText.value.includes(value))
}
// 只留有改动的那几次（新建那一次没有 changed），说清几点谁改了哪几栏、从什么改成什么；一次最多列 6 栏。
const changes = computed(() => (versions?.data || []).map((row) => ({ ...row, changed: versionChanges(row, props.event.doctype) }))
  .filter((row) => row.changed.length))
// 摆成事件卡（公司动态没有“为什么要你看”“你能怎么办”两行）：涉及＝这一版、日期、金额、对外的号；来源＝谁记的、谁改的、原件。
const card = computed<EventCardModel>(() => {
  const involves: [string, string][] = []
  if (!props.event.parts) involves.push(['这一版', props.event.version === '作废' ? `作废（${person(props.event.doc.modified_by)} · ${clock(props.event.doc.modified)}）`
    : props.event.version === '更正' ? `更正：改的是${originalText.value || '一张旧单'}` : '登记'])
  involves.push(['业务日期', `${props.event.date}${props.event.late ? `（${clock(props.event.at)} 补录）` : ''}`])
  if (props.event.amount !== null) involves.push(['金额', money(props.event.amount)])
  if (props.event.detail && props.event.detail !== props.event.note && !repeatsRemark(props.event.detail)) involves.push(['补充', props.event.detail])
  for (const [label, value] of numbers.value) involves.push([label, String(value)])
  const recorded = props.event.doc.owner ? `${person(props.event.doc.owner)} ${clock(props.event.doc.creation)} 记的` : ''
  const changed = props.event.doc.modified_by && props.event.doc.modified !== props.event.doc.creation
    ? `，${person(props.event.doc.modified_by)} ${clock(props.event.doc.modified)} 最后改` : ''
  return { title: props.event.text, involves, why: '', judgment: '', source: { text: `${recorded}${changed}` } }
})
const notes = computed(() => (comments?.data || []).map((row) => ({
  name: row.name, at: row.creation, who: row.comment_by || person(row.comment_email), text: eventPlainText(row.content),
})).filter(({ text }) => {
  const note = text.replace(/^(?:wechat:\d+\s*[:：]|[^:：\n]{1,40}[:：])\s*/i, '')
  return text && comparable(text) !== remarkText.value && comparable(note) !== remarkText.value
    && !/^依据报送记录(?:加工任务)?[。！.]?$/.test(note.trim())
}))
</script>

<template>
  <EventCard class="activity-detail" :model="card" :kicker="event.customerName || ''" :asking="false" :source-tag="activitySource">
    <template #tags>
      <Badge v-if="event.version !== '登记'" :theme="event.version === '作废' ? 'red' : 'amber'">{{ event.version }}</Badge>
      <Badge v-if="event.late">补记</Badge>
      <Badge v-if="event.version !== '作废'" :theme="tagTheme[event.tone]">{{ event.note }}</Badge>
      <Badge v-if="event.tag2" :theme="tagTheme[event.tag2.tone]">{{ event.tag2.label }}</Badge>
    </template>

    <template #involves>
      <DataViewTable v-for="fact in event.facts" :key="fact.title" class="activity-detail__table">
        <template #columns><caption>{{ fact.title }}</caption></template>
        <template #head><tr><th v-for="column in fact.columns" :key="column" scope="col">{{ column }}</th></tr></template>
          <tr v-for="(row, index) in fact.rows" :key="index"><td v-for="(cell, i) in row" :key="i" :class="{ 'activity-detail__num': /金额|单价|数量/.test(fact.columns[i] || '') }">{{ /金额/.test(fact.columns[i] || '') ? maskMoneyText(cell) : cell }}</td></tr>
      </DataViewTable>
      <DataViewTable v-if="goods.length" class="activity-detail__table activity-detail__goods">
        <template #columns><caption>货品明细</caption></template>
        <template #head><tr>
          <th scope="col">{{ OBJECT_PROFILE_LABELS.shortId }} / 批次</th><th scope="col">品名 / 规格</th><th scope="col">数量 / 重量</th>
          <th v-if="priced" scope="col">单价</th><th v-if="priced" scope="col">金额</th>
        </tr></template>
          <template v-for="(line, index) in goods" :key="index">
            <tr :class="{ 'activity-detail__split': sayRejected(line) }">
              <td>{{ batchSuffixLabel(line.batch, '') || '—' }}</td>
              <td>{{ [line.item_name, line.spec].filter(Boolean).join(' · ') }}</td>
              <td class="activity-detail__num">{{ quantity(line) }}</td>
              <td v-if="priced" class="activity-detail__num">{{ line.rate == null ? '—' : maskMoneyText(line.rate.toLocaleString('zh-CN', { maximumFractionDigits: 6 })) }}</td>
              <td v-if="priced" class="activity-detail__num">{{ line.amount == null ? '—' : money(line.amount) }}</td>
            </tr>
            <tr v-if="sayRejected(line)" class="activity-detail__rejected"><td :colspan="priced ? 5 : 3">{{ sayRejected(line) }}</td></tr>
          </template>
      </DataViewTable>
    </template>

    <template #source>
      <ErpnextOriginals v-if="event.name"
        :doctype="event.doctype" :name="event.name" :source="{ ...event.doc, name: event.name }"
        :related="event.related?.map((item) => ({ doctype: item.doctype, name: item.name, source: { ...item.doc, name: item.name } }))"
        view="photos" />
      <ReadBlock v-else-if="originals" :reads="originals" label="原图和原件">
        <ErpnextOriginals v-if="communicationOriginals[0]" :key="communicationOriginals.map((source) => source.name).join('|')"
          doctype="Communication" :name="communicationOriginals[0].name" :related="communicationOriginals.slice(1)" view="photos" />
      </ReadBlock>
    </template>

    <!-- 几张合成的一条：每一张各列一行，点开哪张才读哪张。 -->
    <section v-if="event.parts" class="activity-detail__section">
      <UiFold v-for="part in event.parts" :key="part.key" :note="part.amount === null ? '' : money(part.amount)" @toggle="opened.add(part.key)">
        <template #title><span>{{ part.text.startsWith(part.customerName || ' ') ? '' : part.customerName }} {{ part.text }}</span><Badge v-if="part.version !== '登记'" :theme="part.version === '作废' ? 'red' : 'amber'">{{ part.version }}</Badge></template>
        <ActivityDetail v-if="opened.has(part.key)" :event="part" />
      </UiFold>
    </section>

    <section v-if="remarks" class="activity-detail__section">
      <h3>备注</h3>
      <p>{{ remarks }}</p>
    </section>

    <section v-if="history.length" class="activity-detail__section">
      <h3>为什么改、谁改的</h3>
      <ReadBlock :reads="history" label="修改记录">
        <p v-if="!changes.length && !notes.length" class="activity-detail__mute">记下以后没人改过。</p>
        <ul v-else class="activity-detail__log">
          <li v-for="row in notes" :key="row.name"><time>{{ clock(row.at) }}</time><span>{{ row.who }}：{{ row.text }}</span></li>
          <li v-for="row in changes" :key="row.name">
            <time>{{ clock(row.creation) }}</time>
            <span>
              {{ person(row.owner) }} 改了：
              <template v-for="(change, index) in row.changed.slice(0, 6)" :key="index">
                <span class="activity-detail__change">{{ change.field ? `${change.label}：${change.from} → ${change.to}` : `${change.label}：${change.to}` }}</span>
              </template>
              <template v-if="row.changed.length > 6">等 {{ row.changed.length }} 处</template>
            </span>
          </li>
        </ul>
      </ReadBlock>
    </section>

    <!-- 走全站同一张单据卡：以前收款、销售、发货只跳到当天的销售列表，客户看不到这一张，也找不到作废。 -->
    <p v-if="event.name" class="activity-detail__open"><Button variant="outline" size="md" @click="openErpDocument(event.doctype, event.name)">打开这张单</Button></p>
  </EventCard>
</template>

<style scoped>
.activity-detail { width: 100%; max-width: 880px; }
/* 金额、单价、数量一律不换行：断成两行会看错数（190 断成 19 和 0）；列不够宽让品名那一列换行。 */
.activity-detail__num { font-variant-numeric: tabular-nums; white-space: nowrap; }
.activity-detail__num.red { color: var(--ds-danger); }
.activity-detail__section { display: grid; gap: var(--ds-space-2); }
.activity-detail__section h3 { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.activity-detail__section p { margin: 0; }
.activity-detail__log { display: grid; gap: 6px; margin: 0; padding: 0; list-style: none; }
/* 全站手机表格至少 500 宽要横着拖；这里的明细栏少，按屏幕宽排（#4863）。 */
.activity-detail__table { width: 100%; min-width: 0; border-collapse: collapse; text-align: left; overflow-wrap: anywhere; }
.activity-detail__table caption { text-align: left; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.activity-detail__table :deep(:is(th, td)) { padding: 6px; border-bottom: 1px solid var(--ds-line); }
.activity-detail__table :deep(th) { font-weight: var(--ds-weight-medium); }
.activity-detail__goods .activity-detail__split td { border-bottom: 0; }
.activity-detail__goods .activity-detail__rejected td { padding-top: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.activity-detail__log li { display: grid; grid-template-columns: 5.5rem minmax(0, 1fr); gap: var(--ds-space-2); }
.activity-detail__log time { color: var(--ds-muted); font-variant-numeric: tabular-nums; }
.activity-detail__mute { margin: 0; color: var(--ds-muted); }
.activity-detail__change { display: block; color: var(--ds-secondary); overflow-wrap: anywhere; }
.activity-detail__open { margin: 0; }
</style>
