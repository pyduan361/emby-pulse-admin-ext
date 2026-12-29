<script setup>
/**
 * 映迹工坊（管理端）：/api/stats/poster_data?user_id=&period=、/api/users
 * 生成用户专属观影海报（全量/年度/本月/本周），8 套主题配色、封面透视背景、html2canvas 导出 PNG。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import { api } from '../api/client'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()

const users = ref([])
const userId = ref('all')
const userName = ref('Emby Server')
const period = ref('month')
const loading = ref(true)
const saving = ref(false)

const data = ref({ plays: 0, hours: 0, server_plays: 0, top_list: [], mood_data: null })

const THEMES = [
  { key: 'black', name: '黑金', bg: 'linear-gradient(160deg, #1a1a1a 0%, #111 100%)', text: '#fff', hl: '#eab308' },
  { key: 'cyber', name: '赛博', bg: 'linear-gradient(160deg, #2e1065 0%, #1e1b4b 100%)', text: '#fff', hl: '#c084fc' },
  { key: 'deep', name: '深海', bg: 'linear-gradient(160deg, #0f172a 0%, #082f49 100%)', text: '#fff', hl: '#38bdf8' },
  { key: 'aurora', name: '极光', bg: 'linear-gradient(160deg, #064e3b 0%, #022c22 100%)', text: '#fff', hl: '#34d399' },
  { key: 'lava', name: '熔岩', bg: 'linear-gradient(160deg, #7f1d1d 0%, #450a0a 100%)', text: '#fff', hl: '#f87171' },
  { key: 'sunset', name: '落日', bg: 'linear-gradient(135deg, #c2410c 0%, #7c2d12 100%)', text: '#fff', hl: '#fdba74' },
  { key: 'cement', name: '水泥', bg: 'linear-gradient(160deg, #525252 0%, #3f3f46 100%)', text: '#fff', hl: '#e5e7eb' },
  { key: 'white', name: '纯白', bg: '#ffffff', text: '#333', hl: '#3b82f6' }
]
const theme = reactive({ ...THEMES[0] })
const coverBg = ref(false)

const GENRE_ICONS = { 剧情: '🎬', 喜剧: '😂', 动作: '⚔️', 科幻: '🛸', 悬疑: '🕵️‍♂️', 爱情: '❤️', 动画: '🦄', 恐怖: '👻', 纪录: '🌍' }

const periodLabel = computed(() => {
  const now = new Date()
  const y = now.getFullYear()
  const m = now.getMonth() + 1
  if (period.value === 'year') return `${y} 年度观影报告`
  if (period.value === 'month') return `${y}年${m}月 观影报告`
  if (period.value === 'week') {
    const day = now.getDay() || 7
    const start = new Date(now); start.setDate(now.getDate() - day + 1)
    const end = new Date(now); end.setDate(now.getDate() + 6)
    const fmt = (d) => `${d.getMonth() + 1}月${d.getDate()}日`
    return `${fmt(start)} - ${fmt(end)} 观影周报`
  }
  return '历史全量 观影报告'
})

const topList = computed(() => data.value.top_list || [])
const top3 = computed(() => topList.value.slice(0, 3))
const rest = computed(() => topList.value.slice(3, 10))
const hasData = computed(() => (data.value.plays || 0) > 0)

const mood = computed(() => data.value.mood_data || {})
const moodGenres = computed(() => (Array.isArray(mood.value.genres) ? mood.value.genres : []))

// 主题派生样式
const posterStyle = computed(() => ({ background: theme.bg, color: theme.text }))
const isLight = computed(() => theme.text === '#333')
const pillStyle = computed(() => isLight.value
  ? { background: '#e5e7eb', color: '#1f2937' }
  : { background: 'rgba(255,255,255,0.15)', color: '#fff' })
const cardStyle = computed(() => isLight.value
  ? { background: 'rgba(0,0,0,0.03)' }
  : { background: 'rgba(255,255,255,0.08)' })
const footerStyle = computed(() => ({ color: isLight.value ? 'rgba(0,0,0,0.3)' : 'rgba(255,255,255,0.4)' }))
const overlayStyle = computed(() => ({ background: isLight.value ? 'transparent' : 'linear-gradient(to bottom, rgba(0,0,0,0.1), rgba(0,0,0,0.5))' }))

function imgUrl(id) { return `/api/proxy/smart_image?item_id=${encodeURIComponent(id)}&type=Primary` }
function hoursOf(item) { return Math.round((item.Duration || 0) / 3600) }

function pickTheme(t) {
  Object.assign(theme, t)
  coverBg.value = false
}

async function loadUsers() {
  try {
    const d = await api.get('/api/users')
    if (d && d.status === 'success' && Array.isArray(d.data)) {
      users.value = d.data.map((u) => ({ id: u.UserId, name: u.UserName }))
    }
  } catch (e) { /* 忽略 */ }
}

