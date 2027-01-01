// 接一个连接器要的状态和动作：哪种接法、走哪几步、存好以后等第一条、停用。连接器页和总管聊天里的流程卡共用这一份。
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { snapshotDateTime } from '@bizhub-shared/snapshotFreshness'
import { prepareWecomArchive, removeWebKey, testWebKey } from '../../api'
import { requestCardAction } from '../../composables/useCardActions'
import { errorText, turn, type Connectors, type Field, type Live, type Step } from './connectors'

export function useConnectorSetup(props: { item: Live; data: Connectors; readOnly: boolean }) {
  const about = computed(() => props.item.about)
  const row = computed(() => props.item.row)
  // 刚填好的那半分钟，收件程序还没轮到它：先写“正在连”，轮到了照实显示。
  const fresh = ref(false)
  const state = computed(() => (fresh.value && props.item.state === 'empty' ? 'waiting' : props.item.state))
  const linked = computed(() => !['empty', 'closed'].includes(state.value))
  const canEdit = computed(() => !props.readOnly && props.data.admin.value)
  const canFill = computed(() => canEdit.value && props.item.state !== 'closed' && props.item.key?.state !== 'server')

  const cannotFill = computed(() => (props.item.state === 'closed' ? props.item.note : props.readOnly ? '这里只能看，要填请用电脑上的管理员账号打开' : '要管理员的账号才能填'))

  // 有几种接法的（Kimi 两种钥匙、几家邮箱），先选一种再给那一种的步骤。
  const way = ref(0)
  watch(() => props.item.key?.base_url, address => {
    const ways = about.value.ways ?? []
    const at = ways.findIndex(one => one.fill?.other_model_base_url === address)
    if (address) way.value = at < 0 ? ways.length - 1 : at  // 接着的是哪一家，就先摆哪一家的步骤；都不是就是“别的”
  }, { immediate: true })
  const steps = computed(() => about.value.ways?.[way.value]?.steps ?? about.value.steps ?? [])
  const tip = computed(() => about.value.ways?.[way.value]?.note)
  const server = computed(() => about.value.ways?.[way.value]?.server)
  const model = computed(() => props.item.key?.model || props.data.uses.value.find(use => use.connector === about.value.key)?.model || '')
  // 先替他填好：选中那一家的接口地址；还是原来那一家的话，地址、型号照现在的，钥匙不换就空着。
  const kept = computed(() => {
    const address = props.item.key?.state === 'saved' && props.item.key.base_url
    return address && [undefined, address].includes(about.value.ways?.[way.value]?.fill?.other_model_base_url) ? address : ''
  })
  const fill = computed(() => (kept.value ? { other_model_base_url: kept.value, other_model_id: model.value } : about.value.ways?.[way.value]?.fill))
  const fields = computed<Field[]>(() => [
    ...(about.value.fields ?? props.item.key?.fields.map(field => {
      const secret = /key|secret/.test(field.key)
      const optional = secret && Boolean(kept.value)
      return { ...field, hint: optional ? '不换就空着' : about.value.hints?.[field.key], secret, optional }
    }) ?? []),
    ...(server.value === '' ? [{ key: 'server', label: '收信服务器', hint: 'imap 开头的地址' }] : []),
  ])
  // 步骤里没写在哪一步填的，格子放在最后。
  const walk = computed<Step[]>(() => (steps.value.some(step => step.form || step.scan) || !fields.value.length ? steps.value
    : [...steps.value, { t: about.value.form || '贴进这里', form: true }]))

  const busy = ref('')
  const said = ref<{ ok: boolean; text: string } | null>(null)
  async function run(what: string, work: () => Promise<string>, fallback = '没办成，请再试一次') {
    busy.value = what
    said.value = null
    try { said.value = { ok: true, text: await work() } } catch (error) { said.value = { ok: false, text: errorText(error, fallback) } } finally {
      busy.value = ''
      void props.data.refresh()
    }
  }

  // 收件的“通不通”要真收到一条才算：发一条，这里每 4 秒看一次，最多等 3 分钟。
  const newest = computed(() => [row.value?.last_message_at, ...(row.value?.groups ?? []).map(group => group.at)].filter(Boolean).sort((a, b) => Date.parse(b!) - Date.parse(a!))[0] ?? '')
  const waiting = ref(false)
  let timer = 0
  onBeforeUnmount(() => window.clearTimeout(timer))
  function settle(times = 15) {
    timer = window.setTimeout(async () => {
      await props.data.refresh().catch(() => undefined)
      if (times && ['empty', 'waiting'].includes(props.item.state)) settle(times - 1)
      else fresh.value = false
    }, 4000)
  }
  function waitForOne() {
    const before = newest.value
    const until = Date.now() + 180_000
    window.clearTimeout(timer)
    waiting.value = true
    const look = async () => {
      await props.data.refresh().catch(() => undefined)
      if (newest.value !== before) {
        waiting.value = false
        const group = row.value?.groups?.find(item => item.at === newest.value)
        said.value = { ok: true, text: `收到了（${snapshotDateTime(newest.value)}），这一路是通的。${group && !group.enabled ? '这个群还没打开，打开下面的开关才会读它的单子' : ''}` }
      } else if (Date.now() > until) {
        waiting.value = false
        said.value = { ok: false, text: '等了三分钟，还没收到。照“断了怎么办”和“常见问题”看一遍，再点“试一下”' }
      } else timer = window.setTimeout(look, 4000)
    }
    timer = window.setTimeout(look, 4000)
  }

  const test = () => run('try', async () => {
    const { message } = await testWebKey(about.value.key)
    if (about.value.try) waitForOne()
    return message
  })
  const pullBank = () => run('bank', async () => (await testWebKey(about.value.key, 'bank')).message)
  function stored(message: string) {
    said.value = { ok: true, text: message }
    void props.data.refresh()
    fresh.value = true
    if (about.value.try) waitForOne()
    else settle()
  }
  // 平台不让这家公司扫码建：原因写在上面，步骤换回手工的。
  function byHand(why: string) {
    said.value = { ok: false, text: why }
    way.value = 0
  }

  const register = ref<{ address: string; public_key: string } | null>(null)
  const prepare = () => run('register', async () => {
    register.value = await prepareWecomArchive()
    return '两样都在下面，抄过去再往下做'
  }, '没取到地址和公钥，请再试一次')

  const off = () => requestCardAction({
    title: `停用${about.value.name}`, description: about.value.off, fields: [], confirmLabel: '停用',
    run: async () => {
      const message = row.value?.switch ? (await turn(props.item, false), '停用了') : (await removeWebKey(about.value.key)).message
      said.value = { ok: true, text: message }
      window.clearTimeout(timer)
      waiting.value = false
      await props.data.refresh()
    },
  })
  const on = () => run('on', async () => { await turn(props.item, true); return ({ plugin: '重新打开了，到点自己会去取', pack: '打开了' } as Record<string, string>)[about.value.block] ?? '重新打开了，半分钟内会连上' })
  const canStop = computed(() => canEdit.value && linked.value && props.item.state !== 'off' && Boolean(row.value?.switch || ((about.value.block === 'model' || about.value.fields) && canFill.value)))

  return { about, row, state, linked, canEdit, canFill, cannotFill, way, walk, tip, server, model, fill, fields,
    busy, said, run, newest, waiting, waitForOne, test, pullBank, stored, byHand, register, prepare, off, on, canStop }
}
export type ConnectorSetup = ReturnType<typeof useConnectorSetup>
