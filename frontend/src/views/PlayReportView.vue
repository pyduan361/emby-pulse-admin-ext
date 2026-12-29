<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import PageHero from '../components/PageHero.vue'
import { useAuthStore } from '../stores/auth'
import { fetchUserRank, fetchUserReport } from '../api/pages'
import { fmtDur, fmtInt, shortText } from '../utils/format'

const auth = useAuthStore()

const RANGES = [
  { k: '24h', l: '24 小时' },
  { k: '7d', l: '近 7 天' },
  { k: '30d', l: '近 30 天' },
  { k: '90d', l: '近 90 天' },
  { k: 'custom', l: '自定义' }
]
const COLORS = ['#46624F', '#5E7F6C', '#b97a1a', '#2563a8', '#8fbf6f', '#c0392b', '#f59e0b', '#55625a']

const range = ref('7d')
const start = ref('')
const end = ref('')
const scope = ref(auth.isAdmin ? 'all' : 'mine')
const sort = ref('secs')
const search = ref('')
const userId = ref('')

const users = ref([])
const total = ref({})
const label = ref('')
const loading = ref(true)
const failed = ref(false)

const report = ref(null)
const reportLoading = ref(false)
let reportSeq = 0

const isMine = computed(() => scope.value !== 'all')
const currentUser = computed(() => users.value.find((u) => String(u.id) === String(userId.value)) || null)
const maxSecs = computed(() => Math.max(1, ...users.value.map((u) => Number(u.secs || 0))))
const maxHours = computed(() => {
  const rows = users.value.slice(0, 10)
  let m = 1
  rows.forEach((r) => (r.hours || []).forEach((v) => { if (Number(v) > m) m = Number(v) }))
  return m
})

const filteredUsers = computed(() => {
  const all = users.value.slice()
  if (sort.value === 'plays') all.sort((a, b) => b.plays - a.plays || b.secs - a.secs)
  const q = search.value.trim().toLowerCase()
  if (!q) return all
  return all.filter((r) =>
    String(r.name || '').toLowerCase().includes(q) ||
    String(r.client || r.device || '').toLowerCase().includes(q) ||
    String(r.id || '').toLowerCase().includes(q))
})

function rangeParams(extra) {
  const p = { range: range.value, scope: scope.value }
  if (range.value === 'custom') {
    p.start = start.value
    p.end = end.value
  }
  if (extra) Object.keys(extra).forEach((k) => { if (extra[k] != null && extra[k] !== '') p[k] = extra[k] })
  return p
}

async function load() {
  loading.value = true
  failed.value = false
  try {
    const d = await fetchUserRank(rangeParams({ limit: 50 }))
    const data = d && d.data
    if (!data) throw new Error('bad')
    users.value = Array.isArray(data.users) ? data.users : []
    total.value = data.total || {}
    label.value = data.label || ''
    const keep = users.value.some((u) => String(u.id) === String(userId.value))
    if (!keep) userId.value = users.value.length ? users.value[0].id : ''
    if (userId.value) selectUser(userId.value)
    else report.value = null
  } catch (e) {
    failed.value = true
    users.value = []
    total.value = {}
    report.value = null
  } finally {
    loading.value = false
  }
}

async function selectUser(uid) {
  if (!uid) return
  const cur = ++reportSeq
  userId.value = uid
  reportLoading.value = true
  try {
    const params = rangeParams(isMine.value ? {} : { user_id: uid })
    const d = await fetchUserReport(params)
    if (cur !== reportSeq) return
    report.value = (d && d.data) || null
  } catch (e) {
    if (cur === reportSeq) report.value = null
  } finally {
    if (cur === reportSeq) reportLoading.value = false
  }
}

function onRange(k) {
  if (range.value === k) return
  range.value = k
  if (k !== 'custom') load()
}

function applyCustom() {
  if (!start.value || !end.value) return
  load()
}

function exportCsv() {
  const p = rangeParams(isMine.value ? {} : (userId.value ? { user_id: userId.value } : {}))
  const sp = new URLSearchParams()
  Object.keys(p).forEach((k) => { if (p[k] != null && p[k] !== '') sp.set(k, String(p[k])) })
  window.location.href = '/api/stats/export.csv?' + sp.toString()
}

