<script setup>
/**
 * 播放历史（管理端）：/api/history/list?page&limit&user_id&keyword
 * 全站观影流水，可按用户与影视名称筛选、分页查看。
 */
import { computed, onMounted, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import { api } from '../api/client'

const users = ref([])
const userId = ref('all')
const keyword = ref('')
const rows = ref([])
const loading = ref(true)
const error = ref('')
const page = ref(1)
const limit = ref(20)
const total = ref(0)
const totalPages = ref(1)

let seq = 0

const rangeText = computed(() => {
  if (!total.value) return '暂无记录'
  const from = (page.value - 1) * limit.value + 1
  const to = Math.min(page.value * limit.value, total.value)
  return `第 ${from}–${to} 条 / 共 ${total.value} 条 · ${page.value}/${totalPages.value} 页`
})

async function loadUsers() {
  try {
    const d = await api.get('/api/users')
    if (d && d.status === 'success' && Array.isArray(d.data)) {
      users.value = d.data.map((u) => ({ id: u.UserId, name: u.UserName }))
    }
  } catch (e) { /* 忽略 */ }
}

async function load(p = page.value) {
  const my = ++seq
  loading.value = true
  error.value = ''
  try {
    const d = await api.get('/api/history/list', {
      params: { page: p, limit: limit.value, user_id: userId.value, keyword: keyword.value }
    })
    if (my !== seq) return
    if (!d || d.status !== 'success') throw new Error((d && d.message) || '核心数据拉取失败')
    rows.value = Array.isArray(d.data) ? d.data : []
    const pg = d.pagination || {}
    page.value = pg.page || p
    total.value = pg.total || 0
    totalPages.value = pg.total_pages || 1
  } catch (e) {
    if (my !== seq) return
    error.value = (e && e.message) || '服务器连接中断，请检查网络链路'
    rows.value = []
    total.value = 0
    totalPages.value = 1
  } finally {
    if (my === seq) loading.value = false
  }
}

function search() { page.value = 1; load(1) }
function go(n) { if (n >= 1 && n <= totalPages.value) { page.value = n; load(n) } }
function changeSize(e) {
  limit.value = Number(e.target.value) || 20
  page.value = 1
  load(1)
}
function onUserChange() { page.value = 1; load(1) }

onMounted(() => { loadUsers(); load(1) })
</script>

<template>
  <div class="history-page">
    <PageHero title="播放历史" subtitle="查看全站用户的详细观影流水" eyebrow="PLAY HISTORY" compact />

    <section class="ep-card toolbar">
      <div class="field grow">
        <i class="fa-solid fa-users" aria-hidden="true" />
        <select v-model="userId" class="ep-input sel" aria-label="筛选用户" @change="onUserChange">
          <option value="all">所有用户大盘</option>
          <option v-for="u in users" :key="u.id" :value="u.id">{{ u.name }}</option>
        </select>
      </div>
      <div class="field grow">
        <i class="fa-solid fa-magnifying-glass" aria-hidden="true" />
        <input v-model.trim="keyword" class="ep-input kw" type="search" placeholder="搜索影视名称…" aria-label="搜索影视名称" @keyup.enter="search" />
      </div>
      <button type="button" class="ep-btn ep-btn--primary search-btn" :disabled="loading" @click="search">
        <i class="fa-solid fa-magnifying-glass" aria-hidden="true" /> 查询
      </button>
    </section>

    <section class="ep-card table-card">
      <div v-if="loading" class="ep-empty"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true" />调取时空数据…</div>
      <div v-else-if="error" class="ep-empty">
        <i class="fa-solid fa-circle-exclamation" aria-hidden="true" />{{ error }}
        <button type="button" class="ep-btn ep-btn--sm" @click="load(page)">重试</button>
      </div>
      <div v-else-if="!rows.length" class="ep-empty"><i class="fa-solid fa-ghost" aria-hidden="true" />当前维度下暂无记录</div>
      <template v-else>
        <div class="ep-table-wrap">
          <table class="ep-table">
            <thead>
              <tr>
                <th>时间</th>
                <th>用户</th>
                <th>内容媒体</th>
                <th class="is-num">观影时长</th>
                <th>客户端接入</th>
                <th class="is-num">终端设备</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(it, i) in rows" :key="i">
                <td class="mono nowrap muted">{{ it.DateStr }}</td>
                <td class="nowrap">
                  <span class="who"><b class="ini">{{ String(it.UserName || '?').charAt(0) }}</b>{{ it.UserName }}</span>
                </td>
                <td>
                  <div class="title" :title="it.ItemName">{{ it.ItemName }}</div>
                  <div class="kind">{{ it.ItemType || '未知分类' }}</div>
                </td>
                <td class="is-num mono">{{ it.DurationStr }}</td>
                <td class="nowrap truncate" :title="it.ClientName || '未知'">{{ it.ClientName || '未知' }}</td>
                <td class="is-num truncate" :title="it.DeviceName || '未知终端'">{{ it.DeviceName || '未知终端' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <footer class="pager">
          <div class="pager-size">
            <span class="muted">每页</span>
            <select class="ep-input size-sel" :value="limit" aria-label="每页条数" @change="changeSize">
              <option v-for="s in [10, 20, 50]" :key="s" :value="s">{{ s }}</option>
            </select>
          </div>
          <div class="pager-ctl">
            <button type="button" class="ep-btn ep-btn--sm" :disabled="page <= 1" @click="go(page - 1)">上一页</button>
            <span class="pager-t">{{ rangeText }}</span>
            <button type="button" class="ep-btn ep-btn--sm" :disabled="page >= totalPages" @click="go(page + 1)">下一页</button>
          </div>
        </footer>
      </template>
    </section>
  </div>
</template>

<style scoped>
.history-page { max-width: 1180px; color: var(--j-ink); }
.toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 10px 12px; margin-bottom: 12px; }
.field { position: relative; min-width: 0; flex: 1 1 180px; }
.field > i { position: absolute; left: 12px; top: 50%; transform: translateY(-50%); font-size: 12px; color: var(--j-ink-4); pointer-events: none; z-index: 1; }
.field .ep-input { height: 38px; padding-left: 32px; font-size: 13px; }
.sel { appearance: none; padding-right: 26px; }
.search-btn { flex: 0 0 auto; }
.table-card { overflow: hidden; }
.table-card .ep-table-wrap { padding: 0 2px 2px; }
.ep-table { min-width: 720px; }
.ep-table th { padding: 11px 12px; }
.ep-table td { padding: 11px 12px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; }
.muted { color: var(--j-ink-3); }
.nowrap { white-space: nowrap; }
.truncate { max-width: 160px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.who { display: inline-flex; align-items: center; gap: 7px; font-weight: 700; font-size: 12.5px; }
.ini { display: inline-flex; align-items: center; justify-content: center; width: 22px; height: 22px; border-radius: 7px; background: var(--j-card-3); border: 1px solid var(--j-line-soft); font-size: 10.5px; font-weight: 800; color: var(--j-ink-2); }
.title { max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 700; font-size: 13px; }
.kind { margin-top: 2px; font-size: 10px; font-weight: 700; letter-spacing: .04em; color: var(--j-ink-4); }
.pager { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 12px 14px; border-top: 1px solid var(--j-line-soft); background: var(--j-card-2); }
.pager-size { display: inline-flex; align-items: center; gap: 6px; font-size: 11.5px; }
.size-sel { width: 64px; height: 30px; padding: 0 8px; font-size: 12px; }
.pager-ctl { display: inline-flex; align-items: center; gap: 10px; flex-wrap: wrap; justify-content: center; }
.pager-t { font-size: 11.5px; color: var(--j-ink-3); font-variant-numeric: tabular-nums; }
</style>
