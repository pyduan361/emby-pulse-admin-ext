<script setup>
/**
 * 风险管控（管理端）：实时雷达 + 历史审计 + 风控参数。
 * 实时：/api/risk/online、/api/risk/summary；审计：/api/risk/logs；参数：/api/risk/config
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { api } from '../api/client'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()
const tab = ref('live')
const online = ref([])
const summary = ref(null)
const logs = ref([])
const logKw = ref('')
const loadingLive = ref(true)
const liveError = ref('')
const logsError = ref('')
const lastUpdate = ref('')
const cfg = ref({ enabled: false, limit: 2, action: 'ban', shared_devs: 3, shared_minutes: 10, shared_action: 'kick' })
const cfgOpen = ref(false)
const form = reactive({ enabled: false, limit: 2, action: 'ban', shared_devs: 3, shared_minutes: 10, shared_action: 'kick' })
const saving = ref(false)
const busy = ref('')

let timer = null

const stats = computed(() => {
  let warn = 0
  let devices = 0
  online.value.forEach((u) => {
    devices += Number(u.current_count || 0)
    if (u.is_warning) warn++
  })
  return { users: online.value.length, warn, devices }
})
const filteredLogs = computed(() => {
  const kw = logKw.value.trim().toLowerCase()
  if (!kw) return logs.value
  return logs.value.filter((l) => String(l.username || '').toLowerCase().includes(kw) || String(l.reason || '').toLowerCase().includes(kw))
})
const ruleStatus = computed(() => {
  if (!cfg.value.enabled) return { key: 'stop', text: '天眼已关闭' }
  if (cfg.value.action === 'ban') return { key: 'ban', text: '自动封禁已启用' }
  if (cfg.value.action === 'kick') return { key: 'kick', text: '仅踢出超限设备' }
  return { key: 'off', text: '仅告警 · 不封禁' }
})
const sharedText = computed(() => {
  if (!cfg.value.enabled) return '不处置'
  if (cfg.value.shared_action === 'ban') return '封禁该账号'
  if (cfg.value.shared_action === 'kick') return '踢下线'
  return '仅记录不处置'
})

function clock() {
  const d = new Date()
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, '0')).join(':')
}

async function loadConfig() {
  try {
    const c = await api.get('/api/risk/config')
    if (!c) return
    cfg.value = {
      enabled: !!c.enable_risk_control,
      limit: Number(c.default_max_concurrent) || 2,
      action: c.risk_auto_action || 'ban',
      shared_devs: Number(c.shared_min_devs) || 3,
      shared_minutes: Number(c.shared_min_minutes) || 10,
      shared_action: c.shared_auto_action || 'kick'
    }
  } catch (e) { /* 横幅用默认值兜底 */ }
}

async function loadLive(silent = false) {
  if (!silent) { loadingLive.value = true; liveError.value = '' }
  try {
    const d = await api.get('/api/risk/online', { signal: AbortSignal.timeout ? AbortSignal.timeout(12000) : undefined })
    if (d && d.error) throw new Error(d.error)
    online.value = (d && Array.isArray(d.data)) ? d.data : []
    lastUpdate.value = clock()
    loadSummary()
  } catch (e) {
    if (!silent) {
      liveError.value = (e && e.message) || '天眼数据加载失败'
      online.value = []
    }
    lastUpdate.value = '刷新失败'
  } finally {
    loadingLive.value = false
  }
}

async function loadSummary() {
  try {
    const d = await api.get('/api/risk/summary')
    if (d && d.error) throw new Error(d.error)
    summary.value = d || null
  } catch (e) {
    summary.value = { error: (e && e.message) || '安全战报加载失败' }
  }
}

async function loadLogs() {
  logsError.value = ''
  try {
    const d = await api.get('/api/risk/logs')
    if (d && d.error) throw new Error(d.error)
    logs.value = (d && Array.isArray(d.data)) ? d.data : []
  } catch (e) {
    logsError.value = (e && e.message) || '审计日志加载失败'
    logs.value = []
  }
}

