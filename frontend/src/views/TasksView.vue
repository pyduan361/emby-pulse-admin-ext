<script setup>
/**
 * 任务中心（管理端）：/api/tasks/overview、/api/tasks/config、
 * /api/tasks/{id}/start|stop、/api/tasks/translate、/api/manage/users/batch(+progress)
 * 运行中任务卡 / 运行下拉 / 失败明细与重试 / 最近任务 / 计划任务分组。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import { api } from '../api/client'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()

const overview = ref({ running: [], failures: [], recent: [], groups: [], counts: {}, updated_at: '', emby_error: '' })
const loading = ref(true)
const error = ref('')
const refreshing = ref(false)
const notify = ref(false)
const dropdownOpen = ref(false)

let pollTimer = null
let jobTimer = null

const running = computed(() => (overview.value.running || []).map((r) => (r.kind === 'emby' ? Object.assign({ Id: r.id }, r) : r)))
const failures = computed(() => overview.value.failures || [])
const recent = computed(() => overview.value.recent || [])
const groups = computed(() => overview.value.groups || [])

const subText = computed(() => {
  const d = overview.value
  const cnt = d.counts || {}
  return `后台作业与批量任务 · ${cnt.running || 0} 项运行中 · 0 项排队`
    + (d.updated_at ? ` · ${d.updated_at} 更新` : '')
    + (d.emby_error ? ` · ${d.emby_error}` : '')
})

function fmtDur(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0))
  if (s < 60) return `${s} 秒`
  const m = Math.floor(s / 60)
  const r = s % 60
  if (m < 60) return `${m} 分${r ? ' ' + r + ' 秒' : ''}`
  return `${Math.floor(m / 60)} 小时 ${m % 60} 分`
}

function fmtLast(t) {
  const r = t && t.LastExecutionResult
  if (!r || !r.EndTimeUtc) return '从未执行'
  let u = String(r.EndTimeUtc)
  if (!u.endsWith('Z')) u += 'Z'
  const d = new Date(u)
  if (isNaN(d.getTime())) return '从未执行'
  const now = new Date()
  const p = (n) => String(n).padStart(2, '0')
  const hm = `${p(d.getHours())}:${p(d.getMinutes())}`
  const sameDay = (a, b) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate()
  if (sameDay(d, now)) return '今天 ' + hm
  if (sameDay(d, new Date(now.getTime() - 86400000))) return '昨天 ' + hm
  return `${d.getMonth() + 1}月${d.getDate()}日 ${hm}`
}

function statusOf(t) {
  if (t.State === 'Running') return { key: 'run', text: '运转中' }
  const r = t.LastExecutionResult
  if (r && r.EndTimeUtc) {
    if (r.Status === 'Completed') return { key: 'ok', text: '执行成功' }
    if (r.Status === 'Failed') return { key: 'bad', text: '执行失败' }
    return { key: 'warn', text: '已取消' }
  }
  return { key: 'mute', text: '无记录' }
}

function taskIcon(t, group) {
  const s = `${t.Name || ''} ${t.Description || ''} ${group || ''}`.toLowerCase()
  if (/字幕|subtitle/.test(s)) return 'fa-closed-captioning'
  if (/扫描|媒体库|scan/.test(s)) return 'fa-folder-open'
  if (/元数据|metadata/.test(s)) return 'fa-arrows-rotate'
  if (/指南|节目单|guide/.test(s)) return 'fa-tv'
  if (/日志|log/.test(s)) return 'fa-file-lines'
  if (/缓存|临时|cache/.test(s)) return 'fa-broom'
  if (/数据库|索引|database/.test(s)) return 'fa-database'
  return 'fa-gear'
}

function recentIcon(r) {
  if (/批量|套用|batch/.test(r.task_id || '') || /批量/.test(r.name || '')) return 'fa-layer-group'
  if (/体检|策略|shield/.test(r.name || '')) return 'fa-shield-halved'
  if (/导出|export/.test(r.name || '')) return 'fa-file-arrow-down'
  if (/清理|cache|log/.test(r.name || '')) return 'fa-broom'
  return 'fa-bolt'
}
function recentTone(st) {
  return st === 'Completed' ? 'ok' : st === 'Failed' ? 'bad' : st === 'Running' ? 'running' : 'mute'
}
function failureReason(f) { return f.reason || '写入失败' }

async function loadConfig() {
  try {
    const d = await api.get('/api/tasks/config')
    if (d && d.status === 'success') notify.value = !!d.enable_notify
  } catch (e) { /* 忽略 */ }
}

