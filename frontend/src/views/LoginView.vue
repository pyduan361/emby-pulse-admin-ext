<script setup>
/**
 * 登录页：桌面左侧品牌区 + 右侧表单；手机上下堆叠。
 * 背景海报墙来自 /api/login/posters，取不到时退化为纸色渐变，不影响登录。
 */
import { onMounted, ref } from 'vue'
import { useAuthStore } from '../stores/auth'
import { useUiStore } from '../stores/ui'
import * as api from '../api'

const auth = useAuthStore()
const ui = useUiStore()

const username = ref('')
const password = ref('')
const showPwd = ref(false)
const busy = ref(false)
const error = ref('')
const posters = ref([])

function posterSrc(p) {
  const s = String(p || '')
  if (!s) return ''
  if (s.startsWith('/') || s.startsWith('http')) return s
  return 'https://image.tmdb.org/t/p/w300' + s
}

onMounted(async () => {
  try {
    const d = await api.fetchLoginPosters()
    if (d && d.status === 'success' && Array.isArray(d.data)) {
      posters.value = d.data.map((x) => ({ poster: posterSrc(x.poster), title: x.title || '' })).slice(0, 42)
    }
  } catch (e) { /* 背景装饰失败不影响登录 */ }
})

async function submit() {
  if (busy.value) return
  const u = username.value.trim()
  const p = password.value
  if (!u || !p) { error.value = '请输入账号和密码'; return }
  busy.value = true
  error.value = ''
  try {
    const d = await auth.login(u, p)
    if (d && d.status === 'success') {
      // 整页跳转：让服务端新会话在后续所有请求里生效
      window.location.href = '/ui/me'
      return
    }
    error.value = (d && d.message) || '登录失败，请稍后再试'
  } catch (e) {
    error.value = (e && e.message) || '登录异常，请稍后再试'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="login-page">
    <!-- 海报墙背景 -->
    <div class="wall" aria-hidden="true">
      <div class="wall-grid">
        <img v-for="(p, i) in posters" :key="i" :src="p.poster" alt="" loading="lazy" referrerpolicy="no-referrer" />
      </div>
      <div class="wall-fade" />
    </div>

    <button type="button" class="theme-fab" :aria-label="ui.theme === 'dark' ? '切换为浅色' : '切换为深色'" @click="ui.toggleTheme()">
      <i class="fa-solid" :class="ui.theme === 'dark' ? 'fa-sun' : 'fa-moon'" aria-hidden="true" />
    </button>

    <div class="login-shell">
      <section class="hero">
        <span class="hero-mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="currentColor">
            <path d="M12 10C8.8 9.2 7.8 4.8 10.2 2.4 11.1 1.6 12.9 1.6 13.8 2.4 16.2 4.8 15.2 9.2 12 10Z" />
            <path d="M12 10C8.8 9.2 7.8 4.8 10.2 2.4 11.1 1.6 12.9 1.6 13.8 2.4 16.2 4.8 15.2 9.2 12 10Z" transform="rotate(72 12 12)" />
            <path d="M12 10C8.8 9.2 7.8 4.8 10.2 2.4 11.1 1.6 12.9 1.6 13.8 2.4 16.2 4.8 15.2 9.2 12 10Z" transform="rotate(144 12 12)" />
            <path d="M12 10C8.8 9.2 7.8 4.8 10.2 2.4 11.1 1.6 12.9 1.6 13.8 2.4 16.2 4.8 15.2 9.2 12 10Z" transform="rotate(216 12 12)" />
            <path d="M12 10C8.8 9.2 7.8 4.8 10.2 2.4 11.1 1.6 12.9 1.6 13.8 2.4 16.2 4.8 15.2 9.2 12 10Z" transform="rotate(288 12 12)" />
            <circle cx="12" cy="12" r="1.75" fill="#C99C60" />
          </svg>
        </span>
        <p class="hero-eyebrow">JASMINE · EMBY</p>
        <h1 class="hero-title">茉莉 Emby</h1>
        <p class="hero-sub">一个账号，两台媒体库。求片、频率、媒体库顺序，都在这里。</p>
      </section>

      <section class="card">
        <h2 class="card-title">登录</h2>
        <p class="card-sub">使用你的 Emby 账号与密码</p>

        <form class="form" @submit.prevent="submit">
          <label class="field">
            <span class="ep-label">账号</span>
            <input v-model.trim="username" class="ep-input" type="text" name="username" autocomplete="username" placeholder="输入用户名" :disabled="busy" />
          </label>
          <label class="field">
            <span class="ep-label">密码</span>
            <span class="pwd-wrap">
              <input v-model="password" class="ep-input" :type="showPwd ? 'text' : 'password'" name="password" autocomplete="current-password" placeholder="输入密码" :disabled="busy" />
              <button type="button" class="pwd-eye" :aria-label="showPwd ? '隐藏密码' : '显示密码'" @click="showPwd = !showPwd">
                <i class="fa-solid" :class="showPwd ? 'fa-eye-slash' : 'fa-eye'" aria-hidden="true" />
              </button>
            </span>
          </label>

          <p class="error" :class="{ show: !!error }" role="alert">{{ error }}</p>

          <button type="submit" class="ep-btn ep-btn--primary ep-btn--lg ep-btn--block" :disabled="busy">
            <i v-if="busy" class="fa-solid fa-spinner fa-spin" aria-hidden="true" />
            {{ busy ? '登录中…' : '登录' }}
          </button>
        </form>

        <div class="extra">
          <a href="/register?invite=1">使用邀请码注册</a>
          <span class="dot">·</span>
          <a href="/register">注册账号</a>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.login-page {
  position: relative;
  min-height: 100vh;
  min-height: 100dvh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 28px 18px;
  overflow: hidden;
}

.wall { position: absolute; inset: 0; z-index: 0; }
.wall-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(110px, 1fr));
  gap: 8px;
  padding: 8px;
  transform: scale(1.04);
  filter: saturate(.75);
}
.wall-grid img {
  width: 100%;
  aspect-ratio: 2 / 3;
  object-fit: cover;
  border-radius: 8px;
  opacity: .8;
}
.wall-fade {
  position: absolute;
  inset: 0;
  background:
    radial-gradient(90% 70% at 20% 20%, rgba(243, 238, 226, .9), rgba(243, 238, 226, .5) 60%, rgba(243, 238, 226, .82)),
    linear-gradient(180deg, rgba(243, 238, 226, .55), rgba(243, 238, 226, .92));
}
:global(html.dark) .wall-fade {
  background:
    radial-gradient(90% 70% at 20% 20%, rgba(18, 21, 15, .92), rgba(18, 21, 15, .6) 60%, rgba(18, 21, 15, .88)),
    linear-gradient(180deg, rgba(18, 21, 15, .6), rgba(18, 21, 15, .94));
}

