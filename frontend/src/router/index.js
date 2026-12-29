import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '../stores/auth'

/* 视图按路由懒加载：首屏只下登录/个人中心所需代码 */
const MeView = () => import('../views/MeView.vue')
const MeLibrariesView = () => import('../views/MeLibrariesView.vue')
const MyFreqView = () => import('../views/MyFreqView.vue')
const TicketsView = () => import('../views/TicketsView.vue')
const MePwdView = () => import('../views/MePwdView.vue')
const MeCoinsView = () => import('../views/MeCoinsView.vue')
const MeReqsView = () => import('../views/MeReqsView.vue')
const MeFavsView = () => import('../views/MeFavsView.vue')
const MeLinesView = () => import('../views/MeLinesView.vue')
const ReqsView = () => import('../views/ReqsView.vue')
const RankView = () => import('../views/RankView.vue')
const PlayReportView = () => import('../views/PlayReportView.vue')
const CalendarView = () => import('../views/CalendarView.vue')
const MenuView = () => import('../views/MenuView.vue')
const AboutView = () => import('../views/AboutView.vue')
const DashboardView = () => import('../views/DashboardView.vue')
const UsersView = () => import('../views/UsersView.vue')
const SettingsView = () => import('../views/SettingsView.vue')
const TicketsAdminView = () => import('../views/TicketsAdminView.vue')
const AnnounceView = () => import('../views/AnnounceView.vue')
const CardsView = () => import('../views/CardsView.vue')
const PointsView = () => import('../views/PointsView.vue')
const RequestsAdminView = () => import('../views/RequestsAdminView.vue')
const ClientsView = () => import('../views/ClientsView.vue')
const ReqFreqView = () => import('../views/ReqFreqView.vue')
const LoadTriageView = () => import('../views/LoadTriageView.vue')
const ContentView = () => import('../views/ContentView.vue')
const DetailsView = () => import('../views/DetailsView.vue')
const HistoryView = () => import('../views/HistoryView.vue')
const InsightView = () => import('../views/InsightView.vue')
const GapsView = () => import('../views/GapsView.vue')
const DedupeView = () => import('../views/DedupeView.vue')
const RiskView = () => import('../views/RiskView.vue')
const AccountDeviceView = () => import('../views/AccountDeviceView.vue')
const BotView = () => import('../views/BotView.vue')
const TasksView = () => import('../views/TasksView.vue')
const ReportView = () => import('../views/ReportView.vue')