async function toggleNotify(val) {
  notify.value = val
  try {
    const d = await api.post('/api/tasks/config', { enable_notify: val })
    if (!d || d.status !== 'success') throw new Error((d && d.message) || '设置失败')
    ui.toast(val ? '任务通知已开启' : '任务通知已关闭', 'success')
  } catch (e) {
    notify.value = !val
    ui.toast('设置失败', 'error')
  }
}

async function loadTasks(manual = false) {
  if (manual) refreshing.value = true
  try {
    const d = await api.get('/api/tasks/overview')
    if (d && d.status === 'success') {
      overview.value = Object.assign({ running: [], failures: [], recent: [], groups: [], counts: {} }, d.data || {})
      error.value = ''
      const hasRunning = running.value.length > 0
      if (hasRunning && !pollTimer) {
        pollTimer = setInterval(() => { if (!document.hidden) loadTasks(false) }, 2500)
      } else if (!hasRunning && pollTimer) {
        clearInterval(pollTimer)
        pollTimer = null
      }
    } else {
      error.value = (d && d.message) || '获取任务失败'
    }
  } catch (e) {
    error.value = (e && e.message) || '网络请求超时，请检查后端服务'
  } finally {
    loading.value = false
    if (manual) setTimeout(() => { refreshing.value = false }, 500)
  }
}

async function startTask(id) {
  try {
    const d = await api.post(`/api/tasks/${encodeURIComponent(id)}/start`)
    if (d && d.status === 'success') { ui.toast('任务已开始执行', 'success'); loadTasks() } else ui.toast((d && d.message) || '启动失败', 'error')
  } catch (e) { ui.toast('网络错误', 'error') }
}

async function stopTask(id) {
  if (!window.confirm('⚠️ 警告：强制终止运行中的任务可能导致数据未完全同步。确定要中断吗？')) return
  try {
    const d = await api.post(`/api/tasks/${encodeURIComponent(id)}/stop`)
    if (d && d.status === 'success') { ui.toast('已发送终止指令', 'success'); loadTasks() } else ui.toast((d && d.message) || '终止失败', 'error')
  } catch (e) { ui.toast('网络错误', 'error') }
}

async function renameTask(originalName, currentName) {
  const newName = window.prompt(`给任务 "${originalName}" 设置易读的中文别名：\n(如果留空并保存，将恢复为系统默认英文名)`, currentName === originalName ? '' : currentName)
  if (newName === null) return
  try {
    const d = await api.post('/api/tasks/translate', { original_name: originalName, translated_name: newName.trim() })
    if (d && d.status === 'success') loadTasks()
    else ui.toast((d && d.message) || '保存失败', 'error')
  } catch (e) { ui.toast('网络请求失败', 'error') }
}

async function retryBatchUids(uids, payload, jobId) {
  const clean = (uids || []).filter(Boolean)
  if (!clean.length) return
  try {
    const d = await api.post('/api/manage/users/batch', {
      action: payload.action || 'apply_template',
      value: payload.value || '',
      copy_library: payload.copy_library !== false,
      copy_policy: payload.copy_policy !== false,
      copy_parental: payload.copy_parental !== false,
      user_ids: clean,
      which: payload.which,
      category: payload.category || '',
      scope: payload.category || ''
    })
    if (!d || d.status !== 'success') { ui.toast((d && d.message) || '重试失败', 'error'); return }
    ui.toast('已提交重试', 'success')
    loadTasks()
    if (d.job_id) startJobPoll(d.job_id)
  } catch (e) { ui.toast('网络错误', 'error') }
  return jobId
}

function retryFailure(f) {
  if (f.kind === 'batch') retryBatchUids([f.uid], f.payload || {}, f.job_id)
  else startTask(f.emby_id)
}

async function retryAll() {
  const list = failures.value
  if (!list.length) return
  const batch = list.filter((f) => f.kind === 'batch')
  const emby = list.filter((f) => f.kind === 'emby')
  if (batch.length) await retryBatchUids(batch.map((f) => f.uid), batch[0].payload || {}, batch[0].job_id)
  for (const f of emby) {
    try { await api.post(`/api/tasks/${encodeURIComponent(f.emby_id)}/start`) } catch (e) { /* 单个失败不阻塞 */ }
  }
  ui.toast('已提交重试', 'success')
  setTimeout(() => loadTasks(), 600)
}

