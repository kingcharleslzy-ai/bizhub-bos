// 这个账号在账本里能不能动某种单：问账本官方的权限判断，不看岗位名字（所有者 12-28：页面上的按钮按这个账号真能办的事放开）。
// 只决定给不给按钮；真存的时候账本还会按本人再判一次。
import { reactive } from 'vue'
import { call } from 'frappe-ui'
import { isReactivePhoneSurface } from '@/components/settings/settingsSurface'
import { currentUser } from './accounts'
import { USER_STATE_CLEARED_EVENT } from '@/clientState'

const answers = reactive(new Map<string, boolean>())
const asked = new Map<string, Promise<boolean>>()
if (typeof window !== 'undefined') window.addEventListener(USER_STATE_CLEARED_EVENT, () => { answers.clear(); asked.clear() })
/** 操作前只合并在途核对，不复用上一次的许可。按钮显隐才看已经问过的答案。 */
export function askMay(doctype: string, action = 'write'): Promise<boolean> {
  const key = [currentUser(), action, doctype].join('|')
  if (!asked.has(key)) {
    const pending = call<{ has_permission: boolean }>('frappe.client.has_permission', { doctype, docname: '', perm_type: action })
      .then(({ has_permission }) => has_permission, () => null)
      .then(ok => {
        if (asked.get(key) !== pending) return false
        asked.delete(key)
        if (ok !== null) answers.set(key, ok)
        return ok ?? false
      })
    asked.set(key, pending)
  }
  return asked.get(key)!
}
export function may(doctype: string, action = 'write'): boolean {
  const key = [currentUser(), action, doctype].join('|')
  if (!answers.has(key)) void askMay(doctype, action)
  return answers.get(key) ?? false
}
/** 手机上只看不改，和设置同一口径。 */
export const mayEdit = (doctype: string) => !isReactivePhoneSurface() && may(doctype)
