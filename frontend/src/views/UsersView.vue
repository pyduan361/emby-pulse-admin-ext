<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { useUiStore } from '../stores/ui'
import {
  batchUsers, createUser, deleteInvites, deleteManageUser, fetchAllLibraries, fetchInvites,
  fetchManageUsers, fetchPlays30, fetchUserDetail, fetchUserLibraries, generateInvites,
  syncEmbyUsers, syncTgProfiles, updateUser, uploadUserImage
} from '../api/admin'
import { initialOf, shortText } from '../utils/format'

const ui = useUiStore()

const POLICY_TOGGLES = [
  ['enable_media_playback', 'EnableMediaPlayback', '媒体播放', '关闭后客户端无法起播'],
  ['enable_video_transcoding', 'EnableVideoTranscoding', '允许视频转码', '关闭防止服务器 CPU 爆炸'],
  ['enable_playback_remuxing', 'EnablePlaybackRemuxing', 'Remux 混流封装', '视频转码的配套封装开关'],
  ['enable_audio_transcoding', 'EnableAudioTranscoding', '允许音频转码', '设备不支持时的保底策略'],
  ['enable_downloading', 'EnableDownloading', '允许下载媒体', '允许拉取原文件，耗宽带'],
  ['enable_subtitle_downloading', 'EnableSubtitleDownloading', '允许字幕下载', '允许单独下载字幕文件'],
  ['enable_sync_transcoding', 'EnableSyncTranscoding', '下载转码内容', '允许客户端同步转码后的内容'],
  ['enable_content_deletion', 'EnableContentDeletion', '允许删除媒体', '关闭可防止用户误删库内容'],
  ['enable_live_tv', 'EnableLiveTvAccess', '电视直播', '允许观看电视直播频道'],
  ['enable_live_tv_management', 'EnableLiveTvManagement', '直播录播管理', '允许管理与录制直播内容'],
  ['enable_subtitle_management', 'EnableSubtitleManagement', '字幕管理', '允许管理字幕条目'],
  ['enable_media_conversion', 'EnableMediaConversion', '媒体转换', '允许媒体格式转换'],
  ['enable_remote_access', 'EnableRemoteAccess', '远程访问', '允许远程访问该账号内容'],
  ['enable_remote_control_of_other_users', 'EnableRemoteControlOfOtherUsers', '控制其他用户', '允许远程控制其他用户'],
  ['enable_shared_device_control', 'EnableSharedDeviceControl', '控制共享设备', '允许控制共享设备'],
  ['allow_camera_upload', 'AllowCameraUpload', '相机上传', '允许相机上传内容'],
  ['is_hidden', 'IsHidden', '本地登录隐藏', '在本地面板登录列表隐藏'],
  ['is_hidden_remotely', 'IsHiddenRemotely', '远程登录隐藏', '在远程登录列表隐藏'],
  ['enable_all_devices', 'EnableAllDevices', '允许所有设备', '关闭后只允许白名单设备 ID（原白名单保留）']
]

const CATS = [
  { k: 'common', l: '通用' },
  { k: 'regular', l: '常规' },
  { k: 'fresh', l: '追新' }
]
const STATUS_FILTERS = [
  { k: 'all', l: '全部' },
  { k: 'normal', l: '正常' },
  { k: 'expiring', l: '即将到期' },
  { k: 'expired', l: '已过期' },
  { k: 'disabled', l: '已禁用' },
  { k: 'vip', l: 'VIP' },
  { k: 'unbound', l: '未绑定 TG' }
]

const users = ref([])
const emby2Enabled = ref(false)
const loading = ref(true)
const busy = ref(false)
const category = ref('common')
const categoryTouched = ref(false)
const statusFilter = ref('all')
const search = ref('')
const sort = ref('expire')
const page = ref(1)
const pageSize = 20
const selected = ref([])
const playsMap = ref({})
const loadedAt = ref('')

/* 弹窗状态 */
const editOpen = ref(false)
const editLoading = ref(false)
const editTab = ref('basic')
const editUser = ref(null)
const editBase = ref(null)
const editForm = reactive({})
const editLibs = ref([])
const editLibState = ref([])
const editOrigin = reactive({ in1: false, in2: false })
const editSaving = ref(false)

const newOpen = ref(false)
const newForm = reactive({
  name: '', emby1: true, emby2: false, password: '', expire: '',
  template: '', optLib: true, optPol: true, optPar: true, maxConcurrent: '', isVip: false, remark: ''
})
const newCreated = ref(null)

const inviteOpen = ref(false)
const inviteForm = reactive({ count: 1, days: 30, scope: '1', template: '' })
const inviteResult = ref(null)
const inviteList = ref([])
const inviteSel = ref([])
const inviteBusy = ref(false)

const askOpen = ref(false)
const askState = reactive({ title: '', hint: '', value: '', action: '', kind: 'points' })

let searchTimer = null

function userCategory(u) {
  const c = String((u && u.Category) || '').toLowerCase()
  if (c === 'common' || c === 'both') return 'common'
  if (c === 'fresh' || c === '2') return 'fresh'
  if (c === 'regular' || c === '1') return 'regular'
  const in1 = !!u.InEmby1
  const in2 = !!u.InEmby2
  if (in1 && in2) return 'common'
  if (!in1 && in2) return 'fresh'
  return 'regular'
}

function decorate(list) {
  const today = new Date()
  today.setHours(0, 0, 0, 0)
  return list.map((u) => {
    let diffDays = Infinity
    if (u.ExpireDate) diffDays = (new Date(u.ExpireDate) - today) / 86400000
    let status = 'normal'
    if (u.IsDisabled) status = 'disabled'
    else if (diffDays < 0) status = 'expired'
    else if (diffDays <= 7) status = 'expiring'
    return { ...u, _cat: userCategory(u), _diff: diffDays, _st: status }
  })
}

const decorated = computed(() => decorate(users.value))

const counts = computed(() => {
  const all = decorated.value
  const inCat = (k) => all.filter((u) => u._cat === k).length
  return { common: inCat('common'), regular: inCat('regular'), fresh: inCat('fresh'), all: all.length }
})

const catUsers = computed(() => decorated.value.filter((u) => u._cat === category.value))

const filtered = computed(() => {
  let list = catUsers.value.slice()
  const st = statusFilter.value
  if (st === 'vip') list = list.filter((u) => u.IsVIP)
  else if (st === 'unbound') list = list.filter((u) => !u.TgChatId)
  else if (st !== 'all') list = list.filter((u) => u._st === st)
  const q = search.value.trim().toLowerCase()
  if (q) {
    list = list.filter((u) => [u.Name, u.remark || u.Remark, u.TgName, u.TgUsername, u.TgFirstName, u.TgChatId, u.Id]
      .some((v) => String(v || '').toLowerCase().includes(q)))
  }
  const key = sort.value
  if (key === 'name') list.sort((a, b) => String(a.Name || '').localeCompare(String(b.Name || ''), 'zh-Hans-CN'))
  else if (key === 'created') list.sort((a, b) => String(b.CreatedAt || '').localeCompare(String(a.CreatedAt || '')))
  else if (key === 'expire') list.sort((a, b) => (a._diff === Infinity ? 1e9 : a._diff) - (b._diff === Infinity ? 1e9 : b._diff))
  else if (key === 'plays') list.sort((a, b) => Number(playsOf(b)) - Number(playsOf(a)))
  else if (key === 'status') {
    const order = { disabled: 0, expired: 1, expiring: 2, normal: 3 }
    list.sort((a, b) => order[a._st] - order[b._st])
  }
  return list
})

const totalPages = computed(() => Math.max(1, Math.ceil(filtered.value.length / pageSize)))
const paged = computed(() => filtered.value.slice((page.value - 1) * pageSize, page.value * pageSize))
const allChecked = computed(() => paged.value.length > 0 && paged.value.every((u) => selected.value.includes(u.Id)))
const playsWhich = computed(() => (category.value === 'fresh' ? 2 : 1))

