<script setup>
/**
 * 机器人助手（管理端）：/api/bot/settings（GET/POST）、/api/bot/test、
 * /api/bot/test_wecom、/api/bot/stats_push_now?period=day|week
 * 推送总控、TG / 企业微信 / 钉钉配置、通知频道列表、库扫描兜底、榜单定时推送、指令速查。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import { api } from '../api/client'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()

const loading = ref(true)
const saving = ref(false)
const savedOk = ref(false)
const show = reactive({})
const webhookToken = ref('embypulse')

const form = reactive({
  tg_bot_token: '',
  tg_chat_id: '',
  wecom_corpid: '',
  wecom_corpsecret: '',
  wecom_agentid: '',
  wecom_touser: '@all',
  wecom_proxy_url: 'https://qyapi.weixin.qq.com',
  wecom_token: '',
  wecom_aeskey: '',
  dingtalk_enable: false,
  dingtalk_webhook: '',
  dingtalk_secret: '',
  enable_bot: false,
  enable_notify: false,
  enable_library_notify: false,
  channel_bot_token: '',
  library_scan_enable: true,
  library_scan_interval: 10,
  stats_push_enable: false,
  stats_push_daily: true,
  stats_push_day: '',
  stats_push_weekly: true,
  stats_push_weekday: '',
  stats_push_week_time: ''
})

const LIB_TYPES = [
  ['movie', '电影'],
  ['series', '剧集'],
  ['episode', '单集'],
  ['stats', '榜单']
]
const LIB_CHANNELS = [
  ['tg_bot', 'TG 机器人'],
  ['tg_channel', 'TG 频道'],
  ['wecom', '企业微信'],
  ['dingtalk', '钉钉']
]
const STATS_CHANNELS = [
  ['tg_bot', 'TG 机器人'],
  ['tg_channel', 'TG 频道'],
  ['wecom', '企业微信']
]
const WEEKDAYS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
const COMMANDS = [
  ['/stats', '每日/周 播放统计报表'],
  ['/now', '服务器实时正在播放'],
  ['/latest', '最近入库的最新影视'],
  ['/recent', '全站最近十条历史'],
  ['/search', '搜索影视 (接关键词)'],
  ['/check', '服务器网络连通性检查']
]

// 频道列表
const chanRows = ref([])
// 入库通知渠道复选框（默认 tg_bot）
const libChannels = ref(['tg_bot'])
// 榜单推送渠道（默认 tg_channel）
const statsChannels = ref(['tg_channel'])

const host = computed(() => window.location.protocol + '//' + window.location.host)
const webhookUrl = computed(() => `${host.value}/api/v1/webhook?token=${webhookToken.value}`)
const wecomWebhookUrl = computed(() => `${host.value}/api/bot/wecom_webhook`)

function toggleShow(key) { show[key] = !show[key] }

function setLibChannels(list) {
  libChannels.value = Array.isArray(list) && list.length ? list.map(String) : ['tg_bot']
}
function setStatsChannels(list) {
  statsChannels.value = Array.isArray(list) && list.length ? list.map(String) : ['tg_channel']
}

function addChannel() {
  chanRows.value.push({ chat_id: '', name: '', enabled: true, notify_types: [] })
}
function removeChannel(i) { chanRows.value.splice(i, 1) }
function hasChanType(row, val) {
  return (row.notify_types || []).map((t) => String(t).toLowerCase()).includes(val)
}
function setChanType(row, val, on) {
  const cur = new Set((row.notify_types || []).map((t) => String(t).toLowerCase()))
  if (on) cur.add(val); else cur.delete(val)
  row.notify_types = Array.from(cur)
}
function collectChannels() {
  return chanRows.value
    .filter((r) => String(r.chat_id || '').trim())
    .map((r) => ({
      chat_id: String(r.chat_id).trim(),
      name: String(r.name || '').trim() || String(r.chat_id).trim(),
      enabled: r.enabled !== false,
      notify_types: (r.notify_types || []).map((t) => String(t).toLowerCase())
    }))
}

async function load() {
  loading.value = true
  try {
    const d = await api.get('/api/bot/settings')
    if (d && d.status === 'success') {
      const v = d.data || {}
      ;['tg_bot_token', 'tg_chat_id', 'wecom_corpid', 'wecom_corpsecret', 'wecom_agentid', 'wecom_token', 'wecom_aeskey', 'dingtalk_webhook', 'dingtalk_secret', 'channel_bot_token', 'stats_push_day', 'stats_push_week_time'].forEach((k) => {
        form[k] = v[k] || ''
      })
      form.wecom_touser = v.wecom_touser || '@all'
      form.wecom_proxy_url = v.wecom_proxy_url || 'https://qyapi.weixin.qq.com'
      form.dingtalk_enable = !!v.dingtalk_enable
      form.enable_bot = !!v.enable_bot
      form.enable_notify = !!v.enable_notify
      form.enable_library_notify = !!v.enable_library_notify
      form.library_scan_enable = v.library_scan_enable !== false
      form.library_scan_interval = v.library_scan_interval || 10
      form.stats_push_enable = v.stats_push_enable === true
      form.stats_push_daily = v.stats_push_daily !== false
      form.stats_push_weekly = v.stats_push_weekly !== false
      form.stats_push_weekday = v.stats_push_weekday ? String(v.stats_push_weekday) : ''
      webhookToken.value = v.webhook_token || 'embypulse'

      let rows = []
      try { rows = JSON.parse(v.notify_channels || '[]') || [] } catch (e) { rows = [] }
      if (!Array.isArray(rows)) rows = []
      chanRows.value = rows.map((r) => ({
        chat_id: r.chat_id || '',
        name: r.name || '',
        enabled: r.enabled !== false,
        notify_types: Array.isArray(r.notify_types) ? r.notify_types.map((t) => String(t).toLowerCase()) : []
      }))
      let libs = null
      try { libs = JSON.parse(v.library_notify_channels || 'null') } catch (e) { libs = null }
      setLibChannels(libs)
      let sts = null
      try { sts = JSON.parse(v.stats_push_channels || 'null') } catch (e) { sts = null }
      setStatsChannels(sts)
    }
  } catch (e) {
    ui.toast('机器人配置加载失败', 'error')
  } finally {
    loading.value = false
  }
}

function validTime(raw) {
  const m = String(raw || '').match(/^([0-9]{1,2}):([0-5][0-9])$/)
  return !!m && Number(m[1]) <= 23
}

async function saveConfig() {
  const spDay = String(form.stats_push_day || '').trim()
  const spWeekTime = String(form.stats_push_week_time || '').trim()
  const spWdRaw = String(form.stats_push_weekday || '').trim()
  if (form.stats_push_enable && form.stats_push_daily && !spDay) { ui.toast('请先设置日榜推送时间（HH:MM），再开启定时推送。', 'warn'); return false }
  if (form.stats_push_enable && form.stats_push_daily && !validTime(spDay)) { ui.toast('日榜推送时间格式不正确，请使用 HH:MM（00:00–23:59）。', 'warn'); return false }
  if (form.stats_push_enable && form.stats_push_weekly && !spWeekTime) { ui.toast('请先设置周榜推送时间（HH:MM），再开启定时推送。', 'warn'); return false }
  if (form.stats_push_enable && form.stats_push_weekly && !validTime(spWeekTime)) { ui.toast('周榜推送时间格式不正确，请使用 HH:MM（00:00–23:59）。', 'warn'); return false }
  if (form.stats_push_enable && form.stats_push_weekly && !spWdRaw) { ui.toast('请先选择周榜推送的星期。', 'warn'); return false }

  saving.value = true
  savedOk.value = false
  const payload = {
    ...form,
    wecom_touser: form.wecom_touser || '@all',
    wecom_proxy_url: form.wecom_proxy_url || 'https://qyapi.weixin.qq.com',
    library_scan_interval: parseInt(form.library_scan_interval || '10', 10),
    notify_channels: JSON.stringify(collectChannels()),
    library_notify_channels: JSON.stringify(libChannels.value),
    stats_push_day: spDay,
    stats_push_weekday: spWdRaw ? parseInt(spWdRaw, 10) : 0,
    stats_push_week_time: spWeekTime,
    stats_push_channels: JSON.stringify(statsChannels.value)
  }
  try {
    const d = await api.post('/api/bot/settings', payload)
    if (!d || d.status !== 'success') throw new Error((d && d.message) || '请检查配置')
    savedOk.value = true
    ui.toast('保存成功并重载', 'success')
    setTimeout(() => { savedOk.value = false }, 2000)
    load()
    return true
  } catch (e) {
    ui.toast('保存失败：' + ((e && e.message) || '请检查配置'), 'error')
    return false
  } finally {
    saving.value = false
  }
}

const testing = ref('')
async function testConnection() {
  if (!(await saveConfig())) return
  testing.value = 'tg'
  try {
    const d = await api.post('/api/bot/test')
    ui.toast(d && d.status === 'success' ? '测试消息已成功发送至 Telegram！' : '发送失败: ' + ((d && d.message) || ''), d && d.status === 'success' ? 'success' : 'error')
  } catch (e) {
    ui.toast('网络错误', 'error')
  } finally {
    testing.value = ''
  }
}
async function testWeComConnection() {
  if (!(await saveConfig())) return
  testing.value = 'wecom'
  try {
    const d = await api.post('/api/bot/test_wecom')
    ui.toast(d && d.status === 'success' ? '测试消息已成功发送至企业微信！' : '发送失败: ' + ((d && d.message) || ''), d && d.status === 'success' ? 'success' : 'error')
  } catch (e) {
    ui.toast('网络错误', 'error')
  } finally {
    testing.value = ''
  }
}

const pushing = ref('')
async function testStatsPush(period) {
  pushing.value = period
  ui.toast('正在生成榜单，稍等一下…', 'info')
  try {
    const d = await api.post('/api/bot/stats_push_now', null, { params: { period } })
    ui.toast(d && d.status === 'success' ? (d.message || '已发送') : ((d && d.message) || '发送失败'), d && d.status === 'success' ? 'success' : 'error')
  } catch (e) {
    ui.toast('网络错误', 'error')
  } finally {
    pushing.value = ''
  }
}

onMounted(load)
</script>

<template>
  <div class="bot-page">
    <PageHero title="通知与机器人" subtitle="配置双通道同步推送与指令交互" eyebrow="BOT & NOTIFY">
      <template #actions>
        <button type="button" class="ep-btn ep-btn--sm" :disabled="saving" @click="saveConfig">
          <i class="fa-solid" :class="savedOk ? 'fa-check' : 'fa-floppy-disk'" />
          {{ saving ? '保存中…' : savedOk ? '已保存' : '保存配置' }}
        </button>
      </template>
    </PageHero>

    <div v-if="loading" class="ep-card state"><i class="fa-solid fa-circle-notch fa-spin" /><span>加载配置中…</span></div>

    <template v-else>
      <div class="cols">
        <div class="col">
          <!-- 推送场景总控 -->
          <section class="ep-card block">
            <h3 class="block-h"><i class="fa-solid fa-tower-broadcast" />推送场景总控</h3>
            <div class="sw-row">
              <div><b>启用底层引擎</b><small>总开关，必须开启才能生效</small></div>
              <button type="button" class="ep-sw" :class="{ on: form.enable_bot }" role="switch" :aria-checked="form.enable_bot" @click="form.enable_bot = !form.enable_bot"><i /></button>
            </div>
            <div class="sw-row">
              <div><b>播放状态通知</b><small>有人开始或停止播放时发送</small></div>
              <button type="button" class="ep-sw" :class="{ on: form.enable_notify }" role="switch" :aria-checked="form.enable_notify" @click="form.enable_notify = !form.enable_notify"><i /></button>
            </div>
            <div class="sw-row">
              <div><b>新资源入库通知</b><small>需配合 Emby Webhook 使用</small></div>
              <button type="button" class="ep-sw" :class="{ on: form.enable_library_notify }" role="switch" :aria-checked="form.enable_library_notify" @click="form.enable_library_notify = !form.enable_library_notify"><i /></button>
            </div>
            <div v-if="form.enable_library_notify" class="hook-box">
              <label class="ep-label">请在 Emby Webhook 填入：</label>
              <input class="ep-input mono" :value="webhookUrl" readonly @focus="$event.target.select()">
            </div>
          </section>

          <!-- 通知频道列表 -->
          <section class="ep-card block">
            <div class="block-head">
              <h3 class="block-h"><i class="fa-solid fa-list-ul" />频道列表</h3>
              <button type="button" class="ep-btn ep-btn--sm" @click="addChannel"><i class="fa-solid fa-plus" /> 添加</button>
            </div>
            <p class="hint">先把 bot 拉进频道并设为管理员，频道 ID 形如 <code>-1001234567890</code>。<br>类型不勾 = 全收；勾了只发勾的类型。要用「TG 频道」渠道，上面的胶囊按钮也得勾上。</p>
            <div v-if="!chanRows.length" class="empty-line">还没有频道。点右上「添加」加一个。</div>
            <div v-for="(row, i) in chanRows" :key="i" class="chan-item">
              <div class="chan-line">
                <input v-model="row.chat_id" class="ep-input mono" placeholder="-1001234567890" aria-label="频道 ID">
                <input v-model="row.name" class="ep-input name" placeholder="备注名" aria-label="备注名">
                <button type="button" class="ep-sw sm" :class="{ on: row.enabled !== false }" role="switch" title="启用" @click="row.enabled = !(row.enabled !== false)"><i /></button>
                <button type="button" class="del-btn" title="删除" @click="removeChannel(i)"><i class="fa-solid fa-trash-can" /></button>
              </div>
              <div class="chan-types">
                <span>收哪几类</span>
                <button
                  v-for="[val, label] in LIB_TYPES"
                  :key="val"
                  type="button"
                  class="type-chip"
                  :class="{ on: hasChanType(row, val) }"
                  @click="setChanType(row, val, !hasChanType(row, val))"
                >{{ label }}</button>
              </div>
            </div>
          </section>

          <!-- 运营 bot -->
          <section class="ep-card block">
            <h3 class="block-h"><i class="fa-solid fa-robot" />运营 bot（可选）</h3>
            <p class="hint">这个 bot 干两件事：① 往频道发入库通知（Telegram 规定必须是被拉进频道的 bot）；② 发管理员私聊通知（任务执行完成、登录/播放提醒、商城兑换、风控告警等），这样就不会混进主 bot 的用户私聊。<br>留空 = 全部用主 bot。填了之后要先在 TG 里私聊这个 bot 发一条 <code>/start</code>，否则它没法给你推送。带按钮的管理操作（求片审批等）仍由主 bot 发，不受影响。</p>
            <label class="ep-label">运营 Bot Token</label>
            <div class="pw-wrap">
              <input v-model="form.channel_bot_token" class="ep-input mono" :type="show.channel_bot_token ? 'text' : 'password'" autocomplete="off">
              <button type="button" class="pw-eye" aria-label="显示/隐藏" @click="toggleShow('channel_bot_token')"><i class="fa-solid" :class="show.channel_bot_token ? 'fa-eye-slash' : 'fa-eye'" /></button>
            </div>
          </section>

          <!-- 钉钉机器人 -->
          <section class="ep-card block">
            <div class="block-head">
              <h3 class="block-h"><i class="fa-solid fa-comment-dots" />钉钉机器人（可选）</h3>
              <button type="button" class="ep-sw sm" :class="{ on: form.dingtalk_enable }" role="switch" aria-label="启用钉钉" @click="form.dingtalk_enable = !form.dingtalk_enable"><i /></button>
            </div>
            <p class="hint">群里的自定义机器人 webhook：群设置 → 智能群助手 → 添加机器人 → 自定义。想收入库通知，上面「发给谁」里也要勾上「钉钉」。<br>只推纯文字摘要（钉钉不认 HTML 标签），配了加签就填密钥，自动算签名。</p>
            <label class="ep-label">Webhook</label>
            <input v-model="form.dingtalk_webhook" class="ep-input mono" placeholder="https://oapi.dingtalk.com/robot/send?access_token=...">
            <label class="ep-label">加签密钥（选填）</label>
            <div class="pw-wrap">
              <input v-model="form.dingtalk_secret" class="ep-input mono" :type="show.dingtalk_secret ? 'text' : 'password'" autocomplete="off" placeholder="SEC...">
              <button type="button" class="pw-eye" aria-label="显示/隐藏" @click="toggleShow('dingtalk_secret')"><i class="fa-solid" :class="show.dingtalk_secret ? 'fa-eye-slash' : 'fa-eye'" /></button>
            </div>
          </section>
        </div>

        <div class="col">
          <!-- 发给谁 -->
          <section class="ep-card block">
            <h3 class="block-h"><i class="fa-solid fa-paper-plane" />发给谁</h3>
            <div class="chip-row">
              <button
                v-for="[val, label] in LIB_CHANNELS"
                :key="val"
                type="button"
                class="chan-chip"
                :class="{ on: libChannels.includes(val) }"
                @click="libChannels = libChannels.includes(val) ? libChannels.filter((x) => x !== val) : [...libChannels, val]"
              >{{ label }}</button>
            </div>
            <p class="hint">「TG 机器人」发到上面 Admin Chat ID 里的每个人。</p>
          </section>

          <!-- 库扫描兜底 -->
          <section class="ep-card block">
            <div class="block-head">
              <h3 class="block-h"><i class="fa-solid fa-radar" />库扫描兜底</h3>
              <button type="button" class="ep-sw sm" :class="{ on: form.library_scan_enable }" role="switch" aria-label="库扫描" @click="form.library_scan_enable = !form.library_scan_enable"><i /></button>
            </div>
            <p class="hint">不装 Webhook 也能发现新片：每 <input v-model.number="form.library_scan_interval" type="number" min="1" max="60" class="num-mini" :disabled="!form.library_scan_enable"> 分钟扫一次 Emby 库。第一次开启只记录基线、不发消息，之后按 itemId 去重。新增多少条就推多少条，不设上限；一次涌入很多条时每条间隔几秒，避免频道限流。<br>与 Webhook 同时开不会重复推送（同一条只发一次）；扫描按单个视频文件逐条比对（电影 + 每一集），新集入库、同一集换片源或文件大小变化都会推。</p>
          </section>

          <!-- Telegram 通道 -->
          <section class="ep-card block">
            <div class="block-head">
              <h3 class="block-h"><i class="fa-brands fa-telegram" />Telegram 通道</h3>
              <button type="button" class="ep-btn ep-btn--sm" :disabled="testing === 'tg'" @click="testConnection">
                <i class="fa-solid" :class="testing === 'tg' ? 'fa-spinner fa-spin' : 'fa-paper-plane'" /> 发送测试
              </button>
            </div>
            <label class="ep-label">Bot Token</label>
            <div class="pw-wrap">
              <input v-model="form.tg_bot_token" class="ep-input mono" :type="show.tg_bot_token ? 'text' : 'password'" autocomplete="off" placeholder="123456:ABC...">
              <button type="button" class="pw-eye" aria-label="显示/隐藏" @click="toggleShow('tg_bot_token')"><i class="fa-solid" :class="show.tg_bot_token ? 'fa-eye-slash' : 'fa-eye'" /></button>
            </div>
            <label class="ep-label">Admin Chat ID</label>
            <input v-model="form.tg_chat_id" class="ep-input mono" placeholder="你的 Telegram 数字 ID">
            <p class="hint">只有这里的 ID（或绑定了 Emby 管理员账号的人）能看到「👮 管理菜单」、使用 /new /users 等管理命令。不知道自己 ID 就在 Bot 里发 <code>/whoami</code>。</p>
          </section>

          <!-- 企业微信 -->
          <section class="ep-card block">
            <div class="block-head">
              <h3 class="block-h"><i class="fa-solid fa-building" />企业微信（推送）</h3>
              <button type="button" class="ep-btn ep-btn--sm" :disabled="testing === 'wecom'" @click="testWeComConnection">
                <i class="fa-solid" :class="testing === 'wecom' ? 'fa-spinner fa-spin' : 'fa-paper-plane'" /> 发送测试
              </button>
            </div>
            <div class="two">
              <div>
                <label class="ep-label">企业 ID</label>
                <input v-model="form.wecom_corpid" class="ep-input mono">
              </div>
              <div>
                <label class="ep-label">应用 ID</label>
                <input v-model="form.wecom_agentid" class="ep-input mono">
              </div>
            </div>
            <label class="ep-label">Secret</label>
            <div class="pw-wrap">
              <input v-model="form.wecom_corpsecret" class="ep-input mono" :type="show.wecom_corpsecret ? 'text' : 'password'" autocomplete="off">
              <button type="button" class="pw-eye" aria-label="显示/隐藏" @click="toggleShow('wecom_corpsecret')"><i class="fa-solid" :class="show.wecom_corpsecret ? 'fa-eye-slash' : 'fa-eye'" /></button>
            </div>
            <label class="ep-label">ToUser</label>
            <input v-model="form.wecom_touser" class="ep-input mono" placeholder="@all">

            <h4 class="sub-h">企微交互指令回调</h4>
            <div class="two">
              <div>
                <label class="ep-label">回调 Token (选填)</label>
                <div class="pw-wrap">
                  <input v-model="form.wecom_token" class="ep-input mono" :type="show.wecom_token ? 'text' : 'password'" autocomplete="off">
                  <button type="button" class="pw-eye" aria-label="显示/隐藏" @click="toggleShow('wecom_token')"><i class="fa-solid" :class="show.wecom_token ? 'fa-eye-slash' : 'fa-eye'" /></button>
                </div>
              </div>
              <div>
                <label class="ep-label">Encoding AESKey (选填)</label>
                <div class="pw-wrap">
                  <input v-model="form.wecom_aeskey" class="ep-input mono" :type="show.wecom_aeskey ? 'text' : 'password'" autocomplete="off">
                  <button type="button" class="pw-eye" aria-label="显示/隐藏" @click="toggleShow('wecom_aeskey')"><i class="fa-solid" :class="show.wecom_aeskey ? 'fa-eye-slash' : 'fa-eye'" /></button>
                </div>
              </div>
            </div>
            <label class="ep-label">企微后台回调 URL 填入：</label>
            <input class="ep-input mono" :value="wecomWebhookUrl" readonly @focus="$event.target.select()">
          </section>

          <!-- API 代理 -->
          <section class="ep-card block">
            <h3 class="block-h"><i class="fa-solid fa-network-wired" />企业微信 API 代理</h3>
            <label class="ep-label">API 转发地址</label>
            <input v-model="form.wecom_proxy_url" class="ep-input mono" placeholder="https://qyapi.weixin.qq.com">
            <p class="hint">企微限制了企业可信 IP 白名单。如果你的公网 IP 会变动，建议使用反向代理转发 qyapi 域名。</p>
          </section>

          <!-- 榜单定时推送 -->
          <section class="ep-card block">
            <div class="block-head">
              <h3 class="block-h"><i class="fa-solid fa-trophy" />播放榜单定时推送</h3>
              <button type="button" class="ep-sw sm" :class="{ on: form.stats_push_enable }" role="switch" aria-label="启用定时推送" @click="form.stats_push_enable = !form.stats_push_enable"><i /></button>
            </div>
            <p class="hint">到点自动把日榜/周榜发出去；严格按下方设定时间触发，不会使用默认时间。</p>
            <div class="push-box" :class="{ off: !form.stats_push_enable }">
              <div class="push-row">
                <label class="ck"><input v-model="form.stats_push_daily" type="checkbox"> 日榜</label>
                <input v-model="form.stats_push_day" type="time" class="ep-input time-in" aria-label="日榜推送时间">
              </div>
              <div class="push-row">
                <label class="ck"><input v-model="form.stats_push_weekly" type="checkbox"> 周榜</label>
                <select v-model="form.stats_push_weekday" class="ep-input sel-in" aria-label="周榜推送星期">
                  <option value="">请选择</option>
                  <option v-for="(w, i) in WEEKDAYS" :key="w" :value="String(i + 1)">{{ w }}</option>
                </select>
                <input v-model="form.stats_push_week_time" type="time" class="ep-input time-in" aria-label="周榜推送时间">
              </div>
              <div class="push-row wrap">
                <span class="push-lb">发给谁</span>
                <button
                  v-for="[val, label] in STATS_CHANNELS"
                  :key="val"
                  type="button"
                  class="chan-chip sm"
                  :class="{ on: statsChannels.includes(val) }"
                  @click="statsChannels = statsChannels.includes(val) ? statsChannels.filter((x) => x !== val) : [...statsChannels, val]"
                >{{ label }}</button>
              </div>
            </div>
            <div class="push-test">
              <button type="button" class="ep-btn ep-btn--sm" :disabled="!!pushing" @click="testStatsPush('day')">
                <i class="fa-solid" :class="pushing === 'day' ? 'fa-spinner fa-spin' : 'fa-paper-plane'" /> 立即试推日榜
              </button>
              <button type="button" class="ep-btn ep-btn--sm" :disabled="!!pushing" @click="testStatsPush('week')">
                <i class="fa-solid" :class="pushing === 'week' ? 'fa-spinner fa-spin' : 'fa-paper-plane'" /> 立即试推周榜
              </button>
            </div>
            <p class="hint">日榜口径＝昨天全天；周榜口径＝最近 7 天。试推用的是<strong>已保存</strong>的「发给谁」，改完先点右上角保存。</p>
          </section>

          <!-- 指令速查 -->
          <section class="ep-card block">
            <h3 class="block-h"><i class="fa-solid fa-terminal" />内置指令速查</h3>
            <div class="cmd-grid">
              <div v-for="[cmd, desc] in COMMANDS" :key="cmd" class="cmd">
                <code>{{ cmd }}</code><span>{{ desc }}</span>
              </div>
            </div>
          </section>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.bot-page { display: flex; flex-direction: column; gap: 14px; color: var(--j-ink); }
.state { display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 30px 16px; font-size: 12.5px; color: var(--j-ink-3); }
.state i { font-size: 20px; color: var(--j-leaf); }
.cols { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 14px; align-items: start; }
.col { display: flex; flex-direction: column; gap: 14px; }
.block { padding: 16px 18px; }
.block-h { margin: 0 0 12px; font-size: 14px; font-weight: 800; display: flex; align-items: center; gap: 8px; }
.block-h i { font-size: 13px; color: var(--j-leaf); }
.block-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 10px; }
.block-head .block-h { margin: 0; }
.hint { margin: 0 0 10px; font-size: 11.5px; line-height: 1.65; color: var(--j-ink-3); }
.hint code, .cmd code { font-family: ui-monospace, monospace; font-size: 11px; background: var(--j-card-3); padding: 1px 5px; border-radius: 5px; }
.sw-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 0; border-top: 1px solid var(--j-line-soft); }
.sw-row:first-of-type { border-top: 0; }
.sw-row b { display: block; font-size: 13px; }
.sw-row small { display: block; font-size: 11px; color: var(--j-ink-3); margin-top: 2px; }
.ep-sw { position: relative; width: 40px; height: 22px; flex: 0 0 auto; border-radius: 999px; background: var(--j-card-3); border: 1px solid var(--j-line); transition: .2s; }
.ep-sw i { position: absolute; left: 2px; top: 2px; width: 16px; height: 16px; border-radius: 50%; background: #fff; box-shadow: 0 1px 3px rgba(0,0,0,.2); transition: .2s; }
.ep-sw.on { background: var(--j-leaf-deep); border-color: var(--j-leaf-deep); }
.ep-sw.on i { transform: translateX(18px); }
.ep-sw.sm { width: 34px; height: 19px; }
.ep-sw.sm i { width: 13px; height: 13px; }
.ep-sw.sm.on i { transform: translateX(15px); }
.hook-box { margin-top: 8px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
.pw-wrap { position: relative; }
.pw-wrap .ep-input { padding-right: 36px; width: 100%; }
.pw-eye { position: absolute; right: 4px; top: 50%; transform: translateY(-50%); width: 30px; height: 30px; border: 0; background: transparent; color: var(--j-ink-4); font-size: 12px; }
.ep-label { display: block; margin: 10px 2px 5px; font-size: 11px; font-weight: 700; color: var(--j-ink-3); }
.block-h + .hint + .ep-label { margin-top: 0; }
.two { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.sub-h { margin: 16px 0 2px; font-size: 12.5px; font-weight: 800; color: var(--j-ink-2); }
.empty-line { font-size: 11.5px; color: var(--j-ink-3); background: var(--j-card-2); border-radius: 10px; padding: 10px; text-align: center; }
.chan-item { background: var(--j-card-2); border: 1px solid var(--j-line-soft); border-radius: 12px; padding: 9px; margin-bottom: 8px; }
.chan-line { display: flex; align-items: center; gap: 6px; }
.chan-line .ep-input { height: 32px; font-size: 11.5px; padding: 0 8px; }
.chan-line .name { width: 92px; flex: 0 0 auto; }
.chan-line .ep-input:first-child { flex: 1 1 auto; min-width: 0; }
.del-btn { width: 28px; height: 28px; flex: 0 0 auto; border: 0; border-radius: 8px; background: transparent; color: var(--j-ink-4); font-size: 11px; }
.del-btn:hover { color: var(--j-danger); background: var(--j-danger-soft); }
.chan-types { display: flex; align-items: center; gap: 6px; margin-top: 7px; font-size: 10.5px; color: var(--j-ink-4); flex-wrap: wrap; }
.type-chip { border: 1px solid var(--j-line); background: var(--j-card); color: var(--j-ink-3); font-size: 10.5px; font-weight: 700; padding: 2px 8px; border-radius: 7px; }
.type-chip.on { background: var(--j-leaf-deep); border-color: var(--j-leaf-deep); color: #fff; }
.chip-row { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
.chan-chip { border: 1px solid var(--j-line); background: var(--j-card-2); color: var(--j-ink-2); font-size: 12px; font-weight: 700; padding: 7px 14px; border-radius: 999px; }
.chan-chip.sm { padding: 4px 10px; font-size: 11px; }
.chan-chip.on { background: var(--j-leaf-deep); border-color: var(--j-leaf-deep); color: #fff; }
.num-mini { width: 54px; padding: 2px 4px; text-align: center; border: 1px solid var(--j-line); border-radius: 7px; background: var(--j-card); color: var(--j-ink); font-size: 12px; }
.push-box { display: flex; flex-direction: column; gap: 9px; }
.push-box.off { opacity: .45; pointer-events: none; }
.push-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ck { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; font-weight: 700; }
.ck input { accent-color: var(--j-leaf-deep); }
.time-in, .sel-in { height: 34px; width: auto; font-size: 12px; padding: 0 8px; }
.sel-in { min-width: 90px; }
.push-lb { font-size: 12px; color: var(--j-ink-3); }
.push-test { display: flex; gap: 8px; margin: 12px 0 8px; flex-wrap: wrap; }
.cmd-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 8px; }
.cmd { display: flex; flex-direction: column; gap: 3px; padding: 8px 10px; border-radius: 10px; background: var(--j-card-2); border: 1px solid var(--j-line-soft); }
.cmd span { font-size: 11px; color: var(--j-ink-3); }
@media (max-width: 900px) {
  .cols { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 520px) {
  .two { grid-template-columns: 1fr; }
  .block { padding: 14px; }
}
</style>
