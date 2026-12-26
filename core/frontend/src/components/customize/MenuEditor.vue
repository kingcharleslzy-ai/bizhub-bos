<script setup lang="ts">
// 调整左边菜单（所有者 12-24 点头的样图）：藏、上下挪、加一页、恢复出厂，点一下就存。
// 存的是账本官方那张菜单单：全公司一层、每人自己一层；谁能动全公司的由官方判。藏起来只是不显示，不碰权限。
import { computed, nextTick, onMounted, ref, type Component } from 'vue'
import { ChevronDown, ChevronUp, Eye, EyeOff, Plus } from '@lucide/vue'
import { toast } from 'frappe-ui'
import { FACTORY_MENU } from '@bizhub-desktop-profile/generated/viewCatalog'
import { ownMenuAdjusted, reloadMenu } from '../../composables/leftMenu'
import { currentUserIsAdmin } from '../../erpnext/accounts'
import { readMenuLayer, saveOfficial, type MenuLayer, type OfficialStep } from '../../erpnext/write/official'
import type { MenuRow, ViewCatalogEntry } from '../../profileContract'
import { addablePages, isDivider, menuItemOf, withOwnPages, type ViewAccess } from '../../viewCatalogNavigation'
import UiButton from '../ui/UiButton.vue'
import UiTabs from '../ui/UiTabs.vue'
import { savedToast } from './savedToast'

const props = defineProps<{ views: readonly ViewCatalogEntry[]; access: ViewAccess; iconOf: (name: string) => Component }>()
const emit = defineEmits<{ done: [] }>()

const scopes = ref([{ key: 'user', label: '只我自己' }])
const layer = ref('user')
const opened = ref<MenuLayer | null>(null)
const rows = ref<MenuRow[]>([])
const failed = ref(false)
const adding = ref(false)
const leaving = ref(false)

const visible = (row: MenuRow) => Boolean(menuItemOf(row, props.views, props.access))
// 本人没权限看的行不列出来，存的时候照原样带着；整组都看不到的，那条分隔线也不画。最上面那条分隔从来不画。
const shown = computed(() => rows.value.map((row, at) => ({ row, at })).filter(({ row, at }) => {
  if (!isDivider(row)) return visible(row)
  const next = rows.value.findIndex((item, index) => index > at && isDivider(item))
  const group = rows.value.slice(at + 1, next < 0 ? undefined : next)
  return at > 0 && (!group.length || group.some(visible))
}))
const more = computed(() => addablePages(rows.value, props.views, props.access))

async function open() {
  failed.value = false
  try {
    opened.value = await readMenuLayer(FACTORY_MENU.name, layer.value)
    rows.value = withOwnPages(opened.value.items, props.views, props.access)
  } catch {
    opened.value = null
    failed.value = true
  }
}
onMounted(async () => {
  if (await currentUserIsAdmin()) {
    scopes.value = [{ key: 'site', label: '全公司' }, ...scopes.value]
    layer.value = 'site'
  }
  await open()
})

const step = (items: MenuRow[]): OfficialStep => ({ op: 'menu', doctype: 'Custom Sidebar', name: FACTORY_MENU.name,
  modified: opened.value!.modified, values: { layer: layer.value, items }, before: { layer: layer.value, items: opened.value!.items } })

// 点一下先在眼前变，再排队存：正在存的时候又点了几下，存完一次性存最后的样子。
let waiting = false
let saving: Promise<void> | null = null
async function flush() {
  try {
    while (waiting) {
      waiting = false
      await saveOfficial([step(rows.value)])
      opened.value = await readMenuLayer(FACTORY_MENU.name, layer.value)
      if (!waiting) rows.value = withOwnPages(opened.value.items, props.views, props.access)
    }
  } catch (error) {
    waiting = false
    toast.error((error as Error).message)
    await open()
  }
  await reloadMenu()
}
function change(next: MenuRow[]) {
  rows.value = next
  waiting = true
  saving ||= flush().finally(() => { saving = null })
}

// 挪到上一条或下一条的位置；越过分隔线就换到另一组。
function move(index: number, by: -1 | 1, event: MouseEvent) {
  const from = shown.value[index]
  const to = shown.value[index + by]
  if (!from || !to) return
  const button = event.currentTarget as HTMLElement | null
  const next = [...rows.value]
  next.splice(to.at, 0, ...next.splice(from.at, 1))
  change(next)
  // 这一行挪走了，焦点跟着它：键盘可以接着按。
  void nextTick(() => button?.focus())
}
const toggle = (at: number) => change(rows.value.map((row, index) => (index === at ? { ...row, hidden: row.hidden ? 0 : 1 } : row)))
function add(row: MenuRow) {
  const last = rows.value.reduce((found, item, index) => (isDivider(item) ? index : found), rows.value.length)
  change([...rows.value.slice(0, last), row, ...rows.value.slice(last)])
}

