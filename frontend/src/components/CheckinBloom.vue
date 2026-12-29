<script setup>
/**
 * 签到成功「茉莉花开」全屏动画（纯 CSS/SVG 绘制，无图片依赖）
 * 支持首次签到展示奖励数，以及已签到后点击「看花开」重播。
 */
import { onBeforeUnmount, ref, watch } from 'vue'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  reward: { type: Number, default: 0 },
  replay: { type: Boolean, default: false }
})
const emit = defineEmits(['update:modelValue'])

const shown = ref(false)
const petals = ref([])
let openTimer = null
let petalTimer = null
let autoTimer = null

function close() { emit('update:modelValue', false) }
function onKey(e) { if (e.key === 'Escape') close() }

function makePetals() {
  const list = []
  for (let i = 0; i < 18; i++) {
    const w = Math.round(9 + Math.random() * 10)
    list.push({
      left: Math.round(Math.random() * 96) + '%',
      width: w + 'px',
      height: Math.round(w * 1.35) + 'px',
      '--dx': Math.round(Math.random() * 110 - 55) + 'px',
      '--dy': '100vh',
      '--rr': Math.round(Math.random() * 360) + 'deg',
      '--t': (3.6 + Math.random() * 1.8).toFixed(2) + 's',
      '--d': (1.1 + Math.random() * 1.6).toFixed(2) + 's'
    })
  }
  return list
}

function clearTimers() {
  if (openTimer) { clearTimeout(openTimer); openTimer = null }
  if (petalTimer) { clearTimeout(petalTimer); petalTimer = null }
  if (autoTimer) { clearTimeout(autoTimer); autoTimer = null }
}

watch(() => props.modelValue, (open) => {
  clearTimers()
  if (typeof window === 'undefined') return
  if (open) {
    shown.value = false
    petals.value = []
    openTimer = setTimeout(() => { shown.value = true }, 20)
    petalTimer = setTimeout(() => { petals.value = makePetals() }, 1150)
    autoTimer = setTimeout(close, 4200)
    window.addEventListener('keydown', onKey)
  } else {
    shown.value = false
    petals.value = []
    window.removeEventListener('keydown', onKey)
  }
})

