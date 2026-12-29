<script setup>
/**
 * 卡密管理（管理端）：批量生成一次性兑换码并跟踪使用/作废情况。
 * 接口：/api/cards · stats · gen · void · export
 */
import { computed, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { useUiStore } from '../stores/ui'
import { cardsExportUrl, fetchCardStats, fetchCards, genCards, voidCards } from '../api/admin'

const ui = useUiStore()

const DEFAULT_DAYS = 30
const DEFAULT_PREFIX = 'ML'
const KINDS = [
  { key: 'renew', label: '续期', sub: '延长有效期', valLabel: '天数', val: DEFAULT_DAYS },
  { key: 'quota', label: '求片额度', sub: '加次数', valLabel: '次数', val: 10 },
  { key: 'invite', label: '邀请码', sub: '发注册码', valLabel: '每张发几个码', val: 1 }
]

const stats = ref({})
const rows = ref([])
const loading = ref(true)
const error = ref('')
const page = ref(1)
const pageSize = ref(20)
const filterStatus = ref('all')
const keyword = ref('')

const genOpen = ref(false)
const genBusy = ref(false)
const gen = reactive({
  kind: 'renew',
  count: 10,
  value: DEFAULT_DAYS,
  prefix: DEFAULT_PREFIX,
  note: ''
})
const genResult = reactive({ show: false, codes: [], tip: '' })

const kindMeta = computed(() => KINDS.find((k) => k.key === gen.kind) || KINDS[0])
const totalPages = computed(() => Math.max(1, Math.ceil(rows.value.length / pageSize.value)))
const pageRows = computed(() => rows.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value))
const exportHref = computed(() => cardsExportUrl(filterStatus.value, keyword.value.trim()))

function valueText(c) {
  if (c.kind === 'renew') return `${c.days} 天`
  if (c.kind === 'quota') return `${c.quota} 次`
  return `${c.days} 天 / ${c.quota || 30} 个码`
}
function statusBadge(c) {
  if (c.status == 1) return { cls: 'ep-badge--ok', text: '已使用' }
  if (c.status == 2) return { cls: 'ep-badge--danger', text: '已作废' }
  return { cls: 'ep-badge--warn', text: '未使用' }
}

async function loadStats() {
  try {
    stats.value = await fetchCardStats()
  } catch (e) {
    /* 统计失败不阻塞列表 */
  }
}

async function loadCards() {
  loading.value = true
  error.value = ''
  try {
    const d = await fetchCards(filterStatus.value, keyword.value.trim())
    if (!d.ok) throw new Error(d.message || '加载失败')
    rows.value = d.rows
    page.value = 1
  } catch (e) {
    rows.value = []
    error.value = (e && e.message) || '加载失败'
  } finally {
    loading.value = false
  }
}

function loadAll() {
  loadStats()
  loadCards()
}

function openGen() {
  gen.kind = 'renew'
  gen.count = 10
  gen.value = DEFAULT_DAYS
  gen.prefix = DEFAULT_PREFIX
  gen.note = ''
  genResult.show = false
  genResult.codes = []
  genResult.tip = ''
  genOpen.value = true
}

function pickKind(k) {
  gen.kind = k.key
  gen.value = k.val
}

async function doGen() {
  if (genBusy.value) return
  const count = parseInt(gen.count || '0', 10)
  const val = parseInt(gen.value || '0', 10)
  if (!count || count < 1) { ui.toast('数量至少 1', 'error'); return }
  if (count > 500) { ui.toast('一次最多生成 500 张', 'error'); return }
  const payload = {
    kind: gen.kind,
    count,
    days: gen.kind === 'renew' ? val : (gen.kind === 'invite' ? 30 : 0),
    quota: gen.kind === 'quota' ? val : (gen.kind === 'invite' ? val : 0),
    note: gen.note,
    prefix: gen.prefix
  }
  genBusy.value = true
  try {
    const d = await genCards(payload)
    if (!(d && d.status === 'success')) throw new Error((d && d.message) || '生成失败')
    const codes = (d.data && d.data.codes) || []
    genResult.codes = codes
    genResult.tip = `${d.message || ''} · 批次 ${(d.data && d.data.batch) || ''}`
    genResult.show = true
    ui.toast(d.message || '已生成', 'success')
    loadAll()
  } catch (e) {
    ui.toast((e && e.message) || '生成失败', 'error')
  } finally {
    genBusy.value = false
  }
}

async function copyText(text, okMsg) {
  try {
    await navigator.clipboard.writeText(text)
    ui.toast(okMsg, 'success')
  } catch (e) {
    ui.toast('复制失败，请手动复制', 'error')
  }
}

async function voidOne(c) {
  if (!window.confirm(`确定作废卡密 ${c.code}？作废后不可恢复。`)) return
  try {
    const d = await voidCards([c.code])
    if (!(d && d.status === 'success')) throw new Error((d && d.message) || '作废失败')
    ui.toast('已作废', 'success')
    loadAll()
  } catch (e) {
    ui.toast((e && e.message) || '作废失败', 'error')
  }
}

onMounted(loadAll)
</script>

