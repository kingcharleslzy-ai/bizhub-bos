import { ref } from 'vue'

// 设置小窗口开着哪一页；关着是 null。窗口只在 App.vue 装一次，哪里要开设置都调 openSettings。
export const settingsWindowTab = ref<string | null>(null)

export function openSettings(tab = 'account') {
  settingsWindowTab.value = tab
}

export function closeSettings() {
  settingsWindowTab.value = null
}
