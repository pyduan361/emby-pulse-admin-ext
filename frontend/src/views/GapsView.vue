<script setup>
/**
 * 缺集管理（管理端）：/api/gaps/diagnose、/api/gaps/scan/{progress,start,verify,auto_status,auto_toggle}、
 * /api/gaps/config、/api/gaps/ignores|ignore|ignore/series|unignore、/api/gaps/search_mp、/api/gaps/download
 * 雷达扫描、缺集卡片（按季分组、单集/整季一键补齐）、批量忽略、忽略清单、下载器截胡配置、基因配型与提交 MP。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { api } from '../api/client'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()

const loading = ref(true)
const isScanning = ref(false)
const hasScanned = ref(false)
const autoScan = ref(false)
const diag = ref(null)
const scanProgress = ref(0)
const scanTotal = ref(0)
const scanItem = ref('等待启航...')
const gapData = ref([])
const searchQuery = ref('')
const displayLimit = ref(24)
const selectedSeries = ref([])

const ignoreModal = reactive({ open: false, items: [], filter: 'all', limit: 50 })
const configModal = reactive({ open: false, client_type: '', client_url: '', client_user: '', client_pass: '' })
const resolver = reactive({
  open: false, isLoading: false, isSubmitting: false, tmdbId: null, seriesId: '', seriesName: '',
  season: 0, episodes: [], targetDesc: '', targetType: 'single', genes: [], results: [], selectedIndex: null
})

let pollTimer = null
let silentTimer = null
let lastResultsJson = ''

const filteredGaps = computed(() => {
  if (!searchQuery.value) return gapData.value
  const q = searchQuery.value.toLowerCase()
  return gapData.value.filter((s) => String(s.series_name || '').toLowerCase().includes(q))
})
const displayedGaps = computed(() => filteredGaps.value.slice(0, displayLimit.value))

const filteredIgnoreItems = computed(() => {
  if (ignoreModal.filter === 'perfect') return ignoreModal.items.filter((i) => i.type === 'perfect')
  if (ignoreModal.filter === 'ignored') return ignoreModal.items.filter((i) => i.type === 'record')
  return ignoreModal.items
})
const paginatedIgnoreItems = computed(() => filteredIgnoreItems.value.slice(0, ignoreModal.limit))

const scanPct = computed(() => (scanTotal.value > 0 ? Math.round((scanProgress.value / scanTotal.value) * 100) : 0))
const totalGaps = computed(() => gapData.value.reduce((s, x) => s + (x.gaps ? x.gaps.length : 0), 0))

function formatBytes(bytes) {
  const b = Number(bytes) || 0
  if (!b) return '0 B'
  const k = 1024
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB']
  const i = Math.floor(Math.log(b) / Math.log(k))
  return parseFloat((b / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i]
}

function mountData(rawResults) {
  gapData.value = (rawResults || []).map((series) => {
    const grouped = {}
    ;(series.gaps || []).forEach((ep) => {
      if (!grouped[ep.season]) grouped[ep.season] = []
      grouped[ep.season].push(ep)
    })
    const groupedArr = Object.keys(grouped).map((s) => {
      grouped[s].sort((a, b) => a.episode - b.episode)
      return { season_num: s, episodes: grouped[s] }
    }).sort((a, b) => parseInt(a.season_num) - parseInt(b.season_num))
    return { ...series, grouped_gaps: groupedArr }
  })
  hasScanned.value = true
  loading.value = false
  const currentIds = gapData.value.map((s) => s.series_id)
  selectedSeries.value = selectedSeries.value.filter((id) => currentIds.includes(id))
}

async function loadDiag() {
  try {
    const r = await api.get('/api/gaps/diagnose', { params: { _t: Date.now() } })
    if (r && r.status === 'success') diag.value = r.data
  } catch (e) { /* 忽略 */ }
}

async function fetchAutoScan() {
  try {
    const r = await api.get('/api/gaps/scan/auto_status')
    if (r && r.status === 'success') autoScan.value = !!r.enabled
  } catch (e) { /* 忽略 */ }
}

async function toggleAutoScan() {
  try {
    await api.post('/api/gaps/scan/auto_toggle', { enabled: autoScan.value })
  } catch (e) { /* 忽略 */ }
}

async function triggerVerify() {
  try { await api.post('/api/gaps/scan/verify') } catch (e) { /* 忽略 */ }
}

async function checkStatus() {
  try {
    const r = await api.get('/api/gaps/scan/progress', { params: { _t: Date.now() } })
    if (r && r.status === 'success') {
      const d = r.data || {}
      if (d.is_scanning) startPolling()
      else if (d.results && d.results.length > 0) {
        lastResultsJson = JSON.stringify(d.results)
        mountData(d.results)
      }
    }
  } catch (e) { /* 忽略 */ } finally {
    loading.value = false
  }
}