function durTxt(sec) {
  const d = fmtDur(sec)
  return `${d.v} ${d.u}`
}

function rowIndex(u) {
  return users.value.findIndex((x) => String(x.id) === String(u.id)) + 1
}

function lastPlay(u) {
  return String(u.last || '').slice(5, 16) || '—'
}

function sumHours(row) {
  return (row.hours || new Array(24).fill(0)).map((x) => Number(x || 0))
}

function heat(when, v) {
  const m = maxHours.value
  const a = v ? (0.12 + 0.88 * Math.min(1, v / m)).toFixed(2) : 0.05
  return { background: `rgba(20, 102, 61, ${a})` }
}

function reportKpi() {
  const k = (report.value && report.value.kpi) || {}
  const cur = k.current || {}
  return {
    plays: k.plays || cur.plays || 0,
    duration: k.duration || cur.duration || 0
  }
}

const favList = computed(() => {
  const list = (report.value && report.value.favorites) || []
  const mx = Math.max(1, ...list.slice(0, 6).map((x) => Number(x.plays || 0)))
  return list.slice(0, 6).map((x, i) => ({
    ...x,
    w: Math.max(3, Math.round(Number(x.plays || 0) / mx * 100)),
    color: COLORS[i % COLORS.length]
  }))
})

const seriesList = computed(() => {
  const list = (report.value && report.value.series) || []
  const mx = Math.max(1, ...list.map((x) => Number(x.secs || 0)))
  const bucket = report.value && report.value.bucket
  return list.map((x) => ({
    label: bucket === 'hour' ? String(x.k || '').slice(11) + ':00' : String(x.k || '').slice(5),
    v: +(Number(x.secs || 0) / 3600).toFixed(2),
    w: Math.max(4, Math.round(Number(x.secs || 0) / mx * 100))
  }))
})

function miniList(rows) {
  const list = Array.isArray(rows) ? rows.slice(0, 5) : []
  const mx = Math.max(1, ...list.map((r) => Number(r.count || 0)))
  return list.map((r) => ({ ...r, w: Math.max(3, Math.round(Number(r.count || 0) / mx * 100)) }))
}

watch([scope], () => { load() })
watch([sort], () => {})

onMounted(load)
</script>

