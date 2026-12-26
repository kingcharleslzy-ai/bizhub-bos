import type { InjectionKey, Ref } from 'vue'
import type { PwaNotificationState } from '@bizhub-shared/pwaNotifications'

export const settingsShellKey: InjectionKey<{
  logout: () => Promise<void>
  notificationState: Ref<PwaNotificationState>
  openNotificationSettings: () => void
  /** 这个账号能改左边菜单时才有 */
  editMenu: Readonly<Ref<(() => void) | undefined>>
}> = Symbol('settingsShell')
