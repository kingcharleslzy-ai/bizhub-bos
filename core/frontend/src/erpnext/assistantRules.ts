// 写给助手的规矩：一行一条，停用的行首写“（停用）”，只给某一位的写“（只给总管）”（写法见定制目录的 rules）。

export interface Rule { off: boolean; to: string; text: string }
const STOPPED = '（停用）'
const markOf = (assistant: string) => `（只给${assistant}）`
export function parseRule(line: string): Rule {
  const off = line.startsWith(STOPPED)
  const [, to = '', text = ''] = (off ? line.slice(STOPPED.length) : line).match(/^(?:（只给([^）]+)）)?(.*)$/) || []
  return { off, to, text }
}
export const ruleLine = ({ off, to, text }: Rule) => `${off ? STOPPED : ''}${to ? markOf(to) : ''}${text}`