.theme-fab {
  position: absolute;
  top: 16px;
  right: 16px;
  z-index: 3;
  width: 38px;
  height: 38px;
  border: 1px solid var(--j-line);
  border-radius: 50%;
  background: var(--j-ctl-fill);
  color: var(--j-ink-2);
  font-size: 13px;
  box-shadow: var(--j-shadow-card);
}

.login-shell {
  position: relative;
  z-index: 2;
  width: 100%;
  max-width: 920px;
  display: grid;
  grid-template-columns: 1fr;
  gap: 22px;
}

.hero { padding: 4px 6px; text-align: center; }
.hero-mark {
  display: inline-flex;
  width: 46px;
  height: 46px;
  align-items: center;
  justify-content: center;
  border-radius: 14px;
  background: var(--j-on-bg);
  color: var(--j-on-fg);
  box-shadow: var(--j-shadow-ink);
}
.hero-mark svg { width: 28px; height: 28px; }
.hero-eyebrow { margin-top: 12px; font-size: 10.5px; font-weight: 700; letter-spacing: .18em; color: var(--j-ink-3); }
.hero-title { margin-top: 4px; font-family: var(--j-serif); font-size: 32px; font-weight: 700; letter-spacing: .04em; }
.hero-sub { margin-top: 8px; font-size: 13px; color: var(--j-ink-3); line-height: 1.7; }

.card {
  padding: 24px 20px 22px;
  border: 1px solid var(--j-line);
  border-radius: 22px;
  background: color-mix(in srgb, var(--j-card) 94%, transparent);
  box-shadow: var(--j-shadow-pop);
  backdrop-filter: blur(10px);
}
.card-title { font-family: var(--j-serif); font-size: 21px; font-weight: 700; }
.card-sub { margin-top: 4px; font-size: 12px; color: var(--j-ink-3); }

.form { margin-top: 18px; display: flex; flex-direction: column; gap: 14px; }
.field { display: block; }
.pwd-wrap { position: relative; display: block; }
.pwd-wrap .ep-input { padding-right: 42px; }
.pwd-eye {
  position: absolute;
  top: 50%;
  right: 6px;
  transform: translateY(-50%);
  width: 32px;
  height: 32px;
  border: 0;
  border-radius: 9px;
  background: transparent;
  color: var(--j-ink-3);
  font-size: 13px;
}
.pwd-eye:hover { background: var(--j-card-3); }

.error {
  min-height: 18px;
  margin-top: -4px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--j-danger);
  opacity: 0;
}
.error.show { opacity: 1; }

.extra {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  margin-top: 16px;
  font-size: 12.5px;
  color: var(--j-ink-3);
}
.extra a { font-weight: 700; color: var(--j-leaf-deep); }
.extra a:hover { text-decoration: underline; }
.dot { color: var(--j-ink-5); }

/* 桌面：左右分栏，品牌区放大 */
@media (min-width: 900px) {
  .login-shell {
    max-width: 960px;
    grid-template-columns: 1.1fr .9fr;
    align-items: center;
    gap: 44px;
  }
  .hero { text-align: left; padding-left: 10px; }
  .hero-mark { width: 56px; height: 56px; border-radius: 17px; }
  .hero-mark svg { width: 34px; height: 34px; }
  .hero-title { font-size: 44px; }
  .hero-sub { font-size: 14px; max-width: 360px; }
  .card { padding: 30px 28px 26px; }
}
</style>
