<script setup>
/**
 * 负载排查（管理端）：/api/load/triage?range=&from=&to=、/api/load/collector_status
 * 结论（KPI）→ 异常线索 → 趋势 → 嫌疑榜 / 频率排行 / 请求类型 → 异常明细 → 上游与系统流量。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import FreqChart from '../components/FreqChart.vue'
import { api } from '../api/client'

const RANGES = [
  ['1h', '1 小时'],
  ['3h', '3 小时'],
  ['6h', '6 小时'],
  ['24h', '24 小时'],
  ['7d', '7 天']
]
const SORTS = [
  ['reqs', '按请求数'],
  ['avg', '按频率'],
  ['ms_sum', '按累计耗时'],
  ['slow', '按慢请求']
]

const range = ref('3h')
const sort = ref('reqs')
const data = ref(null)
const loading = ref(true)
const error = ref('')
const freshAt = ref('')
const sel = ref(null)
const expand = ref(false)
const peakSort = ref(0) // 0 默认 / -1 降序 / 1 升序
const evtFilter = ref('real')
const evtExpand = ref(false)
const timeOpen = ref(false)
const fromVal = ref('')
const toVal = ref('')
const collector = ref(null)
let timer = null
let busy = false

const kpi = computed(() => (data.value && data.value.kpi) || {})
const win = computed(() => (data.value && data.value.window) || {})
const anomalies = computed(() => (data.value && data.value.anomalies) || [])
const freqTop = computed(() => (data.value && data.value.freq_top) || [])
const system = computed(() => (data.value && data.value.system) || [])
const classes = computed(() => (data.value && data.value.classes) || [])
const upstream = computed(() => (data.value && data.value.upstream) || [])
const events = computed(() => (data.value && data.value.events) || [])

const suspects = computed(() => {
  const list = ((data.value && data.value.suspects) || []).slice()
  if (sort.value === 'ms_sum') list.sort((a, b) => b.ms_sum - a.ms_sum)
  else if (sort.value === 'slow') list.sort((a, b) => b.slow - a.slow || b.reqs - a.reqs)
  else if (sort.value === 'avg') list.sort((a, b) => (b.avg || 0) - (a.avg || 0) || b.reqs - a.reqs)
  else list.sort((a, b) => b.reqs - a.reqs)
  return list
})
const suspectView = computed(() => (expand.value ? suspects.value : suspects.value.slice(0, 15)))

const sortedFreq = computed(() => {
  const list = freqTop.value.slice()
  if (!peakSort.value) return list
  const dir = peakSort.value
  list.sort((a, b) => {
    const pa = Number(a.peak) || 0
    const pb = Number(b.peak) || 0
    if (pa !== pb) return (pa - pb) * (dir > 0 ? 1 : -1)
    const ra = Number(a.reqs) || 0
    const rb = Number(b.reqs) || 0
    if (ra !== rb) return rb - ra
    return String(a.name || '').localeCompare(String(b.name || ''), 'zh-Hans-CN')
  })
  return list
})

const evtRows = computed(() => {
  const all = events.value
  return evtFilter.value === 'real' ? all.filter((e) => !e.noise) : all
})
const evtNoise = computed(() => events.value.filter((e) => e.noise).length)
const evtView = computed(() => (evtExpand.value ? evtRows.value : evtRows.value.slice(0, 20)))

const reqSeries = computed(() => {
  const s = (data.value && data.value.series) || {}
  return [
    { name: '用户', data: s.user || [], color: '#46624F', fill: 'rgba(20,102,61,.14)' },
    { name: '系统', data: s.sys || [], color: '#b97a1a', fill: 'rgba(185,122,26,.10)' },
    { name: '慢请求', data: s.slow || [], color: '#dc2626', dash: '4 3' }
  ]
})
const nodeSeries = computed(() => {
  const n = (data.value && data.value.node) || {}
  const c = (data.value && data.value.concurrency) || {}
  return [
    { name: 'load1', data: n.load1 || [], color: '#46624F' },
    { name: 'CPU %', data: n.cpu || [], color: '#f59e0b' },
    { name: 'iowait %', data: n.iowait || [], color: '#ef4444', dash: '4 3' },
    { name: '在线会话', data: c.sessions || [], color: '#5E7F6C' }
  ]
})

const KINDS = {
  user: ['账号', 'b-user'],
  device: ['设备', 'b-device'],
  ip: ['IP', 'b-ip'],
  ip_local: ['反代', 'b-iploc'],
  system: ['系统', 'b-sys']
}
function kindLabel(k) { return (KINDS[k] || [k || '未知', 'b-ip'])[0] }
function kindClass(k) { return 'kb ' + (KINDS[k] || [k || '未知', 'b-ip'])[1] }

function fmt(n) { return n == null ? '—' : Number(n).toLocaleString('zh-CN') }

function shortPath(p) {
  let s = String(p || '')
  s = s.replace(/^[A-Z]+ https?:\/\/[^/\s]+/, '')
  s = s.replace(/^https?:\/\/[^/\s]+/, '')
  if (s.length > 72) s = s.slice(0, 72) + '…'
  return s
}

function realErr(o) { return (o.err_real == null ? o.err : o.err_real) || 0 }
function noiseErr(o) { return Math.max(0, (o.err || 0) - realErr(o)) }
function freqCls(avg) { return avg >= 30 ? 'hot' : (avg >= 12 ? 'warm' : '') }
function subCount(i) { return (typeof i === 'string' ? i : i == null ? '' : String(i)) }
function classesText(cls) {
  return (cls || []).map((x) => `${x[0]} ${fmt(x[1])}`).join(' · ')
}

async function loadCollector() {
  try {
    const d = await api.get('/api/load/collector_status')
    const v = (d && d.data) || {}
    collector.value = d && d.status === 'success' && !v.running ? { last: v.last_req || v.last_http || v.last_node || '' } : null
  } catch (e) { /* 不阻塞 */ }
}

