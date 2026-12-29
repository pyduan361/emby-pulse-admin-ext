/**
 * 通用格式化与图片地址：新老页面同一套海报 / 时长 / 数字口径。
 */

/** 海报地址：兼容 /api 绝对路径、TMDB 完整 URL 与 TMDB 相对路径 */
export function posterUrl(raw, width = 200) {
  const s = String(raw || '')
  if (!s) return ''
  if (s.startsWith('/api/') || s.startsWith('/static/')) return s
  if (s.startsWith('http')) {
    return s.indexOf('tmdb.org') >= 0
      ? '/api/proxy/tmdb_image?u=' + encodeURIComponent(s)
      : s
  }
  return '/api/proxy/tmdb_image?u=' + encodeURIComponent(s) + '&w=' + (width || 200)
}

/** TMDB 原始 poster_path → 代理地址（w500） */
export function tmdbPoster(path, width = 500) {
  const s = String(path || '')
  if (!s) return ''
  return '/api/proxy/tmdb_image?u=' + encodeURIComponent('https://image.tmdb.org/t/p/w' + width + s)
}

export function fmtInt(n) {
  if (n == null || n === '' || isNaN(Number(n))) return '—'
  return Number(n).toLocaleString('zh-CN')
}

/** 秒 → { v, u }，与旧版播放报表一致（≥100 小时取整，否则保留 1 位小数） */
export function fmtDur(sec) {
  sec = Number(sec) || 0
  const h = Math.floor(sec / 3600)
  const m = Math.round((sec % 3600) / 60)
  if (h >= 100) return { v: (sec / 3600).toFixed(0), u: '小时' }
  if (h > 0) return { v: h + '.' + String(Math.round(m / 6)).slice(0, 1), u: '小时' }
  return { v: String(m), u: '分钟' }
}

/** 短时长文案（排行用） */
export function fmtDurShort(sec) {
  const n = Number(sec || 0)
  if (!n) return ''
  if (n >= 3600) return Math.round(n / 360) / 10 + ' 小时'
  if (n >= 60) return Math.round(n / 60) + ' 分钟'
  return n + ' 秒'
}

export function shortText(s, len = 10) {
  s = String(s || '')
  return s.length > len ? s.slice(0, len) + '…' : s
}

export function pad2(n) {
  return String(n).padStart(2, '0')
}

/** 海报首字兜底：空格、符号都退成「?」 */
export function initialOf(name) {
  const c = String(name || '').trim().charAt(0)
  return c || '?'
}
