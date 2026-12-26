// 老板把一件事交给财务或值班台、收回来自己办，用本人登录直接写账本；谁能接、值班台现在接不接得了活由后台说（getReceivers）。
import { computed, shallowRef } from 'vue'
import { call } from 'frappe-ui'
import { getReceivers, type Receiver } from '@/api'
import { sayDuty } from '@/utils/businessText'
import { answerDuty, executeAttentionAction, nativeActionKey, replyTodoOf, reviewActionOf, type Asking, type AttentionItem } from './attention'
import { DIRECT_INTAKE_DECLARED } from './directIntake'

const book = shallowRef<{ me: string; people: Receiver[] }>({ me: '', people: [] })
export const receivers = computed(() => book.value.people)
/** 值班台有自己账号的站点才有；交给它、回它的话都直接写在账本待办上。 */
export const dutyReceiver = computed(() => receivers.value.find((row) => row.duty))
export async function loadReceivers() {
  book.value = await getReceivers().then(({ data }) => ({
    ...data, people: data.people.map((row) => ({ ...row, label: sayDuty(row.label), gap: sayDuty(row.gap) })),
  }), () => ({ me: '', people: [] }))
}
/** 这件事现在在谁手上（只说财务、值班台；在老板自己手上的不说）。 */
export const holderOf = (item: AttentionItem) => receivers.value.find((row) => item.assignees.includes(row.user))

/** 待审单在等您定：在您手上，或值班台正拿着问您——两种都摆“按原样入账”那张卡（通用版才有这张卡）。 */
export const bookable = (item: AttentionItem, asking?: Asking | null) => item.waiting || Boolean(DIRECT_INTAKE_DECLARED && asking && reviewActionOf(item))

/** 交出去（收回来就是交给自己）：共享来件、记话、改派由账本一次办完，总管出的确认卡走同一处。 */
const give = (todo: string, to: string, words: string, held = false) =>
  call('bizhub_erp.attention_board.hand_over', { todo, to, words, held })

/** 值班台改完账只是告诉一声时给的那一句，和后端 duty_todo_store.NOTED 一字不差；写明不用再记，点的人才知道选了会怎样（#4795）。 */
export const NOTED = '知道了，不用再记'

/** 交出去之前当场再问一次值班台接不接得了活：没人接就不交，免得事情石沉大海。 */
async function ready(to: Receiver) {
  await loadReceivers()
  const now = receivers.value.find((row) => row.user === to.user)
  if (!now) throw new Error(`现在不能交给${to.label}，请刷新后再试`)
  if (now.gap) throw new Error(`${now.gap}，现在没人接，这句没送出去`)
}

/** ``to`` 不给就是收回来自己办。 */
export async function handOver(item: AttentionItem, to: Receiver | undefined, words: string) {
  const todo = replyTodoOf(item, book.value.me)
  if (!todo) throw new Error('这件事没有待办可以交，请刷新后再试')
  if (to) await ready(to)
  if (to?.duty) await give(todo, to.user, words || '这件交给你办')
  // 带标记的不是说给值班台的话：交给人、收回以后，账本的工作台不再把它算成值班台在办。
  else await give(todo, to?.user || book.value.me, `${to ? `交给${to.label}` : '收回来自己办'}${words ? `：${words}` : ''}`, true)
}

/** 对一件事说一句（在问你时就是回答它），该走哪条路只在这里判：工作台和总管聊天里“等您回”共用。 */
export async function tellDuty(item: AttentionItem, owner: string, text: string, asking?: Asking) {
  if (!dutyReceiver.value) await loadReceivers() // 没开过工作台的也先问清有没有值班台、接不接得了活，两边才走同一条路
  const actionKey = reviewActionOf(item)?.key || item.actionKey || nativeActionKey(item, true)
  if (dutyReceiver.value && holderOf(item)?.duty) {
    // 本来就在值班台手上：先问它接不接得了，再记一句，它接着办。它改完账只是告诉一声的（现成答案只有 NOTED 那一句），点了就把这件关掉。
    const todo = asking?.todo || replyTodoOf(item, owner), notice = asking?.suggestions.join() === NOTED && text.trim() === NOTED
    if (!notice) await ready(dutyReceiver.value)
    await answerDuty(todo, text)
    if (notice) await call('frappe.client.set_value', { doctype: 'ToDo', name: todo, fieldname: 'status', value: 'Closed' })
  } else if (dutyReceiver.value && item.rows.length) {
    await handOver(item, dutyReceiver.value, text)
  } else if (actionKey) {
    const action = asking && actionKey.includes(':erpnext:') ? 'answer_duty' : 'handoff'
    const result = await executeAttentionAction(actionKey, action, text)
    if (result?.status !== 'handed_off') throw new Error('记账员暂时没收到，请刷新后再试。')
  } else {
    const target = asking?.todo || replyTodoOf(item, owner)
    if (!target) throw new Error('这条没有待办可以回话')
    await answerDuty(target, text)
  }
}

/** 账上的一张单记错了，写一句交给值班台改：一张单一条待办，还开着就接着用那条。 */
export async function askDutyToFix(doctype: string, name: string, words: string) {
  const to = dutyReceiver.value
  if (!to) throw new Error('这里没有记账员')
  await ready(to)
  // 编号只有两段：账本作废单据时会关掉“范围:规则:单号”三段的待办，改账就要作废旧单，这条不能被关。
  const key = `handover:${name}`
  const [open] = await call<{ name: string }[]>('frappe.client.get_list', {
    doctype: 'ToDo', filters: { bizhub_todo_key: key, status: 'Open' }, limit_page_length: 1 })
  // 新建时先挂在老板名下，话记上了再交过去。标题就用他说的头一句，几件一起交也分得清哪件是哪件。
  const title = words.trim().split('\n')[0]!.slice(0, 40).replace(/[&<>]/g, ' ')
  const todo = open?.name || (await call<{ name: string }>('frappe.client.insert', { doc: {
    doctype: 'ToDo', bizhub_todo_key: key, description: `原因：${title}`, allocated_to: book.value.me,
    reference_type: doctype, reference_name: name } })).name
  await give(todo, to.user, words)
}