function playsOf(u) {
  const pid = String((playsWhich.value === 2 ? (u.Emby2Id || u.Id) : (u.Emby1Id || u.Id)))
  const m = playsMap.value
  const v = m && m[pid]
  return v === undefined || v === null ? null : v
}

function statusOf(u) {
  if (u._st === 'disabled') return { txt: '已禁用', cls: 'grey' }
  if (u._st === 'expired') return { txt: '已过期', cls: 'danger' }
  if (u._st === 'expiring') return { txt: `剩 ${Math.max(0, Math.floor(u._diff))} 天`, cls: 'warn' }
  return { txt: '正常', cls: 'ok' }
}

function tgHandle(u) {
  if (u.TgUsername) return '@' + u.TgUsername
  if (u.TgChatId) return u.TgFirstName || (u.TgSyncedAt ? '未设用户名' : '已绑定 TG')
  return '未绑定 TG'
}

function avatarUrl(u) {
  return u.PrimaryImageTag ? `/api/user/image/${u.Id}?v=${encodeURIComponent(u.PrimaryImageTag)}` : ''
}

function toggleOne(id) {
  const i = selected.value.indexOf(id)
  if (i >= 0) selected.value.splice(i, 1)
  else selected.value.push(id)
}

function toggleAll() {
  if (allChecked.value) selected.value = []
  else selected.value = paged.value.map((u) => u.Id)
}

async function load() {
  loading.value = true
  try {
    const d = await fetchManageUsers()
    users.value = d.users
    emby2Enabled.value = d.emby2
    if (!d.emby2) category.value = 'regular'
    else if (!categoryTouched.value) {
      const has = (k) => d.users.some((u) => userCategory(u) === k)
      category.value = has('common') ? 'common' : has('regular') ? 'regular' : has('fresh') ? 'fresh' : 'common'
    }
    const now = new Date()
    loadedAt.value = `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}`
    loadPlays()
  } catch (e) {
    ui.toast('用户列表读取失败', 'error')
    users.value = []
  } finally {
    loading.value = false
  }
}

async function loadPlays() {
  const w = playsWhich.value
  const data = await fetchPlays30(w)
  if (w === playsWhich.value) playsMap.value = data || {}
}

function setCategory(k) {
  if (category.value === k) return
  categoryTouched.value = true
  category.value = k
  page.value = 1
  selected.value = []
  loadPlays()
}

function setStatus(k) {
  statusFilter.value = k
  page.value = 1
}

watch(search, () => {
  clearTimeout(searchTimer)
  searchTimer = setTimeout(() => { page.value = 1 }, 180)
  page.value = 1
})
watch(sort, () => { page.value = 1 })
watch(totalPages, (n) => { if (page.value > n) page.value = n })

/* ---------- 批量操作 ---------- */
const BATCH_LABELS = { enable: '启用', disable: '禁用', vip_on: 'VIP 开', vip_off: 'VIP 关', delete: '删除' }

async function runBatch(action, value) {
  if (!selected.value.length || busy.value) return
  if (action === 'delete' && !window.confirm(`彻底删除 ${selected.value.length} 个账号？`)) return
  busy.value = true
  try {
    const payload = { user_ids: selected.value.slice(), action, category: category.value }
    if (value !== undefined) payload.value = String(value)
    const d = await batchUsers(payload)
    if (d && d.status === 'success') {
      if (d.failed) ui.toast(d.message || `部分用户操作失败（${d.failed} 个）`, 'error')
      else ui.toast(`已${BATCH_LABELS[action] || '处理'} ${d.ok != null ? d.ok : selected.value.length} 个账号`, 'success')
      selected.value = []
      load()
    } else {
      ui.toast((d && d.message) || '操作失败', 'error')
    }
  } catch (e) {
    ui.toast((e && e.message) || '网络异常', 'error')
  } finally {
    busy.value = false
  }
}

function openAsk(kind) {
  if (!selected.value.length) return
  if (kind === 'points') {
    askState.title = `调整 ${selected.value.length} 个账号的茉莉币`
    askState.hint = '输入正负整数，例如 100 或 -50'
    askState.value = '100'
    askState.kind = 'points'
  } else {
    askState.title = `调整 ${selected.value.length} 个账号的求片额度`
    askState.hint = '10 = 追加 10 次 · -3 = 扣减 · =20 = 设为 20 · =0 = 禁止 · =-1 = 不限'
    askState.value = '10'
    askState.kind = 'quota'
  }
  askOpen.value = true
}

async function submitAsk() {
  const kind = askState.kind
  let raw = String(askState.value || '').trim()
  if (!raw) { ui.toast('请输入数字', 'error'); return }
  if (kind === 'points') {
    const n = parseInt(raw, 10)
    if (!n) { ui.toast('请输入非 0 整数', 'error'); return }
    askOpen.value = false
    await runBatch('points_add', String(n))
    return
  }
  const isSet = raw.startsWith('=')
  if (isSet) raw = raw.slice(1).trim()
  const n = parseInt(raw, 10)
  if (isNaN(n)) { ui.toast('请输入整数', 'error'); return }
  if (!isSet && n === 0) { ui.toast('追加模式下请输入非 0 的整数；要清零请用 =0', 'error'); return }
  askOpen.value = false
  await runBatch(isSet ? 'req_quota_set' : 'req_quota_add', String(n))
}

function exportAll() {
  window.location.href = '/api/manage/users/export'
}

function exportSelected() {
  if (!selected.value.length) { ui.toast('先勾选用户', 'error'); return }
  const rows = [['用户名', 'EmbyID', '到期日', 'VIP', '状态', 'TG绑定', 'TG用户名', 'TG昵称', '求片数', '积分', '备注']]
  decorated.value.filter((u) => selected.value.includes(u.Id)).forEach((u) => {
    rows.push([
      u.Name, u.Id, u.ExpireDate || '永久', u.IsVIP ? '是' : '否',
      u._st === 'disabled' ? '已禁用' : (u._st === 'expired' ? '已过期' : '正常'),
      u.TgChatId ? '是' : '否', u.TgUsername || u.TgName || '', u.TgFirstName || '',
      u.RequestCount || 0, u.Points || 0, u.remark || u.Remark || ''
    ])
  })
  downloadCsv(rows, `users-selected-${new Date().toISOString().slice(0, 10)}.csv`)
}

function downloadCsv(rows, name) {
  const csv = '\ufeff' + rows.map((r) => r.map((c) => `"${String(c).replace(/"/g, '""')}"`).join(',')).join('\n')
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = name
  a.click()
  setTimeout(() => URL.revokeObjectURL(a.href), 1500)
}

async function doSyncTg() {
  if (busy.value) return
  busy.value = true
  try {
    const d = await syncTgProfiles()
    if (d && d.status === 'success') {
      const x = d.data || {}
      ui.toast(`同步完成：待查 ${x.checked || 0}，成功 ${x.got || 0}，补到 @ 用户名 ${x.updated || 0}，失败 ${x.failed || 0}`, 'success', 3200)
      load()
    } else ui.toast((d && d.message) || '同步失败', 'error')
  } catch (e) { ui.toast((e && e.message) || '网络异常', 'error') } finally { busy.value = false }
}

async function doSyncEmby() {
  if (busy.value) return
  if (!window.confirm('把 Emby 里有、本地还没登记的账号补登记一遍？（不动已有数据）')) return
  busy.value = true
  try {
    const d = await syncEmbyUsers()
    if (d && d.status === 'success') {
      ui.toast(`同步完成：Emby 共 ${d.total} 个账号，本次新登记 ${d.added} 个`, 'success', 3200)
      load()
    } else ui.toast((d && d.message) || '同步失败', 'error')
  } catch (e) { ui.toast((e && e.message) || '网络异常', 'error') } finally { busy.value = false }
}

async function removeUser(u) {
  if (!window.confirm(`物理删除「${u.Name}」，确认注销？`)) return
  try {
    const d = await deleteManageUser(u.Id)
    if (d && d.status === 'success') {
      selected.value = selected.value.filter((x) => x !== u.Id)
      ui.toast('已删除', 'success')
      load()
    } else ui.toast((d && d.message) || '失败', 'error')
  } catch (e) { ui.toast((e && e.message) || '删除失败', 'error') }
}

