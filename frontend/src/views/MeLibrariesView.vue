<script setup>
/**
 * 媒体库排序：会员自助调整「我的媒体」顺序与显示/隐藏。
 * 对应旧版 /me/libraries，复用同一组接口：
 *   GET  /api/me/libraries   POST /api/me/libraries   POST /api/user/source
 * 交互：左侧手柄拖拽（指针事件，触屏/鼠标通用）+ 上下按钮，每次变更自动保存。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import * as api from '../api'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()
const router = useRouter()

const loading = ref(true)
const loadErr = ref('')
const libs = ref([])
const source = ref({ which: 1, label: '常规' })
const sources = ref([])
const switching = ref(false)
const stale = ref(false)
const listEl = ref(null)
const dragId = ref('')
const dragMoved = ref(false)

let pointerId = null
let startY = 0
let saving = false
let dirty = false

const shownCount = computed(() => libs.value.filter((x) => !x.hidden).length)
const hasMultiSource = computed(() => sources.value.length > 1)

function normalize(list) {
  return (list || []).map((x) => ({
    id: String(x.id),
    name: x.name || '未命名媒体库',
    hidden: !!x.hidden,
    allowed: x.allowed !== false
  }))
}

async function load(keepList = false) {
  if (!keepList) loading.value = true
  loadErr.value = ''
  try {
    const d = await api.fetchMyLibraries()
    if (!d || d.status !== 'success') {
      loadErr.value = (d && d.message) || '媒体库列表取不到，稍后重试'
      if (!keepList) libs.value = []
      return
    }
    const data = d.data || {}
    source.value = data.source || { which: 1, label: '常规' }
    sources.value = data.sources || []
    stale.value = !!data.stale
    libs.value = normalize(data.libs)
    if (stale.value) ui.toast('Emby 暂时连不上，显示的是上次保存的顺序', 'info', 2600)
  } catch (e) {
    loadErr.value = (e && e.message) || '加载失败，请稍后重试'
    if (!keepList) libs.value = []
  } finally {
    loading.value = false
  }
}

async function switchSource(which) {
  if (switching.value || Number(which) === Number(source.value.which)) return
  switching.value = true
  try {
    const d = await api.switchSource(which)
    if (!d || d.status !== 'success') {
      ui.toast((d && d.message) || '切换失败，稍后重试', 'error')
      return
    }
    await load()
  } catch (e) {
    ui.toast((e && e.message) || '切换失败，稍后重试', 'error')
  } finally {
    switching.value = false
  }
}

async function save() {
  if (saving) { dirty = true; return }
  saving = true
  dirty = false
  let ok = false
  try {
    const d = await api.saveMyLibraries(libs.value.map((x) => x.id), libs.value.filter((x) => x.hidden).map((x) => x.id))
    if (d && d.status === 'success') {
      ok = true
      ui.toast('已保存', 'success', 1400)
    } else {
      ui.toast((d && d.message) || '保存失败，请重试', 'error')
    }
  } catch (e) {
    ui.toast((e && e.message) || '网络异常，保存失败', 'error')
  } finally {
    saving = false
  }
  if (ok && dirty) { save(); return }
  if (!ok) await load(true)
}

function moveBy(index, dir) {
  const j = index + dir
  if (j < 0 || j >= libs.value.length) return
  const arr = libs.value.slice()
  const t = arr[index]
  arr[index] = arr[j]
  arr[j] = t
  libs.value = arr
  save()
}

function toggleHidden(item) {
  item.hidden = !item.hidden
  save()
}

/* ---------- 拖拽排序（仅左侧手柄发起，列表其余区域仍可正常滚动） ---------- */
function onGripDown(e, item) {
  if (e.button !== undefined && e.button !== 0) return
  e.preventDefault()
  pointerId = e.pointerId
  startY = e.clientY
  dragMoved.value = false
  dragId.value = item.id
  window.addEventListener('pointermove', onGripMove)
  window.addEventListener('pointerup', onGripUp)
  window.addEventListener('pointercancel', onGripUp)
}

