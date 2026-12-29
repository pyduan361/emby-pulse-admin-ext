<script setup>
/**
 * 用户工单（管理端）：Bot 与网页面板提交的反馈都在这里处理。
 * 接口：GET /api/manage/tickets · POST /api/manage/tickets/action
 */
import { computed, onMounted, ref } from 'vue'
import ModalSheet from '../components/ModalSheet.vue'
import { useUiStore } from '../stores/ui'
import { fetchManageTickets, ticketAction } from '../api/admin'

const ui = useUiStore()

const TABS = [
  { key: '', label: '全部' },
  { key: '0', label: '待处理' },
  { key: '1', label: '处理中' },
  { key: '2', label: '已解决' },
  { key: '3', label: '已忽略' }
]
const STATUS = { 0: '待处理', 1: '处理中', 2: '已解决', 3: '已忽略' }
const STATUS_CLS = { 0: 'ep-badge--warn', 1: 'ep-badge--info', 2: 'ep-badge--ok', 3: '' }

const status = ref('')
const rows = ref([])
const counts = ref({})
const loading = ref(true)
const error = ref('')
const busy = ref(false)
const page = ref(1)
const pageSize = ref(12)

const doneOpen = ref(false)
const doneTarget = ref(null)
const doneReply = ref('')

const totalAll = computed(() => Object.values(counts.value).reduce((a, b) => a + Number(b || 0), 0))
const totalPages = computed(() => Math.max(1, Math.ceil(rows.value.length / pageSize.value)))
const pageRows = computed(() => rows.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value))

function countOf(key) {
  if (key === '') return totalAll.value
  return Number(counts.value[key] || counts.value[String(key)] || 0)
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const d = await fetchManageTickets(status.value)
    if (!d.ok) {
      error.value = d.message || '读取失败'
      rows.value = []
      return
    }
    rows.value = d.rows
    counts.value = d.counts || {}
    if (page.value > totalPages.value) page.value = totalPages.value
  } catch (e) {
    error.value = (e && e.message) || '网络异常，读取失败'
    rows.value = []
  } finally {
    loading.value = false
  }
}

function switchTab(key) {
  if (status.value === key) return
  status.value = key
  page.value = 1
  load()
}

function openDone(t) {
  doneTarget.value = t
  doneReply.value = ''
  doneOpen.value = true
}

async function act(t, action, reply = null) {
  if (busy.value) return
  if (action === 'reject' && !window.confirm('确认忽略该工单？')) return
  if (action === 'delete' && !window.confirm('确认删除该工单？不可恢复。')) return
  busy.value = true
  try {
    const d = await ticketAction(t.id, action, reply)
    ui.toast((d && d.message) || (d && d.status === 'success' ? '操作成功' : '操作失败'), d && d.status === 'success' ? 'success' : 'error')
    await load()
  } catch (e) {
    ui.toast((e && e.message) || '网络异常，操作失败', 'error')
  } finally {
    busy.value = false
  }
}

async function submitDone() {
  const t = doneTarget.value
  if (!t) return
  doneOpen.value = false
  await act(t, 'done', doneReply.value.trim())
}

onMounted(load)
</script>