/* ---------- 编辑用户 ---------- */
function blankState() {
  const st = {
    is_disabled: false, expire_date: '', remark: '', req_quota: '-1', max_concurrent: '',
    stream_limit: '', max_parental_rating: '-1', blocked_tags: '', is_vip: false,
    enable_all: true, libs: [], emby1: false, emby2: false
  }
  POLICY_TOGGLES.forEach((t) => { st[t[0]] = true })
  return st
}

function stateFromDetail(d, u) {
  const st = {
    is_disabled: d.IsDisabled === true,
    expire_date: d.ExpireDate || '',
    remark: d.Remark || d.remark || '',
    req_quota: String(d.ReqQuota == null ? -1 : d.ReqQuota),
    max_concurrent: d.MaxConcurrent == null ? '' : String(d.MaxConcurrent),
    stream_limit: d.SimultaneousStreamLimit == null ? '' : String(d.SimultaneousStreamLimit),
    max_parental_rating: d.MaxParentalRating == null ? '-1' : String(d.MaxParentalRating),
    blocked_tags: (d.BlockedTags || []).join(', '),
    is_vip: d.IsVIP === true,
    enable_all: d.EnableAllFolders === true,
    libs: (d.EnabledFolders || []).slice(),
    emby1: u ? !!u.InEmby1 : true,
    emby2: u ? !!u.InEmby2 : false
  }
  if (d.InEmby1 !== undefined || d.Emby1Id !== undefined) {
    st.emby1 = d.Emby1Id !== undefined ? !!d.Emby1Id : !!d.InEmby1
    st.emby2 = d.Emby2Id !== undefined ? !!d.Emby2Id : !!d.InEmby2
  }
  POLICY_TOGGLES.forEach((t) => { st[t[0]] = d[t[1]] === true })
  return st
}

async function openEdit(u) {
  editOpen.value = true
  editTab.value = 'basic'
  editLoading.value = true
  editUser.value = u
  editSaving.value = false
  Object.assign(editForm, blankState(), {
    uid: u.Id, name: u.Name, points: u.Points || 0, password: '', gift_points: '',
    template: '', optLib: true, optPol: true, optPar: true, libOrder: ''
  })
  editLibState.value = []
  try {
    let d = await fetchUserDetail(u.Id)
    const realCat = d.Category || 'regular'
    const targetWhich = realCat === 'regular' ? 1 : (realCat === 'fresh' ? 2 : null)
    editForm.targetWhich = targetWhich
    editForm.category = realCat
    if (targetWhich !== null && Number(d.Which || 1) !== targetWhich) {
      d = await fetchUserDetail(u.Id, targetWhich)
    }
    const st = stateFromDetail(d, u)
    editOrigin.in1 = st.emby1
    editOrigin.in2 = st.emby2
    Object.assign(editForm, st)
    editForm.points = d.Points == null ? 0 : d.Points
    editForm.embyName = d.Name || u.Name
    editForm.embyId = d.EmbyUid || d.Id || u.Id
    editBase.value = JSON.parse(JSON.stringify(st))
    const which = targetWhich === 2 ? 2 : 1
    const libs = await fetchAllLibraries(which)
    const state = await fetchUserLibraries(u.Id, which)
    editLibs.value = libs.map((l) => ({ id: String(l.id), name: l.name || '未命名媒体库', hidden: false }))
    editLibState.value = state && Array.isArray(state.libs) ? state.libs : []
  } catch (e) {
    ui.toast('读取用户配置失败，请稍后重试', 'error')
    editOpen.value = false
  } finally {
    editLoading.value = false
  }
}

function toggleEditLib(id) {
  const sid = String(id)
  const i = editForm.libs.indexOf(sid)
  if (i >= 0) editForm.libs.splice(i, 1)
  else editForm.libs.push(sid)
}

function toggleAllLibs() {
  if (editForm.libs.length === editLibs.value.length) editForm.libs = []
  else editForm.libs = editLibs.value.map((l) => l.id)
}

const editChanged = computed(() => {
  const base = editBase.value
  if (!base) return 0
  let n = 0
  const f = editForm
  if (!!f.is_disabled !== !!base.is_disabled) n++
  if (String(f.expire_date || '') !== String(base.expire_date || '')) n++
  if (String(f.remark || '').trim() !== String(base.remark || '').trim()) n++
  if (String(f.req_quota) !== String(base.req_quota)) n++
  if (String(f.max_concurrent || '') !== String(base.max_concurrent || '')) n++
  if (String(f.stream_limit || '') !== String(base.stream_limit || '')) n++
  if (String(f.max_parental_rating) !== String(base.max_parental_rating)) n++
  if (String(f.blocked_tags || '').trim() !== String(base.blocked_tags || '').trim()) n++
  if (!!f.is_vip !== !!base.is_vip) n++
  if (!!f.enable_all !== !!base.enable_all) n++
  if (JSON.stringify(f.libs.slice().sort()) !== JSON.stringify(base.libs.slice().sort())) n++
  if (!!f.emby1 !== editOrigin.in1 || !!f.emby2 !== editOrigin.in2) n++
  if (String(f.password || '').trim()) n++
  if (String(f.gift_points || '').trim()) n++
  POLICY_TOGGLES.forEach((t) => { if (!!f[t[0]] !== !!base[t[0]]) n++ })
  return n
})

async function submitEdit() {
  if (editSaving.value) return
  const f = editForm
  const base = editBase.value || blankState()
  const pw = String(f.password || '').trim()
  const newOn = []
  if (f.emby1 && !editOrigin.in1) newOn.push('常规')
  if (f.emby2 && !editOrigin.in2) newOn.push('追新')
  if (newOn.length && !pw) {
    ui.toast(`该用户在${newOn.join('、')} Emby 里还没有账号，请先在「重置密码」里填写密码再保存`, 'error', 3600)
    editTab.value = 'basic'
    return
  }
  if (f.targetWhich === 1 && editOrigin.in1 && !f.emby1) { ui.toast('当前正在编辑「常规」类别的账号，不能同时取消常规 Emby 账号', 'error'); return }
  if (f.targetWhich === 2 && editOrigin.in2 && !f.emby2) { ui.toast('当前正在编辑「追新」类别的账号，不能同时取消追新 Emby 账号', 'error'); return }

  const payload = {
    user_id: f.uid,
    target_which: f.targetWhich == null ? null : f.targetWhich,
    gift_points: String(f.gift_points || '').trim() === '' ? 0 : parseInt(f.gift_points, 10),
    apply_template_id: f.template || null,
    copy_library: !!f.optLib,
    copy_policy: !!f.optPol,
    copy_parental: !!f.optPar
  }
  const numOr = (v, dft) => { const n = parseInt(v, 10); return isNaN(n) ? dft : n }
  if (!!f.is_disabled !== !!base.is_disabled) payload.is_disabled = !!f.is_disabled
  const libsSorted = JSON.stringify(f.libs.slice().sort())
  const baseSorted = JSON.stringify(base.libs.slice().sort())
  if (!!f.enable_all !== !!base.enable_all || libsSorted !== baseSorted) {
    payload.enable_all_folders = !!f.enable_all
    payload.enabled_folders = f.enable_all ? [] : f.libs.slice()
    payload.excluded_sub_folders = []
  }
  if (numOr(f.max_parental_rating, -1) !== numOr(base.max_parental_rating, -1)) payload.max_parental_rating = numOr(f.max_parental_rating, -1)
  if (String(f.max_concurrent || '') !== String(base.max_concurrent || '')) payload.max_concurrent = String(f.max_concurrent || '') === '' ? null : parseInt(f.max_concurrent, 10)
  if (String(f.stream_limit || '') !== String(base.stream_limit || '')) payload.simultaneous_stream_limit = String(f.stream_limit || '') === '' ? null : parseInt(f.stream_limit, 10)
  const normTags = (v) => String(v || '').split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean).join(',')
  if (normTags(f.blocked_tags) !== normTags(base.blocked_tags)) payload.blocked_tags = String(f.blocked_tags || '').trim()
  const normQuota = (v) => { const s = String(v == null ? '' : v).trim(); if (s === '') return -1; const n = parseInt(s, 10); return isNaN(n) ? -1 : n }
  if (normQuota(f.req_quota) !== normQuota(base.req_quota)) payload.req_quota = normQuota(f.req_quota)
  if (String(f.expire_date || '') !== String(base.expire_date || '')) payload.expire_date = f.expire_date || ''
  if (!!f.is_vip !== !!base.is_vip) payload.is_vip = !!f.is_vip
  if (String(f.remark || '').trim() !== String(base.remark || '').trim()) payload.remark = String(f.remark || '').trim()
  if (pw) payload.password = pw
  if (!!f.emby1 !== editOrigin.in1 || !!f.emby2 !== editOrigin.in2) {
    payload.emby1 = !!f.emby1
    payload.emby2 = !!f.emby2
  }
  POLICY_TOGGLES.forEach((t) => { if (!!f[t[0]] !== !!base[t[0]]) payload[t[0]] = !!f[t[0]] })

  editSaving.value = true
  try {
    const d = await updateUser(payload)
    if (d && d.status === 'success') {
      const pf = Array.isArray(d.policy_failed) ? d.policy_failed : []
      if (pf.length) {
        ui.toast('部分 Emby 策略未能写入：' + pf.join('、'), 'error', 4200)
        editTab.value = 'policy'
      } else {
        editOpen.value = false
        if (String(d.message || '').includes('注意：')) ui.toast(d.message, 'info', 4200)
        else ui.toast('已保存', 'success')
      }
      load()
    } else {
      ui.toast('保存失败：' + ((d && d.message) || '未知错误'), 'error')
    }
  } catch (e) {
    ui.toast('网络异常：未能确认是否保存成功，请刷新后核对', 'error')
  } finally {
    editSaving.value = false
  }
}

