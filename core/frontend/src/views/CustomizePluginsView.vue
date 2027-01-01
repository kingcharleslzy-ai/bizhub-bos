<script setup lang="ts">
// 定制 → 插件（所有者 12-25：做成市场）：装着的、能装的、照您公司现做的，一块一块摆；点进去（?open=哪一个）才写细的、才给停用。
// 装没装读账本官方的应用清单；公司专用的几个和连接器页同一份登记、同一个开关，要连、要停的都指到连接器那一页。
import { computed, ref, type Component } from 'vue'
import { useRoute } from 'vue-router'
import { BookOpen, ChartColumn, Clock, Flame, Handshake, Headset, LayoutDashboard, Mail, MessageCircle, Package, Plug, Printer, Sparkles, Truck, Users, Zap } from '@lucide/vue'
import { Badge, Button } from 'frappe-ui'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { VIEW_CATALOG } from '@bizhub-desktop-profile/generated/viewCatalog'
import { PLUGIN_ICONS } from '@bizhub-desktop-profile/pageConfig'
import { getRuleTeam } from '../api'
import { installedApps as versions } from '../erpnext/office'
import ConnectorSteps from '../components/connectors/ConnectorSteps.vue'
import { errorText, lookOnly, turn, useConnectors, type Live, type Step } from '../components/connectors/connectors'
import CustomizeTile from '../components/customize/CustomizeTile.vue'
import market from '../components/customize/plugins.json'
import { desktopDeskRole } from '../components/settings/settingsSurface'
import UiCard from '../components/ui/UiCard.vue'
import UiEmpty from '../components/ui/UiEmpty.vue'
import { requestCardAction } from '../composables/useCardActions'
import { useSupervisorStore } from '../composables/useSupervisorStore'
import { deskSiteUrl } from '../erpnext/documents'
import { canAccessPath } from '../stores/auth'

interface Plugin {
  app: string; name: string; icon?: string; by: string; line: string; gain?: string; off?: string; zh?: string; made?: string; more?: string
  views?: string[]; agents?: string[]; desk?: string; path?: string; repo?: string; branch?: string; steps?: Step[]; live?: Live
}
const ICONS: Record<string, Component> = { book: BookOpen, chart: ChartColumn, clock: Clock, flame: Flame, handshake: Handshake, headset: Headset, layout: LayoutDashboard,
  mail: Mail, message: MessageCircle, plug: Plug, printer: Printer, sparkles: Sparkles, truck: Truck, users: Users, zap: Zap }
const BY: Record<string, string> = { official: 'ERPNext 官方', ours: '我们做的', yours: '您公司专用', other: '另外装的' }

const route = useRoute()
const supervisor = useSupervisorStore()
const data = useConnectors()
if (!versions.value?.loading) void versions.value?.reload()
const team = useReadResource({ key: JSON.stringify(['本机', 'agent-team']), fetcher: getRuleTeam, background: true })

const apps = market.apps as Plugin[]
const has = (app: string) => Boolean(versions.value?.data?.[app])
const installed = computed<Plugin[]>(() => [
  ...apps.filter(plugin => has(plugin.app)),
  ...data.items.value.filter(item => ['plugin', 'pack'].includes(item.about.block)).map((live): Plugin =>
    ({ app: live.about.key, name: live.about.name, icon: PLUGIN_ICONS[live.about.key], by: live.about.by ?? 'yours', line: live.about.line, gain: live.about.gain, off: live.about.off, views: live.about.pages, agents: live.about.agents, live })),
  // 账本里还装着、清单上没有的照样摆出来；公司专用的应用（bizhub_ 开头）已经拆成上面几个了。
  ...Object.entries(versions.value?.data ?? {}).filter(([app]) => app !== 'frappe' && !app.startsWith('bizhub_') && !apps.some(plugin => plugin.app === app))
    .map(([app, { title }]): Plugin => ({ app, name: title, by: 'other', line: '装在账本里的应用' })),
])
const shelves = computed(() => [
  { title: '装着的', plugins: installed.value },
  { title: '能装的', plugins: apps.filter(plugin => !has(plugin.app)) },
  { title: '照您公司现做', plugins: market.custom as Plugin[] },
].filter(shelf => shelf.plugins.length))
const opened = computed(() => shelves.value.flatMap(shelf => shelf.plugins).find(plugin => plugin.app === route.query.open))