function startJobPoll(jobId) {
  if (!jobId || jobTimer) return
  jobTimer = setInterval(async () => {
    if (document.hidden) return
    try {
      const j = await api.get('/api/manage/users/batch_progress', { params: { job_id: jobId } })
      if (!j || j.status !== 'success' || (j.data && j.data.state !== 'running')) {
        clearInterval(jobTimer); jobTimer = null; loadTasks()
      }
    } catch (e) {
      clearInterval(jobTimer); jobTimer = null
    }
  }, 1500)
}

function scrollToFailures() {
  const el = document.getElementById('pv-fail-panel')
  if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

onMounted(() => { loadConfig(); loadTasks() })
onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer)
  if (jobTimer) clearInterval(jobTimer)
})
</script>

<template>
  <div class="tasks-page">
    <PageHero title="任务中心" :subtitle="subText" eyebrow="TASKS">
      <template #actions>
        <button type="button" class="switch-wrap" :title="'开启/关闭全局任务状态推送'" @click="toggleNotify(!notify)">
          <span>任务通知</span>
          <span class="switch" :class="{ on: notify }"><i /></span>
        </button>
        <button v-if="running.length" type="button" class="ep-btn ep-btn--sm runbtn" @click="dropdownOpen = !dropdownOpen">
          <span class="beat" />{{ running.length }} 项运行中
          <i class="fa-solid fa-chevron-down" :class="{ rot: dropdownOpen }" />
        </button>
        <button type="button" class="ep-btn ep-btn--sm" :disabled="refreshing" @click="loadTasks(true)">
          <i class="fa-solid fa-rotate" :class="{ 'fa-spin': refreshing }" /> 刷新状态
        </button>
        <router-link to="/users" class="ep-btn ep-btn--sm ep-btn--primary"><i class="fa-solid fa-plus" /> 新建任务</router-link>
      </template>
    </PageHero>

    <div v-if="dropdownOpen && running.length" class="run-panel ep-card">
      <div class="rp-head">
        <span><i class="fa-solid fa-gear fa-spin" /> 当前执行中</span>
        <span class="rp-cnt">{{ running.length }}</span>
        <button type="button" class="rp-x" aria-label="关闭" @click="dropdownOpen = false"><i class="fa-solid fa-xmark" /></button>
      </div>
      <div class="rp-list">
        <div v-for="t in running" :key="t.id || t.Id || t.name" class="rp-item">
          <div class="rp-line">
            <b>{{ t.name || '任务' }}</b>
            <button v-if="t.kind === 'emby'" type="button" class="mini-stop" @click="stopTask(t.Id)"><i class="fa-solid fa-stop" /> 强止</button>
            <span v-else class="batch-tag">批量任务</span>
          </div>
          <div class="rp-desc">{{ t.desc || (t.kind === 'batch' ? `已完成 ${t.done || 0}/${t.total || 0}` : '正在后台运转中…') }}</div>
          <div class="bar"><i :style="{ width: Math.max(0, Math.min(100, Number(t.pct || 0))) + '%' }" /></div>
        </div>
      </div>
    </div>

    <div v-if="loading" class="ep-card state"><i class="fa-solid fa-circle-notch fa-spin" /><span>正在同步服务器任务矩阵…</span></div>

    <template v-else>
      <!-- 运行中卡片 -->
      <section v-if="running.length" class="run-cards">
        <article v-for="r in running" :key="r.id || r.name" class="ep-card run-card">
          <div class="rc-main">
            <div class="rc-eyebrow"><span class="dot" />RUNNING · {{ r.kind === 'batch' ? '批量任务' : '计划任务' }}</div>
            <div class="rc-title">
              {{ r.name || (r.kind === 'batch' ? '批量任务' : '计划任务') }}
              <span v-if="r.kind === 'batch' && r.scope">→ {{ r.scope }} {{ Number(r.total || 0) }} 位用户</span>
            </div>
            <div class="bar amber"><i :style="{ width: Math.max(0, Math.min(100, Number(r.pct || 0))) + '%' }" /></div>
            <div class="rc-nums">
              <template v-if="r.kind === 'batch'">
                <span class="big">{{ Number(r.done || 0) }}</span>
                <span class="of">/ {{ Number(r.total || 0) }} 已完成</span>
                <span class="pct">{{ Number(r.pct || 0).toFixed(1) }}%</span>
              </template>
              <template v-else>
                <span class="big">{{ Number(r.pct || 0).toFixed(0) }}%</span>
                <span class="of">已完成 · 已运行 {{ fmtDur(r.elapsed) }}</span>
                <span class="pct">{{ r.category || '任务' }}</span>
              </template>
            </div>
            <div class="rc-actions">
              <template v-if="r.kind === 'batch'">
                <button type="button" class="ep-btn ep-btn--sm" disabled title="批量任务暂不支持中途暂停"><i class="fa-solid fa-pause" /> 暂停</button>
                <button v-if="Number(r.failed || 0) > 0" type="button" class="ep-btn ep-btn--sm" @click="scrollToFailures">
                  <i class="fa-solid fa-triangle-exclamation" /> 查看 {{ Number(r.failed || 0) }} 项失败
                </button>
                <span v-else class="tag-ok"><i class="fa-solid fa-circle" /> 暂无失败</span>
              </template>
              <template v-else>
                <button type="button" class="ep-btn ep-btn--sm danger-ghost" @click="stopTask(r.id)"><i class="fa-solid fa-stop" /> 强制终止</button>
                <span class="tag-run"><i class="fa-solid fa-circle" /> 运转中</span>
              </template>
            </div>
          </div>
          <div class="rc-stats">
            <template v-if="r.kind === 'batch'">
              <div><span>成功</span><b>{{ Number(r.ok || 0) }}<small>人</small></b></div>
              <div><span>失败</span><b class="bad">{{ Number(r.failed || 0) }}<small>人</small></b></div>
              <div><span>处理速率</span><b>{{ Number(r.rate || 0).toFixed(1) }}<small>人/秒</small></b></div>
              <div><span>预计剩余</span><b>{{ Number(r.eta || 0) }}<small>秒</small></b></div>
            </template>
            <template v-else>
              <div><span>当前进度</span><b>{{ Number(r.pct || 0).toFixed(1) }}<small>%</small></b></div>
              <div><span>已运行</span><b class="sm">{{ fmtDur(r.elapsed) }}</b></div>
              <div><span>开始时间</span><b class="sm">{{ String(r.started || '').slice(11, 16) || '—' }}</b></div>
              <div><span>类型</span><b class="sm">{{ r.category || '计划任务' }}</b></div>
            </template>
          </div>
        </article>
      </section>

      <div class="two-col">
        <section id="pv-fail-panel" class="ep-card panel2">
          <div class="panel-h">
            <div>
              <div class="panel-t">失败明细 <span class="cnt">{{ failures.length }} 项</span></div>
              <div class="panel-sub">{{ failures.length ? '只读展示 · 可逐项重试' : '当前没有失败记录' }}</div>
            </div>
            <button type="button" class="ep-btn ep-btn--sm" :disabled="!failures.length" @click="retryAll">
              <i class="fa-solid fa-rotate" /> 全部重试
            </button>
          </div>
          <div v-if="!failures.length" class="empty-row">
            <i class="fa-solid fa-circle-check" /><span>没有需要处理的失败记录</span>
          </div>
          <div v-else class="f-list">
            <div v-for="(f, i) in failures" :key="i" class="f-row">
              <span class="ava">{{ String(f.short || '?').slice(0, 1) }}</span>
              <div class="grow">
                <div class="nm">{{ f.short || '未知用户' }} <em>{{ f.kind === 'batch' ? '批量任务' : '计划任务' }}</em></div>
                <div class="rs"><i class="fa-solid fa-triangle-exclamation" />{{ failureReason(f) }}</div>
              </div>
              <span class="tm">{{ f.at || '' }}</span>
              <button type="button" class="ep-btn ep-btn--sm" @click="retryFailure(f)">重试</button>
            </div>
          </div>
          <div class="fail-note">
            <i class="fa-solid fa-circle-info" />
            <span>重试只重写该用户对应实例的权限，基于服务器最新策略合并，不会覆盖期间的其他修改。</span>
          </div>
        </section>

        <section class="ep-card panel2">
          <div class="panel-h">
            <div>
              <div class="panel-t">最近任务</div>
              <div class="panel-sub">按开始时间排序 · 保留 30 天</div>
            </div>
          </div>
          <div v-if="!recent.length" class="empty-row"><i class="fa-solid fa-clock-rotate-left" /><span>暂无任务记录</span></div>
          <div v-else class="r-list">
            <div v-for="(r, i) in recent" :key="i" class="r-row">
              <span class="r-ic" :class="recentTone(r.status)"><i class="fa-solid" :class="recentIcon(r)" /></span>
              <div class="grow">
                <div class="r-t">{{ r.name || '任务' }}</div>
                <div class="r-s">{{ r.status_label || r.status || '' }}<template v-if="r.detail"> · {{ r.detail }}</template></div>
              </div>
              <span class="r-time">{{ r.time || '' }}</span>
            </div>
          </div>
        </section>
      </div>

      <!-- 计划任务分组 -->
      <div v-if="error && !groups.length" class="ep-card state error"><i class="fa-solid fa-triangle-exclamation" /><span>{{ error }}</span></div>
      <div v-else-if="!groups.length" class="ep-card state"><i class="fa-solid fa-ghost" /><span>暂无任务数据</span></div>
      <section v-for="g in groups" :key="g.title" class="tv3-sec">
        <div class="tv3-head">
          <h2>{{ g.title }}</h2>
          <span class="tv3-count">{{ g.tasks.length }}</span>
        </div>
        <div class="tv3-cards">
          <article v-for="t in g.tasks" :key="t.Id" class="ep-card tv3-card">
            <div class="tv3-card-head">
              <div class="tv3-card-name">
                <span class="tv3-ico"><i class="fa-solid" :class="taskIcon(t, g.title)" /></span>
                <b :title="t.Name">{{ t.Name }}</b>
                <button type="button" class="tv3-pen" title="设置中文别名" @click="renameTask(t.OriginalName, t.Name)"><i class="fa-solid fa-pen" /></button>
              </div>
              <span class="pill" :class="'p-' + (t.State === 'Running' ? 'run' : statusOf(t).key)">
                {{ t.State === 'Running' ? `运转中 ${Number(t.CurrentProgressPercentage || 0).toFixed(1)}%` : statusOf(t).text }}
              </span>
            </div>
            <p class="tv3-desc">{{ t.Description || '该任务暂无描述说明。' }}</p>
            <div class="tv3-foot">
              <span class="tv3-last"><i class="fa-regular fa-clock" /> 上次执行 · {{ fmtLast(t) }}</span>
              <button v-if="t.State === 'Running'" type="button" class="ep-btn ep-btn--sm danger-ghost" @click="stopTask(t.Id)"><i class="fa-solid fa-stop" /> 强制终止</button>
              <button v-else type="button" class="ep-btn ep-btn--sm ep-btn--primary" @click="startTask(t.Id)"><i class="fa-solid fa-play" /> 立即执行</button>
            </div>
          </article>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.tasks-page { display: flex; flex-direction: column; gap: 14px; color: var(--j-ink); }
