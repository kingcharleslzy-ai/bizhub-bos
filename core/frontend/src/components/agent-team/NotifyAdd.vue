<script setup lang="ts">
// 主动发消息 → 加一个人：先填“叫他”（空着就用对方微信昵称）、点“生成配对码”调 start_person；
// 第一步没加好友码时直接用现成附件上传存到“老板微信”单据，有图后可换；对上配对码后在平板改备注、点“发一条试试”（verify_person），
// 真发到了才算加好，再勾收哪几样、能不能问总管，经 save_messages 存进账本。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Alert, Button, Checkbox, ErrorMessage, Switch, TabButtons, TextInput } from 'frappe-ui'
import UiCard from '../ui/UiCard.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import UiPageHeader from '../ui/UiPageHeader.vue'
import CustomizeField from '../customize/CustomizeField.vue'
import ConnectorSteps from '../connectors/ConnectorSteps.vue'
import CopyText from '../connectors/CopyText.vue'
import FileDrop from '../intake/FileDrop.vue'
import type { Step } from '../connectors/connectors'
import { attachOriginal } from '@/erpnext/entry'
import {
  channelName, cloneTo, loaded, loadError, loading, loadMessages, messages, officialError, personStatus, savePatch, saving,
  startPerson, verifyPerson, type KindPatch, type PairingStart, type PairingStatus,
} from './notifyMessages'

const route = useRoute()
const router = useRouter()
const name = ref('')
const channel = ref('')
const pairing = ref<PairingStart | null>(null)
const needRemark = ref<PairingStatus | null>(null)
const paired = ref<PairingStatus | null>(null)
const status = ref<'idle' | 'starting' | 'waiting' | 'expired'>('idle')
const startError = ref('')
const uploadingQr = ref(false)
const uploadError = ref('')
const qrPicker = ref<HTMLInputElement>()
const verifying = ref(false)
const verifyError = ref('')
const kinds = ref<string[]>([])
const ask = ref(false)
let pollTimer = 0
let seq = 0
const stopPoll = () => { window.clearTimeout(pollTimer); pollTimer = 0 }

function reset() {
  seq++
  stopPoll()
  pairing.value = null; needRemark.value = null; startError.value = ''; uploadError.value = ''; verifyError.value = ''; status.value = 'idle'
}

async function poll(code: string, run: number) {
  if (run !== seq || pairing.value?.code !== code || paired.value || needRemark.value) return
  if (!document.hidden) {
    try {
      const res = await personStatus(code)
      if (run !== seq) return
      if (res.status === 'need_remark') { needRemark.value = res; stopPoll(); return }
      if (res.status === 'paired' && res.user) { paired.value = res; stopPoll(); void loadMessages(true); return }
      if (res.status === 'expired') { status.value = 'expired'; stopPoll(); return }
    } catch { /* 偶发网络抖动，下一次继续核对 */ }
  }
  pollTimer = window.setTimeout(() => void poll(code, run), 2500)
}

async function begin() {
  if (!channel.value) return
  stopPoll()
  const run = ++seq
  status.value = 'starting'; startError.value = ''; uploadError.value = ''; verifyError.value = ''; needRemark.value = null; paired.value = null; pairing.value = null
  try {
    const res = await startPerson(channel.value, name.value.trim())
    if (run !== seq) return
    pairing.value = res; status.value = 'waiting'
    pollTimer = window.setTimeout(() => void poll(res.code, run), 2500)
  } catch (error) {
    if (run === seq) { startError.value = officialError(error); status.value = 'idle' }
  }
}

async function uploadQr(files: File[]) {
  const file = files[0]
  const info = pairing.value
  if (!file || !info || uploadingQr.value) return
  if (!info.qr_doctype || !info.qr_docname) { uploadError.value = '还没有“老板微信”连接单据，请先重试生成配对码'; return }
  uploadingQr.value = true; uploadError.value = ''
  try {
    const url = await attachOriginal(info.qr_doctype, info.qr_docname, file, file.name)
    if (!url) throw new Error('二维码没传上，请再试一次')
    if (pairing.value === info) pairing.value = { ...info, qr: url }
  } catch (error) {
    uploadError.value = (error as Error).message || '二维码没传上，请再试一次'
  } finally {
    uploadingQr.value = false
  }
}
function onQrPick() {
  const files = qrPicker.value?.files ? Array.from(qrPicker.value.files) : []
  if (qrPicker.value) qrPicker.value.value = ''
  if (files.length) void uploadQr(files)
}

