<script setup>
import { onMounted, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import { fetchTopContent } from '../api/pages'
import { fmtDurShort, posterUrl } from '../utils/format'

const rows = ref([])
const loading = ref(true)
const failed = ref(false)

async function load() {
  loading.value = true
  failed.value = false
  try {
    const d = await fetchTopContent('7d', 8)
    if (!d || d.status !== 'success') throw new Error('bad')
    rows.value = (d.data && Array.isArray(d.data.items)) ? d.data.items : []
  } catch (e) {
    failed.value = true
    rows.value = []
  } finally {
    loading.value = false
  }
}

function kindOf(r) {
  return (r.kind === 'movie' || r.item_type === 'Movie') ? '电影' : '剧集'
}

onMounted(load)
</script>

<template>
  <div class="rank">
    <PageHero title="频率排行" subtitle="本周大家看得最多的片子" />

    <section class="ep-card card">
      <div v-if="loading" class="ep-empty"><i class="fa-solid fa-rotate fa-spin" aria-hidden="true" />排行加载中…</div>
      <div v-else-if="failed" class="ep-empty">
        排行读取失败，稍后再试
        <button type="button" class="ep-btn ep-btn--sm" @click="load">重新加载</button>
      </div>
      <div v-else-if="!rows.length" class="ep-empty"><i class="fa-solid fa-chart-simple" aria-hidden="true" />暂无观看排行数据</div>
      <div v-else class="list">
        <div v-for="(r, i) in rows" :key="i" class="row">
          <div class="no" :class="i < 3 ? 'n' + (i + 1) : ''">{{ i + 1 }}</div>
          <div class="poster">
            <img v-if="r.poster" :src="posterUrl(r.poster, 200)" :alt="(r.name || '') + ' 海报'" loading="lazy" @error="$event.target.style.display = 'none'" />
            <span>{{ String(r.name || '?').slice(0, 1) }}</span>
          </div>
          <div class="main">
            <div class="title">{{ r.name || '—' }}</div>
            <div class="sub">{{ kindOf(r) }}<template v-if="fmtDurShort(r.avg_secs)"> · 平均 {{ fmtDurShort(r.avg_secs) }}</template></div>
            <div class="bar"><i :style="{ width: Math.round(Number(r.plays || 0) / Math.max(1, Number(rows[0].plays || 1)) * 100) + '%' }" /></div>
          </div>
          <div class="cnt"><b>{{ Number(r.plays || 0) }}</b> 次</div>
        </div>
      </div>
    </section>

    <p class="note">按近 7 天真实播放次数统计</p>
  </div>
</template>

<style scoped>
.rank { max-width: 1080px; color: var(--j-ink); }
.card { padding: 8px 16px 12px; }
.list { display: flex; flex-direction: column; }
.row { display: flex; align-items: center; gap: 12px; padding: 12px 0; border-top: 1px solid var(--j-line-soft); }
.row:first-child { border-top: none; }
.no { width: 24px; flex: 0 0 auto; text-align: center; font-size: 15px; font-weight: 800; color: var(--j-ink-4); font-variant-numeric: tabular-nums; }
.no.n1 { color: #B8862B; }
.no.n2 { color: #7C8A93; }
.no.n3 { color: #A86E4A; }
.poster { position: relative; width: 46px; height: 66px; flex: 0 0 auto; border-radius: 9px; overflow: hidden; background: var(--j-card-3); display: flex; align-items: center; justify-content: center; font-weight: 800; color: var(--j-ink-3); }
.poster img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.main { flex: 1 1 auto; min-width: 0; }
.title { font-size: 14px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sub { margin-top: 3px; font-size: 11.5px; color: var(--j-ink-3); }
.bar { height: 5px; margin-top: 8px; border-radius: 3px; background: var(--j-card-3); overflow: hidden; }
.bar i { display: block; height: 100%; border-radius: 3px; background: linear-gradient(90deg, var(--j-leaf), var(--j-leaf-deep)); }
.cnt { flex: 0 0 auto; font-size: 11.5px; color: var(--j-ink-3); }
.cnt b { font-size: 16px; font-weight: 800; color: var(--j-ink); font-variant-numeric: tabular-nums; margin-right: 2px; }
.note { margin: 12px 0 0; text-align: center; font-size: 11.5px; color: var(--j-ink-3); }
</style>
