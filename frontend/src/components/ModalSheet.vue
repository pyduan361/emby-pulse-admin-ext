<script setup>
/**
 * 响应式弹层：桌面居中对话框，移动端底部抽屉。
 * 移动端高度用 --ep-vvh（真实可视高度，见 index.html），避免地址栏遮挡底部按钮。
 */
import { watch, onBeforeUnmount } from 'vue'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  title: { type: String, default: '' },
  size: { type: String, default: 'md' } // sm | md | lg
})
const emit = defineEmits(['update:modelValue'])

function close() { emit('update:modelValue', false) }
function onKey(e) { if (e.key === 'Escape') close() }

watch(() => props.modelValue, (open) => {
  if (typeof document === 'undefined') return
  document.body.style.overflow = open ? 'hidden' : ''
  if (open) window.addEventListener('keydown', onKey)
  else window.removeEventListener('keydown', onKey)
})

onBeforeUnmount(() => {
  if (typeof document !== 'undefined') document.body.style.overflow = ''
  if (typeof window !== 'undefined') window.removeEventListener('keydown', onKey)
})
</script>

<template>
  <Teleport to="body">
    <Transition name="sheet">
      <div v-if="modelValue" class="sheet-root" role="dialog" aria-modal="true" :aria-label="title">
        <div class="sheet-mask" @click="close" />
        <section class="sheet-panel" :class="'size-' + size">
          <div class="sheet-grip" aria-hidden="true" />
          <header class="sheet-head">
            <h3 class="sheet-title">{{ title }}</h3>
            <button type="button" class="sheet-x" aria-label="关闭" @click="close">
              <i class="fa-solid fa-xmark" aria-hidden="true" />
            </button>
          </header>
          <div class="sheet-body"><slot /></div>
          <footer v-if="$slots.footer" class="sheet-foot"><slot name="footer" /></footer>
        </section>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.sheet-root { position: fixed; inset: 0; z-index: 300; }

.sheet-mask {
  position: absolute;
  inset: 0;
  background: rgba(18, 22, 18, .46);
  backdrop-filter: blur(3px);
}

.sheet-panel {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  display: flex;
  flex-direction: column;
  max-height: calc(var(--ep-vvh, 100dvh) - 28px);
  padding: 8px 16px calc(16px + var(--safe-b));
  border-radius: 22px 22px 0 0;
  background: var(--j-card);
  border: 1px solid var(--j-line);
  border-bottom: 0;
  box-shadow: var(--j-shadow-pop);
}

.sheet-grip {
  flex: 0 0 auto;
  width: 38px;
  height: 4px;
  margin: 2px auto 8px;
  border-radius: 99px;
  background: var(--j-line-strong);
}

.sheet-head {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 2px 0 10px;
}
.sheet-title { font-size: 16px; font-weight: 800; color: var(--j-ink); }
.sheet-x {
  width: 30px;
  height: 30px;
  border: 1px solid var(--j-line);
  border-radius: 50%;
  background: var(--j-card-2);
  color: var(--j-ink-3);
  font-size: 12px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.sheet-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  -webkit-overflow-scrolling: touch;
}

.sheet-foot {
  flex: 0 0 auto;
  display: flex;
  gap: 10px;
  padding-top: 12px;
}

.sheet-enter-active, .sheet-leave-active { transition: opacity .2s ease; }
.sheet-enter-active .sheet-panel, .sheet-leave-active .sheet-panel { transition: transform .26s cubic-bezier(.32, .72, .3, 1); }
.sheet-enter-from, .sheet-leave-to { opacity: 0; }
.sheet-enter-from .sheet-panel, .sheet-leave-to .sheet-panel { transform: translateY(100%); }

/* 桌面 / 平板：居中对话框 */
@media (min-width: 768px) {
  .sheet-root {
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
  }
  .sheet-panel {
    position: relative;
    left: auto;
    right: auto;
    bottom: auto;
    width: 100%;
    max-height: min(80dvh, 720px);
    padding: 18px 22px 20px;
    border-radius: 20px;
    border-bottom: 1px solid var(--j-line);
  }
  .sheet-panel.size-sm { max-width: 380px; }
  .sheet-panel.size-md { max-width: 520px; }
  .sheet-panel.size-lg { max-width: 760px; }
  .sheet-grip { display: none; }
  .sheet-enter-from .sheet-panel, .sheet-leave-to .sheet-panel { transform: translateY(12px) scale(.98); }
}
</style>
