<script setup>
/**
 * 工单大厅（管理端）：求片管理（审核 / 入库 / 拒绝）与用户报错工单。
 * 接口：/api/manage/requests · /api/manage/requests/batch · /api/manage/feedback · /action · /batch
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { useUiStore } from '../stores/ui'
import { posterUrl } from '../utils/format'
import {
  batchFeedback,
  batchRequests,
  feedbackAction,
  fetchManageFeedback,
  fetchManageRequests
} from '../api/admin'

const ui = useUiStore()
const route = useRoute()

const PAGE_SIZE = 12
const REASONS = ['影片未上映', '剧集未开播', '未找到可用资源', '质量太差等待洗版', '18+/成人色情内容', '不接受短剧', '其他原因...']
const FEED_TABS = [
  { key: 'all', label: '全部' },
  { key: 0, label: '待核实' },
  { key: 1, label: '修复中' },
  { key: 2, label: '已解决' },
  { key: 3, label: '已忽略' }
]
const REQ_TABS = [
  { key: 'pending', label: '待审核' },
  { key: 'done', label: '已入库' },
  { key: 'rejected', label: '已拒绝' },
  { key: 'all', label: '全部' }
]

const viewMode = ref(route.query.tab === 'feedback' ? 'feedback' : 'request')
const busy = ref(false)

/* ---- 求片 ---- */
const requests = ref([])
const reqLoading = ref(true)
const reqError = ref('')
const reqPage = ref(1)
const filterStatus = ref('pending')
const scope = ref('all')
const selectedKeys = ref([])

/* ---- 报错 ---- */
const feedbacks = ref([])
const fbLoading = ref(true)
const fbError = ref('')
const fbPage = ref(1)
const feedFilter = ref('all')
const selectedFeeds = ref([])

/* ---- 拒绝弹层 ---- */
const reject = reactive({ open: false, items: [], reasonType: REASONS[2], custom: '', mode: 'req' })

let timer = null

/* ============ 求片：派生数据 ============ */
const scopedRequests = computed(() => (scope.value === 'mine' ? requests.value.filter((r) => !!r.mine) : requests.value))
const scopeCounts = computed(() => ({
  all: requests.value.length,
  mine: requests.value.filter((r) => !!r.mine).length
}))
const reqCounts = computed(() => {
  const c = { pending: 0, done: 0, rejected: 0, all: 0 }
  scopedRequests.value.forEach((r) => {
    c.all++
    if (r.status === 2) c.done++
    else if (r.status === 3) c.rejected++
    else c.pending++
  })
  return c
})
const filteredRequests = computed(() => {
  const base = scopedRequests.value
  if (filterStatus.value === 'pending') return base.filter((r) => r.status === 0 || r.status === 1 || r.status === 4)
  if (filterStatus.value === 'done') return base.filter((r) => r.status === 2)
  if (filterStatus.value === 'rejected') return base.filter((r) => r.status === 3)
  return base
})
const reqTotalPages = computed(() => Math.max(1, Math.ceil(filteredRequests.value.length / PAGE_SIZE)))
const reqCurPage = computed(() => Math.min(Math.max(1, reqPage.value), reqTotalPages.value))
const pagedRequests = computed(() => {
  const start = (reqCurPage.value - 1) * PAGE_SIZE
  return filteredRequests.value.slice(start, start + PAGE_SIZE)
})
const reqPageList = computed(() => pageList(reqCurPage.value, reqTotalPages.value))
const emptyText = computed(() => {
  if (scope.value === 'mine') return filterStatus.value === 'all' ? '当前账号还没有提交过求片' : '我的求片中当前分类暂无记录'
  return '当前分类下暂无求片'
})
const allPageSelected = computed(() => pagedRequests.value.length > 0 && pagedRequests.value.every((i) => selectedKeys.value.includes(keyOf(i))))

/* ============ 报错：派生数据 ============ */
const filteredFeedbacks = computed(() => {
  if (feedFilter.value === 'all') return feedbacks.value
  return feedbacks.value.filter((f) => f.status === feedFilter.value)
})
const fbTotalPages = computed(() => Math.max(1, Math.ceil(filteredFeedbacks.value.length / PAGE_SIZE)))
const fbCurPage = computed(() => Math.min(Math.max(1, fbPage.value), fbTotalPages.value))
const pagedFeedbacks = computed(() => {
  const start = (fbCurPage.value - 1) * PAGE_SIZE
  return filteredFeedbacks.value.slice(start, start + PAGE_SIZE)
})
const fbPageList = computed(() => pageList(fbCurPage.value, fbTotalPages.value))
const allFbSelected = computed(() => pagedFeedbacks.value.length > 0 && pagedFeedbacks.value.every((f) => selectedFeeds.value.includes(f.id)))
const fbPendingCount = computed(() => feedbacks.value.filter((f) => f.status === 0).length)