/* ---------- 新建用户 ---------- */
function openNew() {
  Object.assign(newForm, {
    name: '', emby1: true, emby2: emby2Enabled.value, password: '', expire: '',
    template: '', optLib: true, optPol: true, optPar: true, maxConcurrent: '', isVip: false, remark: ''
  })
  newCreated.value = null
  newOpen.value = true
}

async function submitNew() {
  const name = newForm.name.trim()
  if (!name) { ui.toast('填用户名', 'error'); return }
  if (busy.value) return
  busy.value = true
  try {
    const d = await createUser({
      name,
      emby1: !!newForm.emby1,
      emby2: !!newForm.emby2,
      password: newForm.password,
      expire_date: newForm.expire || null,
      template_user_id: newForm.template || null,
      copy_library: !!newForm.optLib,
      copy_policy: !!newForm.optPol,
      copy_parental: !!newForm.optPar,
      max_concurrent: newForm.maxConcurrent ? parseInt(newForm.maxConcurrent, 10) : null,
      is_vip: !!newForm.isVip,
      remark: newForm.remark.trim()
    })
    if (d && d.status === 'success') {
      if (d.generated_password) {
        newCreated.value = { name, password: d.generated_password }
      } else {
        newOpen.value = false
        ui.toast('账号已创建', 'success')
      }
      load()
    } else {
      ui.toast((d && d.message) || '创建失败', 'error')
    }
  } catch (e) {
    ui.toast((e && e.message) || '创建失败', 'error')
  } finally {
    busy.value = false
  }
}

/* ---------- 邀请码 ---------- */
async function openInvite() {
  inviteOpen.value = true
  inviteResult.value = null
  Object.assign(inviteForm, { count: 1, days: 30, scope: '1', template: '' })
  inviteSel.value = []
  inviteList.value = await fetchInvites()
}

async function doGenerate() {
  if (inviteBusy.value) return
  inviteBusy.value = true
  try {
    const d = await generateInvites({
      days: Number(inviteForm.days),
      count: parseInt(inviteForm.count, 10) || 1,
      template_user_id: inviteForm.template || null,
      emby_scope: inviteForm.scope
    })
    if (d && d.status === 'success') {
      inviteResult.value = { codes: d.codes || [], scope: d.emby_scope || inviteForm.scope }
      inviteList.value = await fetchInvites()
    } else ui.toast((d && d.message) || '生成失败，请稍后重试', 'error')
  } catch (e) { ui.toast((e && e.message) || '生成失败', 'error') } finally { inviteBusy.value = false }
}

function scopeLabel(scope) {
  if (scope === 'both') return '通用'
  if (String(scope) === '2') return '仅追新'
  return '仅常规'
}

async function copyText(text, msg) {
  try {
    await navigator.clipboard.writeText(text)
    ui.toast(msg || '已复制', 'success')
  } catch (e) { ui.toast('复制失败', 'error') }
}

function inviteLink(code) {
  return `${window.location.origin}/invite/${code}`
}

async function revokeInvites() {
  if (!inviteSel.value.length) return
  if (!window.confirm(`确认删除 ${inviteSel.value.length} 个邀请码？不可逆！`)) return
  try {
    const d = await deleteInvites(inviteSel.value.slice())
    if (d && d.status === 'success') {
      inviteSel.value = []
      inviteList.value = await fetchInvites()
      ui.toast('已删除', 'success')
    } else ui.toast('删除失败', 'error')
  } catch (e) { ui.toast('删除失败', 'error') }
}

function toggleInv(code) {
  const i = inviteSel.value.indexOf(code)
  if (i >= 0) inviteSel.value.splice(i, 1)
  else inviteSel.value.push(code)
}

onMounted(load)
</script>

