<script setup lang="ts">
// 一个连接器的页：没接时从上到下照着做完就通；接上以后先看通不通、收哪些群，教程收在“换”的后面。
import { computed, ref } from 'vue'
import { Switch } from 'frappe-ui'
import { desktopNotificationBridge } from '@bizhub-shared/pwaNotifications'
import { snapshotDateTime } from '@bizhub-shared/snapshotFreshness'
import { chooseKeyModel, setConnectorSwitch } from '../../api'
import { actorDisplayName } from '../../utils/businessText'
import UiButton from '../ui/UiButton.vue'
import UiCard from '../ui/UiCard.vue'
import UiFold from '../ui/UiFold.vue'
import UiTabs from '../ui/UiTabs.vue'
import UiTag from '../ui/UiTag.vue'
import ConnectorSteps from './ConnectorSteps.vue'
import IntakeGroups from './IntakeGroups.vue'
import MailboxList from './MailboxList.vue'
import OfficeDrop from './OfficeDrop.vue'
import { MEANING, type Connectors, type Live } from './connectors'
import { useConnectorSetup } from './connectorSetup'

const props = defineProps<{ item: Live; data: Connectors; readOnly: boolean }>()
const setup = useConnectorSetup(props)
const { about, row, state, linked, canEdit, canFill, way, walk, tip, model, fields, busy, said, run, newest, waiting, off, on, canStop } = setup
const again = ref(false)
// 填好以后还有几步的（发布、拉进群），收到第一条之前教程一直留着。
const halfway = computed(() => linked.value && canFill.value && props.item.state !== 'off' && Boolean(about.value.try) && !newest.value)
const showSteps = computed(() => walk.value.length > 0 && (!linked.value || again.value || halfway.value || Boolean(about.value.built_in)))

const facts = computed(() => [
  { t: '接上能', d: about.value.gain },
  ...(linked.value && !about.value.built_in ? [
    { t: '现在用来', d: props.item.use },
    { t: '型号', d: models.value.length > 1 && canFill.value ? '' : model.value },
    { t: '最近收到', d: about.value.block === 'in' ? snapshotDateTime(newest.value) : '' },
    { t: '最近发过', d: about.value.key === 'boss_wechat' ? snapshotDateTime(row.value?.last_message_at) : '' },
    { t: '上次成功', d: about.value.block === 'plugin' ? snapshotDateTime(row.value?.last_success_at) : '' },
    { t: '什么时候取', d: row.value?.schedule },
    { t: '钥匙', d: props.item.key?.state === 'server' ? '写在服务器配置里，要换请找装系统的人'
      : props.item.key?.saved_at ? `${actorDisplayName(props.item.key.saved_by)} ${snapshotDateTime(props.item.key.saved_at)} 填的` : '' },
    { t: '留意', d: props.item.key?.note },
  ] : [{ t: '先准备', d: about.value.need }]),
].filter(fact => fact.d))

const popup = desktopNotificationBridge()
const canTry = computed(() => (about.value.key === 'popup' ? Boolean(popup) : canEdit.value && Boolean(props.item.key) && linked.value && props.item.state !== 'off'))
const tryIt = () => (about.value.key !== 'popup' ? setup.test() : run('try', async () => {
  await popup!.showNotification({ title: '试一条：看到这个，就说明弹得出来', path: '/customize/connectors?open=popup' })
  return '弹了一条，看电脑右下角'
}))
function saved(message: string) {
  setup.stored(message)
  again.value = false
  void mailboxes.value?.reload()
}
const mailboxes = ref<InstanceType<typeof MailboxList> | null>(null)

const models = computed(() => (props.item.key?.state === 'saved' && props.item.channel?.picture_models) || [])
function chooseModel(event: Event) {
  const box = event.target as HTMLSelectElement
  const wanted = box.value
  box.value = model.value  // 试通了、重读回来才变
  void run('model', async () => (await chooseKeyModel(about.value.key, wanted)).message)
}

const toggle = (key: string, enabled: boolean) => run(key, async () => { await setConnectorSwitch({ key, enabled }); return enabled ? '打开了' : '关掉了' })
</script>

