<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import { useUiStore } from '../stores/ui'
import { addFavorite, fetchFavorites, removeFavorite, searchFavorites } from '../api/pages'
import { initialOf, posterUrl } from '../utils/format'

const ui = useUiStore()
const items = ref([])
const loading = ref(true)
const failed = ref(false)

const query = ref('')
const searching = ref(false)
const searched = ref(false)
const results = ref([])
const searchMsg = ref('输入片名搜索 Emby 媒体库')

let seq = 0
let timer = null
let toastTimer = null
const toastMsg = ref('')

const favSet = computed(() => new Set(items.value.map((x) => String(x.id))))

function toast(msg) {
  toastMsg.value = String(msg || '')
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => { toastMsg.value = '' }, 2400)
}

async function load() {
  loading.value = true
  failed.value = false
  try {
    const d = await fetchFavorites()
    if (!d || d.status !== 'success') throw new Error('bad')
    items.value = Array.isArray(d.data) ? d.data : []
  } catch (e) {
    failed.value = true
    items.value = []
  } finally {
    loading.value = false
  }
}

async function runSearch(q) {
  const cur = ++seq
  if (!q) {
    results.value = []
    searched.value = false
    searchMsg.value = '输入片名搜索 Emby 媒体库'
    return
  }
  searching.value = true
  searchMsg.value = '搜索中…'
  try {
    const d = await searchFavorites(q)
    if (cur !== seq) return
    if (!d || d.status !== 'success') {
      results.value = []
      searched.value = true
      searchMsg.value = (d && d.message) || '搜索失败，稍后再试'
      return
    }
    results.value = Array.isArray(d.data) ? d.data : []
    searched.value = true
    if (!results.value.length) searchMsg.value = `没有找到「${q}」相关影片`
  } catch (e) {
    if (cur !== seq) return
    results.value = []
    searched.value = true
    searchMsg.value = '搜索失败，稍后再试'
  } finally {
    if (cur === seq) searching.value = false
  }
}

function onInput() {
  if (timer) clearTimeout(timer)
  const q = query.value.trim()
  if (!q) {
    seq++
    results.value = []
    searched.value = false
    searchMsg.value = '输入片名搜索 Emby 媒体库'
    return
  }
  timer = setTimeout(() => runSearch(q), 350)
}

function onSubmit() {
  if (timer) clearTimeout(timer)
  runSearch(query.value.trim())
}

async function onAdd(it) {
  if (!it || favSet.value.has(String(it.id))) return
  try {
    const d = await addFavorite(it.id)
    if (!d || d.status !== 'success') {
      toast((d && d.message) || '收藏失败，稍后再试')
      return
    }
    if (!items.value.some((x) => String(x.id) === String(it.id))) items.value = [it, ...items.value]
    toast('已收藏')
  } catch (e) {
    toast((e && e.message) || '收藏失败，稍后再试')
  }
}

async function onRemove(it) {
  try {
    const d = await removeFavorite(it.id)
    if (!d || d.status !== 'success') {
      toast((d && d.message) || '取消收藏失败，稍后再试')
      return
    }
    items.value = items.value.filter((x) => String(x.id) !== String(it.id))
    toast('已取消收藏')
  } catch (e) {
    toast((e && e.message) || '取消收藏失败，稍后再试')
  }
}

function metaOf(it) {
  const parts = []
  if (it.type === 'Series') parts.push('剧集')
  else if (it.type === 'Movie') parts.push('电影')
  if (it.year) parts.push(String(it.year))
  return parts.join(' · ')
}

onMounted(load)
onBeforeUnmount(() => {
  if (timer) clearTimeout(timer)
  if (toastTimer) clearTimeout(toastTimer)
})
</script>

<template>
  <div class="fav">
    <PageHero title="我的收藏" subtitle="搜索 Emby 媒体库 · 管理收藏的电影与剧集" />

    <section class="ep-card search-card">
      <form class="search" @submit.prevent="onSubmit">
        <i class="fa-solid fa-magnifying-glass" aria-hidden="true" />
        <input
          v-model="query"
          type="search"
          placeholder="搜索电影 / 剧集名称…"
          autocomplete="off"
          @input="onInput"
        />
        <button type="submit" class="ep-btn ep-btn--primary ep-btn--sm" :disabled="searching">
          {{ searching ? '搜索中…' : '搜索' }}
        </button>
      </form>

      <div v-if="!results.length" class="hint">{{ searchMsg }}</div>
      <div v-else class="sr-list">
        <div v-for="it in results" :key="it.id" class="sr-row">
          <div class="sr-poster">
            <img v-if="it.poster" :src="posterUrl(it.poster, 200)" :alt="it.name + ' 海报'" loading="lazy" @error="$event.target.style.display = 'none'" />
            <span class="ph">{{ initialOf(it.name) }}</span>
          </div>
          <div class="sr-main">
            <div class="sr-name">{{ it.name || '未命名' }}</div>
            <div class="sr-meta">{{ metaOf(it) || '—' }}</div>
          </div>
          <button
            type="button"
            class="ep-btn ep-btn--sm"
            :class="favSet.has(String(it.id)) ? 'is-fav' : 'ep-btn--primary'"
            :disabled="favSet.has(String(it.id))"
            @click="onAdd(it)"
          >
            {{ favSet.has(String(it.id)) ? '已收藏' : '收藏' }}
          </button>
        </div>
      </div>
    </section>

    <section class="ep-card list-card">
      <div class="list-hd">
        <span class="list-t"><i class="fa-solid fa-heart" aria-hidden="true" /> 已收藏</span>
        <span class="list-sub">{{ loading ? '—' : (failed ? '—' : `共 ${items.length} 部`) }}</span>
      </div>

      <div v-if="loading" class="ep-empty">加载收藏…</div>
      <div v-else-if="failed" class="ep-empty">
        收藏列表加载失败，稍后重试
        <button type="button" class="ep-btn ep-btn--sm" @click="load">重新加载</button>
      </div>
      <div v-else-if="!items.length" class="ep-empty">
        <i class="fa-solid fa-heart" aria-hidden="true" />
        还没有收藏，搜索想看的片子点「收藏」吧
      </div>
      <div v-else class="grid">
        <article v-for="it in items" :key="it.id" class="cell">
          <div class="poster">
            <img v-if="it.poster" :src="posterUrl(it.poster, 300)" :alt="it.name + ' 海报'" loading="lazy" @error="$event.target.style.display = 'none'" />
            <span class="ph">{{ initialOf(it.name) }}</span>
            <span class="pill"><i class="fa-solid fa-heart" aria-hidden="true" />已收藏</span>
          </div>
          <div class="body">
            <div class="name" :title="it.name">{{ it.name || '未命名' }}</div>
            <div v-if="metaOf(it)" class="meta">{{ metaOf(it) }}</div>
            <button type="button" class="remove" @click="onRemove(it)">取消收藏</button>
          </div>
        </article>
      </div>
    </section>

    <p class="note">收藏的是 Emby 媒体库里的电影与剧集；取消收藏会立即同步到 Emby。</p>
    <div class="toast" :class="{ show: toastMsg }">{{ toastMsg }}</div>
  </div>
