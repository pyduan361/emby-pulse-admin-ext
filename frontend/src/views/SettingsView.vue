<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { useUiStore } from '../stores/ui'
import { fetchEmbyUsers, fetchSettings, fixDatabase, saveSettings, testMPConnection } from '../api/admin'

const ui = useUiStore()

const form = reactive({
  server_type: 'emby',
  emby_host: '',
  emby_api_key: '',
  emby2_host: '',
  emby2_api_key: '',
  emby2_public_url: '',
  open_reg_emby_scope: 'both',
  tmdb_api_key: '',
  proxy_url: '',
  webhook_token: '',
  hidden_users: [],
  welcome_message: '',
  client_download_url: '',
  moviepilot_url: '',
  moviepilot_token: '',
  pulse_url: '',
  playback_data_mode: 'sqlite',
  notify_user_login: false,
  notify_item_deleted: false,
  reg_limit: 0,
  open_reg: 0
})
const routes = ref([{ name: '极速主线路', url: '', is_main: true }])
const pings = reactive({})
const users = ref([])
const pickUser = ref('')
const loading = ref(true)
const saving = ref(false)
const savedAt = ref(0)
const showKeys = reactive({})
const testing = ref(false)
const showCheck = ref(false)
const checking = ref(false)
const checkItems = ref([])
const checkDone = ref(false)
const anyFixed = ref(false)

const HEALTH_ITEMS = [
  { id: 'playback', name: '播放活动引擎', keys: ['播放活动'] },
  { id: 'users', name: '用户数据中心', keys: ['用户元数据'] },
  { id: 'invites', name: '邀请码与权限', keys: ['邀请码'] },
  { id: 'calendar', name: '追剧日历缓存', keys: ['追剧日历'] },
  { id: 'requests', name: '求片心愿系统', keys: ['求片'] },
  { id: 'ignores', name: '洗版隔离组件', keys: ['盘点忽略'] },
  { id: 'gaps', name: '缺集扫描组件', keys: ['缺集记录'] }
]

const webhookUrl = computed(() => `${window.location.origin}/api/v1/webhook?token=${form.webhook_token || ''}`)
const hiddenNames = computed(() => form.hidden_users.map((uid) => {
  const u = users.value.find((x) => x.UserId === uid)
  return { uid, name: (u && u.UserName) || uid }
}))
const availableUsers = computed(() => users.value.filter((u) => !form.hidden_users.includes(u.UserId)))

function toggleShow(key) {
  showKeys[key] = !showKeys[key]
}

function setRoutesFromRaw(raw) {
  let list = []
  if (Array.isArray(raw)) list = raw
  else if (typeof raw === 'string' && raw) {
    try {
      const parsed = JSON.parse(raw)
      if (Array.isArray(parsed)) list = parsed
    } catch (e) { list = [{ name: '极速主线路', url: raw, is_main: true }] }
  }
  if (!list.length) list = [{ name: '极速主线路', url: '', is_main: true }]
  routes.value = list.map((r, i) => ({
    name: r.name || (i === 0 ? '极速主线路' : `备用节点 ${i}`),
    url: r.url || '',
    is_main: i === 0
  }))
}

function addRoute() {
  routes.value.push({ name: `备用节点 ${routes.value.length}`, url: '', is_main: false })
}

function removeRoute(i) {
  if (i === 0) return
  routes.value.splice(i, 1)
  reindex()
}

function reindex() {
  routes.value.forEach((r, i) => { r.is_main = i === 0 })
}

function pingRoute(i) {
  const r = routes.value[i]
  if (!r || !r.url) return
  pings[i] = { text: '测速中', tone: 'busy' }
  const started = Date.now()
  const img = new Image()
  let settled = false
  const done = (text, tone) => {
    if (settled) return
    settled = true
    pings[i] = { text, tone }
  }
  img.onload = () => {
    const ms = Date.now() - started
    done(`${ms}ms`, ms < 80 ? 'ok' : ms < 200 ? 'warn' : 'bad')
  }
  img.onerror = () => done('超时', 'bad')
  img.src = `${String(r.url).replace(/\/$/, '')}/web/favicon.ico?t=${Math.random()}`
  setTimeout(() => { if (!settled) { img.src = ''; done('超时', 'bad') } }, 3000)
}

function pingAll() {
  routes.value.forEach((_, i) => pingRoute(i))
}

