<script setup>
/**
 * 公告中心（管理端）：发布后门户立刻显示，可推送到 Telegram。
 * 接口：/api/announce/list · save · toggle · delete · push
 */
import { computed, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { useUiStore } from '../stores/ui'
import {
  deleteAnnouncement,
  fetchAnnouncements,
  pushAnnouncement,
  saveAnnouncement,
  toggleAnnouncement
} from '../api/admin'

const ui = useUiStore()

const LEVELS = [
  { key: 'info', label: '通知', icon: 'fa-circle-info' },
  { key: 'success', label: '好消息', icon: 'fa-circle-check' },
  { key: 'warn', label: '提醒', icon: 'fa-triangle-exclamation' },
  { key: 'danger', label: '重要', icon: 'fa-bullhorn' }
]
const levelMeta = (k) => LEVELS.find((x) => x.key === k) || LEVELS[0]

const rows = ref([])
const loading = ref(true)
const error = ref('')
const page = ref(1)
const pageSize = ref(10)
const busy = ref(false)

const editOpen = ref(false)
const saving = ref(false)
const form = reactive({
  id: null,
  title: '',
  content: '',
  level: 'info',
  enabled: '1',
  pinned: false,
  start_at: '',
  end_at: ''
})

const totalPages = computed(() => Math.max(1, Math.ceil(rows.value.length / pageSize.value)))
const pageRows = computed(() => rows.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value))

async function load() {
  loading.value = true
  error.value = ''
  try {
    const d = await fetchAnnouncements()
    if (!d.ok) throw new Error(d.message || '加载失败')
    rows.value = d.rows
    if (page.value > totalPages.value) page.value = totalPages.value
  } catch (e) {
    rows.value = []
    error.value = (e && e.message) || '加载失败'
  } finally {
    loading.value = false
  }
}

function openEdit(a) {
  const it = a || null
  form.id = it ? it.id : null
  form.title = it ? it.title || '' : ''
  form.content = it ? it.content || '' : ''
  form.level = it ? it.level || 'info' : 'info'
  form.enabled = it ? String(it.enabled) : '1'
  form.pinned = it ? it.pinned == 1 : false
  form.start_at = it && it.start_at ? String(it.start_at).slice(0, 16).replace(' ', 'T') : ''
  form.end_at = it && it.end_at ? String(it.end_at).slice(0, 16).replace(' ', 'T') : ''
  editOpen.value = true
}

async function doSave() {
  if (saving.value) return
  if (!form.title.trim() || !form.content.trim()) {
    ui.toast('标题和正文都要填', 'error')
    return
  }
  saving.value = true
  try {
    const d = await saveAnnouncement({
      id: form.id ? Number(form.id) : null,
      title: form.title.trim(),
      content: form.content.trim(),
      level: form.level,
      pinned: form.pinned ? 1 : 0,
      enabled: parseInt(form.enabled, 10),
      start_at: form.start_at || '',
      end_at: form.end_at || ''
    })
    if (!(d && d.status === 'success')) throw new Error((d && d.message) || '保存失败')
    editOpen.value = false
    ui.toast('已保存', 'success')
    await load()
  } catch (e) {
    ui.toast((e && e.message) || '保存失败', 'error')
  } finally {
    saving.value = false
  }
}

async function toggleOne(a) {
  if (busy.value) return
  busy.value = true
  try {
    const d = await toggleAnnouncement(a.id)
    if (!(d && d.status === 'success')) throw new Error((d && d.message) || '操作失败')
    await load()
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  } finally {
    busy.value = false
  }
}

async function delOne(a) {
  if (!window.confirm(`删除公告「${a.title}」？删除后不可恢复。`)) return
  try {
    const d = await deleteAnnouncement(a.id)
    if (!(d && d.status === 'success')) throw new Error((d && d.message) || '删除失败')
    ui.toast('已删除', 'success')
    await load()
  } catch (e) {
    ui.toast((e && e.message) || '删除失败', 'error')
  }
}