function pageList(cur, total) {
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1)
  const out = [1]
  if (cur > 4) out.push('…')
  const lo = Math.max(2, cur - 1)
  const hi = Math.min(total - 1, cur + 1)
  for (let i = lo; i <= hi; i++) out.push(i)
  if (cur < total - 3) out.push('…')
  out.push(total)
  return out
}

function keyOf(i) { return `${i.tmdb_id}_${i.season}` }
function pillClass(st) {
  if (st === 2) return 'done'
  if (st === 3) return 'reject'
  if (st === 1 || st === 4) return 'doing'
  return 'pending'
}
function statusText(st) {
  if (st === 2) return '已入库'
  if (st === 3) return '已拒绝'
  if (st === 1) return '自动下载中'
  if (st === 4) return '手动接单中'
  return '待审核'
}
function pctOf(item) {
  const total = Number(item.ep_total || 0)
  if (total <= 0) return 0
  const done = Math.max(0, Math.min(total, Number(item.ep_done || 0)))
  return Math.round((done * 100) / total)
}
function keysAsObjects() {
  return selectedKeys.value.map((k) => {
    const p = k.split('_')
    return { tmdb_id: parseInt(p[0], 10), season: parseInt(p[1], 10) }
  })
}

/* ============ 数据加载 ============ */
async function loadRequests(silent = false) {
  if (!silent) reqLoading.value = true
  try {
    const d = await fetchManageRequests()
    if (!d.ok) throw new Error(d.message || '接口返回异常')
    requests.value = d.rows
    reqError.value = ''
    const cur = d.rows.map(keyOf)
    selectedKeys.value = selectedKeys.value.filter((k) => cur.includes(k))
  } catch (e) {
    reqError.value = '求片列表加载失败：' + ((e && e.message) || '网络异常')
    if (silent) ui.toast('求片列表刷新失败', 'error')
  } finally {
    reqLoading.value = false
  }
}

async function loadFeedback(silent = false) {
  if (!silent) fbLoading.value = true
  try {
    const d = await fetchManageFeedback()
    if (!d.ok) throw new Error(d.message || '接口返回异常')
    feedbacks.value = d.rows
    fbError.value = ''
    const ids = d.rows.map((f) => f.id)
    selectedFeeds.value = selectedFeeds.value.filter((id) => ids.includes(id))
  } catch (e) {
    fbError.value = '报错列表加载失败：' + ((e && e.message) || '网络异常')
    if (!silent) ui.toast(fbError.value, 'error')
  } finally {
    fbLoading.value = false
  }
}

function refresh() {
  if (viewMode.value === 'request') loadRequests()
  else loadFeedback()
}

function switchView(mode) {
  if (viewMode.value === mode) return
  viewMode.value = mode
  if (mode === 'request') loadRequests()
  else loadFeedback()
}

function setScope(s) {
  if (scope.value === s) return
  scope.value = s
  selectedKeys.value = []
}

/* ============ 求片：操作 ============ */
function toggleSelectAll() {
  const keys = pagedRequests.value.map(keyOf)
  if (allPageSelected.value) selectedKeys.value = selectedKeys.value.filter((k) => !keys.includes(k))
  else selectedKeys.value = Array.from(new Set([...selectedKeys.value, ...keys]))
}

async function doAction(item, action) {
  if (busy.value) return
  if (action === 'delete' && !window.confirm('物理删除将无法恢复，确定吗？')) return
  busy.value = true
  try {
    const d = await batchRequests([{ tmdb_id: item.tmdb_id, season: item.season }], action)
    ui.toast((d && d.message) || (d && d.status === 'success' ? '操作成功' : '操作失败'), d && d.status === 'success' ? 'success' : 'error')
    await loadRequests(true)
  } catch (e) {
    ui.toast((e && e.message) || '网络请求失败', 'error')
  } finally {
    busy.value = false
  }
}

async function batchAction(action) {
  if (busy.value || !selectedKeys.value.length) return
  if (action === 'delete' && !window.confirm('确认物理删除选中的求片项目吗？不可恢复！')) return
  busy.value = true
  try {
    const d = await batchRequests(keysAsObjects(), action)
    ui.toast((d && d.message) || (d && d.status === 'success' ? '操作成功' : '操作失败'), d && d.status === 'success' ? 'success' : 'error')
    if (d && d.status === 'success') selectedKeys.value = []
    await loadRequests(true)
  } catch (e) {
    ui.toast((e && e.message) || '批量操作失败', 'error')
  } finally {
    busy.value = false
  }
}

function openReject(items) {
  reject.items = items
  reject.reasonType = REASONS[2]
  reject.custom = ''
  reject.mode = 'req'
  reject.open = true
}