<template>
  <div class="cd">
    <PageHero
      title="卡密管理"
      eyebrow="CARDS"
      subtitle="批量生成一次性兑换码，用户在网页或 TG 里自助续期 / 加额度 / 领注册码"
    >
      <template #actions>
        <button type="button" class="hero-btn" :disabled="loading" @click="loadAll">
          <i class="fa-solid fa-rotate" aria-hidden="true" /> 刷新
        </button>
        <a class="hero-btn" :href="exportHref">
          <i class="fa-solid fa-file-csv" aria-hidden="true" /> 导出 CSV
        </a>
        <button type="button" class="hero-btn solid" @click="openGen">
          <i class="fa-solid fa-ticket" aria-hidden="true" /> 生成卡密
        </button>
      </template>
    </PageHero>

    <div class="stats">
      <div class="ep-card st">
        <span class="st-k">累计生成</span>
        <b class="st-v">{{ stats.total || 0 }}</b>
      </div>
      <div class="ep-card st">
        <span class="st-k">未使用</span>
        <b class="st-v is-leaf">{{ stats.unused || 0 }}</b>
      </div>
      <div class="ep-card st">
        <span class="st-k">已使用</span>
        <b class="st-v is-ok">{{ stats.used || 0 }}</b>
      </div>
      <div class="ep-card st">
        <span class="st-k">已作废</span>
        <b class="st-v is-mute">{{ stats.voided || 0 }}</b>
      </div>
    </div>

    <section class="ep-card list-card">
      <div class="bar">
        <h2><i class="fa-solid fa-ticket-simple" aria-hidden="true" /> 卡密列表</h2>
        <select v-model="filterStatus" class="ep-input sm" @change="loadCards">
          <option value="all">全部状态</option>
          <option value="0">未使用</option>
          <option value="1">已使用</option>
          <option value="2">已作废</option>
        </select>
        <input
          v-model="keyword"
          class="ep-input sm kw"
          placeholder="搜卡密 / 备注 / 使用者"
          @keyup.enter="loadCards"
        />
        <button type="button" class="ep-btn ep-btn--sm ep-btn--primary" @click="loadCards">筛选</button>
      </div>

      <div v-if="loading" class="body">
        <div v-for="i in 4" :key="i" class="ep-skeleton sk" />
      </div>
      <div v-else-if="error" class="ep-empty">
        <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
        <span>{{ error }}</span>
      </div>
      <div v-else-if="!rows.length" class="ep-empty">
        <i class="fa-solid fa-ticket" aria-hidden="true" />
        <span>还没有卡密，点右上角「生成卡密」</span>
      </div>
      <div v-else class="body">
        <div v-for="c in pageRows" :key="c.code" class="row">
          <div class="row-main">
            <div class="row-top">
              <span class="code ep-num">{{ c.code }}</span>
              <span class="ep-badge" :class="statusBadge(c).cls">{{ statusBadge(c).text }}</span>
            </div>
            <div class="row-sub">
              {{ c.kind_label }} · {{ valueText(c) }} ·
              <template v-if="c.status == 1">使用者 {{ c.used_by_name || c.used_by || '-' }} · {{ c.used_at || '' }}</template>
              <template v-else>创建 {{ c.created_at || '' }}<template v-if="c.note"> · {{ c.note }}</template></template>
            </div>
          </div>
          <button type="button" class="ic" title="复制卡密" aria-label="复制卡密" @click="copyText(c.code, '已复制 ' + c.code)">
            <i class="fa-solid fa-copy" aria-hidden="true" />
          </button>
          <button v-if="c.status == 0" type="button" class="void" @click="voidOne(c)">作废</button>
        </div>
      </div>
    </section>

    <div v-if="!loading && !error && rows.length > pageSize" class="pager">
      <button type="button" class="ep-btn ep-btn--sm" :disabled="page <= 1" @click="page--">上一页</button>
      <span class="pager-t">第 {{ page }}/{{ totalPages }} 页 · 共 {{ rows.length }} 条</span>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="page >= totalPages" @click="page++">下一页</button>
    </div>

    <ModalSheet v-model="genOpen" title="生成卡密" size="md">
      <div class="gen">
        <div class="field">
          <label class="ep-label">类型</label>
          <div class="kinds">
            <button
              v-for="k in KINDS"
              :key="k.key"
              type="button"
              class="kind"
              :class="{ on: gen.kind === k.key }"
              @click="pickKind(k)"
            >
              {{ k.label }}
              <span>{{ k.sub }}</span>
            </button>
          </div>
        </div>
        <div class="grid2">
          <div class="field">
            <label class="ep-label">数量（最多 500）</label>
            <input v-model="gen.count" class="ep-input" type="number" min="1" max="500" />
          </div>
          <div class="field">
            <label class="ep-label">{{ kindMeta.valLabel }}</label>
            <input v-model="gen.value" class="ep-input" type="number" min="1" />
          </div>
        </div>
        <div class="grid2">
          <div class="field">
            <label class="ep-label">前缀</label>
            <input v-model="gen.prefix" class="ep-input ep-num" maxlength="6" />
          </div>
          <div class="field">
            <label class="ep-label">备注（选填）</label>
            <input v-model="gen.note" class="ep-input" placeholder="如：双十一活动" />
          </div>
        </div>
        <div v-if="genResult.show" class="result">
          <div class="result-top">
            <span>{{ genResult.tip }}</span>
            <button type="button" class="copy-all" @click="copyText(genResult.codes.join('\n'), '已复制全部卡密')">
              <i class="fa-solid fa-copy" aria-hidden="true" /> 复制全部
            </button>
          </div>
          <textarea class="ep-input ep-num" rows="6" readonly :value="genResult.codes.join('\n')" />
        </div>
      </div>
      <template #footer>
        <button type="button" class="ep-btn ep-btn--block" @click="genOpen = false">关闭</button>
        <button type="button" class="ep-btn ep-btn--primary ep-btn--block" :disabled="genBusy" @click="doGen">
          {{ genBusy ? '生成中…' : '生成' }}
        </button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.cd { max-width: 1180px; color: var(--j-ink); }
