// 写给助手的规矩：一行一条，停用的行首写“（停用）”，只给某一位的写“（只给总管）”（写法见定制目录的 rules）。
import { readRules, type OfficialStep } from './write/official'

export interface Rule { off: boolean; to: string; text: string }
const STOPPED = '（停用）'
const markOf = (assistant: string) => `（只给${assistant}）`
export function parseRule(line: string): Rule {
  const off = line.startsWith(STOPPED)
  const [, to = '', text = ''] = (off ? line.slice(STOPPED.length) : line).match(/^(?:（只给([^）]+)）)?(.*)$/) || []
  return { off, to, text }
}
export const ruleLine = ({ off, to, text }: Rule) => `${off ? STOPPED : ''}${to ? markOf(to) : ''}${text}`

/** 只给这一位的几句，页面上去掉行首的记号。 */
export async function rulesOnlyFor(assistant: string): Promise<string> {
  const mark = markOf(assistant)
  return (await readRules()).rules.filter(line => line.startsWith(mark)).map(line => line.slice(mark.length)).join('\n')
}
/** 换掉只给这一位的几句，别的规矩原样留着；当场现读再改，不盖掉别人刚加的。 */
export async function rulesOnlyForStep(assistant: string, note: string): Promise<OfficialStep> {
  const mark = markOf(assistant)
  const { modified, rules } = await readRules()
  const mine = note.split('\n').map(line => line.trim()).filter(Boolean).map(line => mark + line)
  return { op: 'rules', doctype: 'System Settings', name: 'System Settings', modified,
    values: { rules: [...rules.filter(line => !line.startsWith(mark)), ...mine] }, before: { rules } }
}
