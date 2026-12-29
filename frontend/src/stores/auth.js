import { defineStore } from 'pinia'
import * as api from '../api'

export const useAuthStore = defineStore('auth', {
  state: () => ({
    ready: false,
    role: null, // 'admin' | 'member' | null
    version: '', // 后端版本号（关于页展示）
    profile: null, // /api/requests/check 的 user 字段
    source: null, // 当前 Emby 来源
    sources: [] // 可切换的 Emby 实例列表
  }),

  getters: {
    isLoggedIn: (s) => !!s.role,
    isAdmin: (s) => s.role === 'admin',
    displayName: (s) => (s.profile && (s.profile.Name || s.profile.name)) || ''
  },

  actions: {
    /** 首次进入应用时调用一次：确定登录态 */
    async bootstrap() {
      const s = await api.fetchSession()
      this.role = s ? s.role : null
      this.version = (s && s.version) || this.version
      this.ready = true
      if (this.role) {
        this.loadProfile().catch(() => {})
      }
      return this.role
    },

    async refreshSession() {
      const s = await api.fetchSession()
      this.role = s ? s.role : null
      return this.role
    },

    async loadProfile() {
      const d = await api.fetchProfile()
      if (d && d.status === 'success') {
        this.profile = d.user || null
        this.source = d.source || null
        const list = d.sources || (d.source && d.source.instances) || []
        this.sources = Array.isArray(list) ? list : []
      }
      return d
    },

    async login(username, password) {
      const d = await api.login(username, password)
      if (d && d.status === 'success') {
        this.role = d.role || null
      }
      return d
    },

    /** 退出：由服务端清会话并 302 回登录页 */
    logout() {
      if (typeof window !== 'undefined') window.location.href = '/logout'
    }
  }
})