function onGripMove(e) {
  if (!dragId.value || e.pointerId !== pointerId) return
  if (!dragMoved.value && Math.abs(e.clientY - startY) < 4) return
  dragMoved.value = true
  const y = e.clientY
  const rows = listEl.value ? Array.from(listEl.value.querySelectorAll('.lib-row')) : []
  for (const r of rows) {
    const id = r.getAttribute('data-id')
    if (id === dragId.value) continue
    const b = r.getBoundingClientRect()
    if (y >= b.top && y <= b.bottom) {
      const after = y > b.top + b.height / 2
      const from = libs.value.findIndex((x) => x.id === dragId.value)
      const overIdx = libs.value.findIndex((x) => x.id === id)
      let target = after ? overIdx + 1 : overIdx
      if (from < target) target -= 1
      if (from >= 0 && overIdx >= 0 && target !== from && target >= 0 && target < libs.value.length) {
        const arr = libs.value.slice()
        const [moved] = arr.splice(from, 1)
        arr.splice(target, 0, moved)
        libs.value = arr
      }
      break
    }
  }
}

function onGripUp(e) {
  if (e.pointerId !== pointerId && e.type !== 'pointercancel') return
  window.removeEventListener('pointermove', onGripMove)
  window.removeEventListener('pointerup', onGripUp)
  window.removeEventListener('pointercancel', onGripUp)
  const moved = dragMoved.value
  pointerId = null
  dragId.value = ''
  dragMoved.value = false
  if (moved) save()
}

function goBack() {
  router.push('/me')
}

onMounted(() => load())
onBeforeUnmount(() => {
  window.removeEventListener('pointermove', onGripMove)
  window.removeEventListener('pointerup', onGripUp)
  window.removeEventListener('pointercancel', onGripUp)
})
</script>

<template>
  <div class="lib-page">
    <header class="hero">
      <button type="button" class="hero-back" aria-label="返回个人中心" @click="goBack">
        <i class="fa-solid fa-chevron-left" aria-hidden="true" />
      </button>
      <div class="hero-eyebrow"><span class="hero-dot" /> MY LIBRARY</div>
      <h1>媒体库排序</h1>
      <p>拖动手柄或上下按钮调整顺序，松手后自动保存</p>
    </header>

    <div v-if="hasMultiSource" class="src-row">
      <span class="src-lbl"><i class="fa-solid fa-server" aria-hidden="true" /> 当前 Emby</span>
      <div class="ep-seg" role="tablist" aria-label="切换 Emby 实例">
        <button
          v-for="x in sources"
          :key="x.which"
          type="button"
          role="tab"
          :aria-selected="Number(x.which) === Number(source.which)"
          :class="{ 'is-active': Number(x.which) === Number(source.which) }"
          :disabled="switching"
          @click="switchSource(x.which)"
        >
          {{ x.label || (Number(x.which) === 2 ? '追新' : '常规') }}
        </button>
      </div>
    </div>

    <div class="bar">
      <span class="bar-tip">按你喜欢的顺序排好，客户端「我的媒体」就照这个顺序展示</span>
      <span class="bar-count ep-num">
        <template v-if="loading">—</template>
        <template v-else>显示 {{ shownCount }} / 共 {{ libs.length }}</template>
      </span>
    </div>

    <div class="ep-card list-card">
      <div v-if="loading" class="lib-loading">
        <div v-for="i in 4" :key="i" class="ep-skeleton sk-row" />
      </div>
      <div v-else-if="loadErr" class="ep-empty">
        <i class="fa-solid fa-triangle-exclamation" aria-hidden="true" />
        <span>{{ loadErr }}</span>
        <button type="button" class="ep-btn ep-btn--sm" @click="load()">重试</button>
      </div>
      <div v-else-if="!libs.length" class="ep-empty">
        <i class="fa-solid fa-box-open" aria-hidden="true" />
        <span>这一台 Emby 上还没有你可以看到的媒体库</span>
      </div>
      <div v-else ref="listEl" class="lib-list">
        <div
          v-for="(item, i) in libs"
          :key="item.id"
          class="lib-row"
          :class="{ 'is-off': item.hidden, 'is-dragging': dragId === item.id && dragMoved }"
          :data-id="item.id"
        >
          <button
            type="button"
            class="lib-grip"
            aria-label="按住拖动排序"
            title="按住拖动"
            @pointerdown="onGripDown($event, item)"
          >
            <i class="fa-solid fa-grip-vertical" aria-hidden="true" />
          </button>
          <span class="lib-idx ep-num">{{ String(i + 1).padStart(2, '0') }}</span>
          <span class="lib-name">{{ item.name }}</span>
          <span class="lib-arrows">
            <button type="button" class="lib-arrow" aria-label="上移" :disabled="i === 0" @click="moveBy(i, -1)">
              <i class="fa-solid fa-chevron-up" aria-hidden="true" />
            </button>
            <button type="button" class="lib-arrow" aria-label="下移" :disabled="i === libs.length - 1" @click="moveBy(i, 1)">
              <i class="fa-solid fa-chevron-down" aria-hidden="true" />
            </button>
          </span>
          <button
            type="button"
            class="lib-sw"
            :class="{ 'is-on': !item.hidden }"
            role="switch"
            :aria-checked="!item.hidden"
            :aria-label="(item.hidden ? '显示 ' : '隐藏 ') + item.name"
            @click="toggleHidden(item)"
          >
            <span>{{ item.hidden ? '已隐藏' : '显示中' }}</span>
            <i aria-hidden="true" />
          </button>
        </div>
      </div>
    </div>

    <p class="note">
      排序与显示/隐藏会直接保存到你的 Emby 账号，不需要管理员审核。<br />
      「已隐藏」只是不在你的「我的媒体」里展示，不影响媒体库访问权限，随时可以重新打开。<br />
      同一账号在常规 / 追新两台 Emby 的媒体库各自独立，可分别调整。
    </p>
  </div>
