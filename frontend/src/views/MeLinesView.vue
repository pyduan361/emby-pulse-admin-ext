<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import { useAuthStore } from '../stores/auth'
import { useUiStore } from '../stores/ui'
import { fetchLines, testLine } from '../api/pages'
import * as api from '../api'

const auth = useAuthStore()
const ui = useUiStore()
const loading = ref(true)
const failed = ref(false)
const rows = ref([])
const source = ref(null)
const sources = ref([])
const switching = ref(false)
const tests = reactive({})

const canSwitch = computed(() => {
  const list = sources.value.filter((x) => x && (Number(x.which) === 1 || Number(x.which) === 2))
  return list.length >= 2
})
const sourceList = computed(() => sources.value.filter((x) => x && (Number(x.which) === 1 || Number(x.which) === 2)))

async function load() {
  loading.value = true
  failed.value = false
  try {
    const d = await fetchLines()
    if (!d || d.status !== 'success') throw new Error('bad')
    rows.value = Array.isArray(d.data) ? d.data : []
    source.value = d.source || null
    sources.value = Array.isArray(d.sources) ? d.sources : []
  } catch (e) {
    failed.value = true
    rows.value = []
  } finally {
    loading.value = false
  }
}

async function onSwitch(which) {
  if (switching.value) return
  if (source.value && Number(source.value.which) === Number(which)) return
  switching.value = true
  try {
    const d = await api.switchSource(which)
    if (!d || d.status !== 'success') {
      ui.toast((d && d.message) || '切换失败，稍后重试')
      return
    }
    if (auth.loadProfile) await auth.loadProfile().catch(() => {})
    Object.keys(tests).forEach((k) => delete tests[k])
    await load()
  } catch (e) {
    ui.toast('切换失败，稍后重试')
  } finally {
    switching.value = false
  }
}

async function onTest(r) {
  const idx = Number(r.index == null ? 0 : r.index)
  tests[idx] = { text: '测速中', bad: false, busy: true }
  try {
    const d = await testLine(idx)
    if (d && d.status === 'success' && d.ok) {
      tests[idx] = { text: String(d.ms) + 'ms', bad: false, busy: false }
    } else {
      tests[idx] = { text: '超时', bad: true, busy: false }
    }
  } catch (e) {
    tests[idx] = { text: '超时', bad: true, busy: false }
  }
}

function idxOf(r) {
  return Number(r.index == null ? 0 : r.index)
}

onMounted(load)
</script>

<template>
  <div class="lines">
    <PageHero title="Emby 线路" subtitle="访问线路列表 · 点测速看是否可达" />

    <div v-if="canSwitch" class="src-row">
      <span class="src-lbl"><i class="fa-solid fa-server" aria-hidden="true" /> 当前 Emby</span>
      <div class="ep-seg">
        <button
          v-for="s in sourceList"
          :key="s.which"
          type="button"
          :class="{ 'is-active': Number((source || {}).which) === Number(s.which) }"
          :disabled="switching"
          @click="onSwitch(s.which)"
        >
          {{ s.label || (Number(s.which) === 2 ? '追新' : '常规') }}
        </button>
      </div>
    </div>

    <section class="ep-card card">
      <div class="card-hd">
        <span class="card-t"><i class="fa-solid fa-network-wired" aria-hidden="true" /> 线路列表</span>
        <span class="card-sub">{{ loading || failed ? '—' : `共 ${rows.length} 条` }}</span>
      </div>

      <div v-if="loading" class="empty">加载线路…</div>
      <div v-else-if="failed" class="empty">
        线路列表取不到，稍后重试
        <button type="button" class="ep-btn ep-btn--sm" @click="load">重新加载</button>
      </div>
      <div v-else-if="!rows.length" class="empty">后台还没有配置公网入口</div>
      <div v-else class="ln-list">
        <div v-for="r in rows" :key="idxOf(r)" class="ln-row" :class="{ first: idxOf(r) === 0 }">
          <div class="ln-main">
            <div class="ln-t">
              {{ r.name || '未命名线路' }}
              <span class="ln-tag" :class="{ mute: !r.main }">{{ r.main ? '主线路' : '备用' }}</span>
            </div>
            <div class="ln-s">{{ r.url || r.host || '' }}</div>
          </div>
          <span class="ln-ms" :class="{ bad: (tests[idxOf(r)] || {}).bad }">
            {{ (tests[idxOf(r)] || {}).text || '—' }}
          </span>
          <button
            type="button"
            class="ep-btn ep-btn--sm"
            :disabled="(tests[idxOf(r)] || {}).busy"
            @click="onTest(r)"
          >测速</button>
        </div>
      </div>
    </section>

    <p class="note">
      常规账号展示面板的「公网访问入口」线路；追新账号展示追新专属入口，通用账号可在此切换。<br />
      延迟为服务器侧测速，仅供参考；播放器里选线路以实际最快为准。
    </p>
  </div>
</template>

<style scoped>
.lines { max-width: 1080px; color: var(--j-ink); }
.src-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin: 12px 2px;
  padding: 10px 14px;
  border: 1px solid var(--j-line-soft);
  border-radius: 16px;
  background: var(--j-card);
}
.src-lbl { display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; font-weight: 700; color: var(--j-ink-2); }
.src-lbl i { color: var(--j-leaf-deep); }
.card { margin-top: 12px; padding: 14px 16px; }
.card-hd { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding-bottom: 10px; }
.card-t { display: inline-flex; align-items: center; gap: 6px; font-size: 14px; font-weight: 700; }
.card-t i { color: var(--j-leaf-deep); }
.card-sub { font-size: 11.5px; color: var(--j-ink-3); }
.empty { padding: 24px 0; text-align: center; font-size: 12.5px; color: var(--j-ink-3); display: flex; flex-direction: column; align-items: center; gap: 8px; }
.ln-list { display: flex; flex-direction: column; }
.ln-row { display: flex; align-items: center; gap: 10px; padding: 12px 2px; border-top: 1px solid var(--j-line-soft); }
.ln-row:first-child { border-top: none; }
.ln-main { flex: 1 1 auto; min-width: 0; }
.ln-t { display: flex; align-items: center; gap: 6px; font-size: 13.5px; font-weight: 700; color: var(--j-ink); }
.ln-tag { padding: 1px 7px; border-radius: 999px; font-size: 10px; font-weight: 700; background: var(--j-leaf-soft); color: var(--j-leaf-deep); }
.ln-tag.mute { background: var(--j-card-3); color: var(--j-ink-3); }
.ln-s { margin-top: 2px; font-size: 11.5px; color: var(--j-ink-3); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ln-ms { flex: 0 0 auto; min-width: 48px; text-align: right; font-size: 12px; font-weight: 800; color: var(--j-leaf-deep); font-variant-numeric: tabular-nums; }
.ln-ms.bad { color: var(--j-danger); }
.note { margin: 12px 4px 0; text-align: center; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.6; }
</style>
