<script setup>
/**
 * 去重管理（管理端）：/api/dedupe/{results,scan,status,delete,ignore,whitelist,whitelist/remove}
 * 重复媒体分组（电影按条目 / 剧集按剧+版本文件夹）、策略打分扫描、勾选忽略或物理删除（二次鉴权）、白名单管理。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { api } from '../api/client'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()

const groups = ref({})
const embyUrl = ref('')
const serverId = ref('')
const loaded = ref(false)
const loading = ref(true)

const tab = ref('movies')
const selectedIds = ref(new Set())
const expanded = reactive({})

const scanning = ref(false)
const scanProgress = ref(0)
const scanMessage = ref('')
const summaryText = ref('')
const showSummary = ref(false)
let pollTimer = null

// 策略配置
const configModal = ref(false)
const strategy = ref('quality')
const customEnabled = ref(false)
const weights = reactive({ res: 40, codec: 5, hdr: 15, sub: 25 })

// 白名单
const wlModal = ref(false)
const wlItems = ref([])
const wlSelected = ref(new Set())

// 二次鉴权
const authModal = ref(false)
const authUser = ref('')
const authPwd = ref('')
const verified = ref(false)
const deleting = ref(false)

const STRATEGIES = [
  { val: 'quality', icon: '🏆', title: '画质与音效至上', desc: '优先保留 4K、高码率与杜比全景声，适合发烧友。' },
  { val: 'subs', icon: '🇨🇳', title: '中文字幕优先', desc: '画质再好不如有熟肉。优先保留携带 ASS 特效中字的资源。' },
  { val: 'size', icon: '💾', title: '空间体积最小化', desc: '严厉惩罚大体积文件，偏好 HEVC/AV1 小体积高压版。' }
]

const allItems = computed(() => {
  const map = {}
  Object.keys(groups.value).forEach((k) => {
    ;(groups.value[k] || []).forEach((it) => { map[it.item_id] = it })
  })
  return map
})

const movieGroups = computed(() => {
  const out = []
  Object.keys(groups.value).forEach((gKey, i) => {
    const items = groups.value[gKey] || []
    if (!items.length) return
    const first = items[0]
    if (first.media_type === 'Movie') {
      out.push({ key: `mv_${i}`, groupKey: gKey, title: first.title, imageId: first.item_id, itemCount: items.length, items })
    }
  })
  return out
})

const tvShows = computed(() => {
  const map = {}
  Object.keys(groups.value).forEach((gKey) => {
    const items = groups.value[gKey] || []
    if (!items.length) return
    const first = items[0]
    if (first.media_type === 'Movie') return
    const showName = first.title || '未知剧集'
    const showKey = `tv_${first.tmdb_id || showName}`
    if (!map[showKey]) map[showKey] = { key: showKey, title: showName, imageId: first.item_id, allItems: [] }
    map[showKey].allItems.push(...items)
  })
  return Object.values(map).map((show) => {
    const folders = {}
    show.allItems.forEach((item) => {
      const dir = getDirName(item.file_path)
      if (!folders[dir]) folders[dir] = { path: dir, items: [], size: 0, resSet: new Set(), codecSet: new Set(), score: 0 }
      folders[dir].items.push(item)
      folders[dir].size += Number(item.size_bytes) || 0
      folders[dir].score = Math.max(folders[dir].score, item.score || 0)
      if (item.resolution) folders[dir].resSet.add(item.resolution)
      if (item.video_codec) folders[dir].codecSet.add(item.video_codec)
    })
    const fl = Object.values(folders).sort((a, b) => b.score - a.score).map((f, idx) => ({
      id: `${show.key}_f${idx}`,
      path: f.path,
      size: f.size,
      resStr: Array.from(f.resSet).filter((x) => x && x !== '未知').join('/') || '未知',
      codecStr: Array.from(f.codecSet).filter((x) => x && x !== '未知').join('/') || '未知',
      score: f.score,
      hasRecommendedDel: f.items.some((i) => i.is_recommended_del === 1),
      items: f.items.slice().sort((a, b) => (a.season_num - b.season_num) || (a.episode_num - b.episode_num))
    }))
    return { ...show, folders: fl }
  })
})

const selCount = computed(() => selectedIds.value.size)
const selBytes = computed(() => {
  let total = 0
  selectedIds.value.forEach((id) => { total += Number((allItems.value[id] || {}).size_bytes) || 0 })
  return total
})
const selSizeText = computed(() => formatBytes(selBytes.value))

function formatBytes(bytes) {
  const b = Number(bytes) || 0
  if (!b) return '0 B'
  const k = 1024
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB']
  const i = Math.floor(Math.log(b) / Math.log(k))
  return parseFloat((b / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i]
}
function getDirName(path) {
  if (!path) return '未知目录'
  const parts = String(path).split(/[/\\]/)
  parts.pop()
  return parts.join('/') || '/'
}
function decodePart(s) {
  try { return decodeURIComponent(String(s || '')) } catch (e) { return String(s || '') }
}
function breadcrumb(path) {
  if (!path) return '未知路径'
  const parts = String(path).split(/[/\\]/).filter(Boolean).map(decodePart)
  parts.pop()
  if (!parts.length) return '根目录'
  if (parts.length <= 3) return parts.join(' ❯ ')
  return '… ❯ ' + parts.slice(-3).join(' ❯ ')
}
function playUrl(itemId) {
  const base = embyUrl.value || window.location.origin
  return `${base}/web/index.html#!/item?id=${itemId}${serverId.value ? '&serverId=' + serverId.value : ''}`
}

function isSel(id) { return selectedIds.value.has(id) }
function setSel(ids, on) {
  const next = new Set(selectedIds.value)
  ids.forEach((id) => { if (on) next.add(id); else next.delete(id) })
  selectedIds.value = next
}
function toggleItem(item) {
  if (item.is_exempt === 1) return
  setSel([item.item_id], !isSel(item.item_id))
}
function folderChecked(folder) {
  return folder.items.some((it) => it.is_exempt !== 1 && isSel(it.item_id))
}
function toggleFolder(folder) {
  const ids = folder.items.filter((it) => it.is_exempt !== 1).map((it) => it.item_id)
  setSel(ids, !folderChecked(folder))
}
function clearSelection() { selectedIds.value = new Set() }
function toggleAcc(key) { expanded[key] = !expanded[key] }

async function loadResults() {
  loading.value = true
  try {
    const d = await api.get('/api/dedupe/results')
    if (d && d.success) {
      groups.value = d.data || {}
      embyUrl.value = d.emby_url || ''
      serverId.value = d.server_id || ''
      const keys = Object.keys(groups.value)
      const pre = new Set()
      keys.forEach((k) => (groups.value[k] || []).forEach((it) => {
        if (it.is_recommended_del === 1 && it.is_exempt !== 1) pre.add(it.item_id)
      }))
      selectedIds.value = pre
      tab.value = movieGroups.value.length > 0 ? 'movies' : 'tv'
    }
  } catch (e) {
    ui.toast('去重结果加载失败', 'error')
  } finally {
    loading.value = false
    loaded.value = true
  }
}

async function startScan() {
  const payload = { strategy: customEnabled.value ? 'custom' : strategy.value }
  if (customEnabled.value) {
    payload.custom_weights = {
      res: weights.res,
      codec: weights.codec,
      hdr: weights.hdr,
      chi: weights.sub - 10,
      ass: weights.sub
    }
  }
  try {
    const d = await api.post('/api/dedupe/scan', payload)
    if (d && d.success) {
      scanning.value = true
      scanProgress.value = 0
      scanMessage.value = '正在扫描…'
      if (pollTimer) clearInterval(pollTimer)
      pollTimer = setInterval(checkStatus, 1000)
    } else ui.toast((d && d.msg) || '启动扫描失败', 'error')
  } catch (e) {
    ui.toast('启动扫描失败', 'error')
  }
}

async function checkStatus() {
  try {
    const d = await api.get('/api/dedupe/status')
    if (d && d.success) {
      const st = d.data || {}
      scanProgress.value = st.progress || 0
      scanMessage.value = st.message || ''
      if (!st.is_scanning) {
        clearInterval(pollTimer); pollTimer = null
        scanning.value = false
        if (String(st.message || '').includes('✅')) {
          summaryText.value = st.message
          showSummary.value = true
        }
        await loadResults()
      }
    }
  } catch (e) { /* 忽略 */ }
}