async function pushOne(a) {
  if (!window.confirm('推送到 TG 频道/群？会发一条纯文字公告。')) return
  try {
    const d = await pushAnnouncement(a.id)
    ui.toast((d && d.message) || (d && d.status === 'success' ? '已推送' : '推送失败'), d && d.status === 'success' ? 'success' : 'error')
    await load()
  } catch (e) {
    ui.toast((e && e.message) || '推送失败', 'error')
  }
}

onMounted(load)
</script>

<template>
  <div class="an">
    <PageHero
      title="公告中心"
      eyebrow="ANNOUNCE"
      subtitle="发布后门户立刻显示；想发群就点「推送到 TG」，不用再手打一遍"
    >
      <template #actions>
        <button type="button" class="hero-btn" :disabled="loading" @click="load">
          <i class="fa-solid fa-rotate" aria-hidden="true" /> 刷新
        </button>
        <button type="button" class="hero-btn solid" @click="openEdit()">
          <i class="fa-solid fa-plus" aria-hidden="true" /> 新建公告
        </button>
      </template>
    </PageHero>

    <div v-if="loading" class="list">
      <div v-for="i in 3" :key="i" class="ep-skeleton sk" />
    </div>
    <div v-else-if="error" class="ep-card ep-empty">
      <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
      <span>{{ error }}</span>
    </div>
    <div v-else-if="!rows.length" class="ep-card ep-empty">
      <i class="fa-regular fa-bell" aria-hidden="true" />
      <span>还没有公告，点右上角「新建公告」</span>
    </div>
    <div v-else class="list">
      <article v-for="a in pageRows" :key="a.id" class="ep-card item">
        <div class="it-main">
          <i class="fa-solid lv-ic" :class="[levelMeta(a.level).icon, 'lv-' + (a.level || 'info')]" aria-hidden="true" />
          <div class="it-body">
            <div class="it-top">
              <span class="it-title">{{ a.title }}</span>
              <span v-if="a.pinned == 1" class="ep-badge ep-badge--warn"><i class="fa-solid fa-thumbtack" aria-hidden="true" /> 置顶</span>
              <span class="ep-badge" :class="a.enabled == 1 ? 'ep-badge--ok' : ''">{{ a.enabled == 1 ? '上线' : '下线' }}</span>
              <span class="ep-badge">{{ levelMeta(a.level).label }}</span>
            </div>
            <p class="it-content">{{ a.content }}</p>
            <div class="it-meta">
              {{ a.created_at || '' }}<template v-if="a.created_by"> · {{ a.created_by }}</template>
              <template v-if="a.pushed_at"> · 已推 {{ a.pushed_at }} ×{{ a.push_count || 1 }}</template>
            </div>
          </div>
        </div>
        <div class="it-acts">
          <button type="button" class="ep-btn ep-btn--sm act-tg" @click="pushOne(a)">
            <i class="fa-brands fa-telegram" aria-hidden="true" /> 推送到 TG
          </button>
          <button type="button" class="ep-btn ep-btn--sm" @click="openEdit(a)">编辑</button>
          <button type="button" class="ep-btn ep-btn--sm" :disabled="busy" @click="toggleOne(a)">{{ a.enabled == 1 ? '下线' : '上线' }}</button>
          <button type="button" class="del" @click="delOne(a)">删除</button>
        </div>
      </article>
    </div>

    <div v-if="!loading && !error && rows.length > pageSize" class="pager">
      <button type="button" class="ep-btn ep-btn--sm" :disabled="page <= 1" @click="page--">上一页</button>
      <span class="pager-t">第 {{ page }}/{{ totalPages }} 页 · 共 {{ rows.length }} 条</span>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="page >= totalPages" @click="page++">下一页</button>
    </div>

    <ModalSheet v-model="editOpen" :title="form.id ? '编辑公告' : '新建公告'" size="md">
      <div class="fm">
        <div class="field">
          <label class="ep-label">标题</label>
          <input v-model="form.title" class="ep-input" maxlength="80" placeholder="如：本周六凌晨 1 点维护" />
        </div>
        <div class="field">
          <label class="ep-label">正文</label>
          <textarea v-model="form.content" class="ep-input" rows="5" maxlength="2000" placeholder="维护原因、影响范围、恢复时间…" />
        </div>
        <div class="grid2">
          <div class="field">
            <label class="ep-label">级别</label>
            <select v-model="form.level" class="ep-input">
              <option v-for="l in LEVELS" :key="l.key" :value="l.key">{{ l.label }}</option>
            </select>
          </div>
          <div class="field">
            <label class="ep-label">状态</label>
            <select v-model="form.enabled" class="ep-input">
              <option value="1">上线</option>
              <option value="0">草稿 / 下线</option>
            </select>
          </div>
        </div>
        <div class="grid2">
          <div class="field">
            <label class="ep-label">开始时间（选填）</label>
            <input v-model="form.start_at" class="ep-input" type="datetime-local" />
          </div>
          <div class="field">
            <label class="ep-label">结束时间（选填）</label>
            <input v-model="form.end_at" class="ep-input" type="datetime-local" />
          </div>
        </div>
        <label class="pin">
          <input v-model="form.pinned" type="checkbox" />
          <span>置顶（门户排最前）</span>
        </label>
      </div>
      <template #footer>
        <button type="button" class="ep-btn ep-btn--block" @click="editOpen = false">取消</button>
        <button type="button" class="ep-btn ep-btn--primary ep-btn--block" :disabled="saving" @click="doSave">
          {{ saving ? '保存中…' : '保存' }}
        </button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.an { max-width: 1100px; color: var(--j-ink); }
