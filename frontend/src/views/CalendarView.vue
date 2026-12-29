<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import { useAuthStore } from '../stores/auth'
import { useUiStore } from '../stores/ui'
import { fetchCalendar, saveCalendarTtl } from '../api/pages'
import { pad2, tmdbPoster } from '../utils/format'

const auth = useAuthStore()
const ui = useUiStore()

const loading = ref(true)
const error = ref('')
const days = ref([])
const dateRange = ref('')
const offset = ref(0)
const ttl = ref(3600)
const serverId = ref('')
const embyUrl = ref('')
const refreshing = ref(false)
const activeDay = ref(0)
const detail = ref(null)

const STATUS = {
  ready: { text: '已入库', cls: 'ok' },
  missing: { text: '待补货', cls: 'danger' },
  today: { text: '今日更新', cls: 'info' },
  upcoming: { text: '待播出', cls: 'info' }
}

let retryTimer = null
let retryCount = 0

const rangeLabel = computed(() => {
  const prefix = offset.value === 1 ? '下周 ' : offset.value === -1 ? '上周 ' : ''
  return prefix + dateRange.value
})

function statusOf(item) {
  return STATUS[item && item.status] || { text: '未知', cls: '' }
}

function epText(item) {
  return `S${pad2(item.season)}E${pad2(item.episode)}`
}

function posterOf(item) {
  return tmdbPoster(item.poster_path, 500)
}

async function load(force = false, silent = false) {
  if (retryTimer) { clearTimeout(retryTimer); retryTimer = null }
  if (force) retryCount = 0
  if (!silent) {
    loading.value = true
    error.value = ''
  }
  try {
    const d = await fetchCalendar(offset.value, force)
    if (!d || d.error) throw new Error((d && d.error) || '读取失败')
    dateRange.value = d.date_range || ''
    if (d.current_ttl) ttl.value = Number(d.current_ttl)
    serverId.value = d.server_id || ''
    embyUrl.value = d.emby_url || ''
    days.value = Array.isArray(d.days) ? d.days : []
    refreshing.value = !!d.refreshing
    if (!silent) {
      const todayIdx = days.value.findIndex((x) => x.is_today)
      activeDay.value = todayIdx >= 0 ? todayIdx : 0
    }
    if (refreshing.value && retryCount < 20) {
      retryCount += 1
      retryTimer = setTimeout(() => { if (!document.hidden) load(false, true) }, 3000)
    }
  } catch (e) {
    if (!silent) {
      days.value = []
      error.value = (e && e.message) || '读取失败，请稍后再试'
    }
  } finally {
    if (!silent) loading.value = false
  }
}

function changeWeek(step) {
  offset.value += step
  detail.value = null
  load(false)
}

async function onTtlChange() {
  try {
    await saveCalendarTtl(ttl.value)
    load(true)
  } catch (e) {
    ui.toast('缓存设置保存失败', 'warn')
  }
}

function openDetail(item) {
  detail.value = item
}

function closeDetail() {
  detail.value = null
}

function playItem(item) {
  if (!item || !embyUrl.value) {
    ui.toast('后台还没配置 Emby 地址', 'warn')
    return
  }
  window.open(`${embyUrl.value}/web/index.html#!/item?id=${item.series_id}&serverId=${serverId.value}`, '_blank')
}

async function copyEpisode(item) {
  const txt = `${item.series_name} ${epText(item)}`
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(txt)
      ui.toast('已复制：' + txt)
      return
    }
  } catch (e) { /* 降级提示 */ }
  ui.toast('复制失败，请手动复制', 'warn')
}

function emptyDayText(day) {
  return day && day.is_today ? '今天没有更新' : '这一天没有更新'
}

onMounted(() => {
  if (!auth.isAdmin) document.documentElement.dataset.calMember = '1'
  load(false)
})
onBeforeUnmount(() => {
  if (retryTimer) clearTimeout(retryTimer)
  delete document.documentElement.dataset.calMember
})
</script>