async function submitReject() {
  if (busy.value) return
  const finalReason = reject.reasonType === '其他原因...' ? reject.custom.trim() : reject.reasonType
  if (!finalReason) { ui.toast('请输入具体拒绝原因', 'error'); return }
  busy.value = true
  try {
    if (reject.mode === 'req') {
      const d = await batchRequests(reject.items, 'reject', finalReason)
      ui.toast((d && d.message) || (d && d.status === 'success' ? '已拒绝' : '操作失败'), d && d.status === 'success' ? 'success' : 'error')
      reject.open = false
      selectedKeys.value = []
      await loadRequests(true)
    } else {
      const ids = reject.items.map((x) => x.id).filter((x) => x !== undefined)
      const d = await batchFeedback(ids, 'reject')
      ui.toast((d && d.message) || (d && d.status === 'success' ? '已忽略' : '操作失败'), d && d.status === 'success' ? 'success' : 'error')
      reject.open = false
      selectedFeeds.value = []
      await loadFeedback(true)
    }
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  } finally {
    busy.value = false
  }
}

/* ============ 报错：操作 ============ */
function toggleSelectAllFeeds() {
  const ids = pagedFeedbacks.value.map((f) => f.id)
  if (allFbSelected.value) selectedFeeds.value = selectedFeeds.value.filter((id) => !ids.includes(id))
  else selectedFeeds.value = Array.from(new Set([...selectedFeeds.value, ...ids]))
}

async function feedActionOne(item, action) {
  if (busy.value) return
  if (action === 'delete' && !window.confirm('删除工单？')) return
  busy.value = true
  try {
    const d = await feedbackAction(item.id, action)
    ui.toast((d && d.message) || (d && d.status === 'success' ? '操作成功' : '操作失败'), d && d.status === 'success' ? 'success' : 'error')
    await loadFeedback(true)
  } catch (e) {
    ui.toast('操作失败', 'error')
  } finally {
    busy.value = false
  }
}

async function batchFeed(action) {
  if (busy.value || !selectedFeeds.value.length) return
  if (action === 'delete' && !window.confirm('确认批量删除选中的报错记录吗？')) return
  busy.value = true
  try {
    const d = await batchFeedback(selectedFeeds.value, action)
    ui.toast((d && d.message) || (d && d.status === 'success' ? '操作成功' : '操作失败'), d && d.status === 'success' ? 'success' : 'error')
    if (d && d.status === 'success') selectedFeeds.value = []
    await loadFeedback(true)
  } catch (e) {
    ui.toast('批量操作失败', 'error')
  } finally {
    busy.value = false
  }
}

watch(filterStatus, () => { reqPage.value = 1 })
watch(scope, () => { reqPage.value = 1 })
watch(feedFilter, () => { fbPage.value = 1 })

onMounted(() => {
  loadRequests()
  loadFeedback()
  timer = setInterval(() => {
    if (busy.value || reject.open) return
    if (viewMode.value === 'request') loadRequests(true)
    else loadFeedback(true)
  }, 30000)
})

onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
})
</script>

