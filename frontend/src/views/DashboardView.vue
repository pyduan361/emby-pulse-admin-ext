<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import PageHero from '../components/PageHero.vue'
import { useAuthStore } from '../stores/auth'
import { useUiStore } from '../stores/ui'
import {
  fetchEmbySources, fetchHeatmap, fetchHome, fetchDashboardLibrary,
  fetchLatest, fetchLiveSessions, fetchOverview, fetchDistribution, fetchTopContent
} from '../api/admin'
import { fmtInt, shortText } from '../utils/format'

const auth = useAuthStore()
const ui = useUiStore()

const COLORS = ['#46624F', '#5E7F6C', '#b97a1a', '#2563a8', '#8fbf6f', '#c0392b', '#f59e0b', '#55625a']
const RANGES = [
  { k: '24h', l: '24 小时' },
  { k: '7d', l: '近 7 天' },
  { k: '30d', l: '近 30 天' },
  { k: '90d', l: '近 90 天' },
  { k: 'custom', l: '自定义' }
]
const METRICS = [
  { k: 'plays', l: '播放次数' },
  { k: 'users', l: '活跃用户' },
  { k: 'hours', l: '观看时长' }
]
const CATS = [
  { k: 'all', l: '全部' },
  { k: 'Movie', l: '电影' },
  { k: 'Episode', l: '剧集' }
]
const FEED_ICON = { play: 'fa-play', bubble: 'fa-comment-dots', bolt: 'fa-bolt', user: 'fa-user' }

/* 来源（常规 / 追新） */
const which = ref(1)
const sources = ref([{ which: 1, name: '常规' }])
const days = ref(7)
const range = ref('7d')
const start = ref('')
const end = ref('')
const applyStart = ref('')
const applyEnd = ref('')
const metric = ref('plays')
const cat = ref('all')
const loading = ref(true)
const refreshing = ref(false)

const home = ref({})
const library = ref({})
const live = ref([])
const latest = ref([])
const overview = ref(null)
const dist = ref({})
const heat = ref({ hours: [], peak_hour: '—' })
const top = ref([])

let alive = true
let liveTimer = null
let homeTimer = null
let slowTimer = null

const sourceName = computed(() => {
  const s = sources.value.find((x) => Number(x.which) === Number(which.value))
  return (s && s.name) || (Number(which.value) === 2 ? '追新' : '常规')
})
const hasSource2 = computed(() => sources.value.some((s) => Number(s.which) === 2))

const now = new Date()
const dateTxt = computed(() => `${now.getMonth() + 1}月${now.getDate()}日 ${['周日', '周一', '周二', '周三', '周四', '周五', '周六'][now.getDay()]}`)
const greet = computed(() => {
  const h = new Date().getHours()
  const g = h < 5 ? '夜深了' : h < 11 ? '早上好' : h < 13 ? '中午好' : h < 18 ? '下午好' : '晚上好'
  return `${g}，${auth.displayName || '茉莉'}`
})

function rangeParams(extra) {
  const p = { range: range.value, which: which.value }
  if (range.value === 'custom') {
    p.start = applyStart.value
    p.end = applyEnd.value
  }
  if (extra) Object.keys(extra).forEach((k) => { if (extra[k] != null && extra[k] !== '') p[k] = extra[k] })
  return p
}

const liveCount = computed(() => Number((home.value.live && home.value.live.count) || 0))
const heroStatus = computed(() => `${sourceName.value}厅运行平稳 · ${fmtInt(liveCount.value)} 路正在播放 · 数据更新于 ${home.value.updated_at || '—'}`)
const liveDelta = computed(() => Number((home.value.live && home.value.live.plays_delta) || 0))

const bars = computed(() => {
  const list = home.value.bars || []
  const max = Math.max(1, ...list.map((b) => Number(b.plays || 0)))
  const many = list.length > 10
  return list.map((b) => ({
    date: b.date || '',
    today: !!b.today,
    plays: Number(b.plays || 0),
    h: Math.max(6, Math.round((Number(b.plays || 0) / max) * 96)),
    label: b.today ? '今天' : (many ? String(b.date || '').slice(3) : (b.label || ''))
  }))
})

const feed = computed(() => (home.value.activity || []).slice(0, 6))

const trend = computed(() => {
  const d = overview.value
  if (!d || !Array.isArray(d.series) || !d.series.length) return { pts: '', labels: [], area: '' }
  const series = d.series
  const val = (x) => (metric.value === 'users' ? Number(x.users || 0) : metric.value === 'hours' ? Number(x.secs || 0) / 3600 : Number(x.plays || 0))
  const vals = series.map(val)
  const max = Math.max(1, ...vals)
  const n = vals.length
  const stepX = n > 1 ? 100 / (n - 1) : 0
  const pts = vals.map((v, i) => `${(i * stepX).toFixed(2)},${(40 - (v / max) * 38).toFixed(2)}`).join(' ')
  const labels = series.map((x) => (d.bucket === 'hour' ? String(x.k || '').slice(11) + ':00' : String(x.k || '').slice(5)))
  const area = `0,40 ${pts} 100,40`
  return { pts, labels, area, max }
})

