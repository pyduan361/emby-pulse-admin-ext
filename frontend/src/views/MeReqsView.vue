<script setup>
import { computed, onMounted, ref } from 'vue'
import { fetchMyRequests, fetchProfile } from '../api'
import { useAuthStore } from '../stores/auth'
import { useUiStore } from '../stores/ui'

const auth = useAuthStore()
const ui = useUiStore()

const STATUS_TEXT = { 0: '待审核', 1: '自动下载中', 2: '已入库', 3: '已拒绝', 4: '手动接单中' }
const ALL_TAP = { 0: '待审核', 1: '正在自动下载入库', 2: '已入库', 3: '已拒绝', 4: '手动接单中' }
const TAP_MSG = {
  0: '已提交，等待审核处理',
  1: '已通过，正在自动下载入库',
  2: '已入库，去 Emby 里看吧',
  3: '已被拒绝',
  4: '已接单，正在上片处理'
}

const rows = ref([])
const loading = ref(true)
const failed = ref(false)
const filter = ref('all')
const scope = ref('mine')
const counts = ref({ mine: 0, all: 0 })
const quota = ref(null)
let seq = 0

const isAdmin = computed(() => auth.isAdmin)
const heroTitle = computed(() => (isAdmin.value && scope.value === 'all' ? '全站求片' : '我的求片'))

function statusKey(st) {
  if (st === 2) return 'done'
  if (st === 3) return 'reject'
  return 'pending'
}
function statusClass(st) {
  if (st === 2) return 'done'
  if (st === 3) return 'reject'
  if (st === 1 || st === 4) return 'doing'
  return 'pending'
}
function posterSrc(p, w = 200) {
  const s = String(p || '')
  if (!s) return ''
  if (s.startsWith('/api/') || s.startsWith('/static/')) return s
  if (s.startsWith('http')) {
    if (s.includes('tmdb.org')) return '/api/proxy/tmdb_image?u=' + encodeURIComponent(s)
    return s
  }
  return '/api/proxy/tmdb_image?u=' + encodeURIComponent(s) + '&w=' + w
}
function dateText(s) {
  const m = String(s || '').match(/^(\d{4})-(\d{2})-(\d{2})/)
  if (!m) return '提交时间未知'
  const y = Number(m[1])
  const nowY = new Date().getFullYear()
  return (y && y !== nowY ? y + ' 年 ' : '') + Number(m[2]) + ' 月 ' + Number(m[3]) + ' 日提交'
}
function pct(item) {
  const total = Number(item.ep_total || 0)
  if (total <= 0) return 0
  const done = Math.max(0, Math.min(total, Number(item.ep_done || 0)))
  return Math.round((done * 100) / total)
}

const tabCounts = computed(() => {
  const c = { pending: 0, done: 0, reject: 0, all: rows.value.length }
  rows.value.forEach((r) => { c[statusKey(Number(r.status == null ? 0 : r.status))]++ })
  return c
})
const filtered = computed(() => {
  if (filter.value === 'all') return rows.value
  return rows.value.filter((r) => statusKey(Number(r.status == null ? 0 : r.status)) === filter.value)
})

const TABS = [
  { key: 'all', label: '全部' },
  { key: 'pending', label: '待审核' },
  { key: 'done', label: '已入库' },
  { key: 'reject', label: '已拒绝' }
]

function tap(row) {
  const st = Number(row.status == null ? 0 : row.status)
  const title = row.base_title || row.title || '—'
  if (scope.value === 'all') {
    ui.toast('《' + title + '》' + (ALL_TAP[st] || '处理中'))
    return
  }
  ui.toast('《' + title + '》' + (TAP_MSG[st] || '正在处理中，入库后会通知你'))
}

function setScope(next) {
  if (next === scope.value) return
  scope.value = next
  load()
}

async function load() {
  const mySeq = ++seq
  const curScope = scope.value
  loading.value = true
  failed.value = false
  try {
    const d = await fetchMyRequests(curScope)
    if (mySeq !== seq || curScope !== scope.value) return
    if (!d || d.status !== 'success') throw new Error('bad')
    rows.value = Array.isArray(d.data) ? d.data : []
    if (d.scope_counts) {
      counts.value = {
        mine: d.scope_counts.mine != null ? Number(d.scope_counts.mine) : counts.value.mine,
        all: d.scope_counts.all != null ? Number(d.scope_counts.all) : counts.value.all
      }
    } else {
      counts.value[curScope] = rows.value.length
    }
  } catch (e) {
    if (mySeq !== seq) return
    failed.value = true
    rows.value = []
  } finally {
    if (mySeq === seq) loading.value = false
  }
}

