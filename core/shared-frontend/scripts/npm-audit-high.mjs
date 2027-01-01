// 前端依赖审计：照 `npm audit --audit-level=high` 拦高危和严重，只放过下面登记的告警，过了到期日自动不再放过。
// 在要审计的前端目录（frontend）里运行：node ../shared-frontend/scripts/npm-audit-high.mjs
// 登记在 handover tasks-20261117/transitional-removal-list.md；上游发了修好的版本、锁刷新后，删掉那一行。
import { execFileSync } from 'node:child_process'

// 写法：'GHSA-编号': '到期日'，上面一行写清为什么碰不到。现在一条都没有。
const ALLOWED = {}

let raw
try {
  raw = execFileSync('npm', ['audit', '--json'], { encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 })
} catch (error) {
  raw = error.stdout // npm audit 有漏洞时退出码非 0，报告照样在标准输出里
}
const report = JSON.parse(raw || '{}')
if (!report.vulnerabilities) {
  console.error('npm audit 没给出报告：', raw)
  process.exit(1)
}

const today = new Date().toISOString().slice(0, 10)
const blocked = new Map()
const allowed = new Set()
for (const vuln of Object.values(report.vulnerabilities)) {
  for (const via of vuln.via) {
    if (typeof via === 'string' || !['high', 'critical'].includes(via.severity)) continue // 字符串是“经由别的包”，源头告警另有一条
    const id = via.url.split('/').pop()
    if (ALLOWED[id] && today <= ALLOWED[id]) allowed.add(`${id}（${via.name}，放到 ${ALLOWED[id]}）`)
    else blocked.set(`${id} ${via.name}`, `${via.severity}：${via.title} ${via.url}`)
  }
}

for (const line of allowed) console.log(`已登记放过：${line}`)
if (blocked.size) {
  for (const [key, detail] of blocked) console.error(`高危依赖告警：${key} ${detail}`)
  process.exit(1)
}
console.log('依赖审计通过：没有未登记的高危或严重告警。')
