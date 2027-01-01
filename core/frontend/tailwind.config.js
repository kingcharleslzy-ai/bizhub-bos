// 官方零件（frappe-ui）的样式：照官方预设，只改三处。规矩见 docs/current-contracts/frontend-design-system.md。
// 1. 表单插件改成“按类名”：只给官方零件自己的输入框上样式，不接管我们页面里的原生下拉、输入框。
// 2. 只扫官方零件的源码：我们的页面不写 Tailwind 类名，样子照旧用 tokens.css 的设计变量，免得类名撞上。
// 3. 字号对到我们的六级（12 / 13 / 15 / 16 / 22 / 28）：官方的 14 变 15，17 变 16，18、20、24 变 22。
//    都乘上“设置 → 字体大小”的倍数，和页面里的字一起变大变小。
//    官方的加粗档（text-base-medium 这类）是另写的类名，不跟着 fontSize 走，要一起换，不然标题反而比说明小一号。
import forms from '@tailwindcss/forms'
import preset, { content } from 'frappe-ui/tailwind'
import plugin from 'tailwindcss/plugin'

const size = (px, letterSpacing = '0.02em', lineHeight = '1.35') => [`calc(${px} * var(--ds-font-scale, 1))`, { lineHeight, letterSpacing, fontWeight: 420 }]
const fontSize = {
  xs: size('12px'),
  sm: size('13px'),
  'p-xs': size('12px', '0.02em', '1.6'),
  'p-sm': size('13px', '0.015em', '1.5'),
  base: size('15px'),
  'p-base': size('15px', '0.02em', '1.5'),
  md: size('15px'),
  lg: size('16px'),
  xl: size('16px'),
  '2xl': size('22px', '0.005em'),
  '3xl': size('22px', '0.005em'),
  '4xl': size('22px', '0.005em'),
}
const weighted = Object.entries(fontSize).flatMap(([name, [px]]) => ['medium', 'semibold', 'bold'].map((weight) => [`.text-${name}-${weight}`, { fontSize: px }]))

/** @type {import('tailwindcss').Config} */
export default {
  presets: [{ ...preset, plugins: preset.plugins.map((plugin) => (plugin === forms ? forms({ strategy: 'class' }) : plugin)) }],
  content,
  // 页面里写在官方零件参数上的图标名（源码不扫，见上面第 2 条），用到的在这里点名。
  safelist: ['lucide-arrow-right', 'lucide-check', 'lucide-chevron-down', 'lucide-chevron-right'],
  theme: { extend: { fontSize } },
  plugins: [plugin(({ addComponents }) => addComponents(Object.fromEntries(weighted)))],
}
