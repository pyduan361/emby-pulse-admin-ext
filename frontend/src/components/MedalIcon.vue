<script setup>
/**
 * 勋章图形：纯 SVG 圆形（双圈 + 虚线刻度环 + 底部双飘带 + 中央 motif），与旧版同款。
 * 未获得时统一走 locked 配色，已获得按铜 / 银 / 金 / 钻上色。
 */
import { computed, useId } from 'vue'
import { MOTIFS, TIER_COLORS } from '../data/medals'

const props = defineProps({
  medal: { type: Object, required: true },
  got: { type: Boolean, default: false }
})

const uid = useId().replace(/[^a-zA-Z0-9_-]/g, '')
const clipId = computed(() => `ep-medal-clip-${uid}`)
const colors = computed(() => TIER_COLORS[props.got ? props.medal.tier : 'locked'] || TIER_COLORS.locked)
const motif = computed(() => MOTIFS[props.medal.motif] || MOTIFS.star)
</script>

<template>
  <svg viewBox="0 0 80 92" role="img" :aria-label="(medal.name || '勋章') + '勋章'" focusable="false">
    <defs>
      <clipPath :id="clipId"><circle cx="40" cy="38" r="27" /></clipPath>
    </defs>
    <polygon points="26,58 38,66 34,90 27,82 20,88" :fill="colors.ribbon2" />
    <polygon points="54,58 42,66 46,90 53,82 60,88" :fill="colors.ribbon1" />
    <circle cx="40" cy="38" r="34" :fill="colors.outer" />
    <circle cx="40" cy="38" r="30.5" fill="none" :stroke="colors.ring" stroke-width="1.6" stroke-dasharray="3 4" />
    <circle cx="40" cy="38" r="27" :fill="colors.inner" />
    <g v-if="got" :clip-path="`url(#${clipId})`">
      <ellipse cx="29" cy="20" rx="20" ry="10" fill="#ffffff" opacity=".45" transform="rotate(-24 29 20)" />
    </g>
    <!-- eslint-disable-next-line vue/no-v-html -->
    <g
      transform="translate(28 26)"
      fill="none"
      :stroke="colors.icon"
      stroke-width="1.9"
      stroke-linecap="round"
      stroke-linejoin="round"
      :color="colors.icon"
      v-html="motif"
    />
    <template v-if="got && medal.tier === 'diamond'">
      <path d="M62 12l1.6 4 4 1.6-4 1.6L62 23l-1.6-3.8-4-1.6 4-1.6z" fill="#bfe9fb" />
      <path d="M16 20l1.1 2.8 2.8 1.1-2.8 1.1L16 27.8l-1.1-2.8-2.8-1.1 2.8-1.1z" fill="#dff4fd" />
    </template>
  </svg>
</template>