<template>
  <div class="cal">
    <PageHero title="追剧排期" subtitle="智能联动 Emby 媒体库状态">
      <template #actions>
        <div class="week-nav">
          <button type="button" class="ic-btn" aria-label="上一周" @click="changeWeek(-1)"><i class="fa-solid fa-chevron-left" aria-hidden="true" /></button>
          <span class="week-label">{{ rangeLabel || '—' }}</span>
          <button type="button" class="ic-btn" aria-label="下一周" @click="changeWeek(1)"><i class="fa-solid fa-chevron-right" aria-hidden="true" /></button>
        </div>
        <select v-model.number="ttl" class="ttl" aria-label="缓存时长" @change="onTtlChange">
          <option :value="3600">缓存 1h</option>
          <option :value="43200">缓存 12h</option>
          <option :value="86400">缓存 1d</option>
        </select>
        <button type="button" class="ic-btn" aria-label="刷新" :disabled="loading" @click="load(true)">
          <i class="fa-solid fa-rotate" :class="{ 'fa-spin': loading }" aria-hidden="true" />
        </button>
      </template>
    </PageHero>

    <div v-if="refreshing" class="refreshing">后台正在拉取最新排期，稍后自动刷新…</div>

    <div v-if="loading" class="ep-card state">加载排期中…</div>
    <div v-else-if="error" class="ep-card state">
      <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
      <span>{{ error }}</span>
      <button type="button" class="ep-btn ep-btn--sm" @click="load(false)">重试</button>
    </div>

    <template v-else>
      <!-- 移动端：按天切换 -->
      <div class="day-tabs">
        <button
          v-for="(d, i) in days"
          :key="d.date"
          type="button"
          class="day-tab"
          :class="{ on: activeDay === i, today: d.is_today && offset === 0 }"
          @click="activeDay = i"
        >
          <span class="wd">{{ d.is_today && offset === 0 ? '今天' : d.weekday_cn }}</span>
          <span class="dt">{{ String(d.date || '').slice(5) }}</span>
        </button>
      </div>

      <div class="week-grid">
        <section
          v-for="(d, i) in days"
          :key="d.date"
          class="day-col"
          :class="{ mobileHide: activeDay !== i }"
        >
          <header class="day-hd">
            <span class="wd">{{ d.is_today && offset === 0 ? '今天' : d.weekday_cn }}</span>
            <span class="dt">{{ String(d.date || '').slice(5) }}</span>
          </header>
          <div v-if="!d.items || !d.items.length" class="day-empty">{{ emptyDayText(d) }}</div>
          <article
            v-for="(it, j) in (d.items || [])"
            :key="j"
            class="card"
            role="button"
            tabindex="0"
            @click="openDetail(it)"
            @keydown.enter="openDetail(it)"
          >
            <div class="poster">
              <img v-if="it.poster_path" :src="posterOf(it)" :alt="(it.series_name || '') + ' 海报'" loading="lazy" />
              <span v-else class="ph">{{ String(it.series_name || '?').slice(0, 1) }}</span>
            </div>
            <div class="info">
              <div class="name" :title="it.series_name">{{ it.series_name || '—' }}</div>
              <div class="ep">{{ epText(it) }}</div>
              <span class="badge" :class="statusOf(it).cls">{{ statusOf(it).text }}</span>
            </div>
          </article>
        </section>
      </div>
    </template>

    <div v-if="detail" class="dt-ov" @click.self="closeDetail">
      <div class="dt-card">
        <button class="dt-x" type="button" aria-label="关闭" @click="closeDetail">✕</button>
        <div class="dt-poster">
          <img v-if="detail.poster_path" :src="posterOf(detail)" :alt="(detail.series_name || '') + ' 海报'" />
          <span v-else>{{ String(detail.series_name || '?').slice(0, 1) }}</span>
        </div>
        <div class="dt-main">
          <span class="dt-badge" :class="statusOf(detail).cls">{{ statusOf(detail).text }}</span>
          <h3>{{ detail.series_name || '—' }}</h3>
          <div class="dt-ep">{{ epText(detail) }}</div>
          <div class="dt-date">播出时间：{{ detail.air_date ? String(detail.air_date).replace(/-/g, '.') : '未知' }}</div>
          <p class="dt-desc">{{ detail.series_overview || detail.overview || '暂无剧情简介，静待更新...' }}</p>
          <div class="dt-actions">
            <button class="ep-btn ep-btn--primary" type="button" :disabled="!embyUrl" @click="playItem(detail)">
              <i class="fa-solid fa-play" aria-hidden="true" /> 在 Emby 中打开
            </button>
            <button class="ep-btn" type="button" @click="copyEpisode(detail)">
              <i class="fa-solid fa-copy" aria-hidden="true" /> 复制剧集名
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>