</template>

<style scoped>
.lib-page {
  max-width: 840px;
  margin: 0 auto;
  padding-bottom: 8px;
}

.hero {
  position: relative;
  overflow: hidden;
  padding: 22px 20px 24px;
  border-radius: 22px;
  background: linear-gradient(135deg, #293229 0%, #46624F 100%);
  color: #FBF7EE;
  box-shadow: var(--j-shadow-ink);
}
.hero-back {
  position: absolute;
  left: 14px;
  top: 16px;
  display: inline-flex;
  width: 34px;
  height: 34px;
  align-items: center;
  justify-content: center;
  border: 0;
  border-radius: 50%;
  background: rgba(255, 255, 255, .16);
  color: #FBF7EE;
  font-size: 13px;
  z-index: 2;
}
.hero-back:active { transform: scale(.94); }
.hero-eyebrow {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  margin-left: 44px;
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: .14em;
  color: rgba(255, 255, 255, .72);
}
.hero-dot { width: 6px; height: 6px; border-radius: 50%; background: #E9CC96; }
.hero h1 {
  margin: 8px 0 0;
  font-family: var(--j-serif);
  font-size: 29px;
  font-weight: 700;
  line-height: 1.12;
}
.hero p { margin-top: 8px; font-size: 13px; color: rgba(255, 255, 255, .8); }

.src-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-top: 14px;
  padding: 8px 10px 8px 14px;
  border: 1px solid var(--j-line);
  border-radius: 16px;
  background: var(--j-card-3);
}
.src-lbl { font-size: 12.5px; font-weight: 700; color: var(--j-ink); white-space: nowrap; }

.bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin: 16px 2px 0;
}
.bar-tip { font-size: 12px; line-height: 1.5; color: var(--j-ink-3); }
.bar-count {
  flex: 0 0 auto;
  padding: 5px 11px;
  border: 1px solid var(--j-line);
  border-radius: 999px;
  background: var(--j-card);
  color: var(--j-ink);
  font-size: 11.5px;
  font-weight: 700;
  white-space: nowrap;
}

