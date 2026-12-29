<script setup>
import { onMounted, ref } from 'vue'
import { fetchCoinLogs, fetchIdentity } from '../api'

const logs = ref([])
const balance = ref(null)
const loading = ref(true)
const failed = ref(false)

function coinLogTime(s) {
  s = String(s || '')
  return s.length >= 16 ? s.slice(5, 16) : s
}

async function load() {
  loading.value = true
  failed.value = false
  try {
    const d = await fetchCoinLogs()
    if (!d || d.status !== 'success') throw new Error('bad')
    logs.value = Array.isArray(d.data) ? d.data : []
    if (logs.value.length && logs.value[0].balance != null) {
      balance.value = logs.value[0].balance
    }
  } catch (e) {
    failed.value = true
    return
  } finally {
    loading.value = false
  }
  if (balance.value == null) {
    try {
      const id = await fetchIdentity()
      if (id && id.status === 'success' && id.data && id.data.coins != null) {
        balance.value = id.data.coins
      }
    } catch (e) { /* 余额取不到就显示占位 */ }
  }
}

onMounted(load)
</script>

<template>
  <div class="coins">
    <header class="hero">
      <h1>茉莉币</h1>
      <p>余额与最近收支流水</p>
    </header>

    <section class="ep-card card">
      <div class="sum">
        <span>当前余额</span>
        <b>{{ balance == null ? '—' : balance }}</b>
      </div>

      <div v-if="loading" class="empty">加载中…</div>
      <div v-else-if="failed" class="empty">
        流水读取失败，稍后再试
        <button type="button" class="ep-btn ep-btn--sm retry" @click="load">重新加载</button>
      </div>
      <div v-else-if="!logs.length" class="empty">还没有茉莉币收支记录</div>
      <div v-else class="logs">
        <div v-for="(x, i) in logs" :key="i" class="log-row">
          <span class="log-ic" :class="{ out: Number(x.amount || 0) < 0 }">
            <i class="fa-solid" :class="Number(x.amount || 0) < 0 ? 'fa-arrow-up' : 'fa-arrow-down'" aria-hidden="true" />
          </span>
          <div class="log-main">
            <div class="log-t">{{ x.action || '茉莉币变动' }}</div>
            <div class="log-time">{{ coinLogTime(x.created_at) }} · 余额 {{ x.balance == null ? '—' : x.balance }}</div>
          </div>
          <div class="log-amt" :class="{ minus: Number(x.amount || 0) < 0 }">
            {{ Number(x.amount || 0) > 0 ? '+' : '' }}{{ Number(x.amount || 0) }}
          </div>
        </div>
      </div>
    </section>

    <p class="note">仅显示最近 50 条记录；签到、求片、商城兑换、勋章奖励与管理员调整都会记入流水。</p>
  </div>
</template>

<style scoped>
.coins { max-width: 1080px; color: var(--j-ink); }
.hero {
  position: relative;
  overflow: hidden;
  padding: 20px 18px 22px;
  background: linear-gradient(135deg, var(--j-ink) 0%, var(--j-leaf-deep) 100%);
  color: #FBF7EE;
  border-radius: 24px;
  margin-bottom: 12px;
}
.hero h1 { margin: 0; font-size: 26px; font-weight: 700; line-height: 1.1; }
.hero p { margin: 8px 0 0; font-size: 13px; color: rgba(255, 255, 255, .8); }
.card { padding: 14px 16px; }
.sum {
  display: flex; align-items: center; justify-content: space-between;
  padding: 12px 14px; border-radius: 14px; background: var(--j-card-3); margin-bottom: 10px;
}
.sum span { font-size: 12.5px; color: var(--j-ink-3); }
.sum b { font-size: 24px; font-weight: 800; color: var(--j-ink); font-variant-numeric: tabular-nums; }
.logs { display: flex; flex-direction: column; }
.log-row { display: flex; align-items: center; gap: 10px; padding: 10px 2px; border-top: 1px solid var(--j-line); }
.log-row:first-child { border-top: none; }
.log-ic {
  width: 30px; height: 30px; border-radius: 50%; flex: 0 0 auto;
  display: flex; align-items: center; justify-content: center; font-size: 11px;
  background: var(--j-leaf-soft); color: var(--j-ink);
}
.log-ic.out { background: var(--j-warn-soft); color: var(--j-warn); }
.log-main { flex: 1 1 auto; min-width: 0; }
.log-t { font-size: 13.5px; font-weight: 600; color: var(--j-ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.log-time { margin-top: 2px; font-size: 11px; color: var(--j-ink-3); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.log-amt { flex: 0 0 auto; font-size: 15px; font-weight: 800; font-variant-numeric: tabular-nums; color: var(--j-ink); }
.log-amt.minus { color: var(--j-warn); }
.empty { padding: 22px 0; text-align: center; font-size: 12.5px; color: var(--j-ink-3); }
.retry { margin-top: 8px; }
.note { margin: 10px 0 0; text-align: center; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.6; }
@media (min-width: 768px) {
  .hero { padding: 22px 24px 24px; }
}
</style>
