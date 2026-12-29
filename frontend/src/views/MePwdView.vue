<script setup>
/**
 * 修改密码：先验当前密码，再写回 Emby（与旧密码/规则一致，校验全部在服务端）。
 * 接口：POST /api/user/password { old_password, new_password }
 */
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import * as api from '../api'
import { useUiStore } from '../stores/ui'

const ui = useUiStore()
const router = useRouter()

const oldPwd = ref('')
const newPwd = ref('')
const newPwd2 = ref('')
const busy = ref(false)
const message = ref('')
const isErr = ref(false)

const canSubmit = computed(() => !!oldPwd.value && !!newPwd.value && !busy.value)

function setMsg(text, bad) {
  message.value = text || ''
  isErr.value = !!bad
}

async function save() {
  if (busy.value) return
  const oldpw = oldPwd.value.trim()
  const pw1 = newPwd.value.trim()
  const pw2 = newPwd2.value.trim()
  if (!oldpw || !pw1) { setMsg('请填写当前密码和新密码', true); return }
  if (pw1 !== pw2) { setMsg('两次输入的新密码不一致', true); return }
  if (pw1 === oldpw) { setMsg('新密码不能与当前密码相同', true); return }
  busy.value = true
  setMsg('正在保存…', false)
  try {
    const d = await api.changePassword(oldpw, pw1)
    if (d && d.status === 'success') {
      setMsg(d.message || '密码已修改，下次登录请用新密码', false)
      ui.toast('密码已修改', 'success')
      oldPwd.value = ''
      newPwd.value = ''
      newPwd2.value = ''
    } else {
      setMsg((d && d.message) || '修改失败', true)
    }
  } catch (e) {
    setMsg((e && e.message) || '修改失败', true)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="pwd-page">
    <header class="hero">
      <button type="button" class="hero-back" aria-label="返回个人中心" @click="router.push('/me')">
        <i class="fa-solid fa-chevron-left" aria-hidden="true" />
      </button>
      <div class="hero-eyebrow"><span class="hero-dot" /> ACCOUNT SECURITY</div>
      <h1>修改密码</h1>
      <p>先验当前密码，再设新的强密码</p>
    </header>

    <div class="ep-card card">
      <label class="ep-label" for="pwOld">当前密码</label>
      <input id="pwOld" v-model="oldPwd" class="ep-input" type="password" placeholder="当前密码" autocomplete="current-password" :disabled="busy" />

      <label class="ep-label mt" for="pwNew">新密码</label>
      <input id="pwNew" v-model="newPwd" class="ep-input" type="password" placeholder="新密码" autocomplete="new-password" :disabled="busy" />

      <label class="ep-label mt" for="pwNew2">确认新密码</label>
      <input id="pwNew2" v-model="newPwd2" class="ep-input" type="password" placeholder="再输一次新密码" autocomplete="new-password" :disabled="busy" @keyup.enter="save" />

      <button type="button" class="ep-btn ep-btn--primary ep-btn--lg ep-btn--block mt-btn" :disabled="!canSubmit" @click="save">
        <i v-if="busy" class="fa-solid fa-spinner fa-spin" aria-hidden="true" />
        {{ busy ? '保存中…' : '保存新密码' }}
      </button>

      <p class="msg" :class="{ 'is-err': isErr, 'is-ok': !isErr && !!message && !busy }" role="status">{{ message }}</p>

      <div class="rules">
        <b>新密码要求：</b>≥8 位、不含空格、字母 / 数字 / 符号至少 2 类、不含用户名、不是常见弱密码。<br />
        改完所有 Emby 客户端与播放器都要用新密码重新登录；忘记密码可找管理员重置。
      </div>
    </div>

    <p class="note">密码同时作用于 Emby 与面板登录，改完立即生效。</p>
  </div>
</template>

<style scoped>
.pwd-page { max-width: 560px; margin: 0 auto; }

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
}
.hero-eyebrow {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding-left: 46px;
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: .14em;
  color: rgba(255, 255, 255, .72);
}
.hero-dot { width: 6px; height: 6px; border-radius: 50%; background: #E9CC96; }
.hero h1 { margin-top: 8px; font-family: var(--j-serif); font-size: 29px; font-weight: 700; line-height: 1.12; }
.hero p { margin-top: 8px; font-size: 13px; color: rgba(255, 255, 255, .8); }

.card { margin-top: 14px; padding: 18px 16px; }
.mt { margin-top: 12px; }
.mt-btn { margin-top: 18px; }

.msg {
  min-height: 20px;
  margin-top: 12px;
  text-align: center;
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.6;
  color: var(--j-ink);
}
.msg.is-err { color: var(--j-danger); }
.msg.is-ok { color: var(--j-ok); }

.rules {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 12px;
  background: var(--j-card-3);
  font-size: 12px;
  line-height: 1.75;
  color: var(--j-ink-3);
}
.rules b { color: var(--j-ink); }
.note { margin-top: 12px; text-align: center; font-size: 11.5px; color: var(--j-ink-3); }

@media (min-width: 768px) {
  .pwd-page { max-width: 640px; }
  .hero { padding: 26px 28px 28px; }
  .hero-eyebrow { padding-left: 0; }
  .hero-back { left: 18px; top: 20px; }
  .hero-eyebrow { padding-left: 46px; }
  .hero h1 { font-size: 27px; }
  .card { padding: 22px 24px; }
}
</style>