async function checkStatusSilent() {
  try {
    const r = await api.get('/api/gaps/scan/progress', { params: { _t: Date.now() } })
    if (r && r.status === 'success' && !r.data.is_scanning) {
      const res = r.data.results || []
      const newJson = JSON.stringify(res)
      if (lastResultsJson !== newJson && (res.length > 0 || hasScanned.value)) {
        lastResultsJson = newJson
        mountData(res)
      }
    }
  } catch (e) { /* 忽略 */ }
}

function startPolling() {
  isScanning.value = true
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = setInterval(async () => {
    try {
      const r = await api.get('/api/gaps/scan/progress', { params: { _t: Date.now() } })
      if (r && r.status === 'success') {
        const st = r.data || {}
        isScanning.value = !!st.is_scanning
        scanProgress.value = st.progress || 0
        scanTotal.value = st.total || 0
        scanItem.value = st.current_item || ''
        if (!isScanning.value) {
          clearInterval(pollTimer); pollTimer = null
          if (st.error) ui.toast('扫描出错：' + st.error, 'error')
          else {
            lastResultsJson = JSON.stringify(st.results || [])
            mountData(st.results || [])
          }
        }
      }
    } catch (e) { /* 忽略 */ }
  }, 1000)
}

async function startScan() {
  displayLimit.value = 24
  selectedSeries.value = []
  try {
    const r = await api.post('/api/gaps/scan/start')
    loading.value = false
    if (r && r.status === 'success') startPolling()
    else ui.toast((r && r.message) || '启动扫描失败', 'error')
  } catch (e) {
    ui.toast('启动扫描失败', 'error')
  }
}

function loadMore() { displayLimit.value += 24 }

function toggleSelectAll() {
  if (selectedSeries.value.length === displayedGaps.value.length && displayedGaps.value.length > 0) selectedSeries.value = []
  else selectedSeries.value = displayedGaps.value.map((s) => s.series_id)
}
function toggleOne(id) {
  if (selectedSeries.value.includes(id)) selectedSeries.value = selectedSeries.value.filter((x) => x !== id)
  else selectedSeries.value = [...selectedSeries.value, id]
}

async function batchIgnoreSeries() {
  if (!selectedSeries.value.length) return
  if (!window.confirm(`确定要批量永久忽略选中的 ${selectedSeries.value.length} 部剧集吗？\n(后续可在回收站恢复)`)) return
  isScanning.value = true
  scanItem.value = '正在批量抹除缺集记录...'
  scanProgress.value = 0
  scanTotal.value = selectedSeries.value.length
  try {
    for (const sId of selectedSeries.value) {
      const series = gapData.value.find((s) => s.series_id === sId)
      if (series) {
        try {
          await api.post('/api/gaps/ignore/series', { series_id: series.series_id, series_name: series.series_name })
        } catch (e) { /* 单个失败继续 */ }
      }
      scanProgress.value++
    }
    gapData.value = gapData.value.filter((s) => !selectedSeries.value.includes(s.series_id))
    lastResultsJson = JSON.stringify(gapData.value)
    selectedSeries.value = []
    ui.toast('已批量忽略', 'success')
  } finally {
    isScanning.value = false
  }
}

async function ignoreSeries(series) {
  if (!window.confirm(`确定要永久忽略《${series.series_name}》的全部缺集提醒吗？\n(后续可在回收站恢复)`)) return
  try {
    const r = await api.post('/api/gaps/ignore/series', { series_id: series.series_id, series_name: series.series_name })
    if (r && r.status === 'success') {
      gapData.value = gapData.value.filter((s) => s.series_id !== series.series_id)
      lastResultsJson = JSON.stringify(gapData.value)
      selectedSeries.value = selectedSeries.value.filter((id) => id !== series.series_id)
      ui.toast('已忽略该剧集', 'success')
    }
  } catch (e) { ui.toast('操作失败', 'error') }
}

async function openIgnoreModal() {
  ignoreModal.open = true
  ignoreModal.filter = 'all'
  ignoreModal.limit = 50
  try {
    const r = await api.get('/api/gaps/ignores', { params: { _t: Date.now() } })
    if (r && r.status === 'success') ignoreModal.items = r.data || []
  } catch (e) { /* 忽略 */ }
}
function setIgnoreFilter(f) { ignoreModal.filter = f; ignoreModal.limit = 50 }
function loadMoreIgnore() { ignoreModal.limit += 50 }
async function unignoreItem(item) {
  try {
    const r = await api.post('/api/gaps/unignore', { id: item.id, type: item.type })
    if (r && r.status === 'success') {
      ignoreModal.items = ignoreModal.items.filter((i) => i.id !== item.id)
      ui.toast('已恢复扫描', 'success')
    }
  } catch (e) { ui.toast('操作失败', 'error') }
}

