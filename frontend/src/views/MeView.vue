<script setup>
/**
 * 个人中心（会员 / 管理员统一入口）
 * 与旧版 templates/me.html 功能对齐，并按新版两栏设计重新排布：
 *   左列：资料卡（头像 / 茉莉号改号 / 称号 / 有效期 / 来源切换 / 三格统计）+ 快捷入口 + 我的勋章
 *   右列：花期等级 + 我的观影 + 我的称号 + 功能入口
 * 弹层：通知、更换茉莉号、花期等级、称号墙、勋章墙、勋章详情
 * 全屏动画：签到「茉莉花开」、勋章解锁（体验 / 真实领取）
 * 数据全部复用现有接口：/api/requests/check、/api/user/points/identity、app_my、checkin、
 * jasmine/check|change、title/wear、medal/claim、source、avatar、notifications。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import * as api from '../api'
import { useAuthStore } from '../stores/auth'
import { useUiStore } from '../stores/ui'
import ModalSheet from '../components/ModalSheet.vue'
import MedalIcon from '../components/MedalIcon.vue'
import CheckinBloom from '../components/CheckinBloom.vue'
import MedalUnlock from '../components/MedalUnlock.vue'
import {
  FLOWER_STAGES,
  GROWTH_SOURCES,
  MEDAL_CATS,
  TIER_CN,
  findMedal,
  medalGot,
  medalCounts,
  medalStripPicks,
  nextHomeMedal,
  medalProgress,
  statOf
} from '../data/medals'

const auth = useAuthStore()
const ui = useUiStore()

/* ---------- 基础状态 ---------- */
const loading = ref(true)
const identity = ref(null)
const reqCount = ref(null)
const checkinBusy = ref(false)
const sourceBusy = ref(false)
const avatarBusy = ref(false)
const fileInput = ref(null)

const notifs = ref([])
const notifLoading = ref(false)
const unread = ref(0)

const profile = computed(() => auth.profile || {})
const source = computed(() => auth.source || { which: 1, label: '常规' })
const sourceList = computed(() => {
  const list = auth.sources || []
  return list.filter((x) => x && (Number(x.which) === 1 || Number(x.which) === 2))
})

const userName = computed(() => String(profile.value.Name || profile.value.name || '—'))
const avatarTag = computed(() => String(profile.value.PrimaryImageTag || ''))
const avatarUid = computed(() => String(profile.value.Id || ''))
const initial = computed(() => (userName.value || '·').trim().charAt(0) || '·')

const id = computed(() => identity.value || {})
const signed = computed(() => !!id.value.signed)
const coins = computed(() => Number(id.value.coins || 0))
const growth = computed(() => Number(id.value.growth || 0))
const titles = computed(() => id.value.titles || [])
const wornTitle = computed(() => titles.value.find((t) => t.worn) || null)
const stats = computed(() => id.value.stats || {})
const ownedTitles = computed(() => titles.value.filter((t) => t.unlocked))
const lockedTitles = computed(() => titles.value.filter((t) => !t.unlocked))

const flower = computed(() => {
  const g = growth.value
  let idx = 0
  FLOWER_STAGES.forEach((s, i) => { if (g >= s.min) idx = i })
  const cur = FLOWER_STAGES[idx]
  const next = FLOWER_STAGES[idx + 1]
  let pct = 100
  let left = '已满级'
  if (next) {
    pct = Math.max(0, Math.min(100, Math.round(((g - cur.min) / (next.min - cur.min)) * 100)))
    left = '距' + next.name + '还差 ' + (next.min - g) + ' 成长值'
  }
  return { idx, cur, next, pct, left }
})
const flowerSteps = computed(() => FLOWER_STAGES.map((s, i) => ({ ...s, idx: i, cur: i === flower.value.idx })))

const expire = computed(() => {
  const raw = String(profile.value.expire_date || '').trim()
  const s = raw.slice(0, 10)
  const permanent = !raw || raw.includes('2099') || raw.includes('3000') || raw.includes('永久') || !/^\d{4}-\d{2}-\d{2}$/.test(s)
  if (permanent) return { permanent: true, days: null, pct: 100, warn: false, expired: false, end: '' }
  const t = new Date(s + 'T00:00:00')
  const now = new Date()
  now.setHours(0, 0, 0, 0)
  let days = Math.round((t.getTime() - now.getTime()) / 86400000)
  if (days < 0) days = 0
  return {
    permanent: false,
    days,
    pct: Math.max(0, Math.min(100, Math.round((days / 30) * 100))),
    warn: days <= 7,
    expired: days <= 0,
    end: s
  }
})

const embyBadge = computed(() => String(source.value.label || profile.value.emby_status_short || '').trim())

/* ---------- 勋章计算 ---------- */
const medalTotals = computed(() => medalCounts(id.value))
const stripPicks = computed(() => medalStripPicks(id.value))
const nextMedal = computed(() => nextHomeMedal(id.value))
const nextMedalPct = computed(() => {
  const n = nextMedal.value
  if (!n) return 100
  return Math.min(100, Math.round((statOf(id.value, n.cat.key) / n.m.target) * 100))
})
const wallCats = computed(() => MEDAL_CATS.map((cat) => {
  const items = cat.items.map((m, idx) => ({ m, idx, ...medalProgress(cat, m, id.value) }))
  return { key: cat.key, name: cat.name, note: cat.note, items, gotN: items.filter((x) => x.got).length }
}))

/* ---------- 弹层状态 ---------- */
// '' | notif | jasmine | flower | titles | medals | medal
const sheet = ref('')
function openSheet(name) { sheet.value = name }
function sheetModel(name) {
  return computed({
    get: () => sheet.value === name,
    set: (v) => { if (!v && sheet.value === name) sheet.value = '' }
  })
}
const notifOpen = sheetModel('notif')
const jasmineOpen = sheetModel('jasmine')
const flowerOpen = sheetModel('flower')
const titlesOpen = sheetModel('titles')
const medalsOpen = sheetModel('medals')
const medalOpen = sheetModel('medal')
const detail = ref(null) // { cat, m, idx, fromWall }

const detailInfo = computed(() => {
  const d = detail.value
  if (!d) return null
  const got = medalGot(d.cat, d.m, id.value)
  const tier = (d.m.honor ? '排名荣誉' : d.cat.name + ' · ' + TIER_CN[d.m.tier]) + (got ? ' · 已获得' : ' · 未获得')
  let cond = ''
  let progLabel = ''
  let progVal = ''
  let pct = 0
  if (d.m.honor) {
    cond = d.m.desc
    progLabel = d.m.progLabel
    progVal = d.m.progVal
    pct = d.m.pct
  } else {
    const cur = statOf(id.value, d.cat.key)
    cond = '累计' + d.cat.name + '满 ' + d.m.target + ' ' + d.cat.unit + '点亮' + (got ? '，你已获得。' : '。')
    progLabel = '当前进度'
    progVal = Math.min(cur, d.m.target) + ' / ' + d.m.target + ' ' + d.cat.unit
    pct = Math.min(100, Math.round((cur / d.m.target) * 100))
  }
  const next = d.cat.items[d.idx + 1]
  let nextText = ''
  if (next) {
    nextText = '下一阶：' + next.name + (next.honor ? '（' + next.cond + '）' : '，累计满 ' + next.target + ' ' + d.cat.unit + '点亮')
  } else if (!d.m.honor) {
    nextText = '这是' + d.cat.name + '的最高阶勋章。'
  }
  return { found: d, got, medal: d.m, tier, cond, progLabel, progVal, pct, nextText }
})

/* ---------- 签到花开 / 勋章解锁全屏动画 ---------- */
const bloomOpen = ref(false)
const bloomReplay = ref(false)
const bloomReward = ref(0)

const unlockOpen = ref(false)
const unlockFound = ref(null)
const unlockAward = ref(0)
const unlockDemo = ref(true)
let pendingAward = 0

watch(unlockOpen, (open) => {
  if (!open) onUnlockClosed()
})

