<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import { useAuthStore } from '../stores/auth'
import { useUiStore } from '../stores/ui'
import { fetchIdentity } from '../api'
import { fetchHotRequests, fetchTopContent, searchTmdb, submitRequest, wantRequest } from '../api/pages'
import { fmtDurShort, posterUrl, tmdbPoster } from '../utils/format'

const auth = useAuthStore()
const ui = useUiStore()

const TYPES = ['电影', '剧集', '动漫', '纪录片']

const title = ref('')
const type = ref('电影')
const note = ref('')
const picked = ref(null)
const submitting = ref(false)

const sugOpen = ref(false)
const sugLoading = ref(false)
const sugRows = ref([])
let sugTimer = null
let sugSeq = 0

const coins = ref(null)
const hot = ref([])
const hotLoading = ref(true)
const rank = ref([])
const rankLoading = ref(true)

const ticket = ref(null)

const quotaUnlimited = computed(() => {
  const q = auth.profile && auth.profile.req_quota
  return q != null && Number(q) < 0
})
const balanceText = computed(() => (coins.value == null ? '—' : String(coins.value)))

function useSuggestion(r) {
  picked.value = {
    tmdb_id: Number(r.tmdb_id || 0),
    title: String(r.title || ''),
    year: String(r.year || ''),
    poster_path: String(r.poster_path || ''),
    rating: r.vote_average ? Number(r.vote_average) : 0
  }
  title.value = picked.value.title
  if (r.media_type === 'tv') {
    if (type.value !== '剧集') type.value = '剧集'
  } else if (!['电影', '动漫', '纪录片'].includes(type.value)) {
    type.value = '电影'
  }
  sugOpen.value = false
  sugRows.value = []
}

function onTitleInput() {
  if (sugTimer) clearTimeout(sugTimer)
  picked.value = null
  const q = title.value.trim()
  if (!q) {
    sugOpen.value = false
    sugRows.value = []
    return
  }
  sugTimer = setTimeout(() => runSuggest(q), 280)
}

async function runSuggest(q) {
  const cur = ++sugSeq
  sugLoading.value = true
  sugOpen.value = true
  try {
    const d = await searchTmdb(q)
    if (cur !== sugSeq) return
    sugRows.value = (d && d.status === 'success' && Array.isArray(d.data)) ? d.data : []
  } catch (e) {
    if (cur === sugSeq) sugRows.value = []
  } finally {
    if (cur === sugSeq) sugLoading.value = false
  }
}

async function onSubmit() {
  const name = title.value.trim()
  if (!name) {
    ui.toast('请先填写片名', 'warn')
    return
  }
  if (coins.value != null && Number(coins.value) < 5 && !quotaUnlimited.value) {
    ui.toast('茉莉币不足，明天签到再来求片', 'warn')
    return
  }
  if (submitting.value) return
  submitting.value = true
  const payload = { title: name, type: type.value, note: note.value.trim() }
  if (picked.value && picked.value.title === name && picked.value.tmdb_id > 0) {
    payload.tmdb_id = picked.value.tmdb_id
    payload.poster_path = picked.value.poster_path || ''
    payload.year = picked.value.year || ''
    payload.rating = picked.value.rating || ''
  }
  try {
    const d = await submitRequest(payload)
    if (!d || d.status !== 'success') {
      ui.toast((d && d.message) || '提交失败，请重试', 'error')
      return
    }
    const t = d.ticket || {}
    coins.value = Number(t.points_after == null ? d.coins : t.points_after)
    title.value = ''
    note.value = ''
    picked.value = null
    sugOpen.value = false
    sugRows.value = []
    openTicket({ ...t, title: t.title || name, type: t.type || payload.type })
    loadHot()
  } catch (e) {
    ui.toast((e && e.message) || '提交失败，请重试', 'error')
  } finally {
    submitting.value = false
  }
}

