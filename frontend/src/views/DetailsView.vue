<script setup>
/**
 * 数据洞察（管理端）：/api/stats/user_details、/api/stats/badges、
 * /api/stats/monthly_stats、/api/stats/trend?dimension=day
 * 全服或单用户画像：总览 KPI、成就徽章、执念最爱、24h 生物钟、
 * 电影/剧集偏好、频率趋势（近 30 天 / 过去 1 年）、设备与客户端分布、最近 100 条流水。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import PageHero from '../components/PageHero.vue'
import BarChart from '../components/BarChart.vue'
import DonutChart from '../components/DonutChart.vue'
import { api } from '../api/client'

const route = useRoute()
const router = useRouter()

const users = ref([])
const userId = ref('all')
const loading = ref(true)
const error = ref('')

const overview = ref({ total_plays: 0, total_duration: 0, avg_duration: 0, account_age_days: 0 })
const badges = ref([])
const hourlyRaw = ref({})
const devices = ref([])
const clients = ref([])
const preference = ref({ movie_plays: 0, episode_plays: 0 })
const topFav = ref(null)
const logs = ref([])

const dim = ref('month') // day | month
const trend = ref({})
let seq = 0

const currentName = computed(() => {
  if (userId.value === 'all') return '全服综合大盘'
  const u = users.value.find((x) => x.id === userId.value)
  return u ? u.name : '用户'
})
const avatarInitial = computed(() => currentName.value.charAt(0).toUpperCase())

const hoursText = computed(() => Math.round((overview.value.total_duration || 0) / 3600))
const avgText = computed(() => Math.round((overview.value.avg_duration || 0) / 60))

const hourLabels = Array.from({ length: 24 }, (_, i) => String(i).padStart(2, '0'))
const hourValues = computed(() => hourLabels.map((h) => Number(hourlyRaw.value[h] || 0)))
const biorhythmWord = computed(() => {
  const vals = hourValues.value
  let maxVal = -1
  let maxHour = 0
  vals.forEach((v, i) => { if (v > maxVal) { maxVal = v; maxHour = i } })
  if (maxVal <= 0) return '尚无数据分析'
  const h = `${maxHour}:00`
  if (maxHour >= 6 && maxHour < 12) return `早间活跃型 · 峰值 ${h}`
  if (maxHour >= 12 && maxHour < 18) return `午后摸鱼选手 · 峰值 ${h}`
  if (maxHour >= 18 && maxHour < 24) return `黄金档追剧 · 峰值 ${h}`
  return `深夜修仙党 · 峰值 ${h}`
})

const prefMoviePct = computed(() => {
  const m = preference.value.movie_plays || 0
  const e = preference.value.episode_plays || 0
  const t = m + e
  return t > 0 ? Math.round((m / t) * 100) : 0
})
const prefEpPct = computed(() => (prefMoviePct.value === 0 && (preference.value.movie_plays + preference.value.episode_plays) === 0 ? 0 : 100 - prefMoviePct.value))
const prefDesc = computed(() => {
  const total = (preference.value.movie_plays || 0) + (preference.value.episode_plays || 0)
  if (total <= 0) return '尚无观看记录'
  if (prefMoviePct.value > 70) return '「沉浸式长片爱好者，偏爱两小时的光影」'
  if (prefEpPct.value > 70) return '「剧情连贯控，追剧是最大的乐趣」'
  return '「雨露均沾，电影剧集我全都要」'
})

const trendLabels = computed(() => Object.keys(trend.value || {}))
const trendValues = computed(() => Object.values(trend.value || {}).map((v) => Math.round((Number(v) || 0) / 3600)))

const deviceItems = computed(() => topWithOthers(devices.value, 'Device'))
const clientItems = computed(() => topWithOthers(clients.value, 'Client'))

function topWithOthers(list, key) {
  const arr = Array.isArray(list) ? list : []
  const out = []
  let others = 0
  arr.forEach((d, i) => {
    if (i < 5) out.push({ label: d[key] || '未知', value: Number(d.Plays) || 0 })
    else others += Number(d.Plays) || 0
  })
  if (others > 0) out.push({ label: '其他', value: others })
  return out
}

function favImg(f) {
  return `/api/proxy/smart_image?item_id=${encodeURIComponent(f.ItemId || '')}&name=${encodeURIComponent(f.ItemName || '')}&type=Primary`
}

function fmtLogTime(s) {
  if (!s) return ''
  const d = new Date(String(s).replace(' ', 'T'))
  if (isNaN(d.getTime())) return String(s)
  return d.toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}
function deviceIcon(dev) {
  const d = String(dev || '').toLowerCase()
  if (d.includes('browser') || d.includes('chrome') || d.includes('web')) return 'fa-globe'
  if (d.includes('tv')) return 'fa-tv'
  if (d.includes('apple') || d.includes('mac') || d.includes('ios') || d.includes('infuse')) return 'fa-apple'
  return 'fa-mobile-screen'
}

function currentId() {
  return userId.value === 'all' ? null : userId.value
}

async function loadUsers() {
  try {
    const d = await api.get('/api/users')
    if (d && d.status === 'success' && Array.isArray(d.data)) {
      users.value = d.data.map((u) => ({ id: u.UserId, name: u.UserName }))
    }
  } catch (e) { /* 忽略 */ }
}