/* ---------- 数据加载 ---------- */
async function loadIdentity() {
  try {
    const d = await api.fetchIdentity()
    if (d && d.status === 'success') identity.value = d.data || {}
  } catch (e) { /* 保底：页面仍可看资料 */ }
}

async function loadReqCount() {
  try {
    const d = await api.fetchMyRequests()
    if (d && d.status === 'success') {
      reqCount.value = d.total != null ? Number(d.total) : (d.data || []).length
    }
  } catch (e) { /* ignore */ }
}

async function loadAll() {
  loading.value = true
  await Promise.allSettled([auth.loadProfile(), loadIdentity(), loadReqCount()])
  loading.value = false
}

/* ---------- 签到 ---------- */
function playBloom(reward, replay) {
  bloomReward.value = Number(reward || 0)
  bloomReplay.value = !!replay
  bloomOpen.value = true
}

async function onCheckin() {
  if (signed.value) return playBloom(0, true)
  if (checkinBusy.value) return
  checkinBusy.value = true
  try {
    const d = await api.checkin()
    if (d && d.status === 'success') {
      if (identity.value) {
        identity.value.signed = true
        if (d.growth != null) identity.value.growth = Number(d.growth)
        if (d.streak != null) identity.value.sign_streak = Number(d.streak)
        if (d.balance != null) identity.value.coins = Number(d.balance)
      }
      playBloom(Number(d.reward || 0), false)
      setTimeout(() => { loadIdentity() }, 900)
    } else {
      const msg = (d && d.message) || '签到失败'
      if (msg.includes('已经签到')) {
        if (identity.value) identity.value.signed = true
        loadIdentity()
        playBloom(0, true)
      } else {
        ui.toast(msg, 'error')
        loadIdentity()
      }
    }
  } catch (e) {
    ui.toast((e && e.message) || '签到失败', 'error')
    loadIdentity()
  } finally {
    checkinBusy.value = false
  }
}

/* ---------- 来源切换 ---------- */
async function switchSource(which) {
  const w = Number(which)
  if (sourceBusy.value || w === Number(source.value.which)) return
  sourceBusy.value = true
  try {
    const d = await api.switchSource(w)
    if (!d || d.status !== 'success') {
      ui.toast((d && d.message) || '切换失败', 'error')
      return
    }
    const lb = (d.data && d.data.label) || (w === 2 ? '追新' : '常规')
    ui.toast('已切换到 ' + lb, 'success')
    await loadAll()
  } catch (e) {
    ui.toast((e && e.message) || '切换失败', 'error')
  } finally {
    sourceBusy.value = false
  }
}

/* ---------- 头像 ---------- */
function pickAvatar() {
  if (fileInput.value) fileInput.value.click()
}

async function onAvatarPicked(e) {
  const f = e.target.files && e.target.files[0]
  if (!f) return
  if (!/^image\//.test(f.type || '')) {
    ui.toast('请选择图片文件（JPG / PNG / GIF）', 'error')
    e.target.value = ''
    return
  }
  if (f.size > 6 * 1024 * 1024) {
    ui.toast('图片太大了（最大 6MB）', 'error')
    e.target.value = ''
    return
  }
  avatarBusy.value = true
  try {
    const d = await api.uploadAvatar(f)
    if (d && d.status === 'success') {
      ui.toast('头像已更新', 'success')
      await auth.loadProfile()
    } else {
      ui.toast((d && d.message) || '头像上传失败', 'error')
    }
  } catch (err) {
    ui.toast((err && err.message) || '网络异常，请重试', 'error')
  } finally {
    avatarBusy.value = false
    e.target.value = ''
  }
}

/* ---------- 通知 ---------- */
async function refreshUnread() {
  try {
    const d = await api.fetchNotifications(1)
    if (d && d.success) unread.value = Number(d.unread_count || 0)
  } catch (e) { /* ignore */ }
}

async function loadNotifications() {
  notifLoading.value = true
  try {
    const d = await api.fetchNotifications(30)
    notifs.value = (d && d.items) || []
    if (notifs.value.length) {
      try { await api.markNotificationsRead() } catch (e2) { /* ignore */ }
      unread.value = 0
    }
  } catch (e) {
    notifs.value = []
  } finally {
    notifLoading.value = false
  }
}

function openNotifications() {
  sheet.value = 'notif'
  loadNotifications()
}

/* ---------- 称号 ---------- */
async function onTitleTap(t) {
  try {
    const d = await api.wearTitle(t.worn ? '' : t.id)
    if (d && d.status === 'success') {
      ui.toast(d.message || '已保存', 'success', 1600)
      await Promise.all([loadIdentity(), auth.loadProfile()])
    } else {
      ui.toast((d && d.message) || '操作失败', 'error')
    }
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  }
}

function tapLockedTitle(t) {
  ui.toast('还未解锁：' + t.name + (t.cond ? '（' + t.cond + '）' : ''), 'info', 2200)
}

/* ---------- 茉莉号改号 ---------- */
const noInput = ref('')
const noMsg = ref('输入 4–8 位数字，实时校验是否可用')
const noMsgCls = ref('')
const noValid = ref(false)
const noChecking = ref(false)
const noChanging = ref(false)
const noInputEl = ref(null)
let noSeq = 0

const noBalanceLow = computed(() => coins.value < 20)

function resetNoSheet() {
  noInput.value = ''
  noValid.value = false
  noChecking.value = false
  noMsg.value = '输入 4–8 位数字，实时校验是否可用'
  noMsgCls.value = ''
}

function openJasmine() {
  resetNoSheet()
  sheet.value = 'jasmine'
  setTimeout(() => { try { noInputEl.value && noInputEl.value.focus() } catch (e) { /* ignore */ } }, 360)
}

async function validateNo() {
  const v = String(noInput.value || '').trim()
  const seq = ++noSeq
  noValid.value = false
  if (!v) {
    noMsg.value = '输入 4–8 位数字，实时校验是否可用'
    noMsgCls.value = ''
    return
  }
  if (!/^[0-9]+$/.test(v) || v.length < 4 || v.length > 8) {
    noMsg.value = '号码需为 4–8 位纯数字'
    noMsgCls.value = 'err'
    return
  }
  if (String(id.value.jasmine_no || '') === v) {
    noMsg.value = '这已经是你的当前号码'
    noMsgCls.value = 'warn'
    return
  }
  noChecking.value = true
  noMsg.value = '校验中…'
  noMsgCls.value = ''
  try {
    const d = await api.checkJasmineNo(v)
    if (seq !== noSeq) return
    if (!d || d.status !== 'success') {
      noMsg.value = (d && d.message) || '校验失败，稍后再试'
      noMsgCls.value = 'err'
      return
    }
    const code = d.code || ''
    noValid.value = code === 'ok'
    noMsg.value = d.message || ''
    noMsgCls.value = code === 'ok' ? 'ok' : (code === 'format' || code === 'taken' ? 'err' : (code === 'current' || code === 'pretty' ? 'warn' : ''))
  } catch (e) {
    if (seq === noSeq) {
      noMsg.value = '校验失败，稍后再试'
      noMsgCls.value = 'err'
    }
  } finally {
    if (seq === noSeq) noChecking.value = false
  }
}

function tryNo(v) {
  noInput.value = v
  validateNo()
}

async function confirmChangeNo() {
  if (!noValid.value || noChanging.value || noBalanceLow.value) return
  const v = String(noInput.value || '').trim()
  noChanging.value = true
  try {
    const d = await api.changeJasmineNo(v)
    if (!d || d.status !== 'success') {
      ui.toast((d && d.message) || '改号失败', 'error')
      return
    }
    if (identity.value) {
      identity.value.jasmine_no = d.jasmine_no || v
      if (d.balance != null) identity.value.coins = Number(d.balance)
    }
    sheet.value = ''
    ui.toast(d.message || ('茉莉号已更换为 ' + v), 'success')
    loadIdentity()
  } catch (e) {
    ui.toast((e && e.message) || '改号失败', 'error')
  } finally {
    noChanging.value = false
  }
}

