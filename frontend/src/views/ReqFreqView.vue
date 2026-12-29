<script setup>
/**
 * 请求频率（管理端）：/api/load/myfreq?range=&scope=all|mine
 * 全站 / 我的两种视角，展示 KPI、趋势、峰值分钟、播放器、请求类型、账号来源与异常请求。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import FreqChart from '../components/FreqChart.vue'
import { api } from '../api/client'

const RANGES = [
  { key: '1h', label: '1 小时' },
  { key: '6h', label: '6 小时' },
  { key: '24h', label: '24 小时' },
  { key: '7d', label: '7 天' }
]
const RANGE_LABEL = { '1h': '近 1 小时', '6h': '近 6 小时', '24h': '近 24 小时', '7d': '近 7 天' }

const range = ref('24h')
const scope = ref('all')
const loading = ref(true)
const refreshing = ref(false)
const error = ref('')
const data = ref(null)
const collector = ref({ running: true, last: '' })

let seq = 0
let timer = null

const mine = computed(() => scope.value === 'mine')
const kpi = computed(() => (data.value && data.value.kpi) || {})
const win = computed(() => (data.value && data.value.window) || {})
const clients = computed(() => (data.value && data.value.clients) || [])
const classes = computed(() => {
  const list = (data.value && data.value.classes) || []
  const max = Math.max(1, ...list.map((x) => Number(x.reqs) || 0))
  return list.map((x) => ({ ...x, width: Math.max(2, (Number(x.reqs) || 0) * 100 / max) }))
})
const accounts = computed(() => (data.value && data.value.accounts) || [])
const topMinutes = computed(() => (data.value && data.value.top_minutes) || [])
const events = computed(() => (data.value && data.value.events) || [])

const series = computed(() => {
  const se = (data.value && data.value.series) || {}
  const arr = [
    { name: mine.value ? '我的请求' : '全站请求', data: se.me || [], color: 'var(--j-leaf)', fill: true }
  ]
  if (se.slow && se.slow.some((v) => Number(v) > 0)) arr.push({ name: '慢请求', data: se.slow, color: 'var(--j-danger)', fill: false, dash: '4 2' })
  return arr
})
const chartLabels = computed(() => (data.value && data.value.series && data.value.series.labels) || [])

const errorReal = computed(() => {
  const k = kpi.value
  return (k.err_real == null ? k.err : k.err_real) || 0
})
const peakText = computed(() => {
  const k = kpi.value
  if (!k.peak_at) return '—'
  let s = '出现于 ' + k.peak_at
  const players = k.peak_players || []
  if (players.length) {
    const p0 = players[0]
    const nm = (p0.ua || '未记录播放器') + (p0.ver ? ' ' + p0.ver : '')
    s += ' · 主要播放器：' + nm + '（' + fmt(p0.cnt) + ' 次，' + p0.share + '%）'
  }
  return s
})
const avgLevel = computed(() => {
  const v = Number(kpi.value.avg || 0)
  return v >= 120 ? 'is-bad' : v >= 60 ? 'is-warn' : ''
})
const peakLevel = computed(() => {
  const v = Number(kpi.value.peak || 0)
  return v >= 300 ? 'is-bad' : v >= 150 ? 'is-warn' : ''
})

function fmt(n) {
  if (n === null || n === undefined || n === '') return '—'
  return Number(n).toLocaleString('zh-CN')
}
function shortPath(p) {
  let s = String(p || '').replace(/^[A-Z]+ https?:\/\/[^/\s]+/, '').replace(/^https?:\/\/[^/\s]+/, '')
  return s.length > 64 ? s.slice(0, 64) + '…' : s
}
function playerText(list) {
  const arr = list || []
  if (!arr.length) return '—'
  return arr.slice(0, 3).map((p) => (p.ua || '未知') + (p.ver ? ' ' + p.ver : '') + (mine.value ? '' : ' ×' + fmt(p.cnt))).join(' · ')
}
function acctText(list) {
  return (list || []).slice(0, 2).map((a) => (a.name || '—') + ' ×' + fmt(a.cnt)).join(' · ')
}
function clsText(list) {
  return (list || []).slice(0, 3).map((c) => (c.name || '—') + ' ' + fmt(c.cnt)).join(' · ')
}
function acctTag(kind) {
  if (kind === 'sys') return { t: '系统', c: 'is-sys' }
  if (kind === 'ip') return { t: '未归因', c: 'is-ip' }
  if (kind === 'acct') return { t: '账号', c: 'is-acct' }
  return null
}

async function loadCollector() {
  try {
    const d = await api.get('/api/load/collector_status', { skipAuthEvent: true })
    const info = (d && d.data) || {}
    collector.value = { running: d && d.status === 'success' ? !!info.running : true, last: info.last_req || info.last_http || info.last_node || '' }
  } catch (e) { /* 状态检测失败不阻塞主内容 */ }
}

