<script setup lang="ts">
import { computed, inject } from 'vue'
import { Button, SettingsBody, SettingsHeader, SettingsRow, TabButtons } from 'frappe-ui'
import { FONT_SIZE_OPTIONS, useClientPreferences, type ClientFontSize } from '../../composables/useClientPreferences'
import { settingsShellKey } from '../../composables/settingsShell'

const { isDesktop, preferencesSupported, preferences, busy, error, setPreference } = useClientPreferences()

const editMenu = inject(settingsShellKey)?.editMenu
const disabled = computed(() => busy.value || !preferencesSupported)
const themeOptions = [
  { value: 'system', label: '跟随系统' },
  { value: 'light', label: '浅色' },
  { value: 'dark', label: '深色' },
]
const densityOptions = [
  { value: 'standard', label: '标准' },
  { value: 'compact', label: '紧凑' },
]
const fontSizeOptions = [...FONT_SIZE_OPTIONS]
const zoomOptions = [90, 100, 110].map(value => ({ value: String(value), label: `${value}%` }))
</script>

<template>
  <SettingsHeader class="settings-heading" title="外观" />
  <SettingsBody class="settings-body">
    <SettingsRow title="外观主题">
      <fieldset class="preference-options" :disabled="disabled">
        <TabButtons
          aria-label="外观主题"
          :options="themeOptions"
          :model-value="preferences.theme"
          @update:model-value="(value: string) => setPreference({ theme: value as BizHubDesktopPreferences['theme'] })"
        />
      </fieldset>
    </SettingsRow>
    <SettingsRow title="信息密度" description="紧凑模式减少留白，保留业务内容。">
      <fieldset class="preference-options" :disabled="disabled">
        <TabButtons
          aria-label="信息密度"
          :options="densityOptions"
          :model-value="preferences.density"
          @update:model-value="(value: string) => setPreference({ density: value as BizHubDesktopPreferences['density'] })"
        />
      </fieldset>
    </SettingsRow>
    <SettingsRow title="字体大小">
      <fieldset class="preference-options" :disabled="busy">
        <TabButtons
          aria-label="字体大小"
          :options="fontSizeOptions"
          :model-value="preferences.fontSize || 'md'"
          @update:model-value="(value: string) => setPreference({ fontSize: value as ClientFontSize })"
        />
      </fieldset>
    </SettingsRow>
    <SettingsRow v-if="isDesktop" title="页面缩放" description="登录页、云端和本地工作区统一生效。">
      <fieldset class="preference-options" :disabled="disabled">
        <TabButtons
          aria-label="页面缩放"
          :options="zoomOptions"
          :model-value="String(preferences.zoomPercent)"
          @update:model-value="(value: string) => setPreference({ zoomPercent: Number(value) as BizHubDesktopPreferences['zoomPercent'] })"
        />
      </fieldset>
    </SettingsRow>
    <p v-if="!isDesktop" class="appearance-note">只改当前这个浏览器。</p>
    <p v-else-if="!preferencesSupported" class="appearance-note">更新到新版客户端后可调整以上设置。</p>
    <p v-if="isDesktop && error" class="appearance-error" role="alert">{{ error }}</p>
    <SettingsRow v-if="editMenu" title="左边菜单" description="换先后、藏起不用的、加一页，就在左边原地改。">
      <Button variant="outline" size="md" @click="editMenu">调整</Button>
    </SettingsRow>
  </SettingsBody>
</template>

<style scoped>
.preference-options {
  margin: 0;
  padding: 0;
  border: 0;
}

.preference-options:disabled {
  opacity: 0.55;
}

.preference-options:disabled :deep(button) {
  cursor: not-allowed;
}

.appearance-note, .appearance-error { margin: var(--ds-space-3) 0; font-size: var(--ds-fs-caption); }
.appearance-note { color: var(--ds-muted); }
.appearance-error { color: var(--ds-danger); }
</style>