async function loadDetails() {
  const my = ++seq
  loading.value = true
  error.value = ''
  const id = currentId()
  const params = id ? { user_id: id } : undefined
  try {
    const [dRes, bRes] = await Promise.all([
      api.get('/api/stats/user_details', { params }),
      api.get('/api/stats/badges', { params }).catch(() => null)
    ])
    if (my !== seq) return
    if (!dRes || dRes.status !== 'success') throw new Error((dRes && dRes.message) || '用户画像加载失败')
    const d = dRes.data || {}
    overview.value = Object.assign({ total_plays: 0, total_duration: 0, avg_duration: 0, account_age_days: 0 }, d.overview || {})
    hourlyRaw.value = d.hourly || {}
    devices.value = d.devices || []
    clients.value = d.clients || []
    preference.value = Object.assign({ movie_plays: 0, episode_plays: 0 }, d.preference || {})
    topFav.value = d.top_fav && d.top_fav.ItemId ? d.top_fav : null
    logs.value = Array.isArray(d.logs) ? d.logs : []
    badges.value = bRes && bRes.status === 'success' && Array.isArray(bRes.data) ? bRes.data : []
  } catch (e) {
    if (my !== seq) return
    error.value = (e && e.message) || '数据加载异常'
  } finally {
    if (my === seq) loading.value = false
  }
}

async function loadTrend() {
  const id = currentId()
  const endpoint = dim.value === 'month' ? '/api/stats/monthly_stats' : '/api/stats/trend'
  const params = Object.assign({}, dim.value === 'day' ? { dimension: 'day' } : {}, id ? { user_id: id } : {})
  try {
    const d = await api.get(endpoint, { params })
    trend.value = (d && d.status === 'success' && d.data) || {}
  } catch (e) {
    trend.value = {}
  }
}

function loadAll() {
  syncQuery()
  loadDetails()
  loadTrend()
}
function syncQuery() {
  const q = Object.assign({}, route.query)
  if (userId.value === 'all') delete q.user_id
  else q.user_id = userId.value
  router.replace({ query: q }).catch(() => {})
}
function switchDim(d) {
  if (dim.value === d) return
  dim.value = d
  loadTrend()
}

watch(userId, () => loadAll())

onMounted(async () => {
  await loadUsers()
  const q = route.query
  const wanted = q.user_id || q.uid
  if (wanted && users.value.some((u) => String(u.id) === String(wanted))) {
    const val = String(wanted)
    if (val !== userId.value) { userId.value = val; return }
  }
  loadAll()
})
</script>