<template>
  <div class="ta">
    <header class="head">
      <div class="head-t">
        <h1>用户工单</h1>
        <p>Bot 与网页面板提交的问题反馈都在这里，提交时已实时推送到管理员 Telegram</p>
      </div>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="loading" @click="load">
        <i class="fa-solid" :class="loading ? 'fa-spinner fa-spin' : 'fa-rotate-right'" aria-hidden="true" /> 刷新
      </button>
    </header>

    <div class="tabs">
      <button
        v-for="t in TABS"
        :key="t.key"
        type="button"
        class="tab"
        :class="{ on: status === t.key }"
        @click="switchTab(t.key)"
      >
        {{ t.label }} <span class="cnt ep-num">{{ countOf(t.key) }}</span>
      </button>
    </div>

    <div v-if="loading" class="grid">
      <div v-for="i in 4" :key="i" class="ep-skeleton sk" />
    </div>
    <div v-else-if="error" class="ep-card ep-empty">
      <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
      <span>{{ error }}</span>
    </div>
    <div v-else-if="!rows.length" class="ep-card ep-empty">
      <i class="fa-solid fa-inbox" aria-hidden="true" />
      <span>当前分类下暂无工单</span>
    </div>
    <div v-else class="grid">
      <article v-for="t in pageRows" :key="t.id" class="ep-card tk">
        <div>
          <div class="tk-top">
            <span class="tk-id ep-num">#TK{{ t.id }}</span>
            <span class="ep-badge" :class="STATUS_CLS[Number(t.status || 0)]">
              {{ t.status_label || STATUS[Number(t.status || 0)] || '待处理' }}
            </span>
          </div>
          <div class="tk-meta">
            <div><i class="fa-solid" :class="t.source === 'bot' ? 'fa-robot' : 'fa-globe'" aria-hidden="true" /> 来源：{{ t.source_label || '网页面板' }} · {{ t.category || '其他' }}</div>
            <div><i class="fa-solid fa-user" aria-hidden="true" /> {{ t.username || '未绑定用户' }}<template v-if="t.user_id">（UID {{ t.user_id }}）</template></div>
            <div><i class="fa-regular fa-clock" aria-hidden="true" /> {{ t.created_at || '' }}</div>
          </div>
          <p class="tk-content">{{ t.content || '' }}</p>
          <div v-if="t.admin_reply" class="tk-reply">
            <span class="reply-t">管理员回复</span>
            <p>{{ t.admin_reply }}</p>
          </div>
        </div>
        <div class="tk-acts">
          <button v-if="Number(t.status || 0) === 0" type="button" class="ep-btn ep-btn--sm" :disabled="busy" @click="act(t, 'process')">标记处理中</button>
          <button v-if="Number(t.status || 0) !== 2" type="button" class="ep-btn ep-btn--sm ep-btn--primary" :disabled="busy" @click="openDone(t)">已解决</button>
          <button v-if="Number(t.status || 0) !== 3" type="button" class="ep-btn ep-btn--sm" :disabled="busy" @click="act(t, 'reject')">忽略</button>
          <button type="button" class="del" title="删除" aria-label="删除工单" :disabled="busy" @click="act(t, 'delete')">
            <i class="fa-solid fa-trash" aria-hidden="true" />
          </button>
        </div>
      </article>
    </div>

    <div v-if="!loading && !error && rows.length > pageSize" class="pager">
      <button type="button" class="ep-btn ep-btn--sm" :disabled="page <= 1" @click="page--">上一页</button>
      <span class="pager-t">第 {{ page }}/{{ totalPages }} 页 · 共 {{ rows.length }} 条</span>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="page >= totalPages" @click="page++">下一页</button>
    </div>

    <ModalSheet v-model="doneOpen" title="标记为已解决" size="sm">
      <p class="sheet-tip">处理说明会显示给提交人，可留空。</p>
      <textarea v-model="doneReply" class="ep-input" rows="4" maxlength="500" placeholder="例如：已修复，请重新登录后重试" />
      <template #footer>
        <button type="button" class="ep-btn ep-btn--block" @click="doneOpen = false">取消</button>
        <button type="button" class="ep-btn ep-btn--primary ep-btn--block" :disabled="busy" @click="submitDone">确认已解决</button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.ta { max-width: 1180px; color: var(--j-ink); }
.head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.head h1 { font-family: var(--j-serif); font-size: 22px; font-weight: 700; }
.head p { margin-top: 4px; font-size: 12px; color: var(--j-ink-3); }

.tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
.tab {
  display: inline-flex; align-items: center; gap: 4px; height: 32px; padding: 0 14px;
  border: 1px solid var(--j-line); border-radius: 999px; background: var(--j-card);
  color: var(--j-ink-3); font-size: 12px; font-weight: 700;
}
.tab.on { background: var(--j-on-bg); color: var(--j-on-fg); border-color: transparent; }
.cnt { font-size: 11px; opacity: .75; }

.grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.sk { height: 168px; border-radius: var(--radius-card); }
.tk { display: flex; flex-direction: column; justify-content: space-between; padding: 16px; gap: 12px; }
.tk-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.tk-id { font-size: 13px; font-weight: 800; color: var(--j-leaf-deep); }
.tk-meta { margin: 8px 0; display: flex; flex-direction: column; gap: 3px; font-size: 11.5px; color: var(--j-ink-3); }
.tk-meta i { width: 14px; font-size: 10px; }
.tk-content {
  padding: 10px 12px; border-radius: 12px; background: var(--j-card-2);
  font-size: 13px; line-height: 1.65; color: var(--j-ink-2); white-space: pre-wrap; word-break: break-word;
}
.tk-reply { margin-top: 8px; padding: 10px 12px; border-radius: 12px; background: var(--j-leaf-soft); border: 1px solid var(--j-leaf-line); }
.reply-t { font-size: 11px; font-weight: 800; color: var(--j-leaf-deep); }
.tk-reply p { margin-top: 3px; font-size: 12.5px; line-height: 1.6; color: var(--j-ink); white-space: pre-wrap; word-break: break-word; }
.tk-acts { display: flex; align-items: center; justify-content: flex-end; gap: 8px; padding-top: 10px; border-top: 1px solid var(--j-line-soft); }
.del {
  width: 28px; height: 28px; border: 1px solid var(--j-line); border-radius: 999px;
  background: var(--j-card-2); color: var(--j-ink-4); font-size: 11px;
}
.del:hover { color: var(--j-danger); border-color: var(--j-danger-line, #f1c9c9); background: var(--j-danger-soft, #fdf0f0); }

.pager { display: flex; align-items: center; justify-content: center; gap: 12px; margin-top: 12px; }
.pager-t { font-size: 11.5px; color: var(--j-ink-3); }
.sheet-tip { margin-bottom: 8px; font-size: 12px; color: var(--j-ink-3); }

@media (max-width: 767px) {
  .grid { grid-template-columns: 1fr; }
}
</style>