const heatMax = computed(() => Math.max(1, ...(heat.value.hours || []).map((h) => Number(h.plays || 0))))

const topItems = computed(() => top.value.slice(0, 12))
const latestItems = computed(() => latest.value.slice(0, 12))

const distRows = computed(() => {
  const pick = (k) => {
    const rows = Array.isArray(dist.value && dist.value[k]) ? dist.value[k] : []
    const list = rows.slice(0, 8)
    const max = Math.max(1, ...list.map((r) => Number(r.count || 0)))
    return list.map((r, i) => ({
      ...r,
      w: Math.max(3, Math.round(Number(r.count || 0) / max * 100)),
      color: COLORS[i % COLORS.length]
    }))
  }
  return { clients: pick('clients'), methods: pick('methods'), devices: pick('devices') }
})

function posterOfLive(s) {
  return s.poster || ''
}

function clock(sec) {
  const n = Number(sec) || 0
  const h = Math.floor(n / 3600)
  const m = Math.floor((n % 3600) / 60)
  const s = Math.floor(n % 60)
  const p = (x) => String(x).padStart(2, '0')
  return h > 0 ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`
}

async function loadHome() {
  const d = await fetchHome(which.value, days.value)
  if (!alive) return
  home.value = d || {}
}

async function loadLive() {
  const d = await fetchLiveSessions(which.value)
  if (!alive) return
  live.value = d
}

async function loadLibrary() {
  const d = await fetchDashboardLibrary(which.value)
  if (!alive) return
  library.value = d || {}
}

async function loadAll() {
  const [ov, di, he] = await Promise.all([
    fetchOverview(rangeParams()),
    fetchDistribution(rangeParams()),
    fetchHeatmap(rangeParams()),
    loadTop()
  ])
  if (!alive) return
  if (ov) overview.value = ov
  if (di) dist.value = di
  if (he) heat.value = he
}

async function loadTop() {
  const items = await fetchTopContent(rangeParams({ limit: 12, category: cat.value }))
  if (!alive) return
  top.value = items
}

async function loadLatest() {
  const items = await fetchLatest(which.value, 12)
  if (!alive) return
  latest.value = items
}

async function refreshAll() {
  refreshing.value = true
  try {
    await Promise.all([loadHome(), loadAll(), loadLibrary(), loadLive(), loadLatest()])
  } finally {
    setTimeout(() => { refreshing.value = false }, 400)
  }
}

async function loadSources() {
  const list = await fetchEmbySources()
  if (Array.isArray(list) && list.length) sources.value = list
  if (!hasSource2.value && Number(which.value) === 2) which.value = 1
}

function setSource(w) {
  const n = Number(w) === 2 ? 2 : 1
  if (n === Number(which.value)) return
  which.value = n
  ui.toast('已切换到 ' + sourceName.value, 'success')
  loadHome(); loadAll(); loadLibrary(); loadLive(); loadLatest()
}

function onRange(k) {
  if (range.value === k) return
  range.value = k
  if (k !== 'custom') loadAll()
}

function applyCustom() {
  if (!start.value || !end.value) { ui.toast('请选择起止时间', 'error'); return }
  applyStart.value = start.value.replace('T', ' ')
  applyEnd.value = end.value.replace('T', ' ')
  loadAll()
}

function exportDaily() {
  const h = home.value
  const lv = h.live || {}
  const lib = h.library || {}
  const us = h.users || {}
  const tk = h.tickets || {}
  const co = h.coins || {}
  const rows = [
    ['日期', dateTxt.value],
    ['数据来源', sourceName.value + '厅'],
    ['正在播放', lv.count || 0],
    ['今日并发峰值', lv.peak || 0],
    ['电影（部）', lib.movie || 0],
    ['剧集（部）', lib.series || 0],
    ['总集数（集）', lib.episode || 0],
    ['在库用户', us.total || 0],
    ['今日新增用户', us.new_today || 0],
    ['已绑定用户', us.bound || 0],
    ['24h 活跃', us.active_24h || 0],
    ['活跃率（%）', us.active_rate == null ? '' : us.active_rate],
    ['待处理工单', tk.pending || 0],
    ['超 24h 工单', tk.overdue || 0],
    ['茉莉币余额', co.balance || 0],
    ['今日发放', co.issued_today || 0],
    ['今日核销', co.used_today || 0]
  ]
  const csv = '\ufeff' + rows.map((r) => r.map((c) => '"' + String(c).replace(/"/g, '""') + '"').join(',')).join('\n')
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = 'dashboard-' + new Date().toISOString().slice(0, 10) + '.csv'
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(a.href), 2000)
  ui.toast('已导出今日日报', 'success')
}

watch(days, () => loadHome())
watch(metric, () => {})
watch(cat, () => loadTop())
watch(which, () => {})

onMounted(async () => {
  await loadSources()
  loadHome(); loadLive(); loadAll(); loadLatest()
  loading.value = false
  liveTimer = setInterval(() => { if (!document.hidden) loadLive() }, 10000)
  homeTimer = setInterval(() => { if (!document.hidden) loadHome() }, 30000)
  slowTimer = setInterval(() => { if (!document.hidden) { loadAll(); loadLibrary() } }, 120000)
  const t2 = new Date(Date.now() - 7 * 86400000)
  const toLocal = (d) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
  start.value = toLocal(t2)
  end.value = toLocal(new Date())
})

onUnmounted(() => {
  alive = false
  clearInterval(liveTimer)
  clearInterval(homeTimer)
  clearInterval(slowTimer)
})
</script>

<template>
  <div class="db">
    <PageHero :title="greet" :eyebrow="`DASHBOARD · ${dateTxt}`" :subtitle="heroStatus">
      <template #actions>
        <div v-if="hasSource2" class="src-seg">
          <button type="button" :class="{ on: which === 1 }" @click="setSource(1)">常规</button>
          <button type="button" :class="{ on: which === 2 }" @click="setSource(2)">追新</button>
        </div>
        <button type="button" class="hero-btn" @click="exportDaily"><i class="fa-solid fa-arrow-down" aria-hidden="true" /> 导出日报</button>
        <button type="button" class="hero-btn ic" title="刷新数据" aria-label="刷新" @click="refreshAll">
          <i class="fa-solid fa-rotate" :class="{ 'fa-spin': refreshing }" aria-hidden="true" />
        </button>
      </template>
    </PageHero>

    <!-- 首屏：NOW PLAYING + 媒体库 -->
    <div class="hero-grid">
      <section class="ep-card now">
        <div class="eyebrow"><span class="dot" />NOW PLAYING · {{ sourceName }}</div>
        <div class="now-row">
          <b class="big">{{ fmtInt(liveCount) }}</b>
          <span class="unit">路正在播放</span>
          <span class="ep-badge" :class="liveDelta < 0 ? 'ep-badge--danger' : 'ep-badge--ok'">
            较昨日 {{ liveDelta >= 0 ? '+' : '' }}{{ fmtInt(liveDelta) }}
          </span>
        </div>
        <div class="now-foot">
          <router-link to="/playreport" class="now-link ink">播放报表 <i class="fa-solid fa-arrow-right" aria-hidden="true" /></router-link>
          <router-link to="/history" class="now-link">实时监视</router-link>
          <span class="now-peak">
            今日峰值 <b>{{ fmtInt((home.live || {}).peak) }}</b> 路{{ (home.live || {}).peak_at ? ' · ' + home.live.peak_at : '' }}
          </span>
        </div>
      </section>

      <section class="ep-card lib">
        <div class="lib-head">
          <div class="eyebrow mut"><span class="dot" />MEDIA LIBRARY</div>
          <div class="lib-tags">
            <span class="ep-badge">{{ sourceName }}</span>
            <span class="ep-badge">{{ (home.instances || (home.library || {}).instances || 1) }} 个实例</span>
          </div>
        </div>
        <div class="lib-rows">
          <div class="lib-row"><span>电影</span><b>{{ fmtInt((home.library || {}).movie || library.movie || 0) }}<small>部</small></b></div>
          <div class="lib-row"><span>剧集</span><b>{{ fmtInt((home.library || {}).series || library.series || 0) }}<small>部</small></b></div>
          <div class="lib-row"><span>总集数</span><b class="gold">{{ fmtInt((home.library || {}).episode || library.episode || 0) }}<small>集</small></b></div>
        </div>
        <div class="lib-foot">
          <i class="fa-solid fa-circle" aria-hidden="true" />
          <span v-if="(home.library || {}).fresh_ok === false || library.ok === false">入库时间待同步</span>
          <span v-else>
            今日新增入库 {{ fmtInt((home.library || {}).new_today || 0) }} 部{{ (home.library || {}).latest_at ? ' · 最近入库 ' + home.library.latest_at : '' }}
          </span>
        </div>
      </section>
    </div>

    <!-- 四指标 -->
    <div class="kpis">
      <div class="ep-card kpi">
        <span class="kpi-l"><i class="fa-solid fa-users" aria-hidden="true" /> 在库用户</span>
        <div class="kpi-v"><b>{{ fmtInt((home.users || {}).total) }}</b><small>人</small></div>
        <span class="kpi-f">今日 +{{ fmtInt((home.users || {}).new_today || 0) }} · 已绑定 {{ fmtInt((home.users || {}).bound) }}</span>
      </div>
      <div class="ep-card kpi">
        <span class="kpi-l"><i class="fa-solid fa-play" aria-hidden="true" /> 24h 活跃</span>
        <div class="kpi-v"><b>{{ fmtInt((home.users || {}).active_24h) }}</b><small>人</small></div>
        <span class="kpi-f">
          活跃率 {{ (home.users || {}).active_rate == null ? '—' : home.users.active_rate }}%
          · {{ Number((home.users || {}).active_delta || 0) >= 0 ? '+' : '' }}{{ fmtInt((home.users || {}).active_delta || 0) }} 较昨日
        </span>
      </div>
      <div class="ep-card kpi">
        <span class="kpi-l"><i class="fa-solid fa-comment-dots" aria-hidden="true" /> 待处理工单</span>
        <div class="kpi-v"><b>{{ fmtInt((home.tickets || {}).pending) }}</b><small>单</small></div>
        <span class="kpi-f">{{ fmtInt((home.tickets || {}).overdue) }} 项加急 · 最早 {{ fmtInt((home.tickets || {}).earliest_hours || 0) }} 小时前</span>
      </div>
      <div class="ep-card kpi">
        <span class="kpi-l"><i class="fa-solid fa-wallet" aria-hidden="true" /> 茉莉币余额</span>
        <div class="kpi-v"><b>{{ fmtInt((home.coins || {}).balance) }}</b></div>
        <span class="kpi-f">今日发放 {{ fmtInt((home.coins || {}).issued_today || 0) }} · 核销 {{ fmtInt((home.coins || {}).used_today || 0) }}</span>
      </div>
    </div>

    <!-- 近 N 日播放 + 最近动态 -->
    <div class="two-col">
      <section class="ep-card panel">
        <div class="panel-hd">
          <div>
            <h2>近 {{ days }} 日播放</h2>
            <p>{{ sourceName }}厅 · 按开始播放次数统计</p>
          </div>
          <div class="seg">
            <button type="button" :class="{ on: days === 7 }" @click="days = 7">7 日</button>
            <button type="button" :class="{ on: days === 30 }" @click="days = 30">30 日</button>
          </div>
        </div>
        <div v-if="!bars.length" class="ep-empty">暂无播放记录</div>
        <template v-else>
          <div class="bars">
            <div v-for="(b, i) in bars" :key="i" class="bcol" :class="{ today: b.today }" :title="`${b.date} · ${b.plays} 次`">
              <span class="bval">{{ bars.length > 10 ? '' : fmtInt(b.plays) }}</span>
              <i :style="{ height: b.h + 'px' }" />
            </div>
          </div>
          <div class="blabels">
            <span v-for="(b, i) in bars" :key="i" :class="{ today: b.today }">{{ b.label }}</span>
          </div>
        </template>
      </section>

      <section class="ep-card panel">
        <div class="panel-hd">
          <div>
            <h2>最近动态</h2>
            <p>管理员操作与系统自动任务</p>
          </div>
          <router-link to="/history" class="more">全部 <i class="fa-solid fa-chevron-right" aria-hidden="true" /></router-link>
        </div>
        <div v-if="!feed.length" class="ep-empty">
          <i class="fa-solid fa-wave-square" aria-hidden="true" />
          <span>最近没有动态</span>
        </div>
        <div v-for="(it, i) in feed" :key="i" class="feed-item">
          <span class="f-ic" :class="it.tone || 'ink'"><i class="fa-solid" :class="FEED_ICON[it.icon] || 'fa-circle'" aria-hidden="true" /></span>
          <span class="f-txt"><b v-if="it.main">{{ it.main }}</b> {{ it.rest }}</span>
          <span class="f-time">{{ it.time }}</span>
        </div>
      </section>
    </div>

    <!-- 数据详情 -->
    <div class="sec-head">
      <h2>数据详情</h2>
      <div class="ranges">
        <button v-for="r in RANGES" :key="r.k" type="button" class="chip" :class="{ on: range === r.k }" @click="onRange(r.k)">{{ r.l }}</button>
      </div>
    </div>

    <section v-if="range === 'custom'" class="ep-card custom">
      <div class="custom-row">
        <div><label>开始时间</label><input v-model="start" class="ep-input" type="datetime-local" /></div>
        <div><label>结束时间</label><input v-model="end" class="ep-input" type="datetime-local" /></div>
        <button type="button" class="ep-btn ep-btn--primary" @click="applyCustom">应用</button>
      </div>
    </section>

    <div class="two-col wide">
      <section class="ep-card panel">
        <div class="panel-hd">
          <div>
            <h2>播放趋势</h2>
            <p>{{ (overview || {}).bucket === 'hour' ? '按小时聚合' : '按天聚合' }} · {{ (overview || {}).label || '—' }} · 来源 {{ sourceName }}</p>
          </div>
          <div class="seg">
            <button v-for="m in METRICS" :key="m.k" type="button" :class="{ on: metric === m.k }" @click="metric = m.k">{{ m.l }}</button>
          </div>
        </div>
        <div v-if="!trend.labels.length" class="ep-empty">暂无趋势数据</div>
        <template v-else>
          <div class="trend">
            <svg viewBox="0 0 100 40" preserveAspectRatio="none" aria-hidden="true">
              <polygon :points="`0,40 ${trend.pts} 100,40`" class="trend-area" />
              <polyline :points="trend.pts" class="trend-line" />
            </svg>
          </div>
          <div class="trend-axis">
            <span v-for="(l, i) in trend.labels" :key="i">{{ i % Math.max(1, Math.ceil(trend.labels.length / 8)) === 0 ? l : '' }}</span>
          </div>
        </template>
        <div class="kpi-mini">
          <div><span>播放次数</span><b>{{ fmtInt(((overview || {}).current || {}).plays) }}</b></div>
          <div><span>活跃用户</span><b>{{ fmtInt(((overview || {}).current || {}).users) }}</b></div>
          <div><span>观看时长</span><b>{{ fmtInt(Math.round(((overview || {}).current || {}).duration / 3600)) }} 小时</b></div>
          <div><span>人均时长</span><b>{{ (overview || {}).avg_minutes_per_user || '—' }} 分钟</b></div>
        </div>
      </section>

      <section class="ep-card panel">
        <div class="panel-hd">
          <div>
            <h2>正在播放</h2>
            <p>当前来源 <b class="ink">{{ sourceName }}</b></p>
          </div>
          <span class="ep-badge" :class="live.length ? 'ep-badge--ok' : ''">{{ live.length ? live.length + ' 路在线' : '空闲' }}</span>
        </div>
        <div v-if="!live.length" class="ep-empty">
          <i class="fa-solid fa-satellite" aria-hidden="true" />
          <span>当前无人观看</span>
        </div>
        <div v-for="(s, i) in live" :key="i" class="live-item">
          <img v-if="s.poster" class="live-thumb" :src="posterOfLive(s)" alt="" loading="lazy" />
          <div v-else class="live-thumb" />
          <div class="live-body">
            <div class="live-name">{{ s.title }}</div>
            <div class="live-meta">
              <b class="ink">{{ s.user }}</b>
              <span v-if="s.quality" class="ep-badge">{{ s.quality }}</span>
              <span v-if="s.method">{{ s.method }}</span>
              <span v-if="s.paused" class="ep-badge ep-badge--warn">已暂停</span>
            </div>
            <div class="live-prog"><i :style="{ width: Math.max(0, Math.min(100, s.percent || 0)) + '%' }" /></div>
            <div class="live-meta"><span>{{ clock(s.position) }} / {{ clock(s.duration) }}</span><span v-if="s.bitrate_mbps">{{ s.bitrate_mbps }} Mbps</span></div>
          </div>
        </div>
      </section>
    </div>

    <section class="ep-card panel mb">
      <div class="panel-hd">
        <div>
          <h2>24 小时活跃分布</h2>
          <p>按开始播放次数统计 · 峰值在 <b class="ink">{{ heat.peak_hour }}</b> 点</p>
        </div>
      </div>
      <div class="heat">
        <div
          v-for="h in heat.hours"
          :key="h.hour"
          class="heat-cell"
          :class="{ peak: h.plays >= heatMax && h.plays > 0 }"
          :style="{ height: Math.max(3, Math.round((h.plays / heatMax) * 100)) + '%', opacity: (0.35 + 0.65 * (h.plays / heatMax)).toFixed(2) }"
          :title="`${h.hour}:00 — ${fmtInt(h.plays)} 次播放 / ${fmtInt(h.users)} 人`"
        />
      </div>
      <div class="heat-axis">
        <span v-for="h in (heat.hours || [])" :key="h.hour">{{ h.hour % 3 === 0 ? h.hour : '' }}</span>
      </div>
    </section>

    <div class="three-col">
      <section v-for="grp in [
        { t: '客户端分布', rows: distRows.clients },
        { t: '播放方式', rows: distRows.methods },
        { t: '设备分布', rows: distRows.devices }
      ]" :key="grp.t" class="ep-card panel">
        <h3>{{ grp.t }}</h3>
        <div v-if="!grp.rows.length" class="ep-empty">暂无数据</div>
        <div v-for="(r, i) in grp.rows" :key="i" class="brow" :title="r.hint || ''">
          <div class="brow-hd">
            <span class="bname"><i :style="{ background: r.color }" />{{ shortText(r.name, 16) }}</span>
            <span class="bval"><b>{{ fmtInt(r.count) }}</b> · {{ r.pct }}%</span>
          </div>
          <div class="btrack"><i :style="{ width: r.w + '%', background: r.color }" /></div>
        </div>
      </section>
    </div>

    <section class="ep-card panel mb">
      <div class="panel-hd">
        <div>
          <h2>热门内容</h2>
          <p>每部作品只占一格 · 同剧多季 / 多版本已合并</p>
        </div>
        <div class="seg">
          <button v-for="c in CATS" :key="c.k" type="button" :class="{ on: cat === c.k }" @click="cat = c.k">{{ c.l }}</button>
        </div>
      </div>
      <div v-if="!topItems.length" class="ep-empty">
        <i class="fa-solid fa-film" aria-hidden="true" />
        <span>这段时间没有播放记录</span>
      </div>
      <div v-else class="posters">
        <div v-for="(it, i) in topItems" :key="i" class="poster" :title="it.name">
          <img v-if="it.poster" :src="it.poster" :alt="it.name" loading="lazy" />
          <span class="prank" :class="{ top: i < 3 }">{{ i + 1 }}</span>
          <span class="ptag">{{ it.kind === 'movie' ? '电影' : '剧集' }}</span>
          <div class="pcap">
            <div class="pname">{{ it.name }}</div>
            <div class="pmeta">
              {{ fmtInt(it.plays) }} 次 ·
              <template v-if="it.kind === 'movie'">均 {{ clock(it.avg_secs) }}</template>
              <template v-else>{{ fmtInt(it.episodes || 0) }} 集</template>
            </div>
          </div>
        </div>
      </div>
    </section>

    <section class="ep-card panel">
      <div class="panel-hd">
        <div>
          <h2>最近入库</h2>
          <p>同一部剧合并为一张 · 按最新入库排序</p>
        </div>
        <router-link to="/history" class="more">播放历史 <i class="fa-solid fa-arrow-right" aria-hidden="true" /></router-link>
      </div>
      <div v-if="!latestItems.length" class="ep-empty">
        <i class="fa-solid fa-box-archive" aria-hidden="true" />
        <span>暂无入库记录</span>
      </div>
      <div v-else class="posters">
        <div v-for="it in latestItems" :key="it.Id" class="poster" :title="it.Name">
          <img
            :src="`/api/proxy/smart_image?item_id=${encodeURIComponent(it.Id)}&type=Primary${which === 2 ? '&which=2' : ''}`"
            :alt="it.Name || ''"
            loading="lazy"
          />
          <span class="ptag">{{ it.Type === 'Series' ? '剧集' : '电影' }}</span>
          <span v-if="it.Type === 'Series' && it.EpisodeCount > 1" class="pnew">+{{ it.EpisodeCount }}</span>
          <div class="pcap">
            <div class="pname">{{ it.Name || '未知' }}</div>
            <div class="pmeta">
              <template v-if="it.Type === 'Series'">
                {{ [it.LatestLabel, it.SeasonCount > 1 ? it.SeasonCount + ' 季' : ''].filter(Boolean).join(' · ') }}
              </template>
              <template v-else>{{ it.Year || '电影' }}</template>
            </div>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.db { max-width: 1280px; color: var(--j-ink); }
.src-seg { display: inline-flex; gap: 2px; padding: 3px; border-radius: 999px; background: rgba(255, 255, 255, .16); }
.src-seg button { height: 28px; padding: 0 12px; border: 0; border-radius: 999px; background: transparent; color: rgba(255, 255, 255, .85); font-size: 12px; font-weight: 700; }
.src-seg button.on { background: var(--j-card); color: var(--j-ink); }
.hero-btn {
  display: inline-flex; align-items: center; gap: 6px; height: 34px; padding: 0 14px;
  border: 1px solid rgba(255, 255, 255, .28); border-radius: 999px; background: rgba(255, 255, 255, .12);
  color: #FBF7EE; font-size: 12.5px; font-weight: 700;
}
.hero-btn:hover { background: rgba(255, 255, 255, .22); }
.hero-btn.ic { width: 34px; padding: 0; justify-content: center; }

.hero-grid { display: grid; grid-template-columns: 1.35fr 1fr; gap: 12px; margin-bottom: 12px; }
.eyebrow { display: flex; align-items: center; gap: 6px; font-size: 10px; font-weight: 700; letter-spacing: .16em; color: rgba(255, 255, 255, .72); }
.eyebrow.mut { color: var(--j-ink-3); }
.eyebrow .dot { width: 6px; height: 6px; border-radius: 50%; background: var(--j-on-dot); }

.now {
  position: relative; overflow: hidden; padding: 18px 20px;
  border: 0; color: #FBF7EE;
  background: linear-gradient(135deg, var(--j-ink) 0%, var(--j-leaf-deep) 100%);
  box-shadow: 0 12px 30px -16px rgba(30, 42, 32, .6);
}
.now-row { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; margin-top: 10px; }
.now .big { font-size: 46px; font-weight: 800; line-height: 1; font-variant-numeric: tabular-nums; }
.now .unit { font-size: 12.5px; color: rgba(255, 255, 255, .78); }
.now-foot { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 16px; font-size: 11.5px; color: rgba(255, 255, 255, .7); }
.now-link { display: inline-flex; align-items: center; gap: 5px; height: 28px; padding: 0 12px; border-radius: 999px; border: 1px solid rgba(255, 255, 255, .3); font-size: 11.5px; font-weight: 700; color: #FBF7EE; }
.now-link.ink { background: var(--j-card); color: var(--j-ink); border-color: transparent; }
.now-peak { margin-left: auto; }
.now-peak b { color: #FBF7EE; font-size: 13px; }

.lib { padding: 16px 18px; }
.lib-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
.lib-tags { display: flex; gap: 6px; }
.lib-rows { display: flex; flex-direction: column; gap: 8px; }
.lib-row { display: flex; align-items: baseline; justify-content: space-between; padding-bottom: 8px; border-bottom: 1px solid var(--j-line-soft); font-size: 12.5px; color: var(--j-ink-3); }
.lib-row:last-child { border-bottom: 0; padding-bottom: 0; }
.lib-row b { font-size: 22px; font-weight: 800; color: var(--j-ink); font-variant-numeric: tabular-nums; }
.lib-row b.gold { color: var(--j-amber-deep); }
.lib-row small { margin-left: 3px; font-size: 11px; font-weight: 600; color: var(--j-ink-3); }
.lib-foot { display: flex; align-items: center; gap: 6px; margin-top: 12px; font-size: 11.5px; color: var(--j-ink-3); }
.lib-foot i { font-size: 6px; color: var(--j-leaf); }

.kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-bottom: 12px; }
.kpi { padding: 13px 14px; min-width: 0; }
.kpi-l { display: flex; align-items: center; gap: 5px; font-size: 12px; color: var(--j-ink-3); }
.kpi-l i { font-size: 11px; color: var(--j-leaf-deep); }
.kpi-v { display: flex; align-items: baseline; gap: 4px; margin-top: 6px; }
.kpi-v b { font-size: 24px; font-weight: 800; line-height: 1.05; font-variant-numeric: tabular-nums; }
.kpi-v small { font-size: 11.5px; color: var(--j-ink-3); }
.kpi-f { display: block; margin-top: 4px; font-size: 10.5px; color: var(--j-ink-4); line-height: 1.4; }

.two-col { display: grid; grid-template-columns: 1.5fr 1fr; gap: 12px; margin-bottom: 12px; }
.two-col.wide { grid-template-columns: 1.7fr 1fr; }
.panel { padding: 16px; min-width: 0; }
.panel.mb { margin-bottom: 12px; }
.panel-hd { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }
.panel-hd h2 { margin: 0; font-size: 14.5px; font-weight: 800; }
.panel-hd p { margin: 3px 0 0; font-size: 11.5px; color: var(--j-ink-3); }
.panel h3 { margin: 0 0 10px; font-size: 13px; font-weight: 800; }
.more { font-size: 11.5px; font-weight: 700; color: var(--j-ink-3); }
.more i { font-size: 9px; }
.ink { color: var(--j-ink); }

.seg { display: inline-flex; gap: 2px; padding: 3px; border: 1px solid var(--j-line); border-radius: 999px; background: var(--j-card-3); }
.seg button { height: 26px; padding: 0 10px; border: 0; border-radius: 999px; background: transparent; color: var(--j-ink-3); font-size: 11.5px; font-weight: 700; white-space: nowrap; }
.seg button.on { background: var(--j-on-bg); color: var(--j-on-fg); }

.bars { display: flex; align-items: flex-end; gap: 4px; height: 120px; }
.bcol { flex: 1 1 0; min-width: 0; display: flex; flex-direction: column; justify-content: flex-end; align-items: center; gap: 3px; height: 100%; }
.bcol i { display: block; width: 100%; max-width: 26px; border-radius: 4px 4px 0 0; background: var(--j-leaf); opacity: .82; }
.bcol.today i { background: var(--j-amber); opacity: 1; }
.bval { font-size: 9px; color: var(--j-ink-4); }
.blabels { display: flex; gap: 4px; margin-top: 5px; }
.blabels span { flex: 1 1 0; min-width: 0; text-align: center; font-size: 9.5px; color: var(--j-ink-4); white-space: nowrap; overflow: hidden; }
.blabels span.today { color: var(--j-amber-deep); font-weight: 700; }

.feed-item { display: flex; align-items: center; gap: 8px; padding: 7px 0; border-bottom: 1px solid var(--j-line-soft); font-size: 12px; }
.feed-item:last-child { border-bottom: 0; }
.f-ic { width: 24px; height: 24px; flex: 0 0 auto; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; font-size: 10.5px; background: var(--j-card-3); color: var(--j-ink-2); }
.f-ic.ok { background: var(--j-ok-soft); color: var(--j-ok); }
.f-ic.amber { background: var(--j-amber-soft); color: var(--j-amber-deep); }
.f-ic.info { background: var(--j-info-soft); color: var(--j-info); }
.f-txt { flex: 1 1 auto; min-width: 0; color: var(--j-ink-2); }
.f-time { flex: 0 0 auto; font-size: 10.5px; color: var(--j-ink-4); }

.sec-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin: 4px 0 10px; }
.sec-head h2 { margin: 0; font-size: 15px; font-weight: 800; }
.ranges { display: flex; gap: 5px; flex-wrap: wrap; }
.chip { height: 28px; padding: 0 12px; border: 1px solid var(--j-line); border-radius: 999px; background: var(--j-card-2); color: var(--j-ink-3); font-size: 11.5px; font-weight: 700; }
.chip.on { background: var(--j-on-bg); color: var(--j-on-fg); border-color: transparent; }

.custom { padding: 14px 16px; margin-bottom: 12px; }
.custom-row { display: grid; grid-template-columns: 1fr 1fr auto; gap: 10px; align-items: end; }
.custom label { display: block; margin-bottom: 5px; font-size: 12px; font-weight: 700; color: var(--j-ink-3); }

.trend { height: 190px; margin-top: 4px; }
.trend svg { width: 100%; height: 100%; display: block; }
.trend-line { fill: none; stroke: var(--j-leaf); stroke-width: 1.4; vector-effect: non-scaling-stroke; }
.trend-area { fill: var(--j-leaf); opacity: .16; }
.trend-axis { display: flex; gap: 4px; margin-top: 4px; }
.trend-axis span { flex: 1 1 0; min-width: 0; font-size: 9.5px; color: var(--j-ink-4); text-align: center; white-space: nowrap; overflow: hidden; }
.kpi-mini { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--j-line-soft); }
.kpi-mini span { display: block; font-size: 11px; color: var(--j-ink-3); }
.kpi-mini b { display: block; margin-top: 2px; font-size: 15px; font-weight: 800; font-variant-numeric: tabular-nums; }

.live-item { display: flex; gap: 10px; padding: 8px 0; border-bottom: 1px solid var(--j-line-soft); }
.live-item:last-child { border-bottom: 0; }
.live-thumb { width: 44px; height: 62px; flex: 0 0 auto; border-radius: 8px; object-fit: cover; background: var(--j-card-3); }
.live-body { flex: 1 1 auto; min-width: 0; }
.live-name { font-size: 12.5px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.live-meta { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 3px; font-size: 11px; color: var(--j-ink-3); }
.live-prog { height: 3px; margin-top: 5px; border-radius: 3px; background: var(--j-card-3); overflow: hidden; }
.live-prog i { display: block; height: 100%; border-radius: 3px; background: var(--j-leaf); }

.heat { display: flex; align-items: flex-end; gap: 3px; height: 96px; padding: 6px 6px 0; border-radius: 10px; background: var(--j-card-3); }
.heat-cell { flex: 1 1 0; min-width: 0; border-radius: 3px 3px 0 0; background: var(--j-leaf-deep); }
.heat-cell.peak { background: var(--j-amber-deep); }
.heat-axis { display: flex; gap: 3px; margin-top: 5px; }
.heat-axis span { flex: 1 1 0; min-width: 0; text-align: center; font-size: 9.5px; color: var(--j-ink-4); }

.three-col { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-bottom: 12px; }
.brow { margin-bottom: 9px; }
.brow-hd { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11.5px; }
.bname { display: inline-flex; align-items: center; gap: 5px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.bname i { width: 8px; height: 8px; border-radius: 2px; flex: 0 0 auto; }
.bval { flex: 0 0 auto; color: var(--j-ink-3); font-variant-numeric: tabular-nums; }
.bval b { color: var(--j-ink); }
.btrack { height: 5px; margin-top: 4px; border-radius: 3px; background: var(--j-card-3); overflow: hidden; }
.btrack i { display: block; height: 100%; border-radius: 3px; }

.posters { display: grid; grid-template-columns: repeat(auto-fill, minmax(124px, 1fr)); gap: 12px; }
.poster { position: relative; border-radius: 12px; overflow: hidden; background: var(--j-card-3); aspect-ratio: 2 / 3; }
.poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
.prank { position: absolute; top: 6px; left: 6px; min-width: 20px; height: 20px; padding: 0 5px; border-radius: 6px; display: inline-flex; align-items: center; justify-content: center; background: rgba(20, 26, 22, .68); color: #FBF7EE; font-size: 11px; font-weight: 800; }
.prank.top { background: var(--j-amber); color: #1B211B; }
.ptag { position: absolute; top: 6px; right: 6px; padding: 1px 6px; border-radius: 6px; background: rgba(20, 26, 22, .62); color: #FBF7EE; font-size: 9.5px; font-weight: 700; }
.pnew { position: absolute; top: 28px; right: 6px; padding: 1px 6px; border-radius: 6px; background: var(--j-ok); color: #FBF7EE; font-size: 9.5px; font-weight: 700; }
.pcap { position: absolute; left: 0; right: 0; bottom: 0; padding: 20px 8px 7px; background: linear-gradient(180deg, transparent, rgba(12, 16, 13, .86)); color: #FBF7EE; }
.pname { font-size: 11.5px; font-weight: 700; line-height: 1.3; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.pmeta { margin-top: 2px; font-size: 10px; color: rgba(255, 255, 255, .72); }

@media (max-width: 1100px) {
  .hero-grid, .two-col, .two-col.wide { grid-template-columns: 1fr; }
  .three-col { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 767px) {
  .kpis { gap: 8px; }
  .kpi-v b { font-size: 21px; }
  .now .big { font-size: 38px; }
  .three-col { grid-template-columns: 1fr; }
  .kpi-mini { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .custom-row { grid-template-columns: 1fr; }
  .posters { grid-template-columns: repeat(auto-fill, minmax(104px, 1fr)); gap: 8px; }
  .now-peak { margin-left: 0; width: 100%; }
}
</style>
