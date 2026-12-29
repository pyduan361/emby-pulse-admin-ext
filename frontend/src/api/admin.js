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

/* ---------------- 用户工单（管理端） ---------------- */
export async function fetchManageTickets(status = '') {
  const d = await api.get('/api/manage/tickets', { params: status === '' ? undefined : { status } })
  return {
    ok: ok(d),
    rows: ok(d) && Array.isArray(d.data) ? d.data : [],
    counts: (d && d.counts) || {},
    message: (d && d.message) || ''
  }
}

export async function ticketAction(id, action, reply) {
  return api.post('/api/manage/tickets/action', { id, action, reply })
}

/* ---------------- 公告中心 ---------------- */
export async function fetchAnnouncements() {
  const d = await api.get('/api/announce/list')
  return { ok: ok(d), rows: ok(d) && Array.isArray(d.data) ? d.data : [], message: (d && d.message) || '' }
}

export async function saveAnnouncement(payload) {
  return api.post('/api/announce/save', payload)
}

export async function toggleAnnouncement(id) {
  return api.post('/api/announce/toggle', { id })
}

export async function deleteAnnouncement(id) {
  return api.post('/api/announce/delete', { id })
}

export async function pushAnnouncement(id) {
  return api.post('/api/announce/push', { id })
}

/* ---------------- 卡密管理 ---------------- */
export async function fetchCardStats() {
  const d = await api.get('/api/cards/stats')
  return ok(d) ? d.data || {} : {}
}

export async function fetchCards(status = 'all', kw = '') {
  const d = await api.get('/api/cards', { params: { status, kw } })
  return { ok: ok(d), rows: ok(d) && Array.isArray(d.data) ? d.data : [], message: (d && d.message) || '' }
}

export async function genCards(payload) {
  return api.post('/api/cards/gen', payload)
}

export async function voidCards(codes) {
  return api.post('/api/cards/void', { codes })
}

export function cardsExportUrl(status = 'all', kw = '') {
  const sp = new URLSearchParams({ status, kw })
  return '/api/cards/export?' + sp.toString()
}

/* ---------------- 茉莉币 ---------------- */
export async function fetchPointsConfig() {
  const d = await api.get('/api/points/config')
  return ok(d) ? d.data || {} : {}
}

export async function savePointsConfig(configs) {
  return api.post('/api/points/config', { configs })
}

export async function fetchPointsUsers() {
  const d = await api.get('/api/points/users')
  return ok(d) && Array.isArray(d.data) ? d.data : []
}

export async function fetchPointLogs(userId) {
  const d = await api.get('/api/points/logs', { params: userId ? { user_id: userId } : undefined })
  return ok(d) && Array.isArray(d.data) ? d.data : []
}

export async function batchUpdatePoints(payload) {
  return api.post('/api/points/batch_update', payload)
}

/* ---------------- 工单大厅（求片管理 + 用户报错） ---------------- */
export async function fetchManageRequests() {
  const d = await api.get('/api/manage/requests')
  return { ok: ok(d), rows: ok(d) && Array.isArray(d.data) ? d.data : [], message: (d && d.message) || '' }
}

export async function batchRequests(items, action, rejectReason) {
  const body = { items, action }
  if (rejectReason !== undefined) body.reject_reason = rejectReason
  return api.post('/api/manage/requests/batch', body)
}

export async function fetchManageFeedback() {
  const d = await api.get('/api/manage/feedback')
  return { ok: ok(d), rows: ok(d) && Array.isArray(d.data) ? d.data : [], message: (d && d.message) || '' }
}

export async function feedbackAction(id, action) {
  return api.post('/api/manage/feedback/action', { id, action })
}

export async function batchFeedback(items, action) {
  return api.post('/api/manage/feedback/batch', { items, action })
}

/* ---------------- 客户端管控 ---------------- */
export async function fetchClientsData() {
  const d = await api.get('/api/clients/data')
  return {
    ok: ok(d),
    devices: ok(d) && Array.isArray(d.devices) ? d.devices : [],
    charts: (d && d.charts) || { pie: { labels: [], data: [] }, bar: { labels: [], data: [] } },
    message: (d && d.message) || ''
  }
}

export async function fetchClientBlacklist() {
  const d = await api.get('/api/clients/blacklist')
  return { ok: ok(d), rows: ok(d) && Array.isArray(d.data) ? d.data : [] }
}

export async function addClientBlacklist(appName) {
  return api.post('/api/clients/blacklist', { app_name: appName })
}

export async function removeClientBlacklist(appName) {
  return api.del('/api/clients/blacklist/' + encodeURIComponent(appName))
}

export async function fetchClientAppNames(q, limit = 12) {
  try {
    const d = await api.get('/api/clients/app_names', { params: { limit, q } })
    return ok(d) && Array.isArray(d.data) ? d.data : []
  } catch (e) {
    return []
  }
}

export async function fetchAutoEmby() {
  try {
    const d = await api.get('/api/clients/auto-emby')
    return ok(d) ? { enabled: !!d.enabled, count: d.count || 0 } : { enabled: false, count: 0 }
  } catch (e) {
    return { enabled: false, count: 0 }
  }
}

export async function toggleAutoEmby(enabled) {
  return api.post('/api/clients/auto-emby', { enabled })
}

export async function scanAutoEmby() {
  return api.post('/api/clients/auto-emby/scan')
}

export async function executeClientBlock() {
  return api.post('/api/clients/execute_block')
}

export async function fetchClientPolicy() {
  const d = await api.get('/api/clients/policy')
  return ok(d) && d.data ? d.data : { mode: 'blacklist', whitelist: 0, blacklist: 0, pending: 0 }
}

export async function setClientPolicyMode(mode) {
  return api.post('/api/clients/policy/mode', { mode })
}

export async function fetchClientWhitelist() {
  const d = await api.get('/api/clients/whitelist')
  return ok(d) && Array.isArray(d.data) ? d.data : []
}

export async function addClientWhitelist(appName) {
  return api.post('/api/clients/whitelist', { app_name: appName })
}

export async function removeClientWhitelist(appName) {
  return api.del('/api/clients/whitelist/' + encodeURIComponent(appName))
}

export async function seedClientWhitelist() {
  return api.post('/api/clients/whitelist/seed')
}

export async function fetchClientPending() {
  const d = await api.get('/api/clients/pending')
  return ok(d) && Array.isArray(d.data) ? d.data : []
}

export async function resolveClientPending(appKey, action) {
  return api.post(`/api/clients/pending/${encodeURIComponent(appKey)}/${action}`)
}

export async function fetchClientBanAudit() {
  try {
    const d = await api.get('/api/clients/ban-audit')
    return ok(d) && Array.isArray(d.data) ? d.data : []
  } catch (e) {
    return []
  }
}

export async function fetchClientDeviceDeny() {
  const d = await api.get('/api/clients/device_deny')
  return ok(d) && Array.isArray(d.data) ? d.data : []
}

export async function releaseClientDeviceDeny(userId, which) {
  return api.post('/api/clients/device_deny/release', { user_id: userId, which: parseInt(which || '1', 10) })
}

export async function fetchClientShared(days = 1) {
  const d = await api.get('/api/clients/shared', { params: { days, min_devs: 3, limit: 30 } })
  return { ok: ok(d), rows: ok(d) && Array.isArray(d.data) ? d.data : [], labels: (d && d.labels) || {} }
}