function stampNow() {
  const d = new Date()
  const p = (n) => String(n).padStart(2, '0')
  freshAt.value = `更新于 ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

async function load() {
  loadCollector()
  if (busy) return
  busy = true
  loading.value = true
  error.value = ''
  try {
    const params = { range: range.value }
    const f = fromVal.value.trim()
    const t = toVal.value.trim()
    if (f && t) {
      params.from = f.replace('T', ' ')
      params.to = t.replace('T', ' ')
    }
    const d = await api.get('/api/load/triage', { params })
    if (!d || d.status !== 'success') throw new Error((d && d.message) || '接口异常')
    data.value = d.data || {}
    stampNow()
  } catch (e) {
    error.value = (e && e.message) || '加载失败'
    data.value = null
  } finally {
    loading.value = false
    busy = false
  }
}

function pickRange(r) {
  range.value = r
  fromVal.value = ''
  toVal.value = ''
  load()
}
function toggleTimebar() {
  timeOpen.value = !timeOpen.value
  if (timeOpen.value && !fromVal.value) {
    const pad = (n) => String(n).padStart(2, '0')
    const mk = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
    fromVal.value = mk(new Date(Date.now() - 3 * 3600e3))
    toVal.value = mk(new Date())
  }
}
function applyTime() {
  if (!fromVal.value || !toVal.value) { error.value = '请填写完整的起止时间'; return }
  load()
}
function clearTime() {
  fromVal.value = ''
  toVal.value = ''
  load()
}
function togglePeakSort() {
  peakSort.value = peakSort.value === 0 ? -1 : peakSort.value === -1 ? 1 : 0
}
function toggleSel(actor) { sel.value = sel.value === actor ? null : actor }

onMounted(() => {
  load()
  timer = setInterval(() => { if (!document.hidden) load() }, 60000)
})
onBeforeUnmount(() => { if (timer) clearInterval(timer) })
</script>

<template>
  <div class="lt-page">
    <PageHero
      title="负载排查"
      :subtitle="error ? error : `先判断服务器是不是被请求压住，再定位到人和设备 · ${win.label || '—'}`"
      eyebrow="LOAD TRIAGE"
    >
      <template #actions>
        <div class="ep-seg seg-dark">
          <button v-for="[k, lb] in RANGES" :key="k" :class="{ 'is-active': range === k }" @click="pickRange(k)">{{ lb }}</button>
        </div>
        <button type="button" class="ep-btn ep-btn--sm" :class="{ 'is-on': timeOpen }" @click="toggleTimebar"><i class="fa-regular fa-clock" /> 自定义</button>
        <button type="button" class="ep-btn ep-btn--sm" :disabled="loading" @click="load">
          <i class="fa-solid fa-rotate" :class="{ 'fa-spin': loading }" /> 刷新
        </button>
      </template>
      <template #below>
        <span class="fresh">{{ freshAt || '—' }}</span>
      </template>
    </PageHero>

    <div v-if="timeOpen" class="ep-card timebar">
      <span class="tb-lb">时间段</span>
      <input v-model="fromVal" type="datetime-local" class="ep-input tb-in" aria-label="开始时间">
      <span class="arrow">→</span>
      <input v-model="toVal" type="datetime-local" class="ep-input tb-in" aria-label="结束时间">
      <button type="button" class="ep-btn ep-btn--sm ep-btn--primary" @click="applyTime">应用</button>
      <button type="button" class="ep-btn ep-btn--sm" @click="clearTime">清空</button>
      <span class="hint">留空则按上方快捷范围；明细保留 7 天</span>
    </div>

    <div v-if="collector" class="banner">
      <i class="fa-solid fa-triangle-exclamation" />
      <div>
        <b>访问日志采集器未在运行，负载排查暂无新数据。</b>
        <span>最近一次上报：{{ collector.last || '从未上报' }} · 请在面板宿主机启用 req-collector 服务并确认可读取 Emby 访问日志。</span>
      </div>
    </div>

    <!-- 01 异常线索 -->
    <section class="lt-sec">
      <div class="sec-hd">
        <div class="sec-t"><span class="idx">01</span> 异常线索</div>
        <div class="sec-s">规则提示，不是定论；先看这里，再往下找证据</div>
      </div>
      <div v-if="!anomalies.length" class="ep-card empty">区间内没有命中规则</div>
      <div v-else class="an-grid">
        <div v-for="(a, i) in anomalies" :key="i" class="ep-card an">
          <span class="an-b" :class="a.severity === 'high' ? 'hi' : 'mid'">{{ a.type }}</span>
          <div class="an-main">
            <div class="an-t">{{ a.name || a.actor }}</div>
            <div class="an-d">{{ a.detail }}</div>
          </div>
          <div class="an-m">{{ (a.minute || '').slice(5) }}</div>
        </div>
      </div>
    </section>

    <!-- KPI（结论） -->
    <section class="lt-sec kpi-grid">
      <div class="ep-card kpi">
        <span class="k-lb">用户请求</span>
        <div class="k-val"><b class="ep-num">{{ fmt(kpi.user_reqs) }}</b><em>次</em></div>
        <span class="k-sub">活跃 {{ kpi.active_min || 0 }} 分钟 · {{ kpi.actors || 0 }} 个来源</span>
      </div>
      <div class="ep-card kpi">
        <span class="k-lb">平均频率</span>
        <div class="k-val"><b class="ep-num">{{ kpi.avg == null ? '—' : kpi.avg }}</b><em>次/分</em></div>
        <span class="k-sub">按有请求的分钟算</span>
      </div>
      <div class="ep-card kpi">
        <span class="k-lb">用户峰值</span>
        <div class="k-val"><b class="ep-num">{{ fmt(kpi.peak) }}</b><em>次/分</em></div>
        <span class="k-sub">{{ kpi.peak_at ? kpi.peak_at + ' · 用户口径' : '—' }}</span>
      </div>
      <div class="ep-card kpi">
        <span class="k-lb">最大并发</span>
        <div class="k-val"><b class="ep-num">{{ fmt(kpi.max_conc) }}</b><em>路</em></div>
        <span class="k-sub">来自会话快照</span>
      </div>
      <div class="ep-card kpi">
        <span class="k-lb">系统自身</span>
        <div class="k-val"><b class="ep-num">{{ kpi.sys_share == null ? '—' : kpi.sys_share }}<small>%</small></b></div>
        <span class="k-sub">共 {{ fmt(kpi.sys_reqs) }} 次 · 面板/脚本</span>
      </div>
      <div class="ep-card kpi">
        <span class="k-lb">5xx</span>
        <div class="k-val"><b class="ep-num" :class="realErr(kpi) > 10 ? 'bad' : (realErr(kpi) > 0 ? 'warn' : '')">{{ fmt(realErr(kpi)) }}</b><em>次</em></div>
        <span class="k-sub">{{ kpi.err_up || noiseErr(kpi) ? `已剔除：${kpi.err_up ? '上游 ' + fmt(kpi.err_up) + ' 次' : ''}${noiseErr(kpi) > (kpi.err_up || 0) ? ' 其他非负载 ' + fmt(noiseErr(kpi) - (kpi.err_up || 0)) + ' 次' : ''}` : '服务端错误' }}</span>
      </div>
    </section>

    <!-- 02 趋势 -->
    <section class="lt-sec">
      <div class="sec-hd">
        <div class="sec-t"><span class="idx">02</span> 变化趋势</div>
        <div class="sec-s">请求量已剥离系统流量；主机负载与在线会话叠加看</div>
      </div>
      <div class="ep-card chart-card">
        <div class="ch-head">
          <b>每分钟请求</b>
          <span class="legend">
            <i class="lg" style="background:#46624F" />用户
            <i class="lg" style="background:#b97a1a" />系统
            <i class="lg dash" style="border-color:#dc2626" />慢请求
          </span>
        </div>
        <FreqChart v-if="data" :labels="(data.series || {}).labels || []" :series="reqSeries" :height="240" />
        <div v-else class="empty sm">加载中…</div>
      </div>
      <div class="ep-card chart-card">
        <div class="ch-head">
          <b>主机负载与并发</b>
          <span class="legend">
            <i class="lg" style="background:#46624F" />load1
            <i class="lg" style="background:#f59e0b" />CPU %
            <i class="lg dash" style="border-color:#ef4444" />iowait %
            <i class="lg" style="background:#5E7F6C" />在线会话
          </span>
        </div>
        <FreqChart v-if="data" :labels="(data.node || {}).labels || []" :series="nodeSeries" :height="240" />
        <div v-else class="empty sm">加载中…</div>
      </div>
    </section>

    <!-- 03 嫌疑榜 -->
    <section class="lt-sec">
      <div class="sec-hd">
        <div class="sec-t"><span class="idx">03</span> 嫌疑榜</div>
        <div class="sec-s">「次/分」按有请求的分钟算，比总量更能看出谁在密集轮询 · 点任意一行展开明细</div>
      </div>
      <div class="tool-row">
        <div class="ep-seg">
          <button v-for="[k, lb] in SORTS" :key="k" :class="{ 'is-active': sort === k }" @click="sort = k">{{ lb }}</button>
        </div>
      </div>
      <div class="ep-card p0">
        <div class="ep-table-wrap">
          <table class="ep-table lt-table">
            <thead>
              <tr>
                <th>#</th>
                <th>用户 / 账号</th>
                <th>播放器 · 版本</th>
                <th class="is-num">请求</th>
                <th class="is-num">次/分</th>
                <th class="is-num">占比</th>
                <th class="is-num">分钟峰值</th>
                <th class="is-num">平均耗时</th>
                <th class="is-num">最慢</th>
                <th class="is-num">慢请求</th>
                <th class="is-num">5xx</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="(s, i) in suspectView" :key="s.actor">
                <tr class="lt-row" :class="{ sel: sel === s.actor }" @click="toggleSel(s.actor)">
                  <td class="mut">{{ i + 1 }}</td>
                  <td class="name-cell">
                    <span class="who">
                      <span :class="kindClass(s.kind)">{{ kindLabel(s.kind) }}</span>
                      <strong>{{ s.name || s.ua || s.actor }}</strong>
                      <span v-if="s.conf === 'B'" class="kb b-infer" title="由会话/设备历史推断">推断</span>
                    </span>
                    <span class="lt-sub">{{ s.note || '' }}</span>
                  </td>
                  <td class="ua-cell">
                    <span>{{ s.ua || '—' }}</span>
                    <span v-if="s.ver" class="lt-sub">v{{ s.ver }}</span>
                  </td>
                  <td class="is-num">{{ fmt(s.reqs) }}</td>
                  <td class="is-num">
                    <span class="freq-avg" :class="freqCls(s.avg || 0)" :title="(s.amin || 0) + ' 个有请求的分钟'">{{ s.avg == null ? 0 : s.avg }}</span>
                  </td>
                  <td class="is-num mut">{{ s.share }}%</td>
                  <td class="is-num mut">
                    {{ fmt(s.peak) }}
                    <span v-if="s.peak_at" class="lt-sub">{{ (s.peak_at || '').slice(5) }}</span>
                  </td>
                  <td class="is-num mut">{{ s.ms_avg }} ms</td>
                  <td class="is-num mut">{{ fmt(s.ms_max) }} ms</td>
                  <td class="is-num"><span :class="{ red: s.slow > 0 }">{{ s.slow || 0 }}</span></td>
                  <td class="is-num">
                    <span :class="{ red: realErr(s) > 0 }">{{ realErr(s) }}</span>
                    <span v-if="noiseErr(s)" class="noise" :title="s.err_up ? `其中 ${s.err_up} 次由上游源站超时导致` : '缺封面/重启等非负载错误'"> +{{ noiseErr(s) }}<template v-if="s.err_up">（上游 {{ s.err_up }}）</template></span>
                  </td>
                </tr>
                <tr v-if="sel === s.actor" class="detail-row">
                  <td colspan="11">
                    <div class="dt">
                      <div class="dt-line">
                        <span class="dt-k">时间</span>
                        <template v-if="(s.top_mins || []).length">
                          <span v-for="(m, mi) in s.top_mins" :key="mi" class="chip"><b>{{ String(m.m || '').slice(5) }}</b> {{ fmt(m.n) }} 次</span>
                        </template>
                        <span v-else>—</span>
                      </div>
                      <div class="dt-line">
                        <span class="dt-k">类型</span>
                        <template v-if="(s.classes || []).length">
                          <span v-for="(c, ci) in s.classes" :key="ci" class="chip">{{ c[0] }} {{ fmt(c[1]) }}</span>
                        </template>
                        <span v-else>—</span>
                      </div>
                      <div v-if="s.kind === 'ip' || s.kind === 'ip_local'" class="dt-line">
                        <span class="dt-k">候选账号</span>
                        <template v-if="(s.cand || []).length">
                          <span v-for="(c, ci) in s.cand" :key="ci" class="chip">{{ c.name }}（{{ c.min }} 分钟）</span>
                        </template>
                        <span v-else class="dt-mut">此时段没有同款播放器的在线会话，认不出人</span>
                      </div>
                      <div class="dt-line note"><span class="dt-k">依据</span>{{ s.note || '—' }}</div>
                    </div>
                  </td>
                </tr>
              </template>
              <tr v-if="!suspectView.length">
                <td colspan="11" class="empty-cell">{{ loading ? '加载中…' : (error ? '加载失败：' + error : '区间内没有用户请求') }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="suspects.length > 15" class="more-row">
          <button type="button" class="ep-btn ep-btn--sm" @click="expand = !expand">{{ expand ? '收起' : `显示全部 ${suspects.length} 条` }}</button>
        </div>
      </div>
    </section>

    <div class="two-col">
      <section class="lt-sec">
        <div class="sec-hd">
          <div class="sec-t">请求频率排行</div>
          <div class="sec-s">谁在上号后一直高频请求</div>
        </div>
        <div class="ep-card p0">
          <div class="ep-table-wrap">
            <table class="ep-table lt-table">
              <thead>
                <tr>
                  <th>#</th>
                  <th>用户 / 播放器</th>
                  <th class="is-num">次/分</th>
                  <th class="is-num sortable" :aria-sort="peakSort === -1 ? 'descending' : (peakSort === 1 ? 'ascending' : 'none')" @click="togglePeakSort" @keydown.enter="togglePeakSort">
                    峰值 <span class="ind">{{ peakSort === -1 ? '▼' : (peakSort === 1 ? '▲' : '⇅') }}</span>
                  </th>
                  <th>主要请求</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(f, i) in sortedFreq" :key="i">
                  <td class="mut">{{ i + 1 }}</td>
                  <td class="name-cell" :title="f.note || ''">
                    <span class="who">
                      <span :class="kindClass(f.kind)">{{ kindLabel(f.kind) }}</span>
                      <strong>{{ f.name }}</strong>
                      <span v-if="f.conf === 'B'" class="kb b-infer">推断</span>
                    </span>
                    <span class="lt-sub">{{ f.ua || '—' }}<template v-if="f.ver"> · v{{ f.ver }}</template>{{ f.conf === 'B' ? ' · 会话推断' : '' }}</span>
                  </td>
                  <td class="is-num">
                    <span class="freq-avg" :class="freqCls(f.avg || 0)">{{ f.avg }}</span>
                    <span class="lt-sub right">{{ fmt(f.reqs) }} 次 / {{ f.amin }} 分</span>
                  </td>
                  <td class="is-num mut">
                    {{ fmt(f.peak) }}
                    <span v-if="f.peak_at" class="lt-sub">{{ (f.peak_at || '').slice(5) }}</span>
                  </td>
                  <td class="cls-cell">
                    {{ f.top_cls || '—' }}
                    <span v-if="f.cls_share" class="lt-sub">{{ f.cls_share }}%</span>
                  </td>
                </tr>
                <tr v-if="!sortedFreq.length"><td colspan="5" class="empty-cell">{{ loading ? '加载中…' : '区间内没有持续在请求的人' }}</td></tr>
              </tbody>
            </table>
          </div>
        </div>
        <p class="foot-note">次/分 = 请求数 ÷ 有请求的分钟数。只出现 1~2 分钟的人不参与排名，避免一次打开首页就冲上榜首。点「峰值」可按分钟峰值降序／升序排列，再点一次回到默认顺序；自动刷新后排序保持不变。</p>
      </section>

      <section class="lt-sec">
        <div class="sec-hd">
          <div class="sec-t">请求类型</div>
          <div class="sec-s">进度上报占比越高，越像轮询在压</div>
        </div>
        <div class="ep-card">
          <div v-if="!classes.length" class="empty sm">暂无数据</div>
          <div v-else class="bars">
            <div v-for="(r, i) in classes" :key="i" class="bar-row">
              <div class="bar-name" :title="r.name">{{ r.name }}</div>
              <div class="bar-track"><div class="bar-fill" :style="{ width: Math.max(2, r.reqs * 100 / (Math.max(...classes.map((x) => x.reqs)) || 1)) + '%' }" /></div>
              <div class="bar-val ep-num">{{ fmt(r.reqs) }} · {{ r.share }}%</div>
            </div>
          </div>
        </div>
      </section>
    </div>

    <!-- 04 异常明细 -->
    <section class="lt-sec">
      <div class="sec-hd">
        <div class="sec-t"><span class="idx">04</span> 异常明细</div>
        <div class="sec-s">5xx 与 &gt;3s 的逐条记录 {{ events.length ? `· 共 ${events.length} 条 · 已剔除噪声 ${evtNoise} 条` : '' }}</div>
      </div>
      <div class="tool-row">
        <div class="ep-seg">
          <button :class="{ 'is-active': evtFilter === 'real' }" @click="evtFilter = 'real'; evtExpand = false">只看真异常</button>
          <button :class="{ 'is-active': evtFilter === 'all' }" @click="evtFilter = 'all'; evtExpand = false">含噪声</button>
        </div>
      </div>
      <div class="ep-card p0">
        <div class="ep-table-wrap">
          <table class="ep-table lt-table">
            <thead>
              <tr>
                <th>时间</th>
                <th>用户 / 账号</th>
                <th>播放器 · 版本</th>
                <th>接口 / 内容</th>
                <th class="is-num">耗时</th>
                <th class="is-num">状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(e, i) in evtView" :key="i" :class="{ noise: e.noise }">
                <td class="mut ep-num">{{ (e.ts || '').slice(11, 19) }}</td>
                <td class="name-cell">
                  <span class="who">
                    <span :class="kindClass(e.kind)">{{ kindLabel(e.kind) }}</span>
                    <strong>{{ e.name || e.actor }}</strong>
                  </span>
                  <span v-if="e.note" class="lt-sub">{{ e.note }}</span>
                </td>
                <td class="ua-cell">
                  <span>{{ e.ua || '—' }}</span>
                  <span v-if="e.ver" class="lt-sub">v{{ e.ver }}</span>
                </td>
                <td class="api-cell">
                  <span>{{ e.cls }}</span>
                  <span v-if="e.iid" class="lt-sub inline">#{{ e.iid }}</span>
                  <div class="path" :title="e.path">{{ shortPath(e.path) }}</div>
                </td>
                <td class="is-num" :class="{ red: e.ms >= 10000, amber: e.ms >= 3000 && e.ms < 10000 }">{{ fmt(e.ms) }} ms</td>
                <td class="is-num" :class="{ red: e.code >= 500, amber: e.code >= 400 && e.code < 500 }">{{ e.code }}</td>
              </tr>
              <tr v-if="!evtView.length">
                <td colspan="6" class="empty-cell">{{ loading ? '加载中…' : (events.length ? '这些记录都是封面图 500 / 重启期 503，与负载无关，可切到「含噪声」查看' : '区间内没有异常记录') }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="evtRows.length > 20" class="more-row">
          <button type="button" class="ep-btn ep-btn--sm" @click="evtExpand = !evtExpand">{{ evtExpand ? '收起' : `显示全部 ${evtRows.length} 条` }}</button>
        </div>
      </div>
    </section>

    <!-- 05 外部原因与系统自身 -->
    <section class="lt-sec">
      <div class="sec-hd">
        <div class="sec-t"><span class="idx">05</span> 外部原因与系统自身</div>
        <div class="sec-s">慢请求不一定在你这台机器上，也不一定是用户造成的</div>
      </div>
      <div class="two-col">
        <div>
          <div class="sub-hd"><b>上游依赖</b><span>Emby 对外要数据时失败或变慢的目标</span></div>
          <div class="ep-card p0">
            <div class="ep-table-wrap">
              <table class="ep-table lt-table">
                <thead><tr><th>目标</th><th>失败类型</th><th class="is-num">次数</th><th class="is-num">慢外呼</th></tr></thead>
                <tbody>
                  <tr v-for="(u, i) in upstream" :key="i">
                    <td class="name-cell">
                      <b>{{ u.host }}</b>
                      <span class="lt-sub">涉及 {{ u.minutes || 0 }} 分钟 · {{ u.verdict || '' }}</span>
                    </td>
                    <td>
                      <span class="kinds" :class="{ red: (u.fails || 0) > 0 }">{{ Object.keys(u.kinds || {}).sort((a, b) => u.kinds[b] - u.kinds[a]).map((k) => `${k}×${u.kinds[k]}`).join(' · ') }}</span>
                    </td>
                    <td class="is-num"><span :class="{ red: (u.fails || 0) > 0 }">{{ u.cnt }}</span></td>
                    <td class="is-num">
                      <template v-if="u.ms">{{ (u.ms / 1000).toFixed(1) }}s</template>
                      <span v-else class="mut" title="失败类事件不记单次耗时，实际阻塞见异常明细">—</span>
                    </td>
                  </tr>
                  <tr v-if="!upstream.length"><td colspan="4" class="empty-cell">{{ loading ? '加载中…' : '窗口内没有上游异常' }}</td></tr>
                </tbody>
              </table>
            </div>
          </div>
          <p class="foot-note">{{ upstream.length ? '红色次数为失败；慢外呼是成功但超过 1.5 秒的外呼累计耗时' : '没有记录说明 Emby 对外请求都正常' }} · 定性判断写在异常线索里</p>
        </div>

        <div>
          <div class="sub-hd"><b>系统自身流量</b><span>这些请求没有「谁」可追，但同样是负载</span></div>
          <div class="ep-card p0">
            <div class="ep-table-wrap">
              <table class="ep-table lt-table">
                <thead><tr><th>来源</th><th>播放器 / 脚本</th><th class="is-num">请求</th><th class="is-num">占全部</th><th class="is-num">峰值</th></tr></thead>
                <tbody>
                  <tr v-for="(s, i) in system" :key="i">
                    <td class="name-cell"><b>{{ s.name || '系统' }}</b><span class="lt-sub">{{ s.note || '' }}</span></td>
                    <td class="ua-cell"><span>{{ s.ua || '—' }}</span><span v-if="s.ver" class="lt-sub">v{{ s.ver }}</span></td>
                    <td class="is-num">{{ fmt(s.reqs) }}</td>
                    <td class="is-num mut">{{ s.share }}%</td>
                    <td class="is-num mut">{{ fmt(s.peak) }}</td>
                  </tr>
                  <tr v-if="!system.length"><td colspan="5" class="empty-cell">{{ loading ? '加载中…' : '没有系统流量' }}</td></tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.lt-page { display: flex; flex-direction: column; gap: 10px; color: var(--j-ink); }
.fresh { font-size: 11.5px; color: rgba(255, 255, 255, .66); font-variant-numeric: tabular-nums; }
.seg-dark { background: rgba(255, 255, 255, .12); }
.seg-dark button { color: rgba(255, 255, 255, .78); }
.seg-dark button.is-active { background: #FBF7EE; color: var(--j-ink); }
.ep-btn.is-on { border-color: var(--j-leaf-deep); color: var(--j-leaf-deep); }
.timebar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 10px 14px; }
.tb-lb { font-size: 12px; font-weight: 700; color: var(--j-ink-2); }
.tb-in { width: auto; height: 34px; font-size: 12px; }
.arrow { color: var(--j-ink-4); }
.timebar .hint { font-size: 11px; color: var(--j-ink-3); }
.banner { display: flex; gap: 10px; align-items: flex-start; padding: 11px 14px; border-radius: 14px; background: var(--j-warn-soft); border: 1px solid var(--j-warn-line); color: var(--j-warn); font-size: 12px; }
.banner i { margin-top: 2px; }
.banner b { display: block; font-weight: 800; }
.banner span { display: block; margin-top: 2px; opacity: .9; line-height: 1.5; }
.lt-sec { display: flex; flex-direction: column; gap: 8px; }
.sec-hd { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin: 4px 2px 0; }
.sec-t { display: flex; align-items: center; gap: 7px; font-size: 13.5px; font-weight: 800; }
.sec-t .idx { font-size: 10px; font-weight: 800; color: var(--j-leaf-deep); background: var(--j-leaf-soft); border-radius: 6px; padding: 1px 6px; }
.sec-s { font-size: 11.5px; color: var(--j-ink-3); }
.sub-hd { display: flex; align-items: baseline; gap: 8px; margin: 0 2px 6px; }
.sub-hd b { font-size: 12.5px; }
.sub-hd span { font-size: 11px; color: var(--j-ink-3); }
.kpi-grid { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 10px; }
.kpi { padding: 12px 14px; display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.k-lb { font-size: 11px; color: var(--j-ink-3); font-weight: 700; }
.k-val { display: flex; align-items: baseline; gap: 4px; }
.k-val b { font-size: 23px; font-weight: 800; letter-spacing: -.4px; }
.k-val small { font-size: 12px; font-weight: 700; color: var(--j-ink-3); }
.k-val em { font-style: normal; font-size: 10.5px; color: var(--j-ink-4); }
.k-val b.bad { color: var(--j-danger); }
.k-val b.warn { color: var(--j-warn); }
.k-sub { font-size: 10.5px; color: var(--j-ink-4); line-height: 1.4; }
.an-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 10px; }
.an { display: flex; align-items: flex-start; gap: 10px; padding: 11px 13px; }
.an-b { flex: 0 0 auto; font-size: 10.5px; font-weight: 800; padding: 2px 7px; border-radius: 999px; }
.an-b.hi { background: var(--j-danger-soft); color: var(--j-danger); }
.an-b.mid { background: var(--j-warn-soft); color: var(--j-warn); }
.an-main { flex: 1 1 auto; min-width: 0; }
.an-t { font-size: 12.5px; font-weight: 700; }
.an-d { font-size: 11.5px; color: var(--j-ink-3); margin-top: 2px; line-height: 1.5; }
.an-m { font-size: 10.5px; color: var(--j-ink-4); flex: 0 0 auto; font-variant-numeric: tabular-nums; }
.chart-card { padding: 12px 14px; }
.ch-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 4px; flex-wrap: wrap; }
.ch-head b { font-size: 12.5px; }
.legend { display: inline-flex; align-items: center; gap: 5px; font-size: 10.5px; color: var(--j-ink-3); }
.lg { width: 10px; height: 3px; border-radius: 2px; display: inline-block; margin-left: 6px; }
.lg.dash { background: transparent; border-top: 2px dashed; height: 0; }
.tool-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.p0 { padding: 0; overflow: hidden; }
.lt-table th { white-space: nowrap; }
.lt-table td { white-space: nowrap; }
.mut { color: var(--j-ink-3); }
.red { color: var(--j-danger); }
.amber { color: var(--j-warn); }
.name-cell { white-space: normal !important; min-width: 150px; max-width: 250px; }
.who { display: inline-flex; align-items: center; gap: 5px; flex-wrap: wrap; }
.who strong { font-size: 12.5px; }
.kb { font-size: 10px; font-weight: 700; padding: 1px 6px; border-radius: 999px; line-height: 1.7; }
.kb.b-user { background: rgba(20, 102, 61, .12); color: var(--j-leaf-deep); }
.kb.b-device { background: var(--j-card-3); color: var(--j-leaf-deep); }
.kb.b-ip { background: var(--j-card-3); color: var(--j-ink-3); }
.kb.b-iploc { background: var(--j-info-soft); color: var(--j-info); }
.kb.b-sys { background: var(--j-warn-soft); color: var(--j-warn); }
.kb.b-infer { background: var(--j-card-2); color: var(--j-ink-3); border: 1px dashed var(--j-line); }
.lt-sub { display: block; font-size: 11px; color: var(--j-ink-3); margin-top: 1px; line-height: 1.45; white-space: normal; }
.lt-sub.inline, .ua-cell .lt-sub { display: inline; margin-left: 4px; }
.ua-cell { white-space: nowrap; min-width: 110px; font-size: 12px; color: var(--j-ink-2); }
.freq-avg { display: inline-block; font-weight: 800; font-variant-numeric: tabular-nums; }
.freq-avg.warm { color: var(--j-warn); }
.freq-avg.hot { color: var(--j-danger); }
.lt-sub.right { text-align: right; }
.noise { color: var(--j-ink-4); font-size: 10.5px; }
.lt-row { cursor: pointer; }
.lt-row.sel td { background: var(--j-leaf-soft) !important; }
.detail-row td { padding: 10px 14px 12px 44px !important; white-space: normal !important; background: var(--j-card-2) !important; }
.dt { display: flex; flex-direction: column; gap: 5px; }
.dt-line { display: flex; align-items: flex-start; gap: 7px; flex-wrap: wrap; font-size: 12px; line-height: 1.7; color: var(--j-ink-2); }
.dt-k { flex: 0 0 auto; width: 54px; font-size: 11px; color: var(--j-ink-3); padding-top: 2px; }
.dt-line.note { color: var(--j-ink-3); }
.dt-mut { color: var(--j-ink-3); }
.chip { display: inline-block; padding: 1px 8px; border-radius: 999px; background: var(--j-card-3); color: var(--j-ink-2); font-size: 11px; font-variant-numeric: tabular-nums; }
.chip b { color: var(--j-ink); }
.api-cell { white-space: normal !important; max-width: 340px; font-size: 12px; }
.path { font-size: 10.5px; color: var(--j-ink-3); word-break: break-all; margin-top: 2px; }
.cls-cell { font-size: 12px; white-space: normal !important; max-width: 180px; }
.kinds { font-size: 12px; color: var(--j-ink-2); }
.more-row { display: flex; justify-content: center; padding: 9px; border-top: 1px solid var(--j-line-soft); }
.empty { padding: 18px 12px; text-align: center; font-size: 12.5px; color: var(--j-ink-3); }
.empty.sm { padding: 12px; }
.empty-cell { text-align: center !important; color: var(--j-ink-3); font-size: 12px; padding: 18px 12px !important; white-space: normal !important; }
.foot-note { margin: 2px 2px 0; font-size: 11px; line-height: 1.6; color: var(--j-ink-3); }
.two-col { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; align-items: start; }
.two-col > * { min-width: 0; }
td.is-num { font-weight: 600; }
@media (max-width: 1400px) { .kpi-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
@media (max-width: 1000px) { .two-col { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 640px) {
  .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .k-val b { font-size: 20px; }
}
</style>
