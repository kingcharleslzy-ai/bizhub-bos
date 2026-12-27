<script setup lang="ts">
import { computed, ref } from 'vue'
import { CARD_CHIPS, type CardChip, type ConfirmCardView } from '../directorSession'
import UiFold from './ui/UiFold.vue'

// 总监对话里的“请所有者确认”卡片。卡片本身不写库：确认后由父组件用当前登录身份
// 调现有待办处理/保存入口，结果写回 state/message。
const props = defineProps<{ confirm: ConfirmCardView }>()
const emit = defineEmits<{ (event: 'confirm', acknowledged: boolean): void; (event: 'dismiss'): void; (event: 'undo'): void }>()

const acknowledged = ref(false)
const card = computed(() => props.confirm.card)
const state = computed(() => props.confirm.state)
const open = computed(() => state.value === 'pending' || state.value === 'failed')
const needsAck = computed(() => card.value.kind !== 'work_item_action' && card.value.warnings.length > 0)

const isCreate = computed(() => card.value.kind === 'business_edit' ? Boolean(card.value.create)
  : card.value.kind === 'customize' && card.value.steps.every(step => step.op === 'create'))
const stepCount = computed(() => card.value.kind === 'business_edit' ? card.value.steps || 0 : 0)
const plain = computed(() => (isCreate.value && !stepCount.value) || card.value.changes?.every(row => row.before == null)) // 没有“改之前”的，只列项目和内容
const chip = computed<CardChip>(() => {
  if (!card.value.can_confirm && state.value === 'pending') return { text: '只读', tone: '' }
  if (state.value === 'done' && stepCount.value) return { text: '已办妥', tone: 'ok' }
  if (state.value === 'done' && isCreate.value) return { text: '已新建', tone: 'ok' }
  return CARD_CHIPS[state.value]
})
const reference = computed(() => card.value.kind === 'business_edit' ? card.value.row_label : '')
const confirmLabel = computed(() => (
  card.value.kind === 'work_item_action'
    ? `确认：${card.value.action.label}`
    : isCreate.value
      ? stepCount.value ? `一次确认 ${stepCount.value} 步` : '确认新建'
      : '确认修改'
))
const dismissLabel = computed(() => (
  card.value.kind === 'work_item_action' ? '先不处理' : stepCount.value ? '不提交' : isCreate.value ? '不新建' : '不改'
))
const resultTone = computed(() => (state.value === 'done' ? 'ok' : state.value === 'dismissed' || state.value === 'undone' ? 'muted' : 'danger'))

function display(value: unknown): string {
  if (value === null || value === undefined || value === '') return '空'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (Array.isArray(value)) return value.map(display).join('、') || '空'
  if (typeof value === 'object') {
    const labels: Record<string, string> = {
      reference_doctype: '关联单据', reference_name: '原单号', allocated_amount: '核销金额',
      total_amount: '原单总额', outstanding_amount: '未结金额',
      item_code: '货品', item_name: '品名', qty: '数量', uom: '单位', rate: '单价', amount: '金额',
      date: '日期', warehouse: '仓库', batch_no: '批号', account: '科目', debit: '借方', credit: '贷方',
      row: '行号', description: '说明',
    }
    const entries = Object.entries(value).filter(([, item]) => item !== null && item !== undefined && item !== '')
    const known = entries.filter(([key]) => Object.prototype.hasOwnProperty.call(labels, key))
    const shown = known.length ? known.map(([key, item]) => `${labels[key]} ${display(item)}`) : entries.map(([key, item]) => `${key}: ${display(item)}`)
    return shown.join('，') || '空'
  }
  return String(value)
}
</script>