<template>
  <div class="ra">
    <header class="head">
      <div class="head-t">
        <h1>{{ viewMode === 'request' ? '求片管理' : '用户报错工单' }}</h1>
        <p v-if="viewMode === 'request'">审核用户求片 · 同意 / 拒绝 / 删除，完成上片后更新已入库与入库进度</p>
        <p v-else>追踪资源质量 · 及时修复用户反馈</p>
      </div>
      <div class="head-tools">
        <div class="ep-seg">
          <button type="button" :class="{ 'is-active': viewMode === 'request' }" @click="switchView('request')">
            <i class="fa-solid fa-clapperboard" aria-hidden="true" /> 求片
          </button>
          <button type="button" :class="{ 'is-active': viewMode === 'feedback' }" @click="switchView('feedback')">
            <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" /> 报错
            <span v-if="fbPendingCount" class="dot-cnt">{{ fbPendingCount }}</span>
          </button>
        </div>
        <button type="button" class="ep-btn ep-btn--sm" :disabled="busy" @click="refresh">
          <i class="fa-solid fa-rotate-right" aria-hidden="true" /> 刷新
        </button>
        <router-link class="ep-btn ep-btn--sm ep-btn--primary" to="/reqs" target="_blank" rel="noopener">
          <i class="fa-solid fa-arrow-up-right-from-square" aria-hidden="true" /> 前往用户前台
        </router-link>
      </div>
    </header>

    <!-- ================= 求片管理 ================= -->
    <div v-if="viewMode === 'request'">
      <div class="bar">
        <div class="scopes" role="tablist" aria-label="求片范围">
          <button type="button" :class="{ on: scope === 'all' }" role="tab" :aria-selected="scope === 'all'" @click="setScope('all')">
            <i class="fa-solid fa-globe" aria-hidden="true" /> 全站求片 <em>{{ scopeCounts.all }}</em>
          </button>
          <button type="button" :class="{ on: scope === 'mine' }" role="tab" :aria-selected="scope === 'mine'" @click="setScope('mine')">
            <i class="fa-solid fa-user" aria-hidden="true" /> 我的求片 <em>{{ scopeCounts.mine }}</em>
          </button>
        </div>
        <div class="tabs" role="tablist" aria-label="求片分类">
          <button
            v-for="t in REQ_TABS"
            :key="t.key"
            type="button"
            class="tab"
            :class="{ on: filterStatus === t.key }"
            @click="filterStatus = t.key"
          >
            {{ t.label }} <em>{{ reqCounts[t.key] }}</em>
          </button>
        </div>
        <div class="tools">
          <label v-if="filteredRequests.length" class="chk">
            <input type="checkbox" :checked="allPageSelected" @change="toggleSelectAll" />
            全选当前列表
          </label>
          <template v-if="selectedKeys.length">
            <span class="sel-n">已选 {{ selectedKeys.length }}</span>
            <button type="button" class="mini ok" :disabled="busy" @click="batchAction('approve')">批量同意</button>
            <button type="button" class="mini no" :disabled="busy" @click="openReject(keysAsObjects())">批量拒绝</button>
            <button type="button" class="mini del" :disabled="busy" @click="batchAction('delete')">批量删除</button>
          </template>
        </div>
      </div>

      <div v-if="reqLoading && !requests.length" class="loading"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true" /> 正在加载求片工单…</div>
      <div v-else-if="reqError && !requests.length" class="ep-card ep-empty">
        <i class="fa-solid fa-circle-exclamation" aria-hidden="true" />
        <span>{{ reqError }}</span>
        <button type="button" class="ep-btn ep-btn--sm" @click="loadRequests()">重新加载</button>
      </div>
      <template v-else>
        <div v-if="reqError" class="warnbar">
          <span><i class="fa-solid fa-triangle-exclamation" aria-hidden="true" /> 刷新失败，当前显示上次加载的数据</span>
          <button type="button" @click="loadRequests()">重试</button>
        </div>
        <div v-if="filteredRequests.length" class="grid">
          <article v-for="item in pagedRequests" :key="keyOf(item)" class="card" :class="{ sel: selectedKeys.includes(keyOf(item)) }">
            <div class="poster">
              <img v-if="item.poster_path" :src="posterUrl(item.poster_path, 400)" :alt="item.title" loading="lazy" />
              <div v-else class="ph"><i class="fa-solid fa-clapperboard" aria-hidden="true" /></div>
              <span class="pill" :class="pillClass(item.status)">{{ statusText(item.status) }}</span>
              <input
                type="checkbox"
                class="pick"
                :checked="selectedKeys.includes(keyOf(item))"
                :aria-label="'选择 ' + item.title"
                @change="selectedKeys.includes(keyOf(item)) ? selectedKeys = selectedKeys.filter(k => k !== keyOf(item)) : selectedKeys.push(keyOf(item))"
              />
              <div v-if="item.status === 2 && item.ep_total > 0" class="prog">
                <div class="prog-top"><span>入库进度</span><span>{{ item.ep_done || 0 }}/{{ item.ep_total }}</span></div>
                <div class="prog-bar"><i :style="{ width: pctOf(item) + '%' }" /></div>
              </div>
            </div>
            <div class="body">
              <div class="title" :title="item.title">{{ item.base_title || item.title }}</div>
              <div class="meta">
                <span class="kind">{{ item.media_type === 'tv' ? '剧集' : '电影' }}</span>
                <span>{{ item.year || '年份未知' }}</span>
                <span v-if="item.media_type === 'tv' && item.season > 0">第 {{ item.season }} 季</span>
              </div>
              <div class="req-user"><i class="fa-solid fa-user" aria-hidden="true" /><span>{{ item.requested_by || '—' }}</span></div>
              <div class="acts">
                <button v-if="item.status === 0" type="button" class="btn ok" :disabled="busy" @click="doAction(item, 'approve')">
                  <i class="fa-solid fa-check" aria-hidden="true" /> 同意
                </button>
                <button v-if="item.status === 1 || item.status === 4" type="button" class="btn finish" :disabled="busy" title="完成上片并标记已入库" @click="doAction(item, 'finish')">
                  <i class="fa-solid fa-box-archive" aria-hidden="true" /> 入库
                </button>
                <button v-if="item.status === 0 || item.status === 1 || item.status === 4" type="button" class="btn no" :disabled="busy" @click="openReject([{ tmdb_id: item.tmdb_id, season: item.season }])">
                  <i class="fa-solid fa-xmark" aria-hidden="true" /> 拒绝
                </button>
                <button type="button" class="btn del" title="删除" aria-label="删除" :disabled="busy" @click="doAction(item, 'delete')">
                  <i class="fa-regular fa-trash-can" aria-hidden="true" />
                </button>
              </div>
            </div>
          </article>
        </div>
        <div v-else-if="!reqLoading" class="ep-card ep-empty">
          <i class="fa-solid fa-clapperboard" aria-hidden="true" />
          <span>{{ emptyText }}</span>
        </div>
      </template>

      <div v-if="reqTotalPages > 1" class="pager">
        <span class="pager-t">共 <b>{{ filteredRequests.length }}</b> 条 · 第 <b>{{ reqCurPage }}</b> / <b>{{ reqTotalPages }}</b> 页</span>
        <div class="pager-btns">
          <button type="button" class="ep-btn ep-btn--sm" :disabled="reqCurPage <= 1" @click="reqPage = reqCurPage - 1">上一页</button>
          <button
            v-for="p in reqPageList"
            :key="p"
            type="button"
            class="ep-btn ep-btn--sm pg"
            :class="{ 'ep-btn--primary': p === reqCurPage }"
            :disabled="p === '…'"
            @click="p !== '…' && (reqPage = p)"
          >
            {{ p }}
          </button>
          <button type="button" class="ep-btn ep-btn--sm" :disabled="reqCurPage >= reqTotalPages" @click="reqPage = reqCurPage + 1">下一页</button>
        </div>
      </div>
    </div>

    <!-- ================= 用户报错工单 ================= -->
    <div v-else>
      <div class="fb-bar">
        <div class="fb-tabs">
          <button
            v-for="t in FEED_TABS"
            :key="t.key"
            type="button"
            class="fb-tab"
            :class="[{ on: feedFilter === t.key }, 'f' + t.key]"
            @click="feedFilter = t.key"
          >
            {{ t.label }}<span v-if="t.key === 0" class="em">{{ fbPendingCount }}</span>
          </button>
        </div>
        <div v-if="selectedFeeds.length" class="fb-batch">
          <span class="sel-n">已选 {{ selectedFeeds.length }}</span>
          <button type="button" class="mini ok" :disabled="busy" @click="batchFeed('fix')"><i class="fa-solid fa-wrench" aria-hidden="true" /> 批量修复</button>
          <button type="button" class="mini done" :disabled="busy" @click="batchFeed('done')"><i class="fa-solid fa-check" aria-hidden="true" /> 批量解决</button>
          <button type="button" class="mini del" :disabled="busy" @click="openReject(selectedFeeds.map(id => ({ id })))"><i class="fa-solid fa-ban" aria-hidden="true" /> 批量忽略</button>
          <button type="button" class="mini del" :disabled="busy" aria-label="批量删除" @click="batchFeed('delete')"><i class="fa-regular fa-trash-can" aria-hidden="true" /></button>
        </div>
      </div>

      <div v-if="fbLoading && !feedbacks.length" class="loading"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true" /> 正在加载报错工单…</div>
      <div v-else-if="fbError && !feedbacks.length" class="ep-card ep-empty">
        <i class="fa-solid fa-circle-exclamation" aria-hidden="true" />
        <span>{{ fbError }}</span>
        <button type="button" class="ep-btn ep-btn--sm" @click="loadFeedback()">重新加载</button>
      </div>
      <template v-else>
        <div v-if="filteredFeedbacks.length" class="fb-all">
          <label class="chk">
            <input type="checkbox" :checked="allFbSelected" @change="toggleSelectAllFeeds" />
            全选当前列表
          </label>
        </div>
        <div v-if="pagedFeedbacks.length" class="fb-grid">
          <article v-for="item in pagedFeedbacks" :key="item.id" class="ep-card fb" :class="{ sel: selectedFeeds.includes(item.id) }">
            <label class="fb-pick">
              <input
                type="checkbox"
                :checked="selectedFeeds.includes(item.id)"
                :aria-label="'选择 ' + item.item_name"
                @change="selectedFeeds.includes(item.id) ? selectedFeeds = selectedFeeds.filter(id => id !== item.id) : selectedFeeds.push(item.id)"
              />
            </label>
            <div class="fb-top">
              <h3>{{ item.item_name }}</h3>
              <span class="ep-badge" :class="item.status === 0 ? 'ep-badge--danger' : item.status === 1 ? 'ep-badge--info' : item.status === 2 ? 'ep-badge--ok' : ''">
                {{ item.status === 0 ? '待核实' : item.status === 1 ? '修复中' : item.status === 2 ? '已解决' : '已忽略' }}
              </span>
            </div>
            <div class="fb-meta">
              <p><i class="fa-solid fa-user" aria-hidden="true" /> 反馈用户：<b>{{ item.username }}</b></p>
              <p class="issue"><i class="fa-solid fa-tag" aria-hidden="true" /> 问题：{{ item.issue_type }}</p>
              <p v-if="item.description" class="desc">“{{ item.description }}”</p>
            </div>
            <div class="fb-foot">
              <span class="fb-time ep-num">{{ String(item.created_at || '').slice(5, 16) }}</span>
              <div class="fb-acts">
                <button v-if="item.status === 0 || item.status === 3" type="button" class="btn finish" :disabled="busy" @click="feedActionOne(item, 'fix')">修复中</button>
                <button v-if="item.status === 0 || item.status === 1" type="button" class="btn ok" :disabled="busy" @click="feedActionOne(item, 'done')">
                  <i class="fa-solid fa-check" aria-hidden="true" /> 已解决
                </button>
                <button v-if="item.status === 0 || item.status === 1" type="button" class="btn no" :disabled="busy" @click="feedActionOne(item, 'reject')">忽略</button>
                <button type="button" class="btn del" title="删除记录" aria-label="删除记录" :disabled="busy" @click="feedActionOne(item, 'delete')">
                  <i class="fa-solid fa-trash" aria-hidden="true" />
                </button>
              </div>
            </div>
          </article>
        </div>
        <div v-else-if="!fbLoading" class="ep-card ep-empty">
          <i class="fa-solid fa-check-double" aria-hidden="true" />
          <span>没有需要处理的报错</span>
        </div>
      </template>

      <div v-if="fbTotalPages > 1" class="pager">
        <span class="pager-t">共 <b>{{ filteredFeedbacks.length }}</b> 条 · 第 <b>{{ fbCurPage }}</b> / <b>{{ fbTotalPages }}</b> 页</span>
        <div class="pager-btns">
          <button type="button" class="ep-btn ep-btn--sm" :disabled="fbCurPage <= 1" @click="fbPage = fbCurPage - 1">上一页</button>
          <button
            v-for="p in fbPageList"
            :key="p"
            type="button"
            class="ep-btn ep-btn--sm pg"
            :class="{ 'ep-btn--primary': p === fbCurPage }"
            :disabled="p === '…'"
            @click="p !== '…' && (fbPage = p)"
          >
            {{ p }}
          </button>
          <button type="button" class="ep-btn ep-btn--sm" :disabled="fbCurPage >= fbTotalPages" @click="fbPage = fbCurPage + 1">下一页</button>
        </div>
      </div>
    </div>

    <!-- 拒绝原因弹层 -->
    <ModalSheet v-model="reject.open" :title="reject.mode === 'req' ? (reject.items.length > 1 ? `批量拒绝 ${reject.items.length} 项求片` : '确认拒绝该求片？') : '确认忽略选中的报错？'" size="sm">
      <template v-if="reject.mode === 'req'">
        <p class="rj-t">请选择拒绝原因：</p>
        <div class="rj-opts">
          <button
            v-for="r in REASONS"
            :key="r"
            type="button"
            class="rj-opt"
            :class="{ on: reject.reasonType === r }"
            @click="reject.reasonType = r"
          >
            {{ r }}
          </button>
        </div>
        <textarea
          v-if="reject.reasonType === '其他原因...'"
          v-model="reject.custom"
          class="ep-input"
          rows="3"
          placeholder="请输入具体原因（将发送给用户）…"
        />
      </template>
      <p v-else class="rj-t">忽略后该报错不再出现在待处理列表。</p>
      <template #footer>
        <button type="button" class="ep-btn ep-btn--block" @click="reject.open = false">取消</button>
        <button type="button" class="ep-btn ep-btn--danger ep-btn--block" :disabled="busy" @click="submitReject">
          {{ reject.mode === 'req' ? '确认拒绝' : '确认忽略' }}
        </button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.ra { max-width: 1320px; color: var(--j-ink); }
