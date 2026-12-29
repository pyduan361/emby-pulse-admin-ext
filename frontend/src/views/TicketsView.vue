<script setup>
/**
 * 工单反馈（会员）：提交问题 + 查看自己提交过的工单进度。
 * 接口：GET /api/tickets/my · POST /api/tickets/submit
 */
import { computed, onMounted, ref } from 'vue'
import * as api from '../api'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()

const CATEGORIES = ['账号问题', '播放问题', '求片问题', '茉莉币/签到', '其他']
const MAX_LEN = 1000
const STATUS_STYLE = {
  0: { label: '待处理', cls: 'ep-badge--warn' },
  1: { label: '处理中', cls: 'ep-badge--info' },
  2: { label: '已解决', cls: 'ep-badge--ok' },
  3: { label: '已忽略', cls: '' }
}

const category = ref('账号问题')
const content = ref('')
const busy = ref(false)
const error = ref('')
const loading = ref(true)
const tickets = ref([])

const remain = computed(() => MAX_LEN - content.value.length)

function statusOf(t) {
  const s = Number(t.status || 0)
  return STATUS_STYLE[s] || { label: t.status_label || '未知', cls: '' }
}

async function load() {
  loading.value = true
  try {
    const d = await api.fetchMyTickets()
    if (d && d.status === 'success') tickets.value = d.data || []
  } catch (e) {
    /* 列表读取失败不阻塞提交 */
  } finally {
    loading.value = false
  }
}

async function submit() {
  if (busy.value) return
  const text = content.value.trim()
  if (!text) { error.value = '请填写问题描述'; return }
  if (text.length > MAX_LEN) { error.value = `问题描述最多 ${MAX_LEN} 字`; return }
  busy.value = true
  error.value = ''
  try {
    const d = await api.submitTicket(category.value, text)
    if (d && d.status === 'success') {
      ui.toast(d.message || '工单已提交', 'success')
      content.value = ''
      await load()
    } else {
      error.value = (d && d.message) || '提交失败，请稍后再试'
    }
  } catch (e) {
    error.value = (e && e.message) || '网络异常，请稍后再试'
  } finally {
    busy.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="tk-page">
    <header class="page-head">
      <p class="eyebrow"><span class="eyebrow-dot" /> FEEDBACK</p>
      <h1>工单反馈</h1>
      <p class="head-sub">遇到问题先提工单，管理员处理后会在这里回复</p>
    </header>

    <div class="cols">
      <section class="ep-card form-card">
        <div class="card-t">提交新工单</div>
        <div class="card-s">描述越具体，处理越快（最多 {{ MAX_LEN }} 字）</div>

        <div class="cats" role="radiogroup" aria-label="问题分类">
          <button
            v-for="c in CATEGORIES"
            :key="c"
            type="button"
            class="cat"
            :class="{ 'is-on': category === c }"
            role="radio"
            :aria-checked="category === c"
            @click="category = c"
          >
            {{ c }}
          </button>
        </div>

        <label class="ep-label" for="tkContent">问题描述</label>
        <textarea
          id="tkContent"
          v-model="content"
          class="ep-input"
          rows="6"
          :maxlength="MAX_LEN"
          placeholder="例如：某台设备播放时提示… 请附上时间、播放器名称和报错文字"
          :disabled="busy"
        />
        <div class="counter" :class="{ 'is-over': remain < 0 }">还可输入 {{ Math.max(0, remain) }} 字</div>

        <p class="err" role="alert">{{ error }}</p>

        <button type="button" class="ep-btn ep-btn--primary ep-btn--lg ep-btn--block" :disabled="busy || !content.trim()" @click="submit">
          <i v-if="busy" class="fa-solid fa-spinner fa-spin" aria-hidden="true" />
          {{ busy ? '提交中…' : '提交工单' }}
        </button>
      </section>

      <section class="list-col">
        <div class="list-hd">
          <span class="card-t">我的工单</span>
          <span class="ep-badge">{{ tickets.length }} 条</span>
        </div>

        <div v-if="loading" class="tk-list">
          <div v-for="i in 3" :key="i" class="ep-skeleton tk-sk" />
        </div>
        <div v-else-if="!tickets.length" class="ep-card ep-empty">
          <i class="fa-solid fa-inbox" aria-hidden="true" />
          <span>还没有提交过工单</span>
        </div>
        <div v-else class="tk-list">
          <article v-for="t in tickets" :key="t.id" class="ep-card tk-item">
            <header class="tk-top">
              <span class="tk-id ep-num">#{{ t.id }}</span>
              <span class="ep-badge">{{ t.category }}</span>
              <span class="ep-badge" :class="statusOf(t).cls">{{ statusOf(t).label }}</span>
              <span class="tk-time ep-num">{{ String(t.created_at || '').slice(0, 16) }}</span>
            </header>
            <p class="tk-content">{{ t.content }}</p>
            <div v-if="t.admin_reply" class="tk-reply">
              <span class="reply-t"><i class="fa-solid fa-reply" aria-hidden="true" /> 管理员回复</span>
              <p class="reply-c">{{ t.admin_reply }}</p>
            </div>
            <div class="tk-meta">{{ t.source_label || '网页面板' }} · {{ String(t.updated_at || t.created_at || '').slice(0, 16) }}</div>
          </article>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.tk-page { max-width: 1080px; margin: 0 auto; }
.page-head { margin-bottom: 16px; }
.eyebrow { display: inline-flex; align-items: center; gap: 6px; font-size: 10.5px; font-weight: 700; letter-spacing: .14em; color: var(--j-ink-3); }
.eyebrow-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--j-leaf); }
.page-head h1 { margin-top: 4px; font-family: var(--j-serif); font-size: 26px; font-weight: 700; }
.head-sub { margin-top: 5px; font-size: 12.5px; color: var(--j-ink-3); }

