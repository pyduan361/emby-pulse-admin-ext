<script setup>
/**
 * 茉莉币引擎与经济学（管理端）：全局参数、商城货架、用户资产与流水。
 * 接口：/api/points/config · users · logs · batch_update
 */
import { computed, onMounted, reactive, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import ModalSheet from '../components/ModalSheet.vue'
import { useUiStore } from '../stores/ui'
import { batchUpdatePoints, fetchPointLogs, fetchPointsConfig, fetchPointsUsers, savePointsConfig } from '../api/admin'

const ui = useUiStore()

const cfg = reactive({
  checkin_min: 10,
  checkin_max: 30,
  req_cost: 50,
  enable_req_cost: false
})
const storeItems = ref([])
const saving = ref(false)
const loading = ref(true)

const users = ref([])
const keyword = ref('')
const checked = ref([])

const storeOpen = ref(false)
const batchOpen = ref(false)
const batch = reactive({ amount: 100, reason: '', ids: [] })
const batchBusy = ref(false)

const logsOpen = ref(false)
const logsTitle = ref('资产明细')
const logsLoading = ref(false)
const logs = ref([])

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  if (!kw) return users.value
  return users.value.filter((u) => String(u.name || '').toLowerCase().includes(kw))
})
const allChecked = computed(() => filtered.value.length > 0 && filtered.value.every((u) => checked.value.includes(String(u.id))))

async function loadConfig() {
  try {
    const d = await fetchPointsConfig()
    cfg.checkin_min = d.checkin_min || 10
    cfg.checkin_max = d.checkin_max || 30
    cfg.req_cost = d.req_cost || 50
    cfg.enable_req_cost = d.enable_req_cost === '1'
    let items = []
    try { items = JSON.parse(d.store_items || '[]') } catch (e) { items = [] }
    /* 旧数据里的 manual 已取消，统一按自动发码展示 */
    storeItems.value = (Array.isArray(items) ? items : []).map((x) => (x && x.type !== 'renew' ? { ...x, type: 'invite' } : x))
  } catch (e) {
    /* 读取失败保留默认值 */
  }
}

async function loadUsers() {
  try {
    users.value = await fetchPointsUsers()
  } catch (e) {
    ui.toast('用户资产读取失败', 'error')
  }
}

async function init() {
  loading.value = true
  await Promise.all([loadConfig(), loadUsers()])
  loading.value = false
}

async function saveConfig() {
  if (saving.value) return false
  saving.value = true
  try {
    const d = await savePointsConfig({
      checkin_min: cfg.checkin_min,
      checkin_max: cfg.checkin_max,
      req_cost: cfg.req_cost,
      enable_req_cost: cfg.enable_req_cost ? '1' : '0',
      store_items: storeItems.value
    })
    if (!(d && d.status === 'success')) throw new Error((d && d.message) || '保存失败')
    ui.toast(d.message || '已保存', 'success')
    await loadConfig()
    return true
  } catch (e) {
    ui.toast((e && e.message) || '保存失败', 'error')
    return false
  } finally {
    saving.value = false
  }
}

async function saveStore() {
  if (await saveConfig()) storeOpen.value = false
}

function addStoreItem() {
  storeItems.value.push({
    id: 'item_' + Date.now(),
    type: 'renew',
    name: '新建商品',
    cost: 500,
    val: 30,
    desc: '在这里写描述...',
    icon: 'fa-battery-half',
    color: 'text-emerald-500'
  })
}

function removeStoreItem(idx) {
  storeItems.value.splice(idx, 1)
}

function setItemType(item, v) {
  item.type = v
  item.icon = v === 'renew' ? 'fa-battery-half' : 'fa-ticket'
  item.color = v === 'renew' ? 'text-emerald-500' : 'text-amber-500'
}

function toggleAll(e) {
  const on = e.target.checked
  const ids = new Set(checked.value)
  filtered.value.forEach((u) => {
    if (on) ids.add(String(u.id))
    else ids.delete(String(u.id))
  })
  checked.value = Array.from(ids)
}

