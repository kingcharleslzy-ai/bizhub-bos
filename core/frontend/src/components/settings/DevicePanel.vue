<script setup lang="ts">
// 这台电脑（手机上叫“这台手机”）：只管手上这一台的通知、客户端和更新，换一台要另设。
import UiFold from '@/components/ui/UiFold.vue'
import { computed, inject, onMounted, ref } from 'vue'
import { Button, SettingsBody, SettingsHeader, SettingsRow, Switch, TabButtons } from 'frappe-ui'
import { desktopNotificationBridge } from '@bizhub-shared/pwaNotifications'
import NotificationSwitchPanel from '../company-operations/NotificationSwitchPanel.vue'
import RemoteProbePanel from './RemoteProbePanel.vue'
import { settingsShellKey } from '../../composables/settingsShell'
import { useClientPreferences } from '../../composables/useClientPreferences'
import { hasPermission } from '../../stores/auth'

const props = defineProps<{ title: string; probeOpen?: boolean }>()
const shell = inject(settingsShellKey)!
const {
  isDesktop, preferencesSupported, preferences, desktopInfo, busy, error, desktopUpdateLabel,
  refreshDesktopInfo, setPreference, checkDesktopUpdate, checkWebUpdate,
} = useClientPreferences()

const disabled = computed(() => busy.value || !preferencesSupported)
const supportsNotifications = isDesktop ? !!desktopNotificationBridge()
  : 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window
const closeOptions = [
  { value: 'background', label: '留在后台' },
  { value: 'quit', label: '退出应用' },
]
// 通用 BizHub BOS 客户端动态最新安装入口（所有者 12-09、12-10 给出）：各企业共用同一通用客户端，属于通用平台，不放企业配置。
const MACOS_APP_INSTALL_URL = 'https://qilinshuzhi.com/bizhub/download/macos'
const WINDOWS_APP_INSTALL_URL = 'https://qilinshuzhi.com/bizhub/download/windows'
const IOS_APP_INSTALL_URL = 'https://testflight.apple.com/join/7tQy4Bgr'
const ANDROID_APP_INSTALL_URL = 'https://qilinshuzhi.com/bizhub/download/android'
const ALL_DOWNLOADS_URL = 'https://qilinshuzhi.com/bizhub#download'

// 语音与遥控器检测（事项 #241）默认折叠：?tab=remote 打开时自动展开；收起即卸下检测。
const probeExpanded = ref(Boolean(props.probeOpen))
const probeSection = ref<InstanceType<typeof UiFold> | null>(null)

onMounted(() => {
  void refreshDesktopInfo()
  if (props.probeOpen) (probeSection.value?.$el as HTMLElement | undefined)?.scrollIntoView({ block: 'start' })
})
</script>

<template>
  <SettingsHeader class="settings-heading" :title="title" />
  <SettingsBody class="settings-body">
    <SettingsRow title="系统通知" :description="supportsNotifications ? shell.notificationState.value.message : '当前设备不支持系统通知'">
      <Button v-if="supportsNotifications" variant="outline" size="md" @click="shell.openNotificationSettings">通知设置</Button>
    </SettingsRow>
    <NotificationSwitchPanel v-if="hasPermission('messages.review') && !hasPermission('operations.read')" />
    <template v-if="isDesktop">
      <SettingsRow title="关闭窗口时">
        <fieldset class="preference-options" :disabled="disabled">
          <TabButtons
            aria-label="关闭窗口时"
            :options="closeOptions"
            :model-value="preferences.closeBehavior"
            @update:model-value="(value: string) => setPreference({ closeBehavior: value as BizHubDesktopPreferences['closeBehavior'] })"
          />
        </fieldset>
      </SettingsRow>
      <SettingsRow title="开机自动启动" description="登录电脑后自动打开客户端。">
        <Switch
          :model-value="preferences.launchAtLogin"
          :disabled="disabled"
          @update:model-value="launchAtLogin => setPreference({ launchAtLogin })"
        />
      </SettingsRow>
      <SettingsRow title="自动检查客户端更新" description="关闭后仍可手动检查。">
        <Switch
          :model-value="preferences.automaticUpdates"
          :disabled="disabled"
          @update:model-value="automaticUpdates => setPreference({ automaticUpdates })"
        />
      </SettingsRow>
      <p v-if="!preferencesSupported" class="device-note">更新到新版客户端后可调整以上设置。</p>
      <SettingsRow title="客户端版本">
        {{ desktopInfo?.appVersion || (busy ? '读取中…' : '未知') }}
      </SettingsRow>
      <SettingsRow title="客户端更新" :description="desktopUpdateLabel">
        <Button variant="outline" size="md" :disabled="busy" @click="checkDesktopUpdate">检查更新</Button>
      </SettingsRow>
      <p v-if="error" class="device-error" role="alert">{{ error }}</p>
    </template>
    <SettingsRow v-else title="网页更新" description="网页会自动检查更新。">
      <Button variant="outline" size="md" @click="checkWebUpdate">检查更新</Button>
    </SettingsRow>
    <h3 class="device-title">客户端下载</h3>
    <SettingsRow title="macOS 电脑端（Apple 芯片）" description="固定地址下载最新苹果电脑安装包，装好后自动更新。">
      <Button variant="outline" size="md"
        :href="MACOS_APP_INSTALL_URL" icon-right="lucide-arrow-right">
        下载 macOS 版
      </Button>
    </SettingsRow>
    <SettingsRow title="Windows 电脑端（64 位）" description="固定地址下载最新 Windows 安装包，装好后自动更新。">
      <Button variant="outline" size="md"
        :href="WINDOWS_APP_INSTALL_URL" icon-right="lucide-arrow-right">
        下载 Windows 版
      </Button>
    </SettingsRow>
    <SettingsRow title="苹果手机 / iPad" description="通过苹果 TestFlight 安装，自动同步最新内测版。">
      <Button variant="outline" size="md"
        :href="IOS_APP_INSTALL_URL" icon-right="lucide-arrow-right">
        打开 TestFlight
      </Button>
    </SettingsRow>
    <SettingsRow title="安卓手机 / 平板" description="固定地址随时下载最新安卓安装包，装好后自动检查更新。">
      <Button variant="outline" size="md"
        :href="ANDROID_APP_INSTALL_URL" icon-right="lucide-arrow-right">
        下载最新安卓版
      </Button>
    </SettingsRow>
    <SettingsRow title="全部安装包下载页" description="电脑版与手机版安装包汇总，方便转发给团队成员。">
      <Button variant="outline" size="md"
        :href="ALL_DOWNLOADS_URL" icon-right="lucide-arrow-right">
        打开官网下载页
      </Button>
    </SettingsRow>
    <UiFold ref="probeSection" class="probe-section" :open="probeExpanded" @toggle="probeExpanded = ($event.target as HTMLDetailsElement).open" title="语音与遥控器检测">
      <RemoteProbePanel v-if="probeExpanded" />
    </UiFold>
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

.device-title {
  margin: var(--ds-space-6) 0 0;
  padding-top: var(--ds-space-4);
  border-top: 1px solid var(--ds-line);
  color: var(--ds-text);
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
}

.probe-section :deep(> summary) { font-weight: var(--ds-weight-medium); }
.device-note, .device-error { margin: var(--ds-space-3) 0; font-size: var(--ds-fs-caption); }
.device-note { color: var(--ds-muted); }
.device-error { color: var(--ds-danger); }
</style>