const on = computed(() => Boolean(opened.value && (opened.value.live || has(opened.value.app))))
const ledger = computed(() => opened.value?.desk || opened.value?.path || '')

// 插件登记的是页面那一块的编号，和收起页面时认的同一个（productSurface）。
const pages = (plugin: Plugin) => (plugin.views ?? []).flatMap(id => VIEW_CATALOG.find(view => view.view_id === id || (view.block || view.module) === id) ?? [])
const helpers = (plugin: Plugin) => (plugin.agents ?? []).map(id => ({ id, name: team.data.value?.agents.find(agent => agent.agent_id === id)?.name ?? '助手' }))
const brings = (plugin: Plugin) => [[pages(plugin).length, '页面'], [plugin.agents?.length ?? 0, '助手']].filter(([count]) => count).map(([count, what]) => `${what} ${count}`).join(' · ')
const steps = computed<Step[]>(() => {
  const plugin = opened.value!
  if (plugin.made) return market.start
  if (on.value) return []
  const fill = (text = '') => text.replace(/\{(\w+)\}/g, (_, key: string) => String(plugin[key as keyof Plugin] ?? ''))
  return plugin.steps ?? market.install.map(step => ({ t: fill(step.t), d: step.d && fill(step.d), copy: step.copy && fill(step.copy), link: step.link as Step['link'] }))
})

// 晶体生产这类没有连接器的在这里停；要连东西的去连接器那一页停，只有一个地方。
const canStop = computed(() => opened.value?.live?.about.block === 'pack' && opened.value.live.row?.switch && !lookOnly() && data.admin.value)
const busy = ref(false)
const failed = ref('')
async function set(live: Live, enabled: boolean) {
  busy.value = true
  try {
    await turn(live, enabled)
    await data.refresh()
  } finally { busy.value = false }
}
const stop = (live: Live) => requestCardAction({ title: `停用${live.about.name}`, description: live.about.off, fields: [], confirmLabel: '停用', run: () => set(live, false) })
async function resume(live: Live) {
  failed.value = ''
  try { await set(live, true) } catch (error) { failed.value = errorText(error, '没打开成，请再试一次') }
}
</script>

