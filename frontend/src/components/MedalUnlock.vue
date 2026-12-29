<script setup>
/**
 * 勋章解锁全屏动画：光芒旋转 + 金尘/花瓣下落 + 勋章落位 + 文案依次淡入。
 * 体验模式（demo）只播放动画，不领取奖励；真实领取时由父组件在关闭后刷新余额。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import MedalIcon from './MedalIcon.vue'
import { medalCondText } from '../data/medals'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  found: { type: Object, default: null }, // { cat, m, idx }
  award: { type: Number, default: 0 },
  demo: { type: Boolean, default: true }
})
const emit = defineEmits(['update:modelValue'])

const petals = ref([])
let uid = 0

const medal = computed(() => (props.found && props.found.m) || null)
const condText = computed(() => (props.found ? medalCondText(props.found) : ''))

function close() { emit('update:modelValue', false) }
function onKey(e) { if (e.key === 'Escape') close() }

function makePetals() {
  const list = []
  for (let i = 0; i < 16; i++) {
    const w = 8 + Math.random() * 9
    list.push({
      kind: 'petal',
      key: 'p' + (++uid),
      style: {
        left: Math.round(Math.random() * 96) + '%',
        width: Math.round(w) + 'px',
        height: Math.round(w * 1.35) + 'px',
        '--dx': Math.round(Math.random() * 100 - 50) + 'px',
        '--dy': '80vh',
        '--rr': '220deg',
        '--t': (2.8 + Math.random() * 1.6).toFixed(2) + 's',
        '--d': (0.5 + Math.random() * 1.2).toFixed(2) + 's'
      }
    })
  }
  for (let i = 0; i < 26; i++) {
    const w = 4 + Math.random() * 7
    list.push({
      kind: 'dust',
      key: 'd' + (++uid),
      style: {
        left: Math.round(Math.random() * 97) + '%',
        width: Math.round(w) + 'px',
        height: Math.round(w) + 'px',
        '--dx': Math.round(Math.random() * 90 - 45) + 'px',
        '--t': (2.4 + Math.random() * 1.8).toFixed(2) + 's',
        '--d': (0.35 + Math.random() * 1.4).toFixed(2) + 's'
      }
    })
  }
  return list
}

watch(() => props.modelValue, (open) => {
  if (typeof window === 'undefined') return
  if (open) {
    petals.value = makePetals()
    window.addEventListener('keydown', onKey)
  } else {
    petals.value = []
    window.removeEventListener('keydown', onKey)
  }
})

onBeforeUnmount(() => {
  if (typeof window !== 'undefined') window.removeEventListener('keydown', onKey)
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="modelValue && found"
      class="unlock"
      role="dialog"
      aria-modal="true"
      :aria-label="demo ? '勋章解锁体验' : '勋章解锁'"
      @click.self="close"
    >
      <div class="rays" aria-hidden="true" />
      <div class="icon" aria-hidden="true">
        <MedalIcon :medal="medal" :got="true" />
      </div>
      <div class="tx">
        <div class="k">{{ demo ? '勋章解锁体验' : '勋章解锁' }}</div>
        <div class="nm">{{ medal.name }}</div>
        <div class="cd">{{ condText }}</div>
        <div v-if="demo" class="rw">体验模式 · 仅播放动画，不发放茉莉币</div>
        <div v-else-if="award > 0" class="rw">奖励 · 茉莉币 +{{ award }}</div>
        <button type="button" class="ubtn" @click="close">太棒了</button>
      </div>
      <div class="ptals" aria-hidden="true">
        <span
          v-for="p in petals"
          :key="p.key"
          :class="p.kind === 'dust' ? 'dust' : 'drift'"
          :style="p.style"
        />
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.unlock {
  position: fixed;
  inset: 0;
  z-index: 520;
  overflow: hidden;
  background: radial-gradient(circle at 50% 36%, #0c3b26 0%, #072418 55%, #04150d 100%);
  color: #FBF7EE;
  text-align: center;
}

.rays {
  position: absolute;
  left: 50%;
  top: 33%;
  width: 360px;
  height: 360px;
  margin: -180px 0 0 -180px;
  border-radius: 50%;
  background: conic-gradient(from 0deg at 50% 50%, transparent 0deg, rgba(247, 215, 116, .28) 22deg, transparent 44deg, transparent 68deg, rgba(247, 215, 116, .22) 90deg, transparent 112deg, transparent 136deg, rgba(247, 215, 116, .25) 158deg, transparent 180deg, transparent 204deg, rgba(247, 215, 116, .22) 226deg, transparent 248deg, transparent 272deg, rgba(247, 215, 116, .25) 294deg, transparent 316deg, transparent 340deg, rgba(247, 215, 116, .22) 360deg);
  animation: unlock-raws 16s linear infinite;
  opacity: .85;
}

.icon {
  position: absolute;
  left: 50%;
  top: 33%;
  width: 158px;
  height: 182px;
  margin: -91px 0 0 -79px;
  z-index: 2;
}
.icon :deep(svg) {
  width: 158px;
  height: 182px;
  display: block;
  transform-origin: 50% 50%;
  animation: unlock-bloom-medal 1.05s cubic-bezier(.22, 1.25, .36, 1) forwards;
}
.icon::before {
  content: "";
  position: absolute;
  left: 50%;
  top: 48%;
  width: 300px;
  height: 300px;
  margin: -150px 0 0 -150px;
  border-radius: 50%;
  background-image: radial-gradient(circle, rgba(247, 215, 116, .42) 0%, rgba(247, 215, 116, .12) 40%, rgba(247, 215, 116, 0) 70%);
  opacity: 0;
  pointer-events: none;
  animation: unlock-bloom 1.8s ease-out forwards;
}
.icon::after {
  content: "";
  position: absolute;
  left: 50%;
  top: 48%;
  width: 132px;
  height: 132px;
  margin: -66px 0 0 -66px;
  border-radius: 50%;
  border: 2px solid rgba(247, 215, 116, .66);
  opacity: 0;
  pointer-events: none;
  animation: unlock-ring 1.5s .18s cubic-bezier(.16, .86, .3, 1) forwards;
}

.tx { position: absolute; left: 0; right: 0; top: 60%; padding: 0 22px; z-index: 3; }
.k { font-size: 12px; color: rgba(247, 215, 116, .85); letter-spacing: .24em; opacity: 0; animation: unlock-fade .5s .95s ease-out forwards; }
.nm { margin-top: 8px; font-size: 30px; font-weight: 800; opacity: 0; animation: unlock-fade .55s 1.1s ease-out forwards; }
.cd { margin-top: 8px; font-size: 13px; color: rgba(255, 255, 255, .72); opacity: 0; animation: unlock-fade .55s 1.32s ease-out forwards; }
.rw {
  display: inline-flex;
  margin-top: 14px;
  padding: 8px 16px;
  border-radius: 999px;
  background: linear-gradient(135deg, #f7d774, #eeb84a);
  color: var(--j-gold-ink);
  font-size: 13px;
  font-weight: 700;
  opacity: 0;
  animation: unlock-pop .5s 1.52s cubic-bezier(.34, 1.56, .64, 1) forwards;
}
.ubtn {
  display: block;
  margin: 22px auto 0;
  padding: 11px 34px;
  border: none;
  border-radius: 999px;
  background: linear-gradient(135deg, #f7d774, #eeb84a);
  color: var(--j-gold-ink);
  font-size: 15px;
  font-weight: 800;
  opacity: 0;
  animation: unlock-fade .5s 1.75s ease-out forwards;
}

.ptals { position: absolute; inset: 0; pointer-events: none; z-index: 4; }
.drift {
  position: absolute;
  top: -4vh;
  width: 12px;
  height: 18px;
  border-radius: 52% 52% 50% 50% / 62% 62% 42% 42%;
  background: linear-gradient(180deg, var(--j-card), #e4f4ea);
  box-shadow: 0 0 10px rgba(255, 255, 255, .55);
  opacity: 0;
  animation: unlock-petal-fall var(--t, 2.6s) var(--d, 0s) cubic-bezier(.2, .6, .4, 1) forwards;
}
.dust {
  position: absolute;
  top: -3vh;
  border-radius: 50%;
  background: #f7d774;
  box-shadow: 0 0 8px rgba(247, 215, 116, .85);
  opacity: 0;
  animation: unlock-dust-fall var(--t, 2.6s) var(--d, 0s) linear forwards;
}

@keyframes unlock-bloom-medal {
  0% { transform: scale(.24) rotate(-10deg); opacity: 0; }
  56% { transform: scale(1.13) rotate(3deg); opacity: 1; }
  78% { transform: scale(.97) rotate(0deg); }
  100% { transform: scale(1) rotate(0deg); opacity: 1; }
}
@keyframes unlock-bloom { 0% { opacity: 0; transform: scale(.25); } 45% { opacity: 1; transform: scale(1.05); } 100% { opacity: .55; transform: scale(1.28); } }
@keyframes unlock-ring { 0% { opacity: 0; transform: scale(.35); } 35% { opacity: .8; } 100% { opacity: 0; transform: scale(1.75); } }
@keyframes unlock-raws { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
@keyframes unlock-fade { from { opacity: 0; transform: translateY(12px); } to { opacity: 1; transform: translateY(0); } }
@keyframes unlock-pop { from { opacity: 0; transform: scale(.7); } to { opacity: 1; transform: scale(1); } }
@keyframes unlock-petal-fall {
  0% { opacity: 0; transform: translate(0, 0) rotate(0deg) scale(.5); }
  14% { opacity: 1; }
  100% { opacity: 0; transform: translate(var(--dx, 0px), var(--dy, 160px)) rotate(var(--rr, 220deg)) scale(1); }
}
@keyframes unlock-dust-fall {
  0% { opacity: 0; transform: translate(0, 0); }
  12% { opacity: 1; }
  100% { opacity: 0; transform: translate(var(--dx, 0px), 72vh); }
}
</style>