async function batchIgnore() {
  if (!selCount.value) return
  try {
    const items = []
    selectedIds.value.forEach((itemId) => {
      Object.keys(groups.value).forEach((gKey) => {
        const list = groups.value[gKey] || []
        if (!list.find((i) => i.item_id === itemId)) return
        const first = list[0]
        const title = first.media_type === 'Movie' ? first.title : `${first.title} S${first.season_num}E${first.episode_num}`
        if (!items.find((x) => x.group_key === gKey)) items.push({ group_key: gKey, title })
      })
    })
    const d = await api.post('/api/dedupe/ignore', { items })
    ui.toast((d && d.msg) || '已忽略', 'success')
    await loadResults()
    clearSelection()
  } catch (e) { ui.toast('操作失败', 'error') }
}

function checkAuthAndExecute() {
  if (!selCount.value) return
  if (!verified.value) {
    authModal.value = true
    try {
      const u = JSON.parse(localStorage.getItem('user') || 'null')
      if (u && (u.username || u.Name)) authUser.value = u.username || u.Name
    } catch (e) { /* 忽略 */ }
  } else if (window.confirm(`⚠️ 确定物理删除这 ${selCount.value} 个视频文件？将释放 ${selSizeText.value}。此操作不可逆！`)) {
    executeDeleteAPI('', '')
  }
}