async function loadQuota() {
  try {
    const d = await fetchProfile()
    if (d && d.status === 'success' && d.user && d.user.req_quota != null) {
      quota.value = Number(d.user.req_quota)
    }
  } catch (e) { /* 额度提示失败不阻塞列表 */ }
}

onMounted(() => {
  load()
  loadQuota()
})
</script>

<template>
  <div class="reqs">
    <header class="hero">
      <div class="hero-in">
        <div class="hero-txt">
          <h1>{{ heroTitle }}</h1>
          <p v-if="isAdmin" class="hero-sub">{{ scope === 'all' ? '显示全部用户提交的求片' : '仅显示当前账号提交的求片' }}</p>
        </div>
        <div v-if="isAdmin" class="scope" role="tablist" aria-label="求片范围">
          <button type="button" class="scope-btn" :class="{ on: scope === 'mine' }" role="tab" :aria-selected="scope === 'mine'" @click="setScope('mine')">
            <i class="fa-solid fa-user" aria-hidden="true" />我的求片 <em>{{ counts.mine }}</em>
          </button>
          <button type="button" class="scope-btn" :class="{ on: scope === 'all' }" role="tab" :aria-selected="scope === 'all'" @click="setScope('all')">
            <i class="fa-solid fa-globe" aria-hidden="true" />全站求片 <em>{{ counts.all }}</em>
          </button>
        </div>
      </div>
    </header>

    <div class="toolbar">
      <div class="tabs" role="tablist" aria-label="求片分类">
        <button
          v-for="t in TABS" :key="t.key" type="button" role="tab" class="tab"
          :class="{ on: filter === t.key }" :aria-selected="filter === t.key"
          @click="filter = t.key"
        >{{ t.label }} <em>{{ tabCounts[t.key] }}</em></button>
      </div>
      <div class="tools">
        <span v-if="quota != null && quota < 0" class="quota">
          <i class="fa-solid fa-infinity" aria-hidden="true" />额度不限
        </span>
        <span class="count">共 {{ rows.length }} 条</span>
        <router-link class="go" to="/reqs">去求片 ›</router-link>
      </div>
    </div>

    <div v-if="loading" class="state">求片记录加载中…</div>
    <div v-else-if="failed" class="state">
      <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
      {{ scope === 'all' ? '全站求片加载失败，稍后重试' : '求片记录加载失败，稍后重试' }}
      <br><button type="button" class="state-btn ghost" @click="load">重新加载</button>
    </div>
    <div v-else-if="!rows.length" class="state">
      <i class="fa-solid fa-clapperboard" aria-hidden="true" />
      <template v-if="scope === 'all'">全站还没有求片记录<br>用户提交的求片会出现在这里</template>
      <template v-else>
        还没有求片记录<br>想看的片子库里没有？去提交一个吧
        <br><router-link class="state-btn" to="/reqs">去求片</router-link>
      </template>
    </div>
    <div v-else-if="!filtered.length" class="state">
      <i class="fa-regular fa-folder-open" aria-hidden="true" />
      当前分类下暂无求片
      <br><button type="button" class="state-btn ghost" @click="filter = 'all'">查看全部求片</button>
    </div>
    <div v-else class="grid">
      <div
        v-for="(r, i) in filtered" :key="r.id || i" class="card" role="button" tabindex="0"
        @click="tap(r)" @keydown.enter.prevent="tap(r)" @keydown.space.prevent="tap(r)"
      >
        <div class="poster">
          <img v-if="r.poster_path" :src="posterSrc(r.poster_path, 200)" alt="" loading="lazy" @error="r.poster_path = ''">
          <span v-else class="ph">{{ String(r.base_title || r.title || '?').slice(0, 2) }}</span>
          <span class="pill" :class="statusClass(Number(r.status == null ? 0 : r.status))">
            {{ STATUS_TEXT[Number(r.status == null ? 0 : r.status)] || '处理中' }}
          </span>
          <div v-if="Number(r.status) === 2 && Number(r.ep_total || 0) > 0" class="prog">
            <div class="prog-top">
              <span>入库进度</span>
              <span>{{ Math.max(0, Math.min(Number(r.ep_total), Number(r.ep_done || 0))) }}/{{ Number(r.ep_total) }}</span>
            </div>
            <div class="prog-bar"><i :style="{ width: pct(r) + '%' }" /></div>
          </div>
        </div>
        <div class="body">
          <div class="title" :title="r.base_title || r.title">{{ r.base_title || r.title || '—' }}</div>
          <div class="meta">
            <span class="kind">{{ r.type || (r.media_type === 'tv' ? '剧集' : '电影') }}</span>
            <span>{{ r.year || '年份未知' }}</span>
            <span v-if="(r.media_type === 'tv' || r.type === '剧集') && Number(r.season) > 0">第 {{ r.season }} 季</span>
            <span v-if="r.rating" class="star">★ {{ r.rating }}</span>
          </div>
          <div v-if="scope === 'all' && r.requested_by" class="user">
            <i class="fa-solid fa-user" aria-hidden="true" /><span>求片人：{{ r.requested_by }}</span>
          </div>
          <div class="date"><i class="fa-regular fa-clock" aria-hidden="true" />{{ dateText(r.created_at) }}</div>
          <div v-if="r.note" class="note">备注：{{ r.note }}</div>
          <div v-if="Number(r.status) === 3 && r.reject_reason" class="reject">拒绝原因：{{ r.reject_reason }}</div>
        </div>
      </div>
    </div>

    <p class="foot-note">已入库的求片会出现在 Emby 媒体库里；处理中有进展时会消息通知你。</p>
  </div>