const remarkTitle = computed(() => needRemark.value?.remark || needRemark.value?.wechat_title || '')
async function verify() {
  const code = pairing.value?.code || needRemark.value?.code
  if (!code || verifying.value) return
  verifying.value = true; verifyError.value = ''
  try {
    const res = await verifyPerson(code)
    if (res.status === 'paired' && res.user) {
      paired.value = res; needRemark.value = null
      void loadMessages(true)
    } else {
      verifyError.value = '还没确认发到，请核对平板备注后再试'
    }
  } catch (error) {
    verifyError.value = officialError(error)
  } finally {
    verifying.value = false
  }
}

watch(() => messages.channels, (list) => {
  if (paired.value || needRemark.value) return
  if (!list.length) { channel.value = ''; reset(); return }
  if (!list.some((item) => item.channel === channel.value)) channel.value = list[0]!.channel
}, { deep: true, immediate: true })
watch(channel, () => { if (!paired.value && !needRemark.value) reset() })
onMounted(() => { void loadMessages() })
onBeforeUnmount(() => { seq++; stopPoll() })

const steps = computed<Step[]>(() => {
  const info = pairing.value
  const until = info?.expires_at ? `在 ${info.expires_at.slice(-5)} 前` : ''
  if (channel.value === 'wechat') return [
    { t: '请他用微信扫这个码，加好友', qr: info?.qr || '', slot: 'qr' },
    { t: '弹出“同意会话存档”时，请他点同意' },
    { t: `请他${until}把下面的配对码发过来`, copy: info?.code || '' },
  ]
  return [{ t: `请他在${channelName(channel.value)}里找到“总管”` }, { t: `请他${until}把下面的配对码发过去`, copy: info?.code || '' }]
})

const done = computed(() => Boolean(paired.value?.user) && (kinds.value.length > 0 || ask.value))
async function add() {
  const who = paired.value
  if (!who?.user) return
  const patchKinds: KindPatch[] = []
  const undoKinds: KindPatch[] = []
  for (const kind of messages.kinds) {
    if (!kinds.value.includes(kind.key) || kind.to.some((row) => row.user === who.user)) continue
    const before = cloneTo(kind.to, kind.by_company)
    patchKinds.push({ key: kind.key, to: [...before, { user: who.user, companies: [], ...(kind.by_company ? { all_companies: true } : {}) }] })
    undoKinds.push({ key: kind.key, to: before })
  }
  const ok = await savePatch(`加上了${who.name || who.user}`,
    { ...(patchKinds.length ? { kinds: patchKinds } : {}), people: [{ user: who.user, can_ask: ask.value }] },
    { ...(undoKinds.length ? { kinds: undoKinds } : {}), people: [{ user: who.user, can_ask: false }] })
  if (ok) void router.replace({ query: { ...route.query, person: undefined } })
}
</script>