.hero-btn {
  display: inline-flex; align-items: center; gap: 6px; height: 34px; padding: 0 16px;
  border: 1px solid rgba(255, 255, 255, .28); border-radius: 999px; background: rgba(255, 255, 255, .14);
  color: #FBF7EE; font-size: 12.5px; font-weight: 700;
}
.hero-btn:hover { background: rgba(255, 255, 255, .24); }
.hero-btn.solid { background: rgba(255, 255, 255, .92); color: #1E241F; border-color: transparent; }

.list { display: flex; flex-direction: column; gap: 10px; }
.sk { height: 120px; border-radius: var(--radius-card); }
.item { padding: 16px; }
.it-main { display: flex; gap: 10px; }
.lv-ic { margin-top: 3px; font-size: 16px; }
.lv-info { color: var(--j-leaf-deep); }
.lv-success { color: #16a34a; }
.lv-warn { color: var(--j-warn); }
.lv-danger { color: var(--j-danger); }
.it-body { min-width: 0; flex: 1 1 auto; }
.it-top { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.it-title { font-size: 15px; font-weight: 800; }
.it-content { margin-top: 6px; font-size: 12.5px; line-height: 1.65; color: var(--j-ink-2); white-space: pre-wrap; word-break: break-word; }
.it-meta { margin-top: 8px; font-size: 11px; color: var(--j-ink-4); }
.it-acts { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--j-line-soft); }
.act-tg { background: var(--j-leaf-soft); color: var(--j-leaf-deep); border-color: var(--j-leaf-line); }
.del { height: 30px; padding: 0 12px; border: 0; border-radius: 999px; background: transparent; color: var(--j-danger); font-size: 12px; font-weight: 700; }
.del:hover { background: var(--j-danger-soft, #fdf0f0); }

.pager { display: flex; align-items: center; justify-content: center; gap: 12px; margin-top: 12px; }
.pager-t { font-size: 11.5px; color: var(--j-ink-3); }

.fm { display: flex; flex-direction: column; gap: 12px; }
.field .ep-input { width: 100%; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.pin { display: inline-flex; align-items: center; gap: 8px; font-size: 13px; font-weight: 700; color: var(--j-ink-2); }
.pin input { width: 16px; height: 16px; accent-color: var(--j-leaf-deep); }

@media (max-width: 560px) {
  .grid2 { grid-template-columns: 1fr; }
}
</style>