function executeFinalDelete() {
  const u = authUser.value.trim()
  const p = authPwd.value.trim()
  if (!u || !p) { ui.toast('必须输入账号和密码！', 'warn'); return }
  authModal.value = false
  executeDeleteAPI(u, p)
}

async function executeDeleteAPI(u, p) {
  deleting.value = true
  try {
    const d = await api.post('/api/dedupe/delete', { item_ids: Array.from(selectedIds.value), username: u, password: p })
    if (d && d.success) {
      ui.toast(d.msg || '已删除', 'success')
      verified.value = true
      authPwd.value = ''
      await loadResults()
    } else {
      ui.toast((d && d.msg) || '删除失败', 'error')
    }
  } catch (e) {
    ui.toast('网络请求失败', 'error')
  } finally {
    deleting.value = false
  }
}

async function openWhitelist() {
  wlModal.value = true
  wlSelected.value = new Set()
  try {
    const d = await api.get('/api/dedupe/whitelist')
    wlItems.value = d && d.success ? (d.data || []) : []
  } catch (e) { wlItems.value = [] }
}
function toggleWl(key) {
  const next = new Set(wlSelected.value)
  if (next.has(key)) next.delete(key); else next.add(key)
  wlSelected.value = next
}
async function removeWlItems() {
  if (!wlSelected.value.size) return
  try {
    await api.post('/api/dedupe/whitelist/remove', { group_keys: Array.from(wlSelected.value) })
    ui.toast('已移出白名单', 'success')
    openWhitelist()
  } catch (e) { ui.toast('操作失败', 'error') }
}

function openConfig() { configModal.value = true }
function pickStrategy(v) { customEnabled.value = false; strategy.value = v }
function toggleCustom() {
  customEnabled.value = !customEnabled.value
  if (customEnabled.value) strategy.value = 'custom'
  else strategy.value = 'quality'
}

onMounted(loadResults)
onBeforeUnmount(() => { if (pollTimer) clearInterval(pollTimer) })
</script>

