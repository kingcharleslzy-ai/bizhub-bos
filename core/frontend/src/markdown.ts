// 总监回答正文的 Markdown（列表、表格、加粗）显示成排好版的样子：marked 转换（和 frappe-ui 自带的 markdownToHTML 同一套参数），
// dompurify 过滤掉脚本、事件、javascript: 链接等再交给页面。两样都是 frappe-ui 已经带进来的同一份（所有者 11-30 批正式声明）。
import { Marked } from 'marked'
import cjkFriendly from 'marked-cjk-friendly'
import DOMPurify from 'dompurify'
import { sayDuty } from '@/utils/businessText'

// 官方规则里 **…。** 后面紧跟汉字不算加粗，星号会露出来；用现成的中日韩扩展补上。
const marked = new Marked(cjkFriendly())

export function markdownHtml(text: string): string {
  const html = marked.parse(sayDuty(text || ''), { gfm: true, breaks: true, async: false }) as string
  return DOMPurify.sanitize(html, { USE_PROFILES: { html: true } })
}
