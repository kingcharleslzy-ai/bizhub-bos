<script setup lang="ts">
// 电视遥控器：按住语音键说话，说的是哪一页就切过去，对不上页面就问总管，答复摆在浮层里；
// 另给电视小应用三个钩子：能开哪些页、切到哪一页、返回上一级。平常的电脑和手机上这里什么也不做。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Mic } from '@lucide/vue'
import { closeTopEvidenceViewer } from '@bizhub-shared/components/EvidenceViewer.vue'
import { VIEW_CATALOG, VIEW_CATALOG_PINYIN_FULL } from '@bizhub-desktop-profile/generated/viewCatalog'
import { getSupervisorViews } from '../api'
import { useHoldToTalk } from '../composables/useHoldToTalk'
import { useSupervisorStore } from '../composables/useSupervisorStore'
import { openErpDocument } from '../erpnext/documentCard'
import { privacyLocked } from '../privacyMask'
import type { ViewCatalogEntry } from '../profileContract'
import { setPwaUpdateHold } from '../pwaUpdate'
import { authEpoch, canAccessPath, hasPermission, isAuthenticated, roleLanding } from '../stores/auth'
import { buildExtHref, correctHomophones, isExtViewPath, paletteViews, resolveDirectTarget, searchViews, type ViewAccess } from '../viewCatalogNavigation'
import { tvShellBridge } from '../voiceCapture'
import ErpnextOriginals from './ErpnextOriginals.vue'
import SupervisorResultCard from './supervisor/SupervisorResultCard.vue'
import { closeTopDetailPanel } from './ui/UiDetailPanel.vue'

const props = defineProps<{ views: readonly ViewCatalogEntry[]; access: ViewAccess }>()
const route = useRoute()
const router = useRouter()
const supervisor = useSupervisorStore()

// 哪些键算语音键，由企业在按角色落脚的账号（电视）上配。
const landing = computed(() => {
  void authEpoch.value
  return roleLanding()
})
const available = computed(() => isAuthenticated() && !['/login', '/error', '/mobile'].includes(route.path) && !route.path.startsWith('/mobile/'))
const voiceEnabled = ref(false)
watch(() => available.value && landing.value?.voiceHoldKeys ? authEpoch.value : null, async (epoch) => {
  voiceEnabled.value = false
  if (epoch === null) return
  const read = await getSupervisorViews().catch(() => null)
  if (epoch === authEpoch.value) voiceEnabled.value = Boolean(read?.director_voice_enabled)
}, { immediate: true })
const canTalk = computed(() => voiceEnabled.value && available.value && canAccessPath('/supervisor') && hasPermission('alerts.read'))

const open = ref(false)
const said = ref('')
const asked = ref(false)
const missed = ref(false)
const answer = computed(() => (asked.value ? [...supervisor.messages.value].reverse().find(message => message.role === 'assistant') : undefined))
let heldKey = ''
const { state, level, error, start, stop, cancel } = useHoldToTalk({
  available: () => canTalk.value,
  context: () => ({ pageTitle: VIEW_CATALOG.find(view => view.route.name === route.name)?.title || document.title.trim() }),
  onPartial: (text) => { said.value = text },
  onFinal: (text) => {
    said.value = correctHomophones(text, VIEW_CATALOG, VIEW_CATALOG_PINYIN_FULL)
    const page = resolveDirectTarget(searchViews(paletteViews(props.views, props.access), said.value).slice(0, 8))
    if (page) go(page.route_path, page.route.query, page)
    else if (supervisor.canAsk.value) {
      asked.value = true
      void supervisor.send(said.value)
    } else missed.value = true
  },
  onReset: () => { heldKey = '' },
  maxMs: 30_000,
})
watch(() => ['starting', 'recording'].includes(state.value), talking => setPwaUpdateHold('tv-remote', talking), { immediate: true })

function close() {
  cancel()
  error.value = said.value = ''
  open.value = asked.value = missed.value = false
}
function go(path: string, query: Record<string, string> = {}, view?: ViewCatalogEntry) {
  close()
  if (isExtViewPath(path)) window.location.assign(buildExtHref(path, query))
  else void router.push(view ? { name: view.route.name, params: view.route.params || {}, query } : { path, query })
}
const openResult = (view: { path: string; query?: Record<string, string> }) => {
  if (props.access.canAccessPath(view.path) && props.access.canExposePath(view.path)) go(view.path, view.query)
}
watch(() => route.fullPath, () => { if (open.value && (!available.value || asked.value)) close() })

function onKeydown(event: KeyboardEvent) {
  if (event.isComposing) return
  if (open.value && event.key === 'Escape') {
    event.preventDefault()
    close()
  } else if (landing.value?.voiceHoldKeys?.includes(event.key) && available.value) {
    event.preventDefault()
    if (event.repeat || heldKey || !canTalk.value || state.value !== 'idle') return
    heldKey = event.key
    said.value = ''
    asked.value = missed.value = false
    open.value = true
    void start()
  }
}
function onKeyup(event: KeyboardEvent) {
  if (!heldKey || event.key !== heldKey) return
  event.preventDefault()
  release()
}
function release() {
  heldKey = ''
  stop()
}

