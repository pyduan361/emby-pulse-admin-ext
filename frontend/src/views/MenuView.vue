<script setup>
import { onMounted, reactive, ref } from 'vue'
import { RouterLink } from 'vue-router'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { useAuthStore } from '../stores/auth'
import { useUiStore } from '../stores/ui'
import { fetchNotifyPrefs, saveNotifyPrefs } from '../api/pages'

const auth = useAuthStore()
const ui = useUiStore()

const prefs = reactive({ req_tg: true, req_inapp: true, watch: true, tg_bound: true })
const sheetOpen = ref(false)
const saving = ref('')

function accountId() {
  const p = auth.profile || {}
  return String(p.Id || p.id || p.EmbyRawId || '')
}

async function copyId() {
  const text = accountId()
  if (!text) {
    ui.toast('账号 ID 还没加载好')
    return
  }
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text)
      ui.toast('账号 ID 已复制')
      return
    }
  } catch (e) { /* 降级用选中复制 */ }
  ui.toast('复制失败，请手动复制')
}

async function loadPrefs() {
  try {
    const d = await fetchNotifyPrefs()
    if (d && d.status === 'success' && d.data) applyPrefs(d.data)
  } catch (e) { /* 保持默认 */ }
}

function applyPrefs(data) {
  if (!data) return
  prefs.req_tg = data.req_tg !== false
  prefs.req_inapp = data.req_inapp !== false
  prefs.watch = data.watch !== false
  prefs.tg_bound = data.tg_bound !== false
}

async function togglePref(key) {
  if (saving.value) return
  const next = !prefs[key]
  prefs[key] = next
  saving.value = key
  try {
    const d = await saveNotifyPrefs({ [key]: next })
    if (!d || d.status !== 'success') {
      prefs[key] = !next
      ui.toast((d && d.message) || '保存失败，稍后再试')
      return
    }
    if (d.data) applyPrefs(d.data)
    ui.toast(next ? '通知已开启' : '通知已关闭')
  } catch (e) {
    prefs[key] = !next
    ui.toast('保存失败，稍后再试')
  } finally {
    saving.value = ''
  }
}

onMounted(() => {
  if (!auth.profile) auth.loadProfile().catch(() => {})
  loadPrefs()
})
</script>

<template>
  <div class="menu">
    <PageHero eyebrow="SETTINGS" title="菜单" subtitle="账号与偏好设置" />

    <p class="label">账号</p>
    <div class="ep-card card">
      <div class="row">
        <span class="left">
          <span class="ic"><i class="fa-solid fa-id-card" aria-hidden="true" /></span>
          <span class="tx">
            账号 ID
            <span class="sub mono">{{ accountId() || '—' }}</span>
          </span>
        </span>
        <button type="button" class="ep-btn ep-btn--sm" @click="copyId">复制</button>
      </div>
    </div>

    <p class="label">偏好</p>
    <div class="ep-card card">
      <button type="button" class="row as-btn" @click="sheetOpen = true">
        <span class="left">
          <span class="ic"><i class="fa-solid fa-bell" aria-hidden="true" /></span>
          <span class="tx">
            通知设置
            <span class="sub">求片入库时提醒我</span>
          </span>
        </span>
        <span class="chev">›</span>
      </button>
      <div class="row">
        <span class="left">
          <span class="ic"><i class="fa-solid fa-moon" aria-hidden="true" /></span>
          <span class="tx">深色模式</span>
        </span>
        <button
          type="button"
          class="switch"
          role="switch"
          :aria-checked="ui.theme === 'dark'"
          :class="{ on: ui.theme === 'dark' }"
          @click="ui.toggleTheme()"
        ><i /></button>
      </div>
    </div>

    <p class="label">其他</p>
    <div class="ep-card card">
      <RouterLink to="/tickets" class="row as-link">
        <span class="left">
          <span class="ic"><i class="fa-solid fa-headset" aria-hidden="true" /></span>
          <span class="tx">
            工单反馈
            <span class="sub">遇到问题？提交给管理员处理</span>
          </span>
        </span>
        <span class="chev">›</span>
      </RouterLink>
      <RouterLink to="/about" class="row as-link">
        <span class="left">
          <span class="ic"><i class="fa-solid fa-circle-info" aria-hidden="true" /></span>
          <span class="tx">关于茉莉 Emby</span>
        </span>
        <span class="chev">›</span>
      </RouterLink>
      <button type="button" class="row as-btn danger" @click="auth.logout()">退出登录</button>
    </div>

    <ModalSheet v-model="sheetOpen" title="通知设置">
      <p class="sheet-desc">选择哪些事情要提醒你；关掉后不会丢消息，只是不再打扰。</p>
      <div class="ntfy-list">
        <div class="ntfy-row">
          <div class="ntfy-main">
            <div class="ntfy-t">求片进度提醒</div>
            <div class="ntfy-s">求片受理 / 入库 / 被拒时，通过 TG 私聊通知我</div>
          </div>
          <button
            type="button"
            class="switch"
            role="switch"
            :aria-checked="prefs.req_tg"
            :class="{ on: prefs.req_tg }"
            :disabled="saving === 'req_tg'"
            @click="togglePref('req_tg')"
          ><i /></button>
        </div>
        <p v-if="!prefs.tg_bound" class="ntfy-note">
          还没绑定 Telegram，TG 私聊提醒暂时收不到；在 TG 里绑定账号后就能收到。
        </p>
        <div class="ntfy-row">
          <div class="ntfy-main">
            <div class="ntfy-t">站内铃铛提醒</div>
            <div class="ntfy-s">在个人中心右上角铃铛里显示求片进度</div>
          </div>
          <button
            type="button"
            class="switch"
            role="switch"
            :aria-checked="prefs.req_inapp"
            :class="{ on: prefs.req_inapp }"
            :disabled="saving === 'req_inapp'"
            @click="togglePref('req_inapp')"
          ><i /></button>
        </div>
        <div class="ntfy-row">
          <div class="ntfy-main">
            <div class="ntfy-t">追剧更新提醒</div>
            <div class="ntfy-s">你订阅的剧集新集入库时，TG 私聊提醒我</div>
          </div>
          <button
            type="button"
            class="switch"
            role="switch"
            :aria-checked="prefs.watch"
            :class="{ on: prefs.watch }"
            :disabled="saving === 'watch'"
            @click="togglePref('watch')"
          ><i /></button>
        </div>
      </div>
    </ModalSheet>
  </div>
