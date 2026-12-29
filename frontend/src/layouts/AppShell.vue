<script setup>
/**
 * 应用外壳：一套 DOM，两套呈现。
 *   ≥1024px 展开侧栏 / 768-1023px 图标侧栏 / <768px 顶栏 + 底部导航 + 抽屉菜单
 */
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { useUiStore } from '../stores/ui'
import { groupsFor, dockFor } from '../config/nav'
import ModalSheet from '../components/ModalSheet.vue'

const auth = useAuthStore()
const ui = useUiStore()
const route = useRoute()

const groups = computed(() => groupsFor(auth.role))
const dock = computed(() => dockFor(auth.role))
const menuOpen = ref(false)

const pageTitle = computed(() => route.meta.title || '茉莉 Emby')
const userName = computed(() => auth.displayName || (auth.isAdmin ? '管理员' : '会员'))
const userInitial = computed(() => (userName.value || '·').trim().charAt(0) || '·')
const avatarTag = computed(() => (auth.profile && auth.profile.PrimaryImageTag) || '')
const avatarUid = computed(() => (auth.profile && auth.profile.Id) || '')

function isActive(item) {
  if (!item.to) return false
  if (item.to === '/me') return route.path === '/me'
  return route.path === item.to || route.path.startsWith(item.to + '/')
}
function openLegacy() {
  // 与旧版 Jinja 页面路径一一对应（少数路径不同时在路由 meta.legacy 里声明）
  window.location.href = route.meta.legacy || route.path || '/'
}

watch(() => route.fullPath, () => { menuOpen.value = false })
</script>