async function load(silent = false) {
  const my = ++seq
  if (!silent) { if (data.value) refreshing.value = true; else loading.value = true }
  error.value = ''
  try {
    const d = await api.get('/api/load/myfreq', { params: { range: range.value, scope: scope.value } })
    if (my !== seq) return
    if (!d || d.status !== 'success') throw new Error((d && d.message) || '接口异常')
    data.value = d.data || {}
  } catch (e) {
    if (my !== seq) return
    error.value = (e && e.message) || '加载失败'
  } finally {
    if (my === seq) { loading.value = false; refreshing.value = false }
  }
}

function setRange(r) { if (range.value !== r) { range.value = r; load() } }
function setScope(s) { if (scope.value !== s) { scope.value = s; load() } }
function refresh() { loadCollector(); load() }

let lastActive = Date.now()
function onVisibility() {
  if (document.hidden) return
  if (Date.now() - lastActive > 30000) load(true)
  lastActive = Date.now()
}

onMounted(() => {
  loadCollector()
  load()
  timer = setInterval(() => { if (!document.hidden) load(true) }, 60000)
  document.addEventListener('visibilitychange', onVisibility)
})
onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
  document.removeEventListener('visibilitychange', onVisibility)
})
</script>

<template>
  <div class="rf-page">
    <PageHero title="请求频率" :subtitle="`播放器实际打到服务器的 HTTP 请求 · ${mine ? '我的请求' : '全站'} · ${RANGE_LABEL[range]}`" eyebrow="REQUEST FREQUENCY">
      <template #below>
        <div class="hero-segs">
          <div class="ep-seg seg-dark" role="tablist" aria-label="查看范围">
            <button type="button" :class="{ 'is-active': scope === 'all' }" @click="setScope('all')">全站</button>
            <button type="button" :class="{ 'is-active': scope === 'mine' }" @click="setScope('mine')">我的</button>
          </div>
          <div class="ep-seg seg-dark" role="tablist" aria-label="时间范围">
            <button v-for="r in RANGES" :key="r.key" type="button" :class="{ 'is-active': range === r.key }" @click="setRange(r.key)">{{ r.label }}</button>
          </div>
        </div>
      </template>
      <template #actions>
        <button type="button" class="ep-btn ep-btn--sm hero-btn" :disabled="loading || refreshing" @click="refresh">
          <i class="fa-solid fa-rotate" :class="{ 'fa-spin': loading || refreshing }" aria-hidden="true" /> 刷新
        </button>
      </template>
    </PageHero>

    <div v-if="!collector.running" class="banner">
      <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
      <span>访问日志采集器未在运行，请求频率与负载排查暂无新数据。最近一次上报：{{ collector.last || '从未上报' }}。</span>
    </div>

    <div v-if="error" class="error-box ep-card">
      <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
      <span>{{ error }}</span>
      <button type="button" class="ep-btn ep-btn--sm" @click="load()">重试</button>
    </div>

    <section class="kpis" aria-label="关键指标">
      <article class="ep-card kpi">
        <div class="kpi-l">总请求数</div>
        <div class="kpi-v ep-num">{{ loading ? '—' : fmt(kpi.reqs) }}</div>
        <div class="kpi-s">区间内请求合计</div>
      </article>
      <article class="ep-card kpi">
        <div class="kpi-l">活跃分钟</div>
        <div class="kpi-v ep-num">{{ loading ? '—' : fmt(kpi.amin) }}</div>
        <div class="kpi-s">共 {{ win.minutes || 0 }} 分钟</div>
      </article>
      <article class="ep-card kpi">
        <div class="kpi-l">平均（平时）</div>
        <div class="kpi-v ep-num" :class="avgLevel">{{ loading ? '—' : (kpi.avg == null ? '—' : kpi.avg) }}<small> 次/分</small></div>
        <div class="kpi-s">总请求 ÷ 活跃分钟</div>
      </article>
      <article class="ep-card kpi">
        <div class="kpi-l">峰值（高峰）</div>
        <div class="kpi-v ep-num" :class="peakLevel">{{ loading ? '—' : fmt(kpi.peak) }}<small> 次/分</small></div>
        <div class="kpi-s kpi-s--clamp">{{ loading ? '—' : peakText }}</div>
      </article>
      <article class="ep-card kpi">
        <div class="kpi-l">播放器 / 类型</div>
        <div class="kpi-v ep-num">{{ loading ? '—' : (kpi.uas != null ? kpi.uas : clients.length) }}<small> 种 / </small>{{ loading ? '—' : (kpi.types != null ? kpi.types : classes.length) }}<small> 类</small></div>
        <div class="kpi-s">慢请求 {{ fmt(kpi.slow) }} · 5xx {{ fmt(errorReal) }}</div>
      </article>
      <article class="ep-card kpi">
        <div class="kpi-l">峰值时刻</div>
        <div class="kpi-v kpi-v--sm ep-num">{{ loading ? '—' : (kpi.peak_at || '—') }}</div>
        <div class="kpi-s">最后上报：{{ (win && win.to) || '—' }}</div>
      </article>
    </section>

    <section class="ep-card sec">
      <div class="sec-hd">
        <div>
          <div class="sec-t">请求密度趋势</div>
          <div class="sec-s">按分钟聚合 · 峰值 {{ fmt(kpi.peak) }} 次/分</div>
        </div>
      </div>
      <div v-if="loading" class="ep-skeleton chart-sk" />
      <FreqChart v-else :labels="chartLabels" :series="series" :height="250" />
    </section>

    <div class="grid2">
      <section class="ep-card sec">
        <div class="sec-hd">
          <div>
            <div class="sec-t">{{ mine ? '我的播放器' : '播放器请求排行' }}</div>
            <div class="sec-s">按 UserAgent 归组 · 单分钟峰值 ≥30 标「高」、≥60 标「爆」</div>
          </div>
        </div>
        <div class="ep-table-wrap">
          <table class="ep-table">
            <thead>
              <tr><th>播放器 / 版本</th><th class="is-num">请求</th><th class="is-num">占比</th><th class="is-num">峰值次/分</th></tr>
            </thead>
            <tbody>
              <tr v-if="!loading && !clients.length"><td colspan="4" class="empty">暂无数据</td></tr>
              <tr v-for="(c, i) in clients" :key="i">
                <td><span class="ua">{{ c.ua || c.name || '未知' }}</span><span v-if="c.ver" class="ver">{{ c.ver }}</span></td>
                <td class="is-num">{{ fmt(c.reqs) }}</td>
                <td class="is-num">{{ c.share }}%</td>
                <td class="is-num">
                  {{ fmt(c.peak) }}
                  <span v-if="Number(c.peak) >= 60" class="ep-badge ep-badge--danger">爆</span>
                  <span v-else-if="Number(c.peak) >= 30" class="ep-badge ep-badge--warn">高</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section class="ep-card sec">
        <div class="sec-hd">
          <div>
            <div class="sec-t">{{ mine ? '我的请求类型' : '请求类型分布' }}</div>
            <div class="sec-s">拉流 / 进度上报 / 封面 / 条目</div>
          </div>
        </div>
        <div v-if="loading" class="ep-skeleton bars-sk" />
        <div v-else-if="!classes.length" class="ep-empty"><i class="fa-solid fa-chart-simple" aria-hidden="true" />暂无数据</div>
        <div v-else class="bars">
          <div v-for="c in classes" :key="c.name" class="bar-row">
            <span class="bar-n" :title="c.name">{{ c.name }}</span>
            <span class="bar-t"><i class="bar-f" :style="{ width: c.width + '%' }" /></span>
            <span class="bar-v ep-num"><b>{{ fmt(c.reqs) }}</b><small>{{ c.share }}%</small></span>
          </div>
        </div>
      </section>
    </div>

    <div class="grid2">
      <section class="ep-card sec">
        <div class="sec-hd">
          <div>
            <div class="sec-t">{{ mine ? '我的来源' : '账号请求排行' }}</div>
            <div class="sec-s">这些请求是谁发出来的（系统自身与未归因来源也会上榜）</div>
          </div>
        </div>
        <div class="ep-table-wrap">
          <table class="ep-table">
            <thead>
              <tr><th>账号 / 来源</th><th class="is-num">请求</th><th class="is-num">占比</th><th class="is-num">峰值次/分</th></tr>
            </thead>
            <tbody>
              <tr v-if="!loading && !accounts.length"><td colspan="4" class="empty">暂无数据</td></tr>
              <tr v-for="(a, i) in accounts" :key="i">
                <td>
                  <span v-if="acctTag(a.kind)" class="rf-tag" :class="acctTag(a.kind).c">{{ acctTag(a.kind).t }}</span>
                  <b>{{ a.name || '—' }}</b>
                  <span v-if="a.kind === 'acct' && a.ua" class="sub-inline">{{ a.ua }}<template v-if="a.ver"> {{ a.ver }}</template></span>
                  <div class="sub">主请求：{{ a.top_cls || '—' }} · {{ fmt(a.amin) }} 个活跃分钟</div>
                </td>
                <td class="is-num">{{ fmt(a.reqs) }}</td>
                <td class="is-num">{{ a.share }}%</td>
                <td class="is-num">{{ fmt(a.peak) }}<span v-if="a.peak_at" class="sub">{{ String(a.peak_at).slice(5) }}</span></td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section class="ep-card sec">
        <div class="sec-hd">
          <div>
            <div class="sec-t">峰值 TOP 10</div>
            <div class="sec-s">{{ mine ? '按分钟统计 · 这一分钟用了什么播放器' : '按分钟统计 · 这一分钟是谁、什么播放器' }}</div>
          </div>
        </div>
        <div class="ep-table-wrap">
          <table class="ep-table">
            <thead>
              <tr><th>#</th><th>时间</th><th class="is-num">次/分</th><th>{{ mine ? '播放器' : '谁 · 什么播放器' }}</th></tr>
            </thead>
            <tbody>
              <tr v-if="!loading && !topMinutes.length"><td colspan="4" class="empty">区间内没有请求</td></tr>
              <tr v-for="(x, i) in topMinutes" :key="i" :class="{ 'is-top1': i === 0 }">
                <td class="rank">{{ i + 1 }}</td>
                <td class="nowrap ep-num">{{ String(x.minute || x.t || '').slice(5) }}</td>
                <td class="is-num">{{ fmt(x.cnt != null ? x.cnt : x.c) }}</td>
                <td class="who-cell">
                  <div>{{ playerText(x.players) }}</div>
                  <div v-if="!mine && x.accounts && x.accounts.length" class="sub">谁：{{ acctText(x.accounts) }}</div>
                  <div v-if="x.classes && x.classes.length" class="sub">{{ clsText(x.classes) }}</div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>

    <section class="ep-card sec">
      <div class="sec-hd">
        <div>
          <div class="sec-t">最近异常请求</div>
          <div class="sec-s">{{ mine ? '5xx 与 >3s · 什么时候 / 什么播放器' : '5xx 与 >3s · 什么时候 / 谁 / 什么播放器' }}</div>
        </div>
      </div>
      <div class="ep-table-wrap">
        <table class="ep-table">
          <thead>
            <tr>
              <th>时间</th>
              <th v-if="!mine">谁</th>
              <th>播放器 · 版本</th>
              <th class="is-num">耗时（ms）</th>
              <th class="is-num">状态码</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!loading && !events.length"><td :colspan="mine ? 4 : 5" class="empty">区间内没有异常请求</td></tr>
            <tr v-for="(e, i) in events" :key="i" :class="{ 'is-noise': e.noise }">
              <td class="nowrap ep-num muted">{{ String(e.ts || '').slice(5, 16) }}</td>
              <td v-if="!mine" :title="e.note || ''">
                {{ e.name || e.actor || '—' }}
                <span v-if="e.cls" class="sub">{{ e.cls }}</span>
              </td>
              <td>
                <span class="ua">{{ e.ua || '—' }}</span>
                <span v-if="e.ver" class="ver">{{ e.ver }}</span>
                <span v-if="e.cls" class="sub">{{ e.cls }}<template v-if="e.note"> · {{ e.note }}</template></span>
                <span v-if="e.path" class="sub break" :title="e.path">{{ shortPath(e.path) }}</span>
              </td>
              <td class="is-num" :class="e.ms >= 10000 ? 'is-bad' : e.ms >= 3000 ? 'is-warn' : ''">{{ fmt(e.ms) }}</td>
              <td class="is-num" :class="e.code >= 500 ? 'is-bad' : e.code >= 400 ? 'is-warn' : 'muted'">{{ e.code }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <p class="note">
      {{ (data && data.note) || '数据来自 Emby 访问日志 embyserver.txt，采集器每 10 秒增量聚合一次，仅保存「分钟 + 播放器 + 请求类型」的计数，不保留原始日志。' }}
    </p>
  </div>
</template>

<style scoped>
.rf-page { max-width: 1180px; margin: 0 auto; color: var(--j-ink); }
.hero-segs { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.seg-dark { border-color: rgba(255, 255, 255, .16); background: rgba(255, 255, 255, .08); }
.seg-dark button { color: rgba(251, 247, 238, .78); }
.seg-dark button.is-active { background: #FBF7EE; color: #1B211B; box-shadow: none; }
.hero-btn { border-color: rgba(255, 255, 255, .22); background: rgba(255, 255, 255, .1); color: #FBF7EE; }

.banner {
  display: flex; align-items: flex-start; gap: 8px; margin-bottom: 12px; padding: 10px 14px;
  border-radius: 14px; border: 1px solid var(--j-warn-line); background: var(--j-warn-soft); color: var(--j-warn);
  font-size: 12px; font-weight: 600; line-height: 1.55;
}
.error-box { display: flex; align-items: center; gap: 10px; margin-bottom: 12px; padding: 12px 14px; border-color: var(--j-danger-line); background: var(--j-danger-soft); color: var(--j-danger); font-size: 12.5px; font-weight: 600; }
.error-box span { flex: 1 1 auto; }

.kpis { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.kpi { padding: 13px 14px 11px; min-width: 0; }
.kpi-l { font-size: 12px; color: var(--j-ink-2); }
.kpi-v { margin-top: 4px; font-size: 23px; font-weight: 750; line-height: 1.15; letter-spacing: -.4px; }
.kpi-v small { font-size: 11px; font-weight: 700; color: var(--j-ink-3); letter-spacing: 0; }
.kpi-v--sm { font-size: 16px; padding-top: 4px; }
.kpi-s { margin-top: 5px; font-size: 11px; line-height: 1.5; color: var(--j-ink-3); }
.kpi-s--clamp { display: -webkit-box; overflow: hidden; -webkit-box-orient: vertical; -webkit-line-clamp: 3; line-clamp: 3; }
.is-bad { color: var(--j-danger); }
.is-warn { color: var(--j-warn); }

.sec { margin-top: 12px; overflow: hidden; }
.sec-hd { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; padding: 14px 16px 6px; flex-wrap: wrap; }
.sec-t { font-size: 13.5px; font-weight: 800; color: var(--j-ink); }
.sec-s { margin-top: 2px; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.5; }
.chart-sk { height: 250px; margin: 10px 16px 16px; }
.bars-sk { height: 170px; margin: 10px 16px 16px; }
.grid2 { display: grid; grid-template-columns: 1fr; gap: 0 14px; }

.ep-table-wrap { padding: 0 6px 8px; }
.ep-table { min-width: 480px; }
.ep-table th { padding: 9px 8px; }
.ep-table td { padding: 10px 8px; }
.ep-table td.empty { padding: 26px 10px; text-align: center; color: var(--j-ink-3); }
.ua { font-weight: 700; color: var(--j-ink); }
.ver { margin-left: 5px; padding: 1px 6px; border-radius: 999px; background: var(--j-card-3); color: var(--j-ink-3); font-size: 10.5px; font-weight: 700; }
.sub { display: block; margin-top: 2px; font-size: 11px; line-height: 1.5; color: var(--j-ink-3); font-weight: 500; }
.sub-inline { margin-left: 5px; font-size: 11px; color: var(--j-ink-3); }
.break { word-break: break-all; }
.nowrap { white-space: nowrap; }
.muted { color: var(--j-ink-3); }
tr.is-noise { opacity: .55; }
tr.is-top1 td { background: var(--j-leaf-soft); }
.rank { width: 34px; color: var(--j-ink-3); font-weight: 800; }
.who-cell { min-width: 170px; white-space: normal; }
.rf-tag { display: inline-block; margin-right: 4px; padding: 0 5px; border-radius: 5px; font-size: 10px; font-weight: 700; line-height: 1.7; vertical-align: 1px; }
.rf-tag.is-sys { background: var(--j-warn-soft); color: var(--j-warn); }
.rf-tag.is-ip { background: var(--j-card-3); color: var(--j-ink-2); }
.rf-tag.is-acct { background: var(--j-leaf-soft); color: var(--j-leaf-deep); }

.bars { display: flex; flex-direction: column; gap: 10px; padding: 8px 16px 16px; }
.bar-row { display: grid; grid-template-columns: 78px 1fr auto; align-items: center; gap: 10px; }
.bar-n { overflow: hidden; font-size: 12px; font-weight: 700; color: var(--j-ink-2); text-overflow: ellipsis; white-space: nowrap; }
.bar-t { height: 8px; border-radius: 999px; background: var(--j-card-3); overflow: hidden; }
.bar-f { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--j-leaf-deep), var(--j-leaf)); }
.bar-v { display: inline-flex; align-items: baseline; gap: 5px; font-size: 12px; white-space: nowrap; }
.bar-v small { font-size: 10.5px; color: var(--j-ink-3); }

.note { margin-top: 14px; padding: 0 2px; font-size: 11.5px; line-height: 1.75; color: var(--j-ink-3); }

@media (min-width: 768px) {
  .kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
  .grid2 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (min-width: 1100px) {
  .kpis { grid-template-columns: repeat(6, minmax(0, 1fr)); }
  .kpi-v { font-size: 21px; }
}
</style>