async function openConfigModal() {
  try {
    const r = await api.get('/api/gaps/config', { params: { _t: Date.now() } })
    if (r && r.status === 'success') {
      const d = r.data || {}
      configModal.client_type = d.client_type || ''
      configModal.client_url = d.client_url || ''
      configModal.client_user = d.client_user || ''
      configModal.client_pass = d.client_pass || ''
    }
  } catch (e) { /* 忽略 */ }
  configModal.open = true
}
async function saveConfig() {
  try {
    const r = await api.post('/api/gaps/config', {
      client_type: configModal.client_type, client_url: configModal.client_url,
      client_user: configModal.client_user, client_pass: configModal.client_pass
    })
    if (r && r.status === 'success') { configModal.open = false; ui.toast('配置已保存', 'success') }
  } catch (e) { ui.toast('保存失败', 'error') }
}

async function openResolver(series, ep) {
  Object.assign(resolver, {
    open: true, isLoading: true, targetType: 'single', tmdbId: series.tmdb_id,
    seriesId: series.series_id, seriesName: series.series_name, season: ep.season,
    episodes: [ep.episode], targetDesc: `${series.series_name} S${String(ep.season).padStart(2, '0')}E${String(ep.episode).padStart(2, '0')}`,
    genes: [], results: [], selectedIndex: null
  })
  try {
    const r = await api.post('/api/gaps/search_mp', { series_id: series.series_id, series_name: series.series_name, season: ep.season, episodes: [ep.episode] })
    if (r && r.status === 'success') {
      resolver.genes = r.data.genes || []
      resolver.results = r.data.results || []
      if (resolver.results.length) resolver.selectedIndex = 0
    } else ui.toast((r && r.message) || '搜索失败', 'error')
  } catch (e) { ui.toast('网络请求异常', 'error') }
  resolver.isLoading = false
}

async function openResolverMulti(series, seasonNum, epsArray) {
  const missingEps = (epsArray || []).filter((e) => e.status === 0 || e.status === 2).map((e) => e.episode)
  if (!missingEps.length) return
  Object.assign(resolver, {
    open: true, isLoading: true, targetType: 'multi', tmdbId: series.tmdb_id,
    seriesId: series.series_id, seriesName: series.series_name, season: seasonNum,
    episodes: missingEps, targetDesc: `${series.series_name} S${String(seasonNum).padStart(2, '0')} 批量提取 [${missingEps.join(', ')}]`,
    genes: [], results: [], selectedIndex: null
  })
  try {
    const r = await api.post('/api/gaps/search_mp', { series_id: series.series_id, series_name: series.series_name, season: seasonNum, episodes: missingEps })
    if (r && r.status === 'success') {
      resolver.genes = r.data.genes || []
      resolver.results = r.data.results || []
      if (resolver.results.length) resolver.selectedIndex = 0
    } else ui.toast((r && r.message) || '搜索失败', 'error')
  } catch (e) { ui.toast('网络请求异常', 'error') }
  resolver.isLoading = false
}

async function sendToMP() {
  if (resolver.selectedIndex === null) return
  const torrent = resolver.results[resolver.selectedIndex]
  resolver.isSubmitting = true
  try {
    const r = await api.post('/api/gaps/download', {
      series_id: resolver.seriesId,
      series_name: resolver.seriesName,
      tmdbid: resolver.tmdbId,
      season: resolver.season,
      episodes: resolver.episodes,
      torrent_info: torrent
    })
    if (r && r.status === 'success') {
      resolver.open = false
      await checkStatus()
      ui.toast(r.message || '已提交', 'success')
    } else ui.toast((r && r.message) || '提交失败', 'error')
  } catch (e) { ui.toast('提交失败', 'error') }
  resolver.isSubmitting = false
}

async function ignoreGap() {
  try {
    const r = await api.post('/api/gaps/ignore', {
      series_id: resolver.seriesId, series_name: resolver.seriesName,
      season_number: resolver.season, episode_number: resolver.episodes[0]
    })
    if (r && r.status === 'success') {
      resolver.open = false
      await checkStatus()
      ui.toast('已忽略该单集', 'success')
    }
  } catch (e) { /* 忽略 */ }
}

function onVis() {
  if (!document.hidden && !isScanning.value) {
    triggerVerify()
    checkStatusSilent()
  }
}

onMounted(() => {
  loadDiag()
  checkStatus()
  fetchAutoScan()
  triggerVerify()
  silentTimer = setInterval(() => {
    if (document.hidden || isScanning.value) return
    checkStatusSilent()
  }, 8000)
  document.addEventListener('visibilitychange', onVis)
})
onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer)
  if (silentTimer) clearInterval(silentTimer)
  document.removeEventListener('visibilitychange', onVis)
})
</script>