<template>
  <div class="shell">
    <!-- 侧栏：桌面展开 / 平板收成图标栏 -->
    <aside class="shell-side" aria-label="主导航">
      <a class="brand" href="/ui/me" aria-label="茉莉 Emby 首页">
        <span class="brand-mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="currentColor" focusable="false">
            <path d="M12 10C8.8 9.2 7.8 4.8 10.2 2.4 11.1 1.6 12.9 1.6 13.8 2.4 16.2 4.8 15.2 9.2 12 10Z" />
            <path d="M12 10C8.8 9.2 7.8 4.8 10.2 2.4 11.1 1.6 12.9 1.6 13.8 2.4 16.2 4.8 15.2 9.2 12 10Z" transform="rotate(72 12 12)" />
            <path d="M12 10C8.8 9.2 7.8 4.8 10.2 2.4 11.1 1.6 12.9 1.6 13.8 2.4 16.2 4.8 15.2 9.2 12 10Z" transform="rotate(144 12 12)" />
            <path d="M12 10C8.8 9.2 7.8 4.8 10.2 2.4 11.1 1.6 12.9 1.6 13.8 2.4 16.2 4.8 15.2 9.2 12 10Z" transform="rotate(216 12 12)" />
            <path d="M12 10C8.8 9.2 7.8 4.8 10.2 2.4 11.1 1.6 12.9 1.6 13.8 2.4 16.2 4.8 15.2 9.2 12 10Z" transform="rotate(288 12 12)" />
            <circle cx="12" cy="12" r="1.75" fill="#C99C60" />
          </svg>
        </span>
        <span class="brand-text">
          <span class="brand-name">茉莉 Emby</span>
          <span class="brand-sub">{{ auth.isAdmin ? 'JASMINE · ADMIN' : 'JASMINE · MEMBER' }}</span>
        </span>
      </a>

      <nav class="side-nav">
        <div v-for="g in groups" :key="g.title" class="nav-group">
          <div class="nav-group-t">{{ g.title }}</div>
          <template v-for="item in g.items" :key="item.key">
            <router-link v-if="item.to" :to="item.to" class="nav-item" :class="{ 'is-active': isActive(item) }" :title="item.label">
              <i class="fa-solid" :class="item.icon" aria-hidden="true" />
              <span class="nav-label">{{ item.label }}</span>
            </router-link>
            <a v-else :href="item.href" class="nav-item" :title="item.label">
              <i class="fa-solid" :class="item.icon" aria-hidden="true" />
              <span class="nav-label">{{ item.label }}</span>
            </a>
          </template>
        </div>
      </nav>

      <div class="side-foot">
        <div class="side-user">
          <span class="avatar">
            <img v-if="avatarTag && avatarUid" :src="`/api/user/image/${encodeURIComponent(avatarUid)}?v=${encodeURIComponent(avatarTag)}`" alt="" @error="($event.target.style.display = 'none')" />
            <span>{{ userInitial }}</span>
          </span>
          <span class="side-user-text">
            <span class="side-user-name">{{ userName }}</span>
            <span class="side-user-role">{{ auth.isAdmin ? '管理员' : '会员' }}</span>
          </span>
        </div>
        <div class="side-actions">
          <button type="button" class="icon-btn" :aria-label="ui.theme === 'dark' ? '切换为浅色' : '切换为深色'" @click="ui.toggleTheme()">
            <i class="fa-solid" :class="ui.theme === 'dark' ? 'fa-sun' : 'fa-moon'" aria-hidden="true" />
          </button>
          <button type="button" class="icon-btn" aria-label="旧版界面" title="切到旧版界面对比" @click="openLegacy">
            <i class="fa-solid fa-clock-rotate-left" aria-hidden="true" />
          </button>
          <button type="button" class="icon-btn" aria-label="退出登录" title="退出登录" @click="auth.logout()">
            <i class="fa-solid fa-right-from-bracket" aria-hidden="true" />
          </button>
        </div>
      </div>
    </aside>

    <div class="shell-main">
      <!-- 移动端顶栏 -->
      <header class="m-top">
        <span class="m-top-title">{{ pageTitle }}</span>
        <div class="m-top-actions">
          <button type="button" class="icon-btn" aria-label="切到旧版界面对比" title="旧版界面（对比用）" @click="openLegacy">
            <i class="fa-solid fa-clock-rotate-left" aria-hidden="true" />
          </button>
          <button type="button" class="icon-btn" :aria-label="ui.theme === 'dark' ? '切换为浅色' : '切换为深色'" @click="ui.toggleTheme()">
            <i class="fa-solid" :class="ui.theme === 'dark' ? 'fa-sun' : 'fa-moon'" aria-hidden="true" />
          </button>
        </div>
      </header>

      <main class="shell-content">
        <router-view v-slot="{ Component, route: r }">
          <transition name="ep-page">
            <component :is="Component" :key="r.path" />
          </transition>
        </router-view>
      </main>
    </div>

    <!-- 移动端底栏 -->
    <nav class="m-dock" aria-label="底部导航">
      <div class="m-dock-inner">
        <template v-for="item in dock" :key="item.key">
          <router-link v-if="item.to" :to="item.to" class="dock-item" :class="{ 'is-active': isActive(item) }">
            <i class="fa-solid" :class="item.icon" aria-hidden="true" />
            <span>{{ item.label }}</span>
          </router-link>
          <a v-else :href="item.href" class="dock-item">
            <i class="fa-solid" :class="item.icon" aria-hidden="true" />
            <span>{{ item.label }}</span>
          </a>
        </template>
        <button type="button" class="dock-item" :class="{ 'is-active': menuOpen }" @click="menuOpen = true">
          <i class="fa-solid fa-bars" aria-hidden="true" />
          <span>菜单</span>
        </button>
      </div>
    </nav>

    <!-- 移动端抽屉菜单 -->
    <ModalSheet v-model="menuOpen" title="导航">
      <div class="menu-sheet">
        <section v-for="g in groups" :key="g.title" class="menu-group">
          <div class="menu-group-t">{{ g.title }}</div>
          <div class="menu-grid">
            <template v-for="item in g.items" :key="item.key">
              <router-link v-if="item.to" :to="item.to" class="menu-item">
                <span class="menu-ic"><i class="fa-solid" :class="item.icon" aria-hidden="true" /></span>
                <span class="menu-lb">{{ item.label }}</span>
              </router-link>
              <a v-else :href="item.href" class="menu-item">
                <span class="menu-ic"><i class="fa-solid" :class="item.icon" aria-hidden="true" /></span>
                <span class="menu-lb">{{ item.label }}</span>
              </a>
            </template>
          </div>
        </section>
        <button type="button" class="menu-legacy" @click="openLegacy">
          <i class="fa-solid fa-clock-rotate-left" aria-hidden="true" /> 切到旧版界面（对比当前页）
        </button>
        <div class="menu-account">
          <span class="menu-account-name"><i class="fa-solid fa-circle-user" aria-hidden="true" /> {{ userName }}</span>
          <button type="button" class="ep-btn ep-btn--sm ep-btn--danger" @click="auth.logout()">
            <i class="fa-solid fa-right-from-bracket" aria-hidden="true" /> 退出登录
          </button>
        </div>
      </div>
    </ModalSheet>
  </div>
