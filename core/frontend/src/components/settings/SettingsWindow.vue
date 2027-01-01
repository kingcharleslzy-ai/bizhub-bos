<script setup lang="ts">
// 设置小窗口：在哪一页点开都不离开那一页。照抄 CardActionDialog 的模态做法（同一套焦点管理、遮罩和动效）。
// 不用 frappe-ui 自带的设置对话框：它开着时会锁住整页点击，窗口里再开的抽屉和确认框点不动。
import { ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { X } from '@lucide/vue'
import { Button, providePortalTarget } from 'frappe-ui'
import { useModalFocus } from '@bizhub-shared/composables/useModalFocus'
import { closeSettings, openSettings, settingsWindowTab } from '../../composables/settingsWindow'
import RestoredDataNotice from '../RestoredDataNotice.vue'
import SettingsPanels from './SettingsPanels.vue'

const panel = ref<HTMLElement | null>(null)
// 窗口里再开的抽屉、下拉都落在窗口自己这一层里（和手机壳同一个做法），不会被压在窗口底下。
providePortalTarget('#settings-overlay-root')
useModalFocus({ open: () => true, container: panel, onEscape: closeSettings })
const route = useRoute()
watch(() => route.path, closeSettings)
</script>

<template>
  <Teleport to="body">
    <div class="settings-window" @click.self="closeSettings">
      <div ref="panel" class="settings-window__panel" role="dialog" aria-modal="true" aria-label="设置">
        <RestoredDataNotice class="settings-window__notice" />
        <SettingsPanels :tab="settingsWindowTab || 'account'" @update:tab="openSettings" class="settings-window__body" />
        <Button variant="ghost" :icon="X" class="settings-window__close" label="关闭设置" tooltip="关闭设置" @click="closeSettings" />
      </div>
      <div id="settings-overlay-root"></div>
    </div>
  </Teleport>
</template>

<style scoped>
/* 盖住左边导航（100），低于操作框（2200）：窗口里要确认的事照样弹在上面。 */
.settings-window { position: fixed; inset: 0; z-index: 110; display: flex; align-items: center; justify-content: center; padding: 24px; background: oklch(0.2 0.01 255 / 0.28); animation: settings-window-fade var(--ds-motion-mid) var(--ds-ease-out); }
.settings-window__panel { display: flex; flex-direction: column; position: relative; width: min(880px, 100%); height: min(640px, 100%); overflow: hidden; border-radius: var(--ds-radius-card); background: var(--ds-bg); box-shadow: var(--ds-shadow-float); animation: settings-window-pop var(--ds-motion-mid) var(--ds-ease-out); }
:deep(.settings-window__close) { position: absolute; top: 14px; right: 14px; }
.settings-window__panel .settings-window__notice { position: static; transform: none; align-self: center; }
.settings-window__body { flex: 1; min-height: 0; gap: 0; align-items: stretch; }
.settings-window__body :deep(.settings-panels__nav) { padding: var(--ds-space-4) var(--ds-space-2); }
.settings-window__body :deep(.settings-panels__sheet) { min-height: 0; overflow-y: auto; border: 0; border-radius: 0; }
.settings-window__body :deep(.settings-heading) { padding-right: 56px; }
@keyframes settings-window-fade { from { opacity: 0; } }
@keyframes settings-window-pop { from { opacity: 0; transform: scale(0.97); } }
@media (max-width: 639px) {
  .settings-window { padding: 12px; }
  .settings-window__notice { margin-right: 56px; }
  .settings-window__body { grid-template-rows: auto minmax(0, 1fr); }
  .settings-window__body :deep(.settings-panels__nav) { padding: var(--ds-space-3) 52px var(--ds-space-2) var(--ds-space-2); }
}
@media (prefers-reduced-motion: reduce) { .settings-window, .settings-window__panel { animation: none; } }
</style>