.list-card { margin-top: 10px; padding: 8px; }
.lib-loading { display: flex; flex-direction: column; gap: 8px; padding: 4px; }
.sk-row { height: 54px; border-radius: 14px; }

.lib-list { display: flex; flex-direction: column; gap: 8px; }
.lib-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 10px 10px 8px;
  border: 1px solid var(--j-line);
  border-radius: 15px;
  background: var(--j-card-2);
  touch-action: pan-y;
  transition: background .15s ease, border-color .15s ease, box-shadow .15s ease;
}
.lib-row.is-off { background: var(--j-card-3); }
.lib-row.is-dragging {
  position: relative;
  z-index: 3;
  border-color: var(--j-leaf-line);
  background: var(--j-leaf-soft);
  box-shadow: 0 10px 24px rgba(24, 30, 25, .18);
}

.lib-grip {
  flex: 0 0 auto;
  display: inline-flex;
  width: 28px;
  height: 36px;
  align-items: center;
  justify-content: center;
  border: 0;
  border-radius: 9px;
  background: transparent;
  color: var(--j-ink-3);
  font-size: 14px;
  cursor: grab;
  touch-action: none;
  user-select: none;
  -webkit-user-select: none;
}
.lib-grip:active { cursor: grabbing; background: var(--j-card-3); }

.lib-idx {
  flex: 0 0 auto;
  display: inline-flex;
  width: 26px;
  height: 26px;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--j-line);
  border-radius: 9px;
  background: var(--j-card-3);
  color: var(--j-ink);
  font-size: 11px;
  font-weight: 800;
}

.lib-name {
  flex: 1 1 auto;
  min-width: 0;
  font-size: 14px;
  font-weight: 700;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.lib-row.is-off .lib-name { color: var(--j-ink-3); }

.lib-arrows { flex: 0 0 auto; display: flex; gap: 4px; }
.lib-arrow {
  display: inline-flex;
  width: 30px;
  height: 30px;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--j-line);
  border-radius: 9px;
  background: var(--j-card);
  color: var(--j-ink);
  font-size: 10.5px;
}
.lib-arrow:active { transform: scale(.94); }
.lib-arrow:disabled { opacity: .28; pointer-events: none; }

.lib-sw {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 5px 0 10px;
  border: 0;
  border-radius: 999px;
  background: var(--j-card-3);
  color: var(--j-ink-3);
  font-size: 11.5px;
  font-weight: 700;
  white-space: nowrap;
}
.lib-sw.is-on { padding: 0 10px 0 5px; background: var(--j-leaf-soft); color: var(--j-ink); }
.lib-sw i {
  position: relative;
  flex: 0 0 auto;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: var(--j-ink-3);
  transition: background .18s ease;
}
.lib-sw i::after {
  content: "";
  position: absolute;
  top: 3px;
  right: 3px;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: var(--j-card);
  transform: scale(.72);
  transition: transform .18s ease, left .18s ease, right .18s ease;
}
.lib-sw.is-on i { background: var(--j-leaf-deep); }
.lib-sw.is-on i::after { left: 3px; right: auto; transform: none; background: var(--j-card); }

.note {
  margin-top: 14px;
  text-align: center;
  font-size: 11.5px;
  line-height: 1.75;
  color: var(--j-ink-3);
}

@media (max-width: 420px) {
  .lib-sw span { display: none; }
  .lib-sw { padding: 0 5px; width: 34px; justify-content: center; }
  .lib-sw.is-on { padding: 0 5px; }
}

@media (min-width: 768px) {
  .hero { padding: 26px 28px 28px; }
  .hero h1 { font-size: 27px; }
  .hero-eyebrow { margin-left: 0; }
  .hero-back { left: 18px; top: 20px; }
  .hero-eyebrow { padding-left: 46px; }
  .lib-row { padding: 12px 14px; }
  .lib-name { font-size: 14.5px; }
  .lib-arrow { width: 32px; height: 32px; }
}
</style>
