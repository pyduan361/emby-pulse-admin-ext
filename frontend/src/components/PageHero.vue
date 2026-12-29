<script setup>
/**
 * 页面头图：深墨绿渐变圆角卡片（会员端与桌面一致，移动端自动贴边）。
 * 右侧 actions 插槽放区间切换 / 导出 / 刷新，below 插槽放分段筛选。
 */
defineProps({
  title: { type: String, default: '' },
  subtitle: { type: String, default: '' },
  eyebrow: { type: String, default: '' },
  compact: { type: Boolean, default: false }
})
</script>

<template>
  <header class="hero" :class="{ compact }">
    <div class="hero-main">
      <div v-if="eyebrow" class="hero-eyebrow"><span class="dot" />{{ eyebrow }}</div>
      <h1>{{ title }}</h1>
      <p v-if="subtitle">{{ subtitle }}</p>
      <slot name="below" />
    </div>
    <div v-if="$slots.actions" class="hero-actions"><slot name="actions" /></div>
  </header>
</template>

<style scoped>
.hero {
  position: relative;
  overflow: hidden;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px 16px;
  padding: 20px 22px 22px;
  margin: 0 0 14px;
  border-radius: 24px;
  background: linear-gradient(135deg, var(--j-ink) 0%, var(--j-leaf-deep) 100%);
  color: #FBF7EE;
  box-shadow: 0 10px 28px rgba(40, 56, 42, .18);
}
.hero.compact { padding: 16px 20px 17px; }
.hero-main { min-width: 0; }
.hero h1 { margin: 0; font-size: 26px; font-weight: 700; line-height: 1.15; }
.hero.compact h1 { font-size: 22px; }
.hero p { margin: 7px 0 0; font-size: 13px; color: rgba(255, 255, 255, .82); }
.hero-eyebrow {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 8px;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: .16em;
  color: rgba(255, 255, 255, .72);
}
.hero-eyebrow .dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #E9CC96;
}
.hero-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

@media (max-width: 767px) {
  .hero {
    margin: 0 -16px 12px;
    padding: 20px 18px 22px;
    border-radius: 0 0 24px 24px;
  }
  .shell-content { padding-top: 0; }
  .hero h1 { font-size: 30px; }
}
</style>
