import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '../stores/auth'

/* 视图按路由懒加载：首屏只下登录/个人中心所需代码 */
const LoginView = () => import('../views/LoginView.vue')
const MeView = () => import('../views/MeView.vue')
const MeLibrariesView = () => import('../views/MeLibrariesView.vue')
const MyFreqView = () => import('../views/MyFreqView.vue')
const TicketsView = () => import('../views/TicketsView.vue')
const MePwdView = () => import('../views/MePwdView.vue')
const MeCoinsView = () => import('../views/MeCoinsView.vue')
const MeReqsView = () => import('../views/MeReqsView.vue')

const routes = [
  { path: '/login', name: 'login', component: LoginView, meta: { public: true, bare: true, title: '登录' } },
  { path: '/', redirect: '/me' },
  { path: '/me', name: 'me', component: MeView, meta: { title: '个人中心' } },
  { path: '/me/libraries', name: 'me-libraries', component: MeLibrariesView, meta: { title: '媒体库排序' } },
  { path: '/myfreq', name: 'myfreq', component: MyFreqView, meta: { title: '请求频率' } },
  { path: '/tickets', name: 'tickets', component: TicketsView, meta: { title: '工单反馈' } },
  { path: '/me/pwd', name: 'me-pwd', component: MePwdView, meta: { title: '修改密码' } },
  { path: '/me/coins', name: 'me-coins', component: MeCoinsView, meta: { title: '茉莉币流水' } },
  { path: '/me/reqs', name: 'me-reqs', component: MeReqsView, meta: { title: '我的求片' } },
  { path: '/:pathMatch(.*)*', redirect: '/me' }
]

const router = createRouter({
  history: createWebHistory('/ui/'),
  routes,
  scrollBehavior(to, from, saved) {
    if (saved) return saved
    return { top: 0 }
  }
})

router.beforeEach(async (to) => {
  const auth = useAuthStore()
  if (!auth.ready) await auth.bootstrap()

  if (to.meta.public) {
    // 已登录用户访问登录页 → 直接进新版个人中心
    if (auth.role) return '/me'
    return true
  }
  if (!auth.role) {
    return { path: '/login', query: { next: to.fullPath } }
  }
  return true
})

router.afterEach((to) => {
  const base = '茉莉 Emby'
  document.title = to.meta.title ? `${to.meta.title} · ${base}` : base
})

export default router
