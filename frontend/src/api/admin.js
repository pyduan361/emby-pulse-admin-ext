/**
 * 管理端页面接口：仪表盘 / 用户管理 / 系统设置 / 客户端管控等。
 * 全部复用旧版 FastAPI 端点，这里只做取数与字段归一。
 */
import { api } from './client'

const ok = (d) => d && (d.status === undefined || d.status === 'success')

/* ---------------- 仪表盘 ---------------- */
export async function fetchHome(which = 1, days = 7) {
  const d = await api.get('/api/stats/home', { params: { which, days } })
  return ok(d) ? d.data || {} : {}
}

export async function fetchEmbySources() {
  try {
    const d = await api.get('/api/stats/emby_sources')
    return ok(d) && Array.isArray(d.data) ? d.data : []
  } catch (e) {
    return []
  }
}

export async function fetchDashboardLibrary(which = 1) {
  const d = await api.get('/api/stats/dashboard', { params: { which } })
  return ok(d) ? (d.data && d.data.library) || {} : { ok: false }
}

export async function fetchOverview(params) {
  const d = await api.get('/api/stats/overview', { params })
  return ok(d) ? d.data || {} : null
}

export async function fetchDistribution(params) {
  const d = await api.get('/api/stats/distribution', { params })
  return ok(d) ? d.data || {} : null
}

export async function fetchHeatmap(params) {
  const d = await api.get('/api/stats/heatmap', { params })
  return ok(d) ? d.data || {} : null
}

export async function fetchTopContent(params) {
  const d = await api.get('/api/stats/top_content', { params })
  return ok(d) ? (d.data && d.data.items) || [] : []
}

export async function fetchLiveSessions(which = 1) {
  const d = await api.get('/api/stats/live_sessions', { params: { which } })
  return ok(d) && Array.isArray(d.data) ? d.data : []
}

export async function fetchLatest(which = 1, limit = 12) {
  const d = await api.get('/api/stats/latest', { params: { which, limit } })
  return ok(d) && Array.isArray(d.data) ? d.data : []
}

/* ---------------- 系统设置 ---------------- */
export async function fetchSettings() {
  const d = await api.get('/api/settings')
  return ok(d) ? d.data || {} : {}
}

export async function saveSettings(data) {
  return api.post('/api/settings', data)
}

export async function testMPConnection(mpUrl, mpToken) {
  return api.post('/api/settings/test_mp', { mp_url: mpUrl, mp_token: mpToken })
}

export async function fixDatabase() {
  return api.post('/api/settings/fix_db')
}

/** 设置页黑名单下拉用的 Emby 用户列表 */
export async function fetchEmbyUsers() {
  try {
    const d = await api.get('/api/users')
    return ok(d) && Array.isArray(d.data) ? d.data : []
  } catch (e) {
    return []
  }
}

/* ---------------- 用户管理 ---------------- */
export async function fetchManageUsers() {
  const d = await api.get('/api/manage/users')
  return {
    users: ok(d) && Array.isArray(d.data) ? d.data : [],
    emby2: !!(d && d.emby2_enabled),
    emby1Url: (d && d.emby1_url) || '',
    emby2Url: (d && d.emby2_url) || '',
    message: (d && d.message) || ''
  }
}

export async function fetchUserDetail(uid, which) {
  const d = await api.get('/api/manage/user/' + encodeURIComponent(uid), { params: which ? { which } : undefined })
  return d && d.data ? d.data : (d || {})
}

export async function createUser(payload) {
  return api.post('/api/manage/user/new', payload)
}

export async function updateUser(payload) {
  return api.post('/api/manage/user/update', payload)
}

export async function deleteManageUser(uid) {
  return api.del('/api/manage/user/' + encodeURIComponent(uid))
}

export async function batchUsers(payload) {
  return api.post('/api/manage/users/batch', payload)
}

export async function syncTgProfiles() {
  return api.post('/api/manage/tg_sync')
}

export async function syncEmbyUsers() {
  return api.post('/api/manage/users/sync')
}

export async function fetchPlays30(which) {
  try {
    const d = await api.get('/api/manage/users/plays30', { params: { which } })
    return ok(d) && d.data ? d.data : {}
  } catch (e) {
    return {}
  }
}

export async function fetchAllLibraries(which) {
  try {
    const d = await api.get('/api/manage/libraries/all', { params: { which } })
    return ok(d) && Array.isArray(d.data) ? d.data : []
  } catch (e) {
    return []
  }
}

export async function fetchUserLibraries(uid, which) {
  try {
    const d = await api.get('/api/manage/users/libraries', { params: { user_id: uid, which } })
    return ok(d) && d.data ? d.data : null
  } catch (e) {
    return null
  }
}

export async function generateInvites(payload) {
  return api.post('/api/manage/invite/gen', payload)
}

export async function fetchInvites() {
  const d = await api.get('/api/manage/invites')
  return ok(d) && Array.isArray(d.data) ? d.data : []
}

export async function deleteInvites(codes) {
  return api.post('/api/manage/invites/batch', { codes, action: 'delete' })
}

export async function uploadUserImage(formData) {
  return api.post('/api/manage/user/image', formData)
}