/* ---------- 勋章 ---------- */
function openMedalDetail(input, fromWall = false) {
  const mid = typeof input === 'string' ? input : (input && input.m && input.m.id)
  const f = findMedal(mid)
  if (!f) return
  detail.value = { ...f, fromWall: !!fromWall }
  sheet.value = 'medal'
}

function backToMedals() {
  sheet.value = 'medals'
}

async function runUnlock(found, demo) {
  if (!found) return
  let award = 0
  if (!demo) {
    try {
      const d = await api.claimMedal(found.m.id, found.m.tier || '')
      if (d && d.status === 'success') {
        award = Number(d.reward || 0)
        if (d.balance != null && identity.value) identity.value.coins = Number(d.balance)
      }
    } catch (e) { /* 领取失败不阻塞动画 */ }
  }
  unlockFound.value = found
  unlockAward.value = award
  unlockDemo.value = !!demo
  pendingAward = award
  unlockOpen.value = true
}

function onUnlockClosed() {
  if (pendingAward > 0) {
    const a = pendingAward
    pendingAward = 0
    ui.toast('茉莉币 +' + a + ' 已到账 · 当前余额 ' + (identity.value ? identity.value.coins : ''), 'success')
    loadIdentity()
  }
}

function playDemoUnlock() {
  runUnlock(nextMedal.value || findMedal('honor-first'), true)
}

function simMedal(medalId) {
  const f = findMedal(medalId)
  if (!f) return
  sheet.value = ''
  setTimeout(() => runUnlock(f, true), 240)
}

/* ---------- 启动 / 恢复 ---------- */
function restorePending() {
  try {
    const pm = localStorage.getItem('ml_pending_medal')
    if (pm) {
      localStorage.setItem('ml_pending_medal', '')
      const f = findMedal(pm)
      if (f) setTimeout(() => runUnlock(f, false), 520)
    }
    const op = localStorage.getItem('ml_open_sheet')
    if (op) {
      localStorage.setItem('ml_open_sheet', '')
      const map = { sheetNotfy: 'notif', sheetFlower: 'flower', sheetTitles: 'titles', sheetMedals: 'medals' }
      if (op === 'sheetJasmine') setTimeout(openJasmine, 360)
      else if (map[op]) setTimeout(() => { sheet.value = map[op] }, 360)
    }
  } catch (e) { /* ignore */ }
}

function onVisibility() {
  if (document.hidden) return
  loadIdentity()
  refreshUnread()
}

function onPageShow() {
  loadIdentity()
  auth.loadProfile()
  refreshUnread()
}

onMounted(async () => {
  refreshUnread()
  await loadAll()
  restorePending()
  document.addEventListener('visibilitychange', onVisibility)
  window.addEventListener('pageshow', onPageShow)
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', onVisibility)
  window.removeEventListener('pageshow', onPageShow)
})
</script>

