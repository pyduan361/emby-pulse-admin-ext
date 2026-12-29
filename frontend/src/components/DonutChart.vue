<script setup>
/**
 * 纯 SVG 环形图 + 图例：替换旧页的 Chart.js doughnut。
 * items: [{ label, value }]
 */
import { computed } from 'vue'

const props = defineProps({
  items: { type: Array, default: () => [] },
  palette: {
    type: Array,
    default: () => ['#46624F', '#5E7F6C', '#b97a1a', '#2563a8', '#c0392b', '#55625a']
  }
})

const R = 54
const C = 2 * Math.PI * R

const total = computed(() => props.items.reduce((s, x) => s + (Number(x.value) || 0), 0))
const segs = computed(() => {
  let acc = 0
  return props.items.map((it, i) => {
    const v = Number(it.value) || 0
    const frac = total.value > 0 ? v / total.value : 0
    const seg = {
      label: it.label,
      value: v,
      pct: Math.round(frac * 1000) / 10,
      color: props.palette[i % props.palette.length],
      dash: `${Math.max(0, frac * C - 1.5)} ${C}`,
      offset: -acc * C
    }
    acc += frac
    return seg
  })
})
</script>

<template>
  <div class="dc-wrap">
    <div v-if="!items.length" class="dc-empty ep-muted">暂无数据</div>
    <template v-else>
      <svg viewBox="0 0 140 140" class="dc-svg" role="img" aria-label="占比环形图">
        <circle cx="70" cy="70" :r="R" class="dc-track" />
        <circle
          v-for="(s, i) in segs"
          :key="i"
          cx="70" cy="70" :r="R"
          class="dc-seg"
          :stroke="s.color"
          :stroke-dasharray="s.dash"
          :stroke-dashoffset="s.offset"
          :transform="'rotate(-90 70 70)'"
        >
          <title>{{ s.label }}：{{ s.value }}（{{ s.pct }}%）</title>
        </circle>
      </svg>
      <ul class="dc-legend">
        <li v-for="(s, i) in segs" :key="i">
          <span class="dot" :style="{ background: s.color }" />
          <span class="name">{{ s.label }}</span>
          <span class="val ep-num">{{ s.value }}</span>
        </li>
      </ul>
    </template>
  </div>
</template>

<style scoped>
.dc-wrap { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; justify-content: center; }
.dc-svg { width: 132px; height: 132px; flex: 0 0 auto; }
.dc-track { fill: none; stroke: var(--j-line-soft); stroke-width: 16; }
.dc-seg { fill: none; stroke-width: 16; stroke-linecap: butt; transition: stroke-dasharray .3s; }
.dc-legend { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 5px; min-width: 110px; }
.dc-legend li { display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--j-ink-3); }
.dc-legend .dot { width: 8px; height: 8px; border-radius: 50%; flex: 0 0 auto; }
.dc-legend .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 110px; }
.dc-legend .val { margin-left: auto; font-weight: 700; color: var(--j-ink); }
.dc-empty { font-size: 13px; padding: 24px 0; text-align: center; width: 100%; }
</style>