<style scoped>
.cal { max-width: 1280px; color: var(--j-ink); }
.week-nav { display: inline-flex; align-items: center; gap: 4px; padding: 3px; border-radius: 999px; background: rgba(255, 255, 255, .14); }
.week-label { min-width: 124px; padding: 0 8px; text-align: center; font-size: 12px; font-weight: 700; color: #FBF7EE; }
.ic-btn {
  display: inline-flex; width: 32px; height: 32px; align-items: center; justify-content: center;
  border: 1px solid rgba(255, 255, 255, .26); border-radius: 50%; background: rgba(255, 255, 255, .1);
  color: #FBF7EE; font-size: 12px;
}
.ic-btn:hover { background: rgba(255, 255, 255, .2); }
.week-nav .ic-btn { border: none; background: transparent; }
.ttl {
  height: 32px; padding: 0 10px; border: 1px solid rgba(255, 255, 255, .26); border-radius: 999px;
  background: rgba(255, 255, 255, .12); color: #FBF7EE; font-size: 12px; font-weight: 700; outline: none;
}
.ttl option { color: var(--j-ink); }
.refreshing {
  margin-bottom: 10px; padding: 9px 14px; border-radius: 12px; background: var(--j-info-soft);
  border: 1px solid var(--j-info-line); color: var(--j-info); font-size: 12px;
}
.state { display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 28px 16px; font-size: 12.5px; color: var(--j-ink-3); }
.state i { font-size: 20px; color: var(--j-amber); }

.day-tabs { display: none; }
.week-grid { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 10px; align-items: start; }
.day-col { min-width: 0; }
.day-hd { display: flex; align-items: baseline; gap: 6px; padding: 2px 4px 8px; }
.day-hd .wd { font-size: 13px; font-weight: 800; }
.day-hd .dt { font-size: 11px; color: var(--j-ink-3); font-variant-numeric: tabular-nums; }
.day-empty { padding: 18px 6px; text-align: center; font-size: 11.5px; color: var(--j-ink-4); border: 1px dashed var(--j-line); border-radius: 14px; }
.card {
  margin-bottom: 10px; overflow: hidden; border: 1px solid var(--j-line-soft); border-radius: 14px;
  background: var(--j-card); box-shadow: var(--j-shadow-card); cursor: pointer;
  transition: transform .16s ease, box-shadow .16s ease;
}
.card:hover { transform: translateY(-2px); box-shadow: 0 12px 24px -16px rgba(30, 42, 32, .45); }
.poster { position: relative; aspect-ratio: 2 / 3; background: var(--j-card-3); display: flex; align-items: center; justify-content: center; }
.poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
.poster .ph { font-size: 22px; font-weight: 800; color: var(--j-ink-4); }
.info { padding: 8px 9px 9px; }
.name { font-size: 12.5px; font-weight: 700; line-height: 1.35; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.ep { margin-top: 3px; font-size: 11px; color: var(--j-ink-3); font-variant-numeric: tabular-nums; }
.badge {
  display: inline-flex; margin-top: 6px; padding: 1px 7px; border-radius: 6px; font-size: 10px; font-weight: 700;
  background: var(--j-card-3); color: var(--j-ink-3);
}
.badge.ok { background: var(--j-ok-soft); color: var(--j-ok); }
.badge.danger { background: var(--j-danger-soft); color: var(--j-danger); }
.badge.info { background: var(--j-info-soft); color: var(--j-info); }

@media (max-width: 900px) {
  .week-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .day-tabs {
    display: flex; gap: 6px; overflow-x: auto; padding: 2px 2px 10px; margin-bottom: 4px;
    -webkit-overflow-scrolling: touch; scrollbar-width: none;
  }
  .day-tabs::-webkit-scrollbar { display: none; }
  .day-tab {
    flex: 1 0 auto; min-width: 62px; display: flex; flex-direction: column; align-items: center; gap: 2px;
    padding: 7px 8px; border: 1px solid var(--j-line); border-radius: 12px; background: var(--j-card-2);
    color: var(--j-ink-2);
  }
  .day-tab .wd { font-size: 12px; font-weight: 700; }
  .day-tab .dt { font-size: 10px; color: var(--j-ink-3); font-variant-numeric: tabular-nums; }
  .day-tab.on { background: var(--j-on-bg); border-color: transparent; color: var(--j-on-fg); }
  .day-tab.on .dt { color: rgba(255, 255, 255, .75); }
  .day-col.mobileHide { display: none; }
  .day-hd { display: none; }
  .week-grid { grid-template-columns: 1fr; }
}
</style>

<style>
/* 详情弹层（非 scoped，teleport 风格同页渲染已挂在本组件根内） */
.dt-ov {
  position: fixed; inset: 0; z-index: 95; display: flex; align-items: center; justify-content: center;
  padding: 18px; background: rgba(18, 22, 18, .5); backdrop-filter: blur(4px);
}
.dt-card {
  position: relative; display: flex; gap: 16px; width: 100%; max-width: 560px; max-height: 86vh; overflow-y: auto;
  padding: 18px; border-radius: 22px; background: var(--j-card); box-shadow: var(--j-shadow-pop);
}
.dt-x {
  position: absolute; right: 12px; top: 12px; width: 28px; height: 28px; border: 0; border-radius: 50%;
  background: var(--j-card-3); color: var(--j-ink-3); z-index: 2;
}
.dt-poster {
  position: relative; width: 120px; flex: 0 0 auto; aspect-ratio: 2 / 3; border-radius: 14px; overflow: hidden;
  background: var(--j-card-3); display: flex; align-items: center; justify-content: center;
  font-size: 26px; font-weight: 800; color: var(--j-ink-4);
}
.dt-poster img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.dt-main { flex: 1 1 auto; min-width: 0; }
.dt-badge { display: inline-flex; padding: 2px 8px; border-radius: 6px; font-size: 10.5px; font-weight: 700; background: var(--j-card-3); color: var(--j-ink-3); }
.dt-badge.ok { background: var(--j-ok-soft); color: var(--j-ok); }
.dt-badge.danger { background: var(--j-danger-soft); color: var(--j-danger); }
.dt-badge.info { background: var(--j-info-soft); color: var(--j-info); }
.dt-main h3 { margin: 8px 0 0; font-size: 19px; font-weight: 800; line-height: 1.3; padding-right: 24px; }
.dt-ep { margin-top: 4px; font-size: 12px; font-weight: 700; color: var(--j-ink-2); font-variant-numeric: tabular-nums; }
.dt-date { margin-top: 4px; font-size: 11.5px; color: var(--j-ink-3); }
.dt-desc { margin: 10px 0 14px; font-size: 12px; line-height: 1.65; color: var(--j-ink-2); }
.dt-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.dt-actions .ep-btn { flex: 1 1 130px; }

@media (max-width: 600px) {
  .dt-ov { align-items: flex-end; padding: 0; }
  .dt-card {
    max-width: none; border-radius: 22px 22px 0 0; padding: 18px 16px calc(18px + var(--safe-b));
    flex-direction: column; max-height: 88vh;
  }
  .dt-poster { width: 92px; aspect-ratio: 2 / 3; }
}
</style>
