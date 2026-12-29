import { defineStore } from 'pinia'

const THEME_KEY = 'theme'
const DARK_LEGACY_KEY = 'ml_dark'

function readTheme() {
  try {
    const t = localStorage.getItem(THEME_KEY) || localStorage.theme || ''
    if (t === 'dark' || t === 'light') return t
    if (localStorage.getItem(DARK_LEGACY_KEY) === '1') return 'dark'
  } catch (e) { /* 隐私模式可能禁用 localStorage */ }
  if (typeof window !== 'undefined' && window.matchMedia) {
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
  }
  return 'light'
}

let toastSeq = 0

export const useUiStore = defineStore('ui', {
  state: () => ({
    theme: readTheme(),
    toasts: [],
    viewportWidth: typeof window !== 'undefined' ? window.innerWidth : 1280
  }),

  getters: {
    isMobile: (s) => s.viewportWidth < 768,
    isTablet: (s) => s.viewportWidth >= 768 && s.viewportWidth < 1024,
    isDesktop: (s) => s.viewportWidth >= 1024
  },

  actions: {
    init() {
      this.applyTheme(this.theme)
      if (typeof window === 'undefined') return
      window.addEventListener('resize', () => {
        this.viewportWidth = window.innerWidth
      }, { passive: true })
    },

    applyTheme(theme) {
      const dark = theme === 'dark'
      if (typeof document !== 'undefined') {
        document.documentElement.classList.toggle('dark', dark)
        document.documentElement.style.backgroundColor = dark ? '#12150F' : '#F3EEE2'
        const mc = document.querySelector('meta[name="theme-color"]')
        if (mc) mc.setAttribute('content', dark ? '#12150F' : '#F3EEE2')
      }
      try {
        localStorage.setItem(THEME_KEY, theme)
        localStorage.setItem(DARK_LEGACY_KEY, dark ? '1' : '0')
      } catch (e) { /* ignore */ }
    },

    setTheme(theme) {
      this.theme = theme === 'dark' ? 'dark' : 'light'
      this.applyTheme(this.theme)
    },

    toggleTheme() {
      this.setTheme(this.theme === 'dark' ? 'light' : 'dark')
    },

    toast(message, kind = 'info', ms = 2200) {
      const id = ++toastSeq
      this.toasts.push({ id, message: String(message || ''), kind })
      if (this.toasts.length > 3) this.toasts.shift()
      setTimeout(() => {
        this.toasts = this.toasts.filter((t) => t.id !== id)
      }, ms)
    }
  }
})