.switch-wrap { display: inline-flex; align-items: center; gap: 8px; font-size: 12px; color: rgba(255, 255, 255, .86); background: rgba(255, 255, 255, .12); border: 1px solid rgba(255, 255, 255, .2); padding: 4px 10px; height: 32px; border-radius: 999px; }
.switch { position: relative; width: 34px; height: 18px; border-radius: 999px; background: rgba(255, 255, 255, .28); transition: .25s; }
.switch i { position: absolute; left: 2px; top: 2px; width: 14px; height: 14px; border-radius: 50%; background: #fff; transition: .25s; }
.switch.on { background: #8ed3a6; }
.switch.on i { transform: translateX(16px); }
.runbtn { gap: 6px; }
.runbtn .rot { transform: rotate(180deg); }
.beat { width: 7px; height: 7px; border-radius: 50%; background: #ffd27a; animation: beat 1.2s infinite; }
@keyframes beat { 0%, 100% { opacity: 1; } 50% { opacity: .3; } }
.run-panel { padding: 12px; margin-bottom: 12px; }
.rp-head { display: flex; align-items: center; gap: 8px; font-size: 13px; font-weight: 700; margin-bottom: 10px; }
.rp-head .rp-cnt { margin-left: auto; font-size: 11px; padding: 1px 7px; border-radius: 6px; background: var(--j-card-3); color: var(--j-ink-3); }
.rp-x { border: 0; background: var(--j-card-3); color: var(--j-ink-3); width: 24px; height: 24px; border-radius: 50%; }
.rp-list { display: flex; flex-direction: column; gap: 8px; max-height: 50vh; overflow-y: auto; }
.rp-item { padding: 10px 12px; border: 1px solid var(--j-line-soft); border-radius: 14px; background: var(--j-card-2); }
.rp-line { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.rp-line b { font-size: 12.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.rp-desc { font-size: 11px; color: var(--j-ink-3); margin: 4px 0 6px; }
.mini-stop { border: 1px solid var(--j-danger-line); background: var(--j-danger-soft); color: var(--j-danger); font-size: 10.5px; padding: 2px 7px; border-radius: 7px; font-weight: 700; }
.batch-tag { font-size: 10px; font-weight: 700; color: var(--j-warn); }
.bar { height: 6px; border-radius: 99px; background: var(--j-card-3); overflow: hidden; }
.bar i { display: block; height: 100%; border-radius: 99px; background: linear-gradient(90deg, var(--j-leaf), var(--j-leaf-deep)); transition: width .5s; }
.bar.amber i { background: linear-gradient(90deg, #e8c37a, var(--j-amber)); }
.state { display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 30px 16px; font-size: 12.5px; color: var(--j-ink-3); }
.state i { font-size: 20px; color: var(--j-leaf); }
.state.error i { color: var(--j-danger); }
.run-cards { display: flex; flex-direction: column; gap: 12px; }
.run-card { display: flex; gap: 18px; flex-wrap: wrap; padding: 16px 18px; }
.rc-main { flex: 1 1 320px; min-width: 0; }
.rc-eyebrow { display: flex; align-items: center; gap: 6px; font-size: 10px; letter-spacing: .15em; font-weight: 700; color: var(--j-ink-3); }
.rc-eyebrow .dot { width: 6px; height: 6px; border-radius: 50%; background: var(--j-amber); }
.rc-title { margin: 6px 0 10px; font-size: 16px; font-weight: 800; }
.rc-title span { font-size: 12px; font-weight: 600; color: var(--j-ink-3); margin-left: 6px; }
.rc-nums { display: flex; align-items: baseline; gap: 6px; margin: 8px 0; }
.rc-nums .big { font-size: 22px; font-weight: 800; font-variant-numeric: tabular-nums; }
.rc-nums .of { font-size: 12px; color: var(--j-ink-3); }
.rc-nums .pct { margin-left: auto; font-size: 12px; font-weight: 700; color: var(--j-leaf-deep); }
.rc-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 4px; }
.tag-ok, .tag-run { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; font-weight: 700; color: var(--j-ok); }
.tag-run { color: var(--j-leaf-deep); }
.tag-ok i, .tag-run i { font-size: 6px; }
.rc-stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; flex: 1 1 300px; }
.rc-stats div { background: var(--j-card-2); border: 1px solid var(--j-line-soft); border-radius: 12px; padding: 8px 10px; display: flex; flex-direction: column; gap: 3px; }
.rc-stats span { font-size: 10.5px; color: var(--j-ink-3); }
.rc-stats b { font-size: 16px; font-weight: 800; font-variant-numeric: tabular-nums; }
.rc-stats b.sm { font-size: 12px; }
.rc-stats b.bad { color: var(--j-danger); }
.rc-stats small { font-size: 9.5px; font-weight: 600; color: var(--j-ink-4); margin-left: 2px; }
.two-col { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.panel2 { padding: 14px 16px; display: flex; flex-direction: column; }
.panel-h { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; margin-bottom: 10px; }
.panel-t { font-size: 14px; font-weight: 800; }
.panel-t .cnt { font-size: 11px; font-weight: 600; color: var(--j-ink-3); margin-left: 4px; }
.panel-sub { font-size: 11px; color: var(--j-ink-3); margin-top: 2px; }
.empty-row { display: flex; align-items: center; justify-content: center; gap: 6px; padding: 22px 8px; font-size: 12px; color: var(--j-ink-3); }
.empty-row i { color: var(--j-ink-5); }
.f-list, .r-list { display: flex; flex-direction: column; }
.f-row { display: flex; align-items: center; gap: 10px; padding: 9px 0; border-top: 1px solid var(--j-line-soft); }
.ava { width: 30px; height: 30px; border-radius: 10px; background: var(--j-leaf-soft); color: var(--j-leaf-deep); font-size: 12px; font-weight: 800; display: inline-flex; align-items: center; justify-content: center; flex: 0 0 auto; }
.grow { flex: 1 1 auto; min-width: 0; }
.f-row .nm { font-size: 12.5px; font-weight: 700; display: flex; align-items: center; gap: 6px; }
.f-row .nm em { font-style: normal; font-size: 10px; font-weight: 700; padding: 1px 5px; border-radius: 5px; background: var(--j-card-3); color: var(--j-ink-3); }
.f-row .rs { font-size: 11px; color: var(--j-danger); display: flex; align-items: center; gap: 5px; margin-top: 2px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.f-row .tm { font-size: 10.5px; color: var(--j-ink-4); flex: 0 0 auto; }
.fail-note { display: flex; gap: 7px; margin-top: 10px; padding: 8px 10px; border-radius: 10px; background: var(--j-card-2); font-size: 11px; color: var(--j-ink-3); line-height: 1.6; }
.fail-note i { margin-top: 2px; color: var(--j-ink-4); }
.r-row { display: flex; align-items: center; gap: 10px; padding: 9px 0; border-top: 1px solid var(--j-line-soft); }
.r-ic { width: 30px; height: 30px; border-radius: 10px; display: inline-flex; align-items: center; justify-content: center; flex: 0 0 auto; font-size: 12px; background: var(--j-card-3); color: var(--j-ink-3); }
.r-ic.ok { background: var(--j-ok-soft); color: var(--j-ok); }
.r-ic.bad { background: var(--j-danger-soft); color: var(--j-danger); }
.r-ic.running { background: var(--j-warn-soft); color: var(--j-warn); }
.r-t { font-size: 12.5px; font-weight: 700; }
.r-s { font-size: 11px; color: var(--j-ink-3); margin-top: 2px; }
.r-time { font-size: 10.5px; color: var(--j-ink-4); flex: 0 0 auto; }
.tv3-sec { margin-top: 4px; }
.tv3-head { display: flex; align-items: center; gap: 8px; margin: 0 2px 10px; }
.tv3-head h2 { margin: 0; font-size: 15px; font-weight: 800; }
.tv3-count { font-size: 10.5px; font-weight: 700; padding: 1px 7px; border-radius: 999px; background: var(--j-card-3); color: var(--j-ink-3); }
.tv3-cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 12px; }
.tv3-card { padding: 14px 16px; display: flex; flex-direction: column; }
.tv3-card-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
.tv3-card-name { display: flex; align-items: center; gap: 8px; min-width: 0; }
.tv3-ico { width: 30px; height: 30px; border-radius: 9px; background: var(--j-leaf-soft); color: var(--j-leaf-deep); display: inline-flex; align-items: center; justify-content: center; flex: 0 0 auto; font-size: 12px; }
.tv3-card-name b { font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tv3-pen { border: 0; background: transparent; color: var(--j-ink-4); font-size: 11px; }
.tv3-desc { margin: 9px 0 12px; font-size: 11.5px; line-height: 1.6; color: var(--j-ink-3); min-height: 34px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.tv3-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: auto; }
.tv3-last { font-size: 10.5px; color: var(--j-ink-4); display: inline-flex; align-items: center; gap: 4px; }
.pill { font-size: 10.5px; font-weight: 700; padding: 2px 8px; border-radius: 999px; background: var(--j-card-3); color: var(--j-ink-3); flex: 0 0 auto; }
.pill.p-ok { background: var(--j-ok-soft); color: var(--j-ok); }
.pill.p-bad { background: var(--j-danger-soft); color: var(--j-danger); }
.pill.p-run, .pill.p-warn { background: var(--j-warn-soft); color: var(--j-warn); }
.danger-ghost { color: var(--j-danger); border-color: var(--j-danger-line); }
@media (max-width: 900px) {
  .two-col { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 560px) {
  .rc-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .run-card { padding: 14px; }
}
</style>