<template>
  <div class="connector">
    <UiCard :title="about.name">
      <template #head><UiTag :meaning="MEANING[state]">{{ state === item.state ? item.status : '正在连' }}</UiTag></template>
      <p v-if="item.note" class="connector__said" :class="{ 'connector__said--failed': item.state === 'error' }">{{ item.note }}</p>
      <dl class="connector__facts">
        <template v-for="fact in facts" :key="fact.t"><dt>{{ fact.t }}</dt><dd>{{ fact.d }}</dd></template>
        <template v-if="linked && models.length > 1 && canFill">
          <dt>型号</dt>
          <dd><select :value="model" :disabled="Boolean(busy)" aria-label="用哪个型号" @change="chooseModel"><option v-for="id in models" :key="id" :value="id">{{ id }}</option></select></dd>
        </template>
        <template v-if="!linked && about.cost">
          <dt>花费</dt>
          <dd>{{ about.cost.t }} <UiButton v-if="about.cost.link" :href="about.cost.link[1]" target="_blank" rel="noopener">{{ about.cost.link[0] }}</UiButton></dd>
        </template>
      </dl>
      <label v-for="one in row?.toggles" :key="one.key" class="connector__toggle">
        <span>{{ one.label }}</span>
        <Switch :model-value="one.enabled" :disabled="readOnly || Boolean(busy)" :aria-label="one.label" @update:model-value="toggle(one.key, $event)" />
      </label>
      <div v-if="canTry || canStop || (item.state === 'off' && canEdit) || (linked && canFill && walk.length && !about.built_in)" class="connector__acts">
        <UiButton v-if="canTry" :disabled="Boolean(busy)" @click="tryIt">{{ busy === 'try' ? '正在试…' : about.key === 'popup' ? '弹一条试试' : '试一下' }}</UiButton>
        <UiButton v-if="item.state === 'off' && canEdit && row?.switch" variant="primary" :disabled="Boolean(busy)" @click="on">重新打开</UiButton>
        <UiButton v-if="linked && canFill && fields.length && !about.built_in && !halfway" @click="again = !again">{{ again ? '先不换了' : about.key === 'mail' ? '再加一个邮箱' : '换钥匙' }}</UiButton>
        <UiButton v-if="canStop" @click="off">停用</UiButton>
      </div>
      <p v-if="busy === 'model'" class="connector__said" role="status">正在让新型号看一张图，看得清才换…</p>
      <p v-if="said" class="connector__said" :class="{ 'connector__said--failed': !said.ok }" role="status">{{ said.text }}</p>
      <p v-if="waiting" class="connector__said" role="status">{{ about.try }}正在等，收到了这里会说…</p>
    </UiCard>

    <IntakeGroups v-if="linked && row?.groups" :channel="about.key" :groups="row.groups" :can-edit="canEdit" @changed="data.refresh()" />
    <UiCard v-if="linked && about.use" title="接通以后怎么用"><ConnectorSteps :steps="about.use" /></UiCard>
    <MailboxList v-if="about.key === 'mail' && canFill" ref="mailboxes" @changed="data.refresh()" />
    <OfficeDrop v-if="about.key === 'office_folder' && !readOnly && item.state !== 'off'" @sent="data.refresh()" />

    <UiCard v-if="about.broken && ['notice', 'error'].includes(item.state)" title="断了怎么办" :subtitle="about.lost"><ConnectorSteps :steps="about.broken" /></UiCard>

    <UiCard v-if="showSteps" :title="about.built_in ? '怎么用' : '一步步来'">
      <div v-if="about.ways" class="connector__ways">
        <span>{{ about.ways_title }}</span>
        <UiTabs :tabs="about.ways.map((one, index) => ({ key: String(index), label: one.name }))" :model-value="String(way)" :aria-label="about.ways_title || ''" @update:model-value="way = Number($event)" />
      </div>
      <p v-if="tip" class="connector__said">{{ tip.t }} <UiButton v-if="tip.link" :href="tip.link[1]" target="_blank" rel="noopener">{{ tip.link[0] }}</UiButton></p>
      <ConnectorSteps :steps="walk" :setup="setup" @saved="saved" />
    </UiCard>

    <UiCard v-if="about.broken && (item.state === 'ok' || item.state === 'waiting') || about.faq?.length" title="常见问题">
      <UiFold v-if="about.broken && ['ok', 'waiting'].includes(item.state)" title="断了怎么办">
        <p v-if="about.lost" class="connector__said">{{ about.lost }}</p>
        <ConnectorSteps :steps="about.broken" />
      </UiFold>
      <UiFold v-for="[question, answer] in about.faq" :key="question" :title="question"><p class="connector__said">{{ answer }}</p></UiFold>
    </UiCard>
  </div>
</template>

<style scoped>
.connector { display: grid; gap: var(--ds-space-3); min-width: 0; }
.connector__facts { display: grid; grid-template-columns: 76px minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-3); margin: 0; font-size: var(--ds-fs-caption); line-height: 1.6; }
.connector__facts dt { color: var(--ds-muted); }
.connector__facts dd { margin: 0; overflow-wrap: anywhere; }
.connector__facts select { max-width: 100%; min-height: 32px; padding: 0 var(--ds-space-2); border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; }
.connector__toggle { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-3); margin-top: var(--ds-space-3); padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); font-size: var(--ds-fs-body); }
.connector__acts { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); margin-top: var(--ds-space-4); }
.connector__said { margin: var(--ds-space-3) 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); line-height: 1.6; overflow-wrap: anywhere; }
.connector__said:first-child { margin-top: 0; }
.connector__said--failed { color: var(--ds-danger); }
.connector__ways { display: grid; justify-items: start; gap: var(--ds-space-2); margin-bottom: var(--ds-space-4); color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
</style>