<template>
  <div class="dedupe-page">
    <PageHero title="去重管理" subtitle="释放无效的存储空间，永远为您保留最极致的视听体验。" eyebrow="DEDUPE">
      <template #actions>
        <button type="button" class="ep-btn ep-btn--sm" @click="openWhitelist"><i class="fa-solid fa-shield-halved" /> 白名单</button>
        <button type="button" class="ep-btn ep-btn--sm" @click="openConfig"><i class="fa-solid fa-sliders" /> 扫描配置</button>
        <button type="button" class="ep-btn ep-btn--sm ep-btn--primary" :disabled="scanning" @click="startScan">
          <i class="fa-solid" :class="scanning ? 'fa-circle-notch fa-spin' : 'fa-radar'" /> 智能全库扫描
        </button>
      </template>
    </PageHero>

    <div v-if="scanning" class="ep-card prog">
      <div class="prog-head"><b><i class="fa-solid fa-magnifying-glass-chart fa-shake" /> {{ scanMessage || '正在扫描…' }}</b><span class="ep-num">{{ scanProgress }}%</span></div>
      <div class="prog-bar"><i :style="{ width: scanProgress + '%' }" /></div>
    </div>
    <div v-if="showSummary && summaryText" class="sum-tip" :class="{ warn: !summaryText.includes('✅') }">{{ summaryText }}</div>

    <div v-if="loading" class="ep-card state"><i class="fa-solid fa-circle-notch fa-spin" /><span>正在读取去重结果…</span></div>

    <div v-else-if="!Object.keys(groups).length" class="ep-card empty-big">
      <i class="fa-solid fa-broom" />
      <b>未发现重复媒体</b>
      <p>点击右上「智能全库扫描」开始检索重复版本。</p>
    </div>

    <template v-else>
      <div class="tabs-head">
        <div class="ep-seg">
          <button :class="{ 'is-active': tab === 'movies' }" @click="tab = 'movies'">🎬 电影 ({{ movieGroups.length }})</button>
          <button :class="{ 'is-active': tab === 'tv' }" @click="tab = 'tv'">📺 剧集 ({{ tvShows.length }})</button>
        </div>
        <span class="ep-muted tab-tip">分类检索面板</span>
      </div>

      <!-- 电影 -->
      <div v-if="tab === 'movies'" class="grp-list">
        <div v-if="!movieGroups.length" class="ep-card empty-big sm"><b>没有需要处理的电影</b></div>
        <section v-for="g in movieGroups" :key="g.key" class="ep-card grp">
          <button type="button" class="grp-head" :aria-expanded="!!expanded[g.key]" @click="toggleAcc(g.key)">
            <img class="mini-poster" :src="`/api/proxy/smart_image?item_id=${g.imageId}&type=Primary`" alt="">
            <span class="grp-title">🎬 {{ g.title }}<small>包含 {{ g.itemCount }} 个重复版本</small></span>
            <i class="fa-solid fa-chevron-down chev" :class="{ open: expanded[g.key] }" />
          </button>
          <div v-show="expanded[g.key]" class="grp-body">
            <div
              v-for="item in g.items"
              :key="item.item_id"
              class="row"
              :class="{ sel: isSel(item.item_id), exempt: item.is_exempt === 1 }"
              @click="toggleItem(item)"
            >
              <input type="checkbox" class="cb" :checked="isSel(item.item_id)" :disabled="item.is_exempt === 1" aria-label="选择版本" @click.stop @change="toggleItem(item)">
              <div class="row-main">
                <a :href="playUrl(item.item_id)" target="_blank" rel="noopener" class="fname" :title="item.file_name" @click.stop>{{ item.file_name }}</a>
                <div class="fpath" :title="item.file_path">{{ breadcrumb(item.file_path) }}</div>
                <div class="row-meta">
                  <span class="size">{{ formatBytes(item.size_bytes) }}</span>
                  <span class="codec">{{ item.video_codec || '未知' }} | {{ item.audio_codec || '未知' }}</span>
                  <span class="b res">{{ item.resolution }}</span>
                  <span v-if="item.has_dovi === 1" class="b dovi"><i class="fa-solid fa-wand-magic-sparkles" /> DoVi</span>
                  <span v-if="item.has_ass_sub === 1" class="b ass">中字 ASS</span>
                </div>
              </div>
              <div class="row-act">
                <span v-if="item.is_exempt === 1" class="tag ok">豁免</span>
                <span v-else-if="item.is_recommended_del === 1" class="tag danger"><i class="fa-solid fa-trash-can" /> 清理</span>
                <span v-else-if="item.score === g.items[0].score" class="tag leaf"><i class="fa-solid fa-trophy" /> 最佳</span>
              </div>
            </div>
          </div>
        </section>
      </div>

      <!-- 剧集 -->
      <div v-else class="grp-list">
        <div v-if="!tvShows.length" class="ep-card empty-big sm"><b>没有需要处理的剧集</b></div>
        <section v-for="show in tvShows" :key="show.key" class="ep-card grp">
          <button type="button" class="grp-head" :aria-expanded="!!expanded[show.key]" @click="toggleAcc(show.key)">
            <img class="mini-poster" :src="`/api/proxy/smart_image?item_id=${show.imageId}&type=Primary`" alt="">
            <span class="grp-title">
              <a :href="playUrl(show.imageId)" target="_blank" rel="noopener" class="show-link" @click.stop>📺 {{ show.title }}</a>
              <small>发现 {{ show.folders.length }} 个版本文件夹</small>
            </span>
            <i class="fa-solid fa-chevron-down chev" :class="{ open: expanded[show.key] }" />
          </button>
          <div v-show="expanded[show.key]" class="grp-body">
            <div v-for="f in show.folders" :key="f.id" class="folder">
              <div class="folder-head" @click="toggleAcc(f.id)">
                <input type="checkbox" class="cb" :checked="folderChecked(f)" aria-label="全选该文件夹" @click.stop @change="toggleFolder(f)">
                <div class="folder-main">
                  <a :href="playUrl(f.items[0] && f.items[0].item_id)" target="_blank" rel="noopener" class="fpath bold" :title="f.path" @click.stop>{{ breadcrumb(f.path) }}</a>
                  <div class="row-meta">
                    <span class="cnt">包含 {{ f.items.length }} 集</span>
                    <span class="codec">{{ formatBytes(f.size) }} | {{ f.resStr }} | {{ f.codecStr }}</span>
                  </div>
                  <span v-if="f.hasRecommendedDel" class="f-tag danger"><i class="fa-solid fa-triangle-exclamation" /> 此版本已被判为劣势，勾选以清理</span>
                  <span v-else class="f-tag leaf"><i class="fa-solid fa-trophy" /> 高分版本目录，建议保留</span>
                </div>
                <i class="fa-solid fa-chevron-down chev sm" :class="{ open: expanded[f.id] }" />
              </div>
              <div v-show="expanded[f.id]" class="folder-body">
                <div
                  v-for="item in f.items"
                  :key="item.item_id"
                  class="row sm"
                  :class="{ sel: isSel(item.item_id) }"
                  @click="toggleItem(item)"
                >
                  <input type="checkbox" class="cb" :checked="isSel(item.item_id)" :disabled="item.is_exempt === 1" aria-label="选择单集" @click.stop @change="toggleItem(item)">
                  <div class="row-main">
                    <a :href="playUrl(item.item_id)" target="_blank" rel="noopener" class="fname" :title="item.file_name" @click.stop>
                      <span class="ep-tag">S{{ String(item.season_num).padStart(2, '0') }}E{{ String(item.episode_num).padStart(2, '0') }}</span>{{ item.file_name }}
                    </a>
                    <div class="row-meta">
                      <span class="size">{{ formatBytes(item.size_bytes) }}</span>
                      <span v-if="item.resolution === '4K' || item.resolution === '1080P'" class="b res">{{ item.resolution }}</span>
                      <span class="ep-tag2" :class="item.is_recommended_del ? 'del' : 'keep'">{{ item.is_recommended_del ? '清理项' : '保留项' }}</span>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </section>
      </div>
    </template>

    <!-- 悬浮操作条 -->
    <transition name="pill">
      <div v-if="selCount > 0" class="action-pill">
        <span class="pill-info"><b>{{ selCount }}</b> 项 · {{ selSizeText }}</span>
        <button type="button" class="pill-x" aria-label="清空选择" @click="clearSelection"><i class="fa-solid fa-xmark" /></button>
        <button type="button" class="ep-btn ep-btn--sm" @click="batchIgnore">忽略</button>
        <button type="button" class="ep-btn ep-btn--sm ep-btn--danger" :disabled="deleting" @click="checkAuthAndExecute">
          <i class="fa-solid" :class="deleting ? 'fa-circle-notch fa-spin' : 'fa-trash-can'" /> 删除
        </button>
      </div>
    </transition>

    <!-- 扫描配置 -->
    <ModalSheet v-model="configModal" title="打分引擎策略配置">
      <div class="st-grid">
        <button
          v-for="s in STRATEGIES"
          :key="s.val"
          type="button"
          class="st-card"
          :class="{ on: !customEnabled && strategy === s.val }"
          @click="pickStrategy(s.val)"
        >
          <span class="st-ico">{{ s.icon }}</span>
          <b>{{ s.title }}</b>
          <small>{{ s.desc }}</small>
        </button>
      </div>
      <div class="custom-head" @click="toggleCustom">
        <b><i class="fa-solid fa-code-branch" /> 极客自定义权重</b>
        <input type="checkbox" :checked="customEnabled" aria-label="启用自定义权重" @click.stop @change="toggleCustom">
      </div>
      <div v-if="customEnabled" class="custom-panel">
        <div class="sl-row">
          <label>📺 画质指标 (分辨率/码率)<span>{{ weights.res }}</span></label>
          <input v-model.number="weights.res" type="range" min="0" max="100">
        </div>
        <div class="sl-row">
          <label>🗜️ 编码与体积 (HEVC/AV1)<span>{{ weights.codec }}</span></label>
          <input v-model.number="weights.codec" type="range" min="0" max="100">
        </div>
        <div class="sl-row">
          <label>✨ 特效指标 (HDR/DoVi)<span>{{ weights.hdr }}</span></label>
          <input v-model.number="weights.hdr" type="range" min="0" max="100">
        </div>
        <div class="sl-row">
          <label>🇨🇳 字幕指标 (中文字幕/ASS)<span>{{ weights.sub }}</span></label>
          <input v-model.number="weights.sub" type="range" min="0" max="100">
        </div>
      </div>
      <template #footer>
        <button type="button" class="ep-btn" @click="configModal = false">取消</button>
        <button type="button" class="ep-btn ep-btn--primary" @click="configModal = false">确认保存</button>
      </template>
    </ModalSheet>

    <!-- 白名单 -->
    <ModalSheet v-model="wlModal" title="去重白名单">
      <div v-if="!wlItems.length" class="empty-line">白名单空空如也</div>
      <label v-for="item in wlItems" :key="item.group_key" class="wl-row">
        <input type="checkbox" :checked="wlSelected.has(item.group_key)" @change="toggleWl(item.group_key)">
        <span class="wl-main">
          <b>{{ item.title || item.group_key }}</b>
          <small>添加于: {{ String(item.created_at || '').substring(0, 16) }}</small>
        </span>
      </label>
      <template #footer>
        <button type="button" class="ep-btn" @click="wlModal = false">关闭</button>
        <button type="button" class="ep-btn ep-btn--danger" :disabled="!wlSelected.size" @click="removeWlItems">移出白名单</button>
      </template>
    </ModalSheet>

    <!-- 物理删除二次鉴权 -->
    <ModalSheet v-model="authModal" title="危险操作确权">
      <p class="danger-tip"><i class="fa-solid fa-triangle-exclamation" /> 即将物理删除 <b>{{ selCount }}</b> 个文件，释放 <b>{{ selSizeText }}</b>。此操作不可逆，请输入管理员账号密码确权。</p>
      <label class="ep-label">账号</label>
      <input v-model="authUser" class="ep-input" autocomplete="off">
      <label class="ep-label">密码</label>
      <input v-model="authPwd" class="ep-input" type="password" autocomplete="off" @keydown.enter="executeFinalDelete">
      <template #footer>
        <button type="button" class="ep-btn" @click="authModal = false">取消</button>
        <button type="button" class="ep-btn ep-btn--danger" :disabled="deleting" @click="executeFinalDelete">确权并物理删除</button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.dedupe-page { display: flex; flex-direction: column; gap: 12px; color: var(--j-ink); }
