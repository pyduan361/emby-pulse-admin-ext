import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import router from './router'
import './styles/tokens.css'
import './styles/base.css'

const app = createApp(App)
const pinia = createPinia()
app.use(pinia)
app.use(router)

// 全局 401（会话失效）：保留当前地址，回登录页重新验证
if (typeof window !== 'undefined') {
  window.addEventListener('ep:unauthorized', () => {
    const p = window.location.pathname
    if (p.startsWith('/ui/') && !p.startsWith('/ui/login')) {
      const next = p.replace(/^\/ui/, '') + window.location.search
      window.location.replace('/ui/login?next=' + encodeURIComponent(next))
    }
  })
}

app.mount('#app')
