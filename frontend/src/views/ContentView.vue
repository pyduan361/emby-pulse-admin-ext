<script setup>
/**
 * 内容风云榜（管理端）：/api/stats/top_movies
 * 维度：全局 / 电影 / 剧集；排序：播放量 / 总时长；管理员可按用户筛选。
 */
import { computed, onMounted, ref, watch } from 'vue'
import PageHero from '../components/PageHero.vue'
import { api } from '../api/client'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const CATS = [
  { key: 'all', label: '全局' },
  { key: 'Movie', label: '电影' },
  { key: 'Episode', label: '剧集' }
]
const SORTS = [
  { key: 'count', label: '播放量', icon: 'fa-fire' },
  { key: 'time', label: '总时长', icon: 'fa-clock' }
]

const category = ref('all')
const sortBy = ref('count')
const userId = ref('all')
const users = ref([])
const rows = ref([])
const loading = ref(true)
const error = ref('')

let seq = 0

const podium = computed(() => rows.value.slice(0, 3))
const rest = computed(() => rows.value.slice(3))

function img(ItemId, ItemName) {
  return `/api/proxy/smart_image?item_id=${encodeURIComponent(ItemId || '')}&name=${encodeURIComponent(ItemName || '')}&type=Primary`
}
function mins(sec) { return Math.round((Number(sec) || 0) / 60) }

async function loadUsers() {
  if (!auth.isAdmin) return
  try {
    const d = await api.get('/api/users')
    if (d && d.status === 'success' && Array.isArray(d.data)) {
      users.value = d.data.map((u) => ({ id: u.UserId, name: u.UserName }))
    }
  } catch (e) { /* 用户列表失败不影响榜单 */ }
}

async function load() {
  const my = ++seq
  loading.value = true
  error.value = ''
  try {
    const d = await api.get('/api/stats/top_movies', {
      params: { user_id: userId.value, category: category.value, period: 'all', sort_by: sortBy.value }
    })
    if (my !== seq) return
    if (!d || d.status !== 'success') throw new Error((d && d.message) || '数据加载异常')
    rows.value = Array.isArray(d.data) ? d.data : []
  } catch (e) {
    if (my !== seq) return
    error.value = (e && e.message) || '数据加载异常'
    rows.value = []
  } finally {
    if (my === seq) loading.value = false
  }
}

watch(category, load)
watch(sortBy, load)
watch(userId, load)
onMounted(() => { loadUsers(); load() })
</script>

<template>
  <div class="content-page">
    <PageHero title="年度风云榜" subtitle="全服播放热度与时长综合排行 · 数据来自真实播放记录" eyebrow="CONTENT RANKING">
      <template #actions>
        <div class="ep-seg" role="tablist" aria-label="内容类型">
          <button v-for="c in CATS" :key="c.key" type="button" :class="{ 'is-active': category === c.key }" @click="category = c.key">{{ c.label }}</button>
        </div>
        <div class="ep-seg" role="tablist" aria-label="排序方式">
          <button v-for="s in SORTS" :key="s.key" type="button" :class="{ 'is-active': sortBy === s.key }" @click="sortBy = s.key">
            <i class="fa-solid" :class="s.icon" aria-hidden="true" />{{ s.label }}
          </button>
        </div>
      </template>
    </PageHero>

    <section v-if="auth.isAdmin" class="ep-card filter-bar">
      <label class="ep-label" for="content-user">按用户查看</label>
      <select id="content-user" v-model="userId" class="ep-input user-sel">
        <option value="all">全服</option>
        <option v-for="u in users" :key="u.id" :value="u.id">{{ u.name }}</option>
      </select>
    </section>

    <div v-if="loading" class="ep-empty"><i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true" />正在生成影视战报…</div>
    <div v-else-if="error" class="ep-empty">
      {{ error }}
      <button type="button" class="ep-btn ep-btn--sm" @click="load">重新加载</button>
    </div>
    <div v-else-if="!rows.length" class="ep-empty"><i class="fa-solid fa-ghost" aria-hidden="true" />该维度下暂无播放记录</div>
    <template v-else>
      <!-- 领奖台：2-1-3 排列 -->
      <section class="podium" aria-label="前三名">
        <article v-for="it in podium" :key="it.ItemId" class="podo" :class="'p' + (podium.indexOf(it) + 1)">
          <span v-if="podium.indexOf(it) === 0" class="crown"><i class="fa-solid fa-crown" aria-hidden="true" /></span>
          <div class="podo-poster">
            <img :src="img(it.ItemId, it.ItemName)" :alt="it.ItemName + ' 海报'" loading="lazy" @error="$event.target.style.display = 'none'" />
            <div class="podo-grad" />
            <div class="podo-copy">
              <span class="podo-rank">TOP {{ podium.indexOf(it) + 1 }}</span>
              <h3>{{ it.ItemName }}</h3>
              <div class="podo-meta">
                <span :class="{ hot: sortBy === 'count' }"><i class="fa-solid fa-play" aria-hidden="true" />{{ it.PlayCount }}</span>
                <em>|</em>
                <span :class="{ hot: sortBy === 'time' }"><i class="fa-regular fa-clock" aria-hidden="true" />{{ mins(it.TotalTime) }}m</span>
              </div>
            </div>
          </div>
        </article>
      </section>

      <h2 class="sec-t"><i class="fa-solid fa-layer-group" aria-hidden="true" />极客入围名单 <small>Top 4 - 50</small></h2>
      <section class="rest">
        <article v-for="(it, i) in rest" :key="it.ItemId" class="ep-card rest-row">
          <div class="rest-no">{{ i + 4 }}</div>
          <div class="rest-poster"><img :src="img(it.ItemId, it.ItemName)" :alt="it.ItemName + ' 海报'" loading="lazy" @error="$event.target.style.display = 'none'" /></div>
          <div class="rest-main">
            <h4>{{ it.ItemName }}</h4>
            <div class="rest-meta">
              <span :class="{ hot: sortBy === 'count' }"><i class="fa-solid fa-fire" aria-hidden="true" />{{ it.PlayCount }} 次</span>
              <span :class="{ hot: sortBy === 'time' }"><i class="fa-regular fa-clock" aria-hidden="true" />{{ mins(it.TotalTime) }} 分钟</span>
            </div>
          </div>
        </article>
        <div v-if="!rest.length" class="ep-empty rest-empty">暂无更多上榜内容</div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.content-page { max-width: 1120px; color: var(--j-ink); }