function addHidden() {
  const uid = pickUser.value
  if (!uid) return
  if (!form.hidden_users.includes(uid)) form.hidden_users.push(uid)
  pickUser.value = ''
}

function removeHidden(uid) {
  form.hidden_users = form.hidden_users.filter((x) => x !== uid)
}

async function load() {
  loading.value = true
  try {
    const [d, list] = await Promise.all([fetchSettings(), fetchEmbyUsers()])
    users.value = list
    Object.keys(form).forEach((k) => {
      if (d[k] === undefined || d[k] === null) return
      if (k === 'open_reg') form.open_reg = Number(d.open_reg) === 1 ? 1 : 0
      else if (k === 'notify_user_login' || k === 'notify_item_deleted') form[k] = !!d[k]
      else if (k === 'reg_limit') form.reg_limit = Number(d.reg_limit) || 0
      else if (k === 'hidden_users') form.hidden_users = Array.isArray(d.hidden_users) ? d.hidden_users.slice() : []
      else form[k] = d[k]
    })
    setRoutesFromRaw(d.emby_public_url)
  } catch (e) {
    ui.toast('设置读取失败', 'error')
  } finally {
    loading.value = false
  }
}

async function save() {
  if (saving.value) return
  saving.value = true
  reindex()
  const payload = {
    ...form,
    emby_public_url: JSON.stringify(routes.value),
    hidden_users: form.hidden_users.slice(),
    reg_limit: parseInt(form.reg_limit, 10) || 0,
    open_reg: form.open_reg ? 1 : 0
  }
  try {
    await saveSettings(payload)
    savedAt.value = Date.now()
    ui.toast('设置保存成功', 'success')
  } catch (e) {
    ui.toast((e && e.message) || '网络请求失败', 'error')
  } finally {
    saving.value = false
  }
}

async function testMP() {
  if (!form.moviepilot_url || !form.moviepilot_token) {
    ui.toast('请先填写 MoviePilot 信息', 'error')
    return
  }
  testing.value = true
  try {
    const d = await testMPConnection(form.moviepilot_url, form.moviepilot_token)
    ui.toast((d && d.message) || '已探测', d && d.status === 'success' ? 'success' : 'error')
  } catch (e) {
    ui.toast((e && e.message) || '请求失败', 'error')
  } finally {
    testing.value = false
  }
}

async function runHealthCheck() {
  showCheck.value = true
  checking.value = true
  checkDone.value = false
  anyFixed.value = false
  checkItems.value = HEALTH_ITEMS.map((it) => ({ ...it, state: 'busy' }))
  let msg = ''
  try {
    const d = await fixDatabase()
    msg = (d && d.message) || ''
  } catch (e) {
    ui.toast('体检异常', 'error')
  }
  await new Promise((r) => setTimeout(r, 600))
  let fixed = false
  checkItems.value = checkItems.value.map((it) => {
    const was = it.keys.some((k) => msg.includes(k))
    if (was) fixed = true
    return { ...it, state: was ? 'fixed' : 'ok' }
  })
  anyFixed.value = fixed
  checkDone.value = true
  checking.value = false
}

onMounted(load)
</script>