</template>

<style scoped>
.shell { min-height: 100vh; min-height: 100dvh; }

/* ---------- 侧栏 ---------- */
.shell-side {
  position: fixed;
  inset: 0 auto 0 0;
  z-index: 60;
  display: flex;
  flex-direction: column;
  width: var(--side-w);
  padding: 14px 12px 12px;
  background: color-mix(in srgb, var(--j-card) 86%, transparent);
  border-right: 1px solid var(--j-line);
}

.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 4px 6px 12px;
}
.brand-mark {
  flex: 0 0 auto;
  display: inline-flex;
  width: 34px;
  height: 34px;
  align-items: center;
  justify-content: center;
  border-radius: 11px;
  background: var(--j-on-bg);
  color: var(--j-on-fg);
  box-shadow: var(--j-shadow-ink);
}
.brand-mark svg { width: 22px; height: 22px; }
.brand-text { display: flex; flex-direction: column; min-width: 0; line-height: 1.2; }
.brand-name { font-family: var(--j-serif); font-size: 15px; font-weight: 700; letter-spacing: .02em; }
.brand-sub { margin-top: 2px; font-size: 9.5px; letter-spacing: .12em; color: var(--j-ink-4); }

.side-nav { flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 2px 2px 8px; overscroll-behavior: contain; }
.nav-group + .nav-group { margin-top: 12px; }
.nav-group-t {
  padding: 4px 10px 5px;
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: .08em;
  color: var(--j-ink-4);
}
.nav-item {
  display: flex;
  align-items: center;
  gap: 10px;
  height: 36px;
  padding: 0 10px;
  border-radius: 11px;
  color: var(--j-ink-2);
  font-size: 13px;
  font-weight: 600;
  transition: background .15s ease, color .15s ease;
}
.nav-item i { width: 16px; text-align: center; font-size: 13px; color: var(--j-ink-3); }
.nav-item:hover { background: var(--j-card-3); color: var(--j-ink); }
.nav-item.is-active {
  background: var(--j-leaf-soft);
  color: var(--j-leaf-deep);
  font-weight: 800;
}
.nav-item.is-active i { color: var(--j-leaf-deep); }
.nav-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.side-foot { flex: 0 0 auto; padding-top: 10px; border-top: 1px solid var(--j-line-soft); }
.side-user { display: flex; align-items: center; gap: 9px; padding: 2px 4px 8px; min-width: 0; }
.avatar {
  flex: 0 0 auto;
  position: relative;
  display: inline-flex;
  width: 32px;
  height: 32px;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border-radius: 50%;
  background: var(--j-leaf-soft);
  border: 1px solid var(--j-leaf-line);
  color: var(--j-leaf-deep);
  font-size: 13px;
  font-weight: 800;
}
.avatar img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.side-user-text { display: flex; flex-direction: column; min-width: 0; line-height: 1.25; }
.side-user-name { font-size: 12.5px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.side-user-role { font-size: 10.5px; color: var(--j-ink-3); }
.side-actions { display: flex; gap: 6px; }

.icon-btn {
  display: inline-flex;
  width: 32px;
  height: 32px;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--j-line);
  border-radius: 10px;
  background: var(--j-ctl-fill);
  color: var(--j-ink-2);
  font-size: 12.5px;
  transition: background .15s ease, border-color .15s ease, transform .12s ease;
}
.icon-btn:hover { background: var(--j-ctl-fill-hover); }
.icon-btn:active { transform: scale(.94); }