async function loadHot() {
  hotLoading.value = true
  try {
    const d = await fetchHotRequests(3)
    hot.value = (d && d.status === 'success' && Array.isArray(d.data)) ? d.data : []
  } catch (e) {
    hot.value = []
  } finally {
    hotLoading.value = false
  }
}

async function loadRank() {
  rankLoading.value = true
  try {
    const d = await fetchTopContent('7d', 8)
    rank.value = (d && d.status === 'success' && d.data && Array.isArray(d.data.items)) ? d.data.items : []
  } catch (e) {
    rank.value = []
  } finally {
    rankLoading.value = false
  }
}

async function loadCoins() {
  try {
    const d = await fetchIdentity()
    if (d && d.status === 'success' && d.data && d.data.coins != null) coins.value = Number(d.data.coins)
  } catch (e) { /* 余额显示占位 */ }
}

async function wantTap(h, i) {
  const payload = {
    tmdb_id: h.tmdb_id,
    season: h.season || 0,
    title: h.title || '',
    year: h.year || '',
    poster_path: h.poster_path || '',
    media_type: h.media_type || 'movie'
  }
  try {
    const d = await wantRequest(payload)
    if (!d || d.status !== 'success') {
      ui.toast((d && d.message) || '没记上，稍后再试', 'warn')
      return
    }
    const row = hot.value[i]
    if (!row) return
    row.mine = !!d.wanted
    if (d.wants != null) row.wants = Number(d.wants)
  } catch (e) {
    ui.toast('没记上，稍后再试', 'warn')
  }
}

function hotMeta(h) {
  return [h.year || '', h.genres || (h.media_type === 'tv' ? '剧集' : h.media_type === 'movie' ? '电影' : '')]
    .filter(Boolean)
    .join(' · ')
}

function maxHot() {
  return Math.max(1, ...hot.value.map((x) => Number(x.wants || 0)))
}

function ticketNo(t) {
  const q = String(t.queue_no || 1)
  return q.length >= 2 ? q : '00' + q
}

const tk = reactive({ shown: false })

function openTicket(t) {
  ticket.value = t
  tk.shown = false
  requestAnimationFrame(() => { tk.shown = true })
}

function closeTicket() {
  tk.shown = false
  setTimeout(() => { ticket.value = null }, 220)
}

onMounted(() => {
  loadCoins()
  loadHot()
  loadRank()
  if (!auth.profile) auth.loadProfile().catch(() => {})
})
onBeforeUnmount(() => {
  if (sugTimer) clearTimeout(sugTimer)
})
</script>