// 不是电视专用的账号在大屏上切去别的页，返回键也退得回大屏。
const lastBigscreen = ref('')
watch(() => route.path, (path) => { if (/dashboard-marvis$/.test(String(route.name))) lastBigscreen.value = path }, { immediate: true })
const home = computed(() => landing.value?.path || lastBigscreen.value)
type TvWindow = Window & { __bizhubTvPages?: () => string; __bizhubTvGo?: (path: string) => void; __bizhubTvBack?: () => boolean }
function expose(on: boolean) {
  Object.assign(window as TvWindow, {
    __bizhubTvPages: on ? () => JSON.stringify(paletteViews(props.views, props.access).map(view => ({ path: view.route_path, title: view.title }))) : undefined,
    __bizhubTvGo: on ? (path: string) => { openResult({ path }) } : undefined,
    // 先关浮层，再关原图或详情，最后退回大屏。
    __bizhubTvBack: on ? () => {
      if (open.value) close()
      else if (!closeTopEvidenceViewer() && !closeTopDetailPanel()) {
        if (!home.value || route.path === home.value || !canAccessPath(home.value)) return false
        void router.push(home.value)
      }
      return true
    } : undefined,
  })
}
watch(() => Boolean(tvShellBridge() || home.value), expose, { immediate: true })
onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  window.addEventListener('keyup', onKeyup)
  window.addEventListener('blur', release)
})
onBeforeUnmount(() => {
  expose(false)
  window.removeEventListener('keydown', onKeydown)
  window.removeEventListener('keyup', onKeyup)
  window.removeEventListener('blur', release)
  setPwaUpdateHold('tv-remote', false)
})
</script>

<template>
  <div v-if="open" class="tv-remote" @mousedown.self="close">
    <section role="dialog" aria-modal="true" aria-label="说话">
      <p class="tv-remote__said">
        <Mic :size="16" aria-hidden="true" /><span>{{ said || '请说' }}</span>
        <small v-if="state === 'recording'"><i aria-hidden="true"><i :style="{ transform: `scaleX(${Math.min(1, level * 4)})` }"></i></i>松开发送</small>
        <small v-else-if="state === 'finishing'">识别中…</small>
      </p>
      <p v-if="error" class="is-bad" role="alert">{{ error }}</p>
      <p v-else-if="missed">没有对上的页面</p>
      <!-- 锁定时和总管消息流同一口径：整块换成占位、不播报（所有者 12-13 定）。 -->
      <div v-if="asked" class="tv-remote__answer" :aria-live="privacyLocked ? 'off' : 'polite'">
        <p v-if="privacyLocked">已遮住，解锁后显示</p>
        <template v-else>
          <p v-if="answer?.error" class="is-bad">{{ answer.error }}</p>
          <p v-else-if="answer?.content" class="is-said">{{ answer.content }}</p>
          <p v-else-if="supervisor.busy.value">总管正在核查…</p>
          <template v-for="(action, index) in answer?.uiActions" :key="index">
            <button v-if="action.kind === 'open_doc'" type="button" @click="openErpDocument(action.doctype, action.name)">查看单据 · {{ action.label || action.name }}</button>
            <ErpnextOriginals v-else-if="action.kind === 'show_evidence'" :doctype="action.doctype" :name="action.name" readonly />
            <SupervisorResultCard v-else-if="action.kind === 'result_table' || action.kind === 'result_metric'" :card="action" @open-view="openResult" />
          </template>
        </template>
      </div>
    </section>
  </div>
</template>

<style scoped>
/* 电视离得远，整块放大。 */
.tv-remote { position: fixed; inset: 0; z-index: 1200; display: flex; align-items: flex-start; justify-content: center; padding-top: 12vh; background: rgb(22 19 15 / 0.32); }
section { display: flex; flex-direction: column; width: min(680px, 58vw); max-height: 52vh; overflow: hidden; border: 1px solid var(--wb-line); border-radius: 10px; background: var(--wb-panel); color: var(--wb-text); box-shadow: var(--wb-shadow); zoom: 1.6; }
section > p { margin: 0; padding: 10px 16px; color: var(--wb-muted); font-size: 12px; }
section > .tv-remote__said { display: flex; align-items: center; gap: 10px; color: var(--wb-text); font-size: 15px; }
.tv-remote__said span { flex: 1; min-width: 0; }
.tv-remote__said small { display: inline-flex; align-items: center; gap: 6px; color: var(--wb-red); font-size: 12px; }
small > i { width: 40px; height: 4px; overflow: hidden; border-radius: 2px; background: var(--wb-red-soft); }
small i i { display: block; height: 100%; background: var(--wb-red); transform-origin: left center; transition: transform 90ms linear; }
.tv-remote__answer { display: grid; justify-items: start; gap: 8px; max-height: 260px; padding: 10px 16px 14px; overflow-y: auto; border-top: 1px solid var(--wb-line-soft); color: var(--wb-muted); font-size: 13px; line-height: 1.55; white-space: pre-wrap; }
.tv-remote__answer p { margin: 0; }
.tv-remote__answer .is-said { color: var(--wb-text); }
section .is-bad { color: var(--wb-red); }
button { padding: 4px 10px; border: 1px solid var(--ds-line-strong); border-radius: 999px; background: var(--ds-card-soft); color: var(--ds-text); font: inherit; font-size: 12px; cursor: pointer; }
</style>
