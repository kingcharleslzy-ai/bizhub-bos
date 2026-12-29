// 这个账号在账本里能不能动某种单：问账本官方的权限判断，不看岗位名字（所有者 12-28：页面上的按钮按这个账号真能办的事放开）。
// 只决定给不给按钮；真存的时候账本还会按本人再判一次。
import { reactive } from 'vue'
import { call } from 'frappe-ui'
import { isReactivePhoneSurface } from '@/components/settings/settingsSurface'
import { currentUser } from './accounts'

const answers = reactive(new Map<string, boolean>())
const asked = new Map<string, Promise<boolean>>()
/** 问一次记住；没问到当没有，下次再问。 */
export function askMay(doctype: string, action = 'write'): Promise<boolean> {
  const key = [currentUser(), action, doctype].join('|')
  if (!asked.has(key)) {
    asked.set(key, call<{ has_permission: boolean }>('frappe.client.has_permission', { doctype, docname: '', perm_type: action })
      .then(({ has_permission }) => { answers.set(key, has_permission); return has_permission }, () => { asked.delete(key); return false }))
  }
  return asked.get(key)!
}
export function may(doctype: string, action = 'write'): boolean {
  void askMay(doctype, action)
  return answers.get([currentUser(), action, doctype].join('|')) ?? false
}
/** 手机上只看不改，和设置同一口径。 */
export const mayEdit = (doctype: string) => !isReactivePhoneSurface() && may(doctype)
