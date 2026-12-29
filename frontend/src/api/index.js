import { api } from './client'

/**
 * 业务接口：全部复用现有 FastAPI 端点，不在前端重写业务规则。
 * 每个函数只做「取数 + 统一成前端好用的形状」，字段缺失时给安全默认值。
 */

/* ---------- 会话与身份 ---------- */

/** 轻量会话探测；未登录返回 null（不触发全局 401 跳转） */
export async function fetchSession() {
  try {
    const d = await api.get('/api/session', { skipAuthEvent: true })
    if (d && d.status === 'success' && d.role) return { role: d.role, version: d.version || '' }
  } catch (e) {
    /* 401 / 网络异常都按未登录处理 */
  }
  return null
}

/** 会员资料 + 当前 Emby 来源（管理员也可用，登录时会同步写入 req_user） */
export function fetchProfile(signal) {
  return api.get('/api/requests/check', { signal, skipAuthEvent: true })
}

/** 数字身份：茉莉币、签到、花期、称号、观影统计 */
export function fetchIdentity() {
  return api.get('/api/user/points/identity')
}

export function checkin() {
  return api.post('/api/user/points/checkin', {})
}

export function switchSource(which) {
  return api.post('/api/user/source', { which: Number(which) })
}

/* ---------- 通知 ---------- */

export function fetchNotifications(limit = 30) {
  return api.get('/api/notifications', { params: { limit } })
}

export function markNotificationsRead() {
  return api.post('/api/notifications/read', {})
}

/* ---------- 媒体库顺序 ---------- */

export function fetchMyLibraries() {
  return api.get('/api/me/libraries')
}

/** 保存本人媒体库顺序与隐藏项；hidden 传数组（空数组=全部显示） */
export function saveMyLibraries(order, hidden) {
  return api.post('/api/me/libraries', {
    order: order.map(String),
    hidden: hidden.map(String)
  })
}

/* ---------- 请求频率 ---------- */

export function fetchMyFreq(range = '24h') {
  return api.get('/api/load/myfreq', { params: { range } })
}

/* ---------- 会员工单 ---------- */

export function fetchMyTickets() {
  return api.get('/api/tickets/my')
}

export function submitTicket(category, content) {
  return api.post('/api/tickets/submit', { category, content })
}

/* ---------- 修改密码 ---------- */

export function changePassword(oldPassword, newPassword) {
  return api.post('/api/user/password', {
    old_password: oldPassword,
    new_password: newPassword
  })
}

/* ---------- 个人中心：我的求片数量 / 称号 / 头像 ---------- */

export function fetchMyRequests(scope = 'mine') {
  return api.get('/api/requests/app_my', { params: scope === 'all' ? { scope: 'all' } : undefined })
}

export function fetchCoinLogs() {
  return api.get('/api/user/points/logs')
}

export function wearTitle(titleId) {
  return api.post('/api/user/points/title/wear', { title_id: titleId || '' })
}

/** 茉莉号预校验：{status, code: ok|empty|format|current|taken|pretty, message, ok} */
export function checkJasmineNo(no) {
  return api.post('/api/user/points/jasmine/check', { no: String(no || '').trim() })
}

/** 更换茉莉号（消耗 20 茉莉币） */
export function changeJasmineNo(no) {
  return api.post('/api/user/points/jasmine/change', { no: String(no || '').trim() })
}

/** 领取勋章奖励：{status, already, reward, balance} */
export function claimMedal(medalId, tier) {
  return api.post('/api/user/points/medal/claim', { medal_id: medalId, tier: tier || '' })
}

export function uploadAvatar(file) {
  const fd = new FormData()
  fd.append('file', file)
  return api.post('/api/user/avatar', fd)
}

/* ---------- 登录 / 登录页海报墙 ---------- */

export function login(username, password) {
  return api.post('/api/login', { username, password }, { skipAuthEvent: true })
}

export function fetchLoginPosters() {
  return api.get('/api/login/posters', { skipAuthEvent: true })
}

export function fetchWallpaper() {
  return api.get('/api/wallpaper', { skipAuthEvent: true })
}
