import { api } from './client'

/**
 * 页面级接口：会员端 + 管理端，全部复用现有 FastAPI 端点，不在前端重写业务规则。
 */

/* ============================ 会员端 ============================ */

/* ---------- 我的收藏 ---------- */
export function fetchFavorites() {
  return api.get('/api/user/favorites')
}
export function searchFavorites(q) {
  return api.get('/api/user/favorites/search', { params: { q } })
}
export function addFavorite(itemId) {
  return api.post('/api/user/favorites', { item_id: String(itemId) })
}
export function removeFavorite(itemId) {
  return api.del('/api/user/favorites/' + encodeURIComponent(String(itemId)))
}

/* ---------- Emby 线路 ---------- */
export function fetchLines() {
  return api.get('/api/user/lines')
}
export function testLine(index) {
  return api.post('/api/user/lines/test', { index: Number(index) })
}

/* ---------- 求片 ---------- */
export function searchTmdb(query) {
  return api.get('/api/requests/search', { params: { query } })
}
export function fetchHotRequests(limit = 3) {
  return api.get('/api/requests/hot', { params: { limit } })
}
export function submitRequest(payload) {
  return api.post('/api/requests/app_submit', payload)
}
export function wantRequest(payload) {
  return api.post('/api/requests/want', payload)
}

/* ---------- 频率排行 ---------- */
export function fetchTopContent(range = '7d', limit = 8) {
  return api.get('/api/stats/top_content', { params: { range, limit } })
}

/* ---------- 播放报表 ---------- */
export function fetchUserRank(params) {
  return api.get('/api/stats/user_rank', { params })
}
export function fetchUserReport(params) {
  return api.get('/api/stats/user_report', { params })
}

/* ---------- 追剧排期 ---------- */
export function fetchCalendar(offset = 0, refresh = false) {
  return api.get('/api/calendar/weekly', { params: { offset, refresh: refresh ? 1 : 0 } })
}
export function saveCalendarTtl(ttl) {
  return api.post('/api/calendar/config', { ttl: Number(ttl) })
}

/* ---------- 账号设置（菜单） ---------- */
export function fetchNotifyPrefs() {
  return api.get('/api/user/notify_prefs')
}
export function saveNotifyPrefs(patch) {
  return api.post('/api/user/notify_prefs', patch)
}