onBeforeUnmount(() => {
  clearTimers()
  if (typeof window !== 'undefined') window.removeEventListener('keydown', onKey)
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="modelValue"
      class="bloom"
      :class="{ 'is-show': shown }"
      role="dialog"
      aria-modal="true"
      aria-label="签到成功"
      @click="close"
    >
      <div class="bloom-stage">
        <div class="moon"><span class="moon-ring" /></div>
        <div class="leafs"><span class="leaf l1" /><span class="leaf l2" /></div>
        <div class="flower-glow" />
        <div class="flower">
          <span v-for="i in 5" :key="i" class="petal" :class="'p' + i" />
          <span class="flower-core" />
        </div>
      </div>
      <div class="bloom-tx">
        <div class="bloom-t">签到成功</div>
        <div class="bloom-s">
          <template v-if="replay">茉莉开了 · 明天再来</template>
          <template v-else>茉莉币 +<b class="ep-num">{{ reward }}</b> · 明天再来</template>
        </div>
        <div class="bloom-tip">点击任意处关闭</div>
      </div>
      <div class="bloom-petals" aria-hidden="true">
        <span v-for="(p, i) in petals" :key="i" class="drift" :style="p" />
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.bloom {
  position: fixed;
  inset: 0;
  z-index: 500;
  overflow: hidden;
  background: radial-gradient(circle at 50% 40%, #0c3b26 0%, #072418 55%, #04150d 100%);
  color: #FBF7EE;
  text-align: center;
  opacity: 0;
  transition: opacity .26s ease;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}
.bloom.is-show { opacity: 1; }

.bloom-stage { position: absolute; left: 50%; top: 38%; width: 0; height: 0; }

.moon {
  position: absolute;
  left: -148px;
  top: -148px;
  width: 296px;
  height: 296px;
  border-radius: 50%;
  background-image: radial-gradient(circle at 50% 48%, rgba(247, 215, 116, .20) 0%, rgba(247, 215, 116, .06) 44%, rgba(247, 215, 116, 0) 70%);
  box-shadow: 0 0 70px rgba(247, 215, 116, .18);
  animation: bloom-moon-in 1s ease-out forwards;
}
.moon-ring { position: absolute; inset: 10px; border-radius: 50%; border: 1.5px solid rgba(247, 215, 116, .2); }
.moon-ring::before {
  content: "";
  position: absolute;
  inset: -1.5px;
  border-radius: 50%;
  border: 1.5px solid rgba(247, 215, 116, .82);
  clip-path: polygon(50% 50%, 50% 0, 100% 0, 100% 50%);
  transform-origin: 50% 50%;
  animation: bloom-ring-draw 1.25s cubic-bezier(.4, 0, .2, 1) forwards;
}

.leafs { position: absolute; left: -150px; top: 30px; width: 300px; height: 190px; z-index: 2; }
.leaf {
  position: absolute;
  width: 88px;
  height: 128px;
  bottom: 0;
  background: linear-gradient(160deg, #3bb673 0%, #12643a 70%, #0b3f26 100%);
  border-radius: 100% 0 100% 0;
  transform-origin: 50% 100%;
  box-shadow: 0 0 26px rgba(70, 200, 130, .22);
  opacity: 0;
  animation: bloom-leaf-open .95s cubic-bezier(.2, .9, .25, 1.2) forwards;
}
.leaf.l1 { left: 6px; --r0: -70deg; --r1: -34deg; animation: bloom-leaf-open .95s .12s cubic-bezier(.2, .9, .25, 1.2) forwards; }
.leaf.l2 {
  left: 114px;
  bottom: 4px;
  width: 72px;
  height: 104px;
  background: linear-gradient(160deg, #2da066 0%, #0c4d2c 100%);
  --r0: 26deg;
  --r1: 14deg;
  animation: bloom-leaf-open 1.05s .26s cubic-bezier(.2, .9, .25, 1.2) forwards;
}

.flower-glow {
  position: absolute;
  left: -110px;
  top: -110px;
  width: 220px;
  height: 220px;
  border-radius: 50%;
  background-image: radial-gradient(circle, rgba(255, 255, 255, .30) 0%, rgba(255, 255, 255, .07) 42%, rgba(255, 255, 255, 0) 68%);
  opacity: 0;
  animation: bloom-core-in .9s .8s ease-out forwards;
  pointer-events: none;
}
.flower { position: absolute; left: 0; top: 0; z-index: 3; }
.petal {
  position: absolute;
  left: -27px;
  top: -80px;
  width: 54px;
  height: 82px;
  border-radius: 52% 52% 50% 50% / 62% 62% 42% 42%;
  background: linear-gradient(180deg, var(--j-card) 0%, #f7fcf9 52%, #dcf0e4 100%);
  box-shadow: 0 0 24px rgba(255, 255, 255, .55), 0 0 6px rgba(255, 255, 255, .8);
  transform-origin: 50% 100%;
  opacity: 0;
  animation: bloom-petal-open .74s cubic-bezier(.34, 1.45, .5, 1) forwards;
}
.petal.p1 { --pt: 0deg; animation: bloom-petal-open .74s .15s cubic-bezier(.34, 1.45, .5, 1) forwards; }
.petal.p2 { --pt: 72deg; animation: bloom-petal-open .74s .30s cubic-bezier(.34, 1.45, .5, 1) forwards; }
.petal.p3 { --pt: 144deg; animation: bloom-petal-open .74s .45s cubic-bezier(.34, 1.45, .5, 1) forwards; }
.petal.p4 { --pt: 216deg; animation: bloom-petal-open .74s .60s cubic-bezier(.34, 1.45, .5, 1) forwards; }
.petal.p5 { --pt: 288deg; animation: bloom-petal-open .74s .75s cubic-bezier(.34, 1.45, .5, 1) forwards; }
.flower-core {
  position: absolute;
  left: -17px;
  top: -17px;
  width: 34px;
  height: 34px;
  border-radius: 50%;
  background: linear-gradient(145deg, #f9de85, #d9a73e);
  box-shadow: 0 0 24px rgba(247, 215, 116, .8);
  opacity: 0;
  animation: bloom-core-in .5s 1.05s cubic-bezier(.34, 1.56, .64, 1) forwards;
}

.bloom-tx {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 10%;
  padding: 0 24px;
  z-index: 5;
  opacity: 0;
  animation: bloom-tx-in .7s 1.1s ease-out forwards;
}
.bloom-t { font-size: 26px; font-weight: 800; color: #FBF7EE; letter-spacing: .04em; }
.bloom-s { margin-top: 8px; font-size: 14px; color: rgba(247, 215, 116, .92); }
.bloom-s b { font-size: 20px; color: #f7d774; margin: 0 3px; }
.bloom-tip { margin-top: 16px; font-size: 12px; color: rgba(255, 255, 255, .42); }

.bloom-petals { position: absolute; inset: 0; pointer-events: none; z-index: 4; }
.drift {
  position: absolute;
  top: -3vh;
  width: 12px;
  height: 18px;
  border-radius: 52% 52% 50% 50% / 62% 62% 42% 42%;
  background: linear-gradient(180deg, var(--j-card), #e4f4ea);
  box-shadow: 0 0 10px rgba(255, 255, 255, .55);
  opacity: 0;
  pointer-events: none;
  animation: bloom-drift-fall var(--t, 2.4s) var(--d, 0s) cubic-bezier(.2, .6, .4, 1) forwards;
}

@keyframes bloom-moon-in { from { opacity: 0; transform: scale(.82); } to { opacity: 1; transform: scale(1); } }
@keyframes bloom-ring-draw { 0% { transform: rotate(-170deg); opacity: 0; } 30% { opacity: 1; } 100% { transform: rotate(0deg); opacity: 1; } }
@keyframes bloom-leaf-open { from { opacity: 0; transform: rotate(var(--r0)) scale(.15); } to { opacity: .96; transform: rotate(var(--r1)) scale(1); } }
@keyframes bloom-petal-open { from { opacity: 0; transform: rotate(var(--pt)) scale(.04); } 70% { opacity: 1; } to { opacity: 1; transform: rotate(var(--pt)) scale(1); } }
@keyframes bloom-core-in { from { opacity: 0; transform: scale(.4); } to { opacity: 1; transform: scale(1); } }
@keyframes bloom-drift-fall {
  0% { opacity: 0; transform: translate(0, 0) rotate(0deg) scale(.5); }
  14% { opacity: 1; }
  100% { opacity: 0; transform: translate(var(--dx, 0px), var(--dy, 160px)) rotate(var(--rr, 180deg)) scale(1); }
}
@keyframes bloom-tx-in { from { opacity: 0; transform: translateY(16px); } to { opacity: 1; transform: translateY(0); } }
</style>