<template>
  <div class="me-page">
    <div v-if="loading && !profile.Id && !identity" class="me-skeleton">
      <div class="ep-skeleton sk-hero" />
      <div class="ep-skeleton sk-card" />
    </div>

    <div v-else class="me-cols">
      <!-- ================= 左列：资料 + 快捷 + 勋章 ================= -->
      <div class="me-left">
        <!-- 资料卡 -->
        <section class="ep-card hero">
          <button type="button" class="bell" aria-label="通知" @click="openNotifications">
            <i class="fa-solid fa-bell" aria-hidden="true" />
            <span v-if="unread > 0" class="bell-dot" />
          </button>

          <div class="hero-top">
            <button type="button" class="ava" aria-label="点击更换头像" :disabled="avatarBusy" @click="pickAvatar">
              <span class="ava-box">
                <span class="ava-letter">{{ initial }}</span>
                <img
                  v-if="avatarUid && avatarTag"
                  :src="`/api/user/image/${encodeURIComponent(avatarUid)}?v=${encodeURIComponent(avatarTag)}`"
                  alt=""
                  @error="($event.target).style.display = 'none'"
                />
                <span v-if="avatarBusy" class="ava-mask"><i class="fa-solid fa-spinner fa-spin" aria-hidden="true" /></span>
              </span>
              <span class="ava-edit"><i class="fa-solid fa-pen" aria-hidden="true" /></span>
            </button>
            <input ref="fileInput" type="file" accept="image/*" class="sr-only" @change="onAvatarPicked" />

            <div class="hero-main">
              <div class="name-row">
                <span class="name">{{ userName }}</span>
                <button v-if="wornTitle" type="button" class="title-badge" title="点击打开称号墙" @click="openSheet('titles')">
                  {{ wornTitle.name }}
                </button>
              </div>
              <button type="button" class="jasmine-line" title="更换茉莉号" @click="openJasmine">
                <span>茉莉号</span>
                <b class="ep-num">{{ id.jasmine_no || '—' }}</b>
                <svg class="pencil" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M17 3.5a2.8 2.8 0 0 1 4 4L8.5 20 3.5 21.5 5 16.5z" />
                </svg>
              </button>
              <div class="join-line">第 {{ id.join_seq || 0 }} 位花友 · 入驻 {{ id.join_days || 0 }} 天</div>
              <div class="meta-row">
                <span v-if="embyBadge" class="ep-badge" :title="profile.emby_status || embyBadge">{{ embyBadge }}</span>
              </div>
            </div>
          </div>

          <!-- 有效期 -->
          <div class="exp" :class="{ 'is-warn': expire.warn, 'is-out': expire.expired }">
            <div class="exp-top">
              <span v-if="expire.permanent" class="exp-per"><b>永久</b><span>有效 · 不限时长</span></span>
              <span v-else class="exp-left">
                <b class="ep-num">{{ expire.days }}</b>
                <span>{{ expire.expired ? '天 · 已到期' : '天有效期' }}</span>
              </span>
              <span class="exp-end">{{ expire.permanent ? '无到期时间' : '有效期至 ' + expire.end }}</span>
            </div>
            <div v-if="!expire.permanent" class="exp-bar"><i :style="{ width: expire.pct + '%' }" /></div>
          </div>

          <!-- 多实例切换 -->
          <div v-if="sourceList.length > 1" class="src-row">
            <span class="src-lbl"><i class="fa-solid fa-server" aria-hidden="true" /> 当前 Emby</span>
            <div class="ep-seg" role="tablist" aria-label="切换 Emby 来源">
              <button
                v-for="x in sourceList"
                :key="x.which"
                type="button"
                role="tab"
                :aria-selected="Number(x.which) === Number(source.which)"
                :class="{ 'is-active': Number(x.which) === Number(source.which) }"
                :disabled="sourceBusy"
                @click="switchSource(x.which)"
              >
                {{ x.label || (Number(x.which) === 2 ? '追新' : '常规') }}
              </button>
            </div>
          </div>

          <!-- 三格统计 -->
          <div class="stats3">
            <router-link class="stat" to="/me/coins">
              <span class="stat-k">茉莉币</span>
              <span class="stat-v ep-num">{{ id.coins == null ? '—' : coins }}</span>
              <span class="stat-more">流水 ›</span>
            </router-link>
            <button type="button" class="stat stat-signin" :class="{ 'is-done': signed }" :disabled="checkinBusy" @click="onCheckin">
              <span class="stat-k">今日</span>
              <span class="stat-v">{{ signed ? '已签到' : '未签到' }}</span>
              <span class="signin-pill">{{ signed ? '看花开' : (checkinBusy ? '签到中…' : '看花开') }}</span>
            </button>
            <router-link class="stat" to="/me/reqs">
              <span class="stat-k">我的求片</span>
              <span class="stat-v ep-num">{{ reqCount == null ? '—' : reqCount }}</span>
              <span class="stat-more">全部 ›</span>
            </router-link>
          </div>
        </section>

        <!-- 快捷入口 -->
        <section class="quick">
          <router-link class="tile" to="/reqs"><span class="tile-ic"><i class="fa-solid fa-film" aria-hidden="true" /></span><span>求片</span></router-link>
          <router-link class="tile" to="/me/reqs"><span class="tile-ic"><i class="fa-solid fa-clapperboard" aria-hidden="true" /></span><span>我的求片</span></router-link>
          <router-link class="tile" to="/playreport"><span class="tile-ic"><i class="fa-solid fa-circle-play" aria-hidden="true" /></span><span>播放记录</span></router-link>
          <router-link class="tile" to="/me/favs"><span class="tile-ic"><i class="fa-solid fa-heart" aria-hidden="true" /></span><span>收藏</span></router-link>
        </section>

        <!-- 我的勋章 -->
        <section class="ep-card medals">
          <div class="medals-hd">
            <div class="medals-t">
              我的勋章
              <span class="medals-count">已获得 {{ medalTotals.got }} / {{ medalTotals.total }} 枚</span>
            </div>
            <button type="button" class="medals-all" @click="openSheet('medals')">全部 ›</button>
          </div>

          <div class="medal-strip">
            <button
              v-for="p in stripPicks"
              :key="p.m.id"
              type="button"
              class="medal-item"
              :title="p.m.name + ' · ' + p.m.cond"
              @click="openMedalDetail(p.m.id, false)"
            >
              <MedalIcon :medal="p.m" :got="medalGot(p.cat, p.m, id)" />
              <span class="m-name">{{ p.m.name }}</span>
              <span class="m-tier">{{ p.m.honor ? '本月荣誉' : TIER_CN[p.m.tier] }}</span>
            </button>
          </div>

          <div class="medal-next">
            <div class="mn-main">
              <div class="mn-r1">
                <span v-if="nextMedal">下一枚 <b>{{ nextMedal.m.name }}</b></span>
                <span v-else>阶梯勋章已全部点亮</span>
                <span v-if="nextMedal" class="ep-num">
                  <b>{{ Math.min(statOf(id, nextMedal.cat.key), nextMedal.m.target) }}</b> / {{ nextMedal.m.target }} {{ nextMedal.cat.unit }}
                </span>
                <span v-else class="ep-num">{{ medalTotals.got }} / {{ medalTotals.total }}</span>
              </div>
              <div class="mn-bar"><i :style="{ width: nextMedalPct + '%' }" /></div>
            </div>
            <button type="button" class="exp-unlock" @click="playDemoUnlock">
              体验解锁动画<br>
              <template v-if="nextMedal">模拟达成「{{ nextMedal.m.name }}」</template>
              <template v-else>重播「茉莉观影第一」</template>
            </button>
          </div>
        </section>
      </div>

      <!-- ================= 右列：花期 / 观影 / 称号 / 入口 ================= -->
      <div class="me-right">
        <section
          class="ep-card flower flower-btn"
          role="button"
          tabindex="0"
          aria-label="查看花期等级详情"
          @click="openSheet('flower')"
          @keydown.enter.prevent="openSheet('flower')"
        >
          <div class="flower-hd">
            <div class="flower-t">花期等级</div>
            <div class="flower-hd-r">
              <span class="ep-badge"><i class="fa-solid fa-seedling" aria-hidden="true" /> {{ flower.cur.name }}</span>
              <i class="fa-solid fa-chevron-right flower-chev" aria-hidden="true" />
            </div>
          </div>
          <div class="flower-main">
            <span class="flower-gly">{{ flower.cur.gy }}</span>
            <div class="flower-info">
              <div class="flower-prog"><i :style="{ width: flower.pct + '%' }" /></div>
              <div class="flower-sub">
                <span>成长值 {{ growth }}</span>
                <span>{{ flower.left }}</span>
              </div>
            </div>
          </div>
          <p class="flower-desc">{{ flower.cur.desc }}</p>
        </section>

        <section class="ep-card watch">
          <div class="watch-t">我的观影</div>
          <div class="watch-grid">
            <div class="w-cell"><b class="ep-num">{{ stats.hours == null ? '—' : stats.hours }}</b><span>观影时长（小时）</span></div>
            <div class="w-cell"><b class="ep-num">{{ stats.count == null ? '—' : stats.count }}</b><span>观影部数</span></div>
            <div class="w-cell"><b class="ep-num">{{ stats.streak == null ? '—' : stats.streak }}</b><span>连续签到（天）</span></div>
            <div class="w-cell"><b class="ep-num">{{ stats.done == null ? '—' : stats.done }}</b><span>求片入库</span></div>
          </div>
        </section>

        <section class="ep-card titles">
          <div class="titles-hd">
            <div class="titles-hd-l">
              <div class="titles-t">我的称号</div>
              <div class="titles-s">点已解锁称号即可佩戴 / 卸下</div>
            </div>
            <button type="button" class="titles-all" @click="openSheet('titles')">全部 ›</button>
          </div>
          <div v-if="!titles.length" class="ep-empty"><i class="fa-solid fa-award" aria-hidden="true" /> 暂无称号数据</div>
          <div v-else class="title-grid">
            <button
              v-for="t in titles"
              :key="t.id"
              type="button"
              class="title-chip"
              :class="{ 'is-worn': t.worn, 'is-locked': !t.unlocked }"
              :disabled="!t.unlocked"
              :title="t.unlocked ? (t.worn ? '点击卸下' : '点击佩戴') : (t.cond || '未解锁')"
              @click="onTitleTap(t)"
            >
              <i class="fa-solid" :class="t.worn ? 'fa-check' : (t.unlocked ? 'fa-award' : 'fa-lock')" aria-hidden="true" />
              {{ t.name }}
            </button>
          </div>
        </section>

        <section class="ep-card rows">
          <router-link class="row" to="/me/libraries">
            <span class="row-ic"><i class="fa-solid fa-layer-group" aria-hidden="true" /></span>
            <span class="row-main"><span class="row-t">媒体库排序</span><span class="row-s">调整「我的媒体」顺序与显示/隐藏</span></span>
            <i class="fa-solid fa-chevron-right row-chev" aria-hidden="true" />
          </router-link>
          <router-link class="row" to="/myfreq">
            <span class="row-ic"><i class="fa-solid fa-wave-square" aria-hidden="true" /></span>
            <span class="row-main"><span class="row-t">请求频率</span><span class="row-s">什么时候请求最密、哪些请求变慢</span></span>
            <i class="fa-solid fa-chevron-right row-chev" aria-hidden="true" />
          </router-link>
          <router-link class="row" to="/me/lines">
            <span class="row-ic"><i class="fa-solid fa-server" aria-hidden="true" /></span>
            <span class="row-main"><span class="row-t">Emby 线路</span><span class="row-s">内网 / 外网地址查看</span></span>
            <i class="fa-solid fa-chevron-right row-chev" aria-hidden="true" />
          </router-link>
          <router-link class="row" to="/me/pwd">
            <span class="row-ic"><i class="fa-solid fa-key" aria-hidden="true" /></span>
            <span class="row-main"><span class="row-t">修改密码</span><span class="row-s">换一个更好记的登录密码</span></span>
            <i class="fa-solid fa-chevron-right row-chev" aria-hidden="true" />
          </router-link>
          <router-link class="row" to="/tickets">
            <span class="row-ic"><i class="fa-solid fa-headset" aria-hidden="true" /></span>
            <span class="row-main"><span class="row-t">工单反馈</span><span class="row-s">遇到问题提交工单，查看处理进度</span></span>
            <i class="fa-solid fa-chevron-right row-chev" aria-hidden="true" />
          </router-link>
          <router-link class="row" to="/menu">
            <span class="row-ic"><i class="fa-solid fa-sliders" aria-hidden="true" /></span>
            <span class="row-main"><span class="row-t">账号设置</span><span class="row-s">通知、深色模式与退出登录</span></span>
            <i class="fa-solid fa-chevron-right row-chev" aria-hidden="true" />
          </router-link>
        </section>
      </div>
    </div>

    <!-- ================= 通知抽屉 ================= -->
    <ModalSheet v-model="notifOpen" title="通知">
      <p class="sheet-desc">求片受理、入库、被拒都会在这里提醒你。</p>
      <div v-if="notifLoading" class="ntf-list">
        <div v-for="i in 3" :key="i" class="ep-skeleton ntf-sk" />
      </div>
      <div v-else-if="!notifs.length" class="ep-empty">
        <i class="fa-regular fa-bell" aria-hidden="true" />
        <span>还没有通知</span>
      </div>
      <div v-else class="ntf-list">
        <article v-for="n in notifs" :key="n.id" class="ntf-item">
          <div class="ntf-t">{{ n.title || '通知' }}</div>
          <div v-if="n.message" class="ntf-m">{{ n.message }}</div>
          <div class="ntf-tm ep-num">{{ String(n.created_at || '').slice(5, 16) }}</div>
        </article>
      </div>
      <template #footer>
        <router-link class="ep-btn ep-btn--block" to="/menu">通知设置 ›</router-link>
      </template>
    </ModalSheet>

    <!-- ================= 更换茉莉号 ================= -->
    <ModalSheet v-model="jasmineOpen" title="更换茉莉号" size="sm">
      <p class="sheet-desc">茉莉号是你在茉莉 Emby 的专属数字身份，朋友可以凭号找到你。</p>
      <div class="no-current">
        <span>当前茉莉号 · 第 {{ id.join_seq || 0 }} 位花友 · 入驻 {{ id.join_days || 0 }} 天</span>
        <b class="ep-num">{{ id.jasmine_no || '—' }}</b>
      </div>
      <input
        ref="noInputEl"
        v-model="noInput"
        class="ep-input ep-num"
        type="text"
        inputmode="numeric"
        autocomplete="off"
        maxlength="8"
        placeholder="输入 4–8 位数字，实时校验是否可用"
        @input="validateNo"
        @keydown.enter.prevent="confirmChangeNo"
      >
      <div class="try-row">
        <span>试填</span>
        <button v-for="v in ['888888', '123456', '202612']" :key="v" type="button" class="try-chip" @click="tryNo(v)">{{ v }}</button>
      </div>
      <div class="no-msg" :class="noMsgCls">{{ noMsg }}</div>
      <div class="no-balance" :class="{ low: noBalanceLow }">
        <template v-if="noBalanceLow">当前余额 {{ coins }} 茉莉币，不足 20，签到可得茉莉币</template>
        <template v-else>改号消耗 <b>20 茉莉币</b> · 当前余额 <b>{{ coins }}</b></template>
      </div>
      <p class="fine">
        号码全站唯一，先到先得；更换后旧号码释放，他人可以申请。<br>
        每次改号消耗 20 茉莉币；入驻顺序不变。<br>
        靓号（顺子、豹子等）另行定价，需联系站长，不能直接更换。
      </p>
      <template #footer>
        <button
          type="button"
          class="ep-btn ep-btn--primary ep-btn--block ep-btn--lg"
          :disabled="!noValid || noBalanceLow || noChanging || noChecking"
          @click="confirmChangeNo"
        >
          {{ noChanging ? '提交中…' : '确认改号 · 20 茉莉币' }}
        </button>
      </template>
    </ModalSheet>

    <!-- ================= 花期等级 ================= -->
    <ModalSheet v-model="flowerOpen" title="花期等级" size="sm">
      <p class="sheet-desc">签到、求片、观影都会让花期成长，从花苞一路开到花王。</p>
      <div class="fl-now">
        <span>当前 <b>{{ flower.cur.name }}</b> · 成长值 <b class="ep-num">{{ growth }}</b></span>
        <span class="fl-now-left">{{ flower.left }}</span>
      </div>
      <div class="fl-steps">
        <div v-for="s in flowerSteps" :key="s.name" class="fl-step" :class="{ cur: s.cur }">
          <div class="fl-gly">{{ s.gy }}</div>
          <div class="fl-info">
            <div class="fl-name">
              {{ s.name }}
              <span v-if="s.cur" class="fl-tag">当前阶段</span>
            </div>
            <div class="fl-desc">{{ s.desc }}</div>
            <div class="fl-min">成长值 {{ s.min }}</div>
          </div>
        </div>
      </div>
      <div class="sheet-label">成长值来源</div>
      <div class="fl-src">
        <span v-for="g in GROWTH_SOURCES" :key="g" class="fl-chip">{{ g }}</span>
      </div>
    </ModalSheet>

    <!-- ================= 称号墙 ================= -->
    <ModalSheet v-model="titlesOpen" title="我的称号" size="sm">
      <p class="sheet-desc">点已获得的称号即可佩戴到名字旁，再点一次卸下。</p>
      <div class="sheet-label">已获得 · {{ ownedTitles.length }}</div>
      <div v-if="!ownedTitles.length" class="sheet-empty">还没有可佩戴称号</div>
      <div v-else class="ti-grid">
        <button
          v-for="t in ownedTitles"
          :key="t.id"
          type="button"
          class="ti-card unlocked"
          :class="{ worn: t.worn }"
          @click="onTitleTap(t)"
        >
          <div class="ti-nm"><i class="fa-solid" :class="t.worn ? 'fa-check' : 'fa-award'" aria-hidden="true" /> {{ t.name }}</div>
          <div class="ti-cond">{{ t.cond }}</div>
          <div class="ti-state">{{ t.worn ? '佩戴中' : '可佩戴' }}</div>
        </button>
      </div>
      <div class="sheet-label">未获得</div>
      <div v-if="!lockedTitles.length" class="sheet-empty">全部已解锁</div>
      <div v-else class="ti-grid">
        <button
          v-for="t in lockedTitles"
          :key="t.id"
          type="button"
          class="ti-card locked"
          @click="tapLockedTitle(t)"
        >
          <div class="ti-nm"><i class="fa-solid fa-lock" aria-hidden="true" /> {{ t.name }}</div>
          <div class="ti-cond">{{ t.cond }}</div>
          <div class="ti-state">未解锁</div>
        </button>
      </div>
    </ModalSheet>

    <!-- ================= 勋章墙 ================= -->
    <ModalSheet v-model="medalsOpen" title="我的勋章" size="lg">
      <p class="sheet-desc">观影、签到、求片都会点亮勋章，一阶一阶往上开。点任意一枚看详情。</p>
      <div class="md-sum">
        <div class="md-sum-ic"><MedalIcon :medal="findMedal('honor-first').m" :got="true" /></div>
        <div class="md-sum-tx">
          <div class="md-sum-big">已获得 {{ medalTotals.got }} / {{ medalTotals.total }} 枚勋章</div>
          <div class="md-sum-sub">
            累计观影 {{ stats.hours || 0 }} 小时 · {{ stats.count || 0 }} 部 · 连续签到 {{ stats.streak || 0 }} 天<br>
            {{ medalGot(findMedal('honor-first').cat, findMedal('honor-first').m, id) ? '本月观影时长全站第一，荣誉勋章已点亮' : '本月观影时长榜首可点亮荣誉勋章' }}
          </div>
        </div>
      </div>

      <section v-for="cat in wallCats" :key="cat.key" class="md-section">
        <div class="md-cat">
          <span class="md-cat-n">{{ cat.name }}</span>
          <span>{{ cat.note }} · 已获得 {{ cat.gotN }} / {{ cat.items.length }}</span>
        </div>
        <div class="md-grid">
          <div v-for="it in cat.items" :key="it.m.id" class="md-cell" :class="it.got ? 'got' : 'locked'">
            <button type="button" class="md-main" @click="openMedalDetail(it.m.id, true)">
              <MedalIcon :medal="it.m" :got="it.got" />
              <span class="md-nm">{{ it.m.name }}</span>
              <span v-if="it.got" class="md-got">{{ it.m.honor ? '本月荣誉' : '已获得' }}</span>
              <template v-else>
                <span class="md-cond">{{ it.label }}</span>
                <span class="md-bar"><i :style="{ width: it.pct + '%' }" /></span>
              </template>
            </button>
            <button v-if="!it.got" type="button" class="sim-btn" @click="simMedal(it.m.id)">模拟达成</button>
          </div>
        </div>
      </section>

      <p class="md-note">未获得勋章下的「模拟达成」仅供体验：只播放解锁动画，不会真的变为已获得，也不发奖励。</p>
    </ModalSheet>

    <!-- ================= 勋章详情 ================= -->
    <ModalSheet v-model="medalOpen" title="勋章详情" size="sm">
      <template v-if="detailInfo">
        <div class="md-d-ic"><MedalIcon :medal="detailInfo.medal" :got="detailInfo.got" /></div>
        <div class="md-d-nm">{{ detailInfo.medal.name }}</div>
        <div class="md-d-ti" :class="{ locked: !detailInfo.got }">{{ detailInfo.tier }}</div>
        <div class="md-d-cond">{{ detailInfo.cond }}</div>
        <div class="md-prog">
          <div class="md-prog-r1">
            <span>{{ detailInfo.progLabel }}</span>
            <span class="md-prog-val"><b class="ep-num">{{ detailInfo.progVal }}</b></span>
          </div>
          <div class="md-bar md-bar--lg"><i :style="{ width: detailInfo.pct + '%' }" /></div>
        </div>
        <div v-if="detailInfo.nextText" class="md-d-next">{{ detailInfo.nextText }}</div>
      </template>
      <template #footer>
        <button v-if="detailInfo && detailInfo.found.fromWall" type="button" class="ep-btn ep-btn--block" @click="backToMedals">
          返回勋章墙
        </button>
        <button
          v-if="detailInfo && !detailInfo.got"
          type="button"
          class="ep-btn ep-btn--primary ep-btn--block"
          @click="simMedal(detailInfo.medal.id)"
        >
          模拟达成
        </button>
      </template>
    </ModalSheet>

    <!-- 全屏动画 -->
    <CheckinBloom v-model="bloomOpen" :reward="bloomReward" :replay="bloomReplay" />
    <MedalUnlock v-model="unlockOpen" :found="unlockFound" :award="unlockAward" :demo="unlockDemo" />
  </div>
