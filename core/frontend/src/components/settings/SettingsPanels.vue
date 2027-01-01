<script setup lang="ts">
// 设置：左边五项、右边一页（所有者 12-24 点头的样图）。小窗口（SettingsWindow）和直接打开 /settings 的整页共用这一份。
// 谁看得到哪一项照旧：成员和权限只给系统管理员，备份和版本给系统管理员和会计经理。
import { computed, inject, onMounted, ref, watch } from 'vue'
import { Alert, Button, SettingsRow } from 'frappe-ui'
import { currentUserIsAdmin } from '../../erpnext/accounts'
import { ensureErpnextSession } from '../../erpnext/session'
import { useClientPreferences } from '../../composables/useClientPreferences'
import { settingsShellKey } from '../../composables/settingsShell'
import AccountPasswordPanel from './AccountPasswordPanel.vue'
import AppearancePanel from './AppearancePanel.vue'
import DevicePanel from './DevicePanel.vue'
import PersonalAccountPanel from './PersonalAccountPanel.vue'
import SettingsSheet from './SettingsSheet.vue'
import SystemConnectionPanel from './SystemConnectionPanel.vue'
import { desktopDeskRole, isPhoneSettingsSurface } from './settingsSurface'

const props = defineProps<{ tab: string }>()
const emit = defineEmits<{ 'update:tab': [tab: string] }>()

const shell = inject(settingsShellKey)!
const { isDesktop, switchDesktopAccount, busy, error } = useClientPreferences()
const accountsAdmin = ref<boolean | null>(null)
// 手机（App 壳或窄屏浏览器）打开时，成员和权限只读（事项 #241）。
const phone = isPhoneSettingsSurface()

const items = computed(() => [
  { key: 'account', label: '我的账号' },
  { key: 'appearance', label: '外观' },
  { key: 'device', label: phone ? '这台手机' : '这台电脑' },
  { key: 'team', label: '成员和权限', hidden: !accountsAdmin.value },
  { key: 'system', label: '备份和版本', hidden: !accountsAdmin.value && !desktopDeskRole() },
].filter(item => !item.hidden))

// 旧链接：?tab=remote 是“语音与遥控器检测”（现在在这台电脑底部，自动展开），?tab=notifications 是本机通知。
const probe = computed(() => props.tab === 'remote')
const wanted = computed(() => (['remote', 'notifications'].includes(props.tab) ? 'device' : props.tab))
const selected = computed(() => items.value.find(item => item.key === wanted.value))
onMounted(async () => {
  accountsAdmin.value = await ensureErpnextSession() === 'ready' && await currentUserIsAdmin()
})
watch([selected, accountsAdmin], () => {
  if (!selected.value && accountsAdmin.value !== null) emit('update:tab', 'account')
}, { immediate: true })
</script>

<template>
  <div class="settings-panels">
    <nav class="settings-panels__nav" aria-label="设置分组">
      <button v-for="item in items" :key="item.key" type="button" :aria-current="selected?.key === item.key ? 'page' : undefined"
        @click="emit('update:tab', item.key)">{{ item.label }}</button>
    </nav>
    <SettingsSheet class="settings-panels__sheet">
      <PersonalAccountPanel v-if="selected?.key === 'account'">
        <SettingsRow v-if="isDesktop" title="切换企业账号">
          <Button variant="outline" size="md" :disabled="busy" @click="switchDesktopAccount">切换企业账号</Button>
        </SettingsRow>
        <Alert v-if="isDesktop && error" theme="red" :title="error" role="alert" />
        <SettingsRow title="退出当前账号" description="结束此设备上的登录会话。">
          <Button variant="outline" size="md" @click="shell.logout">退出当前账号</Button>
        </SettingsRow>
      </PersonalAccountPanel>
      <AppearancePanel v-else-if="selected?.key === 'appearance'" />
      <DevicePanel v-else-if="selected?.key === 'device'" :key="probe ? 'probe' : 'plain'" :title="selected.label" :probe-open="probe" />
      <AccountPasswordPanel v-else-if="selected?.key === 'team'" :read-only="phone" />
      <SystemConnectionPanel v-else-if="selected?.key === 'system'" :admin="!!accountsAdmin" />
      <p v-else class="settings-panels__loading" role="status">正在读取账号权限…</p>
    </SettingsSheet>
  </div>
</template>

<style scoped>
.settings-panels {
  display: grid;
  grid-template-columns: 148px minmax(0, 1fr);
  align-items: start;
  gap: var(--ds-space-4);
  min-width: 0;
}
.settings-panels__nav { display: flex; flex-direction: column; gap: var(--ds-space-1); min-width: 0; }
.settings-panels__nav button {
  padding: var(--ds-space-2) var(--ds-space-3);
  border: 0;
  border-radius: var(--ds-radius);
  background: none;
  color: var(--ds-secondary);
  font: inherit;
  font-size: var(--ds-fs-caption);
  text-align: left;
  white-space: nowrap;
  cursor: pointer;
}
.settings-panels__nav button:hover { background: var(--ds-hover); }
.settings-panels__nav button[aria-current="page"] { background: var(--ds-card); color: var(--ds-text); font-weight: var(--ds-weight-medium); }
.settings-panels__loading { padding: var(--ds-space-6); color: var(--ds-muted); }
@media (max-width: 639px) {
  .settings-panels { grid-template-columns: minmax(0, 1fr); gap: var(--ds-space-3); }
  /* 折行而不是横向滚动：电视上用遥控器翻不到右边被挡住的那几项 */
  .settings-panels__nav { flex-flow: row wrap; }
}
</style>
