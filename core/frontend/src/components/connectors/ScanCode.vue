<script setup lang="ts">
// 扫码建机器人：点一下出码，手机扫完确认，后台自己把编号和密钥验过存好；这里只画码、等结果。
import { onBeforeUnmount, ref } from 'vue'
import { call } from 'frappe-ui'
import { finishKeyScan, startKeyScan } from '../../api'
import { isReactivePhoneSurface } from '../settings/settingsSurface'
import UiButton from '../ui/UiButton.vue'
import { errorText } from './connectors'

const props = defineProps<{ target: string }>()
const emit = defineEmits<{ start: []; saved: [message: string]; unsupported: [why: string] }>()
const picture = ref('')
const busy = ref(false)
const failed = ref('')
let timer = 0
let gone = false
onBeforeUnmount(() => { gone = true; window.clearTimeout(timer) })

let renewed = 0
function ask() {
  emit('start')
  renewed = 0
  void show()
}
async function show() {
  window.clearTimeout(timer)
  busy.value = true
  failed.value = picture.value = ''
  try {
    const { url } = await startKeyScan(props.target)
    picture.value = `data:image/svg+xml;base64,${await call<string>('bizhub_erp.connectors.scan_picture', { url })}`
    if (!gone) wait()
  } catch (error) { stopped(error, '没出成码，请再试一次') } finally { busy.value = false }
}
// 网络偶尔断一下、平台刚建好还没认得，都会报一次错；连着三次才当真。
function wait(misses = 0) {
  timer = window.setTimeout(async () => {
    try {
      const { message } = await finishKeyScan(props.target)
      if (gone) return
      if (!message) return wait()
      picture.value = ''
      emit('saved', message)
    } catch (error) {
      if (gone) return
      const status = (error as { response?: { status?: number } }).response?.status
      if (status === 410 && renewed++ < 5) return void show()  // 过期了自己换一张，换了五张还没人扫就停
      if (misses < 2 && status !== 410 && status !== 422) return wait(misses + 1)
      stopped(error, '没接上，请再扫一次')
    }
  }, 3000)
}
function stopped(error: unknown, fallback: string) {
  picture.value = ''
  const why = errorText(error, fallback)
  if ((error as { response?: { status?: number } }).response?.status === 422) emit('unsupported', why)
  else failed.value = why
}
</script>

<template>
  <div class="scan">
    <img v-if="picture" :src="picture" alt="建机器人的二维码" />
    <p v-if="picture" role="status"><template v-if="isReactivePhoneSurface()">就用这部手机办：先截图，再到那边的“扫一扫”里选相册里的这张。</template>扫完、确认好，这里会自己接上。码过期了会自己换一张。</p>
    <p v-if="failed" class="scan__failed" role="alert">{{ failed }}</p>
    <UiButton :variant="picture ? 'secondary' : 'primary'" :disabled="busy" @click="ask">{{ busy ? '正在出码…' : picture ? '换一张' : '扫码接上' }}</UiButton>
  </div>
</template>

<style scoped>
.scan { display: grid; justify-items: start; gap: var(--ds-space-2); margin-top: var(--ds-space-2); }
.scan img { width: 280px; max-width: 100%; aspect-ratio: 1; border-radius: var(--ds-radius); background: #fff; }
.scan p { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); line-height: 1.6; }
.scan .scan__failed { padding: var(--ds-space-2) var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-danger-bg); color: var(--ds-danger); overflow-wrap: anywhere; }
</style>