</template>

<style scoped>
.reqs { max-width: 1080px; color: var(--j-ink); }
.hero {
  padding: 20px 18px 22px;
  background: linear-gradient(135deg, var(--j-ink) 0%, var(--j-leaf-deep) 100%);
  color: #FBF7EE; border-radius: 24px;
}
.hero-in { display: flex; align-items: center; justify-content: space-between; gap: 12px 16px; flex-wrap: wrap; }
.hero-txt { min-width: 0; }
.hero h1 { margin: 0; font-size: 28px; font-weight: 700; line-height: 1.1; }
.hero-sub { margin: 6px 0 0; font-size: 12px; color: rgba(255, 255, 255, .76); line-height: 1.5; }
.scope {
  display: inline-flex; gap: 4px; padding: 3px; border-radius: 999px;
  background: rgba(255, 255, 255, .16); max-width: 100%; overflow-x: auto; scrollbar-width: none;
}
.scope::-webkit-scrollbar { display: none; }
.scope-btn {
  border: none; background: transparent; color: rgba(255, 255, 255, .88);
  font-size: 12.5px; font-weight: 700; padding: 8px 14px; border-radius: 999px;
  white-space: nowrap; cursor: pointer; display: inline-flex; align-items: center; gap: 5px; min-height: 32px;
  transition: background .18s ease, color .18s ease;
}
.scope-btn.on { background: var(--j-card); color: var(--j-ink); box-shadow: 0 4px 12px rgba(0, 0, 0, .18); }
.scope-btn em { font-style: normal; font-size: 11px; opacity: .78; font-variant-numeric: tabular-nums; }