async function loadData() {
  loading.value = true
  try {
    const d = await api.get('/api/stats/poster_data', { params: { user_id: userId.value, period: period.value } })
    data.value = Object.assign({ plays: 0, hours: 0, server_plays: 0, top_list: [], mood_data: null }, (d && d.data) || {})
  } catch (e) {
    ui.toast('海报数据加载失败', 'error')
  } finally {
    loading.value = false
  }
}

function changeUser() {
  const u = users.value.find((x) => String(x.id) === String(userId.value))
  userName.value = userId.value === 'all' ? 'Emby Server' : (u ? u.name : 'User')
  loadData()
}
function setPeriod(p) {
  if (period.value === p) return
  period.value = p
  loadData()
}

async function ensureHtml2Canvas() {
  if (window.html2canvas) return true
  await new Promise((resolve) => {
    const s = document.createElement('script')
    s.src = '/static/vendor/html2canvas.min.js'
    s.onload = () => resolve(true)
    s.onerror = () => resolve(false)
    document.head.appendChild(s)
  })
  return !!window.html2canvas
}

async function savePoster() {
  if (saving.value) return
  saving.value = true
  const target = document.getElementById('capture-target')
  try {
    const ok = await ensureHtml2Canvas()
    if (!ok) throw new Error('no html2canvas')
    await new Promise((r) => setTimeout(r, 150))
    const canvas = await window.html2canvas(target, {
      scale: 2, useCORS: true, backgroundColor: null, scrollY: 0, scrollX: 0
    })
    const link = document.createElement('a')
    link.download = `茉莉Emby_${userName.value}_${period.value}.png`
    link.href = canvas.toDataURL()
    link.click()
    ui.toast('海报已生成', 'success')
  } catch (e) {
    ui.toast('生成海报失败，请重试', 'error')
  } finally {
    saving.value = false
  }
}

onMounted(async () => {
  await loadUsers()
  loadData()
})
</script>

