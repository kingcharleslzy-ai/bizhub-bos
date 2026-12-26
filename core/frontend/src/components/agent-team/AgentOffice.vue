<script setup lang="ts">
// 助手办公楼：一位一间，最后是设备间；能加助手的人再多一间空房“加一位助手”。
// 画面在两层画布里（见 officeScene.ts），房间名和“现在在干什么”是普通网页文字，键盘和读屏都能用。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Plus } from '@lucide/vue'
import { FIGURES, OfficeScene, RH, RW, SERVER_COLOR, figureOf } from './officeScene'

export type OfficeRoom = {
  id: string
  name: string
  role?: string
  figure?: string | null
  state: 'work' | 'idle' | 'stuck' | 'watch'
  text: string
}

const props = defineProps<{ rooms: OfficeRoom[]; server: Pick<OfficeRoom, 'state' | 'text'>; canAdd?: boolean }>()
const emit = defineEmits<{ (event: 'select', id: string): void }>()

const building = ref<HTMLElement | null>(null)
const bg = ref<HTMLCanvasElement | null>(null)
const fg = ref<HTMLCanvasElement | null>(null)
const plan = ref({ W: 1, H: 1, rooms: [] as { x: number; y: number }[] })
let scene: OfficeScene | null = null
let resize: ResizeObserver | null = null
let themeWatch: MutationObserver | null = null
let resizeTimer = 0
// 页面滚动条出现、消失会让可用宽度来回差十几像素，跟着重排就会“一缩一放地抽”：变宽不到这么多不重排。
const WIDEN_SLACK = 32
let fittedWidth = 0

const figures = computed(() => props.rooms.map((room) => figureOf(room.figure)))
const all = computed(() => [
  ...props.rooms.map((room, index) => ({ ...room, color: FIGURES[figures.value[index] ?? 'plain'].colors[0] })),
  { id: 'models', name: '设备间', role: '', ...props.server, color: SERVER_COLOR },
])

function isDark() {
  return document.documentElement.dataset.theme === 'dark'
}
function fit() {
  if (!scene || !building.value) return
  fittedWidth = building.value.clientWidth
  plan.value = scene.fit(fittedWidth, Boolean(props.canAdd))
}
function pushStatus() {
  props.rooms.forEach((room, index) => scene?.setStatus(index, { busy: room.state === 'work', stuck: room.state === 'stuck' }))
}

onMounted(() => {
  if (!bg.value || !fg.value || !building.value) return
  scene = new OfficeScene(bg.value, fg.value, building.value)
  scene.setDark(isDark())
  scene.setFigures(figures.value)
  fit()
  pushStatus()
  resize = new ResizeObserver(() => {
    const width = building.value?.clientWidth || 0
    if (width >= fittedWidth && width - fittedWidth < WIDEN_SLACK) return
    window.clearTimeout(resizeTimer)
    resizeTimer = window.setTimeout(fit, 80)
  })
  resize.observe(building.value)
  themeWatch = new MutationObserver(() => scene?.setDark(isDark()))
  themeWatch.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
})
onBeforeUnmount(() => {
  window.clearTimeout(resizeTimer)
  resize?.disconnect()
  themeWatch?.disconnect()
  scene?.destroy()
  scene = null
})

watch(() => [figures.value.join(), props.canAdd].join(), () => { scene?.setFigures(figures.value); fit(); pushStatus() })
watch(() => props.rooms.map((room) => room.state).join(), pushStatus)

function place(index: number) {
  const { W, H, rooms } = plan.value
  const room = rooms[index]
  if (!room) return { display: 'none' }
  return { left: `${(room.x / W) * 100}%`, top: `${(room.y / H) * 100}%`, width: `${(RW / W) * 100}%`, height: `${(RH / H) * 100}%` }
}
</script>

<template>
  <div ref="building" class="office" :style="{ aspectRatio: `${plan.W} / ${plan.H}` }">
    <canvas ref="bg" aria-hidden="true"></canvas>
    <canvas ref="fg" aria-hidden="true"></canvas>
    <button v-for="(room, index) in all" :key="room.id" type="button" class="office__room" :class="`is-${room.state}`"
      :style="{ ...place(index), '--office-room': room.color }" @click="emit('select', room.id)">
      <span class="office__plate">
        <strong>{{ room.name }}<small v-if="room.role">{{ room.role }}</small></strong>
        <span class="office__status"><i class="office__dot" aria-hidden="true"></i><em>{{ room.text }}</em></span>
      </span>
    </button>
    <button v-if="canAdd" type="button" class="office__room office__vacant" :style="place(all.length)" @click="emit('select', '+')">
      <Plus :size="20" aria-hidden="true" />加一位助手
    </button>
  </div>
</template>

<style scoped>
.office { position: relative; min-width: 0; border-radius: var(--ds-radius-card); overflow: hidden; }
.office canvas { position: absolute; inset: 0; width: 100%; height: 100%; display: block; image-rendering: pixelated; }
.office__room { position: absolute; margin: 0; padding: 0; border: 0; border-radius: 3px; background: none; text-align: left; cursor: pointer; }
.office__room::after { content: ''; position: absolute; inset: 0; border-radius: 3px; box-shadow: inset 0 0 0 2px var(--office-room); opacity: 0; transition: opacity var(--ds-motion-fast) var(--ds-ease-out); }
.office__room:hover::after, .office__room:focus-visible::after { opacity: 1; }
.office__room:focus-visible { outline: none; }
/* 空房：画布上只有墙框，虚线框和字在这里画；墙框深浅色下都是深的，字固定用浅的。 */
.office__vacant { --office-room: #e7eaf0; display: grid; place-items: center; place-content: center; gap: 6px; background: rgb(255 255 255 / 8%); color: #e7eaf0; font-size: var(--ds-fs-caption); outline: 1px dashed #8b93a5; outline-offset: -7px; }
.office__vacant:hover { background: rgb(255 255 255 / 14%); }
.office__vacant:focus-visible { outline: 1px dashed #8b93a5; }
.office__plate { position: absolute; left: var(--ds-space-1); top: var(--ds-space-1); display: grid; max-width: calc(100% - var(--ds-space-2)); padding: 3px 7px; border-radius: var(--ds-radius-tag); background: color-mix(in oklch, var(--ds-card) 94%, transparent); }
.office__plate strong { overflow: hidden; color: var(--ds-text); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); line-height: 1.4; text-overflow: ellipsis; white-space: nowrap; }
.office__plate small { margin-left: var(--ds-space-2); color: var(--ds-secondary); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); }
.office__status { display: flex; align-items: center; gap: var(--ds-space-1); min-width: 0; color: var(--ds-secondary); font-size: var(--ds-fs-tag); line-height: 1.4; }
.office__plate em { display: -webkit-box; min-width: 0; overflow: hidden; -webkit-box-orient: vertical; -webkit-line-clamp: 2; font-style: normal; text-wrap: balance; font-variant-numeric: tabular-nums; }
.office__dot { flex: none; width: 6px; height: 6px; border-radius: 50%; background: var(--ds-neutral); }
.is-work .office__dot { background: var(--ds-success); box-shadow: 0 0 0 3px var(--ds-success-bg); }
.is-work .office__status { color: var(--ds-text); }
.is-stuck .office__dot { background: var(--ds-danger); box-shadow: 0 0 0 3px var(--ds-danger-bg); }
.is-stuck .office__status { color: var(--ds-danger); }
.is-watch .office__dot { background: var(--ds-warn); box-shadow: 0 0 0 3px var(--ds-warn-bg); }
.is-watch .office__status { color: var(--ds-warn); }
</style>
