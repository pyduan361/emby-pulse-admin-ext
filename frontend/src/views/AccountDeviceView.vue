<script setup>
/**
 * 账号与设备（管理端）：/api/ext/* 系列接口。
 * 概览 + 正在播放 + 账号列表（设备白名单 / 禁播 / 停用）+ 客户端封禁 + 开户。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { api } from '../api/client'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()

const overview = ref({ users: null, playing: null, blocked: null, auto: '' })
const sessions = ref([])
const sessionTip = ref('')
const users = ref([])
const clients = ref([])
const loading = ref(true)
const usersLoading = ref(false)
const usersError = ref('')

const keyword = ref('')
const page = ref(1)
const pageSize = ref(10)

const deviceOpen = ref(false)
const devUser = ref('')
const devLoading = ref(false)
const devError = ref('')
const devState = ref({ allow_all: true })
const devices = ref([])
const devBusy = ref('')

const newOpen = ref(false)
const nu = reactive({ name: '', days: '', cap: '', pw: '' })
const creating = ref(false)
const created = ref(null)
const clientName = ref('')
const busy = ref('')

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  if (!kw) return users.value
  return users.value.filter((u) => String(u.name || '').toLowerCase().includes(kw))
})
const pages = computed(() => Math.max(1, Math.ceil(filtered.value.length / pageSize.value)))
const paged = computed(() => {
  const p = Math.min(page.value, pages.value)
  return filtered.value.slice((p - 1) * pageSize.value, p * pageSize.value)
})

function setPage(n) {
  page.value = Math.min(Math.max(1, n), pages.value)
}

async function loadSessions() {
  try {
    const res = await api.get('/api/ext/sessions')
    const rows = (res && res.data) || []
    const playing = (Array.isArray(rows) ? rows : []).filter((s) => s.playing)
    sessions.value = playing
    sessionTip.value = playing.length ? playing.length + ' 路' : ''
  } catch (e) {
    sessions.value = []
    sessionTip.value = ''
  }
}

async function loadAll() {
  loading.value = true
  usersError.value = ''
  await loadSessions()
  const [ov, us, cl] = await Promise.allSettled([
    api.get('/api/ext/overview'),
    api.get('/api/ext/users'),
    api.get('/api/ext/clients')
  ])
  if (ov.status === 'fulfilled' && ov.value && ov.value.status === 'success') {
    const o = ov.value.data || {}
    overview.value = {
      users: o.users,
      playing: o.playing,
      blocked: o.blocked_clients,
      auto: o.risk_auto_action === 'ban' ? '自动封禁' : o.risk_auto_action === 'kick' ? '自动中断' : '仅告警'
    }
  }
  if (us.status === 'fulfilled' && us.value && us.value.status === 'success') {
    users.value = Array.isArray(us.value.data) ? us.value.data : []
    usersLoading.value = false
  } else {
    usersError.value = (us.reason && us.reason.message) || (us.value && us.value.message) || '加载账号失败'
  }
  if (cl.status === 'fulfilled' && cl.value && cl.value.status === 'success') clients.value = Array.isArray(cl.value.data) ? cl.value.data : []
  loading.value = false
}

function ensureOk(res, fallback = '操作失败') {
  if (res && res.status === 'success') return res
  throw new Error((res && res.message) || fallback)
}

async function kick(s) {
  if (!window.confirm(`确定踢出「${s.user}」的当前播放吗？`)) return
  busy.value = 'kick:' + s.id
  try {
    ensureOk(await api.post('/api/ext/kick', { session_id: s.id }))
    ui.toast('已踢出', 'success')
    loadAll()
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  } finally { busy.value = '' }
}

async function togglePlay(u) {
  busy.value = 'play:' + u.name
  try {
    ensureOk(await api.post('/api/ext/playback', { user: u.name, allowed: !u.playback }))
    ui.toast(u.playback ? '已关闭播放权限' : '已恢复播放', 'success')
    loadAll()
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  } finally { busy.value = '' }
}

async function toggleBan(u) {
  busy.value = 'ban:' + u.name
  try {
    ensureOk(await api.post('/api/ext/user/disable', { user: u.name, disabled: !u.disabled }))
    ui.toast(u.disabled ? '已启用' : '已停用', 'success')
    loadAll()
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  } finally { busy.value = '' }
}

async function openDevices(u) {
  devUser.value = u.name
  deviceOpen.value = true
  devLoading.value = true
  devError.value = ''
  devices.value = []
  try {
    const res = await api.get('/api/ext/devices/' + encodeURIComponent(u.name))
    if (!res || res.status !== 'success') throw new Error((res && res.message) || '设备列表加载失败')
    const d = res.data || {}
    devState.value = d.state || { allow_all: true }
    devices.value = d.devices || []
  } catch (e) {
    devError.value = (e && e.message) || '设备列表加载失败'
  } finally { devLoading.value = false }
}

async function toggleDevice(x) {
  devBusy.value = x.id
  try {
    ensureOk(await api.post(x.allowed ? '/api/ext/device/ban' : '/api/ext/device/allow', { user: devUser.value, device_id: x.id }))
    ui.toast(x.allowed ? '已封禁该设备' : '已放行该设备', 'success')
    const dres = await api.get('/api/ext/devices/' + encodeURIComponent(devUser.value))
    if (dres && dres.status === 'success') {
      const d = dres.data || {}
      devState.value = d.state || devState.value
      devices.value = d.devices || []
    }
    loadAll()
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  } finally { devBusy.value = '' }
}

async function toggleLock(e) {
  const locked = !!e.target.checked
  try {
    ensureOk(await api.post('/api/ext/device/lock', { user: devUser.value, locked }))
    ui.toast(locked ? '已开启白名单，当前全部设备不可用' : '已解除设备限制', 'success')
    devState.value = { ...devState.value, allow_all: !locked }
    loadAll()
  } catch (err) {
    e.target.checked = !locked
    ui.toast((err && err.message) || '操作失败', 'error')
  }
}

async function banClient() {
  const v = clientName.value.trim()
  if (!v) { ui.toast('请输入客户端名', 'error'); return }
  busy.value = 'cli'
  try {
    ensureOk(await api.post('/api/ext/clients/ban', { name: v }))
    clientName.value = ''
    ui.toast('已封禁 ' + v, 'success')
    loadAll()
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  } finally { busy.value = '' }
}

async function unbanClient(c) {
  try {
    ensureOk(await api.del('/api/ext/clients/' + encodeURIComponent(c.name)))
    ui.toast('已解封', 'success')
    loadAll()
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  }
}

function openNew() {
  Object.assign(nu, { name: '', days: '', cap: '', pw: '' })
  created.value = null
  newOpen.value = true
}

async function createUser() {
  const name = nu.name.trim()
  if (!name) { ui.toast('请填写用户名', 'error'); return }
  creating.value = true
  try {
    const r = await api.post('/api/ext/user/new', {
      name,
      days: parseInt(nu.days, 10) || null,
      max_concurrent: parseInt(nu.cap, 10) || null,
      password: nu.pw.trim() || null
    })
    if (!r || r.status !== 'success') throw new Error((r && r.message) || '创建失败')
    created.value = r.data || {}
    ui.toast('账号已创建', 'success')
    loadAll()
  } catch (e) {
    ui.toast((e && e.message) || '创建失败', 'error')
  } finally { creating.value = false }
}

onMounted(loadAll)
</script>

<template>
  <div class="ext-page">
    <PageHero title="账号与设备" subtitle="开户、禁播、设备白名单与客户端封禁，操作与 Telegram 命令完全等价" eyebrow="ACCOUNTS & DEVICES">
      <template #actions>
        <button type="button" class="ep-btn ep-btn--sm hero-ghost" :disabled="loading" @click="loadAll"><i class="fa-solid fa-rotate" :class="{ 'fa-spin': loading }" aria-hidden="true" /> 刷新</button>
        <button type="button" class="ep-btn ep-btn--sm hero-solid" @click="openNew"><i class="fa-solid fa-user-plus" aria-hidden="true" /> 开户</button>
      </template>
    </PageHero>

    <section class="kpis">
      <article class="ep-card kpi"><div class="kpi-l">账号总数</div><div class="kpi-v">{{ overview.users == null ? '—' : overview.users }}</div></article>
      <article class="ep-card kpi"><div class="kpi-l">正在播放</div><div class="kpi-v ok">{{ overview.playing == null ? '—' : overview.playing }}</div></article>
      <article class="ep-card kpi"><div class="kpi-l">已封客户端</div><div class="kpi-v bad">{{ overview.blocked == null ? '—' : overview.blocked }}</div></article>
      <article class="ep-card kpi"><div class="kpi-l">并发自动处置</div><div class="kpi-v sm">{{ overview.auto || '—' }}</div></article>
    </section>

    <!-- 正在播放 -->
    <section class="ep-card block">
      <header class="blk-head">
        <h2><i class="fa-solid fa-tower-broadcast" aria-hidden="true" />正在播放</h2>
        <span class="blk-tip">{{ sessionTip }}</span>
      </header>
      <div v-if="loading" class="ep-empty"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true" />加载中…</div>
      <div v-else-if="!sessions.length" class="ep-empty"><i class="fa-solid fa-moon" aria-hidden="true" />当前没人观看</div>
      <div v-else class="sess-list">
        <div v-for="s in sessions" :key="s.id" class="sess">
          <div class="sess-main">
            <div class="sess-t">{{ s.user }} · {{ s.device || '未知设备' }}</div>
            <div class="sess-s">{{ s.client || '未知客户端' }} · {{ s.item || '—' }}</div>
          </div>
          <button type="button" class="ep-btn ep-btn--sm ep-btn--danger" :disabled="busy === 'kick:' + s.id" @click="kick(s)">踢出</button>
        </div>
      </div>
    </section>

    <!-- 账号列表 -->
    <section class="ep-card block">
      <header class="blk-head">
        <h2><i class="fa-solid fa-users" aria-hidden="true" />账号列表</h2>
        <input v-model.trim="keyword" class="ep-input acc-search" type="search" placeholder="搜索用户名" aria-label="搜索用户名" @input="page = 1" />
      </header>
      <div v-if="usersError" class="ep-empty">{{ usersError }} <button type="button" class="ep-btn ep-btn--sm" @click="loadAll">重试</button></div>
      <template v-else>
        <div class="ep-table-wrap">
          <table class="ep-table">
            <thead>
              <tr><th>用户</th><th>到期</th><th>状态</th><th>播放</th><th>设备</th><th class="is-num">操作</th></tr>
            </thead>
            <tbody>
              <tr v-if="loading"><td colspan="6" class="empty">加载中…</td></tr>
              <tr v-else-if="!paged.length"><td colspan="6" class="empty">没有匹配的账号</td></tr>
              <tr v-for="u in paged" :key="u.id || u.name">
                <td>
                  <div class="acc-name">{{ u.name }}</div>
                  <div class="tags">
                    <span v-if="u.admin" class="ep-badge ep-badge--warn">管理员</span>
                    <span v-if="u.is_vip" class="ep-badge ep-badge--warn">VIP</span>
                  </div>
                </td>
                <td class="nowrap muted">{{ u.expire || '长期' }}</td>
                <td><span class="ep-badge" :class="u.disabled ? 'ep-badge--danger' : 'ep-badge--ok'">{{ u.disabled ? '停用' : '启用' }}</span></td>
                <td><span class="ep-badge" :class="u.playback ? 'ep-badge--ok' : 'ep-badge--danger'">{{ u.playback ? '允许' : '关闭' }}</span></td>
                <td class="nowrap muted">{{ u.allow_all_devices ? '不限' : '白名单 ' + (u.enabled_devices || 0) }}</td>
                <td class="is-num">
                  <div class="ops">
                    <button type="button" class="ep-btn ep-btn--sm" @click="openDevices(u)">设备</button>
                    <button type="button" class="ep-btn ep-btn--sm" :disabled="busy === 'play:' + u.name" @click="togglePlay(u)">{{ u.playback ? '禁播' : '恢复' }}</button>
                    <button type="button" class="ep-btn ep-btn--sm" :class="{ 'ep-btn--danger': !u.disabled }" :disabled="busy === 'ban:' + u.name" @click="toggleBan(u)">{{ u.disabled ? '启用' : '停用' }}</button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <footer class="pager">
          <span class="pager-info">第 {{ Math.min(page, pages) }} / {{ pages }} 页 · 共 {{ filtered.length }} 个账号</span>
          <div class="pager-ctl">
            <select v-model.number="pageSize" class="ep-input size-sel" aria-label="每页条数" @change="page = 1">
              <option v-for="s in [10, 20, 50]" :key="s" :value="s">{{ s }} 条/页</option>
            </select>
            <button type="button" class="ep-btn ep-btn--sm" :disabled="page <= 1" @click="setPage(page - 1)">上一页</button>
            <button type="button" class="ep-btn ep-btn--sm" :disabled="page >= pages" @click="setPage(page + 1)">下一页</button>
          </div>
        </footer>
      </template>
    </section>

    <!-- 客户端封禁 -->
    <section class="ep-card block">
      <header class="blk-head">
        <div>
          <h2><i class="fa-solid fa-ban" aria-hidden="true" />客户端封禁</h2>
          <p class="blk-sub">按客户端名匹配，后台每 15 秒扫描踢出。换设备、重装都拦不住新 DeviceId，彻底封禁请用设备白名单。</p>
        </div>
      </header>
      <div class="cli-body">
        <div class="cli-add">
          <input v-model.trim="clientName" class="ep-input" placeholder="客户端名，如 Infuse / SenPlayer" aria-label="客户端名" @keyup.enter="banClient" />
          <button type="button" class="ep-btn ep-btn--danger" :disabled="busy === 'cli'" @click="banClient">封禁</button>
        </div>
        <div v-if="!clients.length" class="muted cli-empty">暂无封禁</div>
        <div v-else class="cli-chips">
          <span v-for="c in clients" :key="c.name" class="cli-chip">
            {{ c.name }}
            <button type="button" aria-label="解封" @click="unbanClient(c)"><i class="fa-solid fa-xmark" aria-hidden="true" /></button>
          </span>
        </div>
      </div>
    </section>

    <!-- 设备白名单弹层 -->
    <ModalSheet v-model="deviceOpen" :title="devUser + ' 的设备'" size="md">
      <div v-if="devLoading" class="ep-empty"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true" />加载中…</div>
      <div v-else-if="devError" class="ep-empty">{{ devError }} <button type="button" class="ep-btn ep-btn--sm" @click="openDevices({ name: devUser })">重试</button></div>
      <template v-else>
        <div class="dev-list">
          <div v-if="!devices.length" class="ep-empty">没有设备记录</div>
          <div v-for="x in devices" :key="x.id" class="dev-row">
            <div class="dev-info">
              <b>{{ x.name }}</b>
              <small>{{ x.app || '未知应用' }} · {{ String(x.last_activity || '').slice(0, 10) }}</small>
            </div>
            <button type="button" class="ep-btn ep-btn--sm" :class="x.allowed ? 'ep-btn--danger' : 'ep-btn--primary'" :disabled="devBusy === x.id" @click="toggleDevice(x)">
              {{ x.allowed ? '封禁' : '放行' }}
            </button>
          </div>
        </div>
        <label class="dev-lock">
          <input type="checkbox" :checked="!devState.allow_all" @change="toggleLock" />
          <span>白名单模式（只允许勾选的设备）</span>
        </label>
      </template>
    </ModalSheet>

    <!-- 开户弹层 -->
    <ModalSheet v-model="newOpen" title="新建账号" size="sm">
      <div class="nu">
        <label class="ep-label" for="nu-name">用户名</label>
        <input id="nu-name" v-model="nu.name" class="ep-input" placeholder="用户名" />
        <div class="nu-two">
          <div>
            <label class="ep-label" for="nu-days">有效天数</label>
            <input id="nu-days" v-model="nu.days" class="ep-input" type="number" placeholder="留空=长期" />
          </div>
          <div>
            <label class="ep-label" for="nu-cap">并发上限</label>
            <input id="nu-cap" v-model="nu.cap" class="ep-input" type="number" placeholder="可空" />
          </div>
        </div>
        <label class="ep-label" for="nu-pw">密码</label>
        <input id="nu-pw" v-model="nu.pw" class="ep-input" placeholder="留空自动生成" />
        <div v-if="created && created.name" class="nu-result">
          创建成功<br />用户名：{{ created.name }}<br />密码：{{ created.password }}<br />到期：{{ created.expire || '长期' }}
        </div>
      </div>
      <template #footer>
        <button type="button" class="ep-btn" @click="newOpen = false">取消</button>
        <button type="button" class="ep-btn ep-btn--primary" :disabled="creating" @click="createUser">{{ creating ? '创建中…' : '创建' }}</button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.ext-page { max-width: 1180px; color: var(--j-ink); }
.hero-ghost { border-color: rgba(255, 255, 255, .22); background: rgba(255, 255, 255, .1); color: #FBF7EE; }
.hero-solid { border-color: transparent; background: #FBF7EE; color: #1B211B; }

.kpis { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 9px; }
.kpi { padding: 13px 14px; min-width: 0; }
.kpi-l { font-size: 11.5px; font-weight: 700; color: var(--j-ink-3); }
.kpi-v { margin-top: 4px; font-size: 25px; font-weight: 800; line-height: 1.15; }
.kpi-v.sm { font-size: 17px; padding-top: 4px; }
.kpi-v.ok { color: var(--j-ok); }
.kpi-v.bad { color: var(--j-danger); }

.block { margin-top: 12px; overflow: hidden; }
.blk-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 13px 16px; border-bottom: 1px solid var(--j-line-soft); }
.blk-head h2 { display: flex; align-items: center; gap: 7px; margin: 0; font-size: 14.5px; font-weight: 800; }
.blk-head h2 i { color: var(--j-leaf); }
.blk-head h2 i.fa-ban { color: var(--j-danger); }
.blk-tip { font-size: 11.5px; color: var(--j-ink-3); }
.blk-sub { margin: 4px 0 0; font-size: 11.5px; line-height: 1.55; color: var(--j-ink-3); }
.acc-search { width: 150px; height: 34px; font-size: 12.5px; margin-left: auto; }

.sess-list { display: flex; flex-direction: column; }
.sess { display: flex; align-items: center; gap: 10px; padding: 11px 16px; border-top: 1px solid var(--j-line-soft); }
.sess:first-child { border-top: 0; }
.sess-main { flex: 1 1 auto; min-width: 0; }
.sess-t { font-size: 13px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sess-s { margin-top: 2px; font-size: 11.5px; color: var(--j-ink-3); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.ep-table { min-width: 760px; }
.ep-table td.empty { padding: 24px 10px; text-align: center; color: var(--j-ink-3); }
.acc-name { font-size: 13px; font-weight: 700; }
.tags { display: flex; gap: 4px; margin-top: 3px; flex-wrap: wrap; }
.tags:empty { display: none; }
.ops { display: inline-flex; gap: 5px; flex-wrap: wrap; justify-content: flex-end; }
.nowrap { white-space: nowrap; }
.muted { color: var(--j-ink-3); }

.pager { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 11px 16px; border-top: 1px solid var(--j-line-soft); background: var(--j-card-2); }
.pager-info { font-size: 11.5px; font-weight: 700; color: var(--j-ink-3); }
.pager-ctl { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.size-sel { width: auto; height: 30px; padding: 0 8px; font-size: 12px; }

.cli-body { padding: 12px 16px 16px; }
.cli-add { display: flex; gap: 8px; }
.cli-add .ep-input { flex: 1 1 auto; height: 38px; }
.cli-empty { margin-top: 12px; font-size: 12.5px; }
.cli-chips { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 12px; }
.cli-chip { display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px; border-radius: 999px; border: 1px solid var(--j-danger-line); background: var(--j-danger-soft); color: var(--j-danger); font-size: 12px; font-weight: 700; }
.cli-chip button { border: 0; background: transparent; color: inherit; display: inline-flex; padding: 0; font-size: 11px; }

.dev-list { display: flex; flex-direction: column; }
.dev-row { display: flex; align-items: center; gap: 10px; padding: 10px 0; border-top: 1px solid var(--j-line-soft); }
.dev-row:first-child { border-top: 0; }
.dev-info { flex: 1 1 auto; min-width: 0; }
.dev-info b { display: block; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dev-info small { display: block; margin-top: 2px; font-size: 11px; color: var(--j-ink-3); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dev-lock { display: flex; align-items: center; gap: 8px; margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--j-line-soft); font-size: 12.5px; color: var(--j-ink-2); }

.nu { display: flex; flex-direction: column; gap: 4px; }
.nu .ep-input { margin-bottom: 8px; }
.nu-two { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.nu-result { margin-top: 4px; padding: 10px 12px; border-radius: 12px; background: var(--j-leaf-soft); border: 1px solid var(--j-leaf-line); color: var(--j-leaf-deep); font-size: 12px; line-height: 1.7; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; word-break: break-all; }

@media (min-width: 768px) {
  .kpis { grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
  .kpi-v { font-size: 28px; }
}
</style>