const routes = [
  // 登录页保持旧版（/login，Jinja 页面），新版不提供独立登录页，统一跳过去
  { path: '/login', name: 'login-legacy', beforeEnter() { window.location.replace('/login'); return false } },
  { path: '/', beforeEnter() { const a = useAuthStore(); return a.role === 'admin' ? '/dashboard' : '/me' } },
  { path: '/dashboard', name: 'dashboard', component: DashboardView, meta: { title: '仪表盘', legacy: '/' } },
  { path: '/users', name: 'users', component: UsersView, meta: { title: '用户管理', legacy: '/users_manage' } },
  { path: '/users_manage', redirect: '/users' },
  { path: '/settings', name: 'settings', component: SettingsView, meta: { title: '系统设置', legacy: '/settings' } },
  { path: '/tickets_admin', name: 'tickets-admin', component: TicketsAdminView, meta: { title: '用户工单', legacy: '/tickets_admin' } },
  { path: '/announce', name: 'announce', component: AnnounceView, meta: { title: '公告中心', legacy: '/announce' } },
  { path: '/cards', name: 'cards', component: CardsView, meta: { title: '卡密管理', legacy: '/cards' } },
  { path: '/points', name: 'points', component: PointsView, meta: { title: '茉莉币', legacy: '/points' } },
  { path: '/requests_admin', name: 'requests-admin', component: RequestsAdminView, meta: { title: '工单大厅', legacy: '/requests_admin' } },
  { path: '/clients', name: 'clients', component: ClientsView, meta: { title: '客户端管控', legacy: '/clients' } },
  { path: '/reqfreq', name: 'reqfreq', component: ReqFreqView, meta: { title: '请求频率', legacy: '/reqfreq' } },
  { path: '/loadtriage', name: 'loadtriage', component: LoadTriageView, meta: { title: '负载排查', legacy: '/loadtriage' } },
  { path: '/content', name: 'content', component: ContentView, meta: { title: '内容排行', legacy: '/content' } },
  { path: '/details', name: 'details', component: DetailsView, meta: { title: '数据洞察', legacy: '/details' } },
  { path: '/history', name: 'history', component: HistoryView, meta: { title: '播放历史', legacy: '/history' } },
  { path: '/insight', name: 'insight', component: InsightView, meta: { title: '质量盘点', legacy: '/insight' } },
  { path: '/gaps', name: 'gaps', component: GapsView, meta: { title: '缺集管理', legacy: '/gaps' } },
  { path: '/dedupe', name: 'dedupe', component: DedupeView, meta: { title: '去重管理', legacy: '/dedupe' } },
  { path: '/risk', name: 'risk', component: RiskView, meta: { title: '风险管控', legacy: '/risk' } },
  { path: '/admin_ext', name: 'admin-ext', component: AccountDeviceView, meta: { title: '账号与设备', legacy: '/admin_ext' } },
  { path: '/bot', name: 'bot', component: BotView, meta: { title: '机器人助手', legacy: '/bot' } },
  { path: '/tasks', name: 'tasks', component: TasksView, meta: { title: '任务中心', legacy: '/tasks' } },
  { path: '/report', name: 'report', component: ReportView, meta: { title: '映迹工坊', legacy: '/report' } },
  { path: '/me', name: 'me', component: MeView, meta: { title: '个人中心' } },
  { path: '/me/libraries', name: 'me-libraries', component: MeLibrariesView, meta: { title: '媒体库排序' } },
  { path: '/myfreq', name: 'myfreq', component: MyFreqView, meta: { title: '请求频率' } },
  { path: '/tickets', name: 'tickets', component: TicketsView, meta: { title: '工单反馈' } },
  { path: '/me/pwd', name: 'me-pwd', component: MePwdView, meta: { title: '修改密码' } },
  { path: '/me/coins', name: 'me-coins', component: MeCoinsView, meta: { title: '茉莉币流水' } },
  { path: '/me/reqs', name: 'me-reqs', component: MeReqsView, meta: { title: '我的求片' } },
  { path: '/me/favs', name: 'me-favs', component: MeFavsView, meta: { title: '我的收藏' } },
  { path: '/me/lines', name: 'me-lines', component: MeLinesView, meta: { title: 'Emby 线路' } },
  { path: '/reqs', name: 'reqs', component: ReqsView, meta: { title: '求片' } },
  { path: '/request', name: 'reqs-alias', redirect: '/reqs' },
  { path: '/requests', name: 'reqs-alias2', redirect: '/reqs' },
  { path: '/rank', name: 'rank', component: RankView, meta: { title: '频率排行' } },
  { path: '/playreport', name: 'playreport', component: PlayReportView, meta: { title: '播放报表' } },
  { path: '/calendar', name: 'calendar', component: CalendarView, meta: { title: '追剧排期' } },
  { path: '/menu', name: 'menu', component: MenuView, meta: { title: '账号设置' } },
  { path: '/about', name: 'about', component: AboutView, meta: { title: '关于与支持' } },
  { path: '/:pathMatch(.*)*', redirect: '/me' }
]

/* 预取：首屏渲染后空闲时按顺序把其余路由分包提前下载好，
   之后点任何页面都不用再等网络（切换零等待）。 */
const VIEW_LOADERS = [
  MeView, MeLibrariesView, MyFreqView, TicketsView, MePwdView, MeCoinsView,
  MeReqsView, MeFavsView, MeLinesView, ReqsView, RankView, PlayReportView,
  CalendarView, MenuView, AboutView, DashboardView, UsersView, SettingsView,
  TicketsAdminView, AnnounceView, CardsView, PointsView, RequestsAdminView, ClientsView,
  ReqFreqView, LoadTriageView, ContentView, DetailsView, HistoryView, InsightView, GapsView,
  DedupeView, RiskView, AccountDeviceView, BotView, TasksView, ReportView
]
let prefetching = false
export function prefetchViews() {
  if (prefetching) return
  prefetching = true
  let i = 0
  const step = () => {
    if (i >= VIEW_LOADERS.length) return
    const load = VIEW_LOADERS[i++]
    Promise.resolve()
      .then(() => load())
      .catch(() => {})
      .then(() => setTimeout(step, 80))
  }
  step()
}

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

  if (!auth.role) {
    // 未登录一律走旧版登录页；登录成功后由旧版页面进入站内
    window.location.replace('/login')
    return false
  }
  return true
})

router.afterEach((to) => {
  const base = '茉莉 Emby'
  document.title = to.meta.title ? `${to.meta.title} · ${base}` : base
})

export default router
