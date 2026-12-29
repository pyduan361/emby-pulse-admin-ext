<script setup>
/**
 * 全景画质盘点（管理端）：/api/insight/quality
 * 按分辨率 / HDR 维度盘点媒体库质量；低画质支持批量忽略，回收站可批量恢复。
 */
import { computed, onMounted, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { api } from '../api/client'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()

const VIEW_NAMES = {
  '4k': 'Ultra HD (4K)',
  '1080p': 'Full HD (1080P)',
  '720p': 'HD (720P)',
  sd: '标清/远古画质 (需洗版)',
  dolby_vision: 'Dolby Vision (杜比视界)',
  hdr10: 'HDR10',
  sdr: 'SDR 标准范围'
}
const RES_KEYS = ['4k', '1080p', '720p', 'sd']

const movies = ref({})
const totalCount = ref(0)
const scanTime = ref('')
const view = ref('4k')
const loading = ref(true)
const scanning = ref(false)
const reloading = ref(false)
const error = ref('')

const ignoreOpen = ref(false)
const ignores = ref([])
const ignoredSel = ref([])
const ignoresLoading = ref(false)
const selected = ref([])
const ignoring = ref(false)

let pollTimer = null

const groups = computed(() => {
  const m = movies.value || {}
  return RES_KEYS.map((k) => ({ key: k, list: filterRes(m[k] || []) }))
})
const counts = computed(() => {
  const m = movies.value || {}
  const c = {}
  ;['4k', '1080p', '720p', 'sd', 'dolby_vision', 'hdr10', 'sdr'].forEach((k) => { c[k] = (m[k] || []).length })
  return c
})
const resTotal = computed(() => Math.max(1, counts.value['4k'] + counts.value['1080p'] + counts.value['720p'] + counts.value['sd']))
const activeList = computed(() => {
  const list = (movies.value || {})[view.value] || []
  return RES_KEYS.includes(view.value) ? filterRes(list) : list
})
const allChecked = computed(() => activeList.value.length > 0 && selected.value.length === activeList.value.length)
const ignoreAll = computed(() => ignores.value.length > 0 && ignoredSel.value.length === ignores.value.length)

function filterRes(list) {
  return list.filter((m) => m.Resolution && m.Resolution !== '0x0' && m.Resolution !== 'x')
}
function pct(n) { return (n * 100 / resTotal.value).toFixed(1) + '%' }
function img(m) { return `/api/proxy/smart_image?item_id=${encodeURIComponent(m.Id || '')}&name=${encodeURIComponent(m.Name || '')}&type=Primary` }
function day(ts) {
  const d = new Date(ts)
  return isNaN(d.getTime()) ? String(ts || '') : d.toLocaleDateString('zh-CN')
}

async function load(force = false) {
  if (force) { scanning.value = true; loading.value = true; reloading.value = true; error.value = '' }
  try {
    const d = await api.get('/api/insight/quality', { params: force ? { force_refresh: 'true' } : undefined })
    if (d && d.status === 'success' && d.scanning) {
      loading.value = true
      clearTimeout(pollTimer)
      pollTimer = setTimeout(() => load(false), 2500)
      return
    }
    if (!d || d.status !== 'success' || !d.data) throw new Error((d && d.message) || '质量快照读取失败')
    movies.value = d.data.movies || {}
    totalCount.value = d.data.total_count || 0
    scanTime.value = d.data.scan_time_str || ''
    if (RES_KEYS.includes(view.value)) selected.value = []
    loading.value = false
  } catch (e) {
    error.value = (e && e.message) || '质量快照读取失败'
    loading.value = false
  } finally {
    scanning.value = false
    reloading.value = false
  }
}

function pick(k) {
  if (view.value === k) return
  view.value = k
  selected.value = []
}

function toggleItem(id) {
  const i = selected.value.indexOf(id)
  if (i >= 0) selected.value.splice(i, 1)
  else selected.value.push(id)
}
function toggleAll() {
  if (allChecked.value) selected.value = []
  else selected.value = activeList.value.map((m) => m.Id)
}

async function batchIgnore() {
  if (!selected.value.length) return
  if (!window.confirm(`确定忽略选中的 ${selected.value.length} 部影片吗？忽略后可在回收站恢复。`)) return
  ignoring.value = true
  try {
    const items = activeList.value.filter((m) => selected.value.includes(m.Id)).map((m) => ({ item_id: m.Id, item_name: m.Name }))
    await api.post('/api/insight/ignore_batch', { items })
    const gone = new Set(selected.value)
    const next = { ...(movies.value || {}) }
    Object.keys(next).forEach((k) => { next[k] = (next[k] || []).filter((m) => !gone.has(m.Id)) })
    movies.value = next
    selected.value = []
    ui.toast(`已忽略 ${items.length} 部影片`, 'success')
  } catch (e) {
    ui.toast((e && e.message) || '批量忽略失败', 'error')
  } finally { ignoring.value = false }
}

async function openIgnores() {
  ignoreOpen.value = true
  ignoresLoading.value = true
  ignoredSel.value = []
  try {
    const d = await api.get('/api/insight/ignores')
    ignores.value = Array.isArray(d && d.data) ? d.data : []
  } catch (e) {
    ignores.value = []
    ui.toast((e && e.message) || '回收站读取失败', 'error')
  } finally { ignoresLoading.value = false }
}

function toggleIgnored(id) {
  const i = ignoredSel.value.indexOf(id)
  if (i >= 0) ignoredSel.value.splice(i, 1)
  else ignoredSel.value.push(id)
}
function toggleAllIgnored() {
  if (ignoreAll.value) ignoredSel.value = []
  else ignoredSel.value = ignores.value.map((x) => x.item_id)
}

async function restore() {
  if (!ignoredSel.value.length) return
  ignoresLoading.value = true
  try {
    await api.post('/api/insight/unignore_batch', { item_ids: ignoredSel.value })
    ui.toast(`已恢复 ${ignoredSel.value.length} 部影片`, 'success')
    ignoreOpen.value = false
    ignoredSel.value = []
    await load(false)
  } catch (e) {
    ui.toast((e && e.message) || '恢复失败', 'error')
  } finally { ignoresLoading.value = false }
}

onMounted(() => load(false))
</script>

<template>
  <div class="insight-page">
    <PageHero title="全景画质盘点" :subtitle="scanTime ? '系统已准备完毕，最后快照：' + scanTime : '点击卡片切换视图，探索媒体库质量'" eyebrow="QUALITY INVENTORY">
      <template #actions>
        <span class="total-pill">已排查 {{ totalCount }} 部真实数据</span>
        <button type="button" class="ep-btn ep-btn--sm hero-ghost" @click="openIgnores"><i class="fa-solid fa-trash-can-arrow-up" aria-hidden="true" /> 回收站</button>
        <button type="button" class="ep-btn ep-btn--sm hero-solid" :disabled="scanning" @click="load(true)">
          <i class="fa-solid fa-rotate" :class="{ 'fa-spin': scanning }" aria-hidden="true" /> 深度重扫
        </button>
      </template>
    </PageHero>

    <div v-if="error" class="ep-card err-box">
      <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
      <span>{{ error }}</span>
      <button type="button" class="ep-btn ep-btn--sm" @click="load(false)">重试</button>
    </div>

    <div v-if="loading" class="ep-empty">
      <i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true" />
      {{ scanning ? '正在后台重扫，结果生成后会自动显示…' : '正在极速加载并生成质量快照…' }}
    </div>

    <template v-else>
      <div class="boards">
        <section class="ep-card board">
          <h2><i class="fa-solid fa-expand" aria-hidden="true" />分辨率矩阵</h2>
          <div class="res-grid">
            <button v-for="(k, i) in RES_KEYS" :key="k" type="button" class="res-card" :class="{ 'is-active': view === k, sd: k === 'sd' }" @click="pick(k)">
              <span class="res-l">{{ k === '4k' ? 'Ultra HD' : k === '1080p' ? '1080P Full HD' : k === '720p' ? '720P HD' : '远古画质（需洗版）' }}</span>
              <span class="res-v">{{ counts[k] }}<small> 部</small></span>
              <span class="res-bar"><i :style="{ width: pct(counts[k]), background: k === 'sd' ? 'var(--j-danger)' : k === '720p' ? '#5E8F8A' : 'var(--j-leaf)' }" /></span>
            </button>
          </div>
        </section>

        <section class="ep-card board">
          <h2><i class="fa-solid fa-eye" aria-hidden="true" />光影与动态范围</h2>
          <div class="hdr-grid">
            <button type="button" class="hdr-card dv" :class="{ 'is-active': view === 'dolby_vision' }" @click="pick('dolby_vision')">
              <span class="hdr-k">DOLBY VISION</span>
              <span class="hdr-v">{{ counts.dolby_vision }}</span>
              <small>顶级 HDR 体验</small>
            </button>
            <div class="hdr-col">
              <button type="button" class="hdr-card row" :class="{ 'is-active': view === 'hdr10' }" @click="pick('hdr10')">
                <span><span class="hdr-k2">普通 HDR / HDR10</span><span class="hdr-v2">{{ counts.hdr10 }}</span></span>
                <i class="fa-solid fa-sun" aria-hidden="true" />
              </button>
              <button type="button" class="hdr-card row" :class="{ 'is-active': view === 'sdr' }" @click="pick('sdr')">
                <span><span class="hdr-k2">SDR 标准范围</span><span class="hdr-v2">{{ counts.sdr }}</span></span>
                <i class="fa-solid fa-tv" aria-hidden="true" />
              </button>
            </div>
          </div>
        </section>
      </div>

      <section class="ep-card list-card">
        <header class="list-head">
          <div class="lh-l">
            <label v-if="view === 'sd' && activeList.length" class="check-all">
              <input type="checkbox" :checked="allChecked" aria-label="全选" @change="toggleAll" /> 全选
            </label>
            <h3>{{ VIEW_NAMES[view] }}</h3>
          </div>
          <div class="lh-r">
            <button v-if="view === 'sd' && selected.length" type="button" class="ep-btn ep-btn--sm ep-btn--danger" :disabled="ignoring" @click="batchIgnore">
              {{ ignoring ? '写入中…' : `批量忽略（${selected.length}）` }}
            </button>
            <span class="ep-badge">{{ activeList.length }} 部</span>
          </div>
        </header>
        <div v-if="!activeList.length" class="ep-empty"><i class="fa-solid fa-ghost" aria-hidden="true" />当前分类已清理完毕</div>
        <div v-else class="movie-list">
          <label v-for="m in activeList" :key="m.Id" class="movie-row" :class="{ picked: selected.includes(m.Id) }">
            <input v-if="view === 'sd'" type="checkbox" class="mr-ck" :checked="selected.includes(m.Id)" @change="toggleItem(m.Id)" />
            <span class="poster"><img :src="img(m)" :alt="(m.Name || '') + ' 海报'" loading="lazy" @error="$event.target.style.display = 'none'" /></span>
            <span class="mv-main">
              <b>{{ m.Name }}</b>
              <span class="mv-meta"><span class="res-tag">{{ m.Resolution }}</span><span class="mv-path"><i class="fa-solid fa-folder-open" aria-hidden="true" />{{ m.Path || '—' }}</span></span>
            </span>
          </label>
        </div>
      </section>
    </template>

    <ModalSheet v-model="ignoreOpen" title="回收站（已忽略的影片）" size="md">
      <div v-if="ignoresLoading" class="ep-empty"><i class="fa-solid fa-spinner fa-spin" aria-hidden="true" />加载中…</div>
      <div v-else-if="!ignores.length" class="ep-empty"><i class="fa-solid fa-box-open" aria-hidden="true" />回收站是空的</div>
      <template v-else>
        <label class="check-all ig-all">
          <input type="checkbox" :checked="ignoreAll" @change="toggleAllIgnored" /> 全选
        </label>
        <div class="ig-list">
          <label v-for="it in ignores" :key="it.item_id" class="ig-row">
            <input type="checkbox" :checked="ignoredSel.includes(it.item_id)" @change="toggleIgnored(it.item_id)" />
            <span class="ig-main">
              <b>{{ it.item_name }}</b>
              <small>归档时间：{{ day(it.ignored_at) }}</small>
            </span>
          </label>
        </div>
      </template>
      <template #footer>
        <button type="button" class="ep-btn ep-btn--primary ep-btn--block" :disabled="ignoresLoading || !ignoredSel.length" @click="restore">
          {{ ignoredSel.length ? `批量恢复所选（${ignoredSel.length}）` : '批量恢复所选' }}
        </button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.insight-page { max-width: 1180px; color: var(--j-ink); }
.total-pill { display: inline-flex; align-items: center; height: 28px; padding: 0 10px; border-radius: 999px; background: rgba(255, 255, 255, .14); color: #FBF7EE; font-size: 11px; font-weight: 700; }
.hero-ghost { border-color: rgba(255, 255, 255, .22); background: rgba(255, 255, 255, .1); color: #FBF7EE; }
.hero-solid { border-color: transparent; background: #FBF7EE; color: #1B211B; }
.err-box { display: flex; align-items: center; gap: 10px; margin-bottom: 12px; padding: 12px 14px; border-color: var(--j-danger-line); background: var(--j-danger-soft); color: var(--j-danger); font-size: 12.5px; font-weight: 600; }
.err-box span { flex: 1 1 auto; }

.boards { display: grid; grid-template-columns: 1fr; gap: 12px; }
.board { padding: 16px; }
.board h2 { display: flex; align-items: center; gap: 7px; margin: 0 0 12px; font-size: 12px; font-weight: 800; letter-spacing: .06em; text-transform: uppercase; color: var(--j-ink-2); }
.board h2 i { color: var(--j-leaf); font-size: 12px; }

.res-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.res-card { display: flex; flex-direction: column; align-items: stretch; gap: 4px; padding: 13px 12px; border-radius: 16px; border: 1px solid var(--j-line); background: var(--j-card-2); text-align: left; transition: border-color .16s ease, box-shadow .16s ease, transform .12s ease; }
.res-card:active { transform: scale(.98); }
.res-card.is-active { border-color: var(--j-leaf-deep); box-shadow: 0 0 0 2px rgba(70, 98, 79, .16); background: var(--j-leaf-soft); }
.res-card.sd { border-color: var(--j-danger-line); background: var(--j-danger-soft); }
.res-card.sd.is-active { border-color: var(--j-danger); box-shadow: 0 0 0 2px rgba(173, 74, 53, .16); }
.res-l { font-size: 11px; font-weight: 700; color: var(--j-ink-3); }
.res-card.sd .res-l { color: var(--j-danger); }
.res-v { font-size: 25px; font-weight: 800; line-height: 1.1; }
.res-card.sd .res-v { color: var(--j-danger); }
.res-v small { font-size: 11px; font-weight: 600; color: var(--j-ink-3); }
.res-bar { height: 4px; margin-top: 6px; border-radius: 2px; background: var(--j-card-3); overflow: hidden; }
.res-bar i { display: block; height: 100%; border-radius: 2px; transition: width .5s ease; }

.hdr-grid { display: grid; grid-template-columns: 1fr; gap: 10px; }
.hdr-card { display: flex; flex-direction: column; align-items: flex-start; padding: 14px; border-radius: 16px; border: 1px solid var(--j-line); background: var(--j-card-2); text-align: left; transition: border-color .16s ease, box-shadow .16s ease; }
.hdr-card.is-active { border-color: var(--j-leaf-deep); box-shadow: 0 0 0 2px rgba(70, 98, 79, .16); background: var(--j-leaf-soft); }
.hdr-card.dv { background: linear-gradient(135deg, var(--j-card-2), var(--j-leaf-soft)); min-height: 112px; justify-content: space-between; }
.hdr-k { font-size: 11px; font-weight: 800; letter-spacing: .1em; color: var(--j-leaf-deep); }
.hdr-v { font-size: 30px; font-weight: 800; line-height: 1.1; margin-top: 6px; }
.hdr-card small { font-size: 10.5px; color: var(--j-ink-3); }
.hdr-col { display: flex; flex-direction: column; gap: 10px; }
.hdr-card.row { flex-direction: row; align-items: center; justify-content: space-between; }
.hdr-card.row > i { display: inline-flex; width: 36px; height: 36px; align-items: center; justify-content: center; border-radius: 50%; background: var(--j-card-3); color: var(--j-ink-3); font-size: 13px; }
.hdr-k2 { display: block; font-size: 11px; font-weight: 700; color: var(--j-ink-3); }
.hdr-v2 { display: block; font-size: 19px; font-weight: 800; margin-top: 2px; }

.list-card { margin-top: 12px; overflow: hidden; }
.list-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 12px 14px; border-bottom: 1px solid var(--j-line-soft); background: var(--j-card-2); }
.lh-l, .lh-r { display: flex; align-items: center; gap: 10px; min-width: 0; }
.lh-l h3 { margin: 0; padding-left: 9px; border-left: 2px solid var(--j-leaf); font-size: 13px; font-weight: 800; color: var(--j-leaf-deep); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.check-all { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; font-weight: 700; color: var(--j-ink-2); white-space: nowrap; }
.movie-list { max-height: 600px; overflow-y: auto; padding: 6px; }
.movie-row { display: flex; align-items: center; gap: 10px; padding: 8px; border-radius: 12px; cursor: pointer; }
.movie-row:hover { background: var(--j-card-3); }
.movie-row.picked { background: var(--j-danger-soft); }
.mr-ck { width: 16px; height: 16px; flex: 0 0 auto; }
.poster { flex: 0 0 auto; width: 40px; height: 56px; border-radius: 8px; overflow: hidden; background: var(--j-card-3); }
.poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
.mv-main { flex: 1 1 auto; min-width: 0; }
.mv-main b { display: block; font-size: 13px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mv-meta { display: flex; align-items: center; gap: 8px; margin-top: 3px; font-size: 10.5px; color: var(--j-ink-3); }
.res-tag { flex: 0 0 auto; padding: 1px 6px; border-radius: 5px; border: 1px solid var(--j-line); background: var(--j-card-2); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-weight: 700; color: var(--j-ink-2); }
.mv-path { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; opacity: .8; }
.mv-path i { margin-right: 4px; font-size: 9.5px; }

.ig-all { padding: 4px 2px 8px; }
.ig-list { display: flex; flex-direction: column; }
.ig-row { display: flex; align-items: center; gap: 10px; padding: 10px 2px; border-top: 1px solid var(--j-line-soft); cursor: pointer; }
.ig-row:first-child { border-top: 0; }
.ig-row input { width: 16px; height: 16px; flex: 0 0 auto; }
.ig-main { min-width: 0; }
.ig-main b { display: block; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ig-main small { display: block; margin-top: 2px; font-size: 10.5px; color: var(--j-ink-3); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }

@media (min-width: 768px) {
  .boards { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hdr-grid { grid-template-columns: 1fr 1fr; }
  .hdr-col { justify-content: space-between; }
  .res-grid { gap: 12px; }
}
</style>