<template>
  <div class="details-page">
    <PageHero
      :title="currentName"
      :subtitle="`记录在案的第 ${overview.account_age_days || 0} 天 · 全维度观影画像`"
      eyebrow="DATA INSIGHTS"
    >
      <template #actions>
        <select v-model="userId" class="ep-input user-sel" aria-label="选择用户">
          <option value="all">全服综合大盘</option>
          <option v-for="u in users" :key="u.id" :value="String(u.id)">{{ u.name }}</option>
        </select>
      </template>
      <template #below>
        <div class="hero-kpis">
          <div class="hk">
            <span class="hk-label">累计播放</span>
            <span class="hk-val ep-num">{{ overview.total_plays || 0 }}<em>次</em></span>
          </div>
          <div class="hk">
            <span class="hk-label">总计沉浸</span>
            <span class="hk-val ep-num">{{ hoursText }}<em>H</em></span>
          </div>
          <div class="hk">
            <span class="hk-label">单次平均</span>
            <span class="hk-val ep-num">{{ avgText }}<em>m</em></span>
          </div>
        </div>
      </template>
    </PageHero>

    <div v-if="error" class="ep-card err-card">
      <i class="fa-solid fa-triangle-exclamation" />
      <p>{{ error }}</p>
      <button class="ep-btn ep-btn--sm" @click="loadAll">重试</button>
    </div>

    <div v-if="loading" class="ep-card load-card">
      <i class="fa-solid fa-circle-notch fa-spin" />
      <span>正在扫描时间切片与用户指纹…</span>
    </div>

    <template v-else-if="!error">
      <section class="grid-2">
        <div class="ep-card">
          <h3 class="card-title"><i class="fa-solid fa-award" />观影成就大厅</h3>
          <div v-if="badges.length" class="badges">
            <span
              v-for="(b, i) in badges"
              :key="i"
              class="badge-chip"
              :title="b.desc"
            ><i class="fa-solid" :class="b.icon" />{{ b.name }}</span>
          </div>
          <p v-else class="ep-muted empty-tip"><i class="fa-solid fa-ghost" /> 数据不足，尚无特殊成就</p>
        </div>

        <div class="ep-card fav-card">
          <h3 class="card-title"><i class="fa-solid fa-heart" />执念与最爱</h3>
          <div v-if="topFav" class="fav-body">
            <img :src="favImg(topFav)" class="fav-poster" alt="" loading="lazy">
            <div class="fav-info">
              <h4>{{ topFav.ItemName }}</h4>
              <p><i class="fa-solid fa-repeat" /> N刷了 {{ topFav.c }} 次</p>
              <p><i class="fa-regular fa-clock" /> 沉迷 {{ Math.round((topFav.d || 0) / 3600) }} 小时</p>
            </div>
          </div>
          <p v-else class="ep-muted empty-tip"><i class="fa-solid fa-ghost" /> 暂无执念记录</p>
        </div>
      </section>

      <section class="grid-3-1">
        <div class="ep-card">
          <div class="card-head">
            <h3 class="card-title"><i class="fa-solid fa-clock-rotate-left" />24H 观影生物钟</h3>
            <span class="pill">{{ biorhythmWord }}</span>
          </div>
          <BarChart :labels="hourLabels" :values="hourValues" unit=" 次" :height="180" :max-ticks="12" />
        </div>

        <div class="ep-card pref-card">
          <h3 class="card-title"><i class="fa-solid fa-scale-balanced" />偏好天平</h3>
          <div class="pref-top">
            <span><i class="fa-solid fa-film" /> 电影 {{ prefMoviePct }}%</span>
            <span>{{ prefEpPct }}% 剧集 <i class="fa-solid fa-tv" /></span>
          </div>
          <div class="pref-bar">
            <div class="pref-seg" :style="{ width: prefMoviePct + '%' }" />
            <div class="pref-seg pref-seg--b" :style="{ width: prefEpPct + '%' }" />
          </div>
          <p class="pref-desc">{{ prefDesc }}</p>
        </div>
      </section>

      <section class="ep-card">
        <div class="card-head">
          <h3 class="card-title"><i class="fa-solid fa-chart-line" />观影频率统计</h3>
          <div class="ep-seg">
            <button :class="{ 'is-active': dim === 'day' }" @click="switchDim('day')">最近30天</button>
            <button :class="{ 'is-active': dim === 'month' }" @click="switchDim('month')">过去1年</button>
          </div>
        </div>
        <BarChart v-if="trendLabels.length" :labels="trendLabels" :values="trendValues" unit=" 小时" :height="200" :max-ticks="12" />
        <p v-else class="ep-muted empty-tip">暂无趋势数据</p>
      </section>

      <section class="grid-2">
        <div class="ep-card">
          <h3 class="card-title"><i class="fa-solid fa-desktop" />硬件设备分布</h3>
          <DonutChart :items="deviceItems" />
        </div>
        <div class="ep-card">
          <h3 class="card-title"><i class="fa-solid fa-clapperboard" />播放软件偏好</h3>
          <DonutChart
            :items="clientItems"
            :palette="['#f43f5e', '#f59e0b', '#ec4899', '#f97316', '#d946ef', '#64748b']"
          />
        </div>
      </section>

      <section class="ep-card logs-card">
        <div class="card-head">
          <h3 class="card-title"><i class="fa-solid fa-list-check" />最近 100 条流水账</h3>
          <span class="ep-muted count">{{ logs.length }} 条</span>
        </div>
        <div v-if="logs.length" class="ep-table-wrap">
          <table class="ep-table">
            <thead>
              <tr>
                <th>时间</th>
                <th>用户</th>
                <th>媒体名称</th>
                <th>使用方式</th>
                <th class="is-num">时长</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(log, i) in logs" :key="i">
                <td class="ep-num time">{{ fmtLogTime(log.DateCreated) }}</td>
                <td class="user">{{ log.UserName }}</td>
                <td class="media" :title="log.ItemName">{{ log.ItemName }}</td>
                <td><span class="dev"><i class="fa-solid" :class="deviceIcon(log.Device)" /> {{ log.Device }}</span></td>
                <td class="is-num dur">{{ Math.round((log.PlayDuration || 0) / 60) }}m</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="ep-empty"><i class="fa-regular fa-folder-open" /><span>暂无播放记录</span></div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.details-page { display: flex; flex-direction: column; gap: 14px; }