</template>

<style scoped>
.me-page { width: 100%; max-width: 1520px; margin: 0; }
.me-skeleton { display: flex; flex-direction: column; gap: 12px; }
.sk-hero { height: 220px; border-radius: 22px; }
.sk-card { height: 150px; border-radius: 20px; }

.me-cols { display: flex; flex-direction: column; gap: 12px; }
.me-left,
.me-right { display: flex; flex-direction: column; gap: 12px; min-width: 0; }

/* ---------- 资料卡 ---------- */
.hero {
  position: relative;
  padding: 18px 16px 16px;
  overflow: hidden;
  background: var(--j-card);
}
.bell {
  position: absolute;
  top: 14px;
  right: 14px;
  display: inline-flex;
  width: 34px;
  height: 34px;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--j-line);
  border-radius: 50%;
  background: var(--j-ctl-fill);
  color: var(--j-ink-2);
  font-size: 13px;
}
.bell-dot {
  position: absolute;
  top: 7px;
  right: 8px;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--j-danger);
  box-shadow: 0 0 0 2px var(--j-card);
}

.hero-top { display: flex; align-items: center; gap: 14px; padding-right: 34px; }
.ava { position: relative; flex: 0 0 auto; border: 0; padding: 0; background: transparent; border-radius: 50%; }
.ava-box {
  position: relative;
  display: inline-flex;
  width: 62px;
  height: 62px;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border-radius: 50%;
  border: 1px solid var(--j-leaf-line);
  background: var(--j-leaf-soft);
  color: var(--j-leaf-deep);
  font-size: 24px;
  font-weight: 800;
}
.ava-box img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.ava-mask {
  position: absolute;
  inset: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: rgba(20, 24, 20, .45);
  color: #fff;
  font-size: 15px;
}
.ava-edit {
  position: absolute;
  right: 0;
  bottom: 0;
  display: inline-flex;
  width: 20px;
  height: 20px;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: var(--j-on-bg);
  color: var(--j-on-fg);
  font-size: 9px;
  border: 2px solid var(--j-card);
}
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); opacity: 0; }

