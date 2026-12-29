<script setup>
/**
 * 请求频率（个人视角）：数据来自 /api/load/myfreq?range=
 * 与原 /myfreq 页面同口径：每分钟请求量、播放器分布、请求类型、峰值分钟、异常记录。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import * as api from '../api'
import FreqChart from '../components/FreqChart.vue'

const RANGES = [
  { key: '1h', label: '1 小时' },
  { key: '6h', label: '6 小时' },
  { key: '24h', label: '24 小时' },
  { key: '7d', label: '7 天' }
]

const range = ref('24h')
const loading = ref(true)
const error = ref('')
const data = ref(null)

let seq = 0
let timer = null

const kpi = computed(() => (data.value && data.value.kpi) || {})
const win = computed(() => (data.value && data.value.window) || {})
const me = computed(() => (data.value && data.value.me) || {})

const errorReal = computed(() => {
  const k = kpi.value
  return (k.err_real == null ? k.err : k.err_real) || 0
})

const slowClass = computed(() => (kpi.value.slow > 20 ? 'is-bad' : kpi.value.slow > 0 ? 'is-warn' : ''))

const peakText = computed(() => {
  const k = kpi.value
  if (!k.peak_at) return '—'
  let s = '出现于 ' + k.peak_at
  const players = k.peak_players || []
  if (players.length) {
    const p0 = players[0]
    const nm = (p0.ua || '未记录播放器') + (p0.ver ? ' ' + p0.ver : '')
    s += ' · 主要播放器：' + nm + '（' + fmt(p0.cnt) + ' 次，' + p0.share + '%）'
    if (players.length > 1) s += ' 等 ' + players.length + ' 个'
  }
  return s
})

const slowSub = computed(() => {
  const k = kpi.value
  const bits = []
  if (k.slow) bits.push('最慢 ' + ((k.ms_max || 0) / 1000).toFixed(1) + 's')
  if (errorReal.value) bits.push(errorReal.value + ' 次真 5xx')
  return bits.length ? bits.join(' · ') : '没有慢请求，也没有服务端错误'
})

const chartLabels = computed(() => (data.value && data.value.series && data.value.series.labels) || [])
const chartSeries = computed(() => {
  const se = (data.value && data.value.series) || {}
  return [
    { name: '我的请求', data: se.me || [], color: 'var(--j-leaf)', fill: true },
    { name: '慢请求', data: se.slow || [], color: 'var(--j-danger)', fill: false, dash: '4 3' }
  ]
})

const classes = computed(() => {
  const list = (data.value && data.value.classes) || []
  const max = Math.max(1, ...list.map((x) => Number(x.reqs) || 0))
  return list.map((x) => ({ ...x, width: Math.max(2, (Number(x.reqs) || 0) * 100 / max) }))
})

const topMinutes = computed(() => (data.value && data.value.top_minutes) || [])
const clients = computed(() => (data.value && data.value.clients) || [])
const events = computed(() => (data.value && data.value.events) || [])

const winLabel = computed(() => '近 ' + (RANGES.find((r) => r.key === range.value)?.label || range.value))

function fmt(n) {
  if (n === null || n === undefined || n === '') return '—'
  return Number(n).toLocaleString('zh-CN')
}
function shortPath(p) {
  let s = String(p || '').replace(/^[A-Z]+ https?:\/\/[^/\s]+/, '')
  s = s.replace(/^https?:\/\/[^/\s]+/, '')
  if (s.length > 64) s = s.slice(0, 64) + '…'
  return s
}
function evtTs(ts) {
  const s = String(ts || '')
  if (s.length >= 19) return s.slice(5, 19).replace('T', ' ')
  if (s.length >= 16) return s.slice(5, 16).replace('T', ' ')
  return s
}
function playerText(list) {
  const arr = list || []
  if (!arr.length) return ''
  const p0 = arr[0]
  const nm0 = (p0.ua || '未记录播放器') + (p0.ver ? ' ' + p0.ver : '')
  return nm0 + ' · ' + fmt(p0.cnt) + ' 次（' + p0.share + '%）'
}

async function load() {
  const mySeq = ++seq
  loading.value = !data.value
  error.value = ''
  try {
    const d = await api.fetchMyFreq(range.value)
    if (mySeq !== seq) return
    if (!d || d.status !== 'success') {
      throw new Error((d && d.message) || '接口异常')
    }
    data.value = d.data || {}
  } catch (e) {
    if (mySeq !== seq) return
    error.value = (e && e.message) || '加载失败'
  } finally {
    if (mySeq === seq) loading.value = false
  }
}

function setRange(r) {
  if (range.value === r) return
  range.value = r
  load()
}

let lastActive = 0
function onVisibility() {
  if (document.hidden) return
  if (Date.now() - lastActive > 30000) load()
  lastActive = Date.now()
}

onMounted(() => {
  load()
  lastActive = Date.now()
  timer = setInterval(() => {
    if (!document.hidden) load()
  }, 60000)
  document.addEventListener('visibilitychange', onVisibility)
})

onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
  document.removeEventListener('visibilitychange', onVisibility)
})
</script>

<template>
  <div class="freq-page">
    <header class="page-head">
      <div class="head-main">
        <p class="eyebrow"><span class="eyebrow-dot" /> REQUEST FREQUENCY</p>
        <h1>请求频率</h1>
        <p class="head-sub">
          {{ winLabel }}<template v-if="me.name"> · {{ me.name }}</template>
          <template v-if="win.from"> · {{ win.from }} ~ {{ win.to }}</template>
        </p>
      </div>
      <div class="ep-seg" role="tablist" aria-label="时间范围">
        <button
          v-for="r in RANGES"
          :key="r.key"
          type="button"
          role="tab"
          :aria-selected="range === r.key"
          :class="{ 'is-active': range === r.key }"
          @click="setRange(r.key)"
        >
          {{ r.label }}
        </button>
      </div>
    </header>

    <div v-if="error" class="error-box ep-card">
      <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
      <span>{{ error }}</span>
      <button type="button" class="ep-btn ep-btn--sm" @click="load()">重试</button>
    </div>

    <!-- KPI -->
    <section class="kpis" aria-label="关键指标">
      <article class="ep-card kpi">
        <div class="kpi-l">总请求数</div>
        <div class="kpi-v ep-num">{{ loading ? '—' : fmt(kpi.reqs) }}</div>
        <div class="kpi-s">{{ me.resolved ? '从 ' + (win.from || '').slice(5) + ' 起累计' : '这段时间没有我的请求记录' }}</div>
      </article>
      <article class="ep-card kpi">
        <div class="kpi-l">平均每分钟</div>
        <div class="kpi-v ep-num">{{ loading ? '—' : (kpi.avg == null ? '—' : kpi.avg) }}</div>
        <div class="kpi-s">有请求 {{ kpi.amin || 0 }} 分钟 / 共 {{ win.minutes || 0 }} 分钟</div>
      </article>
      <article class="ep-card kpi">
        <div class="kpi-l">单分钟峰值</div>
        <div class="kpi-v ep-num">{{ loading ? '—' : fmt(kpi.peak) }}</div>
        <div class="kpi-s kpi-s--clamp">{{ loading ? '—' : peakText }}</div>
      </article>
      <article class="ep-card kpi">
        <div class="kpi-l">慢请求（&gt;3s）</div>
        <div class="kpi-v ep-num" :class="slowClass">{{ loading ? '—' : fmt(kpi.slow) }}</div>
        <div class="kpi-s" :class="{ 'is-bad': errorReal > 0 }">{{ loading ? '—' : slowSub }}</div>
      </article>
    </section>

    <!-- 每分钟请求量 -->
    <section class="ep-card sec">
      <div class="sec-hd">
        <div>
          <div class="sec-t">每分钟请求量</div>
          <div class="sec-s">播放器会周期性上报进度，播放中曲线抬高是正常的</div>
        </div>
        <div class="legend">
          <span class="lg"><i class="lg-line is-main" /> 我的请求</span>
          <span class="lg"><i class="lg-line is-slow" /> 慢请求</span>
        </div>
      </div>
      <div v-if="loading" class="ep-skeleton chart-sk" />
      <FreqChart v-else :labels="chartLabels" :series="chartSeries" :height="250" />
    </section>

    <div class="grid2">
      <!-- 播放器 -->
      <section class="ep-card sec">
        <div class="sec-hd">
          <div>
            <div class="sec-t">我的播放器</div>
            <div class="sec-s">名称与版本来自请求头</div>
          </div>
        </div>
        <div class="ep-table-wrap">
          <table class="ep-table">
            <thead>
              <tr>
                <th>播放器 / 版本</th>
                <th class="is-num">请求总数</th>
                <th class="is-num">请求占比</th>
                <th class="is-num">单分钟峰值（次/分）</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="!loading && !clients.length"><td colspan="4" class="empty">这段时间没有我的请求</td></tr>
              <tr v-for="(c, i) in clients" :key="i">
                <td>
                  <span class="ua">{{ c.ua }}</span>
                  <span v-if="c.ver" class="ver">{{ c.ver }}</span>
                </td>
                <td class="is-num">{{ fmt(c.reqs) }}</td>
                <td class="is-num">{{ c.share }}%</td>
                <td class="is-num">{{ fmt(c.peak) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- 请求类型 -->
      <section class="ep-card sec">
        <div class="sec-hd">
          <div>
            <div class="sec-t">我的请求类型</div>
            <div class="sec-s">进度上报占比高不代表异常，是播放器的常态轮询</div>
          </div>
        </div>
        <div v-if="loading" class="ep-skeleton bars-sk" />
        <div v-else-if="!classes.length" class="ep-empty"><i class="fa-solid fa-chart-simple" aria-hidden="true" /> 暂无数据</div>
        <div v-else class="bars">
          <div v-for="c in classes" :key="c.name" class="bar-row">
            <span class="bar-n" :title="c.name">{{ c.name }}</span>
            <span class="bar-t"><i class="bar-f" :style="{ width: c.width + '%' }" /></span>
            <span class="bar-v ep-num">
              <b>{{ fmt(c.reqs) }}</b>
              <small>{{ c.share }}%</small>
            </span>
          </div>
        </div>
      </section>
    </div>

    <div class="grid2">
      <!-- 峰值分钟 -->
      <section class="ep-card sec">
        <div class="sec-hd">
          <div>
            <div class="sec-t">我的峰值分钟 TOP10</div>
            <div class="sec-s">哪几分钟最密集</div>
          </div>
        </div>
        <div class="ep-table-wrap">
          <table class="ep-table">
            <thead>
              <tr>
                <th>时间</th>
                <th class="is-num">请求数（次/分）</th>
                <th class="is-num">占我总量</th>
                <th>主要播放器</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="!loading && !topMinutes.length"><td colspan="4" class="empty">暂无数据</td></tr>
              <tr v-for="x in topMinutes" :key="x.minute">
                <td class="nowrap ep-num">{{ String(x.minute || '').slice(5) }}</td>
                <td class="is-num">{{ fmt(x.cnt) }}</td>
                <td class="is-num">{{ x.share == null ? '—' : Number(x.share).toFixed(1) + '%' }}</td>
                <td>
                  <template v-if="x.players && x.players.length">
                    <div class="pl-main">{{ playerText(x.players) }}</div>
                    <div v-if="x.players.length > 1" class="pl-sub">
                      另有 {{ x.players.slice(1, 3).map((p) => ((p.ua || '未记录播放器') + (p.ver ? ' ' + p.ver : '') + ' ' + fmt(p.cnt) + ' 次')).join('；') }}
                      <template v-if="x.players.length > 3"> 等（共 {{ x.players.length }} 个）</template>
                    </div>
                  </template>
                  <span v-else class="pl-muted">未记录播放器</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- 异常记录 -->
      <section class="ep-card sec">
        <div class="sec-hd">
          <div>
            <div class="sec-t">我的异常记录</div>
            <div class="sec-s">5xx 与 &gt;3s 的逐条记录（最多 30 条）</div>
          </div>
        </div>
        <div class="ep-table-wrap">
          <table class="ep-table">
            <thead>
              <tr>
                <th>发生时间</th>
                <th>请求类型 / 路径</th>
                <th class="is-num">耗时（ms）</th>
                <th class="is-num">状态码</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="!loading && !events.length"><td colspan="4" class="empty">没有异常记录，一切正常</td></tr>
              <tr v-for="(e, i) in events" :key="i" :class="{ 'is-noise': e.noise }">
                <td class="nowrap ep-num muted">{{ evtTs(e.ts) }}</td>
                <td>
                  <span class="ev-cls">{{ e.cls }}</span>
                  <span v-if="e.note" class="sub">{{ e.note }}</span>
                  <span class="sub break" :title="e.path">{{ shortPath(e.path) }}</span>
                </td>
                <td class="is-num" :class="e.ms >= 10000 ? 'is-bad' : e.ms >= 3000 ? 'is-warn' : ''">{{ fmt(e.ms) }}</td>
                <td class="is-num" :class="e.code >= 500 ? 'is-bad' : e.code >= 400 ? 'is-warn' : 'muted'">{{ e.code }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>

    <p class="note">
      {{ (data && data.note) || '统计的是播放器对服务器发起的 HTTP 请求数，不是「看了几部片」。一个播放器在播放时会周期性上报进度、拉取图片，所以看到每分钟几十次并不奇怪；真正需要留意的是「峰值突然翻几倍」或「大量 5xx」。' }}
    </p>
  </div>
</template>

<style scoped>
.freq-page { max-width: 1180px; margin: 0 auto; }

.page-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 16px;
}
.eyebrow {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: .14em;
  color: var(--j-ink-3);
}
.eyebrow-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--j-leaf); }
.page-head h1 {
  margin-top: 4px;
  font-family: var(--j-serif);
  font-size: 26px;
  font-weight: 700;
  line-height: 1.15;
}
.head-sub { margin-top: 4px; font-size: 12px; color: var(--j-ink-3); }

.error-box {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 14px;
  padding: 12px 14px;
  border-color: var(--j-danger-line);
  background: var(--j-danger-soft);
  color: var(--j-danger);
  font-size: 12.5px;
  font-weight: 600;
}
.error-box span { flex: 1 1 auto; }

.kpis {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
.kpi { padding: 14px 14px 12px; min-width: 0; }
.kpi-l { font-size: 12px; color: var(--j-ink-2); }
.kpi-v {
  margin-top: 4px;
  font-size: 24px;
  font-weight: 750;
  line-height: 1.15;
  letter-spacing: -.5px;
}
.kpi-s { margin-top: 5px; font-size: 11px; line-height: 1.5; color: var(--j-ink-3); }
.kpi-s--clamp {
  display: -webkit-box;
  overflow: hidden;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 3;
  line-clamp: 3;
}

.sec { margin-top: 12px; overflow: hidden; }
.sec-hd {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  padding: 14px 16px 6px;
  flex-wrap: wrap;
}
.sec-t { font-size: 13.5px; font-weight: 800; color: var(--j-ink); }
.sec-s { margin-top: 2px; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.5; }

.legend { display: inline-flex; gap: 12px; font-size: 11px; color: var(--j-ink-3); }
.lg { display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; }
.lg-line { display: inline-block; width: 14px; height: 0; border-top: 2.5px solid var(--j-leaf); border-radius: 2px; }
.lg-line.is-slow { border-top: 1.5px dashed var(--j-danger); }

.chart-sk { height: 250px; margin: 10px 16px 16px; }
.bars-sk { height: 170px; margin: 10px 16px 16px; }

.grid2 { display: grid; grid-template-columns: 1fr; gap: 0 14px; }

.ep-table-wrap { padding: 0 6px 8px; }
.ep-table { min-width: 420px; }
.ep-table th { padding: 9px 8px; }
.ep-table td { padding: 10px 8px; }
.ep-table td.empty { padding: 26px 10px; text-align: center; color: var(--j-ink-3); }

.ua { font-weight: 700; color: var(--j-ink); }
.ver {
  margin-left: 6px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--j-card-3);
  color: var(--j-ink-3);
  font-size: 10.5px;
  font-weight: 700;
}

.bars { display: flex; flex-direction: column; gap: 10px; padding: 8px 16px 16px; }
.bar-row {
  display: grid;
  grid-template-columns: 78px 1fr auto;
  align-items: center;
  gap: 10px;
}
.bar-n { overflow: hidden; font-size: 12px; font-weight: 700; color: var(--j-ink-2); text-overflow: ellipsis; white-space: nowrap; }
.bar-t { height: 8px; border-radius: 999px; background: var(--j-card-3); overflow: hidden; }
.bar-f { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--j-leaf-deep), var(--j-leaf)); }
.bar-v { display: inline-flex; align-items: baseline; gap: 5px; font-size: 12px; white-space: nowrap; }
.bar-v small { font-size: 10.5px; color: var(--j-ink-3); }

.nowrap { white-space: nowrap; }
.muted { color: var(--j-ink-3); }
.is-bad { color: var(--j-danger); }
.is-warn { color: var(--j-warn); }
.pl-main { font-size: 12px; font-weight: 600; color: var(--j-ink-2); }
.pl-sub { margin-top: 2px; font-size: 11px; color: var(--j-ink-3); line-height: 1.5; }
.pl-muted { font-size: 12px; color: var(--j-ink-4); }
.ev-cls { margin-right: 6px; font-weight: 700; color: var(--j-ink-2); }
.sub { display: block; margin-top: 1px; font-size: 11px; color: var(--j-ink-3); }
.break { word-break: break-all; }
tr.is-noise { opacity: .6; }

.note {
  margin-top: 14px;
  padding: 0 2px;
  font-size: 11.5px;
  line-height: 1.75;
  color: var(--j-ink-3);
}

/* 平板：KPI 四列、双列图表区 */
@media (min-width: 768px) {
  .kpis { grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
  .kpi-v { font-size: 26px; }
  .grid2 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .page-head h1 { font-size: 28px; }
}
@media (max-width: 480px) {
  .bar-row { grid-template-columns: 64px 1fr auto; gap: 8px; }
}
</style>