.cols { display: grid; grid-template-columns: 1fr; gap: 16px; align-items: start; }

.form-card { padding: 18px 16px 18px; }
.card-t { font-size: 14px; font-weight: 800; color: var(--j-ink); }
.card-s { margin: 3px 0 12px; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.6; }

.cats { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }
.cat {
  padding: 6px 12px;
  border: 1px solid var(--j-leaf-line);
  border-radius: 999px;
  background: var(--j-card);
  color: var(--j-ink);
  font-size: 12px;
  font-weight: 700;
  transition: background .16s ease, color .16s ease, border-color .16s ease;
}
.cat.is-on { background: var(--j-on-bg); border-color: transparent; color: var(--j-on-fg); }

.counter { margin-top: 6px; text-align: right; font-size: 11px; color: var(--j-ink-4); }
.counter.is-over { color: var(--j-danger); }
.err { min-height: 18px; margin: 6px 0 8px; font-size: 12.5px; font-weight: 600; color: var(--j-danger); }

.list-hd { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
.tk-list { display: flex; flex-direction: column; gap: 10px; }
.tk-sk { height: 96px; border-radius: var(--radius-card); }

.tk-item { padding: 14px 16px; }
.tk-top { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.tk-id { font-size: 12px; font-weight: 800; color: var(--j-ink-2); }
.tk-time { margin-left: auto; font-size: 11px; color: var(--j-ink-4); white-space: nowrap; }
.tk-content { margin-top: 9px; font-size: 13px; line-height: 1.65; color: var(--j-ink-2); white-space: pre-wrap; word-break: break-word; }
.tk-reply {
  margin-top: 10px;
  padding: 10px 12px;
  border: 1px solid var(--j-leaf-line);
  border-radius: 12px;
  background: var(--j-leaf-soft);
}
.reply-t { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; font-weight: 800; color: var(--j-leaf-deep); }
.reply-c { margin-top: 4px; font-size: 12.5px; line-height: 1.6; color: var(--j-ink); white-space: pre-wrap; word-break: break-word; }
.tk-meta { margin-top: 9px; font-size: 11px; color: var(--j-ink-4); }

@media (min-width: 900px) {
  .cols { grid-template-columns: 380px minmax(0, 1fr); gap: 20px; }
  .form-card { position: sticky; top: 20px; }
}
</style>