<template>
  <div class="us">
    <PageHero
      title="用户管理"
      eyebrow="USERS"
      :subtitle="`当前类别 ${catUsers.length} 人 · 已绑定 TG ${catUsers.filter((u) => u.TgChatId).length} · 未绑定 ${catUsers.length - catUsers.filter((u) => u.TgChatId).length} · 数据读取于 ${loadedAt || '—'}`"
    >
      <template #actions>
        <button type="button" class="hero-btn" @click="openNew"><i class="fa-solid fa-user-plus" aria-hidden="true" /> 新建用户</button>
        <button type="button" class="hero-btn" :disabled="busy" @click="openInvite"><i class="fa-solid fa-ticket" aria-hidden="true" /> 邀请码</button>
        <button type="button" class="hero-btn" :disabled="busy" @click="doSyncTg"><i class="fa-brands fa-telegram" aria-hidden="true" /> 同步 TG</button>
        <button type="button" class="hero-btn" :disabled="busy" @click="doSyncEmby"><i class="fa-solid fa-rotate" aria-hidden="true" /> 从 Emby 同步</button>
        <button type="button" class="hero-btn" @click="exportAll"><i class="fa-solid fa-file-csv" aria-hidden="true" /> 导出 CSV</button>
      </template>
    </PageHero>

    <!-- 分类页签 + 筛选 -->
    <div class="toolbar">
      <div v-if="emby2Enabled" class="cats">
        <button
          v-for="c in CATS"
          :key="c.k"
          type="button"
          class="cat"
          :class="{ on: category === c.k }"
          @click="setCategory(c.k)"
        >
          {{ c.l }}<span>{{ counts[c.k] }}</span>
        </button>
      </div>
      <div class="toolbar-r">
        <div class="search-wrap">
          <i class="fa-solid fa-magnifying-glass" aria-hidden="true" />
          <input v-model="search" class="ep-input search" type="search" placeholder="搜索用户名 / 备注 / TG 名 / TG ID..." />
        </div>
        <select v-model="sort" class="ep-input sort">
          <option value="expire">按到期时间</option>
          <option value="name">按用户名</option>
          <option value="created">按注册时间</option>
          <option value="plays">按 30 日播放</option>
          <option value="status">按状态</option>
        </select>
      </div>
    </div>

    <div class="chips">
      <button
        v-for="s in STATUS_FILTERS"
        :key="s.k"
        type="button"
        class="chip"
        :class="{ on: statusFilter === s.k }"
        @click="setStatus(s.k)"
      >{{ s.l }}</button>
    </div>

    <!-- 批量操作条 -->
    <div v-if="selected.length" class="bulk">
      <span class="bulk-n">已选 {{ selected.length }} 人</span>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="busy" @click="runBatch('enable')">启用</button>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="busy" @click="runBatch('disable')">禁用</button>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="busy" @click="runBatch('vip_on')">VIP 开</button>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="busy" @click="runBatch('vip_off')">VIP 关</button>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="busy" @click="openAsk('points')">调积分</button>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="busy" @click="openAsk('quota')">调求片额度</button>
      <button type="button" class="ep-btn ep-btn--sm" @click="exportSelected">导出选中</button>
      <button type="button" class="ep-btn ep-btn--sm ep-btn--danger" :disabled="busy" @click="runBatch('delete')">删除</button>
      <button type="button" class="bulk-clear" @click="selected = []">清空选择</button>
    </div>

    <section class="ep-card list">
      <div v-if="loading" class="ep-empty">加载中…</div>
      <div v-else-if="!paged.length" class="ep-empty">
        {{ catUsers.length ? '无符合条件的用户' : `「${(CATS.find((c) => c.k === category) || {}).l}」类别暂无用户` }}
      </div>
      <template v-else>
        <div class="thead">
          <label class="cb"><input type="checkbox" :checked="allChecked" @change="toggleAll" /></label>
          <span>用户</span>
          <span>到期</span>
          <span>30 日播放</span>
          <span>状态</span>
          <span />
        </div>
        <div
          v-for="u in paged"
          :key="u.Id"
          class="urow"
          :class="{ on: selected.includes(u.Id) }"
          @click="openEdit(u)"
        >
          <label class="cb" @click.stop><input type="checkbox" :checked="selected.includes(u.Id)" @change="toggleOne(u.Id)" /></label>
          <div class="u-main">
            <span class="avatar">
              <span>{{ initialOf(u.Name) }}</span>
              <img v-if="u.PrimaryImageTag" :src="avatarUrl(u)" alt="" loading="lazy" @error="(e) => { e.target.style.display = 'none' }" />
            </span>
            <div class="u-txt">
              <div class="u-name">
                {{ u.Name }}
                <span class="ep-badge" :class="u.TgChatId ? 'ep-badge--ok' : ''">{{ u.TgChatId ? '已绑定' : '未绑定' }}</span>
                <span v-if="u.IsVIP" class="ep-badge ep-badge--warn"><i class="fa-solid fa-crown" aria-hidden="true" />VIP</span>
                <span v-if="u.IsAdmin" class="ep-badge ep-badge--info">ADMIN</span>
              </div>
              <div class="u-sub">
                <span>{{ tgHandle(u) }}</span>
                <template v-if="u.TgChatId"><span class="sep">·</span><span class="mono">TG ID {{ u.TgChatId }}</span></template>
                <span v-if="u.remark || u.Remark" class="remark" :title="u.remark || u.Remark">{{ shortText(u.remark || u.Remark, 14) }}</span>
              </div>
              <div class="u-meta">
                <span>到期 {{ u.ExpireDate || '永久' }}</span>
                <span>并发 {{ u.IsVIP ? '无限' : (u.MaxConcurrent == null || u.MaxConcurrent === '' ? '未配置' : u.MaxConcurrent + '台') }}</span>
                <span>求片 {{ Number(u.ReqQuota == null ? -1 : u.ReqQuota) < 0 ? '不限' : u.ReqQuota + ' 次' }}</span>
                <span v-if="u.CreatedAt">注册 {{ String(u.CreatedAt).slice(0, 10) }}</span>
              </div>
            </div>
          </div>
          <span class="u-exp" :class="{ mut: !u.ExpireDate }">{{ u.ExpireDate || '永久' }}</span>
          <span class="u-plays" :class="{ mut: playsOf(u) == null || Number(playsOf(u)) === 0 }">
            {{ playsOf(u) == null ? '—' : playsOf(u) + ' 次' }}
          </span>
          <span class="u-st" :class="statusOf(u).cls"><i aria-hidden="true" />{{ statusOf(u).txt }}</span>
          <span class="u-act">
            <span class="pill">编辑权限</span>
            <button type="button" class="del" title="删除账号" aria-label="删除账号" @click.stop="removeUser(u)">
              <i class="fa-solid fa-trash" aria-hidden="true" />
            </button>
          </span>
        </div>
      </template>
    </section>

    <div v-if="filtered.length > pageSize" class="pager">
      <button type="button" class="ep-btn ep-btn--sm" :disabled="page <= 1" @click="page--">上一页</button>
      <span class="pager-t">
        {{ (page - 1) * pageSize + 1 }}–{{ Math.min(page * pageSize, filtered.length) }} / {{ filtered.length }} 人 · 第 {{ page }}/{{ totalPages }} 页
      </span>
      <button type="button" class="ep-btn ep-btn--sm" :disabled="page >= totalPages" @click="page++">下一页</button>
    </div>

    <!-- 编辑用户 -->
    <ModalSheet v-model="editOpen" :title="`编辑用户 · ${editForm.name || ''}`" size="lg">
      <div v-if="editLoading" class="ep-empty">读取配置中…</div>
      <template v-else>
        <div class="ed-head">
          <span class="avatar lg">
            <span>{{ initialOf(editForm.name) }}</span>
            <img v-if="editUser && editUser.PrimaryImageTag" :src="avatarUrl(editUser)" alt="" @error="(e) => { e.target.style.display = 'none' }" />
          </span>
          <div class="ed-head-t">
            <b>{{ editForm.name }}</b>
            <span>Emby ID：{{ editForm.embyId }} · {{ editForm.category === 'common' ? '通用（两台）' : (editForm.category === 'fresh' ? '追新' : '常规') }}</span>
          </div>
          <div class="ed-target">
            {{ editForm.targetWhich == null ? '写入常规 + 追新' : (editForm.targetWhich === 2 ? '写入追新' : '写入常规') }}
          </div>
        </div>

        <div class="ed-tabs">
          <button type="button" :class="{ on: editTab === 'basic' }" @click="editTab = 'basic'">基础信息</button>
          <button type="button" :class="{ on: editTab === 'policy' }" @click="editTab = 'policy'">Emby 策略</button>
          <button type="button" :class="{ on: editTab === 'library' }" @click="editTab = 'library'">媒体库</button>
        </div>

        <div v-if="editTab === 'basic'" class="ed-body">
          <div class="grid2">
            <div class="field">
              <label class="ep-label">备注（仅管理员可见）</label>
              <input v-model="editForm.remark" class="ep-input" placeholder="例如：张三的朋友 / 勿删" />
            </div>
            <div class="field">
              <label class="ep-label">求片额度</label>
              <input v-model="editForm.req_quota" class="ep-input" type="number" placeholder="留空 = 不限；0 = 禁止求片" />
            </div>
            <div class="field">
              <label class="ep-label">当前茉莉币</label>
              <div class="static">{{ editForm.points }}</div>
            </div>
            <div class="field">
              <label class="ep-label">赠送茉莉币（可负）</label>
              <input v-model="editForm.gift_points" class="ep-input" type="number" placeholder="留空或 0 = 本次不赠送" />
            </div>
            <div class="field">
              <label class="ep-label">重置密码</label>
              <input v-model="editForm.password" class="ep-input" type="password" autocomplete="new-password" placeholder="留空则不修改" />
            </div>
            <div class="field">
              <label class="ep-label">到期日</label>
              <input v-model="editForm.expire_date" class="ep-input" type="date" />
            </div>
            <div class="field">
              <label class="ep-label">账号状态</label>
              <select v-model="editForm.is_disabled" class="ep-input">
                <option :value="false">正常</option>
                <option :value="true">禁用</option>
              </select>
            </div>
            <div class="field">
              <label class="ep-label">专属并发控制（覆盖全局）</label>
              <input v-model="editForm.max_concurrent" class="ep-input" type="number" min="1" placeholder="留空则使用全局限制" />
            </div>
          </div>

          <div class="sec-t">所在 Emby</div>
          <div class="mem">
            <label><input v-model="editForm.emby1" type="checkbox" /> 常规 Emby</label>
            <label :class="{ off: !emby2Enabled }"><input v-model="editForm.emby2" type="checkbox" :disabled="!emby2Enabled" /> 追新 Emby</label>
            <label class="vip"><input v-model="editForm.is_vip" type="checkbox" /> VIP 无限并发</label>
          </div>

          <div class="grid2">
            <div class="field">
              <label class="ep-label">同时播放流数（SimultaneousStreamLimit）</label>
              <input v-model="editForm.stream_limit" class="ep-input" type="number" min="0" placeholder="留空保持原值；0 = 不限" />
            </div>
            <div class="field">
              <label class="ep-label">年龄分级上限</label>
              <select v-model="editForm.max_parental_rating" class="ep-input">
                <option value="-1">不限制</option>
                <option value="0">G / 全年龄</option>
                <option value="7">PG</option>
                <option value="13">PG-13</option>
                <option value="17">R / 17+</option>
                <option value="21">NC-17</option>
              </select>
            </div>
            <div class="field span2">
              <label class="ep-label">禁止的标签（逗号分隔）</label>
              <input v-model="editForm.blocked_tags" class="ep-input" placeholder="多个标签用逗号分隔，留空 = 不限制" />
            </div>
          </div>
        </div>

        <div v-else-if="editTab === 'policy'" class="ed-body">
          <p class="hint">只提交本次改动过的开关；关闭某项会写入该账号所在的 Emby 实例。</p>
          <div class="pols">
            <label v-for="t in POLICY_TOGGLES" :key="t[0]" class="pol">
              <div>
                <b>{{ t[2] }}</b>
                <span>{{ t[3] }}</span>
              </div>
              <input v-model="editForm[t[0]]" type="checkbox" />
            </label>
          </div>
        </div>

        <div v-else class="ed-body">
          <p class="hint">未勾选「允许访问所有媒体库」时，只开放下面勾选的库。</p>
          <label class="switch">
            <div>
              <b>允许访问所有媒体库</b>
              <span>开启后忽略下方单独勾选</span>
            </div>
            <input v-model="editForm.enable_all" type="checkbox" />
          </label>
          <div class="libs" :class="{ off: editForm.enable_all }">
            <div class="libs-hd">
              <span>{{ editLibs.length }} 个媒体库</span>
              <button type="button" class="ep-btn ep-btn--sm" @click="toggleAllLibs">全选 / 全不选</button>
            </div>
            <div v-if="!editLibs.length" class="ep-empty">该实例没有可读取的媒体库</div>
            <label v-for="l in editLibs" :key="l.id" class="lib">
              <input type="checkbox" :checked="editForm.libs.includes(l.id)" @change="toggleEditLib(l.id)" />
              <span>{{ l.name }}</span>
            </label>
          </div>
          <div class="field">
            <label class="ep-label">套用模板用户权限（可选）</label>
            <select v-model="editForm.template" class="ep-input">
              <option value="">不套用模板</option>
              <option v-for="u in users.filter((x) => x.Id !== editForm.uid)" :key="u.Id" :value="u.Id">{{ u.Name }}</option>
            </select>
            <div v-if="editForm.template" class="opts">
              <label><input v-model="editForm.optLib" type="checkbox" /> 媒体库权限</label>
              <label><input v-model="editForm.optPol" type="checkbox" /> 各项底层策略</label>
              <label><input v-model="editForm.optPar" type="checkbox" /> 年龄分级</label>
            </div>
          </div>
        </div>
      </template>
      <template #footer>
        <span class="ed-foot">{{ editChanged ? `已修改 ${editChanged} 项` : '未检测到改动 · 保存不会覆盖未修改的字段' }}</span>
        <button type="button" class="ep-btn" @click="editOpen = false">取消</button>
        <button type="button" class="ep-btn ep-btn--primary" :disabled="editSaving || editLoading" @click="submitEdit">
          {{ editSaving ? '保存中…' : '保存配置' }}
        </button>
      </template>
    </ModalSheet>

    <!-- 新建用户 -->
    <ModalSheet v-model="newOpen" title="新建用户" size="md">
      <div v-if="newCreated" class="created">
        <p>账号「{{ newCreated.name }}」已创建</p>
        <p class="pw">初始密码：<b>{{ newCreated.password }}</b></p>
        <p class="hint">此密码只显示这一次，请立即转告用户。</p>
        <button type="button" class="ep-btn ep-btn--primary ep-btn--block" @click="newOpen = false">我知道了</button>
      </div>
      <div v-else class="ed-body">
        <div class="field">
          <label class="ep-label">用户名</label>
          <input v-model="newForm.name" class="ep-input" autocomplete="off" />
        </div>
        <div class="mem">
          <label><input v-model="newForm.emby1" type="checkbox" /> 常规 Emby</label>
          <label :class="{ off: !emby2Enabled }"><input v-model="newForm.emby2" type="checkbox" :disabled="!emby2Enabled" /> 追新 Emby</label>
        </div>
        <div class="grid2">
          <div class="field">
            <label class="ep-label">备注</label>
            <input v-model="newForm.remark" class="ep-input" placeholder="例如：张三的朋友 / 勿删" />
          </div>
          <div class="field">
            <label class="ep-label">初始密码</label>
            <input v-model="newForm.password" class="ep-input" type="password" autocomplete="new-password" placeholder="留空则自动生成强密码" />
          </div>
          <div class="field">
            <label class="ep-label">到期日</label>
            <input v-model="newForm.expire" class="ep-input" type="date" />
          </div>
          <div class="field">
            <label class="ep-label">专属并发控制</label>
            <input v-model="newForm.maxConcurrent" class="ep-input" type="number" min="1" placeholder="留空则使用全局默认" />
          </div>
        </div>
        <label class="switch">
          <div><b>VIP 账号</b><span>VIP 不受全局并发限制</span></div>
          <input v-model="newForm.isVip" type="checkbox" />
        </label>
        <div class="field">
          <label class="ep-label">套用模板用户权限</label>
          <select v-model="newForm.template" class="ep-input">
            <option value="">默认模板 (全库)</option>
            <option v-for="u in users" :key="u.Id" :value="u.Id">{{ u.Name }}</option>
          </select>
          <div v-if="newForm.template" class="opts">
            <label><input v-model="newForm.optLib" type="checkbox" /> 媒体库权限</label>
            <label><input v-model="newForm.optPol" type="checkbox" /> 各项底层策略</label>
            <label><input v-model="newForm.optPar" type="checkbox" /> 年龄分级</label>
          </div>
        </div>
      </div>
      <template v-if="!newCreated" #footer>
        <button type="button" class="ep-btn" @click="newOpen = false">取消</button>
        <button type="button" class="ep-btn ep-btn--primary" :disabled="busy" @click="submitNew">{{ busy ? '处理中…' : '立即创建' }}</button>
      </template>
    </ModalSheet>

    <!-- 邀请码 -->
    <ModalSheet v-model="inviteOpen" title="邀请码管理" size="lg">
      <div class="inv-form">
        <div class="field">
          <label class="ep-label">生成数量</label>
          <input v-model="inviteForm.count" class="ep-input" type="number" min="1" max="50" />
        </div>
        <div class="field">
          <label class="ep-label">有效天数</label>
          <select v-model="inviteForm.days" class="ep-input">
            <option :value="7">7 天</option>
            <option :value="30">30 天</option>
            <option :value="90">90 天</option>
            <option :value="-1">永久</option>
          </select>
        </div>
        <div class="field">
          <label class="ep-label">注册到</label>
          <select v-model="inviteForm.scope" class="ep-input">
            <option value="1">仅常规</option>
            <option value="2" :disabled="!emby2Enabled">仅追新</option>
            <option value="both" :disabled="!emby2Enabled">通用（两台同名）</option>
          </select>
        </div>
        <div class="field">
          <label class="ep-label">初始权限模板</label>
          <select v-model="inviteForm.template" class="ep-input">
            <option value="">默认模板 (全库)</option>
            <option v-for="u in users" :key="u.Id" :value="u.Id">{{ u.Name }}</option>
          </select>
        </div>
        <button type="button" class="ep-btn ep-btn--primary" :disabled="inviteBusy" @click="doGenerate">
          {{ inviteBusy ? '生成中…' : '生成链接' }}
        </button>
      </div>

      <div v-if="inviteResult && inviteResult.codes.length" class="inv-res">
        <div class="inv-res-hd">
          <span class="ep-badge">{{ scopeLabel(inviteResult.scope) }}</span>
          <button type="button" class="ep-btn ep-btn--sm" @click="copyText(inviteResult.codes.join('\n'), '已复制全部邀请码')">复制全部邀请码</button>
          <button type="button" class="ep-btn ep-btn--sm" @click="copyText(inviteResult.codes.map(inviteLink).join('\n'), '已复制全部链接')">复制全部链接</button>
        </div>
        <div v-for="c in inviteResult.codes" :key="c" class="inv-row">
          <div class="inv-code">
            <b>{{ c }}</b>
            <span class="ep-badge">{{ scopeLabel(inviteResult.scope) }}</span>
            <button type="button" class="ep-btn ep-btn--sm" @click="copyText(c, '邀请码已复制')">复制邀请码</button>
          </div>
          <div class="inv-link">
            <span>{{ inviteLink(c) }}</span>
            <button type="button" class="ep-btn ep-btn--sm" @click="copyText(inviteLink(c), '链接已复制')">复制链接</button>
          </div>
        </div>
      </div>

      <div class="inv-list">
        <div class="inv-list-hd">
          <b>已有邀请码（{{ inviteList.length }}）</b>
          <button type="button" class="ep-btn ep-btn--sm ep-btn--danger" :disabled="!inviteSel.length" @click="revokeInvites">删除已选 ({{ inviteSel.length }})</button>
        </div>
        <div v-if="!inviteList.length" class="ep-empty">无邀请码记录</div>
        <div v-for="inv in inviteList" :key="inv.code" class="inv-item">
          <input type="checkbox" :checked="inviteSel.includes(inv.code)" @change="toggleInv(inv.code)" />
          <span class="mono inv-c">{{ inv.code }}</span>
          <span class="ep-badge">{{ scopeLabel(inv.emby_scope) }}</span>
          <span class="inv-d">{{ inv.days == -1 ? '永久' : inv.days + ' 天' }}</span>
          <span class="ep-badge" :class="inv.used_count > 0 || inv.used_by || inv.is_used || inv.used_at ? '' : 'ep-badge--ok'">
            {{ inv.used_count > 0 || inv.used_by || inv.is_used || inv.used_at ? '已用' + (inv.used_by ? ' · ' + inv.used_by : '') : '空闲' }}
          </span>
          <span class="inv-t">{{ inv.created_at ? new Date(inv.created_at).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '未知' }}</span>
          <button type="button" class="ep-btn ep-btn--sm" aria-label="复制链接" @click="copyText(inviteLink(inv.code), '链接已复制')">
            <i class="fa-regular fa-copy" aria-hidden="true" />
          </button>
        </div>
      </div>
    </ModalSheet>

    <!-- 批量数值输入 -->
    <ModalSheet v-model="askOpen" :title="askState.title" size="sm">
      <p class="hint">{{ askState.hint }}</p>
      <input v-model="askState.value" class="ep-input" type="text" inputmode="numeric" @keyup.enter="submitAsk" />
      <template #footer>
        <button type="button" class="ep-btn" @click="askOpen = false">取消</button>
        <button type="button" class="ep-btn ep-btn--primary" @click="submitAsk">确定</button>
      </template>
    </ModalSheet>
  </div>