.filter-bar { display: flex; align-items: center; gap: 10px; margin-top: 12px; padding: 10px 14px; }
.filter-bar .ep-label { margin: 0; white-space: nowrap; }
.user-sel { width: auto; min-width: 160px; max-width: 240px; height: 36px; }

.podium { display: flex; align-items: flex-end; justify-content: center; gap: 10px; margin: 18px 0 8px; padding: 0 4px; }
.podo { position: relative; flex: 1 1 0; max-width: 220px; }
.podo.p1 { order: 2; flex: 1.3 1 0; max-width: 260px; z-index: 2; }
.podo.p2 { order: 1; z-index: 1; }
.podo.p3 { order: 3; z-index: 1; }
.podo-poster {
  position: relative; aspect-ratio: 2 / 3; overflow: hidden; border-radius: 18px; background: var(--j-card-3);
  border: 2px solid var(--j-line-strong); box-shadow: var(--j-shadow-card);
}
.podo.p1 .podo-poster { border-color: #D9A441; box-shadow: 0 14px 30px -12px rgba(217, 164, 65, .5); }
.podo.p2 .podo-poster { border-color: #AEB7BD; }
.podo.p3 .podo-poster { border-color: #C08356; }
.podo-poster img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.podo-grad { position: absolute; inset: 0; background: linear-gradient(to top, rgba(16, 20, 16, .94) 8%, rgba(16, 20, 16, .28) 55%, transparent); }
.podo-copy { position: absolute; left: 0; right: 0; bottom: 0; padding: 10px 8px 12px; text-align: center; color: #FBF7EE; }
.podo-rank { display: inline-block; margin-bottom: 5px; padding: 1px 8px; border-radius: 6px; background: var(--j-on-bg); color: var(--j-on-fg); font-size: 10px; font-weight: 800; letter-spacing: .04em; }
.podo.p1 .podo-rank { background: linear-gradient(90deg, #E7B24E, #C58B2C); color: #2A1B04; }
.podo h3 { margin: 0; font-size: 12.5px; font-weight: 800; line-height: 1.3; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.podo.p1 h3 { font-size: 14px; }
.podo-meta { display: flex; align-items: center; justify-content: center; gap: 6px; margin-top: 5px; font-size: 10.5px; color: rgba(251, 247, 238, .72); font-variant-numeric: tabular-nums; }
.podo-meta span { display: inline-flex; align-items: center; gap: 3px; }
.podo-meta i { font-size: 9px; }
.podo-meta .hot { color: #FBF7EE; font-weight: 800; }
.podo-meta em { opacity: .3; font-style: normal; }
.crown { position: absolute; top: -18px; left: 50%; transform: translateX(-50%); z-index: 3; font-size: 24px; color: #E7B24E; filter: drop-shadow(0 3px 5px rgba(0, 0, 0, .3)); }

.sec-t { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin: 20px 2px 10px; font-size: 13px; font-weight: 800; color: var(--j-ink-2); }
.sec-t i { margin-right: 6px; color: var(--j-ink-4); }
.sec-t small { font-size: 11px; font-weight: 700; color: var(--j-ink-3); padding: 2px 8px; border-radius: 7px; background: var(--j-card-3); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }

.rest { display: grid; grid-template-columns: 1fr; gap: 8px; }
.rest-row { display: flex; align-items: center; gap: 10px; padding: 8px 12px; min-width: 0; }
.rest-no { flex: 0 0 auto; width: 26px; text-align: center; font-size: 19px; font-weight: 800; font-style: italic; color: var(--j-ink-5); font-variant-numeric: tabular-nums; }
.rest-poster { flex: 0 0 auto; width: 44px; height: 62px; border-radius: 9px; overflow: hidden; background: var(--j-card-3); }
.rest-poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
.rest-main { flex: 1 1 auto; min-width: 0; }
.rest-main h4 { margin: 0; font-size: 13.5px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.rest-meta { display: flex; gap: 6px; margin-top: 5px; flex-wrap: wrap; }
.rest-meta span { display: inline-flex; align-items: center; gap: 4px; padding: 2px 7px; border-radius: 7px; border: 1px solid var(--j-line-soft); background: var(--j-card-3); font-size: 10.5px; color: var(--j-ink-3); }
.rest-meta span i { font-size: 9.5px; }
.rest-meta span.hot { color: var(--j-leaf-deep); font-weight: 800; border-color: var(--j-leaf-line); background: var(--j-leaf-soft); }
.rest-empty { grid-column: 1 / -1; }
@media (min-width: 768px) {
  .rest { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  .podium { gap: 20px; }
  .podo-copy { padding: 12px 10px 14px; }
}
</style>