async function kickDevice(user, dev) {
  if (!window.confirm('确定要强制掐断该设备的播放吗？')) return
  busy.value = 'kick:' + dev.session_id
  try {
    await api.post('/api/risk/kick', { user_id: user.user_id, username: user.username, session_id: dev.session_id, device_id: dev.device_id })
    ui.toast('已踢下线', 'success')
    loadLive(true)
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  } finally {
    busy.value = ''
  }
}

async function banUser(user) {
  if (!window.confirm(`确定要封禁用户「${user.username}」吗？封禁后该账号将无法登录播放。`)) return
  busy.value = 'ban:' + user.user_id
  try {
    await api.post('/api/risk/ban', { user_id: user.user_id, username: user.username })
    ui.toast('已冻结账号', 'success')
    loadLive(true)
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  } finally {
    busy.value = ''
  }
}

function openConfig() {
  form.enabled = cfg.value.enabled
  form.limit = cfg.value.limit
  form.action = cfg.value.action
  form.shared_devs = cfg.value.shared_devs
  form.shared_minutes = cfg.value.shared_minutes
  form.shared_action = cfg.value.shared_action
  cfgOpen.value = true
}

async function saveConfig() {
  saving.value = true
  try {
    await api.post('/api/risk/config', {
      enable_risk_control: !!form.enabled,
      default_max_concurrent: parseInt(form.limit, 10) || 2,
      risk_auto_action: form.action,
      shared_min_devs: parseInt(form.shared_devs, 10) || 3,
      shared_min_minutes: parseInt(form.shared_minutes, 10) || 10,
      shared_auto_action: form.shared_action
    })
    cfgOpen.value = false
    ui.toast('配置已应用', 'success')
    loadConfig()
    loadLive(true)
  } catch (e) {
    ui.toast((e && e.message) || '保存失败', 'error')
  } finally {
    saving.value = false
  }
}

watch(tab, (t) => { if (t === 'history') loadLogs() })

onMounted(() => {
  loadConfig()
  loadLive()
  loadLogs()
  timer = setInterval(() => {
    if (document.hidden) return
    loadConfig()
    if (tab.value === 'live') loadLive(true)
  }, 30000)
})
onBeforeUnmount(() => { if (timer) clearInterval(timer) })
</script>

