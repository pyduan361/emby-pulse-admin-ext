/**
 * 勋章与称号体系（与旧版 templates/me.html 保持同一套定义与判定口径）
 * - 20 枚勋章分 5 类：排名荣誉 3 + 观影时长 5 + 观影部数 4 + 连续签到 4 + 求片贡献 4
 * - 纯 SVG 绘制：双圈 + 虚线刻度环 + 底部双飘带 + 中央 motif
 * - 判定：优先采信服务端已落库的 got_ids，其次是 honor / 统计阈值（老口径兜底）
 */

export const TIER_CN = { copper: '铜阶', silver: '银阶', gold: '金阶', diamond: '钻石阶' }

export const TIER_REWARD = { copper: 10, silver: 20, gold: 50, diamond: 100 }

export const TIER_COLORS = {
  copper: { outer: '#c97e45', inner: '#f6ddc6', ring: '#a05f2c', icon: '#8c5224', ribbon1: '#46624F', ribbon2: '#1E241F' },
  silver: { outer: '#aebfca', inner: '#eef3f6', ring: '#8499a8', icon: '#5d7484', ribbon1: '#46624F', ribbon2: '#1E241F' },
  gold: { outer: '#eeb84a', inner: '#fdf0cd', ring: '#c98f1d', icon: '#9a6b10', ribbon1: '#b03a2e', ribbon2: '#8c2b20' },
  diamond: { outer: '#9dd3b2', inner: '#E7F0E9', ring: '#5E7F6C', icon: '#46624F', ribbon1: '#46624F', ribbon2: '#1E241F' },
  locked: { outer: '#c3ccc5', inner: '#eef1ee', ring: '#5f6b63', icon: '#9aa79e', ribbon1: '#c3ccc5', ribbon2: '#5f6b63' }
}

export const MOTIFS = {
  crown: '<path d="M4 16.5L3 7l5.5 3.8L12 4.5l3.5 6.3L21 7l-1 9.5z"/><path d="M5.5 20h13"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3.2 2"/>',
  film: '<rect x="4" y="5" width="16" height="14" rx="2"/><path d="M8 5v14M16 5v14M4 9.5h4M4 14.5h4M16 9.5h4M16 14.5h4"/>',
  flame: '<path d="M12 3.5c1 3.2 4.5 5 4.5 9a4.5 4.5 0 0 1-9 0c0-1.8.8-3 1.8-4.4.3 1 .9 1.8 1.9 2.2-.4-2.4.1-4.8.8-6.8z"/>',
  ticket: '<path d="M4 8a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v2.2a2.3 2.3 0 0 0 0 4.6V17a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-2.2a2.3 2.3 0 0 0 0-4.6z"/><path d="M14.5 6v2M14.5 11v2M14.5 16v2"/>',
  star: '<path d="M12 4l2.3 4.9 5.4.7-3.9 3.7 1 5.3L12 16l-4.8 2.6 1-5.3-3.9-3.7 5.4-.7z"/>',
  heart: '<path d="M12 20C7.5 16.4 4.5 13.4 4.5 10A4.3 4.3 0 0 1 12 7.2 4.3 4.3 0 0 1 19.5 10c0 3.4-3 6.4-7.5 10z"/>',
  flower: '<circle cx="12" cy="7" r="3.1"/><circle cx="16.8" cy="10.5" r="3.1"/><circle cx="15" cy="15.8" r="3.1"/><circle cx="9" cy="15.8" r="3.1"/><circle cx="7.2" cy="10.5" r="3.1"/><circle cx="12" cy="11.6" r="1.7" fill="currentColor" stroke="none"/>'
}

export const MEDAL_CATS = [
  {
    key: 'honor', name: '排名荣誉', note: '月度结算 · 限时荣誉',
    items: [
      { id: 'honor-first', name: '茉莉观影第一', tier: 'gold', motif: 'crown', honor: true, cond: '本月观影时长全站第一', progLabel: '本月观影时长', progVal: '全站前 50 小时', pct: 100, desc: '本月观影时长榜首专属荣誉，金色皇冠茉莉。每月 1 日按上月观影时长结算，守住榜首即可连任。' },
      { id: 'honor-request', name: '求片之星', tier: 'gold', motif: 'star', honor: true, cond: '当月求片被入库最多', progLabel: '本月求片入库', progVal: '1 / 3 部', pct: 33, desc: '当月求片被入库数量全站第一时点亮，每月结算一次。' },
      { id: 'honor-help', name: '热心推荐官', tier: 'silver', motif: 'heart', honor: true, cond: '为他人求片点「+1 想看」满 50 次', progLabel: '累计 +1 想看', progVal: '0 / 50 次', pct: 0, desc: '帮大家的好片子顶上热度榜，累计为他人求片点「+1 想看」满 50 次点亮。' }
    ]
  },
  {
    key: 'hours', name: '观影时长', note: '按 Emby 实际播放时长累计', unit: '小时',
    items: [
      { id: 'hours-10', name: '初入影院', tier: 'copper', motif: 'clock', target: 10 },
      { id: 'hours-50', name: '影迷进阶', tier: 'silver', motif: 'clock', target: 50 },
      { id: 'hours-100', name: '观影达人', tier: 'gold', motif: 'clock', target: 100 },
      { id: 'hours-300', name: '影院常客', tier: 'gold', motif: 'clock', target: 300 },
      { id: 'hours-500', name: '茉莉影痴', tier: 'diamond', motif: 'flower', target: 500 }
    ]
  },
  {
    key: 'count', name: '观影部数', note: '看完一整部计 1 部', unit: '部',
    items: [
      { id: 'count-10', name: '初尝银幕', tier: 'copper', motif: 'film', target: 10 },
      { id: 'count-50', name: '阅片进阶', tier: 'silver', motif: 'film', target: 50 },
      { id: 'count-100', name: '阅片达人', tier: 'gold', motif: 'film', target: 100 },
      { id: 'count-300', name: '影库行家', tier: 'diamond', motif: 'film', target: 300 }
    ]
  },
  {
    key: 'streak', name: '连续签到', note: '断签重新计数', unit: '天',
    items: [
      { id: 'streak-7', name: '七日全勤', tier: 'copper', motif: 'flame', target: 7 },
      { id: 'streak-30', name: '月度全勤', tier: 'silver', motif: 'flame', target: 30 },
      { id: 'streak-100', name: '百日不辍', tier: 'gold', motif: 'flame', target: 100 },
      { id: 'streak-365', name: '全年守花', tier: 'diamond', motif: 'flower', target: 365 }
    ]
  },
  {
    key: 'requests', name: '求片贡献', note: '提交求片累计', unit: '部',
    items: [
      { id: 'request-1', name: '初次求片', tier: 'copper', motif: 'ticket', target: 1 },
      { id: 'request-5', name: '求片达人', tier: 'silver', motif: 'ticket', target: 5 },
      { id: 'request-20', name: '求片主力', tier: 'gold', motif: 'ticket', target: 20 },
      { id: 'request-50', name: '求片大户', tier: 'diamond', motif: 'ticket', target: 50 }
    ]
  }
]

