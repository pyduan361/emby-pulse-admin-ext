<script setup>
import { useUiStore } from '../stores/ui'

const ui = useUiStore()
</script>

<template>
  <Teleport to="body">
    <div class="toast-host" aria-live="polite">
      <TransitionGroup name="toast">
        <div
          v-for="t in ui.toasts"
          :key="t.id"
          class="toast-item"
          :class="'is-' + t.kind"
        >
          {{ t.message }}
        </div>
      </TransitionGroup>
    </div>
  </Teleport>
</template>

<style scoped>
.toast-host {
  position: fixed;
  left: 50%;
  bottom: calc(var(--dock-h) + var(--safe-b) + 18px);
  z-index: 400;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  width: max-content;
  max-width: min(86vw, 420px);
  transform: translateX(-50%);
  pointer-events: none;
}
.toast-item {
  padding: 10px 16px;
  border-radius: 14px;
  background: rgba(30, 36, 31, .94);
  color: #FBF7EE;
  font-size: 13px;
  font-weight: 600;
  line-height: 1.5;
  text-align: center;
  box-shadow: 0 10px 26px rgba(0, 0, 0, .26);
}
.toast-item.is-error { background: rgba(160, 62, 42, .96); }
.toast-item.is-success { background: rgba(58, 98, 78, .96); }
.toast-enter-active, .toast-leave-active { transition: opacity .2s ease, transform .22s cubic-bezier(.34, 1.3, .64, 1); }
.toast-enter-from, .toast-leave-to { opacity: 0; transform: translateY(10px) scale(.96); }

@media (min-width: 768px) {
  .toast-host { bottom: 28px; }
}
</style>
