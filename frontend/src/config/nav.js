/**
 * 全站导航配置：桌面侧栏、移动端底栏与抽屉共用同一份数据。
 * - to:   Vue 3 已迁移页面（vue-router 路径，实际 URL 带 /ui/ 前缀）
 * - href: 尚未迁移的旧版页面（整页跳转到原有 Jinja 路由，功能不回退）
 * 迁移某个页面时，只需把对应条目的 href 改成 to。
 */

export const memberGroups = [
  {
    title: '个人中心',
    items: [
      { key: 'me', label: '概览', icon: 'fa-house-user', to: '/me' },
      { key: 'me-libraries', label: '媒体库排序', icon: 'fa-layer-group', to: '/me/libraries' },
      { key: 'myfreq', label: '请求频率', icon: 'fa-wave-square', to: '/myfreq' },
      { key: 'me-reqs', label: '我的求片', icon: 'fa-clapperboard', to: '/me/reqs' },
      { key: 'me-favs', label: '我的收藏', icon: 'fa-heart', href: '/me/favs' },
      { key: 'me-coins', label: '茉莉币', icon: 'fa-wallet', to: '/me/coins' },
      { key: 'me-lines', label: 'Emby 线路', icon: 'fa-server', href: '/me/lines' },
      { key: 'me-pwd', label: '修改密码', icon: 'fa-key', to: '/me/pwd' }
    ]
  },
  {
    title: '发现',
    items: [
      { key: 'reqs', label: '求片', icon: 'fa-film', href: '/reqs' },
      { key: 'rank', label: '频率排行', icon: 'fa-chart-line', href: '/rank' },
      { key: 'playreport', label: '播放报表', icon: 'fa-chart-column', href: '/playreport' },
      { key: 'calendar', label: '追剧排期', icon: 'fa-calendar-days', href: '/calendar' }
    ]
  },
  {
    title: '服务与设置',
    items: [
      { key: 'tickets', label: '工单反馈', icon: 'fa-headset', to: '/tickets' },
      { key: 'menu', label: '账号设置', icon: 'fa-sliders', href: '/menu' },
      { key: 'about', label: '关于与支持', icon: 'fa-circle-info', href: '/about' }
    ]
  }
]

export const adminGroups = [
  {
    title: '概览',
    items: [
      { key: 'dashboard', label: '仪表盘', icon: 'fa-chart-line', href: '/' },
      { key: 'playreport', label: '播放报表', icon: 'fa-chart-column', href: '/playreport' },
      { key: 'reqfreq', label: '请求频率', icon: 'fa-wave-square', href: '/reqfreq' },
      { key: 'loadtriage', label: '负载排查', icon: 'fa-gauge-high', href: '/loadtriage' },
      { key: 'content', label: '内容排行', icon: 'fa-film', href: '/content' },
      { key: 'details', label: '数据洞察', icon: 'fa-magnifying-glass-chart', href: '/details' },
      { key: 'history', label: '播放历史', icon: 'fa-clock-rotate-left', href: '/history' }
    ]
  },
  {
    title: '媒体与内容',
    items: [
      { key: 'insight', label: '质量盘点', icon: 'fa-chart-pie', href: '/insight' },
      { key: 'gaps', label: '缺集管理', icon: 'fa-puzzle-piece', href: '/gaps' },
      { key: 'dedupe', label: '去重管理', icon: 'fa-clone', href: '/dedupe' },
      { key: 'calendar', label: '追剧日历', icon: 'fa-calendar-days', href: '/calendar' }
    ]
  },
  {
    title: '用户与运营',
    items: [
      { key: 'users', label: '用户管理', icon: 'fa-users-gear', href: '/users_manage' },
      { key: 'requests_admin', label: '工单大厅', icon: 'fa-clapperboard', href: '/requests_admin' },
      { key: 'tickets_admin', label: '用户工单', icon: 'fa-headset', href: '/tickets_admin' },
      { key: 'cards', label: '卡密管理', icon: 'fa-ticket', href: '/cards' },
      { key: 'points', label: '茉莉币', icon: 'fa-wallet', href: '/points' },
      { key: 'announce', label: '公告中心', icon: 'fa-bullhorn', href: '/announce' },
      { key: 'me', label: '个人中心', icon: 'fa-house-user', to: '/me' }
    ]
  },
  {
    title: '风控与安全',
    items: [
      { key: 'risk', label: '风险管控', icon: 'fa-shield-halved', href: '/risk' },
      { key: 'admin_ext', label: '账号与设备', icon: 'fa-user-shield', href: '/admin_ext' },
      { key: 'clients', label: '客户端管控', icon: 'fa-desktop', href: '/clients' }
    ]
  },
  {
    title: '系统',
    items: [
      { key: 'bot', label: '机器人助手', icon: 'fa-robot', href: '/bot' },
      { key: 'tasks', label: '任务中心', icon: 'fa-bolt', href: '/tasks' },
      { key: 'report', label: '映迹工坊', icon: 'fa-wand-magic-sparkles', href: '/report' },
      { key: 'settings', label: '系统设置', icon: 'fa-gear', href: '/settings' },
      { key: 'about', label: '关于与支持', icon: 'fa-circle-info', href: '/about' }
    ]
  }
]

/** 移动端底栏（会员） */
export const memberDock = [
  { key: 'me', label: '我的', icon: 'fa-house-user', to: '/me' },
  { key: 'me-libraries', label: '媒体库', icon: 'fa-layer-group', to: '/me/libraries' },
  { key: 'myfreq', label: '频率', icon: 'fa-wave-square', to: '/myfreq' },
  { key: 'tickets', label: '工单', icon: 'fa-headset', to: '/tickets' }
]

/** 移动端底栏（管理员） */
export const adminDock = [
  { key: 'dashboard', label: '仪表盘', icon: 'fa-chart-line', href: '/' },
  { key: 'users', label: '用户', icon: 'fa-users-gear', href: '/users_manage' },
  { key: 'clients', label: '客户端', icon: 'fa-desktop', href: '/clients' },
  { key: 'me', label: '我的', icon: 'fa-house-user', to: '/me' }
]

export function groupsFor(role) {
  return role === 'admin' ? adminGroups : memberGroups
}

export function dockFor(role) {
  return role === 'admin' ? adminDock : memberDock
}
