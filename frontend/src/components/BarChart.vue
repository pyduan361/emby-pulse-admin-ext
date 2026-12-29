<script setup>
/**
 * 纯 SVG 柱状图：用于数据洞察的小时生物钟 / 月度趋势 / 各类统计。
 * 不依赖 Chart.js，自适应容器宽度，主题色走 CSS 变量。
 */
import { computed } from 'vue'

const props = defineProps({
  labels: { type: Array, default: () => [] },
  values: { type: Array, default: () => [] },
  unit: { type: String, default: '' },
  height: { type: Number, default: 170 },
  maxTicks: { type: Number, default: 12 }
})

const W = 720
const PAD_L = 34
const PAD_R = 10
const PAD_T = 12
const PAD_B = 24

const H = computed(() => props.height)
const maxVal = computed(() => {
  const m = Math.max(0, ...props.values.map((v) => Number(v) || 0))
  return m > 0 ? m : 1
})
const ticks = computed(() => {
  const n = 4
  return Array.from({ length: n + 1 }, (_, i) => {
    const v = (maxVal.value / n) * i
    return { y: PAD_T + (H.value - PAD_T - PAD_B) * (1 - i / n), text: fmt(v) }
  })
})
const bars = computed(() => {
  const n = props.values.length || 1
  const innerW = W - PAD_L - PAD_R
  const innerH = H.value - PAD_T - PAD_B
  const slot = innerW / n
  const bw = Math.max(2, Math.min(28, slot * 0.58))
  return props.values.map((v, i) => {
    const val = Number(v) || 0
    const h = Math.max(val > 0 ? 2 : 0, (val / maxVal.value) * innerH)
    return {
      x: PAD_L + slot * i + (slot - bw) / 2,
      y: PAD_T + innerH - h,
      w: bw,
      h,
      label: props.labels[i] ?? '',
      value: val,
      cx: PAD_L + slot * i + slot / 2
    }
  })
})
const xLabels = computed(() => {
  const n = bars.value.length
  if (!n) return []
  const step = Math.max(1, Math.ceil(n / props.maxTicks))
  const out = []
  for (let i = 0; i < n; i += step) out.push({ x: bars.value[i].cx, text: bars.value[i].label, i })
  if (n <= props.maxTicks) return bars.value.map((b) => ({ x: b.cx, text: b.label }))
  return out
})

function fmt(v) {
  const n = Number(v) || 0
  return Math.abs(n) >= 100 ? Math.round(n) : Math.round(n * 10) / 10
}
</script>

<template>
  <div class="bc-wrap">
    <svg class="bc-svg" :viewBox="`0 0 ${W} ${H}`" preserveAspectRatio="none" role="img" :aria-label="`柱状图，共 ${values.length} 项`">
      <g class="bc-grid">
        <line v-for="(t, i) in ticks" :key="i" :x1="PAD_L" :x2="W - PAD_R" :y1="t.y" :y2="t.y" />
      </g>
      <g class="bc-axis">
        <text v-for="(t, i) in ticks" :key="'y' + i" :x="PAD_L - 6" :y="t.y + 3" text-anchor="end">{{ t.text }}</text>
      </g>
      <g>
        <rect
          v-for="(b, i) in bars"
          :key="i"
          :x="b.x" :y="b.y" :width="b.w" :height="b.h" rx="2"
          class="bc-bar"
        >
          <title>{{ b.label }}：{{ b.value }}{{ unit }}</title>
        </rect>
      </g>
      <g class="bc-axis">
        <text v-for="(l, i) in xLabels" :key="'x' + i" :x="l.x" :y="H - 6" text-anchor="middle">{{ l.text }}</text>
      </g>
    </svg>
  </div>
</template>

<style scoped>
.bc-wrap { width: 100%; }
.bc-svg { display: block; width: 100%; height: auto; max-height: 280px; overflow: visible; }
.bc-grid line { stroke: var(--j-line-soft); stroke-width: 1; stroke-dasharray: 3 4; }
.bc-axis text { font-size: 9px; fill: var(--j-ink-4); font-family: ui-monospace, monospace; }
.bc-bar { fill: var(--j-leaf); opacity: .92; transition: opacity .15s; }
.bc-bar:hover { opacity: 1; fill: var(--j-amber); }
</style>
