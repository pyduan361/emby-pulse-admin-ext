<script setup>
/**
 * 轻量折线/面积图（纯 SVG，无第三方图表库依赖，跟随主题色）。
 * 数据点过多时按容器宽度抽稀，保证手机端也一样清晰。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

const props = defineProps({
  labels: { type: Array, default: () => [] },
  series: { type: Array, default: () => [] },
  height: { type: Number, default: 250 }
})

const wrap = ref(null)
const width = ref(640)
let ro = null
let onResize = null

onMounted(() => {
  const el = wrap.value
  if (!el) return
  const measure = () => { width.value = Math.max(280, Math.round(el.clientWidth || 640)) }
  measure()
  if (typeof ResizeObserver !== 'undefined') {
    ro = new ResizeObserver(measure)
    ro.observe(el)
  } else {
    onResize = measure
    window.addEventListener('resize', onResize)
  }
})
onBeforeUnmount(() => {
  if (ro) ro.disconnect()
  if (onResize) window.removeEventListener('resize', onResize)
})

const PAD = { l: 40, r: 12, t: 14, b: 26 }
const plotW = computed(() => Math.max(10, width.value - PAD.l - PAD.r))
const plotH = computed(() => Math.max(10, props.height - PAD.t - PAD.b))

const count = computed(() => Math.max(props.labels.length, ...props.series.map((s) => (s.data || []).length), 0))

const rawMax = computed(() => {
  let m = 0
  props.series.forEach((s) => (s.data || []).forEach((v) => { if (Number(v) > m) m = Number(v) }))
  return m
})
const niceMax = computed(() => {
  const m = rawMax.value
  if (m <= 0) return 4
  const pow = Math.pow(10, Math.floor(Math.log10(m)))
  const n = m / pow
  const step = n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10
  return step * pow
})

const yTicks = computed(() => {
  const out = []
  const small = niceMax.value < 4
  for (let i = 0; i <= 4; i++) {
    const v = (niceMax.value / 4) * i
    // 小数值（如峰值 1~3 次）时按一位小数显示，避免四舍五入后出现 2、2、1、1、0 这种重复刻度
    const label = small ? (Math.round(v * 10) / 10) : Math.round(v)
    out.push({ v: label, y: PAD.t + plotH.value - (plotH.value * i) / 4 })
  }
  return out
})

const xTicks = computed(() => {
  const n = count.value
  if (!n) return []
  const maxTicks = width.value < 440 ? 5 : 8
  const step = Math.max(1, Math.ceil(n / maxTicks))
  const out = []
  for (let i = 0; i < n; i += step) {
    out.push({ i, text: String(props.labels[i] == null ? '' : props.labels[i]), x: xAt(i) })
  }
  return out
})

function xAt(i) {
  const n = count.value
  if (n <= 1) return PAD.l
  return PAD.l + (plotW.value * i) / (n - 1)
}
function yAt(v) {
  const m = niceMax.value || 1
  return PAD.t + plotH.value - (plotH.value * Math.max(0, Number(v) || 0)) / m
}

const paths = computed(() => {
  return props.series.map((s) => {
    const data = s.data || []
    if (!data.length) return { name: s.name, color: s.color, d: '', area: '' }
    let d = ''
    for (let i = 0; i < data.length; i++) {
      d += (i === 0 ? 'M' : 'L') + xAt(i).toFixed(1) + ' ' + yAt(data[i]).toFixed(1)
    }
    let area = ''
    if (s.fill) {
      area = d + 'L' + xAt(data.length - 1).toFixed(1) + ' ' + (PAD.t + plotH.value) + 'L' + PAD.l + ' ' + (PAD.t + plotH.value) + 'Z'
    }
    return { name: s.name, color: s.color, dash: s.dash || '', fill: s.fill, d, area }
  })
})
</script>

<template>
  <div ref="wrap" class="chart" :style="{ height: height + 'px' }">
    <svg :width="width" :height="height" role="img" aria-label="每分钟请求量折线图">
      <!-- 横向网格 + Y 轴刻度 -->
      <g v-for="t in yTicks" :key="'y' + t.v">
        <line :x1="PAD.l" :x2="width - PAD.r" :y1="t.y" :y2="t.y" class="grid" />
        <text :x="PAD.l - 6" :y="t.y + 3.5" text-anchor="end" class="tick">{{ t.v }}</text>
      </g>
      <!-- X 轴刻度 -->
      <text v-for="t in xTicks" :key="'x' + t.i" :x="t.x" :y="height - 8" text-anchor="middle" class="tick">{{ t.text }}</text>
      <!-- 面积 + 折线 -->
      <g v-for="(p, i) in paths" :key="'s' + i">
        <path v-if="p.area" :d="p.area" :fill="p.color" opacity=".12" />
        <path
          v-if="p.d"
          :d="p.d"
          fill="none"
          :stroke="p.color"
          :stroke-width="p.fill ? 2 : 1.4"
          :stroke-dasharray="p.dash"
          stroke-linejoin="round"
          stroke-linecap="round"
        />
      </g>
    </svg>
  </div>
</template>

<style scoped>
.chart { position: relative; width: 100%; }
svg { display: block; }
.grid { stroke: var(--j-line-soft); stroke-width: 1; }
.tick { fill: var(--j-ink-4); font-size: 10.5px; font-variant-numeric: tabular-nums; }
</style>