function toggleOne(uid) {
  const id = String(uid)
  const i = checked.value.indexOf(id)
  if (i >= 0) checked.value.splice(i, 1)
  else checked.value.push(id)
}

function openBatchModal() {
  if (!checked.value.length) { ui.toast('请先在表格勾选要操作的用户', 'error'); return }
  batch.ids = checked.value.slice()
  batch.amount = 100
  batch.reason = ''
  batchOpen.value = true
}

function openSingleBatch(u) {
  batch.ids = [String(u.id)]
  batch.amount = 100
  batch.reason = '手动调控'
  batchOpen.value = true
}

async function submitBatch() {
  if (batchBusy.value) return
  const amt = parseInt(batch.amount, 10)
  if (!amt) { ui.toast('数额不能为 0', 'error'); return }
  batchBusy.value = true
  try {
    const d = await batchUpdatePoints({ user_ids: batch.ids, amount: amt, reason: batch.reason || '大盘调控' })
    if (!(d && d.status === 'success')) throw new Error((d && d.message) || '操作失败')
    ui.toast(d.message || '已执行', 'success')
    batchOpen.value = false
    checked.value = []
    await loadUsers()
  } catch (e) {
    ui.toast((e && e.message) || '操作失败', 'error')
  } finally {
    batchBusy.value = false
  }
}

async function openLogs(u) {
  const isAll = !u
  logsTitle.value = isAll ? '全站全局资产流水' : `${u.name} 的资产流水明细`
  logs.value = []
  logsOpen.value = true
  logsLoading.value = true
  try {
    logs.value = await fetchPointLogs(isAll ? '' : u.id)
  } catch (e) {
    ui.toast('流水读取失败', 'error')
  } finally {
    logsLoading.value = false
  }
}

function shortTime(s) {
  return String(s || '').slice(5, 16).replace('T', ' ')
}

onMounted(init)
</script>

