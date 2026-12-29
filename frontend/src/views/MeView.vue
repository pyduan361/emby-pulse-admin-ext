<script setup>
/**
 * 个人中心（会员 / 管理员统一入口）：资料、有效期、花期、签到、称号、求片计数、通知。
 * 旧版 sheets 里的勋章墙 / 解锁动画不在本页重复实现（旧版 /me 仍保留），
 * 核心数据与操作仍走同一组接口：/api/requests/check、/api/user/points/identity、
 * /api/user/points/checkin、/api/user/points/title/wear、/api/user/source、
 * /api/user/avatar、/api/notifications。
 */
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import * as api from '../api'
import { useAuthStore } from '../stores/auth'
import { useUiStore } from '../stores/ui'
import ModalSheet from '../components/ModalSheet.vue'

const auth = useAuthStore()
const ui = useUiStore()
const router = useRouter()

const FLOWER_STAGES = [
  { gy: '苞', name: '花苞', min: 0, desc: '基础求片与签到，开启茉莉号' },
  { gy: '绽', name: '初绽', min: 100, desc: '开启称号墙与改号功能' },
  { gy: '放', name: '盛放', min: 300, desc: '求片优先处理，解锁「盛放」专属称号' },
  { gy: '王', name: '花王', min: 800, desc: '「花王」专属称号，靓号优先选号，求片免茉莉币' }
]

const loading = ref(true)
const identity = ref(null)
const reqCount = ref(null)
const checkinBusy = ref(false)
const sourceBusy = ref(false)
const avatarBusy = ref(false)
const fileInput = ref(null)

const notifOpen = ref(false)
const notifLoading = ref(false)
const notifs = ref([])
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

const embyBadge = computed(() => String(source.value.label || profile.value.emby_status_short || ''))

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

async function onCheckin() {
  if (checkinBusy.value || signed.value) return
  checkinBusy.value = true
  try {
    const d = await api.checkin()
    if (d && d.status === 'success') {
      ui.toast(d.message || '签到成功', 'success')
    } else {
      ui.toast((d && d.message) || '签到失败', 'error')
    }
  } catch (e) {
    ui.toast((e && e.message) || '签到失败', 'error')
  } finally {
    checkinBusy.value = false
    await loadIdentity()
  }
}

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

async function refreshUnread() {
  try {
    const d = await api.fetchNotifications(1)
    if (d && d.success) unread.value = Number(d.unread_count || 0)
  } catch (e) { /* ignore */ }
}