</template>

<style scoped>
.fav { max-width: 1080px; color: var(--j-ink); }
.search-card { padding: 14px 16px; }
.search {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 6px 0 12px;
  border: 1px solid var(--j-line);
  border-radius: 14px;
  background: var(--j-card-2);
  transition: border-color .2s ease, box-shadow .2s ease;
}
.search:focus-within { border-color: var(--j-leaf-deep); box-shadow: 0 0 0 3px rgba(70, 98, 79, .10); }
.search > i { color: var(--j-ink-3); font-size: 13px; }
.search input {
  flex: 1 1 auto;
  min-width: 0;
  height: 42px;
  padding: 0 2px;
  border: none;
  outline: none;
  background: transparent;
  font-size: 14px;
  color: var(--j-ink);
  -webkit-appearance: none;
  appearance: none;
}
.hint { padding: 14px 2px 4px; font-size: 12px; color: var(--j-ink-3); }
.sr-list { display: flex; flex-direction: column; margin-top: 6px; }
.sr-row { display: flex; align-items: center; gap: 10px; padding: 9px 2px; border-top: 1px solid var(--j-line-soft); }
.sr-row:first-child { border-top: none; }
.sr-poster { position: relative; width: 42px; height: 60px; flex: 0 0 auto; border-radius: 8px; overflow: hidden; background: var(--j-card-3); }
.sr-poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
.sr-poster .ph, .poster .ph {
  position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
  font-size: 15px; font-weight: 800; color: var(--j-ink-3);
}
.sr-poster img + .ph, .poster img ~ .ph { display: none; }
.sr-main { flex: 1 1 auto; min-width: 0; }
.sr-name { font-size: 13.5px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sr-meta { margin-top: 2px; font-size: 11.5px; color: var(--j-ink-3); }
.ep-btn.is-fav { color: var(--j-leaf-deep); border-color: var(--j-leaf-line); background: var(--j-leaf-soft); opacity: 1; }

.list-card { margin-top: 12px; padding: 14px 16px 16px; }
.list-hd { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding-bottom: 10px; }
.list-t { display: inline-flex; align-items: center; gap: 6px; font-size: 14px; font-weight: 700; }
.list-t i { color: var(--j-leaf-deep); }
.list-sub { font-size: 11.5px; color: var(--j-ink-3); }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 12px; }
.cell { border: 1px solid var(--j-line-soft); border-radius: 14px; overflow: hidden; background: var(--j-card-2); }
.poster { position: relative; aspect-ratio: 2 / 3; background: var(--j-card-3); overflow: hidden; }
.poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
.pill {
  position: absolute; left: 6px; top: 6px; display: inline-flex; align-items: center; gap: 4px;
  padding: 2px 7px; border-radius: 999px; background: rgba(18, 21, 15, .62); color: #FBF7EE; font-size: 10px; font-weight: 700;
}
.body { padding: 9px 10px 10px; }
.name { font-size: 13px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.meta { margin-top: 2px; font-size: 11px; color: var(--j-ink-3); }
.remove {
  margin-top: 8px; width: 100%; height: 30px; border: 1px solid var(--j-line); border-radius: 999px;
  background: var(--j-ctl-fill); color: var(--j-ink-2); font-size: 11.5px; font-weight: 700;
}
.remove:hover { border-color: var(--j-danger-line); color: var(--j-danger); background: var(--j-danger-soft); }
.note { margin: 12px 4px 0; text-align: center; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.6; }
.toast {
  position: fixed; left: 50%; bottom: calc(var(--dock-h) + 22px); transform: translate(-50%, 10px);
  padding: 9px 16px; border-radius: 999px; background: rgba(24, 30, 25, .92); color: #FBF7EE; font-size: 12.5px;
  opacity: 0; pointer-events: none; transition: opacity .2s ease, transform .2s ease; z-index: 80;
}
.toast.show { opacity: 1; transform: translate(-50%, 0); }
@media (min-width: 768px) { .toast { bottom: 28px; } }
</style>