.prog { padding: 12px 14px; }
.prog-head { display: flex; justify-content: space-between; align-items: center; font-size: 12.5px; margin-bottom: 8px; gap: 10px; }
.prog-bar { height: 7px; border-radius: 99px; background: var(--j-card-3); overflow: hidden; }
.prog-bar i { display: block; height: 100%; border-radius: 99px; background: linear-gradient(90deg, var(--j-leaf), var(--j-leaf-deep)); transition: width .4s; }
.sum-tip { padding: 9px 14px; border-radius: 12px; background: var(--j-ok-soft); border: 1px solid var(--j-ok-line); color: var(--j-ok); font-size: 12px; }
.sum-tip.warn { background: var(--j-warn-soft); border-color: var(--j-warn-line); color: var(--j-warn); }
.state { display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 30px 16px; font-size: 12.5px; color: var(--j-ink-3); }
.state i { font-size: 20px; color: var(--j-leaf); }
.empty-big { display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 34px 18px; text-align: center; }
.empty-big.sm { padding: 20px; }
.empty-big > i { font-size: 26px; color: var(--j-leaf); }
.empty-big b { font-size: 15px; }
.empty-big p { margin: 0; font-size: 12px; color: var(--j-ink-3); }
.tabs-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.tab-tip { font-size: 11px; }
.grp-list { display: flex; flex-direction: column; gap: 10px; }
.grp { padding: 0; overflow: hidden; }
.grp-head { display: flex; align-items: center; gap: 10px; width: 100%; padding: 10px 14px; border: 0; background: var(--j-card-2); text-align: left; color: var(--j-ink); }
.grp-head:hover { background: var(--j-card-3); }
.mini-poster { width: 32px; height: 48px; object-fit: cover; border-radius: 6px; background: var(--j-card-3); flex: 0 0 auto; }
.grp-title { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 2px; font-size: 13.5px; font-weight: 800; }
.grp-title small { font-size: 10.5px; font-weight: 700; color: var(--j-leaf-deep); }
.show-link { color: inherit; text-decoration: none; }
.show-link:hover { color: var(--j-leaf-deep); }
.chev { font-size: 12px; color: var(--j-ink-4); transition: transform .25s; flex: 0 0 auto; }
.chev.open { transform: rotate(180deg); }
.chev.sm { font-size: 10px; }
.grp-body { border-top: 1px solid var(--j-line-soft); }
.row { display: flex; align-items: flex-start; gap: 10px; padding: 10px 14px; border-bottom: 1px solid var(--j-line-soft); cursor: pointer; }
.row:last-child { border-bottom: 0; }
.row:hover { background: var(--j-card-2); }
.row.sel { background: var(--j-danger-soft); }
.row.exempt { cursor: default; opacity: .7; }
.row.sm { padding: 7px 14px 7px 18px; }
.cb { margin-top: 3px; width: 15px; height: 15px; accent-color: var(--j-leaf-deep); flex: 0 0 auto; }
.row-main { flex: 1 1 auto; min-width: 0; }
.fname { display: block; font-size: 13px; font-weight: 700; color: var(--j-ink); text-decoration: none; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.fname:hover { color: var(--j-leaf-deep); }
.fpath { font-size: 10.5px; color: var(--j-ink-4); font-family: ui-monospace, monospace; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; margin: 2px 0 4px; }
.fpath.bold { font-size: 12px; font-weight: 700; color: var(--j-ink); font-family: inherit; }
.row-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 5px 7px; font-size: 10px; color: var(--j-ink-3); }
.size { font-family: ui-monospace, monospace; background: var(--j-card-3); padding: 1px 5px; border-radius: 4px; }
.codec { color: var(--j-ink-4); }
.b { padding: 1px 5px; border-radius: 4px; font-weight: 700; font-size: 9.5px; }
.b.res { color: var(--j-leaf-deep); border: 1px solid var(--j-leaf-line); background: var(--j-leaf-soft); }
.b.dovi { color: var(--j-warn); background: var(--j-warn-soft); border: 1px solid var(--j-warn-line); }
.b.ass { color: var(--j-ok); background: var(--j-ok-soft); border: 1px solid var(--j-ok-line); }
.ep-tag { color: var(--j-leaf-deep); font-family: ui-monospace, monospace; margin-right: 4px; font-size: 11px; }
.ep-tag2 { font-size: 9.5px; font-weight: 700; }
.ep-tag2.del { color: var(--j-danger); }
.ep-tag2.keep { color: var(--j-leaf-deep); }
.row-act { flex: 0 0 auto; padding-top: 2px; }
.tag { font-size: 10px; font-weight: 700; }
.tag.ok { color: var(--j-leaf-deep); }
.tag.danger { color: var(--j-danger); }
.tag.leaf { color: var(--j-leaf-deep); }
.folder { border-bottom: 1px solid var(--j-line-soft); }
.folder:last-child { border-bottom: 0; }
.folder-head { display: flex; align-items: flex-start; gap: 10px; padding: 11px 14px; cursor: pointer; }
.folder-head:hover { background: var(--j-card-2); }
.folder-main { flex: 1 1 auto; min-width: 0; }
.cnt { background: var(--j-card-3); padding: 1px 6px; border-radius: 4px; font-weight: 700; color: var(--j-ink-2); }
.f-tag { display: inline-block; margin-top: 5px; font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: 6px; }
.f-tag.danger { color: var(--j-danger); background: var(--j-danger-soft); }
.f-tag.leaf { color: var(--j-leaf-deep); background: var(--j-leaf-soft); }
.folder-body { background: var(--j-card-2); border-top: 1px solid var(--j-line-soft); }
.action-pill { position: fixed; z-index: 60; left: 50%; transform: translateX(-50%); bottom: 86px; display: flex; align-items: center; gap: 8px; padding: 8px 10px 8px 16px; border-radius: 999px; background: var(--j-ink); color: #FBF7EE; box-shadow: var(--j-shadow-pop); }
.pill-info { font-size: 12px; white-space: nowrap; }
.pill-info b { font-size: 14px; }
.pill-x { width: 24px; height: 24px; border-radius: 50%; border: 0; background: rgba(255, 255, 255, .14); color: #FBF7EE; font-size: 11px; }
.action-pill .ep-btn { background: rgba(255, 255, 255, .14); border-color: transparent; color: #FBF7EE; }
.action-pill .ep-btn--danger { background: var(--j-danger); color: #fff; }
.pill-enter-active, .pill-leave-active { transition: opacity .2s, transform .2s; }
.pill-enter-from, .pill-leave-to { opacity: 0; transform: translate(-50%, 24px); }
.st-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin-bottom: 14px; }
.st-card { display: flex; flex-direction: column; gap: 4px; padding: 12px; border-radius: 14px; border: 2px solid var(--j-line); background: var(--j-card); text-align: left; color: var(--j-ink); }
.st-card.on { border-color: var(--j-leaf-deep); background: var(--j-leaf-soft); }
.st-ico { font-size: 20px; }
.st-card b { font-size: 12.5px; }
.st-card small { font-size: 10.5px; color: var(--j-ink-3); line-height: 1.5; }
.custom-head { display: flex; align-items: center; justify-content: space-between; padding: 12px 0 4px; border-top: 1px solid var(--j-line-soft); cursor: pointer; font-size: 12.5px; }
.custom-head i { color: var(--j-leaf); margin-right: 4px; }
.custom-head input { width: 16px; height: 16px; accent-color: var(--j-leaf-deep); }
.custom-panel { margin-top: 8px; padding: 12px; border-radius: 14px; background: var(--j-card-2); border: 1px solid var(--j-line-soft); display: flex; flex-direction: column; gap: 12px; }
.sl-row label { display: flex; justify-content: space-between; font-size: 11.5px; font-weight: 700; color: var(--j-ink-2); margin-bottom: 5px; }
.sl-row label span { color: var(--j-leaf-deep); font-family: ui-monospace, monospace; }
.sl-row input[type="range"] { width: 100%; accent-color: var(--j-leaf-deep); }
.empty-line { text-align: center; font-size: 12px; color: var(--j-ink-3); padding: 20px 0; }
.wl-row { display: flex; align-items: center; gap: 10px; padding: 9px 4px; border-bottom: 1px solid var(--j-line-soft); cursor: pointer; }
.wl-row input { width: 15px; height: 15px; accent-color: var(--j-leaf-deep); }
.wl-main { min-width: 0; display: flex; flex-direction: column; }
.wl-main b { font-size: 12.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.wl-main small { font-size: 10.5px; color: var(--j-ink-3); font-family: ui-monospace, monospace; }
.danger-tip { margin: 0 0 12px; padding: 10px 12px; border-radius: 12px; background: var(--j-danger-soft); border: 1px solid var(--j-danger-line); color: var(--j-danger); font-size: 12px; line-height: 1.6; }
.ep-label { display: block; margin: 10px 2px 5px; font-size: 11px; font-weight: 700; color: var(--j-ink-3); }
@media (max-width: 620px) {
  .st-grid { grid-template-columns: 1fr; }
  .action-pill { bottom: 118px; }
  .row { padding: 9px 12px; }
  .grp-head { padding: 9px 12px; }
}
</style>