async function openNotifications() {
  notifOpen.value = true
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

onMounted(() => {
  loadAll()
  refreshUnread()
})
</script>

<template>
  <div class="me-page">
    <div v-if="loading && !profile.Id && !identity" class="me-skeleton">
      <div class="ep-skeleton sk-hero" />
      <div class="ep-skeleton sk-card" />
    </div>

    <div v-else class="me-grid">
      <!-- 左列：资料卡 -->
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
                @error="($event.target.style.display = 'none')"
              />
              <span v-if="avatarBusy" class="ava-mask"><i class="fa-solid fa-spinner fa-spin" aria-hidden="true" /></span>
            </span>
            <span class="ava-edit"><i class="fa-solid fa-pen" aria-hidden="true" /></span>
          </button>
          <input ref="fileInput" type="file" accept="image/*" class="sr-only" @change="onAvatarPicked" />

          <div class="hero-main">
            <div class="name-row">
              <span class="name">{{ userName }}</span>
              <span v-if="wornTitle" class="title-badge">{{ wornTitle.name }}</span>
            </div>
            <div class="jasmine-line">
              <span>茉莉号</span><b class="ep-num">{{ id.jasmine_no || '—' }}</b>
            </div>
            <div class="join-line">第 {{ id.join_seq || 0 }} 位花友 · 入驻 {{ id.join_days || 0 }} 天</div>
            <div class="meta-row">
              <span v-if="embyBadge" class="ep-badge">{{ embyBadge }}</span>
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
          <button type="button" class="stat" :class="{ 'is-done': signed }" :disabled="signed || checkinBusy" @click="onCheckin">
            <span class="stat-k">今日</span>
            <span class="stat-v">{{ signed ? '已签到' : '未签到' }}</span>
            <span class="stat-more">{{ signed ? '明天再来' : (checkinBusy ? '签到中…' : '点击签到') }}</span>
          </button>
          <router-link class="stat" to="/me/reqs">
            <span class="stat-k">我的求片</span>
            <span class="stat-v ep-num">{{ reqCount == null ? '—' : reqCount }}</span>
            <span class="stat-more">全部 ›</span>
          </router-link>
        </div>
      </section>

      <!-- 右列：花期 / 观影 / 称号 / 快捷入口 -->
      <div class="me-col">
        <section class="ep-card flower">
          <div class="flower-hd">
            <div class="flower-t">花期等级</div>
            <span class="ep-badge"><i class="fa-solid fa-seedling" aria-hidden="true" /> {{ flower.cur.name }}</span>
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
            <div class="titles-t">我的称号</div>
            <div class="titles-s">点已解锁称号即可佩戴 / 卸下</div>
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

        <section class="quick">
          <a class="tile" href="/reqs"><span class="tile-ic"><i class="fa-solid fa-film" aria-hidden="true" /></span><span>求片</span></a>
          <router-link class="tile" to="/me/reqs"><span class="tile-ic"><i class="fa-solid fa-clapperboard" aria-hidden="true" /></span><span>我的求片</span></router-link>
          <a class="tile" href="/playreport"><span class="tile-ic"><i class="fa-solid fa-circle-play" aria-hidden="true" /></span><span>播放记录</span></a>
          <a class="tile" href="/me/favs"><span class="tile-ic"><i class="fa-solid fa-heart" aria-hidden="true" /></span><span>收藏</span></a>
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
          <a class="row" href="/me/lines">
            <span class="row-ic"><i class="fa-solid fa-server" aria-hidden="true" /></span>
            <span class="row-main"><span class="row-t">Emby 线路</span><span class="row-s">内网 / 外网地址查看</span></span>
            <i class="fa-solid fa-chevron-right row-chev" aria-hidden="true" />
          </a>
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
          <a class="row" href="/menu">
            <span class="row-ic"><i class="fa-solid fa-sliders" aria-hidden="true" /></span>
            <span class="row-main"><span class="row-t">账号设置</span><span class="row-s">通知、深色模式与退出登录</span></span>
            <i class="fa-solid fa-chevron-right row-chev" aria-hidden="true" />
          </a>
        </section>
      </div>
    </div>

    <!-- 通知抽屉 -->
    <ModalSheet v-model="notifOpen" title="通知">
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
        <a class="ep-btn ep-btn--block" href="/menu">通知设置</a>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.me-page { max-width: 1120px; margin: 0 auto; }
.me-skeleton { display: flex; flex-direction: column; gap: 12px; }
.sk-hero { height: 220px; border-radius: 22px; }
.sk-card { height: 150px; border-radius: 20px; }

.me-grid { display: grid; grid-template-columns: 1fr; gap: 12px; }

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
}
.jasmine-line { display: inline-flex; align-items: baseline; gap: 6px; margin-top: 6px; font-size: 11.5px; color: var(--j-ink-3); }
.jasmine-line b { font-size: 13px; font-weight: 800; color: var(--j-ink); letter-spacing: .04em; }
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

/* ---------- 右列 ---------- */
.me-col { display: flex; flex-direction: column; gap: 12px; min-width: 0; }

.flower { padding: 14px 16px 15px; }
.flower-hd { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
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

.watch { padding: 14px 16px; }
.watch-t { font-size: 13px; font-weight: 800; }
.watch-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 12px; margin-top: 10px; }
.w-cell { display: flex; flex-direction: column; gap: 1px; padding: 9px 10px; border-radius: 12px; background: var(--j-card-3); }
.w-cell b { font-size: 17px; font-weight: 800; line-height: 1.2; }
.w-cell span { font-size: 11px; color: var(--j-ink-3); }

.titles { padding: 14px 16px; }
.titles-hd { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.titles-t { font-size: 13px; font-weight: 800; }
.titles-s { font-size: 11px; color: var(--j-ink-3); }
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

/* ---------- 通知 ---------- */
.ntf-list { display: flex; flex-direction: column; gap: 8px; }
.ntf-sk { height: 64px; border-radius: 12px; }
.ntf-item { padding: 10px 12px; border: 1px solid var(--j-line); border-radius: 13px; background: var(--j-card-2); }
.ntf-t { font-size: 12.5px; font-weight: 800; color: var(--j-ink); }
.ntf-m { margin-top: 3px; font-size: 12px; color: var(--j-ink-2); line-height: 1.6; white-space: pre-wrap; word-break: break-word; }
.ntf-tm { margin-top: 5px; font-size: 10.5px; color: var(--j-ink-4); }

/* ---------- 桌面：左右两栏 ---------- */
@media (min-width: 980px) {
  .me-grid {
    grid-template-columns: minmax(0, 380px) minmax(0, 1fr);
    gap: 16px;
    align-items: start;
  }
  .hero { padding: 20px 20px 18px; position: sticky; top: 16px; }
  .me-col { gap: 14px; }
  .ava-box { width: 68px; height: 68px; font-size: 27px; }
  .watch-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
}
</style>
