/**
 * 统一异常计数合同（attention.nav-counts / module-view）：某模块读取失败时
 * count 为 null、status 为 unknown，known_count 是已读到的部分。
 * 真实 0 保持 0；总数未知返回 null，不折成 0。
 */
export function attentionCount(value: unknown, status: unknown, fallback: number): number | null {
  if (String(status || '').toLowerCase() === 'unknown' || value === null) return null
  const parsed = Math.round(Number(value))
  return value !== undefined && value !== '' && Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback
}