.hero-main { min-width: 0; flex: 1 1 auto; }
.name-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.name { font-family: var(--j-serif); font-size: 22px; font-weight: 700; line-height: 1.2; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.title-badge {
  padding: 2px 9px;
  border-radius: 999px;
  border: 1px solid var(--j-amber-line);
  background: var(--j-amber-soft);
  color: var(--j-amber-deep);
  font-size: 10.5px;
  font-weight: 800;
  transition: transform .2s cubic-bezier(.34, 1.56, .64, 1);
}
.title-badge:active { transform: scale(.94); }
.jasmine-line {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin-top: 6px;
  padding: 0;
  border: 0;
  background: transparent;
  font-size: 11.5px;
  color: var(--j-ink-3);
  max-width: 100%;
}
.jasmine-line b { font-size: 13px; font-weight: 800; color: var(--j-ink); letter-spacing: .04em; }
.jasmine-line .pencil { width: 12px; height: 12px; color: var(--j-ink-4); flex: 0 0 auto; }
.jasmine-line:hover .pencil { color: var(--j-leaf-deep); }
.join-line { margin-top: 3px; font-size: 11.5px; color: var(--j-ink-3); }
.meta-row { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 7px; }

.exp {
  margin-top: 14px;
  padding: 10px 12px 11px;
  border-radius: 15px;
  background: var(--j-leaf-soft);
}
.exp-top { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; }
.exp-left { display: inline-flex; align-items: baseline; gap: 4px; font-size: 12px; color: var(--j-ink-3); }
.exp-left b { font-size: 19px; font-weight: 800; line-height: 1; color: var(--j-leaf-deep); letter-spacing: -.01em; }
.exp-per { display: inline-flex; align-items: baseline; gap: 5px; font-size: 12px; color: var(--j-leaf-deep); }
.exp-per b { font-size: 16px; font-weight: 800; }
.exp-end { font-size: 11px; color: var(--j-ink-3); white-space: nowrap; }
.exp-bar { height: 6px; margin-top: 9px; border-radius: 999px; background: rgba(70, 98, 79, .14); overflow: hidden; }
.exp-bar i { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--j-leaf-deep), var(--j-leaf)); transition: width .5s ease; }
.exp.is-warn { background: var(--j-amber-soft); }
.exp.is-warn .exp-bar i { background: linear-gradient(90deg, #b8863a, #e2bb72); }
.exp.is-out .exp-left b, .exp.is-out .exp-end { color: var(--j-danger); }

.src-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-top: 10px;
  padding: 6px 8px 6px 12px;
  border: 1px solid var(--j-line);
  border-radius: 14px;
  background: var(--j-card-3);
}
.src-lbl { font-size: 12px; font-weight: 700; color: var(--j-ink); white-space: nowrap; }

.stats3 { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin-top: 12px; }
.stat {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  min-width: 0;
  padding: 10px 10px 9px;
  border: 1px solid var(--j-line);
  border-radius: 14px;
  background: var(--j-card-2);
  text-align: left;
  transition: background .15s ease, border-color .15s ease;
}
a.stat:hover { background: var(--j-card-3); }
.stat:active { transform: scale(.985); }
.stat-k { font-size: 10.5px; font-weight: 700; color: var(--j-ink-3); }
.stat-v { font-size: 17px; font-weight: 800; line-height: 1.2; color: var(--j-ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 100%; }
.stat-more { font-size: 10.5px; color: var(--j-ink-4); }
.stat.is-done .stat-v { color: var(--j-ok); }
.stat-signin { cursor: pointer; }
.stat-signin:disabled { opacity: .72; }
.signin-pill {
  margin-top: 1px;
  padding: 2px 9px;
  border-radius: 999px;
  background: linear-gradient(135deg, #f7d774, #eeb84a);
  color: var(--j-gold-ink);
  font-size: 10px;
  font-weight: 800;
  white-space: nowrap;
  line-height: 1.5;
  box-shadow: 0 2px 8px rgba(238, 184, 74, .22);
}
.stat-signin.is-done .signin-pill { background: var(--j-card-3); color: var(--j-ink-3); box-shadow: none; }

/* ---------- 快捷 ---------- */
.quick { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; }
.tile {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 12px 4px 10px;
  border: 1px solid var(--j-line);
  border-radius: 16px;
  background: var(--j-card);
  box-shadow: var(--j-shadow-card);
  font-size: 11.5px;
  font-weight: 700;
  color: var(--j-ink-2);
  transition: transform .16s ease, background .16s ease;
}
.tile:active { transform: scale(.95); }
a.tile:hover { background: var(--j-card-2); }
.tile-ic {
  display: inline-flex;
  width: 32px;
  height: 32px;
  align-items: center;
  justify-content: center;
  border-radius: 11px;
  background: var(--j-leaf-soft);
  color: var(--j-leaf-deep);
  font-size: 14px;
}

/* ---------- 我的勋章 ---------- */
.medals { padding: 15px 16px 14px; }
.medals-hd { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.medals-t { display: flex; align-items: baseline; gap: 8px; min-width: 0; font-size: 15px; font-weight: 800; color: var(--j-ink); }
.medals-count { font-size: 11px; font-weight: 500; color: var(--j-ink-3); white-space: nowrap; }
.medals-all { flex: 0 0 auto; padding: 4px 2px; border: 0; background: transparent; color: var(--j-ink-3); font-size: 12px; font-weight: 700; }
.medals-all:hover { color: var(--j-leaf-deep); }

.medal-strip { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 4px; margin-top: 10px; }
.medal-item {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
  min-width: 0;
  padding: 0;
  border: 0;
  background: transparent;
  transition: transform .22s cubic-bezier(.34, 1.56, .64, 1);
}
.medal-item:active { transform: scale(.93); }
.medal-item :deep(svg) { width: 52px; height: 60px; display: block; }
.m-name {
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 10.5px;
  font-weight: 600;
  color: var(--j-ink-2);
  text-align: center;
}
.m-tier { font-size: 9.5px; color: var(--j-ink-4); white-space: nowrap; }

.medal-next { display: flex; align-items: center; gap: 10px; margin-top: 12px; }
.mn-main { flex: 1 1 auto; min-width: 0; }
.mn-r1 { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11.5px; color: var(--j-ink-3); }
.mn-r1 b { color: var(--j-ink); font-weight: 800; }
.mn-bar { height: 6px; margin-top: 6px; border-radius: 999px; background: var(--j-line); overflow: hidden; }
.mn-bar i { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--j-leaf-deep), var(--j-leaf)); transition: width .5s ease; }
.exp-unlock {
  flex: 0 0 auto;
  padding: 8px 10px;
  border: 0;
  border-radius: 12px;
  background: linear-gradient(135deg, #f7d774, #eeb84a);
  color: var(--j-gold-ink);
  font-size: 10.5px;
  font-weight: 800;
  line-height: 1.4;
  text-align: center;
  box-shadow: 0 4px 12px -6px rgba(238, 184, 74, .7);
  transition: transform .22s cubic-bezier(.34, 1.56, .64, 1);
}
.exp-unlock:active { transform: scale(.94); }

/* ---------- 花期 ---------- */
.flower { padding: 14px 16px 15px; }
.flower-btn { cursor: pointer; transition: border-color .16s ease, background .16s ease; }
.flower-btn:hover { border-color: var(--j-leaf-line); background: var(--j-card-2); }
.flower-hd { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.flower-hd-r { display: inline-flex; align-items: center; gap: 8px; }
.flower-chev { font-size: 10px; color: var(--j-ink-4); }
.flower-t { font-size: 13px; font-weight: 800; }
.flower-main { display: flex; align-items: center; gap: 12px; margin-top: 12px; }
.flower-gly {
  flex: 0 0 auto;
  display: inline-flex;
  width: 42px;
  height: 42px;
  align-items: center;
  justify-content: center;
  border-radius: 13px;
  background: var(--j-on-bg);
  color: var(--j-on-fg);
  font-family: var(--j-serif);
  font-size: 19px;
  font-weight: 700;
}
.flower-info { flex: 1 1 auto; min-width: 0; }
.flower-prog { height: 7px; border-radius: 999px; background: var(--j-card-3); overflow: hidden; }
.flower-prog i { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--j-amber-deep), var(--j-amber)); transition: width .5s ease; }
.flower-sub { display: flex; justify-content: space-between; gap: 8px; margin-top: 6px; font-size: 11px; color: var(--j-ink-3); }
.flower-desc { margin-top: 9px; font-size: 11.5px; color: var(--j-ink-3); line-height: 1.6; }

/* ---------- 观影 ---------- */
.watch { padding: 14px 16px; }
.watch-t { font-size: 13px; font-weight: 800; }
.watch-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 12px; margin-top: 10px; }
.w-cell { display: flex; flex-direction: column; gap: 1px; padding: 9px 10px; border-radius: 12px; background: var(--j-card-3); }
.w-cell b { font-size: 17px; font-weight: 800; line-height: 1.2; }
.w-cell span { font-size: 11px; color: var(--j-ink-3); }

/* ---------- 称号 ---------- */
.titles { padding: 14px 16px; }
.titles-hd { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.titles-hd-l { min-width: 0; }
.titles-t { font-size: 13px; font-weight: 800; }
.titles-s { margin-top: 2px; font-size: 11px; color: var(--j-ink-3); }
.titles-all { flex: 0 0 auto; padding: 4px 2px; border: 0; background: transparent; color: var(--j-ink-3); font-size: 12px; font-weight: 700; }
.titles-all:hover { color: var(--j-leaf-deep); }
.title-grid { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 10px; }
.title-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 30px;
  padding: 0 11px;
  border: 1px solid var(--j-leaf-line);
  border-radius: 999px;
  background: var(--j-card-2);
  color: var(--j-ink);
  font-size: 11.5px;
  font-weight: 700;
  transition: background .15s ease, color .15s ease, transform .12s ease;
}
.title-chip:active { transform: scale(.95); }
.title-chip.is-worn { background: var(--j-on-bg); border-color: transparent; color: var(--j-on-fg); }
.title-chip.is-locked { border-color: var(--j-line); background: var(--j-card-3); color: var(--j-ink-4); }

/* ---------- 入口行 ---------- */
.rows { padding: 2px 6px; }
.row {
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 11px 8px;
  border-bottom: 1px solid var(--j-line-soft);
  transition: background .15s ease;
  border-radius: 10px;
}
.row:last-child { border-bottom: 0; }
.row:hover { background: var(--j-card-3); }
.row-ic {
  flex: 0 0 auto;
  display: inline-flex;
  width: 32px;
  height: 32px;
  align-items: center;
  justify-content: center;
  border-radius: 10px;
  background: var(--j-leaf-soft);
  color: var(--j-leaf-deep);
  font-size: 13px;
}
.row-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 1px; }
.row-t { font-size: 13px; font-weight: 700; color: var(--j-ink); }
.row-s { font-size: 11px; color: var(--j-ink-3); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.row-chev { flex: 0 0 auto; font-size: 10px; color: var(--j-ink-4); }

/* ---------- 弹层通用 ---------- */
.sheet-desc { margin-bottom: 12px; font-size: 12.5px; line-height: 1.65; color: var(--j-ink-3); }
.sheet-label { margin: 14px 0 7px; font-size: 11.5px; font-weight: 800; letter-spacing: .04em; color: var(--j-ink-3); }
.sheet-empty { font-size: 12px; color: var(--j-ink-3); }

/* 通知 */
.ntf-list { display: flex; flex-direction: column; gap: 8px; }
.ntf-sk { height: 64px; border-radius: 12px; }
.ntf-item { padding: 10px 12px; border: 1px solid var(--j-line); border-radius: 13px; background: var(--j-card-2); }
.ntf-t { font-size: 12.5px; font-weight: 800; color: var(--j-ink); }
.ntf-m { margin-top: 3px; font-size: 12px; color: var(--j-ink-2); line-height: 1.6; white-space: pre-wrap; word-break: break-word; }
.ntf-tm { margin-top: 5px; font-size: 10.5px; color: var(--j-ink-4); }

/* 改号 */
.no-current {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
  padding: 10px 12px;
  border-radius: 14px;
  background: var(--j-leaf-soft);
  font-size: 12px;
  color: var(--j-ink-3);
}
.no-current b { flex: 0 0 auto; font-size: 20px; color: var(--j-ink); letter-spacing: .02em; }
.try-row { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; margin-top: 8px; font-size: 11.5px; color: var(--j-ink-3); }
.try-chip {
  padding: 4px 10px;
  border: 1px solid var(--j-line);
  border-radius: 999px;
  background: var(--j-card);
  color: var(--j-ink);
  font-size: 11.5px;
  font-weight: 700;
  transition: transform .2s cubic-bezier(.34, 1.56, .64, 1);
}
.try-chip:active { transform: scale(.94); }
.no-msg { margin-top: 8px; min-height: 18px; font-size: 12.5px; color: var(--j-ink-3); }
.no-msg.ok { color: var(--j-leaf-deep); font-weight: 700; }
.no-msg.err { color: var(--j-danger); }
.no-msg.warn { color: var(--j-warn); }
.no-balance { margin-top: 6px; font-size: 12px; color: var(--j-ink-3); }
.no-balance b { color: var(--j-ink); }
.no-balance.low { color: var(--j-danger); }
.fine { margin-top: 12px; font-size: 11px; color: var(--j-ink-4); line-height: 1.7; }

/* 花期 */
.fl-now {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
  padding: 10px 12px;
  border-radius: 14px;
  background: var(--j-leaf-soft);
  font-size: 12px;
  color: var(--j-ink-3);
}
.fl-now b { font-size: 16px; color: var(--j-ink); }
.fl-now-left { font-size: 11.5px; text-align: right; }
.fl-steps { display: flex; flex-direction: column; gap: 2px; }
.fl-step { display: flex; gap: 10px; padding: 10px; border-radius: 14px; }
.fl-step.cur { background: var(--j-leaf-soft); }
.fl-gly {
  flex: 0 0 auto;
  display: inline-flex;
  width: 34px;
  height: 34px;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: var(--j-card-3);
  color: var(--j-leaf-deep);
  font-family: var(--j-serif);
  font-size: 15px;
  font-weight: 700;
}
.fl-step.cur .fl-gly { background: var(--j-on-bg); color: var(--j-on-fg); }
.fl-info { min-width: 0; flex: 1 1 auto; }
.fl-name { display: flex; align-items: center; gap: 6px; font-size: 13.5px; font-weight: 700; color: var(--j-ink); }
.fl-tag { padding: 1px 7px; border-radius: 999px; background: var(--j-on-bg); color: var(--j-on-fg); font-size: 10px; font-weight: 700; }
.fl-desc { margin-top: 2px; font-size: 12px; color: var(--j-ink-3); line-height: 1.5; }
.fl-min { margin-top: 2px; font-size: 11px; color: var(--j-ink-4); }
.fl-src { display: flex; flex-wrap: wrap; gap: 6px; }
.fl-chip { padding: 5px 10px; border-radius: 999px; background: var(--j-leaf-soft); color: var(--j-leaf-deep); font-size: 11.5px; font-weight: 700; }

/* 称号墙 */
.ti-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.ti-card {
  padding: 10px 12px;
  border: 1px solid var(--j-line);
  border-radius: 14px;
  background: var(--j-card);
  text-align: left;
  transition: transform .22s cubic-bezier(.34, 1.56, .64, 1);
}
.ti-card:active { transform: scale(.96); }
.ti-card.unlocked { border-color: var(--j-leaf-line); background: var(--j-leaf-soft); }
.ti-card.worn { border-color: var(--j-leaf); box-shadow: 0 4px 14px -8px rgba(70, 98, 79, .55); }
.ti-card.locked { background: var(--j-card-3); }
.ti-nm { display: flex; align-items: center; gap: 5px; font-size: 13px; font-weight: 800; color: var(--j-ink); }
.ti-card.locked .ti-nm { color: var(--j-ink-3); }
.ti-cond { margin-top: 3px; font-size: 11px; line-height: 1.45; color: var(--j-ink-3); }
.ti-state { margin-top: 6px; font-size: 10.5px; font-weight: 800; color: var(--j-leaf-deep); }
.ti-card.locked .ti-state { color: var(--j-ink-4); }

/* 勋章墙 / 详情 */
.md-sum {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 13px 14px;
  border-radius: 16px;
  background: var(--j-on-bg);
  color: var(--j-on-fg);
}
.md-sum-ic { flex: 0 0 auto; width: 52px; height: 60px; }
.md-sum-ic :deep(svg) { width: 52px; height: 60px; display: block; }
.md-sum-tx { min-width: 0; }
.md-sum-big { font-size: 14.5px; font-weight: 800; }
.md-sum-sub { margin-top: 4px; font-size: 11px; line-height: 1.55; color: color-mix(in srgb, var(--j-on-fg) 78%, transparent); }
.md-cat {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin: 16px 0 8px;
  font-size: 13.5px;
  font-weight: 800;
  color: var(--j-ink);
}
.md-cat span:last-child { font-size: 10.5px; font-weight: 500; color: var(--j-ink-3); text-align: right; }
.md-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px 4px; }
.md-cell { display: flex; flex-direction: column; align-items: center; gap: 3px; min-width: 0; }
.md-main {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
  width: 100%;
  min-width: 0;
  padding: 2px 0;
  border: 0;
  background: transparent;
}
.md-main :deep(svg) { width: 46px; height: 54px; display: block; }
.md-cell.locked .md-main :deep(svg) { filter: grayscale(1); opacity: .82; }
.md-nm { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 10.5px; font-weight: 600; color: var(--j-ink-2); text-align: center; }
.md-got { font-size: 9.5px; font-weight: 800; color: var(--j-warn); }
.md-cond { font-size: 9px; color: var(--j-ink-4); white-space: nowrap; }
.md-bar { display: block; width: 86%; height: 4px; border-radius: 999px; background: var(--j-line); overflow: hidden; }
.md-bar i { display: block; height: 100%; border-radius: 999px; background: var(--j-leaf); }
.md-bar--lg { width: 100%; height: 6px; margin-top: 8px; }
.sim-btn {
  padding: 1px 8px;
  border: 1px solid var(--j-line);
  border-radius: 999px;
  background: var(--j-card);
  color: var(--j-ink-3);
  font-size: 9px;
  font-weight: 700;
}
.md-note { margin-top: 12px; font-size: 11px; line-height: 1.65; color: var(--j-ink-4); }