.toolbar {
  margin-top: 12px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
  gap: 8px 10px; padding: 10px; background: var(--j-card); border-radius: 20px; box-shadow: var(--j-shadow-card);
}
.tabs {
  display: flex; gap: 4px; padding: 3px; border-radius: 999px; background: var(--j-card-3);
  overflow-x: auto; max-width: 100%; scrollbar-width: none;
}
.tabs::-webkit-scrollbar { display: none; }
.tab {
  border: none; background: transparent; color: var(--j-ink-3); font-size: 12.5px; font-weight: 700;
  padding: 8px 12px; border-radius: 999px; white-space: nowrap; cursor: pointer;
  display: inline-flex; align-items: center; gap: 5px; min-height: 34px;
  transition: background .18s ease, color .18s ease;
}
.tab.on { background: var(--j-leaf-deep); color: #FBF7EE; box-shadow: 0 4px 12px rgba(70, 98, 79, .28); }
.tab em { font-style: normal; font-size: 11px; opacity: .78; font-variant-numeric: tabular-nums; }
.tools { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-left: auto; }
.quota { display: inline-flex; align-items: center; gap: 3px; font-size: 11.5px; color: var(--j-amber); font-weight: 700; white-space: nowrap; }
.count { font-size: 11.5px; color: var(--j-ink-3); white-space: nowrap; font-variant-numeric: tabular-nums; }
.go {
  flex: 0 0 auto; display: inline-flex; align-items: center; gap: 4px; min-height: 34px; padding: 6px 13px;
  border-radius: 999px; background: var(--j-card-3); color: var(--j-ink); font-size: 12.5px; font-weight: 700;
  text-decoration: none; white-space: nowrap; transition: background .16s ease;
}
.go:hover { background: var(--j-leaf-soft); }

.grid { margin-top: 14px; display: grid; grid-template-columns: repeat(auto-fill, minmax(168px, 1fr)); gap: 14px; }
.card {
  position: relative; display: flex; flex-direction: column; width: 100%;
  background: var(--j-card); border-radius: 20px; overflow: hidden; box-shadow: var(--j-shadow-card);
  text-align: left; cursor: pointer; outline: none; transition: transform .2s ease, box-shadow .2s ease;
}
.card:hover { transform: translateY(-2px); box-shadow: 0 12px 30px rgba(40, 56, 42, .12); }
.card:active { transform: scale(.985); transition-duration: .09s; }
.card:focus-visible { box-shadow: 0 0 0 2px var(--j-leaf-deep), 0 6px 24px rgba(40, 56, 42, .12); }
.poster { position: relative; aspect-ratio: 2 / 3; width: 100%; background: linear-gradient(160deg, var(--j-leaf-soft), var(--j-leaf-line)); overflow: hidden; }
.poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
.ph { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; padding: 10px; text-align: center; color: var(--j-leaf-deep); font-size: 20px; font-weight: 800; opacity: .65; word-break: break-all; }
.pill { position: absolute; left: 10px; top: 10px; display: inline-flex; align-items: center; gap: 5px; padding: 4px 9px; border-radius: 999px; font-size: 11px; font-weight: 700; line-height: 1.2; white-space: nowrap; }
.pill.pending { background: rgba(253, 240, 220, .96); color: var(--j-warn); }
.pill.doing { background: rgba(230, 240, 251, .96); color: #2563a8; }
.pill.done { background: rgba(226, 242, 230, .96); color: var(--j-leaf-deep); }
.pill.reject { background: rgba(253, 236, 235, .96); color: var(--j-danger); }
.prog { position: absolute; left: 10px; right: 10px; bottom: 10px; padding: 6px 8px 7px; border-radius: 10px; background: rgba(30, 36, 31, .78); color: #FBF7EE; font-size: 10.5px; font-weight: 700; }
.prog-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 4px; font-variant-numeric: tabular-nums; }
.prog-bar { height: 4px; border-radius: 999px; background: rgba(255, 255, 255, .25); overflow: hidden; }
.prog-bar i { display: block; height: 100%; border-radius: 999px; background: var(--j-leaf); }
.body { display: flex; flex-direction: column; gap: 6px; padding: 11px 12px 12px; flex: 1; min-width: 0; }
.title { font-size: 14.5px; font-weight: 700; color: var(--j-ink); line-height: 1.35; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; min-height: 2.7em; word-break: break-word; }
.meta { display: flex; align-items: center; flex-wrap: wrap; gap: 5px 6px; font-size: 11.5px; color: var(--j-ink-3); }
.kind { padding: 2px 7px; border-radius: 6px; background: var(--j-card-3); color: var(--j-leaf-deep); font-weight: 700; font-size: 10.5px; }
.star { color: var(--j-amber); font-weight: 700; }
.user { display: flex; align-items: center; gap: 4px; font-size: 11px; color: var(--j-ink-3); min-width: 0; }
.user span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.date { display: flex; align-items: center; gap: 4px; font-size: 11px; color: var(--j-ink-3); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.note, .reject { font-size: 11px; line-height: 1.45; padding: 5px 7px; border-radius: 8px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; word-break: break-word; }
.note { color: var(--j-ink-3); background: var(--j-card-3); }
.reject { color: var(--j-danger); background: var(--j-danger-soft); }
.state {
  grid-column: 1 / -1; margin-top: 12px; padding: 34px 16px 30px; text-align: center;
  background: var(--j-card); border-radius: 20px; box-shadow: var(--j-shadow-card);
  font-size: 12.5px; color: var(--j-ink-3); line-height: 1.9;
}
.state > i { display: block; margin-bottom: 4px; font-size: 20px; color: var(--j-leaf-deep); opacity: .75; }
.state-btn {
  display: inline-flex; align-items: center; justify-content: center; min-height: 38px; margin-top: 8px;
  padding: 9px 22px; border: none; border-radius: 999px; background: var(--j-ink); color: #FBF7EE;
  font-size: 13px; font-weight: 700; cursor: pointer; text-decoration: none;
}
.state-btn.ghost { background: var(--j-card-3); color: var(--j-ink); }
.foot-note { margin: 12px 4px 0; text-align: center; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.6; }

@media (max-width: 560px) {
  .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  .hero { padding: 18px 16px 20px; }
  .hero h1 { font-size: 28px; }
  .toolbar { border-radius: 18px; }
  .tools { width: 100%; justify-content: space-between; }
}
@media (max-width: 360px) {
  .tab { padding: 8px 8px; font-size: 12px; }
  .tab em { font-size: 10px; }
  .tools { gap: 6px; }
}
@media (min-width: 768px) {
  .hero { padding: 22px 24px 24px; }
  .hero h1 { font-size: 26px; }
}
</style>
