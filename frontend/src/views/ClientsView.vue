<script setup>
/**
 * 客户端管控（管理端）：终端态势、设备列表、共享号检测、准入策略与黑名单。
 * 接口：/api/clients/data · blacklist · app_names · auto-emby · execute_block
 *      /api/clients/policy · whitelist · pending · ban-audit · device_deny · shared
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { useUiStore } from '../stores/ui'
import {
  addClientBlacklist,
  addClientWhitelist,
  executeClientBlock,
  fetchAutoEmby,
  fetchClientAppNames,
  fetchClientBanAudit,
  fetchClientBlacklist,
  fetchClientDeviceDeny,
  fetchClientPending,
  fetchClientPolicy,
  fetchClientShared,
  fetchClientWhitelist,
  fetchClientsData,
  releaseClientDeviceDeny,
  removeClientBlacklist,
  removeClientWhitelist,
  resolveClientPending,
  scanAutoEmby,
  seedClientWhitelist,
  setClientPolicyMode,
  toggleAutoEmby
} from '../api/admin'

const ui = useUiStore()

const COLORS = ['#46624F', '#5E7F6C', '#b97a1a', '#2563a8', '#c0392b', '#8fbf6f', '#3f5a48', '#55625a', '#5f6b63']
const PAGE_SIZE = 50
const MODE_DESC = {
  blacklist: '命中黑名单才拦，其余放行。新客户端默认可用。',
  whitelist: '只有白名单内放行，名单外一律拦。新客户端会被踢出并进「待确认」。'
}
const RISK_TEXT = { high: '高风险', medium: '中风险', low: '低' }
const REASON_TEXT = {
  blacklist: '命中黑名单',
  blacklist_cascade: '全端连带（命中黑名单）',
  not_in_whitelist: '不在白名单',
  legacy: '旧封禁表',
  auto_emby: '名字含 emby 自动拦'
}

/* ================= 设备与图表 ================= */
const devices = ref([])
const charts = ref({ pie: { labels: [], data: [] }, bar: { labels: [], data: [] } })
const loading = ref(true)
const error = ref('')
const tableRef = ref(null)
const view = reactive({ page: 1, user: '', app: '', appQ: '', blocked: false, device: '' })

const appCounts = computed(() => {
  const m = new Map()
  devices.value.forEach((d) => {
    const a = d.app_name || '(未知)'
    m.set(a, (m.get(a) || 0) + 1)
  })
  return m
})
const appOptions = computed(() =>
  Array.from(appCounts.value.entries()).sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0]), 'zh'))
)
const userOptions = computed(() =>
  Array.from(new Set(devices.value.map((d) => d.last_user).filter(Boolean))).sort((a, b) => String(a).localeCompare(String(b), 'zh'))
)
const appNameOptions = computed(() => Array.from(appCounts.value.keys()).sort((a, b) => String(a).localeCompare(String(b), 'zh')))

const filtering = computed(() => !!(view.user || view.app || view.appQ || view.blocked || view.device))
const filtered = computed(() => {
  const u = (view.user || '').trim().toLowerCase()
  const aq = (view.appQ || '').trim().toLowerCase()
  return devices.value.filter((d) => {
    if (u && String(d.last_user || '').toLowerCase().indexOf(u) < 0) return false
    if (view.app && (d.app_name || '(未知)') !== view.app) return false
    if (aq && String(d.app_name || '(未知)').toLowerCase().indexOf(aq) < 0) return false
    if (view.blocked && !d.is_blocked) return false
    if (view.device && d.name !== view.device) return false
    return true
  })
})
const totalPages = computed(() => Math.max(1, Math.ceil(filtered.value.length / PAGE_SIZE)))
const curPage = computed(() => Math.min(Math.max(1, view.page), totalPages.value))
const paged = computed(() => {
  const s = (curPage.value - 1) * PAGE_SIZE
  return filtered.value.slice(s, s + PAGE_SIZE)
})
const pageList = computed(() => {
  const total = totalPages.value
  const cur = curPage.value
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1)
  const parts = [1]
  if (cur > 4) parts.push('…')
  for (let i = Math.max(2, cur - 1); i <= Math.min(total - 1, cur + 1); i++) parts.push(i)
  if (cur < total - 3) parts.push('…')
  parts.push(total)
  return Array.from(new Set(parts))
})

const stats = computed(() => ({
  total: devices.value.length,
  online: devices.value.filter((d) => d.is_active).length,
  blocked: devices.value.filter((d) => d.is_blocked).length
}))

/* 环形图：把每段换算成 SVG 圆的 stroke-dasharray */
const DONUT_C = 2 * Math.PI * 40
const pieSegs = computed(() => {
  const labels = (charts.value.pie && charts.value.pie.labels) || []
  const data = (charts.value.pie && charts.value.pie.data) || []
  const total = data.reduce((a, b) => a + Number(b || 0), 0)
  if (!total) return []
  let acc = 0
  return labels.map((lb, i) => {
    const v = Number(data[i] || 0)
    const frac = v / total
    const seg = { label: lb, value: v, pct: Math.round(frac * 100), color: COLORS[i % COLORS.length], dash: `${frac * DONUT_C} ${DONUT_C}`, offset: -acc * DONUT_C }
    acc += frac
    return seg
  })
})
const barMax = computed(() => {
  const data = (charts.value.bar && charts.value.bar.data) || []
  return Math.max(1, ...data.map((v) => Number(v || 0)))
})
const barItems = computed(() => {
  const labels = (charts.value.bar && charts.value.bar.labels) || []
  const data = (charts.value.bar && charts.value.bar.data) || []
  return labels.map((lb, i) => ({ label: lb, value: Number(data[i] || 0), h: Math.max(2, Math.round((Number(data[i] || 0) / barMax.value) * 100)) }))
})