<template>
  <div class="gaps-page">
    <PageHero title="媒体库缺集扫描" subtitle="智能截胡与缺失补全网络" eyebrow="GAP RADAR">
      <template #actions>
        <div class="search-wrap">
          <i class="fa-solid fa-magnifying-glass" />
          <input v-model="searchQuery" type="search" class="search-in" placeholder="搜索缺失的剧集名称..." autocomplete="off">
          <button v-if="searchQuery" type="button" class="search-x" aria-label="清空" @click="searchQuery = ''"><i class="fa-solid fa-circle-xmark" /></button>
        </div>
        <div class="auto-wrap">
          <span><i class="fa-solid fa-robot" /> 自动模式</span>
          <button type="button" class="ep-sw" :class="{ on: autoScan }" role="switch" :aria-checked="autoScan" @click="autoScan = !autoScan; toggleAutoScan()"><i /></button>
        </div>
        <button type="button" class="ep-btn ep-btn--sm" title="忽略清单" @click="openIgnoreModal"><i class="fa-solid fa-trash-can-arrow-up" /></button>
        <button type="button" class="ep-btn ep-btn--sm" title="底层接管配置" @click="openConfigModal"><i class="fa-solid fa-gear" /></button>
        <button type="button" class="ep-btn ep-btn--sm ep-btn--primary" :disabled="isScanning" @click="startScan">
          <i class="fa-solid" :class="isScanning ? 'fa-circle-notch fa-spin' : 'fa-tower-broadcast'" />
          {{ isScanning ? '雷达扫描中...' : '重新扫描' }}
        </button>
      </template>
    </PageHero>

    <!-- 诊断提示 -->
    <div v-if="diag && !diag.tmdb" class="diag warn">
      <i class="fa-solid fa-triangle-exclamation" />
      <div>
        <b>缺集识别当前不可用</b>
        <span>TMDB 未配置，无法比对每季应有集数。<button type="button" class="link-btn" @click="$router.push('/settings')">去系统设置填写</button></span>
      </div>
    </div>
    <div v-else-if="diag && ((diag.warnings && diag.warnings.length) || (diag.reasons && diag.reasons.length))" class="diag info">
      <i class="fa-solid fa-circle-info" />
      <div>
        <b v-if="!diag.tmdb">扫描正常，只是不能一键下载</b>
        <b v-else>扫描提示</b>
        <span v-for="(w, i) in (diag.warnings || [])" :key="'w' + i">· {{ w }} </span>
        <span v-for="(r, i) in (diag.reasons || [])" :key="'r' + i">· {{ r }} </span>
        <button v-if="diag.warnings && diag.warnings.length" type="button" class="link-btn" @click="$router.push('/settings')">去系统设置填写</button>
      </div>
    </div>

    <!-- 扫描进度 -->
    <div v-if="isScanning" class="ep-card prog">
      <div class="prog-head">
        <b><i class="fa-solid fa-satellite-dish fa-spin" /> 雷达扫描中 · {{ scanItem }}</b>
        <span class="ep-num">{{ scanProgress }} / {{ scanTotal }}</span>
      </div>
      <div class="prog-bar"><i :style="{ width: scanPct + '%' }" /></div>
      <div class="prog-foot"><span>PROGRESS {{ scanPct }}%</span><span>{{ scanProgress }} / {{ scanTotal }}</span></div>
    </div>

    <!-- 加载 / 空 -->
    <div v-if="loading" class="ep-card state"><i class="fa-solid fa-circle-notch fa-spin" /><span>正在加载上次扫描结果…</span></div>
    <div v-else-if="hasScanned && !gapData.length" class="ep-card empty-big">
      <i class="fa-solid fa-shield-halved" />
      <b>{{ diag && !diag.tmdb ? '扫描跑完了，但没有可比对的依据' : '媒体库完美无暇' }}</b>
      <p>{{ diag && !diag.tmdb ? 'TMDB 未配置：每季应有集数未知，实际比对从未发生，所以这个「没有缺集」不可信。' : (diag && diag.last_scan ? `上次扫描 ${diag.last_scan}：比对 ${diag.scanned || 0} 部剧${diag.skipped ? `（其中 ${diag.skipped} 部没有 TMDB ID，已跳过）` : ''}，没有发现可修补的断层。` : '雷达还没跑过全库比对，这个「没有缺集」还不能下结论。') }}</p>
      <button type="button" class="ep-btn ep-btn--primary" :disabled="isScanning" @click="startScan"><i class="fa-solid fa-tower-broadcast" /> 开始扫描</button>
    </div>
    <div v-else-if="!gapData.length" class="ep-card empty-big">
      <i class="fa-solid fa-satellite-dish" />
      <b>尚未开始扫描</b>
      <p>点击下方按钮启动雷达，扫描媒体库中可修补的缺集。</p>
      <button type="button" class="ep-btn ep-btn--primary" @click="startScan"><i class="fa-solid fa-tower-broadcast" /> 开始扫描</button>
    </div>
    <div v-else-if="!filteredGaps.length" class="ep-card empty-big">
      <i class="fa-solid fa-magnifying-glass" />
      <b>未找到匹配剧集</b>
      <p>换个关键词试试，或者该剧很完美，没有缺集。</p>
    </div>

    <template v-else>
      <div class="sum-line">
        <span>发现 <b class="ep-num">{{ totalGaps }}</b> 处断层 · 共 <b class="ep-num">{{ gapData.length }}</b> 部剧集</span>
      </div>

      <div class="grid">
        <article v-for="series in displayedGaps" :key="series.series_id" class="gap-card" :class="{ sel: selectedSeries.includes(series.series_id) }">
          <div class="poster-wrap">
            <button type="button" class="pick" :class="{ on: selectedSeries.includes(series.series_id) }" :aria-label="'选择 ' + series.series_name" @click="toggleOne(series.series_id)">
              <i class="fa-solid fa-check" />
            </button>
            <a :href="series.emby_url || '#'" target="_blank" rel="noopener" class="poster-link">
              <img v-if="series.poster" :src="series.poster" :alt="series.series_name" loading="lazy">
              <span v-else class="ph">{{ String(series.series_name || '?').slice(0, 1) }}</span>
            </a>
          </div>
          <div class="g-body">
            <div class="g-head">
              <div class="g-title" :title="series.series_name">{{ series.series_name }}</div>
              <button type="button" class="ign-btn" title="永久忽略该剧" @click="ignoreSeries(series)"><i class="fa-solid fa-eye-slash" /></button>
            </div>
            <div class="g-meta">发现 <b>{{ series.gaps ? series.gaps.length : 0 }}</b> 处断层</div>
            <div class="g-seasons">
              <div v-for="sg in series.grouped_gaps" :key="sg.season_num" class="season">
                <div class="season-head">
                  <span class="s-tag">S{{ String(sg.season_num).padStart(2, '0') }}</span>
                  <button type="button" class="fix-btn" @click="openResolverMulti(series, sg.season_num, sg.episodes)">一键补齐</button>
                </div>
                <div class="eps">
                  <button
                    v-for="ep in sg.episodes"
                    :key="ep.episode"
                    type="button"
                    class="ep-btn-ep"
                    :class="{ downloading: ep.status === 2 }"
                    @click="openResolver(series, ep)"
                  >E{{ ep.episode }}</button>
                </div>
              </div>
            </div>
          </div>
        </article>
      </div>

      <div v-if="displayLimit < filteredGaps.length" class="more-wrap">
        <button type="button" class="ep-btn" @click="loadMore">继续加载剩余 {{ filteredGaps.length - displayLimit }} 部剧集</button>
      </div>
    </template>

    <!-- 批量选择悬浮条 -->
    <div v-if="selectedSeries.length" class="sel-bar">
      <span class="sel-cnt">已选择 <b>{{ selectedSeries.length }}</b> 项</span>
      <button type="button" class="ep-btn ep-btn--sm" @click="toggleSelectAll">{{ selectedSeries.length === displayedGaps.length ? '取消全选' : '全选本页' }}</button>
      <button type="button" class="ep-btn ep-btn--sm" @click="selectedSeries = []">取消</button>
      <button type="button" class="ep-btn ep-btn--sm ep-btn--danger" @click="batchIgnoreSeries">批量忽略</button>
    </div>

    <!-- 底层接管配置 -->
    <ModalSheet v-model="configModal.open" title="底层接管配置">
      <p class="m-hint">配置后，系统将在向 MP 发送整季包种子后，秘密潜入下载器中精确切除非必要集数。</p>
      <label class="ep-label">下载器类型</label>
      <select v-model="configModal.client_type" class="ep-input">
        <option value="">（不启用截胡，让 MP 处理）</option>
        <option value="qbittorrent">qBittorrent</option>
        <option value="transmission">Transmission</option>
      </select>
      <label class="ep-label">API 地址 (带端口)</label>
      <input v-model="configModal.client_url" class="ep-input mono" placeholder="http://192.168.31.2:8080">
      <label class="ep-label">验证账号</label>
      <input v-model="configModal.client_user" class="ep-input" placeholder="admin">
      <label class="ep-label">验证密码</label>
      <input v-model="configModal.client_pass" class="ep-input" type="password" placeholder="••••••••" autocomplete="off">
      <template #footer>
        <button type="button" class="ep-btn" @click="configModal.open = false">取消</button>
        <button type="button" class="ep-btn ep-btn--primary" @click="saveConfig">保存引擎配置</button>
      </template>
    </ModalSheet>

    <!-- 忽略与免检清单 -->
    <ModalSheet v-model="ignoreModal.open" title="忽略与免检清单">
      <div class="im-head">
        <div class="ep-seg">
          <button :class="{ 'is-active': ignoreModal.filter === 'all' }" @click="setIgnoreFilter('all')">全部分类</button>
          <button :class="{ 'is-active': ignoreModal.filter === 'perfect' }" @click="setIgnoreFilter('perfect')">完结免检</button>
          <button :class="{ 'is-active': ignoreModal.filter === 'ignored' }" @click="setIgnoreFilter('ignored')">手动屏蔽</button>
        </div>
        <span class="ep-muted">{{ filteredIgnoreItems.length }} 项</span>
      </div>
      <div v-if="!paginatedIgnoreItems.length" class="empty-line">当前过滤条件下为空</div>
      <div v-for="item in paginatedIgnoreItems" :key="item.type + '-' + item.id" class="im-row">
        <div class="im-main">
          <div class="im-t">{{ item.series_name }} <em :class="item.type === 'perfect' ? 'ok' : 'warn'">{{ item.type === 'perfect' ? '免检金牌' : '屏蔽全剧' }}</em></div>
          <div class="im-s">{{ item.target }} · {{ item.time ? String(item.time).split('.')[0] : '未知时间' }}</div>
        </div>
        <button type="button" class="ep-btn ep-btn--sm" @click="unignoreItem(item)">恢复扫描</button>
      </div>
      <div v-if="ignoreModal.limit < filteredIgnoreItems.length" class="more-row">
        <button type="button" class="ep-btn ep-btn--sm" @click="loadMoreIgnore">加载更多记录</button>
      </div>
    </ModalSheet>

    <!-- 基因配型中心 -->
    <ModalSheet v-model="resolver.open" title="基因配型中心">
      <p class="m-hint">为 <b>{{ resolver.targetDesc }}</b> 寻找最佳片源</p>
      <template v-if="resolver.isLoading">
        <div class="state sm"><i class="fa-solid fa-circle-notch fa-spin" /><span>MoviePilot 匹配舱搜索中…</span></div>
      </template>
      <template v-else>
        <div v-if="resolver.genes.length" class="genes">
          <div class="genes-lb">提取的家族基因</div>
          <div class="gene-chips">
            <span v-for="g in resolver.genes" :key="g" class="chip">{{ g }}</span>
          </div>
        </div>
        <div class="res-lb">MoviePilot 匹配舱 · {{ resolver.results.length }} 个结果</div>
        <div v-if="!resolver.results.length" class="empty-line">未捕获到符合该集的资源星尘</div>
        <div v-else class="res-list">
          <label v-for="(res, index) in resolver.results" :key="index" class="res-item" :class="{ on: resolver.selectedIndex === index }" @click="resolver.selectedIndex = index">
            <input type="radio" :value="index" :checked="resolver.selectedIndex === index" class="res-radio">
            <div class="res-main">
              <div class="res-t">{{ res.ui_title }}</div>
              <div class="res-meta">
                <span class="score" :class="res.match_score >= 50 ? 'hi' : (res.match_score > 0 ? 'mid' : 'lo')">Score: {{ res.match_score }}</span>
                <span>{{ formatBytes(res.ui_size) }}</span>
                <span>{{ res.ui_site }}</span>
                <span>做种 {{ res.ui_seeders }}</span>
                <span v-if="res.is_pack" class="pack">整季包</span>
              </div>
              <div v-if="(res.extracted_tags || []).length" class="res-tags">
                <span v-for="tag in res.extracted_tags" :key="tag" class="chip sm">{{ tag }}</span>
              </div>
            </div>
          </label>
        </div>
        <p v-if="resolver.results.length" class="m-hint">包含目标集的整季包 (自动截胡)</p>
      </template>
      <template #footer>
        <button v-if="resolver.targetType === 'single'" type="button" class="ep-btn" :disabled="resolver.isSubmitting" @click="ignoreGap">忽略单集</button>
        <button type="button" class="ep-btn ep-btn--primary" :disabled="resolver.selectedIndex === null || resolver.isSubmitting" @click="sendToMP">
          <i class="fa-solid" :class="resolver.isSubmitting ? 'fa-circle-notch fa-spin' : 'fa-paper-plane'" /> 提交并自动截胡
        </button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.gaps-page { display: flex; flex-direction: column; gap: 12px; color: var(--j-ink); }