<template>
  <div class="pr">
    <PageHero
      :title="isMine ? '我的播放记录' : '播放报表'"
      :subtitle="`${isMine ? '只展示我自己的播放统计与观看画像' : '按用户看谁在看、看多久、什么时候看'} · ${label || '—'}`"
    >
      <template #below>
        <div class="chips">
          <button
            v-for="r in RANGES"
            :key="r.k"
            type="button"
            class="chip"
            :class="{ on: range === r.k }"
            @click="onRange(r.k)"
          >{{ r.l }}</button>
        </div>
      </template>
      <template #actions>
        <div v-if="auth.isAdmin" class="scope-seg">
          <button type="button" :class="{ on: scope === 'all' }" @click="scope = 'all'">全站</button>
          <button type="button" :class="{ on: scope === 'mine' }" @click="scope = 'mine'">我的</button>
        </div>
        <button type="button" class="hero-btn" @click="exportCsv"><i class="fa-solid fa-file-arrow-down" aria-hidden="true" /> 导出 CSV</button>
        <button type="button" class="hero-btn ic" title="刷新" aria-label="刷新" @click="load">
          <i class="fa-solid fa-rotate" :class="{ 'fa-spin': loading }" aria-hidden="true" />
        </button>
      </template>
    </PageHero>

    <section v-if="range === 'custom'" class="ep-card custom">
      <div class="custom-row">
        <div><label>开始日期</label><input v-model="start" class="ep-input" type="date" /></div>
        <div><label>结束日期</label><input v-model="end" class="ep-input" type="date" /></div>
        <button type="button" class="ep-btn ep-btn--primary" @click="applyCustom">应用</button>
      </div>
    </section>

    <div class="kpis">
      <div class="ep-card kpi">
        <span class="kpi-l"><i class="fa-solid fa-users" aria-hidden="true" /> 活跃用户</span>
        <div class="kpi-v"><b>{{ fmtInt(total.users) }}</b><small>人</small></div>
        <span class="kpi-f">{{ isMine ? '所选区间有播放记录（本人）' : '该区间有播放记录的人' }}</span>
      </div>
      <div class="ep-card kpi">
        <span class="kpi-l"><i class="fa-solid fa-clock" aria-hidden="true" /> 观看时长</span>
        <div class="kpi-v"><b>{{ fmtDur(total.secs).v }}</b><small>{{ fmtDur(total.secs).u }}</small></div>
        <span class="kpi-f">{{ isMine ? '本人累计' : '全部用户累计' }}</span>
      </div>
      <div class="ep-card kpi">
        <span class="kpi-l"><i class="fa-solid fa-play" aria-hidden="true" /> 播放次数</span>
        <div class="kpi-v"><b>{{ fmtInt(total.plays) }}</b><small>次</small></div>
        <span class="kpi-f">{{ isMine ? '本人累计' : '全部用户累计' }}</span>
      </div>
      <div class="ep-card kpi">
        <span class="kpi-l"><i class="fa-solid fa-gauge-high" aria-hidden="true" /> 平均单次</span>
        <div class="kpi-v">
          <b>{{ (isMine ? Number(total.plays) : Number(total.users)) ? fmtDur(Math.round((total.secs || 0) / ((isMine ? total.plays : total.users) || 1))).v : '—' }}</b>
          <small>{{ fmtDur(0).u }}</small>
        </div>
        <span class="kpi-f">{{ isMine ? '总时长 ÷ 播放次数' : '总时长 ÷ 活跃用户' }}</span>
      </div>
      <div class="ep-card kpi">
        <span class="kpi-l"><i class="fa-solid fa-film" aria-hidden="true" /> 内容数</span>
        <div class="kpi-v"><b>{{ fmtInt(total.items) }}</b><small>部</small></div>
        <span class="kpi-f">{{ isMine ? '我播放过的不同影视条目' : '不同影视条目' }}</span>
      </div>
    </div>

    <section class="ep-card block">
      <div class="block-hd">
        <div>
          <h2><i class="fa-solid fa-ranking-star" aria-hidden="true" /> {{ isMine ? '我的播放统计' : '用户播放排行' }}</h2>
          <p>{{ isMine ? '统计我本人在所选区间的播放情况' : '点任意一行看这个人的播放画像' }}</p>
        </div>
        <div class="tools">
          <div class="seg">
            <button type="button" :class="{ on: sort === 'secs' }" @click="sort = 'secs'">按时长</button>
            <button type="button" :class="{ on: sort === 'plays' }" @click="sort = 'plays'">按次数</button>
          </div>
          <input v-model="search" class="search" type="search" placeholder="搜用户 / 客户端…" />
        </div>
      </div>

      <div v-if="loading" class="ep-empty">加载中…</div>
      <div v-else-if="failed" class="ep-empty">
        数据读取失败，点右上角刷新重试
        <button type="button" class="ep-btn ep-btn--sm" @click="load">重新加载</button>
      </div>
      <div v-else-if="!filteredUsers.length" class="ep-empty">{{ search ? '没有匹配的用户' : '这个区间还没有播放记录' }}</div>
      <div v-else class="table-wrap">
        <table class="ep-table">
          <thead>
            <tr>
              <th>#</th><th>用户</th><th class="is-num">时长</th><th class="is-num">次数</th>
              <th class="is-num">内容</th><th class="is-num">活跃天</th><th>最近播放</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="u in filteredUsers"
              :key="u.id"
              :class="{ on: String(u.id) === String(userId) }"
              @click="selectUser(u.id)"
            >
              <td>{{ rowIndex(u) }}</td>
              <td>
                <div class="uname">{{ u.name || u.id }}</div>
                <div class="usub">{{ u.client || u.device || '—' }}</div>
                <div class="ubar"><i :style="{ width: Math.max(6, Math.round(Number(u.secs || 0) / maxSecs * 100)) + '%' }" /></div>
              </td>
              <td class="is-num">{{ durTxt(u.secs) }}</td>
              <td class="is-num">{{ fmtInt(u.plays) }}</td>
              <td class="is-num">{{ fmtInt(u.items) }}</td>
              <td class="is-num">{{ fmtInt(u.days) }}</td>
              <td>{{ lastPlay(u) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="ep-card block">
      <div class="block-hd">
        <div>
          <h2><i class="fa-solid fa-grip" aria-hidden="true" /> {{ isMine ? '我的时段偏好' : '各用户时段偏好' }}</h2>
          <p>按 0–23 点列出每个人最常播放的时段</p>
        </div>
      </div>
      <div v-if="loading || !users.length" class="ep-empty">暂无数据</div>
      <div v-else class="heat-wrap">
        <div v-for="u in users.slice(0, 10)" :key="'h' + u.id" class="heat-row">
          <span class="heat-label" :title="u.name">{{ shortText(u.name, 10) }}</span>
          <div class="heat-cells">
            <span
              v-for="(v, h) in sumHours(u)"
              :key="h"
              class="cell"
              :style="heat(h, v)"
              :title="`${u.name} · ${h}:00 — ${v} 次`"
            />
          </div>
        </div>
        <div class="heat-axis">
          <span />
          <div class="axis-cells">
            <span v-for="h in 24" :key="h">{{ (h - 1) % 6 === 0 ? h - 1 : '' }}</span>
          </div>
        </div>
      </div>
    </section>

    <section class="ep-card block">
      <div class="block-hd">
        <div>
          <h2><i class="fa-solid fa-user" aria-hidden="true" /> {{ isMine ? '我的播放画像' : (currentUser ? shortText(currentUser.name, 10) + ' 的播放画像' : '选一个用户') }}</h2>
          <p v-if="isMine">所选区间我的整体播放画像</p>
          <p v-else-if="currentUser">排行第 {{ rowIndex(currentUser) }} 名 · {{ currentUser.client || '未知客户端' }}</p>
          <p v-else>点上方排行的任意一行，这里会展开他的播放画像</p>
        </div>
        <button type="button" class="ep-btn ep-btn--sm" @click="exportCsv">
          <i class="fa-solid fa-download" aria-hidden="true" /> {{ isMine ? '导出我的记录' : '导出此人记录' }}
        </button>
      </div>

      <div v-if="reportLoading" class="ep-empty">加载中…</div>
      <div v-else-if="!report" class="ep-empty">{{ isMine ? '这个区间还没有我的播放记录' : '还没有选中用户' }}</div>
      <div v-else class="profile">
        <div class="prof-kpis">
          <div><span>观看时长</span><b>{{ durTxt(reportKpi().duration) }}</b></div>
          <div><span>播放次数</span><b>{{ fmtInt(reportKpi().plays) }} 次</b></div>
          <div><span>平均单次</span><b>{{ reportKpi().plays ? durTxt(Math.round(reportKpi().duration / reportKpi().plays)) : '—' }}</b></div>
          <div><span>活跃天数</span><b>{{ fmtInt((currentUser && currentUser.days) || 0) }} 天</b></div>
          <div><span>偏爱内容</span><b>{{ favList.length ? shortText(favList[0].name, 10) : '—' }}</b></div>
        </div>

        <div class="prof-cols">
          <div class="prof-col">
            <h3>观看趋势</h3>
            <div v-if="!seriesList.length" class="ep-empty">暂无趋势数据</div>
            <div v-else class="trend">
              <div v-for="(s, i) in seriesList" :key="i" class="tbar" :title="`${s.label} · ${s.v} 小时`">
                <i :style="{ height: s.w + '%' }" />
                <span>{{ s.label }}</span>
              </div>
            </div>
          </div>
          <div class="prof-col">
            <h3>最常看的内容</h3>
            <div v-if="!favList.length" class="ep-empty">暂无偏好数据</div>
            <div v-else class="fbars">
              <div v-for="(f, i) in favList" :key="i" class="frow">
                <div class="frow-hd">
                  <span class="fdot" :style="{ background: f.color }" />
                  <span class="fname" :title="f.name">{{ f.name || '—' }}</span>
                  <b>{{ fmtInt(f.plays) }} 次</b>
                </div>
                <div class="ftrack"><i :style="{ width: f.w + '%', background: f.color }" /></div>
              </div>
            </div>
          </div>
        </div>

        <div class="mini-cols">
          <div v-for="grp in [
            { t: '设备', rows: report.devices, key: 'd' },
            { t: '客户端', rows: report.clients, key: 'c' },
            { t: '播放方式', rows: report.methods, key: 'm' }
          ]" :key="grp.key">
            <h4>{{ grp.t }}</h4>
            <div v-if="!miniList(grp.rows).length" class="ep-empty">暂无</div>
            <div v-for="(r, i) in miniList(grp.rows)" :key="i" class="mini-row">
              <span :title="r.name">{{ shortText(r.name, 12) }}</span>
              <div class="mini-track"><i :style="{ width: r.w + '%' }" /></div>
              <b>{{ fmtInt(r.count) }}</b>
            </div>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.pr { max-width: 1180px; color: var(--j-ink); }
.chips { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 12px; }
.chip {
  padding: 6px 12px; border: none; border-radius: 999px; background: rgba(255, 255, 255, .14);
  color: rgba(255, 255, 255, .86); font-size: 12.5px; font-weight: 600;
}
.chip.on { background: var(--j-card); color: var(--j-ink); font-weight: 800; box-shadow: 0 4px 12px rgba(0, 0, 0, .18); }
.scope-seg { display: inline-flex; gap: 2px; padding: 3px; border-radius: 999px; background: rgba(255, 255, 255, .16); }
.scope-seg button { height: 28px; padding: 0 12px; border: 0; border-radius: 999px; background: transparent; color: rgba(255, 255, 255, .85); font-size: 12px; font-weight: 700; }
.scope-seg button.on { background: var(--j-card); color: var(--j-ink); }
.hero-btn {
  display: inline-flex; align-items: center; gap: 6px; height: 34px; padding: 0 14px;
  border: 1px solid rgba(255, 255, 255, .28); border-radius: 999px; background: rgba(255, 255, 255, .12);
  color: #FBF7EE; font-size: 12.5px; font-weight: 700;
}
.hero-btn:hover { background: rgba(255, 255, 255, .22); }
.hero-btn.ic { width: 34px; padding: 0; justify-content: center; }

.custom { padding: 14px 16px; margin-bottom: 12px; }
.custom-row { display: grid; grid-template-columns: 1fr 1fr auto; gap: 10px; align-items: end; }
.custom label { display: block; margin-bottom: 5px; font-size: 12px; font-weight: 700; color: var(--j-ink-3); }

.kpis { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; margin-bottom: 12px; }
.kpi { padding: 13px 14px; min-width: 0; }
.kpi-l { display: flex; align-items: center; gap: 5px; font-size: 12px; color: var(--j-ink-3); }
.kpi-l i { font-size: 11px; color: var(--j-leaf-deep); }
.kpi-v { display: flex; align-items: baseline; gap: 4px; margin-top: 6px; }
.kpi-v b { font-size: 24px; font-weight: 800; line-height: 1.05; font-variant-numeric: tabular-nums; }
.kpi-v small { font-size: 11.5px; color: var(--j-ink-3); }
.kpi-f { display: block; margin-top: 4px; font-size: 10.5px; color: var(--j-ink-4); line-height: 1.4; }

.block { padding: 16px; margin-bottom: 12px; }
.block-hd { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }
.block-hd h2 { margin: 0; font-size: 15px; font-weight: 800; display: flex; align-items: center; gap: 6px; }
.block-hd h2 i { color: var(--j-leaf-deep); font-size: 13px; }
.block-hd p { margin: 3px 0 0; font-size: 11.5px; color: var(--j-ink-3); }
.tools { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.seg { display: inline-flex; gap: 2px; padding: 3px; border: 1px solid var(--j-line); border-radius: 999px; background: var(--j-card-3); }
.seg button { height: 26px; padding: 0 10px; border: 0; border-radius: 999px; background: transparent; color: var(--j-ink-3); font-size: 11.5px; font-weight: 700; }
.seg button.on { background: var(--j-on-bg); color: var(--j-on-fg); }
.search {
  height: 32px; width: 180px; padding: 0 12px; border: 1px solid var(--j-line); border-radius: 999px;
  background: var(--j-card-2); font-size: 12px; outline: none;
}
.table-wrap { overflow-x: auto; }
.ep-table tbody tr { cursor: pointer; }
.ep-table tbody tr:hover { background: var(--j-card-3); }
.ep-table tbody tr.on { background: var(--j-leaf-soft); }
.uname { font-size: 12.5px; font-weight: 700; }
.usub { margin-top: 1px; font-size: 11px; color: var(--j-ink-3); }
.ubar { height: 3px; margin-top: 5px; border-radius: 3px; background: var(--j-card-3); overflow: hidden; min-width: 70px; }
.ubar i { display: block; height: 100%; border-radius: 3px; background: var(--j-leaf); }

.heat-wrap { overflow-x: auto; }
.heat-row, .heat-axis { display: flex; align-items: center; gap: 8px; margin-bottom: 3px; }
.heat-label { flex: 0 0 92px; font-size: 11.5px; color: var(--j-ink-2); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.heat-cells, .axis-cells { flex: 1 1 auto; display: grid; grid-template-columns: repeat(24, minmax(8px, 1fr)); gap: 2px; }
.cell { height: 16px; border-radius: 3px; }
.heat-axis { color: var(--j-ink-4); font-size: 9.5px; }
.heat-axis > span { flex: 0 0 92px; }
.axis-cells span { text-align: center; }

.prof-kpis { display: flex; flex-wrap: wrap; gap: 12px 18px; padding-bottom: 12px; border-bottom: 1px solid var(--j-line-soft); }
.prof-kpis > div { min-width: 100px; flex: 1 1 100px; }
.prof-kpis span { display: block; font-size: 11.5px; color: var(--j-ink-3); }
.prof-kpis b { display: block; margin-top: 2px; font-size: 18px; font-weight: 750; font-variant-numeric: tabular-nums; }
.prof-cols { display: grid; grid-template-columns: 1.6fr 1fr; gap: 16px; margin-top: 14px; }
.prof-col h3, .mini-cols h4 { margin: 0 0 8px; font-size: 12.5px; font-weight: 700; color: var(--j-ink-2); }
.trend { display: flex; align-items: flex-end; gap: 3px; height: 150px; padding: 6px 2px 0; }
.tbar { flex: 1 1 0; min-width: 0; height: 100%; display: flex; flex-direction: column; justify-content: flex-end; align-items: center; gap: 4px; }
.tbar i { display: block; width: 100%; max-width: 22px; border-radius: 4px 4px 0 0; background: linear-gradient(180deg, var(--j-leaf), var(--j-leaf-deep)); min-height: 2px; }
.tbar span { font-size: 8.5px; color: var(--j-ink-4); white-space: nowrap; transform: scale(.9); }
.fbars { display: flex; flex-direction: column; gap: 9px; }
.frow-hd { display: flex; align-items: center; gap: 6px; font-size: 12px; }
.fdot { width: 8px; height: 8px; border-radius: 2px; flex: 0 0 auto; }
.fname { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.frow-hd b { flex: 0 0 auto; font-size: 11.5px; color: var(--j-ink-2); font-variant-numeric: tabular-nums; }
.ftrack { height: 6px; margin-top: 4px; border-radius: 3px; background: var(--j-card-3); overflow: hidden; }
.ftrack i { display: block; height: 100%; border-radius: 3px; }
.prof-cols { grid-template-columns: 1.6fr 1fr; }
.mini-cols { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; margin-top: 16px; }
.mini-row { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; font-size: 11.5px; }
.mini-row span { flex: 0 0 88px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mini-track { flex: 1 1 auto; height: 5px; border-radius: 3px; background: var(--j-card-3); overflow: hidden; }
.mini-track i { display: block; height: 100%; border-radius: 3px; background: var(--j-ink); opacity: .72; }
.mini-row b { flex: 0 0 36px; text-align: right; font-variant-numeric: tabular-nums; }

@media (max-width: 1100px) {
  .kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .prof-cols { grid-template-columns: 1fr; }
}
@media (max-width: 767px) {
  .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .mini-cols { grid-template-columns: 1fr; }
  .custom-row { grid-template-columns: 1fr; }
  .search { width: 100%; }
  .kpi-v b { font-size: 22px; }
  .heat-label, .heat-axis > span { flex: 0 0 64px; }
}
</style>