<template>
  <UiPageHeader title="加一个人" />
  <UiCard v-if="!loaded && (loadError || loading)">
    <UiEmpty :text="loadError || '正在读…'"><Button v-if="loadError" variant="outline" size="md" @click="loadMessages(true)">再读一次</Button></UiEmpty>
  </UiCard>
  <template v-else>
    <Alert v-for="problem in messages.problems" :key="problem" theme="red" :title="problem" />
    <UiCard v-if="!messages.channels.length && messages.problems.length">
      <UiEmpty text="现在拿不到发消息渠道，恢复后再加"><Button variant="outline" size="md" @click="loadMessages(true)">再读一次</Button></UiEmpty>
    </UiCard>
    <UiCard v-else-if="!messages.channels.length">
      <UiEmpty text="还没接能主动发消息的渠道，先接上飞书、钉钉或邮件"><Button variant="outline" size="md" route="/customize/connectors" icon-right="lucide-arrow-right">去连接器</Button></UiEmpty>
    </UiCard>
    <UiCard v-else>
      <CustomizeField v-if="!paired && !needRemark" label="叫他" for="add-name">
        <TextInput id="add-name" v-model="name" size="md" variant="outline" placeholder="空着就用对方微信昵称" :disabled="Boolean(pairing) || status === 'starting'" />
      </CustomizeField>
      <CustomizeField label="从哪儿收">
        <TabButtons v-if="!paired && !needRemark && messages.channels.length > 1" v-model="channel" aria-label="从哪儿收" :options="messages.channels.map((item) => ({ value: item.channel, label: item.name }))" />
        <p v-else>{{ channelName(channel) }}</p>
      </CustomizeField>
      <template v-if="startError">
        <Alert theme="red" :title="startError" />
        <div class="notify-add__actions"><Button variant="outline" size="md" @click="begin">重试</Button></div>
      </template>
      <div v-else-if="!pairing && !needRemark && !paired" class="notify-add__actions">
        <Button variant="solid" size="md" :disabled="status === 'starting'" @click="begin">{{ status === 'starting' ? '正在取配对码…' : '生成配对码' }}</Button>
      </div>
      <template v-else-if="needRemark">
        <CustomizeField label="现在"><p role="status">对上了：{{ needRemark.name || needRemark.code }}</p></CustomizeField>
        <CustomizeField label="改备注">
          <p>在平板的企业微信里，把他的备注改成「{{ remarkTitle }}」</p>
          <CopyText :text="remarkTitle" />
          <Alert v-if="verifyError" theme="red" :title="verifyError" />
        </CustomizeField>
        <div class="notify-add__actions">
          <Button variant="solid" size="md" :disabled="verifying" @click="verify">{{ verifying ? '正在发…' : '发一条试试' }}</Button>
          <Button variant="outline" size="md" :disabled="verifying" @click="begin">换一个配对码</Button>
        </div>
      </template>
      <template v-else>
        <CustomizeField v-if="pairing && !paired" label="对方本人做">
          <ConnectorSteps :steps="steps">
            <template #qr>
              <template v-if="pairing.qr">
                <input ref="qrPicker" type="file" accept="image/*" hidden @change="onQrPick" />
                <Button variant="ghost" size="xs" :disabled="uploadingQr" @click="qrPicker?.click()">{{ uploadingQr ? '正在上传…' : '换一张' }}</Button>
              </template>
              <FileDrop v-else class="notify-add__drop" accept="image/*" :button="uploadingQr ? '正在上传…' : '上传二维码'" :disabled="uploadingQr" @select="uploadQr">
                在平板的企业微信里打开“我的二维码”，截图或拍下来传到这里
              </FileDrop>
              <ErrorMessage :message="uploadError" />
            </template>
          </ConnectorSteps>
        </CustomizeField>
        <CustomizeField label="现在">
          <template v-if="paired"><p role="status">加好了：{{ paired.name || paired.user }}</p><Alert v-if="paired.warning" theme="amber" :title="paired.warning" /></template>
          <div v-else-if="status === 'expired'" class="notify-add__status"><p role="status">配对码已失效</p><Button variant="outline" size="md" @click="begin">换一个配对码</Button></div>
          <div v-else class="notify-add__status"><p role="status">等他发配对码…</p><Button variant="ghost" size="xs" @click="reset">重填名字</Button></div>
        </CustomizeField>
        <template v-if="paired">
          <CustomizeField label="收哪几样">
            <div class="notify-add__kinds">
              <Checkbox v-for="kind in messages.kinds" :key="kind.key" :label="kind.name" :disabled="saving" :model-value="kinds.includes(kind.key)"
                @update:model-value="(on: boolean) => { kinds = on ? [...kinds, kind.key] : kinds.filter((key) => key !== kind.key) }" />
            </div>
          </CustomizeField>
          <CustomizeField v-if="channel !== 'email'" label="能问总管">
            <Switch v-model="ask" :disabled="saving" :label="ask ? '能问' : '不能问'" />
            <p class="notify-add__note">打开后，他在微信里能问到公司所有的账。</p>
          </CustomizeField>
          <div class="notify-add__actions"><Button variant="solid" size="md" :disabled="saving || !done" @click="add">加上</Button></div>
        </template>
      </template>
    </UiCard>
  </template>
</template>

<style scoped>
.notify-add__drop { width: 100%; }
.notify-add__kinds { display: grid; grid-template-columns: repeat(auto-fill, minmax(9em, 1fr)); gap: var(--ds-space-2) var(--ds-space-4); }
.notify-add__status { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); }
.notify-add__actions { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); }
.notify-add__note { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
</style>