.md-d-ic { width: 112px; height: 128px; margin: 2px auto 6px; }
.md-d-ic :deep(svg) { width: 112px; height: 128px; display: block; }
.md-d-nm { text-align: center; font-size: 19px; font-weight: 800; color: var(--j-ink); }
.md-d-ti { margin-top: 4px; text-align: center; font-size: 11.5px; font-weight: 700; color: var(--j-warn); }
.md-d-ti.locked { color: var(--j-ink-4); }
.md-d-cond { margin-top: 10px; text-align: center; font-size: 12.5px; line-height: 1.65; color: var(--j-ink-3); }
.md-prog { margin-top: 12px; }
.md-prog-r1 { display: flex; align-items: center; justify-content: space-between; font-size: 11.5px; color: var(--j-ink-3); }
.md-prog-val b { font-size: 12.5px; color: var(--j-ink); }
.md-d-next { margin-top: 10px; padding: 9px 10px; border-radius: 12px; background: var(--j-leaf-soft); font-size: 11.5px; line-height: 1.55; color: var(--j-leaf-deep); }

/* ---------- 桌面：两栏铺满内容区 ---------- */
@media (min-width: 1100px) {
  .me-cols {
    display: grid;
    grid-template-columns: minmax(0, 360px) minmax(0, 1fr);
    gap: 16px;
    align-items: start;
  }
  .me-left, .me-right { gap: 14px; }
  .hero { padding: 20px 20px 18px; }
  .ava-box { width: 68px; height: 68px; font-size: 27px; }
  .watch-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
}

@media (max-width: 400px) {
  .medal-strip { gap: 2px; }
  .medal-item :deep(svg) { width: 46px; height: 54px; }
  .md-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .stats3 { gap: 6px; }
  .stat { padding: 9px 8px 8px; }
}
</style>