</template>

<style scoped>
.menu { max-width: 1080px; color: var(--j-ink); }
.label { margin: 16px 4px 8px; font-size: 12px; font-weight: 700; color: var(--j-ink-3); }
.card { padding: 2px 14px; }
.row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  min-height: 54px;
  padding: 10px 2px;
  border-top: 1px solid var(--j-line-soft);
  background: transparent;
  border-left: 0;
  border-right: 0;
  border-bottom: 0;
  text-align: left;
  color: var(--j-ink);
}
.row:first-child { border-top: none; }
.as-btn, .as-link { cursor: pointer; }
.as-btn:active { background: var(--j-card-3); }
.left { display: flex; align-items: center; gap: 10px; min-width: 0; }
.ic {
  display: inline-flex;
  width: 34px;
  height: 34px;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  border-radius: 10px;
  background: var(--j-leaf-soft);
  color: var(--j-leaf-deep);
  font-size: 14px;
}
.tx { display: flex; flex-direction: column; min-width: 0; font-size: 13.5px; font-weight: 700; }
.sub { margin-top: 2px; font-size: 11.5px; font-weight: 500; color: var(--j-ink-3); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; letter-spacing: .02em; }
.chev { flex: 0 0 auto; color: var(--j-ink-3); font-size: 18px; line-height: 1; }
.row.danger { justify-content: center; color: var(--j-danger); font-weight: 700; font-size: 13px; }
.switch {
  position: relative;
  flex: 0 0 auto;
  width: 44px;
  height: 26px;
  border: 1px solid var(--j-line-strong);
  border-radius: 999px;
  background: var(--j-card-3);
  transition: background .18s ease, border-color .18s ease;
}
.switch i {
  position: absolute;
  left: 2px;
  top: 2px;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: var(--j-card-2);
  box-shadow: 0 2px 6px rgba(30, 42, 32, .22);
  transition: transform .18s ease;
}
.switch.on { background: var(--j-leaf); border-color: var(--j-leaf-deep); }
.switch.on i { transform: translateX(18px); }
.switch:disabled { opacity: .6; }

.sheet-desc { margin: 0 0 6px; font-size: 12px; color: var(--j-ink-3); line-height: 1.6; }
.ntfy-list { display: flex; flex-direction: column; }
.ntfy-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 14px 0; border-top: 1px solid var(--j-line-soft); }
.ntfy-row:first-child { border-top: none; }
.ntfy-main { min-width: 0; }
.ntfy-t { font-size: 13.5px; font-weight: 700; }
.ntfy-s { margin-top: 2px; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.5; }
.ntfy-note {
  margin: 0 0 4px;
  padding: 8px 10px;
  border-radius: 10px;
  background: var(--j-warn-soft);
  border: 1px solid var(--j-warn-line);
  color: var(--j-warn);
  font-size: 11.5px;
  line-height: 1.55;
}
</style>