.hero-btn {
  display: inline-flex; align-items: center; gap: 6px; height: 34px; padding: 0 16px;
  border: 1px solid rgba(255, 255, 255, .28); border-radius: 999px; background: rgba(255, 255, 255, .14);
  color: #FBF7EE; font-size: 12.5px; font-weight: 700; text-decoration: none;
}
.hero-btn:hover { background: rgba(255, 255, 255, .24); }
.hero-btn.solid { background: rgba(255, 255, 255, .92); color: #1E241F; border-color: transparent; }

.stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 12px; }
.st { padding: 14px 16px; display: flex; flex-direction: column; gap: 4px; }
.st-k { font-size: 11.5px; font-weight: 700; color: var(--j-ink-4); }
.st-v { font-size: 24px; font-weight: 800; font-variant-numeric: tabular-nums; }
.st-v.is-leaf { color: var(--j-leaf-deep); }
.st-v.is-ok { color: #16a34a; }
.st-v.is-mute { color: var(--j-ink-4); }

.list-card { padding: 0; overflow: hidden; }
.bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 14px 16px; border-bottom: 1px solid var(--j-line-soft); }
.bar h2 { margin-right: auto; display: inline-flex; align-items: center; gap: 6px; font-size: 14px; font-weight: 800; }
.bar h2 i { color: var(--j-leaf-deep); font-size: 12px; }
.ep-input.sm { height: 34px; padding: 0 10px; font-size: 12px; width: auto; }
.ep-input.kw { width: 200px; }

.body { display: flex; flex-direction: column; }
.sk { height: 56px; margin: 8px 16px; border-radius: 12px; }
.row { display: flex; align-items: center; gap: 8px; padding: 12px 16px; border-bottom: 1px solid var(--j-line-soft); }
.row:last-child { border-bottom: 0; }
.row-main { min-width: 0; flex: 1 1 auto; }
.row-top { display: flex; align-items: center; gap: 8px; }
.code { font-size: 13px; font-weight: 800; letter-spacing: .03em; }
.row-sub { margin-top: 4px; font-size: 11px; color: var(--j-ink-4); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ic {
  flex: 0 0 auto; width: 30px; height: 30px; border: 1px solid var(--j-line); border-radius: 999px;
  background: var(--j-card-2); color: var(--j-ink-3); font-size: 11px;
}
.ic:hover { color: var(--j-ink); }
.void {
  flex: 0 0 auto; height: 30px; padding: 0 12px; border: 0; border-radius: 999px;
  background: transparent; color: var(--j-danger); font-size: 12px; font-weight: 700;
}
.void:hover { background: var(--j-danger-soft, #fdf0f0); }

.pager { display: flex; align-items: center; justify-content: center; gap: 12px; margin-top: 12px; }
.pager-t { font-size: 11.5px; color: var(--j-ink-3); }

.gen { display: flex; flex-direction: column; gap: 12px; }
.field .ep-input { width: 100%; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.kinds { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
.kind {
  display: flex; flex-direction: column; align-items: center; gap: 2px; padding: 10px 6px;
  border: 1px solid var(--j-line); border-radius: 12px; background: var(--j-card-2);
  color: var(--j-ink-2); font-size: 12.5px; font-weight: 800;
}
.kind span { font-size: 10px; font-weight: 400; color: var(--j-ink-4); }
.kind.on { border-color: var(--j-leaf-deep); background: var(--j-leaf-soft); color: var(--j-leaf-deep); }
.result { padding: 12px; border-radius: 14px; background: var(--j-card-2); border: 1px solid var(--j-line-soft); }
.result-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; font-size: 11.5px; font-weight: 700; color: var(--j-ink-3); }
.copy-all { border: 0; background: transparent; color: var(--j-leaf-deep); font-size: 12px; font-weight: 700; }
.result .ep-input { height: auto; padding: 8px 10px; line-height: 1.6; resize: vertical; }

@media (max-width: 767px) {
  .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .ep-input.kw { width: 100%; flex: 1 1 auto; }
  .grid2 { grid-template-columns: 1fr; }
}
</style>
