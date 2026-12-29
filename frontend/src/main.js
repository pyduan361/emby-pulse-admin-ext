import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import router, { prefetchViews } from './router'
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
    if (p.startsWith('/ui/')) {
      window.location.replace('/login')
    }
  })
}

app.mount('#app')

// 空闲时预取各页面代码分包：配合页面切换过渡，做到「点了就出」
function warmup() {
  if (!window.location.pathname.startsWith('/ui/')) return
  if ('requestIdleCallback' in window) {
    window.requestIdleCallback(() => prefetchViews(), { timeout: 3000 })
  } else {
    setTimeout(prefetchViews, 1200)
  }
}
if (document.readyState === 'complete') warmup()
else window.addEventListener('load', warmup, { once: true })