<template>
  <div class="st">
    <PageHero
      title="系统设置"
      eyebrow="SETTINGS"
      subtitle="全局参数、API 密钥与自动化规则配置"
    >
      <template #actions>
        <button type="button" class="hero-btn" :disabled="saving" @click="save">
          <i class="fa-solid" :class="saving ? 'fa-spinner fa-spin' : (savedAt ? 'fa-check' : 'fa-floppy-disk')" aria-hidden="true" />
          {{ saving ? '保存中…' : (savedAt && Date.now() - savedAt < 2000 ? '已保存' : '保存配置') }}
        </button>
      </template>
    </PageHero>

    <div v-if="loading" class="ep-card ep-empty">加载中…</div>

    <div v-else class="grid">
      <!-- 媒体服务器核心 -->
      <section class="ep-card card">
        <h3><i class="fa-solid fa-server" aria-hidden="true" /> 媒体服务器核心</h3>
        <div class="field">
          <label class="ep-label">服务器类型</label>
          <div class="pick2">
            <button type="button" class="pick" :class="{ on: form.server_type === 'emby' }" @click="form.server_type = 'emby'">
              <i class="fa-solid fa-play" aria-hidden="true" /> Emby
            </button>
            <button type="button" class="pick" :class="{ on: form.server_type === 'jellyfin' }" @click="form.server_type = 'jellyfin'">
              <i class="fa-brands fa-j" aria-hidden="true" /> Jellyfin
            </button>
          </div>
        </div>
        <div class="field">
          <label class="ep-label">内网通信地址 (Host)</label>
          <input v-model="form.emby_host" class="ep-input mono" placeholder="http://172.17.0.1:8096" />
        </div>
        <div class="field">
          <label class="ep-label">系统 API Key</label>
          <div class="pw">
            <input v-model="form.emby_api_key" class="ep-input mono" :type="showKeys.emby ? 'text' : 'password'" />
            <button type="button" class="eye" :aria-label="showKeys.emby ? '隐藏' : '显示'" @click="toggleShow('emby')">
              <i class="fa-solid" :class="showKeys.emby ? 'fa-eye-slash' : 'fa-eye'" aria-hidden="true" />
            </button>
          </div>
        </div>
        <div class="field">
          <label class="ep-label">数据获取引擎</label>
          <div class="pick2">
            <button type="button" class="pick" :class="{ on: form.playback_data_mode === 'sqlite' }" @click="form.playback_data_mode = 'sqlite'">
              <i class="fa-solid fa-hard-drive" aria-hidden="true" /> 直读挂载库
            </button>
            <button type="button" class="pick" :class="{ on: form.playback_data_mode === 'api' }" @click="form.playback_data_mode = 'api'">
              <i class="fa-solid fa-cloud-arrow-down" aria-hidden="true" /> API 穿透
            </button>
          </div>
          <p class="hint">挂载了 PlaybackReporting.db 选本地直读（性能最好），否则选 API 穿透。</p>
        </div>
      </section>

      <!-- 追新 Emby -->
      <section class="ep-card card span2">
        <h3><i class="fa-solid fa-layer-group" aria-hidden="true" /> 追新 Emby（同名用户合并管理）</h3>
        <div class="cols3">
          <div class="field">
            <label class="ep-label">追新内网地址 (Host)</label>
            <input v-model="form.emby2_host" class="ep-input mono" placeholder="http://172.17.0.1:8097（留空 = 不启用追新）" />
          </div>
          <div class="field">
            <label class="ep-label">追新系统 API Key</label>
            <div class="pw">
              <input v-model="form.emby2_api_key" class="ep-input mono" :type="showKeys.emby2 ? 'text' : 'password'" />
              <button type="button" class="eye" :aria-label="showKeys.emby2 ? '隐藏' : '显示'" @click="toggleShow('emby2')">
                <i class="fa-solid" :class="showKeys.emby2 ? 'fa-eye-slash' : 'fa-eye'" aria-hidden="true" />
              </button>
            </div>
          </div>
          <div class="field">
            <label class="ep-label">追新对外访问地址 (可选)</label>
            <input v-model="form.emby2_public_url" class="ep-input mono" placeholder="https://emby2.example.com" />
          </div>
        </div>
        <p class="hint">
          填写后自动启用「常规 / 追新同名用户合并管理」：同名账号在面板中合并为同一用户；注册、删除、权益修改会按该用户所在的 Emby 同步执行。两项都留空即保持单台模式。
        </p>
      </section>

      <!-- 开放注册落点 -->
      <section class="ep-card card">
        <h3><i class="fa-solid fa-user-plus" aria-hidden="true" /> 开放注册落点</h3>
        <div class="field">
          <label class="ep-label">免邀请码注册默认创建到</label>
          <select v-model="form.open_reg_emby_scope" class="ep-input">
            <option value="both">通用 · 同时创建常规 + 追新（同名）</option>
            <option value="1">仅常规</option>
            <option value="2">仅追新</option>
          </select>
          <p class="hint">仅作用于未使用邀请码的开放注册；带邀请码注册时，以邀请码自身指定的范围为准。</p>
        </div>
        <div class="tip">
          <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          追新未配置时：「通用」会自动降级为仅常规建号；「仅追新」会提示无法注册，不会改落到常规。
        </div>
      </section>

      <!-- 对外服务门户 -->
      <section class="ep-card card span2">
        <h3><i class="fa-solid fa-globe" aria-hidden="true" /> 对外服务门户</h3>
        <div class="cols2">
          <div class="sub">
            <label class="ep-label"><i class="fa-solid fa-network-wired" aria-hidden="true" /> 公网访问入口 (首选 + 多线路)</label>
            <p class="hint">
              系统所有内链跳转强制使用<strong>列表第 1 项</strong>，下方备用线路仅在测速面板中展示给用户挑选。
            </p>
            <div class="routes">
              <div v-for="(r, i) in routes" :key="i" class="route">
                <div class="route-top">
                  <span class="rtag" :class="{ main: i === 0 }">
                    <i v-if="i === 0" class="fa-solid fa-thumbtack" aria-hidden="true" />
                    {{ i === 0 ? '核心主线路' : '备用节点' }}
                  </span>
                  <div class="route-ops">
                    <span class="ping" :class="(pings[i] || {}).tone || ''">{{ (pings[i] || {}).text || '未测' }}</span>
                    <button type="button" class="icon" title="测试此线路延迟" aria-label="测速" @click="pingRoute(i)">
                      <i class="fa-solid fa-satellite-dish" aria-hidden="true" />
                    </button>
                    <button type="button" class="icon" :disabled="i === 0" :title="i === 0 ? '主线路不可删除' : '移除线路'" aria-label="移除线路" @click="removeRoute(i)">
                      <i class="fa-solid fa-trash" aria-hidden="true" />
                    </button>
                  </div>
                </div>
                <div class="route-in">
                  <input v-model="r.name" class="ep-input sm" :placeholder="i === 0 ? '线路显示名称 (如: 电信优化)' : '线路显示名称'" />
                  <input v-model="r.url" class="ep-input sm mono" placeholder="https://..." />
                </div>
              </div>
            </div>
            <div class="route-btns">
              <button type="button" class="ep-btn ep-btn--sm" @click="pingAll"><i class="fa-solid fa-satellite-dish" aria-hidden="true" /> 测速验证</button>
              <button type="button" class="ep-btn ep-btn--sm" @click="addRoute"><i class="fa-solid fa-plus" aria-hidden="true" /> 添加备用节点</button>
            </div>
          </div>

          <div class="col">
            <label class="switch">
              <div>
                <b><i class="fa-solid fa-user-plus" aria-hidden="true" /> 开放注册入口</b>
                <span>开启后普通用户可自助注册；关闭时注册入口隐藏，后端拒绝普通注册，仍可使用有效邀请码注册</span>
              </div>
              <input type="checkbox" :checked="!!form.open_reg" @change="form.open_reg = $event.target.checked ? 1 : 0" />
            </label>
            <div class="field">
              <label class="ep-label">开放注册名额 (0 = 不限)</label>
              <input v-model="form.reg_limit" class="ep-input mono" type="number" min="0" step="1" placeholder="例如 1000" />
              <p class="hint">机器人 /start 面板里的「总注册限制」取这个数，「可注册席位」= 名额 − Emby 现有用户数。填 0 表示不限。</p>
            </div>
            <div class="field">
              <label class="ep-label">客户端引导链接 (可选)</label>
              <input v-model="form.client_download_url" class="ep-input mono" placeholder="https://emby.media/download.html" />
            </div>
            <div class="field">
              <label class="ep-label">入职欢迎语 (支持换行/HTML)</label>
              <textarea v-model="form.welcome_message" class="ep-input" rows="4" placeholder="支持直接回车换行！也可写 &lt;b&gt;加粗&lt;/b&gt; 或 &lt;font color='red'&gt;标红&lt;/font&gt;。" />
            </div>
          </div>
        </div>
      </section>

      <!-- MoviePilot -->
      <section class="ep-card card">
        <h3><i class="fa-solid fa-bolt" aria-hidden="true" /> MoviePilot 自动化联控</h3>
        <div class="field">
          <label class="ep-label">MP 通信地址</label>
          <input v-model="form.moviepilot_url" class="ep-input mono" placeholder="http://192.168.31.2:3000" />
        </div>
        <div class="field">
          <label class="ep-label">API Token</label>
          <div class="pw">
            <input v-model="form.moviepilot_token" class="ep-input mono" :type="showKeys.mp ? 'text' : 'password'" />
            <button type="button" class="eye" :aria-label="showKeys.mp ? '隐藏' : '显示'" @click="toggleShow('mp')">
              <i class="fa-solid" :class="showKeys.mp ? 'fa-eye-slash' : 'fa-eye'" aria-hidden="true" />
            </button>
          </div>
        </div>
        <button type="button" class="ep-btn ep-btn--block" :disabled="testing" @click="testMP">
          <i class="fa-solid" :class="testing ? 'fa-spinner fa-spin' : 'fa-plug'" aria-hidden="true" />
          {{ testing ? '测试中…' : '探测连通性' }}
        </button>
        <div class="field">
          <label class="ep-label">Pulse 审批回跳地址</label>
          <input v-model="form.pulse_url" class="ep-input mono" placeholder="当前系统对外的公网地址" />
        </div>
      </section>

      <!-- TMDB & 数据库体检 -->
      <section class="ep-card card">
        <h3><i class="fa-solid fa-database" aria-hidden="true" /> TMDB &amp; 数据库体检</h3>
        <div class="field">
          <label class="ep-label">TMDB API Key (v3)</label>
          <div class="pw">
            <input v-model="form.tmdb_api_key" class="ep-input mono" :type="showKeys.tmdb ? 'text' : 'password'" />
            <button type="button" class="eye" :aria-label="showKeys.tmdb ? '隐藏' : '显示'" @click="toggleShow('tmdb')">
              <i class="fa-solid" :class="showKeys.tmdb ? 'fa-eye-slash' : 'fa-eye'" aria-hidden="true" />
            </button>
          </div>
        </div>
        <div class="field">
          <label class="ep-label">全局科学代理 (可选)</label>
          <input v-model="form.proxy_url" class="ep-input mono" placeholder="http://127.0.0.1:7890" />
        </div>
        <button type="button" class="ep-btn ep-btn--block ep-btn--danger" :disabled="checking" @click="runHealthCheck">
          <i class="fa-solid" :class="checking ? 'fa-spinner fa-spin' : 'fa-stethoscope'" aria-hidden="true" />
          {{ checking ? '全库体检中…' : '全库深度体检与自愈' }}
        </button>
      </section>

      <!-- Webhook -->
      <section class="ep-card card">
        <h3><i class="fa-solid fa-tower-broadcast" aria-hidden="true" /> 系统神经感知 (Webhook)</h3>
        <div class="tip warn">此接口用于接收播放和入库通知。<strong>必须配置到媒体服务器中！</strong></div>
        <div class="field">
          <label class="ep-label">接口验证 Token</label>
          <input v-model="form.webhook_token" class="ep-input mono" />
        </div>
        <div class="field">
          <label class="ep-label">推送目标地址</label>
          <p class="hookurl">{{ webhookUrl }}</p>
        </div>
      </section>

      <!-- 安全事件订阅 -->
      <section class="ep-card card">
        <h3><i class="fa-solid fa-shield-halved" aria-hidden="true" /> 附加安全事件订阅</h3>
        <label class="switch">
          <div>
            <b><i class="fa-solid fa-right-to-bracket" aria-hidden="true" /> 用户登录追踪</b>
            <span>播报账号登录状态及 IP 归属地</span>
          </div>
          <input v-model="form.notify_user_login" type="checkbox" />
        </label>
        <label class="switch">
          <div>
            <b><i class="fa-solid fa-trash-can" aria-hidden="true" /> 资源物理删除</b>
            <span>当库内文件被删除时立即告警</span>
          </div>
          <input v-model="form.notify_item_deleted" type="checkbox" />
        </label>
      </section>

      <!-- 排行黑名单 -->
      <section class="ep-card card span2">
        <h3><i class="fa-solid fa-user-ninja" aria-hidden="true" /> 排行黑名单 (幽灵模式)</h3>
        <p class="hint">被加入此名单的用户，所有记录将不会出现在大盘与排行榜中，适合用于隐藏管理员或扫库机器人账号。</p>
        <div class="hidden-add">
          <select v-model="pickUser" class="ep-input">
            <option value="">选择需要隐藏的用户...</option>
            <option v-for="u in availableUsers" :key="u.UserId" :value="u.UserId">{{ u.UserName }}</option>
          </select>
          <button type="button" class="ep-btn ep-btn--primary" @click="addHidden">拦截</button>
        </div>
        <div v-if="hiddenNames.length" class="tags">
          <span v-for="h in hiddenNames" :key="h.uid" class="tag">
            {{ h.name }}
            <button type="button" aria-label="移除" @click="removeHidden(h.uid)"><i class="fa-solid fa-xmark" aria-hidden="true" /></button>
          </span>
        </div>
      </section>
    </div>

    <ModalSheet v-model="showCheck" title="全库体检与自愈报告" size="md">
      <div v-if="!checkDone" class="chk-loading">
        <i class="fa-solid fa-spinner fa-spin" aria-hidden="true" /> 正在检查 7 大核心数据表…
      </div>
      <div class="chk-list">
        <div v-for="it in checkItems" :key="it.id" class="chk-item">
          <span><i class="fa-solid fa-database" aria-hidden="true" /> {{ it.name }}</span>
          <i v-if="it.state === 'busy'" class="fa-solid fa-circle-notch fa-spin busy" aria-hidden="true" />
          <span v-else-if="it.state === 'fixed'" class="ep-badge ep-badge--warn">已自动修复</span>
          <i v-else class="fa-solid fa-circle-check ok" aria-hidden="true" />
        </div>
      </div>
      <div v-if="checkDone && anyFixed" class="chk-tip">
        <i class="fa-solid fa-screwdriver-wrench" aria-hidden="true" />
        <p>检测到部分关键数据表或字段缺失。系统已自动为您原地重建并修复完毕，历史数据未受影响。</p>
      </div>
      <div v-if="checkDone && !anyFixed" class="chk-ok">
        <i class="fa-solid fa-check" aria-hidden="true" />
        <p>7 大核心数据表结构完整，极度健康！</p>
      </div>
      <template #footer>
        <button type="button" class="ep-btn ep-btn--primary ep-btn--block" @click="showCheck = false">
          {{ checkDone ? '我知道了' : '体检中…' }}
        </button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.st { max-width: 1280px; color: var(--j-ink); }