<template>
  <div class="report-page">
    <PageHero title="映迹工坊" subtitle="智能生成用户专属的月度/年度观影海报" eyebrow="POSTER STUDIO">
      <template #actions>
        <select v-model="userId" class="ep-input u-sel" aria-label="数据来源对象" @change="changeUser">
          <option value="all">全服概览 (All Users)</option>
          <option v-for="u in users" :key="u.id" :value="String(u.id)">{{ u.name }}</option>
        </select>
        <button type="button" class="ep-btn ep-btn--sm ep-btn--primary" :disabled="saving || loading" @click="savePoster">
          <i class="fa-solid" :class="saving ? 'fa-circle-notch fa-spin' : 'fa-download'" /> {{ saving ? '正在合成高清海报…' : '保存并下载海报' }}
        </button>
      </template>
    </PageHero>

    <div class="layout">
      <!-- 海报预览 -->
      <div class="stage">
        <div class="scale-wrap">
          <div id="capture-target" class="poster" :style="posterStyle">
            <div v-if="coverBg && top3[0]" class="poster-bg" :style="{ backgroundImage: `url('${imgUrl(top3[0].ItemId)}')` }" />
            <div class="poster-overlay" :style="overlayStyle" />

            <div class="p-inner">
              <div class="p-head">
                <div class="p-avatar" :class="{ all: userId === 'all' }">
                  <img v-if="userId !== 'all'" :src="`/api/proxy/user_image/${userId}`" alt="">
                  <i v-else class="fa-solid fa-server" />
                </div>
                <div class="p-user">{{ userName }}</div>
                <div class="p-period">{{ periodLabel }}</div>
              </div>

              <div class="p-kpis" :style="cardStyle">
                <div class="p-kpi">
                  <div class="p-kpi-val">{{ data.plays || 0 }}</div>
                  <div class="p-kpi-lb">播放次数</div>
                </div>
                <div class="p-kpi">
                  <div class="p-kpi-val" :style="{ color: theme.hl }">{{ data.hours || 0 }}</div>
                  <div class="p-kpi-lb">专注时长 (H)</div>
                </div>
                <div class="p-kpi">
                  <div class="p-kpi-val">{{ data.server_plays || 0 }}</div>
                  <div class="p-kpi-lb">全服总播</div>
                </div>
              </div>

              <template v-if="hasData">
                <!-- 领奖台 -->
                <div v-if="top3.length" class="p-podium">
                  <div v-for="(it, idx) in [top3[1], top3[0], top3[2]]" :key="idx" class="pod" :class="'pod-' + (idx === 1 ? 1 : idx === 0 ? 2 : 3)">
                    <template v-if="it">
                      <div class="pod-rank" :style="{ color: theme.hl }">{{ idx === 1 ? 1 : idx === 0 ? 2 : 3 }}</div>
                      <div class="pod-poster" :class="{ big: idx === 1 }">
                        <img :src="imgUrl(it.ItemId)" :alt="it.ItemName" crossorigin="anonymous">
                      </div>
                      <div class="pod-name">{{ it.ItemName }}</div>
                      <div class="pod-meta" :style="pillStyle">{{ it.Count }}次<template v-if="hoursOf(it) > 0"> · {{ hoursOf(it) }}h</template></div>
                    </template>
                  </div>
                </div>

                <!-- 4-10 名 -->
                <div v-if="rest.length" class="p-list">
                  <div v-for="(it, i) in rest" :key="i" class="p-row" :style="cardStyle">
                    <span class="p-idx" :style="{ color: theme.hl }">{{ i + 4 }}</span>
                    <img class="p-sm" :src="imgUrl(it.ItemId)" :alt="it.ItemName" crossorigin="anonymous" loading="lazy">
                    <div class="p-row-info">
                      <div class="p-row-name">{{ it.ItemName }}</div>
                      <div class="p-row-meta">{{ it.Count }}次 · {{ hoursOf(it) > 0 ? hoursOf(it) + 'h' : '<1h' }}</div>
                    </div>
                  </div>
                </div>

                <!-- 观影基因 -->
                <div v-if="moodGenres.length" class="p-mood" :style="cardStyle">
                  <div class="p-mood-title"><span :style="{ color: theme.hl }">✦</span> 观影基因重组</div>
                  <div class="p-tags">
                    <span v-for="g in moodGenres" :key="g" class="p-tag" :style="pillStyle">{{ GENRE_ICONS[g] || '🏷️' }} {{ g }}</span>
                  </div>
                  <div class="p-mood-desc">这是一个独一无二的影视灵魂宇宙。</div>
                </div>

                <div v-if="mood.binge_day && userId !== 'all'" class="p-mood" :style="cardStyle">
                  <div class="p-mood-title"><span :style="{ color: theme.hl }">🔥</span> 极度沉迷时刻</div>
                  <div class="p-mood-grid">
                    <div class="p-mood-box" :style="pillStyle">
                      <b>{{ mood.binge_day.date }}</b><small>这一天最疯狂</small>
                    </div>
                    <div class="p-mood-box" :style="pillStyle">
                      <b>{{ mood.binge_day.hours }} H</b><small>一口气看了</small>
                    </div>
                  </div>
                </div>

                <div v-if="mood.late_night && userId !== 'all'" class="p-mood" :style="cardStyle">
                  <div class="p-mood-title"><span :style="{ color: theme.hl }">🌙</span> 深夜刺客出没</div>
                  <div class="p-mood-box wide" :style="pillStyle">
                    <b>凌晨 {{ mood.late_night.time }}</b><small>在看: {{ mood.late_night.name }}</small>
                  </div>
                </div>
              </template>

              <div v-else class="p-empty" :style="pillStyle">该时段暂无记录</div>

              <div class="p-footer" :style="footerStyle">GENERATED BY EMBY PULSE</div>
            </div>
          </div>
        </div>
      </div>

      <!-- 参数构建台 -->
      <aside class="panel">
        <section class="ep-card cfg">
          <h3><i class="fa-solid fa-sliders" /> 参数构建台</h3>
          <label class="ep-label">数据来源对象</label>
          <select v-model="userId" class="ep-input" @change="changeUser">
            <option value="all">全服概览 (All Users)</option>
            <option v-for="u in users" :key="u.id" :value="String(u.id)">{{ u.name }}</option>
          </select>

          <label class="ep-label">分析时间切片</label>
          <div class="ep-seg four">
            <button :class="{ 'is-active': period === 'all' }" @click="setPeriod('all')">全量</button>
            <button :class="{ 'is-active': period === 'year' }" @click="setPeriod('year')">年度</button>
            <button :class="{ 'is-active': period === 'month' }" @click="setPeriod('month')">本月</button>
            <button :class="{ 'is-active': period === 'week' }" @click="setPeriod('week')">本周</button>
          </div>

          <label class="ep-label">海报色彩引擎</label>
          <div class="theme-grid">
            <button
              v-for="t in THEMES"
              :key="t.key"
              type="button"
              class="theme-sw"
              :class="{ on: theme.key === t.key }"
              :title="t.name"
              @click="pickTheme(t)"
            >
              <span class="sw-dot" :style="{ background: t.bg, borderColor: t.hl }" />
              <span>{{ t.name }}</span>
            </button>
          </div>

          <button type="button" class="cover-toggle" :class="{ on: coverBg }" @click="coverBg = !coverBg">
            <i class="fa-solid" :class="coverBg ? 'fa-square-check' : 'fa-square'" />
            叠加年度最佳封面作为透视背景
          </button>

          <button type="button" class="ep-btn ep-btn--primary ep-btn--block save-btn" :disabled="saving || loading" @click="savePoster">
            <i class="fa-solid" :class="saving ? 'fa-circle-notch fa-spin' : 'fa-camera'" /> 立即保存至相册
          </button>
          <p class="tip">保存时自动合成 2 倍高清 PNG，含封面与主题背景。</p>
        </section>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.report-page { display: flex; flex-direction: column; gap: 14px; color: var(--j-ink); }