.head { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 14px; }
.head h1 { font-family: var(--j-serif); font-size: 22px; font-weight: 700; }
.head p { margin-top: 4px; font-size: 12px; color: var(--j-ink-3); }
.head-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.head-tools .ep-seg button { display: inline-flex; align-items: center; gap: 5px; }
.dot-cnt {
  display: inline-flex; align-items: center; justify-content: center; min-width: 16px; height: 16px;
  padding: 0 4px; border-radius: 999px; background: var(--j-danger); color: #fff; font-size: 10px; font-weight: 800;
}

.bar {
  display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 10px 12px;
  border-radius: 20px; background: var(--j-card); box-shadow: var(--j-shadow-card); margin-bottom: 14px;
}
.scopes { display: inline-flex; gap: 4px; padding: 3px; border-radius: 999px; background: var(--j-card-3); }
.scopes button {
  display: inline-flex; align-items: center; gap: 5px; height: 30px; padding: 0 12px;
  border: 0; border-radius: 999px; background: transparent; color: var(--j-ink-3); font-size: 12px; font-weight: 700;
}
.scopes button.on { background: var(--j-leaf-deep); color: #FBF7EE; }
.scopes em { font-style: normal; font-size: 11px; opacity: .78; }
.tabs { display: flex; gap: 4px; padding: 3px; border-radius: 999px; background: var(--j-card-3); overflow-x: auto; max-width: 100%; }
.tab {
  display: inline-flex; align-items: center; gap: 5px; height: 30px; padding: 0 13px;
  border: 0; border-radius: 999px; background: transparent; color: var(--j-ink-3);
  font-size: 12.5px; font-weight: 700; white-space: nowrap;
}
.tab.on { background: var(--j-leaf-deep); color: #FBF7EE; }
.tab em { font-style: normal; font-size: 11px; opacity: .78; }
.tools { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-left: auto; }
.chk { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; font-weight: 600; color: var(--j-ink-3); cursor: pointer; }
.chk input { width: 15px; height: 15px; accent-color: var(--j-leaf-deep); }
.sel-n { font-size: 12px; font-weight: 800; color: var(--j-leaf-deep); }
.mini {
  height: 30px; padding: 0 11px; border: 0; border-radius: 10px; font-size: 12px; font-weight: 700;
  display: inline-flex; align-items: center; gap: 4px;
}
.mini.ok { background: var(--j-leaf-soft); color: var(--j-leaf-deep); }
.mini.no { background: var(--j-warn-soft); color: var(--j-warn); }
.mini.done { background: var(--j-leaf-deep); color: #FBF7EE; }
.mini.del { background: var(--j-card-3); color: var(--j-ink-3); }
.mini[disabled] { opacity: .55; }

.loading { padding: 46px 0; text-align: center; font-size: 13px; font-weight: 700; color: var(--j-ink-3); }
.loading i { margin-right: 8px; color: var(--j-leaf-deep); }
.warnbar {
  display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 9px 14px;
  margin-bottom: 10px; border-radius: 12px; background: var(--j-warn-soft); color: var(--j-warn);
  font-size: 12px; font-weight: 700;
}
.warnbar button { border: 0; background: transparent; color: inherit; text-decoration: underline; font-weight: 700; }

.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(172px, 1fr)); gap: 14px; }
.card {
  display: flex; flex-direction: column; border-radius: 20px; overflow: hidden;
  background: var(--j-card); box-shadow: var(--j-shadow-card); transition: transform .18s ease, box-shadow .18s ease;
}
.card:hover { transform: translateY(-2px); }
.card.sel { box-shadow: 0 0 0 2px var(--j-leaf-deep), var(--j-shadow-card); }
.poster { position: relative; width: 100%; aspect-ratio: 2 / 3; background: linear-gradient(160deg, var(--j-leaf-soft), var(--j-leaf-line)); overflow: hidden; }
.poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
.ph { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; font-size: 28px; color: var(--j-leaf-deep); opacity: .55; }
.pill {
  position: absolute; left: 9px; top: 9px; padding: 3px 9px; border-radius: 999px;
  font-size: 10.5px; font-weight: 700; line-height: 1.25;
}
.pill.pending { background: rgba(253, 240, 220, .96); color: var(--j-warn); }
.pill.doing { background: rgba(230, 240, 251, .96); color: #2563a8; }
.pill.done { background: rgba(226, 242, 230, .96); color: var(--j-leaf-deep); }
.pill.reject { background: rgba(253, 236, 235, .96); color: var(--j-danger); }
.pick {
  position: absolute; right: 9px; top: 9px; width: 22px; height: 22px; border-radius: 7px;
  border: 2px solid rgba(255, 255, 255, .92); background: rgba(16, 32, 22, .38); accent-color: var(--j-leaf-deep);
}
.prog {
  position: absolute; left: 9px; right: 9px; bottom: 9px; padding: 6px 8px; border-radius: 10px;
  background: rgba(30, 36, 31, .78); color: #FBF7EE; font-size: 10.5px; font-weight: 700;
}
.prog-top { display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px; font-variant-numeric: tabular-nums; }
.prog-bar { height: 4px; border-radius: 999px; background: rgba(255, 255, 255, .25); overflow: hidden; }
.prog-bar i { display: block; height: 100%; border-radius: 999px; background: var(--j-leaf); }
.body { display: flex; flex-direction: column; gap: 6px; padding: 11px 12px 12px; flex: 1; }
.title {
  font-size: 14px; font-weight: 700; line-height: 1.35; min-height: 2.7em;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}
.meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 11.5px; color: var(--j-ink-3); }
.kind { padding: 1px 7px; border-radius: 6px; background: var(--j-card-3); color: var(--j-leaf-deep); font-size: 10.5px; font-weight: 700; }
.req-user { display: flex; align-items: center; gap: 5px; min-width: 0; font-size: 11.5px; color: var(--j-ink-3); }
.req-user span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.acts { display: flex; align-items: center; gap: 4px; margin-top: auto; padding-top: 4px; }
.btn {
  flex: 1 1 auto; min-width: 0; min-height: 32px; padding: 0 4px; border: 0; border-radius: 10px;
  display: inline-flex; align-items: center; justify-content: center; gap: 3px;
  font-size: 11.5px; font-weight: 700; white-space: nowrap;
}
.btn:active { transform: scale(.96); }
.btn[disabled] { opacity: .55; }
.btn.ok { background: var(--j-leaf-deep); color: #FBF7EE; }
.btn.finish { background: var(--j-card-3); color: var(--j-leaf-deep); }
.btn.no { background: var(--j-warn-soft); color: var(--j-warn); }
.btn.del { flex: 0 0 30px; padding: 0; background: var(--j-card-3); color: var(--j-ink-3); }
.btn.del:hover { background: var(--j-danger-soft, #fdf0f0); color: var(--j-danger); }

.pager { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 10px; margin-top: 14px; }
.pager-t { font-size: 11.5px; color: var(--j-ink-3); }
.pager-btns { display: flex; flex-wrap: wrap; gap: 6px; }
.pg { min-width: 32px; padding: 0 8px; }

/* 报错工单 */
.fb-bar {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
  padding: 10px 12px; border-radius: 20px; background: var(--j-card); box-shadow: var(--j-shadow-card); margin-bottom: 12px;
}
.fb-tabs { display: flex; gap: 4px; padding: 3px; border-radius: 999px; background: var(--j-card-3); overflow-x: auto; max-width: 100%; }
.fb-tab {
  height: 30px; padding: 0 13px; border: 0; border-radius: 999px; background: transparent;
  color: var(--j-ink-3); font-size: 12.5px; font-weight: 700; white-space: nowrap;
}
.fb-tab.on { background: var(--j-leaf-deep); color: #FBF7EE; }
.fb-tab.f0.on { background: var(--j-danger); }
.fb-tab .em { margin-left: 4px; font-size: 11px; opacity: .8; }
.fb-batch { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }

.fb-all { padding: 0 4px 8px; }
.fb-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 12px; }
.fb { position: relative; display: flex; flex-direction: column; gap: 10px; padding: 16px 16px 14px; }
.fb.sel { box-shadow: 0 0 0 2px var(--j-danger), var(--j-shadow-card); }
.fb-pick { position: absolute; left: 12px; top: 16px; }
.fb-pick input { width: 15px; height: 15px; accent-color: var(--j-danger); }
.fb-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; padding-left: 22px; }
.fb-top h3 { font-size: 14.5px; font-weight: 800; line-height: 1.4; }
.fb-meta { padding-left: 22px; display: flex; flex-direction: column; gap: 6px; }
.fb-meta p { font-size: 12px; color: var(--j-ink-3); display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.fb-meta i { width: 14px; font-size: 10px; color: var(--j-ink-4); }
.fb-meta b { color: var(--j-ink); font-weight: 700; }
.fb-meta .issue { color: var(--j-danger); font-weight: 700; }
.fb-meta .desc {
  display: block; padding: 9px 11px; border-radius: 12px; background: var(--j-card-2);
  font-size: 12px; line-height: 1.6; color: var(--j-ink-2); word-break: break-word;
}
.fb-foot { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; margin-top: auto; padding: 10px 0 0 22px; border-top: 1px solid var(--j-line-soft); }
.fb-time { font-size: 10.5px; color: var(--j-ink-4); }
.fb-acts { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
.fb-acts .btn { flex: 0 0 auto; padding: 0 11px; }
.fb-acts .btn.del { flex: 0 0 30px; padding: 0; }

.rj-t { font-size: 11.5px; font-weight: 700; color: var(--j-ink-3); margin-bottom: 10px; }
.rj-opts { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
.rj-opt {
  padding: 7px 12px; border: 1px solid var(--j-line); border-radius: 10px; background: var(--j-card-2);
  color: var(--j-ink-2); font-size: 12px; font-weight: 700;
}
.rj-opt.on { border-color: var(--j-danger); background: var(--j-danger-soft, #fdf0f0); color: var(--j-danger); }

@media (max-width: 560px) {
  .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  .fb-grid { grid-template-columns: 1fr; }
  .tools { margin-left: 0; }
}
</style>
