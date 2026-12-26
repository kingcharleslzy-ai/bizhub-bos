// 存好以后那条提示：带“撤回”，撤回也走账本官方保存（不是账本单子的自己给撤回办法）。
import { toast } from 'frappe-ui'
import { undoOfficial, type OfficialStep } from '@/erpnext/write/official'

export function savedToast(text: string, undo: OfficialStep[] | (() => Promise<unknown>), after: () => unknown) {
  async function takeBack() {
    await (typeof undo === 'function' ? undo() : undoOfficial(undo)).then(() => toast.success('已撤回'), error => toast.error((error as Error).message))
    await after()
  }
  toast.success(text, undo.length || typeof undo === 'function' ? { duration: 10_000, action: { label: '撤回', onClick: () => void takeBack() } } : {})
}