/* ---------- 主区 ---------- */
.shell-main {
  margin-left: var(--side-w);
  min-height: 100vh;
  min-height: 100dvh;
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.shell-content {
  flex: 1 1 auto;
  width: 100%;
  padding: 24px 28px 44px;
}
.m-top, .m-dock { display: none; }

/* ---------- 平板：侧栏收成图标栏 ---------- */
@media (min-width: 768px) and (max-width: 1023px) {
  .shell-side { width: 68px; padding: 12px 8px; align-items: center; }
  .brand { padding: 2px 0 10px; }
  .brand-text, .nav-label, .nav-group-t, .side-user-text { display: none; }
  .side-nav { width: 100%; }
  .nav-group + .nav-group { margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--j-line-soft); }
  .nav-item { justify-content: center; padding: 0; height: 38px; }
  .nav-item i { width: auto; font-size: 15px; }
  .side-foot { width: 100%; display: flex; flex-direction: column; align-items: center; gap: 8px; }
  .side-user { padding: 0; }
  .side-actions { flex-direction: column; }
  .shell-main { margin-left: 68px; }
  .shell-content { padding: 18px 20px 36px; }
}

/* ---------- 手机：顶栏 + 底栏 ---------- */
@media (max-width: 767px) {
  .shell-side { display: none; }
  .shell-main { margin-left: 0; }
  .shell-content { padding: 12px 14px calc(var(--dock-h) + var(--safe-b) + 22px); }

  .m-top {
    position: sticky;
    top: 0;
    z-index: 40;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    height: 50px;
    padding: 0 14px;
    background: color-mix(in srgb, var(--j-paper) 88%, transparent);
    backdrop-filter: saturate(180%) blur(14px);
    border-bottom: 1px solid var(--j-line-soft);
  }
  .m-top-title { font-family: var(--j-serif); font-size: 17px; font-weight: 700; letter-spacing: .01em; }
  .m-top-actions { display: flex; align-items: center; gap: 6px; }

  .m-dock {
    position: fixed;
    left: 0;
    right: 0;
    bottom: 0;
    z-index: 70;
    display: block;
    padding: 0 10px calc(var(--safe-b));
    background: color-mix(in srgb, var(--j-card) 94%, transparent);
    backdrop-filter: saturate(180%) blur(16px);
    border-top: 1px solid var(--j-line);
  }
  .m-dock-inner {
    display: flex;
    align-items: stretch;
    justify-content: space-around;
    height: var(--dock-h);
  }
  .dock-item {
    flex: 1 1 0;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 3px;
    border: 0;
    background: transparent;
    color: var(--j-ink-3);
    font-size: 10.5px;
    font-weight: 700;
    -webkit-tap-highlight-color: transparent;
  }
  .dock-item i { font-size: 16px; }
  .dock-item.is-active { color: var(--j-leaf-deep); }
  .dock-item.is-active i { transform: translateY(-1px); }
}

/* ---------- 抽屉菜单 ---------- */
.menu-sheet { display: flex; flex-direction: column; gap: 14px; padding-bottom: 6px; }
.menu-group-t { margin-bottom: 7px; font-size: 11px; font-weight: 700; letter-spacing: .08em; color: var(--j-ink-4); }
.menu-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.menu-item {
  display: flex;
  align-items: center;
  gap: 9px;
  min-height: 44px;
  padding: 7px 10px;
  border: 1px solid var(--j-line);
  border-radius: 13px;
  background: var(--j-card-2);
  color: var(--j-ink);
  font-size: 12.5px;
  font-weight: 700;
}
.menu-item:active { background: var(--j-card-3); }
.menu-ic {
  flex: 0 0 auto;
  display: inline-flex;
  width: 26px;
  height: 26px;
  align-items: center;
  justify-content: center;
  border-radius: 9px;
  background: var(--j-leaf-soft);
  color: var(--j-leaf-deep);
  font-size: 12px;
}
.menu-lb { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.menu-account {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-top: 4px;
  padding-top: 12px;
  border-top: 1px solid var(--j-line-soft);
}
.menu-account-name { font-size: 12.5px; font-weight: 700; color: var(--j-ink-2); }
.menu-legacy {
  display: flex; align-items: center; justify-content: center; gap: 7px; width: 100%; min-height: 42px;
  border: 1px solid var(--j-line); border-radius: 13px; background: var(--j-card-2); color: var(--j-ink-2);
  font-size: 12.5px; font-weight: 700;
}

@media (min-width: 768px) {
  .menu-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
</style>