.search-wrap { position: relative; display: flex; align-items: center; }
.search-wrap > i { position: absolute; left: 10px; font-size: 12px; color: rgba(255, 255, 255, .6); }
.search-in { height: 34px; width: 210px; border-radius: 10px; border: 1px solid rgba(255, 255, 255, .22); background: rgba(255, 255, 255, .12); color: #fff; font-size: 12px; padding: 0 30px 0 30px; outline: none; }
.search-in::placeholder { color: rgba(255, 255, 255, .6); }
.search-x { position: absolute; right: 6px; border: 0; background: transparent; color: rgba(255, 255, 255, .7); font-size: 12px; }
.auto-wrap { display: inline-flex; align-items: center; gap: 6px; font-size: 11.5px; color: rgba(255, 255, 255, .86); background: rgba(255, 255, 255, .12); border: 1px solid rgba(255, 255, 255, .2); padding: 3px 9px; height: 34px; border-radius: 10px; }
.ep-sw { position: relative; width: 34px; height: 19px; flex: 0 0 auto; border-radius: 999px; background: rgba(255, 255, 255, .28); border: 0; transition: .2s; }
.ep-sw i { position: absolute; left: 2px; top: 2px; width: 15px; height: 15px; border-radius: 50%; background: #fff; transition: .2s; }
.ep-sw.on { background: #8ed3a6; }
.ep-sw.on i { transform: translateX(15px); }
.diag { display: flex; gap: 10px; align-items: flex-start; padding: 11px 14px; border-radius: 14px; font-size: 12px; line-height: 1.6; }
.diag.warn { background: var(--j-warn-soft); border: 1px solid var(--j-warn-line); color: var(--j-warn); }
.diag.info { background: var(--j-info-soft); border: 1px solid var(--j-info-line); color: var(--j-info); }
.diag i { margin-top: 2px; }
.diag b { display: block; font-weight: 800; }
.diag span { display: block; }
.link-btn { border: 0; background: transparent; color: inherit; text-decoration: underline; font-size: 12px; padding: 0 2px; font-weight: 700; }
.prog { padding: 12px 14px; }
.prog-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; font-size: 12.5px; margin-bottom: 8px; }
.prog-bar { height: 7px; border-radius: 99px; background: var(--j-card-3); overflow: hidden; }
.prog-bar i { display: block; height: 100%; border-radius: 99px; background: linear-gradient(90deg, var(--j-leaf), var(--j-leaf-deep)); transition: width .4s; }
.prog-foot { display: flex; justify-content: space-between; margin-top: 6px; font-size: 10.5px; color: var(--j-ink-3); font-variant-numeric: tabular-nums; }
.state { display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 30px 16px; font-size: 12.5px; color: var(--j-ink-3); }
.state i { font-size: 20px; color: var(--j-leaf); }
.state.sm { padding: 22px 12px; }
.empty-big { display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 34px 18px; text-align: center; }
.empty-big > i { font-size: 26px; color: var(--j-leaf); }
.empty-big b { font-size: 15px; }
.empty-big p { margin: 0 0 8px; font-size: 12px; line-height: 1.65; color: var(--j-ink-3); max-width: 460px; }
.sum-line { font-size: 12px; color: var(--j-ink-3); margin: 0 2px; }
.sum-line b { color: var(--j-ink); }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(340px, 1fr)); gap: 12px; }
.gap-card { display: flex; gap: 12px; padding: 12px; border-radius: 18px; background: var(--j-card); border: 1px solid var(--j-line-soft); box-shadow: var(--j-shadow-card); height: 220px; transition: transform .18s, border-color .18s; }
.gap-card.sel { border-color: var(--j-leaf); box-shadow: 0 0 0 2px var(--j-leaf-line); }
.poster-wrap { position: relative; flex: 0 0 auto; width: 110px; height: 100%; border-radius: 12px; overflow: hidden; background: var(--j-card-3); }
.poster-link { display: block; width: 100%; height: 100%; }
.poster-link img { width: 100%; height: 100%; object-fit: cover; display: block; }
.poster-link .ph { display: flex; align-items: center; justify-content: center; height: 100%; font-size: 28px; font-weight: 800; color: var(--j-ink-4); }
.pick { position: absolute; left: 6px; top: 6px; z-index: 2; width: 24px; height: 24px; border-radius: 50%; border: 1.5px solid rgba(255, 255, 255, .9); background: rgba(0, 0, 0, .3); color: transparent; font-size: 11px; display: inline-flex; align-items: center; justify-content: center; opacity: .35; transition: .15s; }
.gap-card:hover .pick, .pick.on { opacity: 1; }
.pick.on { background: var(--j-leaf-deep); border-color: var(--j-leaf-deep); color: #fff; }
.g-body { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; }
.g-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 6px; }
.g-title { font-size: 13.5px; font-weight: 800; line-height: 1.35; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.ign-btn { flex: 0 0 auto; width: 26px; height: 26px; border-radius: 8px; border: 0; background: var(--j-card-2); color: var(--j-ink-4); font-size: 11px; }
.ign-btn:hover { color: var(--j-danger); background: var(--j-danger-soft); }
.g-meta { font-size: 11px; color: var(--j-warn); font-weight: 700; margin: 4px 0 6px; }
.g-meta b { font-size: 12.5px; }
.g-seasons { flex: 1 1 auto; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; padding-right: 2px; }
.season-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px; }
.s-tag { font-size: 11px; font-weight: 800; color: var(--j-leaf-deep); letter-spacing: .06em; }
.fix-btn { font-size: 10px; font-weight: 700; padding: 2px 8px; border-radius: 6px; border: 1px solid var(--j-leaf-line); background: var(--j-leaf-soft); color: var(--j-leaf-deep); }
.fix-btn:hover { background: var(--j-leaf-deep); color: #fff; }
.eps { display: flex; flex-wrap: wrap; gap: 5px; }
.ep-btn-ep { position: relative; font-size: 11px; font-weight: 700; padding: 4px 8px; border-radius: 7px; border: 1px solid var(--j-danger-line); background: var(--j-card); color: var(--j-danger); overflow: hidden; }
.ep-btn-ep:hover { background: var(--j-danger); color: #fff; }
.ep-btn-ep.downloading { border-color: var(--j-leaf-line); background: var(--j-leaf-soft); color: var(--j-leaf-deep); }
.ep-btn-ep.downloading::after { content: ''; position: absolute; left: 0; right: 0; bottom: 0; height: 45%; background: rgba(70, 98, 79, .25); animation: pulse 1.4s infinite; }
@keyframes pulse { 0%, 100% { opacity: .5; } 50% { opacity: 1; } }
.more-wrap { display: flex; justify-content: center; padding: 8px 0 4px; }
.sel-bar { position: fixed; z-index: 60; left: 50%; transform: translateX(-50%); bottom: 86px; display: flex; align-items: center; gap: 8px; padding: 8px 12px; border-radius: 999px; background: var(--j-ink); color: #FBF7EE; box-shadow: var(--j-shadow-pop); }
.sel-cnt { font-size: 12px; }
.sel-cnt b { font-size: 14px; }
.sel-bar .ep-btn { background: rgba(255, 255, 255, .14); border-color: transparent; color: #FBF7EE; }
.sel-bar .ep-btn--danger { background: var(--j-danger); color: #fff; }
.m-hint { margin: 0 0 10px; font-size: 12px; line-height: 1.65; color: var(--j-ink-3); }
.mono { font-family: ui-monospace, monospace; }
.im-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 10px; }
.empty-line { font-size: 12px; color: var(--j-ink-3); text-align: center; padding: 18px 8px; }
.im-row { display: flex; align-items: center; gap: 10px; padding: 9px 0; border-top: 1px solid var(--j-line-soft); }
.im-main { flex: 1 1 auto; min-width: 0; }
.im-t { font-size: 12.5px; font-weight: 700; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.im-t em { font-style: normal; font-size: 10px; font-weight: 700; padding: 1px 6px; border-radius: 999px; }
.im-t em.ok { background: var(--j-ok-soft); color: var(--j-ok); }
.im-t em.warn { background: var(--j-warn-soft); color: var(--j-warn); }
.im-s { font-size: 11px; color: var(--j-ink-3); margin-top: 2px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.more-row { display: flex; justify-content: center; padding-top: 10px; }
.genes { margin-bottom: 12px; }
.genes-lb { font-size: 11px; font-weight: 700; color: var(--j-ink-3); margin-bottom: 6px; }
.gene-chips { display: flex; flex-wrap: wrap; gap: 5px; }
.chip { display: inline-block; padding: 2px 8px; border-radius: 999px; background: var(--j-card-3); color: var(--j-ink-2); font-size: 11px; }
.chip.sm { font-size: 10px; padding: 1px 6px; }
.res-lb { font-size: 11px; font-weight: 700; color: var(--j-ink-3); margin-bottom: 8px; }
.res-list { display: flex; flex-direction: column; gap: 8px; }
.res-item { display: flex; gap: 9px; padding: 10px 11px; border-radius: 12px; border: 1px solid var(--j-line-soft); background: var(--j-card-2); cursor: pointer; }
.res-item.on { border-color: var(--j-leaf); background: var(--j-leaf-soft); }
.res-radio { margin-top: 3px; accent-color: var(--j-leaf-deep); }
.res-main { min-width: 0; }
.res-t { font-size: 12.5px; font-weight: 700; line-height: 1.4; word-break: break-word; }
.res-meta { display: flex; flex-wrap: wrap; gap: 6px 10px; margin-top: 5px; font-size: 10.5px; color: var(--j-ink-3); align-items: center; }
.score { font-weight: 800; padding: 1px 6px; border-radius: 6px; }
.score.hi { background: var(--j-ok-soft); color: var(--j-ok); }
.score.mid { background: var(--j-leaf-soft); color: var(--j-leaf-deep); }
.score.lo { background: var(--j-card-3); color: var(--j-ink-3); }
.pack { font-weight: 700; color: var(--j-amber); }
.res-tags { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 5px; }
@media (max-width: 560px) {
  .search-in { width: 100%; }
  .grid { grid-template-columns: minmax(0, 1fr); }
  .gap-card { height: auto; min-height: 190px; }
  .sel-bar { bottom: 118px; }
}
</style>