</template>

<style scoped>
.us { max-width: 1280px; color: var(--j-ink); }
.hero-btn {
  display: inline-flex; align-items: center; gap: 6px; height: 34px; padding: 0 14px;
  border: 1px solid rgba(255, 255, 255, .28); border-radius: 999px; background: rgba(255, 255, 255, .12);
  color: #FBF7EE; font-size: 12.5px; font-weight: 700;
}
.hero-btn:hover { background: rgba(255, 255, 255, .22); }
.hero-btn[disabled] { opacity: .55; }

.toolbar { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
.cats { display: inline-flex; gap: 4px; padding: 3px; border-radius: 999px; border: 1px solid var(--j-line); background: var(--j-card-3); }
.cat {
  display: inline-flex; align-items: center; gap: 5px; height: 30px; padding: 0 14px; border: 0; border-radius: 999px;
  background: transparent; color: var(--j-ink-3); font-size: 12.5px; font-weight: 700;
}
.cat span { font-size: 10.5px; opacity: .75; font-variant-numeric: tabular-nums; }
.cat.on { background: var(--j-on-bg); color: var(--j-on-fg); }
.toolbar-r { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.search-wrap { position: relative; }
.search-wrap i { position: absolute; left: 12px; top: 50%; transform: translateY(-50%); font-size: 11px; color: var(--j-ink-4); }
.search { height: 36px; width: 240px; padding-left: 30px; border-radius: 999px; font-size: 12.5px; }
.sort { height: 36px; width: 140px; border-radius: 999px; font-size: 12.5px; padding: 0 12px; }

.chips { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 10px; }
.chip {
  height: 28px; padding: 0 12px; border: 1px solid var(--j-line); border-radius: 999px;
  background: var(--j-card-2); color: var(--j-ink-3); font-size: 11.5px; font-weight: 700;
}
.chip.on { background: var(--j-on-bg); color: var(--j-on-fg); border-color: transparent; }

.bulk {
  display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-bottom: 10px;
  padding: 9px 12px; border-radius: 14px; border: 1px solid var(--j-leaf-line); background: var(--j-leaf-soft);
}
.bulk-n { font-size: 12px; font-weight: 800; color: var(--j-leaf-deep); margin-right: 4px; }
.bulk-clear { margin-left: auto; border: 0; background: transparent; color: var(--j-ink-3); font-size: 11.5px; font-weight: 700; }

.list { padding: 0; overflow: hidden; }
.thead {
  display: grid; grid-template-columns: 34px minmax(0, 1fr) 96px 92px 92px 108px;
  align-items: center; gap: 8px; padding: 10px 14px; border-bottom: 1px solid var(--j-line);
  background: var(--j-card-3); font-size: 11px; font-weight: 700; color: var(--j-ink-3); letter-spacing: .04em;
}
.urow {
  display: grid; grid-template-columns: 34px minmax(0, 1fr) 96px 92px 92px 108px;
  align-items: center; gap: 8px; padding: 11px 14px; border-bottom: 1px solid var(--j-line-soft);
  cursor: pointer; transition: background .14s ease;
}
.urow:last-child { border-bottom: 0; }
.urow:hover { background: var(--j-card-3); }
.urow.on { background: var(--j-leaf-soft); }
.cb { display: inline-flex; align-items: center; justify-content: center; }
.cb input { width: 15px; height: 15px; accent-color: var(--j-leaf); }
.u-main { display: flex; align-items: center; gap: 9px; min-width: 0; }
.avatar {
  position: relative; flex: 0 0 auto; width: 34px; height: 34px; border-radius: 11px; overflow: hidden;
  display: inline-flex; align-items: center; justify-content: center;
  background: var(--j-leaf-soft); color: var(--j-leaf-deep); font-size: 13px; font-weight: 800;
}
.avatar.lg { width: 44px; height: 44px; border-radius: 14px; font-size: 16px; }
.avatar img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.u-txt { min-width: 0; }
.u-name { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; font-size: 13px; font-weight: 800; }
.u-sub { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; margin-top: 2px; font-size: 11px; color: var(--j-ink-3); }
.u-sub .sep { color: var(--j-ink-5); }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 10.5px; }
.remark {
  max-width: 160px; padding: 1px 6px; border-radius: 6px; background: var(--j-card-3);
  font-size: 10px; color: var(--j-ink-3); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.u-meta { display: none; }
.u-exp, .u-plays { font-size: 12px; color: var(--j-ink-2); font-variant-numeric: tabular-nums; }
.u-exp.mut, .u-plays.mut { color: var(--j-ink-4); }
.u-st { display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; font-weight: 700; }
.u-st i { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
.u-st.ok { color: var(--j-ok); }
.u-st.warn { color: var(--j-warn); }
.u-st.danger { color: var(--j-danger); }
.u-st.grey { color: var(--j-ink-3); }
.u-act { display: inline-flex; align-items: center; justify-content: flex-end; gap: 6px; }
.pill {
  display: inline-flex; align-items: center; height: 28px; padding: 0 11px; border-radius: 999px;
  border: 1px solid var(--j-line); background: var(--j-card-2); font-size: 11.5px; font-weight: 700; color: var(--j-ink-2);
}
.del { width: 28px; height: 28px; border: 1px solid var(--j-line); border-radius: 999px; background: var(--j-card-2); color: var(--j-ink-4); font-size: 11px; }
.del:hover { color: var(--j-danger); border-color: var(--j-danger-line); background: var(--j-danger-soft); }

.pager { display: flex; align-items: center; justify-content: center; gap: 12px; margin-top: 12px; }
.pager-t { font-size: 11.5px; color: var(--j-ink-3); }

.ed-head { display: flex; align-items: center; gap: 10px; padding-bottom: 12px; border-bottom: 1px solid var(--j-line-soft); }
.ed-head-t { min-width: 0; flex: 1 1 auto; }
.ed-head-t b { display: block; font-size: 14px; font-weight: 800; }
.ed-head-t span { display: block; margin-top: 2px; font-size: 11px; color: var(--j-ink-3); }
.ed-target { flex: 0 0 auto; padding: 4px 10px; border-radius: 999px; background: var(--j-leaf-soft); color: var(--j-leaf-deep); font-size: 11px; font-weight: 800; }
.ed-tabs { display: flex; gap: 4px; margin: 12px 0; }
.ed-tabs button {
  height: 32px; padding: 0 14px; border: 1px solid var(--j-line); border-radius: 999px;
  background: var(--j-card-2); color: var(--j-ink-3); font-size: 12px; font-weight: 700;
}
.ed-tabs button.on { background: var(--j-on-bg); color: var(--j-on-fg); border-color: transparent; }
.ed-body { display: flex; flex-direction: column; gap: 12px; }
.grid2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.span2 { grid-column: span 2; }
.field { min-width: 0; }
.static { height: 42px; display: flex; align-items: center; padding: 0 13px; border-radius: var(--radius-sm); border: 1px dashed var(--j-line); font-size: 14px; font-weight: 800; }
.sec-t { font-size: 12px; font-weight: 800; color: var(--j-ink-2); }
.mem { display: flex; flex-wrap: wrap; gap: 14px; padding: 10px 12px; border-radius: 12px; background: var(--j-card-3); font-size: 12.5px; font-weight: 700; }
.mem label { display: inline-flex; align-items: center; gap: 6px; }
.mem label.off { opacity: .45; }
.mem input { width: 15px; height: 15px; accent-color: var(--j-leaf); }
.hint { margin: 0; font-size: 11px; line-height: 1.55; color: var(--j-ink-4); }
.pols { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.pol {
  display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 9px 11px;
  border: 1px solid var(--j-line-soft); border-radius: 12px; background: var(--j-card-3); cursor: pointer;
}
.pol b { display: block; font-size: 12px; font-weight: 800; }
.pol span { display: block; margin-top: 2px; font-size: 10.5px; color: var(--j-ink-4); }
.pol input, .lib input, .switch input {
  appearance: none; flex: 0 0 auto; width: 40px; height: 22px; border-radius: 999px;
  background: var(--j-line-strong); position: relative; cursor: pointer; transition: background .18s ease;
}
.pol input::after, .switch input::after {
  content: ''; position: absolute; top: 2px; left: 2px; width: 18px; height: 18px; border-radius: 50%;
  background: #fff; transition: transform .18s ease;
}
.pol input:checked, .switch input:checked { background: var(--j-leaf); }
.pol input:checked::after, .switch input:checked::after { transform: translateX(18px); }
.switch {
  display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 12px;
  border: 1px solid var(--j-line-soft); border-radius: 12px; background: var(--j-card-3); cursor: pointer;
}
.switch b { display: block; font-size: 12.5px; font-weight: 800; }
.switch span { display: block; margin-top: 2px; font-size: 10.5px; color: var(--j-ink-4); }
.libs { display: flex; flex-direction: column; gap: 6px; }
.libs.off { opacity: .45; pointer-events: none; }
.libs-hd { display: flex; align-items: center; justify-content: space-between; font-size: 11.5px; color: var(--j-ink-3); }
.lib {
  display: flex; align-items: center; gap: 8px; padding: 8px 11px; border: 1px solid var(--j-line-soft);
  border-radius: 10px; background: var(--j-card-3); font-size: 12.5px; cursor: pointer;
}
.lib input { width: 15px; height: 15px; accent-color: var(--j-leaf); }
.opts { display: flex; gap: 14px; flex-wrap: wrap; margin-top: 8px; font-size: 12px; font-weight: 700; }
.opts label { display: inline-flex; align-items: center; gap: 5px; }
.opts input { width: 14px; height: 14px; accent-color: var(--j-leaf); }
.ed-foot { flex: 1 1 auto; font-size: 11px; color: var(--j-ink-3); text-align: left; }

.created { display: flex; flex-direction: column; gap: 8px; font-size: 13px; }
.created .pw { padding: 10px 12px; border-radius: 12px; background: var(--j-leaf-soft); }
.created .pw b { font-family: ui-monospace, monospace; font-size: 15px; }

.inv-form { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)) auto; gap: 10px; align-items: end; }
.inv-res { margin-top: 14px; padding: 12px; border-radius: 14px; background: var(--j-leaf-soft); border: 1px solid var(--j-leaf-line); }
.inv-res-hd { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
.inv-row { padding: 9px 10px; border-radius: 11px; background: var(--j-card); margin-bottom: 6px; }
.inv-code { display: flex; align-items: center; gap: 8px; }
.inv-code b { flex: 1 1 auto; font-family: ui-monospace, monospace; font-size: 14px; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.inv-link { display: flex; align-items: center; gap: 8px; margin-top: 6px; padding-top: 6px; border-top: 1px solid var(--j-line-soft); }
.inv-link span { flex: 1 1 auto; min-width: 0; font-family: ui-monospace, monospace; font-size: 10.5px; color: var(--j-ink-3); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.inv-list { margin-top: 16px; }
.inv-list-hd { display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; font-size: 12.5px; }
.inv-item {
  display: grid; grid-template-columns: 20px 1fr auto auto auto auto auto; align-items: center; gap: 8px;
  padding: 8px 0; border-bottom: 1px solid var(--j-line-soft); font-size: 11.5px;
}
.inv-item input { width: 14px; height: 14px; accent-color: var(--j-leaf); }
.inv-c { font-weight: 800; overflow: hidden; text-overflow: ellipsis; }
.inv-d, .inv-t { color: var(--j-ink-3); white-space: nowrap; }

@media (max-width: 1023px) {
  .thead { display: none; }
  .urow { grid-template-columns: 30px minmax(0, 1fr) auto; grid-template-areas: 'cb main st' 'cb meta meta'; row-gap: 6px; }
  .urow > .cb { grid-area: cb; align-self: start; padding-top: 2px; }
  .u-main { grid-area: main; }
  .u-exp, .u-plays, .u-act { display: none; }
  .u-st { grid-area: st; align-self: start; }
  .u-meta {
    grid-area: meta; display: flex; flex-wrap: wrap; gap: 4px 10px;
    font-size: 10px; color: var(--j-ink-4); font-variant-numeric: tabular-nums;
  }
  .search { width: 100%; }
  .toolbar-r { width: 100%; }
  .search-wrap { flex: 1 1 160px; }
  .grid2, .pols { grid-template-columns: 1fr; }
  .span2 { grid-column: auto; }
  .inv-form { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .inv-item { grid-template-columns: 20px 1fr auto auto; }
  .inv-d, .inv-t { display: none; }
}
</style>
