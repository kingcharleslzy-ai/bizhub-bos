// 带搜索的官方下拉（frappe-ui 1.2.0 Combobox，trigger="button"）关掉后焦点掉到整页，键盘用户得从头再走：
// 它先把焦点给了弹层里的搜索框、后记“原来在哪”，所以还不回按钮。挂在 @update:open 上，打开时记住按钮，关掉时还回去。官方修好就删。
import { nextTick } from 'vue'

let opener: Element | null = null
export function returnFocus(open: boolean) {
  if (open) { opener = document.activeElement; return }
  const target = opener
  void nextTick(() => {
    const now = document.activeElement
    if (target instanceof HTMLButtonElement && (!now || now === document.body || now.closest("[data-slot='content']"))) target.focus()
  })
}