/** 成长值 -> 花期阶段（与旧版一致） */
export const FLOWER_STAGES = [
  { gy: '苞', name: '花苞', min: 0, desc: '基础求片与签到，开启茉莉号' },
  { gy: '绽', name: '初绽', min: 100, desc: '开启称号墙与改号功能' },
  { gy: '放', name: '盛放', min: 300, desc: '求片优先处理，解锁「盛放」专属称号' },
  { gy: '王', name: '花王', min: 800, desc: '「花王」专属称号，靓号优先选号，求片免茉莉币' }
]

export const GROWTH_SOURCES = ['每日签到 +5', '提交求片 +10', '观影 +1 / 部', '求片入库 +20']

export function findMedal(id) {
  for (const cat of MEDAL_CATS) {
    const idx = cat.items.findIndex((m) => m.id === id)
    if (idx >= 0) return { cat, m: cat.items[idx], idx }
  }
  return null
}

export function statOf(ident, catKey) {
  const s = (ident && ident.stats) || {}
  if (catKey === 'hours') return Number(s.hours || 0)
  if (catKey === 'count') return Number(s.count || 0)
  if (catKey === 'streak') return Number(s.streak || 0)
  if (catKey === 'requests') return Number(s.requests || 0)
  if (catKey === 'help') return Number(s.help || 0)
  return 0
}

export function medalGot(cat, m, ident) {
  if (!ident) return false
  const gotIds = ident.got_ids || []
  if (gotIds.includes(m.id)) return true
  if (m.honor) {
    const h = ident.honor || {}
    if (m.id === 'honor-first') return !!h.first
    if (m.id === 'honor-request') return !!h.request
    if (m.id === 'honor-help') return !!h.help
    return false
  }
  return statOf(ident, cat.key) >= Number(m.target || 0)
}

export function medalCounts(ident) {
  let got = 0
  let total = 0
  MEDAL_CATS.forEach((cat) => cat.items.forEach((m) => {
    total += 1
    if (medalGot(cat, m, ident)) got += 1
  }))
  return { got, total }
}

/** 个人中心勋章条：荣誉勋章 + 每个阶梯分类里已获得的最高一阶 */
export function medalStripPicks(ident) {
  const picks = [findMedal('honor-first')]
  MEDAL_CATS.slice(1).forEach((cat) => {
    let best = null
    cat.items.forEach((m, idx) => { if (medalGot(cat, m, ident)) best = { cat, m, idx } })
    if (best) picks.push(best)
  })
  return picks
}

/** 下一枚可点亮的勋章：优先观影时长阶梯，其次各分类里进度最高的一阶 */
export function nextHomeMedal(ident) {
  const hours = MEDAL_CATS[1]
  for (let i = 0; i < hours.items.length; i++) {
    if (!medalGot(hours, hours.items[i], ident)) return { cat: hours, m: hours.items[i], idx: i }
  }
  let best = null
  let bestPct = -1
  MEDAL_CATS.slice(1).forEach((cat) => {
    for (let j = 0; j < cat.items.length; j++) {
      if (!medalGot(cat, cat.items[j], ident)) {
        const pct = statOf(ident, cat.key) / cat.items[j].target
        if (pct > bestPct) { bestPct = pct; best = { cat, m: cat.items[j], idx: j } }
        break
      }
    }
  })
  return best
}

export function medalCondText(found) {
  const { cat, m } = found
  if (m.honor) return m.cond
  const verb = { hours: '观影时长达到', count: '观影部数达到', streak: '连续签到达到', requests: '累计求片达到' }[cat.key] || '累计达到'
  return verb + ' ' + m.target + ' ' + cat.unit
}

/** 单枚勋章在墙上的进度信息 */
export function medalProgress(cat, m, ident) {
  const got = medalGot(cat, m, ident)
  if (m.honor) {
    return { got, label: m.progVal, cur: 0, target: 0, unit: '', pct: Math.max(0, Math.min(100, Number(m.pct || 0))) }
  }
  const cur = statOf(ident, cat.key)
  const target = Number(m.target || 0)
  return {
    got,
    label: Math.min(cur, target) + ' / ' + target + ' ' + cat.unit,
    cur: Math.min(cur, target),
    target,
    unit: cat.unit,
    pct: Math.min(100, Math.round((cur / target) * 100))
  }
}