<template>
  <div class="risk-page">
    <PageHero title="风险管控" subtitle="实时雷达盯异常播放，历史审计查处置记录" eyebrow="RISK CONTROL">
      <template #actions>
        <span class="live-pill" :class="{ off: ruleStatus.key === 'stop' }">
          <i class="live-dot" aria-hidden="true" />{{ ruleStatus.text }}
        </span>
        <button type="button" class="ep-btn ep-btn--sm hero-btn" aria-label="风控参数" title="风控参数" @click="openConfig">
          <i class="fa-solid fa-sliders" aria-hidden="true" /> 参数
        </button>
      </template>
    </PageHero>

    <!-- 执行中的规则 -->
    <section class="ep-card rule">
      <div class="rule-main">
        <div class="rule-head">
          <span class="rule-ic"><i class="fa-solid fa-shield-halved" aria-hidden="true" /></span>
          <div>
            <h2>执行中的规则</h2>
            <div class="rule-tags">
              <span class="ep-badge" :class="ruleStatus.key === 'ban' ? 'ep-badge--ok' : ruleStatus.key === 'kick' ? 'ep-badge--warn' : ruleStatus.key === 'stop' ? 'ep-badge--danger' : ''">{{ ruleStatus.text }}</span>
              <span class="ep-badge">全局 · 用户专属限额优先</span>
            </div>
          </div>
        </div>
        <p class="rule-p">
          同一账号最多允许 <b>{{ cfg.limit }}</b> 台设备同时播放；检测到超过 <b class="bad">{{ cfg.limit }}</b> 台立即<b class="bad">封禁该账号</b>并中断全部播放。
        </p>
        <p class="rule-p">
          <span class="ep-badge ep-badge--danger">共享号</span>
          同一账号在常规 + 追新两台 Emby 上合计同时播放设备超过 <b>{{ Math.max(1, cfg.shared_devs - 1) }}</b> 台并持续 <b>{{ cfg.shared_minutes }}</b> 分钟以上，立即<b class="bad">{{ sharedText }}</b>。
        </p>
        <div class="steps">
          <div v-for="(s, i) in ['播放事件触发', '天眼扫描 · 按设备去重', '并发数 > 限额判定', '封禁账号 + 逐路踢下线']" :key="i" class="step">
            <span :class="i < 2 ? 'ok' : ''">STEP {{ i + 1 }}</span>
            <small>{{ s }}</small>
          </div>
        </div>
      </div>
    </section>

    <!-- 页签 -->
    <div class="tabs">
      <div class="ep-seg" role="tablist">
        <button type="button" role="tab" :aria-selected="tab === 'live'" :class="{ 'is-active': tab === 'live' }" @click="tab = 'live'"><i class="fa-solid fa-satellite-dish" aria-hidden="true" /> 实时雷达</button>
        <button type="button" role="tab" :aria-selected="tab === 'history'" :class="{ 'is-active': tab === 'history' }" @click="tab = 'history'"><i class="fa-solid fa-clock-rotate-left" aria-hidden="true" /> 历史审计</button>
      </div>
      <span class="updated"><i class="fa-solid fa-circle" :class="lastUpdate === '刷新失败' ? 'red' : 'green'" aria-hidden="true" /> {{ lastUpdate === '刷新失败' ? '刷新失败' : '更新于 ' + (lastUpdate || '—') }}</span>
    </div>

    <!-- 实时雷达 -->
    <template v-if="tab === 'live'">
      <section class="kpis">
        <article class="ep-card kpi"><div class="kpi-l">当前在线账号</div><div class="kpi-v">{{ stats.users }}</div></article>
        <article class="ep-card kpi"><div class="kpi-l">并发超限警报</div><div class="kpi-v bad">{{ stats.warn }}</div></article>
        <article class="ep-card kpi"><div class="kpi-l">活动设备总数</div><div class="kpi-v">{{ stats.devices }}</div></article>
      </section>

      <div v-if="loadingLive" class="ep-empty"><i class="fa-solid fa-spinner fa-spin" aria-hidden="true" />雷达正在扫描网络…</div>
      <div v-else-if="liveError" class="ep-card err-box">
        <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
        <span>天眼数据加载失败：{{ liveError }}</span>
        <button type="button" class="ep-btn ep-btn--sm" @click="loadLive()">重新扫描</button>
      </div>
      <div v-else-if="!online.length" class="ep-empty"><i class="fa-solid fa-mug-hot" aria-hidden="true" />天眼正静默巡逻中，当前无人观看</div>
      <div v-else class="online-grid">
        <article v-for="u in online" :key="u.user_id" class="ep-card user-card" :class="{ warn: u.is_warning }">
          <header class="uc-head">
            <span class="uc-ava"><i class="fa-solid fa-user-astronaut" aria-hidden="true" /></span>
            <b>{{ u.username }}</b>
            <span class="ep-badge" :class="u.is_warning ? 'ep-badge--danger' : 'ep-badge--ok'">并发 {{ u.current_count }} / {{ u.limit }}</span>
          </header>
          <div class="uc-devs">
            <div v-for="(dev, i) in (u.devices || [])" :key="dev.session_id || i" class="dev">
              <div class="dev-main">
                <div class="dev-name"><i class="fa-solid fa-tv" aria-hidden="true" /> {{ dev.device_name || '未知设备' }}</div>
                <div class="dev-item"><i class="fa-solid fa-film" aria-hidden="true" /> {{ dev.item_name || '—' }}</div>
                <div class="dev-sub"><i class="fa-solid fa-globe" aria-hidden="true" /> {{ dev.ip || '—' }} · {{ dev.client || '未知客户端' }}</div>
              </div>
              <button type="button" class="ep-btn ep-btn--sm ep-btn--danger" :disabled="busy === 'kick:' + dev.session_id" @click="kickDevice(u, dev)">
                <i class="fa-solid fa-plug-circle-xmark" aria-hidden="true" /> 拔线
              </button>
            </div>
            <div v-if="!(u.devices || []).length" class="muted dev-empty">当前没有播放中的设备</div>
          </div>
          <button v-if="u.is_warning" type="button" class="ep-btn ep-btn--danger ep-btn--block" :disabled="busy === 'ban:' + u.user_id" @click="banUser(u)">
            <i class="fa-solid fa-user-slash" aria-hidden="true" /> 一键冻结账号
          </button>
        </article>
      </div>

      <template v-if="summary && !summary.error">
        <h3 class="sep"><i class="fa-solid fa-shield-cat" aria-hidden="true" /> 安全防线战报</h3>
        <div class="board">
          <section class="ep-card board-card">
            <h4><i class="fa-solid fa-shield-halved" aria-hidden="true" /> 天眼 24H 拦截统计</h4>
            <div class="stats3">
              <div class="st"><b class="warn">{{ (summary.today_stats && summary.today_stats.warn) || 0 }}</b><small>警报</small></div>
              <div class="st"><b class="mid">{{ (summary.today_stats && summary.today_stats.kick) || 0 }}</b><small>物理拔线</small></div>
              <div class="st"><b class="danger">{{ (summary.today_stats && summary.today_stats.ban) || 0 }}</b><small>封禁</small></div>
            </div>
          </section>
          <section class="ep-card board-card">
            <div class="board-head">
              <h4><i class="fa-solid fa-clipboard-list" aria-hidden="true" /> 高危名单 (Top 5)</h4>
              <span class="ep-badge ep-badge--warn">VIP 特权 {{ summary.vip_count || 0 }} 人</span>
            </div>
            <div v-if="!(summary.top_offenders || []).length" class="ep-empty small">暂无违规记录</div>
            <div v-else class="offenders">
              <div v-for="(u, i) in summary.top_offenders" :key="u.username" class="offender">
                <span class="of-name"><i class="fa-solid fa-medal" :class="'m' + (i + 1)" aria-hidden="true" />{{ u.username }}</span>
                <span class="ep-badge ep-badge--danger">违规 {{ u.total_violations }} 次</span>
              </div>
            </div>
          </section>
        </div>
      </template>
      <div v-else-if="summary && summary.error" class="ep-card err-box"><i class="fa-solid fa-circle-exclamation" aria-hidden="true" /><span>安全战报加载失败：{{ summary.error }}</span></div>
    </template>

    <!-- 历史审计 -->
    <template v-else>
      <section class="ep-card logs-card">
        <header class="logs-head">
          <h3><i class="fa-solid fa-clipboard-list" aria-hidden="true" /> 执法记录日志</h3>
          <div class="log-search">
            <i class="fa-solid fa-magnifying-glass" aria-hidden="true" />
            <input v-model="logKw" class="ep-input" type="search" placeholder="输入用户名或原因搜索…" aria-label="搜索日志" />
          </div>
        </header>
        <div v-if="logsError" class="ep-empty">审计日志加载失败：{{ logsError }} <button type="button" class="ep-btn ep-btn--sm" @click="loadLogs">重试</button></div>
        <div v-else-if="!filteredLogs.length" class="ep-empty"><i class="fa-solid fa-clipboard" aria-hidden="true" />暂无任何风控记录</div>
        <div v-else class="ep-table-wrap">
          <table class="ep-table">
            <thead><tr><th>时间</th><th>涉事用户</th><th>执行动作</th><th>风控详情</th></tr></thead>
            <tbody>
              <tr v-for="(l, i) in filteredLogs" :key="i">
                <td class="nowrap mono muted">{{ l.created_at }}</td>
                <td class="nowrap"><b>{{ l.username }}</b></td>
                <td>
                  <span class="ep-badge" :class="l.action === 'ban' ? 'ep-badge--danger' : l.action === 'kick' ? 'ep-badge--warn' : ''">
                    {{ l.action === 'ban' ? '封禁' : l.action === 'kick' ? '拔线' : '警告' }}
                  </span>
                </td>
                <td class="reason">{{ l.reason }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>

    <!-- 参数设置 -->
    <ModalSheet v-model="cfgOpen" title="风控引擎参数" size="md">
      <div class="cfg">
        <label class="cfg-row switch-row">
          <span><b>天眼系统总开关</b><small>关闭后将停止后台的自动扫描与机器人报警</small></span>
          <input v-model="form.enabled" type="checkbox" class="sw" aria-label="天眼系统总开关" />
        </label>
        <div class="cfg-row">
          <b>全局默认最大并发数</b>
          <div class="cfg-ctl"><input v-model.number="form.limit" class="ep-input num" type="number" min="1" max="10" aria-label="全局默认最大并发数" /><span>个设备同时播放</span></div>
        </div>
        <div class="cfg-row">
          <b>并发超限自动处置</b>
          <small>超过并发上限时系统自动采取的动作</small>
          <select v-model="form.action" class="ep-input">
            <option value="ban">自动封禁账号（停用并中断播放）</option>
            <option value="kick">自动中断多出的播放</option>
            <option value="off">仅告警，不自动处置</option>
          </select>
        </div>
        <div class="cfg-row">
          <b>共享号自动处置</b>
          <small>同一账号在常规 + 追新两台 Emby 上合计同时播放设备超限并持续够久（与客户端页共享号检测同口径）</small>
          <div class="cfg-ctl"><input v-model.number="form.shared_devs" class="ep-input num" type="number" min="2" max="10" aria-label="共享号设备数" /><span>台设备同时播放（含）以上即视为超限</span></div>
          <div class="cfg-ctl"><input v-model.number="form.shared_minutes" class="ep-input num" type="number" min="1" max="180" aria-label="共享号持续分钟" /><span>分钟连续同播即判定为共享号</span></div>
          <select v-model="form.shared_action" class="ep-input">
            <option value="kick">踢下线（中断播放并注销会话，可重新登录）</option>
            <option value="ban">自动封禁账号（停用并踢下线）</option>
            <option value="off">仅展示，不自动处置</option>
          </select>
        </div>
      </div>
      <template #footer>
        <button type="button" class="ep-btn ep-btn--primary ep-btn--block" :disabled="saving" @click="saveConfig">
          <i class="fa-solid fa-check" aria-hidden="true" /> {{ saving ? '保存中…' : '保存并应用配置' }}
        </button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.risk-page { max-width: 1180px; color: var(--j-ink); }
.live-pill { display: inline-flex; align-items: center; gap: 6px; height: 28px; padding: 0 10px; border-radius: 999px; background: rgba(255, 255, 255, .12); color: #FBF7EE; font-size: 11px; font-weight: 700; }
.live-pill.off { background: rgba(173, 74, 53, .35); }
.live-dot { width: 6px; height: 6px; border-radius: 50%; background: #8FD3A8; }
.live-pill.off .live-dot { background: #F0A08E; }
.hero-btn { border-color: rgba(255, 255, 255, .22); background: rgba(255, 255, 255, .1); color: #FBF7EE; }

.rule { margin-top: 12px; padding: 16px; background: linear-gradient(135deg, var(--j-card) 0%, var(--j-card-2) 60%, var(--j-leaf-soft) 130%); }
.rule-head { display: flex; align-items: center; gap: 10px; }
.rule-ic { display: inline-flex; width: 40px; height: 40px; align-items: center; justify-content: center; border-radius: 13px; background: var(--j-on-bg); color: var(--j-on-fg); font-size: 17px; }
.rule-head h2 { margin: 0; font-size: 15.5px; font-weight: 800; }
.rule-tags { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 4px; }
.rule-p { margin: 10px 0 0; font-size: 13px; line-height: 1.75; color: var(--j-ink-2); }
.rule-p b { font-weight: 800; }
.rule-p b.bad, .rule-p .bad { color: var(--j-danger); }
.rule-p .ep-badge { margin-right: 4px; vertical-align: 1px; }
.steps { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px; margin-top: 12px; }
.step { padding: 8px 10px; border-radius: 11px; border: 1px solid var(--j-line-soft); background: var(--j-card-2); }
.step span { display: block; font-size: 9.5px; font-weight: 800; letter-spacing: .06em; color: var(--j-danger); }
.step span.ok { color: var(--j-leaf); }
.step small { display: block; margin-top: 2px; font-size: 11px; font-weight: 700; color: var(--j-ink-2); }

.tabs { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin: 14px 0 10px; }
.tabs .ep-seg button { display: inline-flex; align-items: center; gap: 5px; }
.updated { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; font-weight: 700; color: var(--j-ink-3); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.updated i { font-size: 7px; }
.updated i.green { color: #4A7A62; }
.updated i.red { color: var(--j-danger); }

.kpis { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.kpi { padding: 13px 12px; min-width: 0; }
.kpi-l { font-size: 11.5px; color: var(--j-ink-3); }
.kpi-v { margin-top: 5px; font-size: 26px; font-weight: 800; line-height: 1.1; }
.kpi-v.bad { color: var(--j-danger); }

.online-grid { display: grid; grid-template-columns: 1fr; gap: 12px; margin-top: 12px; }
.user-card { display: flex; flex-direction: column; gap: 10px; padding: 14px; border: 2px solid transparent; }
.user-card.warn { border-color: var(--j-danger-line); background: var(--j-danger-soft); }
.uc-head { display: flex; align-items: center; gap: 8px; }
.uc-head b { flex: 1 1 auto; font-size: 14px; font-weight: 800; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.uc-ava { display: inline-flex; width: 28px; height: 28px; align-items: center; justify-content: center; border-radius: 50%; background: var(--j-leaf-soft); color: var(--j-leaf-deep); font-size: 12px; flex: 0 0 auto; }
.uc-devs { display: flex; flex-direction: column; gap: 8px; }
.dev { display: flex; align-items: center; gap: 8px; padding: 9px 10px; border-radius: 12px; border: 1px solid var(--j-line-soft); background: var(--j-card-2); }
.dev-main { flex: 1 1 auto; min-width: 0; }
.dev-name { font-size: 12.5px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dev-name i, .dev-item i, .dev-sub i { color: var(--j-ink-4); font-size: 10px; }
.dev-item { margin-top: 2px; font-size: 11px; color: var(--j-ink-2); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dev-sub { margin-top: 2px; font-size: 10.5px; color: var(--j-ink-3); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dev-empty { font-size: 12px; }
.muted { color: var(--j-ink-3); }

.sep { display: flex; align-items: center; gap: 10px; margin: 18px 0 10px; font-size: 12px; font-weight: 700; letter-spacing: .08em; color: var(--j-ink-3); text-transform: uppercase; }
.sep::before, .sep::after { content: ''; flex: 1 1 auto; height: 1px; background: var(--j-line); }
.board { display: grid; grid-template-columns: 1fr; gap: 12px; }
.board-card { padding: 16px; }
.board-card h4 { display: flex; align-items: center; gap: 6px; margin: 0 0 12px; font-size: 14px; font-weight: 800; }
.board-card h4 i { color: var(--j-leaf); }
.stats3 { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
.st { padding: 12px 6px; border-radius: 13px; background: var(--j-card-3); text-align: center; }
.st b { display: block; font-size: 22px; font-weight: 800; line-height: 1.1; }
.st b.warn { color: var(--j-amber); }
.st b.mid { color: #B97A3A; }
.st b.danger { color: var(--j-danger); }
.st small { display: block; margin-top: 3px; font-size: 10.5px; font-weight: 700; color: var(--j-ink-3); }
.board-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.offenders { display: flex; flex-direction: column; }
.offender { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 9px 4px; border-top: 1px solid var(--j-line-soft); }
.offender:first-child { border-top: 0; }
.of-name { display: inline-flex; align-items: center; gap: 7px; font-size: 13px; font-weight: 700; }
.of-name i { font-size: 12px; color: var(--j-ink-4); }
.of-name i.m1 { color: #C9972F; }
.of-name i.m2 { color: #8B9AA3; }
.of-name i.m3 { color: #B0794C; }

.err-box { display: flex; align-items: center; gap: 10px; padding: 14px 16px; border-color: var(--j-danger-line); background: var(--j-danger-soft); color: var(--j-danger); font-size: 12.5px; font-weight: 600; margin-top: 12px; }
.err-box span { flex: 1 1 auto; }

.logs-card { overflow: hidden; }
.logs-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; padding: 14px 16px; border-bottom: 1px solid var(--j-line-soft); background: var(--j-card-2); }
.logs-head h3 { margin: 0; display: flex; align-items: center; gap: 6px; font-size: 14.5px; font-weight: 800; }
.logs-head h3 i { color: var(--j-ink-4); }
.log-search { position: relative; flex: 1 1 180px; max-width: 280px; }
.log-search i { position: absolute; left: 11px; top: 50%; transform: translateY(-50%); font-size: 11px; color: var(--j-ink-4); }
.log-search .ep-input { height: 34px; padding-left: 30px; font-size: 12.5px; }
.ep-table { min-width: 560px; }
.nowrap { white-space: nowrap; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px; }
.reason { min-width: 180px; color: var(--j-ink-2); font-size: 12px; word-break: break-word; }

.cfg { display: flex; flex-direction: column; gap: 10px; padding-bottom: 4px; }
.cfg-row { padding: 12px; border-radius: 14px; border: 1px solid var(--j-line-soft); background: var(--j-card-2); }
.cfg-row > b { display: block; font-size: 13.5px; font-weight: 800; }
.cfg-row > small { display: block; margin-top: 3px; font-size: 11px; line-height: 1.5; color: var(--j-ink-3); }
.cfg-row .ep-input { margin-top: 8px; height: 38px; font-size: 13px; }
.switch-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.switch-row > span { min-width: 0; }
.switch-row small { display: block; margin-top: 2px; font-size: 11px; color: var(--j-ink-3); }
.sw { appearance: none; flex: 0 0 auto; width: 44px; height: 24px; border-radius: 999px; background: var(--j-line-strong); position: relative; transition: background .16s ease; cursor: pointer; }
.sw::after { content: ''; position: absolute; top: 2px; left: 2px; width: 20px; height: 20px; border-radius: 50%; background: #FFFEF9; box-shadow: 0 1px 3px rgba(0, 0, 0, .25); transition: transform .16s ease; }
.sw:checked { background: var(--j-leaf); }
.sw:checked::after { transform: translateX(20px); }
.cfg-ctl { display: flex; align-items: center; gap: 8px; margin-top: 8px; }
.cfg-ctl .ep-input { margin-top: 0; }
.cfg-ctl .num { width: 76px; text-align: center; font-weight: 800; font-size: 15px; flex: 0 0 auto; }
.cfg-ctl span { font-size: 11.5px; color: var(--j-ink-3); line-height: 1.4; }

@media (min-width: 768px) {
  .online-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .board { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .steps { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .kpi-v { font-size: 30px; }
  .rule { padding: 20px; }
}
@media (min-width: 1200px) {
  .online-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
</style>
