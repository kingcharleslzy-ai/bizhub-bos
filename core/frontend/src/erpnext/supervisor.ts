// 设备间“近 7 天出过的错”直读 ERPNext 报错日志（按标题合并计数，选中一种才读全文）。
// 发出去的微信不再在页面上逐条列，每一种消息的“上一次”由主动发消息的设置读口给（议题 #5515）。
import type { Ref } from 'vue'
import { useCall, useDoc, useList } from 'frappe-ui'

export interface ErrorLogRow {
  name: string
  method: string | null
  creation: string
  reference_doctype?: string | null
  reference_name?: string | null
}

export interface ErrorLogGroupRow {
  method: string | null
  n: number
  last: string
}

/**
 * 近几天的报错日志按标题分组计数（运行状态“出过的错”）。服务器分组计数，给真实总数，不受读取条数限制；
 * 读报错日志要系统管理员权限，所有者有。
 */
export function useErrorLogGroups(since: Ref<string>, key: string) {
  return useCall<ErrorLogGroupRow[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list',
    method: 'POST',
    params: () => ({
      doctype: 'Error Log',
      fields: ['method', { COUNT: 'name', as: 'n' }, { MAX: 'creation', as: 'last' }],
      filters: [['creation', '>=', since.value]],
      group_by: 'method',
      order_by: 'method asc',
      limit_page_length: 200,
    }),
    cacheKey: ['desktop-supervisor-error-groups', key, since.value],
  })
}

/** 最近一条报错日志：详情里给出错全文用。 */
export function useLatestErrorLog(since: Ref<string>) {
  return useList<ErrorLogRow>({
    doctype: 'Error Log',
    fields: ['name', 'method', 'creation'],
    filters: () => ({ creation: ['>=', since.value] }) as never,
    orderBy: 'creation desc',
    limit: 1,
    cacheKey: ['desktop-supervisor-error-latest'],
  })
}

/** 一条报错日志的全文：选中才读。 */
export function useErrorLog(name: string) {
  return useDoc<{ name: string; method: string | null; error: string | null; creation: string }>({ doctype: 'Error Log', name })
}