function scrollToTable() {
  if (tableRef.value && tableRef.value.scrollIntoView) tableRef.value.scrollIntoView({ behavior: 'smooth', block: 'start' })
}
function pickPie(seg) {
  if (seg.label === '其他') { view.app = ''; view.appQ = ''; return }
  view.app = seg.label
  view.appQ = ''
  view.page = 1
  scrollToTable()
}
function pickBar(it) {
  view.device = it.label
  view.page = 1
  scrollToTable()
}
function toggleBlocked() {
  view.blocked = !view.blocked
  view.page = 1
}
function clearFilter() {
  view.user = ''
  view.app = ''
  view.appQ = ''
  view.blocked = false
  view.device = ''
  view.page = 1
}
function verdict(d) {
  if (!d.is_blocked) return { cls: 'ok', text: '正常授权', icon: 'fa-check' }
  if (d.blocked_reason === 'not_in_whitelist') return { cls: 'warn', text: '未放行', icon: 'fa-shield-halved' }
  return { cls: 'bad', text: '违规拦截', icon: 'fa-ban' }
}
function gotoPage(p) {
  view.page = Math.min(Math.max(1, parseInt(p, 10) || 1), totalPages.value)
  if (tableRef.value && tableRef.value.scrollIntoView) tableRef.value.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

watch(() => [view.user, view.app, view.appQ, view.blocked, view.device], () => { view.page = 1 })

async function loadData() {
  loading.value = true
  error.value = ''
  try {
    const d = await fetchClientsData()
    if (!d.ok) throw new Error(d.message || '读取失败')
    devices.value = d.devices
    charts.value = d.charts
    if (view.app && !appCounts.value.has(view.app)) view.app = ''
  } catch (e) {
    error.value = (e && e.message) || '数据读取失败'
  } finally {
    loading.value = false
  }
}

/* ================= 共享号检测 ================= */
const sharedDays = ref('1')
const sharedRows = ref([])
const sharedLabels = ref({})
const sharedLoading = ref(true)
const sharedError = ref('')
const sharedRef = ref(null)

async function loadShared() {
  sharedLoading.value = true
  sharedError.value = ''
  try {
    const d = await fetchClientShared(sharedDays.value)
    if (!d.ok) throw new Error('读取失败')
    sharedRows.value = d.rows
    sharedLabels.value = d.labels || {}
  } catch (e) {
    sharedError.value = '读取失败'
  } finally {
    sharedLoading.value = false
  }
}
function srvLabel(s) {
  return sharedLabels.value[s] || (s === '2' ? '追新' : '常规')
}

/* ================= 黑名单 ================= */
const blOpen = ref(false)
const blRows = ref([])
const blLoading = ref(false)
const blInput = ref('')
const blHint = ref('按软件封禁，不分系统：同一 App 的 iOS / Android / 鸿蒙 / TV 写法会一起拦住；下方只列实际观测到的写法，没出现过的平台写法同样按软件名拦截。')
const blSuggest = ref([])
const blSuggestOpen = ref(false)
let blTimer = null
const autoEmby = reactive({ enabled: true, count: 0 })
const blocking = ref(false)
const scanning = ref(false)

function variantList(item) {
  const all = []
  const raw = [item.app_name, ...(item.variants || [])]
  raw.forEach((v) => { if (v && !all.includes(v)) all.push(v) })
  return all
}

async function loadBlacklist() {
  blLoading.value = true
  try {
    const d = await fetchClientBlacklist()
    blRows.value = d.rows
  } catch (e) {
    blRows.value = []
  } finally {
    blLoading.value = false
  }
}

async function loadAutoEmby() {
  const d = await fetchAutoEmby()
  autoEmby.enabled = d.enabled
  autoEmby.count = d.count
}

function openBlacklist() {
  blOpen.value = true
  blInput.value = ''
  blSuggestOpen.value = false
  loadBlacklist()
  loadAutoEmby()
}

function onBlInput() {
  const q = blInput.value.trim()
  clearTimeout(blTimer)
  if (!q) { blSuggest.value = []; blSuggestOpen.value = false; return }
  blTimer = setTimeout(async () => {
    blSuggest.value = await fetchClientAppNames(q, 12)
    blSuggestOpen.value = true
  }, 180)
}

async function addBlacklist(name) {
  const val = String(name !== undefined ? name : blInput.value).trim()
  if (!val) return
  try {
    const d = await addClientBlacklist(val)
    if (!(d && d.status === 'success')) { ui.toast((d && d.message) || '添加失败', 'error'); return }
    blInput.value = ''
    blSuggestOpen.value = false
    blSuggest.value = []
    if (d.variants) {
      blHint.value = `已封 ${d.app_name || val}，按软件名拦截（不限平台），已收录 ${d.variants.length} 种实际写法：${d.variants.join(' / ')}`
    }
    await loadBlacklist()
    loadData()
  } catch (e) {
    ui.toast((e && e.message) || '添加失败', 'error')
  }
}

function pickBlSuggest(it) {
  if (!it) return
  blInput.value = it.name
  blSuggestOpen.value = false
  addBlacklist(it.name)
}

async function removeBlacklist(item) {
  const name = item.app_name
  blRows.value = blRows.value.filter((x) => x.app_name !== name)
  try {
    const d = await removeClientBlacklist(name)
    if (d && d.status && d.status !== 'success') throw new Error(d.message || '删除失败')
    blHint.value = (d && d.message) || `已解除拦截 ${name}`
    loadBlacklist()
    loadAutoEmby()
    loadData()
  } catch (e) {
    ui.toast('删除失败：' + ((e && e.message) || '网络异常'), 'error')
    loadBlacklist()
  }
}

async function onToggleAuto() {
  const next = !autoEmby.enabled
  if (next && !window.confirm('开启后，名字里带 emby 的播放器（网页端除外）会被自动加黑并踢出。\n\n确认开启？')) return
  try {
    const d = await toggleAutoEmby(next)
    if (d && d.status === 'success') {
      autoEmby.enabled = !!d.enabled
      loadAutoEmby()
      loadBlacklist()
      loadData()
    } else ui.toast((d && d.message) || '操作失败', 'error')
  } catch (e) {
    ui.toast('网络异常', 'error')
  }
}

async function onScanAuto() {
  if (scanning.value) return
  scanning.value = true
  try {
    const d = await scanAutoEmby()
    ui.toast((d && d.message) || (d && d.status === 'success' ? '扫描完成' : '扫描失败'), d && d.status === 'success' ? 'success' : 'error')
    loadAutoEmby()
    loadBlacklist()
    loadData()
  } catch (e) {
    ui.toast('网络异常', 'error')
  } finally {
    scanning.value = false
  }
}

async function onExecuteBlock() {
  if (blocking.value) return
  blocking.value = true
  try {
    const d = await executeClientBlock()
    ui.toast((d && d.message) || '已执行', d && d.status === 'success' ? 'success' : 'info', 3600)
    loadData()
  } catch (e) {
    ui.toast('网络异常', 'error')
  } finally {
    blocking.value = false
  }
}

/* ================= 准入策略 ================= */
const policyOpen = ref(false)
const policy = reactive({ mode: 'blacklist', whitelist: 0, blacklist: 0, pending: 0 })
const policyTab = ref('wl')
const wlRows = ref([])
const pendingRows = ref([])
const auditRows = ref([])
const devDenyRows = ref([])
const wlInput = ref('')
const wlSuggest = ref([])
let wlTimer = null
const tabLoading = reactive({ pending: false, audit: false, devdeny: false })

async function loadPolicy() {
  try {
    const d = await fetchClientPolicy()
    Object.assign(policy, d)
  } catch (e) {
    /* 保留当前值 */
  }
}

function openPolicy() {
  policyOpen.value = true
  policyTab.value = 'wl'
  loadPolicy()
  loadWhitelist()
  loadPending()
}

async function switchMode(mode) {
  if (mode === policy.mode) { policyOpen.value = true; return }
  if (mode === 'whitelist') {
    if (!policy.whitelist) {
      if (!window.confirm('白名单现在是空的。\n\n此时切换 = 所有客户端都不放行，在播的人会被立刻踢下线。\n\n建议先点「策略 → 导入现有客户端」。\n\n仍然要切换吗？')) return
    } else if (!window.confirm(`切到白名单模式？\n\n· 只有名单内 ${policy.whitelist} 款客户端能用\n· 名单外的会被立刻踢出，新播放器默认进「待确认」\n\n随时可以拨回黑名单。`)) {
      return
    }
  }
  try {
    const d = await setClientPolicyMode(mode)
    if (d && d.status === 'success') {
      await loadPolicy()
      loadData()
      loadWhitelist()
      ui.toast(mode === 'whitelist' ? '已切到白名单 · 名单外一律拦，新的进待确认' : '已切回黑名单 · 只有命中才拦', 'success')
    } else {
      ui.toast((d && d.message) || '切换失败', 'error')
      loadPolicy()
    }
  } catch (e) {
    ui.toast('网络异常，模式未变', 'error')
    loadPolicy()
  }
}

async function loadWhitelist() {
  try {
    wlRows.value = await fetchClientWhitelist()
  } catch (e) {
    wlRows.value = []
  }
}
async function loadPending() {
  tabLoading.pending = true
  try {
    pendingRows.value = await fetchClientPending()
  } catch (e) {
    pendingRows.value = []
  } finally {
    tabLoading.pending = false
  }
}
async function loadAudit() {
  tabLoading.audit = true
  try {
    auditRows.value = await fetchClientBanAudit()
  } finally {
    tabLoading.audit = false
  }
}
async function loadDevDeny() {
  tabLoading.devdeny = true
  try {
    devDenyRows.value = await fetchClientDeviceDeny()
  } catch (e) {
    devDenyRows.value = []
  } finally {
    tabLoading.devdeny = false
  }
}

function switchTab(tab) {
  policyTab.value = tab
  if (tab === 'pending') loadPending()
  if (tab === 'audit') loadAudit()
  if (tab === 'devdeny') loadDevDeny()
  if (tab === 'wl') loadWhitelist()
}

function onWlInput() {
  const q = wlInput.value.trim()
  clearTimeout(wlTimer)
  if (!q) { wlSuggest.value = []; return }
  wlTimer = setTimeout(async () => {
    const items = await fetchClientAppNames(q, 10)
    wlSuggest.value = items
  }, 180)
}

async function addWl(name) {
  const val = String(name !== undefined ? name : wlInput.value).trim()
  if (!val) return
  try {
    const d = await addClientWhitelist(val)
    if (d && d.status === 'success') {
      wlInput.value = ''
      wlSuggest.value = []
      await loadPolicy()
      loadWhitelist()
      loadData()
    } else {
      ui.toast((d && d.message) || '添加失败', 'error')
    }
  } catch (e) {
    ui.toast('网络异常', 'error')
  }
}

async function removeWl(item) {
  try {
    await removeClientWhitelist(item.app_name)
    await loadPolicy()
    loadWhitelist()
    loadData()
  } catch (e) {
    ui.toast('操作失败', 'error')
  }
}

async function onSeedWl() {
  if (!window.confirm('把当前出现过的所有客户端导入白名单？\n（已在黑名单里的会自动跳过）')) return
  try {
    const d = await seedClientWhitelist()
    if (d && d.status === 'success') {
      ui.toast(d.message || '已导入', 'success')
      await loadPolicy()
      loadWhitelist()
    } else ui.toast((d && d.message) || '导入失败', 'error')
  } catch (e) {
    ui.toast('网络异常', 'error')
  }
}

async function resolvePending(item, action) {
  try {
    const d = await resolveClientPending(item.app_key, action)
    if (!(d && d.status === 'success')) { ui.toast((d && d.message) || '操作失败', 'error'); return }
    await loadPolicy()
    loadPending()
    loadWhitelist()
    loadData()
  } catch (e) {
    ui.toast('网络异常', 'error')
  }
}

async function releaseDeny(item) {
  if (!window.confirm('解除该账号的设备封禁？解除后他的设备可以重新登录。')) return
  try {
    const d = await releaseClientDeviceDeny(item.user_id, item.which || 1)
    ui.toast((d && d.message) || (d && d.status === 'success' ? '已解除' : '解除失败'), d && d.status === 'success' ? 'success' : 'error')
    loadDevDeny()
  } catch (e) {
    ui.toast('解除失败：' + ((e && e.message) || '网络异常'), 'error')
  }
}

onMounted(async () => {
  loadData()
  loadBlacklist()
  loadPolicy()
  setTimeout(loadShared, 900)
  if (location.hash === '#policy') setTimeout(openPolicy, 600)
  if (location.hash === '#shared') setTimeout(() => {
    if (sharedRef.value && sharedRef.value.scrollIntoView) sharedRef.value.scrollIntoView({ block: 'start' })
  }, 4000)
})
</script>

<template>
  <div class="cl">
    <PageHero
      title="终端态势与管控"
      eyebrow="CLIENTS"
      subtitle="分析全服设备，一键阻断异常客户端"
    >
      <template #actions>
        <div class="mode-switch" :data-mode="policy.mode">
          <button type="button" class="mode-opt" :class="{ on: policy.mode === 'blacklist' }" title="黑名单：命中才拦，其余放行" @click="switchMode('blacklist')">
            <i class="fa-solid fa-ban" aria-hidden="true" /> 黑名单
          </button>
          <button type="button" class="mode-opt" :class="{ on: policy.mode === 'whitelist' }" title="白名单：只有名单内放行" @click="switchMode('whitelist')">
            <i class="fa-solid fa-shield-halved" aria-hidden="true" /> 白名单
          </button>
        </div>
        <button type="button" class="hero-btn" title="准入策略 · 白名单管理 · 待确认" @click="openPolicy">
          <i class="fa-solid fa-sliders" aria-hidden="true" /> 策略
        </button>
        <button type="button" class="hero-btn danger" @click="openBlacklist">
          <i class="fa-solid fa-ban" aria-hidden="true" /> 软件黑名单配置
        </button>
      </template>
    </PageHero>

    <div class="stats">
      <div class="ep-card st">
        <div>
          <p class="st-k">历史设备总数</p>
          <b class="st-v">{{ stats.total }}</b>
        </div>
        <span class="st-ic"><i class="fa-solid fa-server" aria-hidden="true" /></span>
      </div>
      <div class="ep-card st">
        <div>
          <p class="st-k">当前在线设备</p>
          <b class="st-v ok">{{ stats.online }}</b>
        </div>
        <span class="st-ic ok"><i class="fa-solid fa-signal" aria-hidden="true" /></span>
      </div>
      <button type="button" class="ep-card st st-click" :class="{ 'is-on': view.blocked }" title="点击查看被拦截的用户与播放器" @click="toggleBlocked">
        <div>
          <p class="st-k">已拦截设备 <span class="hint">· 点击查看</span></p>
          <b class="st-v bad">{{ stats.blocked }}</b>
          <p class="st-sub">看谁被拦、什么播放器</p>
        </div>
        <span class="st-ic bad"><i class="fa-solid fa-ban" aria-hidden="true" /></span>
      </button>
    </div>

    <div class="charts">
      <section class="ep-card chart-card">
        <h3>
          <span><i class="fa-solid fa-chart-pie" aria-hidden="true" /> 生态分布</span>
          <em>点击图块筛选</em>
        </h3>
        <div v-if="!pieSegs.length" class="chart-empty">暂无分布数据</div>
        <div v-else class="donut-wrap">
          <svg class="donut" viewBox="0 0 100 100" role="img" aria-label="客户端生态分布">
            <g transform="rotate(-90 50 50)">
              <circle cx="50" cy="50" r="40" fill="none" stroke="var(--j-card-3)" stroke-width="14" />
              <circle
                v-for="s in pieSegs"
                :key="s.label"
                cx="50"
                cy="50"
                r="40"
                fill="none"
                :stroke="s.color"
                stroke-width="14"
                :stroke-dasharray="s.dash"
                :stroke-dashoffset="s.offset"
                class="seg"
                @click="pickPie(s)"
              >
                <title>{{ s.label }} · {{ s.value }} 台（{{ s.pct }}%）</title>
              </circle>
            </g>
          </svg>
          <ul class="legend">
            <li v-for="s in pieSegs" :key="s.label" @click="pickPie(s)">
              <i :style="{ background: s.color }" />
              <span>{{ s.label }}</span>
              <b class="ep-num">{{ s.value }}</b>
            </li>
          </ul>
        </div>
      </section>

      <section class="ep-card chart-card wide">
        <h3>
          <span><i class="fa-solid fa-ranking-star" aria-hidden="true" /> 历史高频设备 TOP 10</span>
          <em>点击图表筛选</em>
        </h3>
        <div v-if="!barItems.length" class="chart-empty">暂无设备数据</div>
        <div v-else class="bars">
          <button
            v-for="it in barItems"
            :key="it.label"
            type="button"
            class="bar-col"
            :class="{ on: view.device === it.label }"
            :title="`${it.label} · ${it.value} 次`"
            @click="pickBar(it)"
          >
            <span class="bar-val ep-num">{{ it.value }}</span>
            <span class="bar-track"><i :style="{ height: it.h + '%' }" /></span>
            <span class="bar-lb">{{ it.label }}</span>
          </button>
        </div>
      </section>
    </div>

    <section ref="tableRef" class="ep-card table-card">
      <div class="tb-head">
        <div class="tb-title">
          <h3><i class="fa-solid fa-list-ul" aria-hidden="true" /> 全服接入设备列表</h3>
          <span v-if="view.user" class="chip">用户：{{ view.user }}<button type="button" aria-label="清除用户筛选" @click="view.user = ''"><i class="fa-solid fa-xmark" aria-hidden="true" /></button></span>
          <span v-if="view.blocked" class="chip">状态：已拦截<button type="button" aria-label="清除状态筛选" @click="view.blocked = false"><i class="fa-solid fa-xmark" aria-hidden="true" /></button></span>
          <span v-if="view.appQ" class="chip">播放器搜索：{{ view.appQ }}<button type="button" aria-label="清除播放器搜索" @click="view.appQ = ''"><i class="fa-solid fa-xmark" aria-hidden="true" /></button></span>
          <span v-if="view.app" class="chip">播放器：{{ view.app }}<button type="button" aria-label="清除播放器筛选" @click="view.app = ''"><i class="fa-solid fa-xmark" aria-hidden="true" /></button></span>
          <span v-if="view.device" class="chip">设备：{{ view.device }}<button type="button" aria-label="清除设备筛选" @click="view.device = ''"><i class="fa-solid fa-xmark" aria-hidden="true" /></button></span>
        </div>
        <button type="button" class="ep-btn ep-btn--sm" :disabled="loading" @click="loadData">
          <i class="fa-solid fa-rotate" aria-hidden="true" /> 刷新列表
        </button>
      </div>

      <div class="filters">
        <div class="fld">
          <i class="fa-solid fa-user" aria-hidden="true" />
          <input v-model="view.user" list="cl-users" placeholder="按用户筛选…" autocomplete="off" />
          <button v-if="view.user" type="button" class="fx" aria-label="清除" @click="view.user = ''"><i class="fa-solid fa-circle-xmark" aria-hidden="true" /></button>
          <datalist id="cl-users"><option v-for="u in userOptions" :key="u" :value="u" /></datalist>
        </div>
        <div class="fld">
          <i class="fa-solid fa-magnifying-glass" aria-hidden="true" />
          <input v-model="view.appQ" list="cl-apps" placeholder="按播放器搜索…" autocomplete="off" />
          <button v-if="view.appQ" type="button" class="fx" aria-label="清除" @click="view.appQ = ''"><i class="fa-solid fa-circle-xmark" aria-hidden="true" /></button>
          <datalist id="cl-apps"><option v-for="a in appNameOptions" :key="a" :value="a" /></datalist>
        </div>
        <div class="fld">
          <i class="fa-solid fa-compact-disc" aria-hidden="true" />
          <select v-model="view.app">
            <option value="">全部播放器 · {{ devices.length }} 台</option>
            <option v-for="[name, n] in appOptions" :key="name" :value="name">{{ name }} · {{ n }} 台</option>
          </select>
        </div>
        <span v-if="filtering" class="flt-count">筛选出 {{ filtered.length }} 台</span>
      </div>

      <div v-if="error" class="ep-empty">
        <i class="fa-solid fa-circle-exclamation" aria-hidden="true" />
        <span>数据读取失败：{{ error }}</span>
        <button type="button" class="ep-btn ep-btn--sm" @click="loadData">重新加载</button>
      </div>
      <div v-else class="ep-table-wrap">
        <table class="ep-table dev-table">
          <thead>
            <tr>
              <th>最后活动用户</th>
              <th>设备名称 / ID</th>
              <th>使用软件 (AppName)</th>
              <th>最后活动时间</th>
              <th class="r">授权状态</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="loading && !devices.length">
              <td colspan="5" class="td-state"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true" /> 正在提取终端指纹信息…</td>
            </tr>
            <tr v-else-if="!paged.length">
              <td colspan="5" class="td-state">
                <i class="fa-solid" :class="filtering ? 'fa-magnifying-glass' : 'fa-ghost'" aria-hidden="true" />
                {{ filtering ? '没有符合条件的设备' : '还没有设备接入记录' }}
                <button v-if="filtering" type="button" class="link" @click="clearFilter">清空筛选</button>
              </td>
            </tr>
            <template v-else>
              <tr v-for="d in paged" :key="d.name + d.last_user">
                <td>
                  <span class="u-cell"><span class="u-ic"><i class="fa-solid fa-user" aria-hidden="true" /></span><b>{{ d.last_user }}</b></span>
                </td>
                <td>
                  <span class="dev-cell">
                    <i class="dot" :class="{ live: d.is_active }" />
                    <span class="dev-name" :title="d.name">{{ d.name }}</span>
                  </span>
                </td>
                <td><span class="app-tag ep-num">{{ d.app_name }}</span></td>
                <td class="ep-num time">{{ d.last_active }}</td>
                <td class="r">
                  <span class="verdict" :class="verdict(d).cls"><i class="fa-solid" :class="verdict(d).icon" aria-hidden="true" /> {{ verdict(d).text }}</span>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>

      <div v-if="!error && filtered.length" class="tb-foot">
        <span class="pg-info">
          {{ filtering ? '筛选出' : '共' }} <b class="ep-num">{{ filtered.length }}</b> 台<template v-if="filtering"> / {{ devices.length }}</template>
          · 第 {{ (curPage - 1) * PAGE_SIZE + 1 }}–{{ Math.min(curPage * PAGE_SIZE, filtered.length) }} 条
        </span>
        <div class="pg-btns">
          <button type="button" class="pg" :disabled="curPage <= 1" aria-label="上一页" @click="gotoPage(curPage - 1)">
            <i class="fa-solid fa-chevron-left" aria-hidden="true" />
          </button>
          <template v-for="p in pageList" :key="p">
            <span v-if="p === '…'" class="pg-dots">…</span>
            <button v-else type="button" class="pg" :class="{ on: p === curPage }" :disabled="p === curPage" @click="gotoPage(p)">{{ p }}</button>
          </template>
          <button type="button" class="pg" :disabled="curPage >= totalPages" aria-label="下一页" @click="gotoPage(curPage + 1)">
            <i class="fa-solid fa-chevron-right" aria-hidden="true" />
          </button>
        </div>
      </div>
    </section>

    <!-- 共享号检测 -->
    <section id="shared" ref="sharedRef" class="ep-card shared">
      <div class="sh-head">
        <div>
          <h3><i class="fa-solid fa-user-group" aria-hidden="true" /> 共享号检测</h3>
          <p>常规 + 追新两台 Emby 合并统计；同一账号合计同时播放设备超过 2 台并持续 10 分钟以上，按设备去重，暂停与浏览不计入</p>
        </div>
        <div class="sh-tools">
          <select v-model="sharedDays" class="ep-input sm" @change="loadShared">
            <option value="1">近 24 小时</option>
            <option value="3">近 3 天</option>
            <option value="7">近 7 天</option>
          </select>
          <button type="button" class="ep-btn ep-btn--sm" :disabled="sharedLoading" @click="loadShared">
            <i class="fa-solid fa-rotate" aria-hidden="true" /> 刷新
          </button>
        </div>
      </div>
      <div v-if="sharedLoading" class="sh-state"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true" /> 正在分析账号共享情况…</div>
      <div v-else-if="sharedError" class="sh-state bad">{{ sharedError }}</div>
      <div v-else-if="!sharedRows.length" class="sh-state">
        <i class="fa-solid fa-circle-check" aria-hidden="true" />
        近 {{ sharedDays }} 天没有发现合计同时播放超 2 台的账号
      </div>
      <div v-else class="sh-list">
        <div v-for="(it, i) in sharedRows" :key="it.username + i" class="sh-item" :class="it.risk">
          <div class="sh-row">
            <div class="sh-who">
              <span class="risk">{{ RISK_TEXT[it.risk] || '低' }}</span>
              <b>{{ it.username }}</b>
              <span v-for="s in (it.servers || ['1'])" :key="s" class="tag">{{ srvLabel(s) }}</span>
            </div>
            <div class="sh-nums">
              <span>同时 <b class="ep-num">{{ it.max_devs }}</b> 台</span>
              <span>连续 <b class="ep-num">{{ it.run_minutes }}</b> 分钟</span>
              <span class="hide-sm">累计设备 <b class="ep-num">{{ it.dev_total }}</b></span>
            </div>
          </div>
          <div class="sh-row sub">
            <span class="ep-num sh-time">{{ it.first_hot || '' }} ~ {{ it.last_hot || '' }}</span>
            <div class="sh-tags">
              <span v-for="(x, j) in (it.ips || [])" :key="'ip' + j" class="tag mono">{{ x.ip }}</span>
              <span v-for="(c, j) in (it.clients || [])" :key="'c' + j" class="tag leaf">{{ c.name }} ×{{ c.devices }}</span>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- 准入策略弹层 -->
    <ModalSheet v-model="policyOpen" title="客户端准入策略" size="lg">
      <div class="pm">
        <div class="pm-sec">
          <div class="pm-row">
            <p class="pm-k">管控模式</p>
            <span class="pm-stat ep-num">白 {{ policy.whitelist }} · 黑 {{ policy.blacklist }} · 待 {{ policy.pending }}</span>
          </div>
          <div class="pm-modes">
            <button type="button" :class="{ on: policy.mode === 'blacklist' }" @click="switchMode('blacklist')">黑名单模式</button>
            <button type="button" class="wl" :class="{ on: policy.mode === 'whitelist' }" @click="switchMode('whitelist')">白名单模式</button>
          </div>
          <p class="pm-desc">{{ MODE_DESC[policy.mode] }}</p>
        </div>

        <div class="pm-tabs">
          <button type="button" :class="{ on: policyTab === 'wl' }" @click="switchTab('wl')">白名单 <em>{{ policy.whitelist }}</em></button>
          <button type="button" :class="{ on: policyTab === 'pending' }" @click="switchTab('pending')">待确认 <em>{{ policy.pending }}</em></button>
          <button type="button" :class="{ on: policyTab === 'audit' }" @click="switchTab('audit')">拦截记录 <em>{{ auditRows.length }}</em></button>
          <button type="button" :class="{ on: policyTab === 'devdeny' }" @click="switchTab('devdeny')">设备封禁 <em>{{ devDenyRows.length }}</em></button>
        </div>

        <!-- 白名单 -->
        <div v-if="policyTab === 'wl'" class="pm-panel">
          <div class="wl-add">
            <div class="wl-in">
              <input v-model="wlInput" class="ep-input" placeholder="输入软件名，如 VidHub" autocomplete="off" @input="onWlInput" @keyup.enter="addWl()" />
              <ul v-if="wlSuggest.length" class="sugg">
                <li v-for="it in wlSuggest" :key="it.name" @mousedown.prevent="addWl(it.name)">
                  <b>{{ it.name }}</b><span class="ep-num">{{ it.count }}</span>
                </li>
              </ul>
            </div>
            <button type="button" class="ep-btn ep-btn--primary" @click="addWl()">放行</button>
          </div>
          <div class="pm-note">
            <p>白名单模式下，<b>只有名单内放行</b>；新客户端会被踢进「待确认」。</p>
            <button type="button" class="seed" @click="onSeedWl">导入现有客户端</button>
          </div>
          <div v-if="!wlRows.length" class="pm-empty">白名单为空。点「导入现有客户端」把当前在用的都放行。</div>
          <ul v-else class="pm-list">
            <li v-for="it in wlRows" :key="it.app_name" class="li-wl">
              <span class="li-main">
                <b><i class="fa-solid fa-circle-check" aria-hidden="true" /> {{ it.display || it.app_name }}</b>
                <em v-if="(it.variants || []).filter(v => v && v !== it.display).length">{{ (it.variants || []).filter(v => v && v !== it.display).join(' · ') }}</em>
              </span>
              <button type="button" class="li-del" aria-label="移出白名单" @click="removeWl(it)"><i class="fa-solid fa-trash" aria-hidden="true" /></button>
            </li>
          </ul>
        </div>

        <!-- 待确认 -->
        <div v-else-if="policyTab === 'pending'" class="pm-panel">
          <p class="pm-tip">白名单模式下被拒、且不在黑名单里的客户端。放行后立即恢复；封禁会写入黑名单。</p>
          <div v-if="tabLoading.pending" class="pm-empty">读取中…</div>
          <div v-else-if="!pendingRows.length" class="pm-empty">没有待确认的新客户端。</div>
          <ul v-else class="pm-list">
            <li v-for="it in pendingRows" :key="it.app_key" class="li-pd">
              <span class="li-main">
                <b>{{ it.app_name || it.app_key }}</b>
                <em class="ep-num">{{ it.app_key }} · 最近 {{ String(it.last_seen || '').replace('T', ' ') }}</em>
              </span>
              <span class="li-acts">
                <button type="button" class="ok" @click="resolvePending(it, 'allow')">放行</button>
                <button type="button" class="bad" @click="resolvePending(it, 'block')">封禁</button>
              </span>
            </li>
          </ul>
        </div>

        <!-- 拦截记录 -->
        <div v-else-if="policyTab === 'audit'" class="pm-panel">
          <p class="pm-tip">命中名单并<b>真实踢出</b>的播放会话。只看数据不播放不会记录；同一会话 5 分钟内只记一次。</p>
          <div v-if="tabLoading.audit" class="pm-empty">读取中…</div>
          <div v-else-if="!auditRows.length" class="pm-empty">暂无拦截记录（只有命中名单且正在播放的会话才会被拦截）</div>
          <ul v-else class="pm-list">
            <li v-for="(it, i) in auditRows" :key="i" class="li-au">
              <div class="au-top">
                <b><i class="fa-solid fa-ban" aria-hidden="true" /> {{ it.client || '未知客户端' }}</b>
                <span class="ep-num au-time">{{ String(it.created_at || '').replace('T', ' ') }}</span>
              </div>
              <div class="au-meta">
                {{ it.username || '未知用户' }} · {{ it.device || '未知设备' }}<template v-if="it.device_id"> · <span class="ep-num">{{ String(it.device_id).slice(0, 12) }}</span></template>
              </div>
              <div class="au-foot">
                <span class="reason">{{ REASON_TEXT[it.reason] || it.reason || '拦截' }}</span>
                <span class="src">来源 {{ it.source || 'enforcer' }}</span>
              </div>
            </li>
          </ul>
        </div>

        <!-- 设备封禁 -->
        <div v-else class="pm-panel">
          <p class="pm-tip">
            被踢的客户端会落到<b>设备级封禁</b>（写进该账号的 Emby 设备白名单），重连也进不来。
            仅封被踢的那一台，该账号其它设备照常可用。要恢复请点「解除整个账号」。
          </p>
          <div v-if="tabLoading.devdeny" class="pm-empty">读取中…</div>
          <div v-else-if="!devDenyRows.length" class="pm-empty">暂无设备封禁记录。命中黑名单并成功踢出的客户端会出现在这里。</div>
          <ul v-else class="pm-list">
            <li v-for="(it, i) in devDenyRows" :key="it.user_id + i" class="li-dn">
              <div class="dn-top">
                <b><i class="fa-solid fa-mobile-screen" aria-hidden="true" /> {{ it.name || it.user_id }}</b>
                <button type="button" class="release" @click="releaseDeny(it)">解除整个账号</button>
              </div>
              <div class="dn-devs">
                <span v-for="(x, j) in (it.devices || [])" :key="j" class="ep-num">{{ x }}</span>
              </div>
              <div v-if="it.locked_all" class="dn-warn"><i class="fa-solid fa-triangle-exclamation" aria-hidden="true" /> 该账号已整号禁连（找不到可放行的其它设备）</div>
            </li>
          </ul>
        </div>
      </div>
      <template #footer>
        <button type="button" class="ep-btn ep-btn--block" @click="policyOpen = false">关闭</button>
      </template>
    </ModalSheet>

    <!-- 黑名单弹层 -->
    <ModalSheet v-model="blOpen" title="软件黑名单配置" size="md">
      <div class="bl">
        <div class="auto">
          <div class="auto-row">
            <span class="auto-t">
              <b><i class="fa-solid fa-robot" aria-hidden="true" /> 自动拦截「名字带 emby 的播放器」</b>
              <em>名字里含 emby 的客户端（TVXEmby / qEmby / Emby for Android…）自动进黑名单并被踢；网页端（Emby Web）豁免。</em>
            </span>
            <button type="button" class="auto-sw" :class="{ on: autoEmby.enabled }" @click="onToggleAuto">{{ autoEmby.enabled ? '已开启' : '已关闭' }}</button>
          </div>
          <div class="auto-foot">
            <span class="ep-num">{{ autoEmby.enabled ? `已自动登记 ${autoEmby.count} 款 emby 系播放器 · 守护线程每分钟补扫` : '已关闭 · 只按手动名单拦截' }}</span>
            <button type="button" class="mini" :disabled="scanning" @click="onScanAuto">立即扫一遍并踢出</button>
          </div>
        </div>

        <div class="bl-add">
          <div class="bl-in">
            <i class="fa-solid fa-shield-virus" aria-hidden="true" />
            <input v-model="blInput" placeholder="输入关键词自动匹配，如 vid / hill / 文件" autocomplete="off" @input="onBlInput" @keyup.escape="blSuggestOpen = false" @keyup.enter="blSuggestOpen ? null : addBlacklist()" />
            <ul v-if="blSuggestOpen" class="sugg bl-sugg">
              <li v-if="!blSuggest.length" class="none">没有匹配的软件，可直接点「添加拦截」按输入名封禁</li>
              <li v-for="it in blSuggest" :key="it.name" @mousedown.prevent="pickBlSuggest(it)">
                <span class="sg-top"><b>{{ it.name }}<em v-if="it.blocked">已封</em></b><span class="ep-num">{{ it.count }} 次</span></span>
                <span class="sg-vars">
                  <span v-for="v in (it.variants || []).slice(0, 4)" :key="v">{{ v }}</span>
                  <em v-if="(it.variant_count || 0) > 4">+{{ it.variant_count - 4 }}</em>
                </span>
              </li>
            </ul>
          </div>
          <button type="button" class="ep-btn ep-btn--primary" @click="addBlacklist()">添加拦截</button>
        </div>
        <p class="bl-hint">{{ blHint }}</p>

        <p class="bl-k">当前已封杀名单</p>
        <div v-if="blLoading && !blRows.length" class="pm-empty">读取中…</div>
        <div v-else-if="!blRows.length" class="pm-empty">暂无拦截软件</div>
        <ul v-else class="pm-list bl-list">
          <li v-for="item in blRows" :key="item.app_name" class="li-bl">
            <span class="li-main">
              <b>
                <i class="fa-solid fa-shield-virus" aria-hidden="true" /> {{ item.display || item.app_name }}
                <em class="cnt">{{ variantList(item).length > 1 ? `已收录 ${variantList(item).length} 种写法` : '全部写法一并拦截' }}</em>
              </b>
              <em class="vars">{{ variantList(item).join(' · ') }}</em>
            </span>
            <button type="button" class="li-del" title="解除拦截" aria-label="解除拦截" @click="removeBlacklist(item)">
              <i class="fa-solid fa-trash" aria-hidden="true" />
            </button>
          </li>
        </ul>

        <div class="warn-box">
          <div class="warn-t"><i class="fa-solid fa-triangle-exclamation" aria-hidden="true" /> 高危操作警告</div>
          <p>执行阻断将<strong>物理注销</strong>名单内所有客户端在服务端的登录凭证。<br />将来即使移出黑名单，对方仍需重新登录方可恢复！</p>
        </div>
      </div>
      <template #footer>
        <button type="button" class="ep-btn ep-btn--danger ep-btn--block ep-btn--lg" :disabled="blocking" @click="onExecuteBlock">
          <i class="fa-solid" :class="blocking ? 'fa-spinner fa-spin' : 'fa-bolt'" aria-hidden="true" />
          {{ blocking ? '雷达扫荡中…' : '全服强制扫荡并阻断' }}
        </button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.cl { max-width: 1280px; color: var(--j-ink); }

.mode-switch { display: inline-flex; gap: 3px; padding: 3px; border-radius: 999px; background: rgba(255, 255, 255, .16); }
.mode-opt {
  display: inline-flex; align-items: center; gap: 5px; height: 30px; padding: 0 12px;
  border: 0; border-radius: 999px; background: transparent; color: rgba(255, 255, 255, .88);
  font-size: 12px; font-weight: 700;
}
.mode-opt.on { background: rgba(255, 255, 255, .94); color: #1E241F; }
.hero-btn {
  display: inline-flex; align-items: center; gap: 6px; height: 34px; padding: 0 14px;
  border: 1px solid rgba(255, 255, 255, .28); border-radius: 999px; background: rgba(255, 255, 255, .14);
  color: #FBF7EE; font-size: 12.5px; font-weight: 700;
}
.hero-btn:hover { background: rgba(255, 255, 255, .24); }
.hero-btn.danger { background: rgba(220, 38, 38, .22); border-color: rgba(255, 160, 160, .45); }

.stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-bottom: 12px; }
.st { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 16px; text-align: left; }
.st-click { cursor: pointer; }
.st-click.is-on { box-shadow: 0 0 0 2px var(--j-danger), var(--j-shadow-card); }
.st-k { font-size: 11px; font-weight: 800; letter-spacing: .08em; text-transform: uppercase; color: var(--j-ink-4); }
.st-k .hint { color: var(--j-danger); text-transform: none; letter-spacing: 0; }
.st-v { display: block; margin-top: 4px; font-size: 28px; font-weight: 800; font-variant-numeric: tabular-nums; line-height: 1.1; }
.st-v.ok { color: #16a34a; }
.st-v.bad { color: var(--j-danger); }
.st-sub { margin-top: 3px; font-size: 11px; color: var(--j-ink-4); }
.st-ic {
  width: 44px; height: 44px; flex: 0 0 auto; border-radius: 12px; display: inline-flex; align-items: center; justify-content: center;
  background: var(--j-card-3); color: var(--j-ink-3); font-size: 17px;
}
.st-ic.ok { background: rgba(22, 163, 74, .12); color: #16a34a; }
.st-ic.bad { background: var(--j-danger-soft, #fdf0f0); color: var(--j-danger); }

.charts { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 2fr); gap: 12px; margin-bottom: 12px; }
.chart-card { padding: 16px; display: flex; flex-direction: column; min-width: 0; }
.chart-card h3 { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 14px; font-weight: 800; margin-bottom: 10px; }
.chart-card h3 span { display: inline-flex; align-items: center; gap: 7px; }
.chart-card h3 i { color: var(--j-leaf-deep); font-size: 12px; }
.chart-card h3 em { font-style: normal; font-size: 10.5px; font-weight: 500; color: var(--j-ink-4); }
.chart-empty { padding: 48px 0; text-align: center; font-size: 12px; color: var(--j-ink-4); }

.donut-wrap { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
.donut { width: 168px; height: 168px; flex: 0 0 auto; }
.donut .seg { cursor: pointer; transition: stroke-width .15s ease; }
.donut .seg:hover { stroke-width: 17; }
.legend { list-style: none; margin: 0; padding: 0; flex: 1 1 120px; display: flex; flex-direction: column; gap: 5px; min-width: 110px; }
.legend li { display: flex; align-items: center; gap: 7px; font-size: 11.5px; font-weight: 700; color: var(--j-ink-2); cursor: pointer; }
.legend li:hover { color: var(--j-leaf-deep); }
.legend i { width: 9px; height: 9px; border-radius: 50%; flex: 0 0 auto; }
.legend span { flex: 1 1 auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.legend b { font-size: 11.5px; color: var(--j-ink-3); }

.bars { display: flex; align-items: stretch; gap: 8px; height: 208px; overflow-x: auto; padding-bottom: 2px; }
.bar-col {
  flex: 1 1 0; min-width: 44px; display: flex; flex-direction: column; align-items: center; gap: 4px;
  border: 0; background: transparent; padding: 0;
}
.bar-col.on .bar-track i { background: #d97706; }
.bar-val { font-size: 10px; font-weight: 700; color: var(--j-ink-4); }
.bar-track { flex: 1 1 auto; width: 100%; max-width: 34px; display: flex; align-items: flex-end; }
.bar-track i { display: block; width: 100%; border-radius: 6px 6px 0 0; background: #f59e0b; transition: height .25s ease; }
.bar-col:hover .bar-track i { background: #d97706; }
.bar-lb { font-size: 10px; color: var(--j-ink-3); max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }

.table-card { padding: 0; overflow: hidden; margin-bottom: 12px; }
.tb-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 14px 16px; border-bottom: 1px solid var(--j-line-soft); }
.tb-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.tb-title h3 { display: inline-flex; align-items: center; gap: 7px; font-size: 14px; font-weight: 800; }
.tb-title h3 i { color: var(--j-ink-4); font-size: 13px; }
.chip {
  display: inline-flex; align-items: center; gap: 4px; padding: 3px 8px; border-radius: 8px;
  background: var(--j-leaf-soft); color: var(--j-leaf-deep); font-size: 11px; font-weight: 700;
}
.chip button { border: 0; background: transparent; color: inherit; font-size: 10px; padding: 0 2px; }

.filters { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 12px 16px; border-bottom: 1px solid var(--j-line-soft); }
.fld { position: relative; flex: 1 1 180px; min-width: 150px; }
.fld > i { position: absolute; left: 10px; top: 50%; transform: translateY(-50%); font-size: 11px; color: var(--j-ink-4); pointer-events: none; }
.fld input, .fld select {
  width: 100%; height: 36px; padding: 0 30px 0 30px; border: 1px solid var(--j-line); border-radius: 12px;
  background: var(--j-card-2); color: var(--j-ink); font-size: 12px; font-weight: 700; outline: none;
}
.fld input:focus, .fld select:focus { border-color: var(--j-leaf-deep); }
.fld .fx { position: absolute; right: 6px; top: 50%; transform: translateY(-50%); width: 22px; height: 22px; border: 0; background: transparent; color: var(--j-ink-4); font-size: 11px; }
.flt-count { font-size: 11px; font-weight: 700; color: var(--j-ink-3); }

.dev-table { min-width: 760px; }
.dev-table .r { text-align: right; }
.td-state { padding: 48px 16px; text-align: center; font-size: 12.5px; font-weight: 700; color: var(--j-ink-4); }
.td-state i { margin-right: 6px; }
.link { margin-left: 8px; border: 0; background: transparent; color: var(--j-leaf-deep); font-size: 11.5px; font-weight: 800; text-decoration: underline; }

.u-cell { display: inline-flex; align-items: center; gap: 8px; }
.u-ic {
  width: 24px; height: 24px; border-radius: 7px; display: inline-flex; align-items: center; justify-content: center;
  background: var(--j-card-3); color: var(--j-ink-3); font-size: 9px; flex: 0 0 auto;
}
.u-cell b { font-weight: 700; }
.dev-cell { display: inline-flex; align-items: center; gap: 7px; max-width: 240px; }
.dot { width: 6px; height: 6px; border-radius: 50%; background: var(--j-line-strong, #c9cec7); flex: 0 0 auto; }
.dot.live { background: #22c55e; box-shadow: 0 0 6px rgba(34, 197, 94, .6); }
.dev-name { font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.app-tag {
  display: inline-block; padding: 3px 8px; border-radius: 7px; background: var(--j-leaf-soft);
  color: var(--j-leaf-deep); font-size: 11px; font-weight: 700; white-space: nowrap;
}
.time { font-size: 11px; color: var(--j-ink-3); white-space: nowrap; }
.verdict { display: inline-flex; align-items: center; gap: 4px; font-size: 11px; font-weight: 700; white-space: nowrap; }
.verdict.ok { color: #16a34a; }
.verdict.warn { padding: 2px 7px; border-radius: 6px; background: var(--j-warn-soft); color: var(--j-warn); }
.verdict.bad { padding: 2px 7px; border-radius: 6px; background: var(--j-danger-soft, #fdf0f0); color: var(--j-danger); }

.tb-foot { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 11px 16px; border-top: 1px solid var(--j-line-soft); }
.pg-info { font-size: 11.5px; font-weight: 700; color: var(--j-ink-3); }
.pg-btns { display: flex; align-items: center; gap: 4px; }
.pg {
  min-width: 30px; height: 30px; padding: 0 8px; border: 0; border-radius: 9px; background: transparent;
  color: var(--j-ink-3); font-size: 11.5px; font-weight: 800;
}
.pg:hover:not([disabled]) { background: var(--j-card-3); }
.pg.on { background: var(--j-leaf-deep); color: #FBF7EE; }
.pg[disabled] { opacity: .45; }
.pg-dots { padding: 0 3px; font-size: 11px; color: var(--j-ink-4); }

/* 共享号 */
.shared { padding: 0; overflow: hidden; }
.sh-head { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 10px; padding: 14px 16px; border-bottom: 1px solid var(--j-line-soft); }
.sh-head h3 { display: inline-flex; align-items: center; gap: 7px; font-size: 14px; font-weight: 800; }
.sh-head h3 i { color: var(--j-ink-4); font-size: 13px; }
.sh-head p { margin-top: 5px; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.55; max-width: 720px; }
.sh-tools { display: flex; align-items: center; gap: 8px; }
.ep-input.sm { height: 34px; padding: 0 10px; font-size: 12px; width: auto; }
.sh-state { padding: 34px 16px; text-align: center; font-size: 12px; color: var(--j-ink-3); }
.sh-state i { margin-right: 6px; }
.sh-state.bad { color: var(--j-danger); }
.sh-state i.fa-circle-check { display: block; font-size: 22px; color: var(--j-leaf); margin-bottom: 6px; }
.sh-list { padding: 12px 16px; display: flex; flex-direction: column; gap: 8px; }
.sh-item { padding: 12px 14px; border-radius: 14px; border: 1px solid var(--j-line); background: var(--j-card-2); }
.sh-item.high { border-color: rgba(220, 38, 38, .3); background: var(--j-danger-soft, #fdf4f4); }
.sh-item.medium { border-color: rgba(180, 130, 20, .3); background: var(--j-warn-soft); }
.sh-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
.sh-row.sub { margin-top: 8px; }
.sh-who { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; min-width: 0; }
.sh-who b { font-size: 13px; font-weight: 800; }
.risk { padding: 2px 8px; border-radius: 8px; font-size: 10.5px; font-weight: 800; }
.sh-item.high .risk { background: #fee2e2; color: #dc2626; }
.sh-item.medium .risk { background: #fef3c7; color: #b45309; }
.sh-item.low .risk { background: var(--j-card-3); color: var(--j-ink-3); }
.tag { padding: 2px 7px; border-radius: 7px; background: var(--j-card-3); color: var(--j-ink-3); font-size: 10px; font-weight: 700; }
.tag.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.tag.leaf { background: var(--j-leaf-soft); color: var(--j-leaf-deep); }
.sh-nums { display: flex; align-items: center; gap: 12px; font-size: 11px; color: var(--j-ink-3); white-space: nowrap; }
.sh-nums b { color: var(--j-ink); }
.sh-time { font-size: 10.5px; color: var(--j-ink-4); white-space: nowrap; }
.sh-tags { display: flex; flex-wrap: wrap; gap: 4px; justify-content: flex-end; }

/* 策略弹层 */
.pm { display: flex; flex-direction: column; gap: 12px; }
.pm-sec { padding-bottom: 12px; border-bottom: 1px solid var(--j-line-soft); }
.pm-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.pm-k { font-size: 11px; font-weight: 800; letter-spacing: .08em; text-transform: uppercase; color: var(--j-ink-4); }
.pm-stat { font-size: 10.5px; color: var(--j-ink-4); }
.pm-modes { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px; }
.pm-modes button {
  height: 40px; border: 1px solid var(--j-line); border-radius: 12px; background: var(--j-card-2);
  color: var(--j-ink-3); font-size: 12.5px; font-weight: 800;
}
.pm-modes button.on { background: #b45309; color: #fff; border-color: #b45309; }
.pm-modes button.on.wl { background: #16a34a; border-color: #16a34a; }
.pm-desc { margin-top: 8px; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.55; }
.pm-tabs { display: flex; gap: 2px; border-bottom: 1px solid var(--j-line-soft); overflow-x: auto; }
.pm-tabs button {
  height: 36px; padding: 0 12px; border: 0; border-bottom: 2px solid transparent; background: transparent;
  color: var(--j-ink-4); font-size: 12px; font-weight: 800; white-space: nowrap;
}
.pm-tabs button.on { border-bottom-color: var(--j-leaf-deep); color: var(--j-leaf-deep); }
.pm-tabs em { font-style: normal; font-size: 10px; opacity: .75; }
.pm-panel { padding-top: 4px; }
.pm-tip { margin-top: 4px; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.6; }
.pm-empty { padding: 26px 8px; text-align: center; font-size: 12px; color: var(--j-ink-4); }
.pm-list { list-style: none; margin: 10px 0 0; padding: 0; display: flex; flex-direction: column; gap: 7px; max-height: 320px; overflow-y: auto; }
.pm-list li { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 9px 11px; border-radius: 12px; }
.li-main { min-width: 0; display: flex; flex-direction: column; gap: 3px; }
.li-main b { display: inline-flex; align-items: center; gap: 5px; flex-wrap: wrap; font-size: 12px; font-weight: 800; word-break: break-all; }
.li-main b i { font-size: 10px; opacity: .75; }
.li-main em { font-style: normal; font-size: 10px; color: var(--j-ink-4); word-break: break-all; }
.li-del { flex: 0 0 auto; width: 28px; height: 28px; border: 0; border-radius: 8px; background: transparent; color: var(--j-ink-4); font-size: 11px; }
.li-del:hover { color: var(--j-danger); background: var(--j-danger-soft, #fdf0f0); }

.wl-add, .bl-add { display: flex; gap: 8px; }
.wl-in, .bl-in { position: relative; flex: 1 1 auto; min-width: 0; }
.wl-in .ep-input, .bl-in input { width: 100%; }
.sugg {
  list-style: none; margin: 6px 0 0; padding: 0; position: absolute; left: 0; right: 0; top: 100%;
  z-index: 30; max-height: 220px; overflow-y: auto; border-radius: 12px; background: var(--j-card);
  border: 1px solid var(--j-line); box-shadow: var(--j-shadow-pop);
}
.sugg li { padding: 8px 12px; font-size: 12px; cursor: pointer; border-bottom: 1px solid var(--j-line-soft); }
.sugg li:last-child { border-bottom: 0; }
.sugg li:hover { background: var(--j-leaf-soft); }
.sugg li.none { cursor: default; color: var(--j-ink-4); }
.wl-in .sugg li { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.wl-in .sugg span { font-size: 10.5px; color: var(--j-ink-4); }
.sg-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.sg-top b { font-weight: 800; display: inline-flex; align-items: center; gap: 5px; }
.sg-top em { font-style: normal; font-size: 10px; color: var(--j-danger); font-weight: 800; }
.sg-top span { font-size: 10.5px; color: var(--j-ink-4); }
.sg-vars { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
.sg-vars span { padding: 1px 6px; border-radius: 5px; background: var(--j-card-3); color: var(--j-ink-3); font-size: 10px; font-weight: 600; }
.sg-vars em { font-style: normal; font-size: 10px; color: var(--j-ink-4); }
.pm-note { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 10px; }
.pm-note p { font-size: 11px; color: var(--j-ink-4); line-height: 1.5; }
.pm-note b { color: var(--j-ink-2); }
.seed { flex: 0 0 auto; height: 30px; padding: 0 11px; border: 1px solid var(--j-line); border-radius: 9px; background: var(--j-card-2); color: var(--j-leaf-deep); font-size: 11px; font-weight: 800; }

.li-wl { background: rgba(22, 163, 74, .08); border: 1px solid rgba(22, 163, 74, .2); }
.li-wl b { color: var(--j-leaf-deep); }
.li-pd { background: var(--j-warn-soft); border: 1px solid rgba(180, 130, 20, .25); }
.li-acts { display: flex; gap: 6px; flex: 0 0 auto; }
.li-acts button { height: 28px; padding: 0 10px; border: 0; border-radius: 9px; font-size: 11px; font-weight: 800; color: #fff; }
.li-acts .ok { background: #16a34a; }
.li-acts .bad { background: var(--j-danger); }
.li-au, .li-dn { flex-direction: column; align-items: stretch; gap: 5px; background: var(--j-card-2); border: 1px solid var(--j-line-soft); }
.au-top, .dn-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.au-top b, .dn-top b { font-size: 12px; font-weight: 800; color: var(--j-danger); display: inline-flex; align-items: center; gap: 5px; word-break: break-all; }
.au-time { font-size: 10px; color: var(--j-ink-4); white-space: nowrap; }
.au-meta { font-size: 10.5px; color: var(--j-ink-3); }
.au-foot { display: flex; align-items: center; gap: 7px; font-size: 10px; }
.reason { padding: 1px 7px; border-radius: 5px; background: var(--j-danger-soft, #fdf0f0); color: var(--j-danger); font-weight: 800; }
.src { color: var(--j-ink-4); }
.dn-top b { color: var(--j-danger); }
.release { flex: 0 0 auto; height: 26px; padding: 0 9px; border: 1px solid var(--j-line); border-radius: 8px; background: var(--j-card); color: var(--j-ink-2); font-size: 10.5px; font-weight: 800; }
.dn-devs { display: flex; flex-wrap: wrap; gap: 4px; }
.dn-devs span { padding: 1px 6px; border-radius: 5px; background: var(--j-danger-soft, #fdf0f0); color: var(--j-danger); font-size: 10px; }
.dn-warn { font-size: 10.5px; font-weight: 700; color: var(--j-warn); }

/* 黑名单弹层 */
.bl { display: flex; flex-direction: column; gap: 12px; }
.auto { padding: 12px; border-radius: 14px; background: var(--j-warn-soft); border: 1px solid rgba(180, 130, 20, .25); }
.auto-row { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.auto-t b { display: block; font-size: 12.5px; font-weight: 800; color: var(--j-warn); }
.auto-t b i { margin-right: 4px; }
.auto-t em { display: block; margin-top: 4px; font-style: normal; font-size: 10.5px; line-height: 1.55; color: var(--j-ink-3); }
.auto-sw {
  flex: 0 0 auto; height: 32px; padding: 0 12px; border-radius: 10px; border: 1px solid var(--j-line);
  background: var(--j-card-2); color: var(--j-ink-3); font-size: 12px; font-weight: 800;
}
.auto-sw.on { background: #d97706; border-color: #b45309; color: #fff; }
.auto-foot { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 10px; }
.auto-foot > span { font-size: 10px; color: var(--j-ink-4); }
.mini { flex: 0 0 auto; height: 28px; padding: 0 9px; border: 1px solid var(--j-line); border-radius: 8px; background: var(--j-card); color: var(--j-ink-2); font-size: 11px; font-weight: 700; }
.bl-in > i { position: absolute; left: 12px; top: 50%; transform: translateY(-50%); font-size: 12px; color: var(--j-ink-4); }
.bl-in input { padding-left: 34px; }
.bl-hint { font-size: 11px; color: var(--j-ink-4); line-height: 1.6; }
.bl-k { font-size: 10.5px; font-weight: 800; letter-spacing: .1em; text-transform: uppercase; color: var(--j-ink-4); }
.bl-list { margin-top: 0; }
.li-bl { background: var(--j-danger-soft, #fdf6f6); border: 1px solid rgba(220, 38, 38, .22); }
.li-bl b { color: var(--j-danger); }
.li-bl .cnt { padding: 1px 6px; border-radius: 5px; background: rgba(220, 38, 38, .12); color: var(--j-danger); font-size: 9.5px; font-weight: 800; }
.li-bl .vars { font-size: 10px; color: var(--j-ink-3); }
.warn-box { padding: 12px 14px; border-radius: 14px; background: var(--j-danger-soft, #fdf6f6); border: 1px solid rgba(220, 38, 38, .25); }
.warn-t { font-size: 12px; font-weight: 800; letter-spacing: .06em; color: var(--j-danger); }
.warn-t i { margin-right: 5px; }
.warn-box p { margin-top: 5px; font-size: 11.5px; line-height: 1.6; color: var(--j-ink-2); }
.warn-box strong { font-weight: 800; color: var(--j-danger); }

@media (max-width: 900px) {
  .charts { grid-template-columns: 1fr; }
  .bars { height: 180px; }
}
@media (max-width: 640px) {
  .stats { grid-template-columns: 1fr; }
  .hide-sm { display: none; }
  .sh-nums { gap: 8px; }
  .sh-tags { justify-content: flex-start; }
}
</style>