<template>
  <div class="reqs">
    <PageHero eyebrow="REQUEST" title="求片" subtitle="想看的片子库里没有？提交给站长补上" />

    <form class="ep-card form" @submit.prevent="onSubmit">
      <div class="field">
        <div class="field-hd">
          <label for="reqTitle">片名<span class="hint">必填，写全称更容易找到</span></label>
          <span class="count">{{ title.length }} / 40</span>
        </div>
        <div class="input-wrap">
          <input
            id="reqTitle"
            v-model="title"
            class="ep-input"
            type="text"
            placeholder="例如：流浪地球3"
            autocomplete="off"
            maxlength="40"
            @input="onTitleInput"
            @focus="sugRows.length && (sugOpen = true)"
          />
          <div v-if="sugOpen" class="sug" role="listbox" aria-label="片名搜索建议">
            <div v-if="sugLoading" class="sug-hint">搜索中…</div>
            <div v-else-if="!sugRows.length" class="sug-hint">没有匹配的条目，可直接按片名提交</div>
            <button
              v-for="(r, i) in sugRows.slice(0, 8)"
              :key="i"
              type="button"
              class="sug-row"
              role="option"
              @click="useSuggestion(r)"
            >
              <span class="sug-poster">
                <img v-if="r.poster_path" :src="tmdbPoster(r.poster_path, 200)" :alt="r.title + ' 海报'" loading="lazy" @error="$event.target.style.display = 'none'" />
              </span>
              <span class="sug-main">
                <span class="sug-t">{{ r.title || '—' }}</span>
                <span class="sug-meta">
                  {{ [r.year || '', r.media_type === 'tv' ? '剧集' : '电影'].filter(Boolean).join(' · ') }}
                  <template v-if="r.vote_average"> · ★ {{ Number(r.vote_average).toFixed(1) }}</template>
                </span>
              </span>
            </button>
          </div>
        </div>
      </div>

      <div class="field">
        <div class="field-hd"><label>类型</label></div>
        <div class="ep-seg">
          <button
            v-for="t in TYPES"
            :key="t"
            type="button"
            :class="{ 'is-active': type === t }"
            @click="type = t"
          >{{ t }}</button>
        </div>
      </div>

      <div class="field">
        <div class="field-hd">
          <label for="reqNote">备注<span class="hint">选填，年份 / 版本 / 画质偏好</span></label>
        </div>
        <textarea id="reqNote" v-model="note" class="ep-input" rows="3" placeholder="例如：2026 年的，想要 4K 杜比视界版" />
      </div>

      <button type="submit" class="ep-btn ep-btn--primary ep-btn--lg ep-btn--block" :disabled="submitting">
        {{ submitting ? '提交中…' : '提交求片' }}
      </button>
      <p class="form-note">
        {{ quotaUnlimited ? '无限额度 · 提交求片不消耗茉莉币' : '提交消耗 5 茉莉币' }} · 当前余额 {{ balanceText }}
      </p>
    </form>

    <section class="ep-card card">
      <h2>大家都在求</h2>
      <p class="sub">本周热度最高的求片，点「+1 想看」给它加把火</p>
      <div v-if="hotLoading" class="empty">热度榜加载中…</div>
      <div v-else-if="!hot.length" class="empty">
        <i class="fa-solid fa-fire" aria-hidden="true" />
        <b>暂无热门求片</b>
        <span>还没有人点「+1 想看」，你可以先提交一部，帮大家把热度顶起来</span>
      </div>
      <div v-else class="hot-list">
        <div v-for="(h, i) in hot" :key="i" class="hot-row">
          <div class="hot-poster">
            <img v-if="h.poster_path" :src="tmdbPoster(h.poster_path, 200)" :alt="(h.title || '') + ' 海报'" loading="lazy" @error="$event.target.style.display = 'none'" />
            <span>{{ String(h.title || '?').slice(0, 2) }}</span>
          </div>
          <div class="hot-main">
            <div class="hot-t">{{ h.title || '—' }}</div>
            <div class="hot-bar"><i :style="{ width: Math.round(Number(h.wants || 0) / maxHot() * 100) + '%' }" /></div>
            <div class="hot-meta">{{ hotMeta(h) }} · <b>{{ Number(h.wants || 0) }}</b> 人想看</div>
          </div>
          <button type="button" class="want-btn" :class="{ wanted: h.mine }" :aria-pressed="!!h.mine" @click="wantTap(h, i)">
            {{ h.mine ? '已想看' : '+1 想看' }}
          </button>
        </div>
      </div>
    </section>

    <section class="ep-card card">
      <h2>播放频率排行</h2>
      <p class="sub">本周大家看得最多的片子 · 按近 7 天真实播放次数统计</p>
      <div v-if="rankLoading" class="empty">排行加载中…</div>
      <div v-else-if="!rank.length" class="empty">
        <i class="fa-solid fa-chart-simple" aria-hidden="true" />
        <b>暂无观看排行数据</b>
        <span>这一周还没有足够的播放记录，过两天再来看看</span>
      </div>
      <div v-else class="rank-list">
        <div v-for="(r, i) in rank" :key="i" class="hot-row">
          <div class="no">{{ i + 1 }}</div>
          <div class="hot-poster">
            <img v-if="r.poster" :src="posterUrl(r.poster, 200)" :alt="(r.name || '') + ' 海报'" loading="lazy" @error="$event.target.style.display = 'none'" />
            <span>{{ String(r.name || '?').slice(0, 1) }}</span>
          </div>
          <div class="hot-main">
            <div class="hot-t">{{ r.name || '—' }}</div>
            <div class="hot-meta">
              {{ (r.kind === 'movie' || r.item_type === 'Movie') ? '电影' : '剧集' }}
              <template v-if="fmtDurShort(r.avg_secs)"> · 平均 {{ fmtDurShort(r.avg_secs) }}</template>
              · <b>{{ Number(r.plays || 0) }}</b> 次
            </div>
          </div>
        </div>
      </div>
    </section>

    <Transition name="fade">
      <div v-if="ticket" class="tk-ov" :class="{ show: tk.shown }" @click.self="closeTicket">
        <div class="tk-card">
          <div class="tk-head">
            <span class="tk-eyebrow">REQUEST TICKET</span>
            <button type="button" class="tk-x" aria-label="关闭" @click="closeTicket">✕</button>
          </div>
          <h3 class="tk-title">《{{ ticket.title || '' }}》</h3>
          <p class="tk-type">{{ ticket.type || '电影' }} · 已加入求片队列</p>
          <div class="tk-grid">
            <div><span>排队号码</span><b>{{ ticketNo(ticket) }}</b></div>
            <div><span>提交时间</span><b>{{ String(ticket.submitted_at || '').slice(5, 16) }}</b></div>
            <div><span>消耗茉莉币</span><b>−{{ Number(ticket.cost == null ? 5 : ticket.cost) }}</b></div>
            <div><span>剩余余额</span><b>{{ ticket.points_after == null ? '—' : ticket.points_after }}</b></div>
          </div>
          <p class="tk-code">NO. ML-{{ String(ticket.submitted_at || '').slice(0, 10).replace(/-/g, '') }}-{{ ticketNo(ticket) }}</p>
          <button type="button" class="ep-btn ep-btn--primary ep-btn--block" @click="closeTicket">好的</button>
        </div>
      </div>
    </Transition>
  </div>