.u-sel { min-width: 170px; height: 36px; font-size: 12.5px; background: rgba(255, 255, 255, .14); color: #fff; border-color: rgba(255, 255, 255, .25); }
.u-sel option { color: #1c1c1e; }
.layout { display: grid; grid-template-columns: minmax(0, 1fr) 320px; gap: 16px; align-items: start; }
.stage { display: flex; justify-content: center; padding: 16px; border-radius: 22px; background: var(--j-card-2); border: 1px solid var(--j-line-soft); overflow: hidden; }
.scale-wrap { width: 400px; max-width: 100%; }
.poster { position: relative; width: 400px; max-width: 100%; border-radius: 24px; overflow: hidden; box-shadow: 0 20px 50px -20px rgba(0, 0, 0, .45); }
.poster-bg { position: absolute; inset: 0; background-size: cover; background-position: center; filter: blur(40px) brightness(.4); transform: scale(1.3); }
.poster-overlay { position: absolute; inset: 0; }
.p-inner { position: relative; z-index: 1; padding: 26px 22px 20px; display: flex; flex-direction: column; }
.p-head { text-align: center; }
.p-avatar { width: 58px; height: 58px; margin: 0 auto 8px; border-radius: 50%; overflow: hidden; background: rgba(255, 255, 255, .18); display: flex; align-items: center; justify-content: center; font-size: 20px; color: #fff; }
.p-avatar.all { background: linear-gradient(135deg, #1a1a1a, #333); }
.p-avatar img { width: 100%; height: 100%; object-fit: cover; }
.p-user { font-size: 20px; font-weight: 800; letter-spacing: -.2px; }
.p-period { margin-top: 3px; font-size: 11.5px; opacity: .78; }
.p-kpis { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; margin-top: 16px; padding: 14px 8px; border-radius: 16px; text-align: center; }
.p-kpi-val { font-size: 22px; font-weight: 800; line-height: 1.1; font-variant-numeric: tabular-nums; }
.p-kpi-lb { margin-top: 3px; font-size: 9.5px; opacity: .7; letter-spacing: .04em; }
.p-podium { display: flex; align-items: flex-end; justify-content: center; gap: 8px; margin-top: 18px; }
.pod { flex: 0 0 30%; display: flex; flex-direction: column; align-items: center; min-width: 0; }
.pod-rank { font-size: 13px; font-weight: 900; margin-bottom: 4px; }
.pod-poster { width: 100%; aspect-ratio: 2/3; border-radius: 10px; overflow: hidden; background: rgba(255, 255, 255, .12); box-shadow: 0 8px 20px rgba(0, 0, 0, .28); }
.pod-poster.big { transform: scale(1.08); margin-bottom: 6px; }
.pod-poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
.pod-name { margin-top: 8px; font-size: 10.5px; font-weight: 700; text-align: center; line-height: 1.35; overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.pod-meta { margin-top: 5px; font-size: 9px; padding: 2px 7px; border-radius: 999px; white-space: nowrap; }
.p-list { display: flex; flex-direction: column; gap: 6px; margin-top: 16px; }
.p-row { display: flex; align-items: center; gap: 8px; padding: 7px 9px; border-radius: 12px; }
.p-idx { width: 16px; font-size: 12px; font-weight: 900; text-align: center; }
.p-sm { width: 28px; height: 40px; object-fit: cover; border-radius: 5px; background: rgba(255, 255, 255, .12); flex: 0 0 auto; }
.p-row-info { min-width: 0; flex: 1 1 auto; }
.p-row-name { font-size: 11.5px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.p-row-meta { font-size: 9.5px; opacity: .7; margin-top: 1px; }
.p-mood { margin-top: 12px; padding: 12px; border-radius: 14px; }
.p-mood-title { font-size: 11.5px; font-weight: 800; display: flex; align-items: center; gap: 5px; }
.p-tags { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 9px; }
.p-tag { font-size: 10px; padding: 3px 8px; border-radius: 999px; }
.p-mood-desc { margin-top: 8px; font-size: 9.5px; opacity: .6; }
.p-mood-grid { display: flex; gap: 8px; margin-top: 9px; }
.p-mood-box { flex: 1; display: flex; flex-direction: column; align-items: center; gap: 2px; padding: 8px 6px; border-radius: 10px; }
.p-mood-box.wide { margin-top: 9px; align-items: flex-start; }
.p-mood-box b { font-size: 12px; font-weight: 800; }
.p-mood-box small { font-size: 9px; opacity: .7; }
.p-empty { margin-top: 22px; padding: 26px 12px; border-radius: 14px; text-align: center; font-size: 12px; opacity: .8; }
.p-footer { margin-top: 20px; text-align: center; font-size: 8.5px; letter-spacing: .22em; }
.panel { position: sticky; top: 12px; }
.cfg { padding: 16px; }
.cfg h3 { margin: 0 0 10px; font-size: 14px; font-weight: 800; display: flex; align-items: center; gap: 7px; }
.cfg h3 i { font-size: 12px; color: var(--j-leaf); }
.ep-label { display: block; margin: 12px 2px 6px; font-size: 11px; font-weight: 700; color: var(--j-ink-3); }
.ep-seg.four { display: grid; grid-template-columns: repeat(4, 1fr); }
.ep-seg.four button { padding: 0 6px; font-size: 12px; }
.theme-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; }
.theme-sw { display: flex; flex-direction: column; align-items: center; gap: 4px; padding: 7px 2px; border-radius: 10px; border: 1px solid var(--j-line); background: var(--j-card-2); font-size: 10.5px; color: var(--j-ink-2); }
.theme-sw.on { border-color: var(--j-leaf-deep); background: var(--j-leaf-soft); color: var(--j-leaf-deep); font-weight: 700; }
.sw-dot { width: 22px; height: 22px; border-radius: 50%; border: 2px solid transparent; }
.cover-toggle { display: flex; align-items: center; gap: 7px; margin: 14px 0 12px; padding: 0; border: 0; background: transparent; font-size: 12px; color: var(--j-ink-2); text-align: left; }
.cover-toggle i { font-size: 15px; color: var(--j-ink-4); }
.cover-toggle.on i { color: var(--j-leaf-deep); }
.save-btn { margin-top: 4px; }
.tip { margin: 9px 0 0; font-size: 10.5px; line-height: 1.55; color: var(--j-ink-3); }
@media (max-width: 960px) {
  .layout { grid-template-columns: minmax(0, 1fr); }
  .panel { position: static; }
}
@media (max-width: 440px) {
  .stage { padding: 10px; }
  .p-inner { padding: 22px 16px 16px; }
  .p-user { font-size: 18px; }
  .p-kpi-val { font-size: 19px; }
}
</style>