.user-sel { min-width: 160px; height: 38px; font-size: 12.5px; background: rgba(255, 255, 255, .14); color: #fff; border-color: rgba(255, 255, 255, .25); }
.user-sel option { color: #1c1c1e; }
.hero-kpis { display: flex; gap: 22px; margin-top: 12px; flex-wrap: wrap; }
.hk { display: flex; flex-direction: column; gap: 2px; }
.hk-label { font-size: 10px; letter-spacing: .12em; color: rgba(255, 255, 255, .6); text-transform: uppercase; }
.hk-val { font-size: 22px; font-weight: 800; line-height: 1.1; }
.hk-val em { font-style: normal; font-size: 11px; font-weight: 600; margin-left: 3px; color: rgba(255, 255, 255, .65); }
.grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.grid-3-1 { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); gap: 14px; }
.card-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; flex-wrap: wrap; }
.card-title { margin: 0; font-size: 14px; font-weight: 700; color: var(--j-ink); display: flex; align-items: center; gap: 8px; }
.card-title i { font-size: 13px; color: var(--j-leaf); }
.card-head .card-title { margin-bottom: 0; }
.pill { font-size: 11px; font-weight: 700; color: var(--j-leaf-deep); background: var(--j-leaf-soft); border: 1px solid var(--j-leaf-line); padding: 3px 9px; border-radius: 999px; }
.badges { display: flex; flex-wrap: wrap; gap: 8px; }
.badge-chip { display: inline-flex; align-items: center; gap: 6px; font-size: 11.5px; font-weight: 700; padding: 6px 10px; border-radius: 10px; background: var(--j-card-2); border: 1px solid var(--j-line); color: var(--j-ink-2); cursor: help; }
.badge-chip i { color: var(--j-amber); }
.fav-body { display: flex; gap: 14px; align-items: center; }
.fav-poster { width: 74px; height: 106px; object-fit: cover; border-radius: 12px; background: var(--j-card-2); flex: 0 0 auto; }
.fav-info { min-width: 0; }
.fav-info h4 { margin: 0 0 8px; font-size: 15px; line-height: 1.3; color: var(--j-ink); overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.fav-info p { margin: 4px 0 0; font-size: 12px; color: var(--j-ink-3); display: flex; align-items: center; gap: 6px; }
.fav-info p i { color: var(--j-leaf); }
.pref-top { display: flex; justify-content: space-between; font-size: 12px; font-weight: 700; color: var(--j-leaf-deep); margin-bottom: 8px; }
.pref-bar { display: flex; height: 22px; border-radius: 999px; overflow: hidden; background: var(--j-card-2); }
.pref-seg { background: linear-gradient(90deg, var(--j-leaf), var(--j-leaf-deep)); transition: width .5s ease; }
.pref-seg--b { background: linear-gradient(90deg, var(--j-amber), #d9a85a); }
.pref-desc { margin: 14px 0 0; text-align: center; font-size: 12px; color: var(--j-ink-3); background: var(--j-card-2); border: 1px solid var(--j-line-soft); border-radius: 10px; padding: 9px 10px; }
.empty-tip { font-size: 12.5px; padding: 18px 0; text-align: center; margin: 0; display: flex; align-items: center; justify-content: center; gap: 6px; }
.logs-card .count { font-size: 11px; }
.time { white-space: nowrap; font-size: 12px; color: var(--j-ink-3); }
.user { font-weight: 600; font-size: 12.5px; }
.media { max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 600; }
.dev { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; padding: 3px 7px; border-radius: 7px; background: var(--j-card-2); border: 1px solid var(--j-line-soft); color: var(--j-ink-3); font-family: ui-monospace, monospace; }
.dur { font-weight: 700; color: var(--j-leaf-deep); }
.err-card, .load-card { display: flex; flex-direction: column; align-items: center; gap: 10px; padding: 34px 16px; text-align: center; font-size: 13px; color: var(--j-ink-3); }
.err-card i { color: var(--j-danger); font-size: 22px; }
.load-card i { color: var(--j-leaf); font-size: 22px; }
@media (max-width: 860px) {
  .grid-2, .grid-3-1 { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 520px) {
  .hero-kpis { gap: 14px; }
  .hk-val { font-size: 18px; }
  .media { max-width: 140px; }
}
</style>