<template>
  <div class="confirm-card" :aria-label="card.title">
    <div class="confirm-card__head">
      <strong>{{ card.title }}</strong>
      <span class="confirm-card__chip" :class="chip.tone && `confirm-card__chip--${chip.tone}`">{{ chip.text }}</span>
      <span class="confirm-card__ref">{{ reference }}</span>
    </div>
    <p v-if="card.advice" class="confirm-card__who">{{ card.advice }}</p>

    <template v-if="card.kind === 'work_item_action'">
      <dl class="confirm-card__answer">
        <template v-if="card.about"><dt>哪件事</dt><dd>{{ card.about }}</dd></template>
        <dt>怎么处理</dt><dd>{{ card.action.label }}</dd>
        <template v-if="card.note"><dt>补充的话</dt><dd>{{ card.note }}</dd></template>
        <template v-for="change in card.changes || []" :key="change.label"><dt>{{ change.label }}</dt><dd>{{ display(change.before) }} → {{ display(change.after) }}</dd></template>
        <dt>你的原话</dt><dd>“{{ card.owner_quote }}”</dd>
      </dl>
    </template>
    <template v-else>
      <div class="confirm-card__diff">
        <table :class="{ 'confirm-card__steps': stepCount }">
          <thead>
            <tr v-if="plain"><th>项目</th><th>内容</th></tr>
            <tr v-else><th>项目</th><th>现在</th><th>改成</th></tr>
          </thead>
          <tbody>
            <tr v-for="(change, index) in card.changes.filter(row => !row.more)" :key="index">
              <td>{{ change.label }}</td>
              <td v-if="!plain && change.before != null" class="confirm-card__before">{{ display(change.before) }}</td>
              <td class="confirm-card__after" :colspan="plain || change.before != null ? 1 : 2">{{ display(change.after) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <UiFold v-if="card.changes.some(row => row.more)" title="看明细">
        <dl class="confirm-card__answer confirm-card__more">
          <template v-for="(change, index) in card.changes.filter(row => row.more)" :key="index"><dt>{{ change.label }}</dt><dd>{{ display(change.after) }}</dd></template>
        </dl>
      </UiFold>
      <div v-if="needsAck && open" class="confirm-card__impact">
        <span v-for="warning in card.warnings" :key="warning">{{ warning }}</span>
        <label v-if="card.can_confirm"><input v-model="acknowledged" type="checkbox"> 我知道了</label>
      </div>
      <p class="confirm-card__who">你的原话：“{{ card.owner_quote }}”</p>
    </template>

    <template v-if="open">
      <p class="confirm-card__who">
        {{ card.can_confirm ? '以你当前登录的账号提交' : '当前账号没有这项权限，只能查看；请换有权限的账号操作' }}
      </p>
      <p v-if="state === 'failed' && confirm.message" class="confirm-card__result confirm-card__result--danger">{{ confirm.message }}</p>
      <div v-if="card.can_confirm" class="confirm-card__actions">
        <button
          type="button"
          class="confirm-card__primary"
          :disabled="needsAck && !acknowledged"
          @click="emit('confirm', acknowledged)"
        >{{ confirmLabel }}</button>
        <button type="button" @click="emit('dismiss')">{{ dismissLabel }}</button>
      </div>
    </template>
    <div v-else-if="state === 'submitting'" class="confirm-card__actions">
      <button type="button" class="confirm-card__primary" disabled>正在提交</button>
    </div>
    <div v-else-if="state === 'unverified'" class="confirm-card__actions">
      <span>{{ confirm.message || '还没核实结果，请勿重复提交。' }}</span>
      <button type="button" @click="emit('confirm', false)">重新核对</button>
    </div>
    <template v-else>
      <p class="confirm-card__result" :class="`confirm-card__result--${resultTone}`">{{ confirm.message }}</p>
      <div v-if="confirm.undo?.length" class="confirm-card__actions"><button type="button" @click="emit('undo')">撤回</button></div>
    </template>
  </div>
</template>

<style scoped>
.confirm-card {
  display: grid;
  gap: 10px;
  max-width: 100%;
  padding: 12px;
  border: 1px solid var(--wb-line);
  border-radius: 8px;
  background: var(--wb-panel);
  color: var(--wb-text);
  font-size: 13px;
}
.confirm-card__head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 10px; }
.confirm-card__head strong { font-size: 14px; }
.confirm-card__chip {
  display: inline-flex;
  align-items: center;
  min-height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  background: var(--wb-accent-soft);
  color: var(--wb-muted);
  font-size: 11px;
  font-weight: 700;
}
.confirm-card__chip--warn { background: var(--wb-amber-soft); color: var(--wb-amber); }
.confirm-card__chip--ok { background: var(--wb-green-soft); color: var(--wb-green); }
.confirm-card__chip--danger { background: var(--wb-red-soft); color: var(--wb-red); }
.confirm-card__ref { margin-left: auto; color: var(--wb-muted); font-size: 12px; font-variant-numeric: tabular-nums; }
.confirm-card__answer { display: grid; grid-template-columns: 72px minmax(0, 1fr); gap: 4px 10px; margin: 0; }
.confirm-card__more { grid-template-columns: 38% minmax(0, 1fr); }
.confirm-card__answer dt { color: var(--wb-muted); }
.confirm-card__answer dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
.confirm-card__diff { overflow-x: auto; border: 1px solid var(--wb-line-soft); border-radius: 6px; }
/* 手机上全站表格最窄 500（App.vue），卡里不跟：不然“改成”那一栏被挤到屏幕外，点确认时看不见。 */
.confirm-card__diff table { width: 100%; min-width: 0; border-collapse: collapse; font-variant-numeric: tabular-nums; }
.confirm-card__steps { table-layout: fixed; }
.confirm-card__steps th:first-child { width: 38%; }
.confirm-card__steps td { vertical-align: top; line-height: 1.6; }
.confirm-card__diff th, .confirm-card__diff td { padding: 6px 9px; border-bottom: 1px solid var(--wb-line-soft); text-align: left; overflow-wrap: anywhere; }
.confirm-card__diff th { background: var(--wb-panel-soft); color: var(--wb-muted); font-size: 11px; white-space: nowrap; }
/* 后两栏字多时头一栏会被挤成一行一个字，留够四个字。 */
.confirm-card__diff td:first-child { min-width: 6em; }
.confirm-card__diff tr:last-child td { border-bottom: 0; }
.confirm-card__before { color: var(--wb-muted); text-decoration: line-through; white-space: pre-line; }
.confirm-card__after { font-weight: 700; white-space: pre-line; }
.confirm-card__impact {
  display: grid;
  gap: 6px;
  padding: 8px 10px;
  border-left: 3px solid var(--wb-amber);
  border-radius: 0 6px 6px 0;
  background: var(--wb-amber-soft);
  color: var(--wb-amber);
  font-size: 12.5px;
}
.confirm-card__impact label { display: flex; gap: 7px; align-items: flex-start; color: var(--wb-text); }
.confirm-card__who { margin: 0; color: var(--wb-muted); font-size: 12px; overflow-wrap: anywhere; }
.confirm-card__actions { display: flex; flex-wrap: wrap; gap: 8px; }
.confirm-card__actions button {
  min-height: 32px;
  padding: 0 13px;
  border: 1px solid var(--wb-line);
  border-radius: 6px;
  background: var(--wb-panel);
  color: var(--wb-text);
  font: inherit;
  cursor: pointer;
}
.confirm-card__actions .confirm-card__primary { border-color: var(--wb-accent); background: var(--wb-accent); color: var(--wb-panel); font-weight: 700; }
.confirm-card__actions button:disabled { opacity: 0.45; cursor: not-allowed; }
.confirm-card__result { margin: 0; padding: 8px 10px; border-radius: 6px; }
.confirm-card__result--ok { background: var(--wb-green-soft); color: var(--wb-green); }
.confirm-card__result--danger { background: var(--wb-red-soft); color: var(--wb-red); }
.confirm-card__result--muted { background: var(--wb-panel-soft); color: var(--wb-muted); }
.mobile-surface .confirm-card { background: var(--ds-card); border: 0; border-radius: var(--ds-radius-card); padding: 16px; }
.mobile-surface .confirm-card__impact label { display: flex; align-items: center; gap: 8px; min-height: 44px; }
.mobile-surface .confirm-card__actions { display: flex; flex-wrap: wrap; gap: 10px; }
.mobile-surface .confirm-card__actions button { flex: 1 1 104px; min-height: 46px; height: auto; border-radius: 16px; }
</style>