<template>
  <div class="pt">
    <PageHero
      title="茉莉币引擎与经济学"
      eyebrow="POINTS"
      subtitle="全局参数调控与用户资产总览"
    >
      <template #actions>
        <button type="button" class="hero-btn solid" :disabled="saving" @click="saveConfig">
          <i class="fa-solid" :class="saving ? 'fa-spinner fa-spin' : 'fa-floppy-disk'" aria-hidden="true" />
          {{ saving ? '保存中…' : '保存全局配置' }}
        </button>
      </template>
    </PageHero>

    <div class="cfg">
      <section class="ep-card box">
        <h3><i class="fa-solid fa-calendar-check" aria-hidden="true" /> 每日签到盲盒</h3>
        <div class="grid2">
          <div class="field">
            <label class="ep-label">保底茉莉币</label>
            <input v-model="cfg.checkin_min" class="ep-input" type="number" />
          </div>
          <div class="field">
            <label class="ep-label">暴击上限</label>
            <input v-model="cfg.checkin_max" class="ep-input" type="number" />
          </div>
        </div>
      </section>

      <section class="ep-card box">
        <h3>
          <span><i class="fa-solid fa-film" aria-hidden="true" /> 求片防刷门槛</span>
          <button
            type="button"
            class="sw"
            :class="{ on: cfg.enable_req_cost }"
            role="switch"
            :aria-checked="cfg.enable_req_cost"
            aria-label="启用求片消耗茉莉币"
            @click="cfg.enable_req_cost = !cfg.enable_req_cost"
          >
            <span />
          </button>
        </h3>
        <div class="field">
          <label class="ep-label">单次消耗茉莉币</label>
          <input v-model="cfg.req_cost" class="ep-input" type="number" />
        </div>
      </section>

      <button type="button" class="ep-card box store-entry" @click="storeOpen = true">
        <span class="se-icon"><i class="fa-solid fa-store" aria-hidden="true" /></span>
        <span class="se-t">
          <b>商城货架管理</b>
          <em>新增修改商品 <i class="fa-solid fa-arrow-right" aria-hidden="true" /></em>
        </span>
      </button>
    </div>

    <section class="ep-card users">
      <div class="users-bar">
        <h3><i class="fa-solid fa-users" aria-hidden="true" /> 全站用户资产大盘</h3>
        <div class="tools">
          <input v-model="keyword" class="ep-input sm" placeholder="搜索用户…" />
          <button type="button" class="ep-btn ep-btn--sm" @click="openBatchModal">
            <i class="fa-solid fa-money-bill-transfer" aria-hidden="true" /> 批量调控
          </button>
          <button type="button" class="ep-btn ep-btn--sm" @click="openLogs(null)">
            <i class="fa-solid fa-file-invoice-dollar" aria-hidden="true" /> 全局流水明细
          </button>
        </div>
      </div>

      <div v-if="loading" class="pad ep-skeleton sk" />
      <div v-else-if="!filtered.length" class="ep-empty">
        <i class="fa-solid fa-user-slash" aria-hidden="true" />
        <span>暂无数据</span>
      </div>
      <div v-else class="ep-table-wrap">
        <table class="ep-table">
          <thead>
            <tr>
              <th class="chk"><input type="checkbox" :checked="allChecked" aria-label="全选" @change="toggleAll" /></th>
              <th>用户信息</th>
              <th>资产 (茉莉币)</th>
              <th class="hide-sm">最近活跃</th>
              <th class="r">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="u in filtered" :key="u.id">
              <td class="chk"><input type="checkbox" :checked="checked.includes(String(u.id))" @change="toggleOne(u.id)" /></td>
              <td class="u-name">{{ u.name }}</td>
              <td><span class="coin ep-num"><i class="fa-solid fa-coins" aria-hidden="true" /> {{ u.points }}</span></td>
              <td class="hide-sm ep-num muted">{{ String(u.last_active || '').slice(0, 16).replace('T', ' ') }}</td>
              <td class="r">
                <div class="u-act">
                  <button type="button" class="ic" title="查看流水账单" aria-label="查看流水账单" @click="openLogs(u)">
                    <i class="fa-solid fa-list-ul" aria-hidden="true" />
                  </button>
                  <button type="button" class="ic" title="发钱 / 扣款" aria-label="发钱或扣款" @click="openSingleBatch(u)">
                    <i class="fa-solid fa-pen" aria-hidden="true" />
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 商城货架 -->
    <ModalSheet v-model="storeOpen" title="商品货架配置" size="lg">
      <div class="store-list">
        <div v-if="!storeItems.length" class="store-empty">
          货架空空如也，点击下方「新增」添加商品
        </div>
        <div v-for="(item, idx) in storeItems" :key="item.id || idx" class="store-item">
          <button type="button" class="si-del" aria-label="删除商品" @click="removeStoreItem(idx)">
            <i class="fa-solid fa-trash" aria-hidden="true" />
          </button>
          <div class="grid2">
            <div class="field">
              <label class="ep-label">商品名称</label>
              <input v-model="item.name" class="ep-input" type="text" />
            </div>
            <div class="field">
              <label class="ep-label">发货机制类型</label>
              <select class="ep-input" :value="item.type === 'renew' ? 'renew' : 'invite'" @change="setItemType(item, $event.target.value)">
                <option value="renew">系统自动发货（账号延期）</option>
                <option value="invite">系统自动发货（邀请码）</option>
              </select>
            </div>
          </div>
          <div class="grid2">
            <div class="field">
              <label class="ep-label">定价（扣除茉莉币）</label>
              <input v-model.number="item.cost" class="ep-input ep-num" type="number" min="0" />
            </div>
            <div class="field">
              <label class="ep-label">{{ item.type === 'renew' ? '增加账号寿命（天）' : '邀请码有效时长（天）' }}</label>
              <input v-model.number="item.val" class="ep-input ep-num" type="number" min="1" />
            </div>
          </div>
          <div class="field">
            <label class="ep-label">前端副标题描述</label>
            <input v-model="item.desc" class="ep-input" type="text" placeholder="向用户展示的话…" />
          </div>
        </div>
        <button type="button" class="add-item" @click="addStoreItem">
          <i class="fa-solid fa-plus" aria-hidden="true" /> 新增商品
        </button>
      </div>
      <template #footer>
        <button type="button" class="ep-btn ep-btn--block" @click="storeOpen = false">取消</button>
        <button type="button" class="ep-btn ep-btn--primary ep-btn--block" :disabled="saving" @click="saveStore">
          确认保存货架配置
        </button>
      </template>
    </ModalSheet>

    <!-- 发放 / 扣除 -->
    <ModalSheet v-model="batchOpen" title="发放 / 扣除资产" size="sm">
      <div class="bm">
        <div class="field">
          <label class="ep-label">数额（+ 增 - 减）</label>
          <input v-model="batch.amount" class="ep-input amt ep-num" type="number" />
        </div>
        <div class="field">
          <label class="ep-label">变更理由（将记入用户流水账单）</label>
          <input v-model="batch.reason" class="ep-input" type="text" placeholder="例如：节日福利" />
        </div>
        <p class="bm-tip">本次操作将作用于 {{ batch.ids.length }} 位用户</p>
      </div>
      <template #footer>
        <button type="button" class="ep-btn ep-btn--block" @click="batchOpen = false">取消</button>
        <button type="button" class="ep-btn ep-btn--primary ep-btn--block" :disabled="batchBusy" @click="submitBatch">
          {{ batchBusy ? '执行中…' : '确认执行' }}
        </button>
      </template>
    </ModalSheet>

    <!-- 流水明细 -->
    <ModalSheet v-model="logsOpen" :title="logsTitle" size="md">
      <div v-if="logsLoading" class="logs-loading">
        <i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true" />
      </div>
      <div v-else-if="!logs.length" class="ep-empty">
        <i class="fa-solid fa-receipt" aria-hidden="true" />
        <span>暂无资金流水</span>
      </div>
      <div v-else class="ep-table-wrap">
        <table class="ep-table logs-tb">
          <thead>
            <tr>
              <th>发生时间</th>
              <th>操作方 / 交易事由</th>
              <th class="r">变动额</th>
              <th class="r">结算余额</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(l, i) in logs" :key="i">
              <td class="ep-num muted sm">{{ shortTime(l.created_at) }}</td>
              <td class="sm">
                <span v-if="logsTitle.includes('全站')" class="who">[{{ l.username }}]</span>{{ l.action }}
              </td>
              <td class="r ep-num">
                <span class="delta" :class="l.amount > 0 ? 'pos' : 'neg'">{{ l.amount > 0 ? '+' : '' }}{{ l.amount }}</span>
              </td>
              <td class="r ep-num muted">{{ l.balance }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </ModalSheet>
  </div>
</template>

<style scoped>
.pt { max-width: 1180px; color: var(--j-ink); }
.hero-btn {
  display: inline-flex; align-items: center; gap: 6px; height: 34px; padding: 0 16px;
  border: 1px solid rgba(255, 255, 255, .28); border-radius: 999px; background: rgba(255, 255, 255, .14);
  color: #FBF7EE; font-size: 12.5px; font-weight: 700;
}
.hero-btn:hover { background: rgba(255, 255, 255, .24); }
.hero-btn.solid { background: rgba(255, 255, 255, .92); color: #1E241F; border-color: transparent; }
.hero-btn[disabled] { opacity: .6; }

.cfg { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-bottom: 12px; align-items: stretch; }
.box { padding: 16px; display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.box h3 { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 14px; font-weight: 800; }
.box h3 > span { display: inline-flex; align-items: center; gap: 7px; }
.box h3 i { color: var(--j-leaf-deep); font-size: 12px; }
.field .ep-input { width: 100%; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }

.sw {
  position: relative; width: 44px; height: 24px; flex: 0 0 auto; border: 0; padding: 0;
  border-radius: 999px; background: var(--j-line-strong, #d5d9d2); transition: background .22s ease;
}
.sw span {
  position: absolute; left: 2px; top: 2px; width: 20px; height: 20px; border-radius: 50%;
  background: #fff; box-shadow: 0 2px 4px rgba(0, 0, 0, .2); transition: transform .22s ease;
}
.sw.on { background: #34C759; }
.sw.on span { transform: translateX(20px); }

.store-entry { flex-direction: row; align-items: center; justify-content: flex-start; gap: 14px; text-align: left; cursor: pointer; }
.store-entry:hover { border-color: var(--j-leaf-line); }
.se-icon {
  width: 44px; height: 44px; border-radius: 14px; background: var(--j-leaf-soft); color: var(--j-leaf-deep);
  display: inline-flex; align-items: center; justify-content: center; font-size: 16px;
}
.se-t { display: flex; flex-direction: column; gap: 2px; }
.se-t b { font-size: 15px; font-weight: 800; }
.se-t em { font-style: normal; font-size: 11.5px; font-weight: 700; color: var(--j-ink-4); }

.users { padding: 0; overflow: hidden; }
.users-bar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 14px 16px; border-bottom: 1px solid var(--j-line-soft); }
.users-bar h3 { display: inline-flex; align-items: center; gap: 7px; font-size: 14px; font-weight: 800; }
.users-bar h3 i { color: var(--j-leaf-deep); font-size: 12px; }
.tools { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.ep-input.sm { height: 34px; padding: 0 10px; font-size: 12px; width: 180px; }
.pad { margin: 14px 16px; }

.chk { width: 40px; text-align: center; }
.chk input { width: 16px; height: 16px; accent-color: var(--j-leaf-deep); }
.u-name { font-weight: 700; }
.coin {
  display: inline-flex; align-items: center; gap: 5px; padding: 3px 9px; border-radius: 8px;
  background: var(--j-warn-soft); color: var(--j-warn); font-size: 12.5px; font-weight: 800;
}
.muted { color: var(--j-ink-3); }
.u-act { display: inline-flex; align-items: center; justify-content: flex-end; gap: 6px; }
.ic {
  width: 30px; height: 30px; border: 1px solid var(--j-line); border-radius: 999px;
  background: var(--j-card-2); color: var(--j-ink-3); font-size: 11px;
}
.ic:hover { color: var(--j-leaf-deep); border-color: var(--j-leaf-line); }
.r { text-align: right; }

.store-list { display: flex; flex-direction: column; gap: 12px; }
.store-empty {
  padding: 34px 16px; text-align: center; font-size: 12px; font-weight: 700; color: var(--j-ink-4);
  border: 1px dashed var(--j-line-strong, #cfd5cd); border-radius: 16px;
}
.store-item { position: relative; display: flex; flex-direction: column; gap: 10px; padding: 14px; border: 1px solid var(--j-line); border-radius: 16px; background: var(--j-card-2); }
.si-del {
  position: absolute; top: 10px; right: 10px; width: 28px; height: 28px; border: 0; border-radius: 999px;
  background: var(--j-danger-soft, #fdf0f0); color: var(--j-danger); font-size: 11px;
}
.add-item {
  height: 40px; border: 1px dashed var(--j-line-strong, #cfd5cd); border-radius: 12px;
  background: transparent; color: var(--j-leaf-deep); font-size: 12.5px; font-weight: 800;
}
.add-item:hover { background: var(--j-leaf-soft); }

.bm { display: flex; flex-direction: column; gap: 12px; }
.ep-input.amt { height: 48px; text-align: center; font-size: 20px; font-weight: 800; }
.bm-tip { font-size: 11.5px; color: var(--j-ink-4); }

.logs-loading { padding: 44px 0; text-align: center; color: var(--j-leaf-deep); font-size: 20px; }
.logs-tb .sm { font-size: 11.5px; }
.logs-tb .who { margin-right: 4px; color: var(--j-leaf-deep); font-weight: 700; }
.delta { display: inline-block; padding: 1px 8px; border-radius: 6px; font-weight: 800; }
.delta.pos { color: #16a34a; background: rgba(22, 163, 74, .1); }
.delta.neg { color: var(--j-danger); background: var(--j-danger-soft, #fdf0f0); }

@media (max-width: 900px) {
  .cfg { grid-template-columns: 1fr; }
}
@media (max-width: 640px) {
  .hide-sm { display: none; }
  .ep-input.sm { width: 100%; flex: 1 1 140px; }
  .grid2 { grid-template-columns: 1fr; }
}
</style>