<template>
  <p v-if="data.status.failed.value" role="alert">外部状态没读到。<Button variant="ghost" size="xs" @click="data.status.refresh">再读一次</Button></p>
  <UiEmpty v-if="data.loading.value || (versions?.loading && !versions.data)" text="正在读取…" role="status" />
  <p v-else-if="data.failed.value || !versions?.data" role="alert">没更新成功。<Button variant="ghost" size="xs" @click="data.refresh(); versions?.reload()">再读一次</Button></p>
  <div v-else-if="opened" class="plugin">
    <UiCard :title="opened.name" :subtitle="BY[opened.by]">
      <template v-if="opened.live" #head><Badge :theme="opened.live.state === 'off' ? 'gray' : 'green'">{{ opened.live.status }}</Badge></template>
      <dl>
        <template v-if="opened.gain"><dt>能干什么</dt><dd>{{ opened.gain }}{{ opened.zh }}</dd></template>
        <template v-if="pages(opened).length"><dt>带来的页面</dt><dd><template v-for="view in pages(opened)" :key="view.view_id">
          <Button v-if="on && canAccessPath(view.route_path)" variant="ghost" size="xs" :route="view.route_path" icon-right="lucide-arrow-right">{{ view.title }}</Button><span v-else>{{ view.title }}</span></template></dd></template>
        <template v-if="opened.agents?.length"><dt>带来的助手</dt><dd><Button v-for="helper in helpers(opened)" :key="helper.id" variant="ghost" size="xs" :route="{ path: '/customize/assistants', query: { open: helper.id } }" icon-right="lucide-arrow-right">{{ helper.name }}</Button></dd></template>
        <template v-if="opened.made"><dt>做过的有</dt><dd>{{ opened.made }}</dd></template>
        <template v-if="on && opened.off"><dt>停了会怎样</dt><dd>{{ opened.off }}</dd></template>
      </dl>
      <p v-if="failed" class="is-bad" role="alert">{{ failed }}</p>
      <Button v-if="opened.live?.about.block === 'plugin'" variant="ghost" size="xs" :route="{ path: '/customize/connectors', query: { open: opened.app } }" icon-right="lucide-arrow-right">去连接器里看通不通、停用</Button>
      <Button v-else-if="canStop && opened.live!.state === 'off'" variant="solid" size="md" :disabled="busy" @click="resume(opened.live!)">打开</Button>
      <Button v-else-if="canStop" variant="outline" size="md" :disabled="busy" @click="stop(opened.live!)">停用</Button>
      <Button v-else-if="on && ledger && desktopDeskRole()" variant="ghost" size="xs" :href="deskSiteUrl(ledger)" icon-right="lucide-arrow-right">在账本后台里打开</Button>
    </UiCard>
    <UiCard v-if="steps.length" :title="opened.made ? '怎么开始' : '怎么装'" :subtitle="opened.made ? '' : '要装系统的人在服务器上动手，网页上没有点一下就装的办法。把这页发给他就行'">
      <ConnectorSteps :steps="steps" />
      <Button v-if="opened.made && supervisor.canAsk.value" variant="solid" size="md" class="plugin__go" @click="supervisor.tell(`我想用“${opened.name}”：`)">跟总管说</Button>
    </UiCard>
  </div>
  <template v-else>
    <UiCard v-for="shelf in shelves" :key="shelf.title" :title="shelf.title">
      <div class="shelf">
        <CustomizeTile v-for="plugin in shelf.plugins" :key="plugin.app" :to="{ query: { open: plugin.app } }" :name="plugin.name" :line="plugin.line" :class="`is-${plugin.by}`">
          <template #badge><component :is="ICONS[plugin.icon || ''] || Package" :size="17" :stroke-width="1.8" /></template>
          <Badge v-if="plugin.live?.state === 'off'">关着</Badge>
          <template #foot><span class="shelf__by">{{ [BY[plugin.by], brings(plugin)].filter(Boolean).join(' · ') }}</span></template>
        </CustomizeTile>
      </div>
    </UiCard>
  </template>
</template>

<style scoped>
.shelf { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: var(--ds-space-2); }
.shelf__by { display: block; margin-top: 4px; color: var(--ds-secondary); }
/* 图标底色和规则页同一套：蓝的是 ERPNext 自带，绿的是我们做的，橙的是您公司的。 */
.is-official :deep(.tile__badge) { background: var(--ds-layer-official-bg); color: var(--ds-layer-official); }
.is-ours :deep(.tile__badge) { background: var(--ds-layer-generic-bg); color: var(--ds-layer-generic); }
.is-yours :deep(.tile__badge) { background: var(--ds-layer-enterprise-bg); color: var(--ds-layer-enterprise); }
.plugin { display: grid; gap: var(--ds-space-3); min-width: 0; }
dl { display: grid; grid-template-columns: 76px minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-3); margin: 0; font-size: var(--ds-fs-caption); line-height: 1.7; }
dt { color: var(--ds-muted); }
dd { display: flex; flex-wrap: wrap; gap: 0 var(--ds-space-3); margin: 0; overflow-wrap: anywhere; }
dl ~ *, .plugin__go { margin-top: var(--ds-space-4); }
.is-bad { margin-bottom: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
</style>