async function pick(key: string) {
  await saving
  layer.value = key
  await open()
}
const reread = () => Promise.all([open(), reloadMenu()])
async function reset() {
  await saving
  if (!opened.value) return
  const everyone = layer.value === 'site'
  try {
    savedToast(everyone ? '全公司的菜单已恢复出厂' : '您的菜单已恢复，和大家一样', await saveOfficial([step(opened.value.below)]), reread)
  } catch (error) {
    toast.error((error as Error).message)
  }
  await reread()
}
async function done() {
  leaving.value = true
  await saving
  emit('done')
}
</script>

<template>
  <nav class="module-nav menu-editor" aria-label="调整菜单">
    <div class="menu-editor__head">
      <UiTabs :tabs="scopes" :model-value="layer" aria-label="改给谁看" @update:model-value="pick" />
      <p>{{ layer === 'site' ? '大家看到的都跟着变。' : '只改您自己看到的。' }}藏起来只是不显示，谁能看没有变。</p>
      <p v-if="layer === 'site' && ownMenuAdjusted">您自己另外调过几处，您左边以“只我自己”为准。</p>
    </div>
    <div v-if="failed" class="menu-editor__failed">菜单没读出来。<button type="button" @click="open">再试一次</button></div>
    <template v-else-if="opened">
      <template v-for="({ row, at }, index) in shown" :key="row.key || row.url">
        <hr v-if="isDivider(row)">
        <div v-else class="nav-item" :class="{ 'menu-editor__off': row.hidden }">
          <component :is="iconOf(row.icon || '')" class="nav-icon" :size="18" :stroke-width="1.8" aria-hidden="true" />
          <span class="nav-label">{{ row.label }}</span>
          <button type="button" :disabled="!index" :aria-label="`${row.label}往上`" @click="move(index, -1, $event)"><ChevronUp :size="15" aria-hidden="true" /></button>
          <button type="button" :disabled="index === shown.length - 1" :aria-label="`${row.label}往下`" @click="move(index, 1, $event)"><ChevronDown :size="15" aria-hidden="true" /></button>
          <!-- “定制”不给藏：藏了就没地方再打开它。 -->
          <i v-if="row.key === 'customize'" />
          <button v-else type="button" :aria-label="`${row.hidden ? '显示' : '藏起'}${row.label}`" @click="toggle(at)">
            <component :is="row.hidden ? EyeOff : Eye" :size="15" aria-hidden="true" />
          </button>
        </div>
      </template>
      <hr>
      <button v-if="!adding" type="button" class="nav-item" @click="adding = true"><Plus class="nav-icon" :size="18" :stroke-width="1.8" aria-hidden="true" /><span class="nav-label">加一页</span></button>
      <template v-else>
        <button v-for="row in more" :key="row.url!" type="button" class="nav-item" @click="add(row)"><Plus class="nav-icon" :size="18" :stroke-width="1.8" aria-hidden="true" /><span class="nav-label">{{ row.label }}</span></button>
        <div v-if="!more.length" class="nav-item">都加上了</div>
      </template>
    </template>
  </nav>
  <div class="sidebar-footer menu-editor__foot">
    <UiButton variant="primary" :disabled="leaving" @click="done">好了</UiButton>
    <UiButton :disabled="!opened" @click="reset">恢复出厂</UiButton>
  </div>
</template>

<style scoped>
.menu-editor { gap: 2px; }
.menu-editor__head { display: grid; flex: none; gap: 8px; margin-bottom: 6px; padding: 10px; border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); }
.menu-editor__head p { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); line-height: 1.5; }
.menu-editor hr { flex: none; width: 100%; margin: 8px 0; border: 0; border-top: 1px solid var(--ds-line); }
.menu-editor .nav-item { flex: none; gap: 4px; padding-right: 2px; border: 0; background: none; font-family: inherit; text-align: left; }
.menu-editor div.nav-item:hover { background: none; color: var(--ds-secondary); }
.menu-editor button.nav-item { cursor: pointer; }
.menu-editor .nav-label { margin-left: 6px; }
.menu-editor__off .nav-icon, .menu-editor__off .nav-label { opacity: 0.45; }
.menu-editor div.nav-item > button, .menu-editor i { display: grid; flex: none; place-items: center; width: 26px; height: 26px; padding: 0; border: 0; border-radius: var(--ds-radius); background: none; color: var(--ds-muted); cursor: pointer; }
.menu-editor div.nav-item > button:hover { background: var(--ds-hover); color: var(--ds-text); }
.menu-editor div.nav-item > button:disabled { opacity: 0.3; cursor: default; }
.menu-editor__failed { padding: 0 10px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.menu-editor__failed button { padding: 0; border: 0; background: none; color: var(--ds-text); font: inherit; text-decoration: underline; cursor: pointer; }
.menu-editor__foot { grid-template-columns: auto auto; justify-content: start; gap: 8px; }
</style>