.hero-btn {
  display: inline-flex; align-items: center; gap: 6px; height: 34px; padding: 0 16px;
  border: 1px solid rgba(255, 255, 255, .28); border-radius: 999px; background: rgba(255, 255, 255, .14);
  color: #FBF7EE; font-size: 12.5px; font-weight: 700;
}
.hero-btn:hover { background: rgba(255, 255, 255, .24); }
.hero-btn[disabled] { opacity: .6; }

.grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; align-items: start; }
.card { padding: 16px; display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.card.span2 { grid-column: span 2; }
.card h3 { display: flex; align-items: center; gap: 7px; margin: 0; font-size: 14px; font-weight: 800; }
.card h3 i { color: var(--j-leaf-deep); font-size: 12px; }
.field { min-width: 0; }
.field .ep-input { width: 100%; }
.ep-input.sm { height: 36px; font-size: 12.5px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12.5px; }
.pw { position: relative; }
.pw .ep-input { padding-right: 40px; }
.eye {
  position: absolute; right: 6px; top: 50%; transform: translateY(-50%);
  width: 30px; height: 30px; border: 0; border-radius: 8px; background: transparent;
  color: var(--j-ink-3); display: inline-flex; align-items: center; justify-content: center;
}
.eye:hover { background: var(--j-card-3); color: var(--j-ink); }
.hint { margin: 6px 0 0; font-size: 10.5px; line-height: 1.55; color: var(--j-ink-4); }
.tip {
  display: flex; gap: 7px; padding: 10px 12px; border-radius: 12px;
  background: var(--j-warn-soft); border: 1px solid var(--j-warn-line); color: var(--j-warn);
  font-size: 11.5px; line-height: 1.55;
}
.tip.warn strong { font-weight: 800; }

.pick2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.pick {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px; height: 44px;
  border: 1px solid var(--j-line); border-radius: 12px; background: var(--j-card-2);
  color: var(--j-ink-3); font-size: 12.5px; font-weight: 700;
}
.pick.on { border-color: var(--j-leaf); background: var(--j-leaf-soft); color: var(--j-leaf-deep); }

.cols3 { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
.cols2 { display: grid; grid-template-columns: 1.1fr 1fr; gap: 16px; }
.col { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.sub {
  padding: 14px; border: 1px solid var(--j-line-soft); border-radius: 14px;
  background: var(--j-card-3); display: flex; flex-direction: column; min-width: 0;
}
.sub .ep-label { display: flex; align-items: center; gap: 5px; }

.routes { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; max-height: 260px; overflow-y: auto; padding-right: 2px; }
.route { padding: 9px; border: 1px solid var(--j-line); border-radius: 12px; background: var(--j-card); }
.route-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 6px; }
.rtag {
  display: inline-flex; align-items: center; gap: 4px; padding: 2px 7px; border-radius: 7px;
  background: var(--j-card-3); color: var(--j-ink-3); font-size: 10px; font-weight: 800;
}
.rtag.main { background: var(--j-leaf-soft); color: var(--j-leaf-deep); }
.route-ops { display: flex; align-items: center; gap: 5px; }
.ping { font-family: ui-monospace, monospace; font-size: 10.5px; font-weight: 700; color: var(--j-ink-4); min-width: 44px; text-align: right; }
.ping.busy { color: var(--j-leaf); }
.ping.ok { color: var(--j-ok); }
.ping.warn { color: var(--j-warn); }
.ping.bad { color: var(--j-danger); }
.icon {
  width: 28px; height: 28px; border: 1px solid var(--j-line); border-radius: 9px; background: var(--j-card-2);
  color: var(--j-ink-3); display: inline-flex; align-items: center; justify-content: center; font-size: 11px;
}
.icon:hover:not([disabled]) { color: var(--j-leaf-deep); background: var(--j-leaf-soft); }
.icon[disabled] { opacity: .35; }
.route-in { display: grid; grid-template-columns: 130px minmax(0, 1fr); gap: 6px; }
.route-btns { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 10px; }

.switch {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 11px 12px; border: 1px solid var(--j-line-soft); border-radius: 12px; background: var(--j-card-3);
  cursor: pointer;
}
.switch b { display: flex; align-items: center; gap: 5px; font-size: 12.5px; font-weight: 800; }
.switch span { display: block; margin-top: 3px; font-size: 10.5px; line-height: 1.5; color: var(--j-ink-4); }
.switch input {
  appearance: none; flex: 0 0 auto; width: 40px; height: 22px; border-radius: 999px;
  background: var(--j-line-strong); position: relative; cursor: pointer; transition: background .18s ease;
}
.switch input::after {
  content: ''; position: absolute; top: 2px; left: 2px; width: 18px; height: 18px; border-radius: 50%;
  background: #fff; transition: transform .18s ease;
}
.switch input:checked { background: var(--j-leaf); }
.switch input:checked::after { transform: translateX(18px); }

.hookurl {
  margin: 0; padding: 10px 12px; border-radius: 12px; background: var(--j-card-3);
  font-family: ui-monospace, monospace; font-size: 11.5px; color: var(--j-amber-deep); word-break: break-all;
}
.hidden-add { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px; max-width: 520px; }
.tags { display: flex; flex-wrap: wrap; gap: 6px; }
.tag {
  display: inline-flex; align-items: center; gap: 5px; padding: 4px 8px 4px 10px; border-radius: 9px;
  background: var(--j-card-3); border: 1px solid var(--j-line); font-size: 11.5px; font-weight: 700;
}
.tag button { border: 0; background: transparent; color: var(--j-ink-4); font-size: 10px; padding: 0; }
.tag button:hover { color: var(--j-danger); }

.chk-loading { display: flex; align-items: center; gap: 8px; padding: 10px 0 14px; font-size: 12.5px; color: var(--j-ink-3); }
.chk-list { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.chk-item {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 10px 12px; border: 1px solid var(--j-line-soft); border-radius: 12px; background: var(--j-card-3);
  font-size: 12px; font-weight: 700;
}
.chk-item span:first-child { display: inline-flex; align-items: center; gap: 6px; color: var(--j-ink-2); }
.chk-item .busy { color: var(--j-leaf); }
.chk-item .ok { color: var(--j-ok); font-size: 15px; }
.chk-tip {
  display: flex; gap: 8px; margin-top: 14px; padding: 11px 12px; border-radius: 12px;
  background: var(--j-warn-soft); border: 1px solid var(--j-warn-line); color: var(--j-warn); font-size: 12px;
}
.chk-ok { margin-top: 16px; text-align: center; color: var(--j-ok); font-size: 13px; font-weight: 800; }
.chk-ok i {
  display: inline-flex; align-items: center; justify-content: center; width: 46px; height: 46px; margin-bottom: 8px;
  border-radius: 50%; background: var(--j-ok-soft); font-size: 18px;
}
.chk-ok p { margin: 0; }

@media (max-width: 1180px) {
  .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .card.span2 { grid-column: span 2; }
}
@media (max-width: 860px) {
  .grid { grid-template-columns: 1fr; }
  .card.span2 { grid-column: auto; }
  .cols3, .cols2 { grid-template-columns: 1fr; }
  .route-in { grid-template-columns: 1fr; }
  .chk-list { grid-template-columns: 1fr; }
}
</style>