</template>

<style scoped>
.reqs { max-width: 1080px; color: var(--j-ink); }
.form { padding: 16px; }
.field + .field { margin-top: 14px; }
.field-hd { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 6px; }
.field-hd label { font-size: 12.5px; font-weight: 700; color: var(--j-ink-2); }
.hint { margin-left: 6px; font-size: 11px; font-weight: 500; color: var(--j-ink-3); }
.count { font-size: 11px; color: var(--j-ink-3); font-variant-numeric: tabular-nums; }
.input-wrap { position: relative; }
.sug {
  position: absolute; left: 0; right: 0; top: calc(100% + 6px); z-index: 20;
  max-height: 320px; overflow-y: auto; padding: 6px;
  border: 1px solid var(--j-line); border-radius: 14px; background: var(--j-card-2);
  box-shadow: var(--j-shadow-pop);
}
.sug-hint { padding: 10px; font-size: 12px; color: var(--j-ink-3); text-align: center; }
.sug-row { display: flex; align-items: center; gap: 9px; width: 100%; padding: 7px 8px; border: 0; border-radius: 10px; background: transparent; text-align: left; }
.sug-row:hover { background: var(--j-card-3); }
.sug-poster { position: relative; width: 34px; height: 48px; flex: 0 0 auto; border-radius: 6px; overflow: hidden; background: var(--j-card-3); }
.sug-poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
.sug-main { display: flex; flex-direction: column; min-width: 0; }
.sug-t { font-size: 13px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sug-meta { margin-top: 2px; font-size: 11px; color: var(--j-ink-3); }
.form-note { margin: 10px 0 0; text-align: center; font-size: 11.5px; color: var(--j-ink-3); }
.card { margin-top: 12px; padding: 16px; }
.card h2 { margin: 0; font-size: 16px; font-weight: 700; }
.sub { margin: 4px 0 12px; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.55; }
.empty { display: flex; flex-direction: column; align-items: center; gap: 6px; padding: 24px 10px; text-align: center; color: var(--j-ink-3); font-size: 12.5px; }
.empty i { font-size: 22px; color: var(--j-ink-5); }
.empty b { font-size: 13.5px; color: var(--j-ink-2); }
.hot-list, .rank-list { display: flex; flex-direction: column; }
.hot-row { display: flex; align-items: center; gap: 11px; padding: 11px 0; border-top: 1px solid var(--j-line-soft); }
.hot-row:first-child { border-top: none; }
.no { width: 20px; flex: 0 0 auto; text-align: center; font-size: 14px; font-weight: 800; color: var(--j-ink-4); font-variant-numeric: tabular-nums; }
.hot-poster { position: relative; width: 44px; height: 62px; flex: 0 0 auto; border-radius: 8px; overflow: hidden; background: var(--j-card-3); display: flex; align-items: center; justify-content: center; font-size: 12px; font-weight: 800; color: var(--j-ink-3); }
.hot-poster img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.hot-main { flex: 1 1 auto; min-width: 0; }
.hot-t { font-size: 13.5px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.hot-bar { height: 4px; margin: 7px 0 5px; border-radius: 3px; background: var(--j-card-3); overflow: hidden; }
.hot-bar i { display: block; height: 100%; border-radius: 3px; background: linear-gradient(90deg, var(--j-amber), #D7A45A); }
.hot-meta { font-size: 11.5px; color: var(--j-ink-3); }
.hot-meta b { color: var(--j-ink-2); font-weight: 700; }
.want-btn {
  flex: 0 0 auto; height: 32px; padding: 0 12px; border-radius: 999px; border: 1px solid var(--j-amber-line);
  background: var(--j-amber-soft); color: var(--j-amber-deep); font-size: 12px; font-weight: 800;
}
.want-btn.wanted { background: var(--j-card-3); border-color: var(--j-line); color: var(--j-ink-3); }

.tk-ov {
  position: fixed; inset: 0; z-index: 90; display: flex; align-items: center; justify-content: center; padding: 20px;
  background: rgba(18, 22, 18, .48); backdrop-filter: blur(4px);
  opacity: 0; transition: opacity .22s ease;
}
.tk-ov.show { opacity: 1; }
.tk-card {
  width: 100%; max-width: 360px; padding: 20px; border-radius: 22px; background: var(--j-card);
  box-shadow: var(--j-shadow-pop); transform: translateY(10px) scale(.98); transition: transform .24s ease;
}
.tk-ov.show .tk-card { transform: none; }
.tk-head { display: flex; align-items: center; justify-content: space-between; }
.tk-eyebrow { font-size: 10px; font-weight: 700; letter-spacing: .16em; color: var(--j-amber-deep); }
.tk-x { width: 28px; height: 28px; border: 0; border-radius: 50%; background: var(--j-card-3); color: var(--j-ink-3); }
.tk-title { margin: 10px 0 4px; font-size: 20px; font-weight: 800; line-height: 1.25; }
.tk-type { margin: 0; font-size: 12px; color: var(--j-ink-3); }
.tk-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin: 16px 0 12px; }
.tk-grid > div { padding: 10px 12px; border-radius: 12px; background: var(--j-card-3); }
.tk-grid span { display: block; font-size: 11px; color: var(--j-ink-3); }
.tk-grid b { display: block; margin-top: 3px; font-size: 15px; font-weight: 800; font-variant-numeric: tabular-nums; }
.tk-code { margin: 0 0 14px; text-align: center; font-size: 11px; letter-spacing: .06em; color: var(--j-ink-4); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
</style>
