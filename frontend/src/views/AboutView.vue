<script setup>
import { computed, ref } from 'vue'
import PageHero from '../components/PageHero.vue'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const donateOpen = ref(false)
const version = computed(() => auth.version || '1.2.0.Dev')

const heroTitle = computed(() => (auth.isAdmin ? 'EmbyPulse 映迹' : '关于与支持'))
const heroSub = computed(() => (auth.isAdmin
  ? `Version v${version.value} · 极客级 Emby 态势感知与自动化管控中心`
  : `茉莉 Emby · EmbyPulse 映迹 v${version.value}`))

const links = [
  { href: 'https://github.com/zeyu8023/emby-pulse', icon: 'fa-brands fa-github', title: 'GitHub 仓库', desc: '给项目点个 Star，关注更新动态' },
  { href: 'https://t.me/Emby_Pulse2', icon: 'fa-solid fa-bullhorn', title: '官方 TG 频道', desc: '获取最新版本资讯与公告' },
  { href: 'https://t.me/Emby_Pulse', icon: 'fa-brands fa-telegram', title: 'TG 交流群组', desc: '遇到问题？来这里交流' }
]

const features = [
  { t: '统计大盘', d: '双擎统计与趋势' },
  { t: '缺集补齐', d: '一键定位与补货' },
  { t: '求片联动', d: '请求闭环管理' },
  { t: '机器人助手', d: '通知与交互' }
]
</script>

<template>
  <div class="about">
    <PageHero :title="heroTitle" :subtitle="heroSub" />

    <section class="ep-card brand">
      <div class="logo"><img :src="'/static/img/logo-moli.gif?v=2'" alt="茉莉 Emby" /></div>
      <div class="brand-main">
        <div class="brand-t">EmbyPulse 映迹 <span class="ver">v{{ version }}</span></div>
        <p>打造极客级别的 Emby 态势感知与自动化管控中心。监控、排期、阻断，一切尽在掌握。</p>
      </div>
    </section>

    <p class="sec-t">官方入口</p>
    <div class="ep-card card">
      <a v-for="l in links" :key="l.href" class="link" :href="l.href" target="_blank" rel="noopener">
        <span class="ic"><i :class="l.icon" aria-hidden="true" /></span>
        <span class="link-main"><b>{{ l.title }}</b><small>{{ l.desc }}</small></span>
        <span class="chev">›</span>
      </a>
    </div>

    <p class="sec-t">赞赏支持</p>
    <div class="ep-card card">
      <div class="donate-row">
        <div>
          <b>赞赏支持</b>
          <p>如果 EmbyPulse 帮到了你，欢迎支持开发与维护</p>
        </div>
        <button type="button" class="donate-btn" @click="donateOpen = !donateOpen">
          <i class="fa-solid fa-mug-hot" aria-hidden="true" /> 赞赏作者
        </button>
      </div>
      <div class="donate-body" :class="{ open: donateOpen }">
        <div class="qr">
          <p>扫码支持，感谢你的认可</p>
          <img :src="'/static/img/zanshangma.png'" alt="赞赏码" />
        </div>
      </div>
    </div>

    <p class="sec-t">功能矩阵</p>
    <div class="ep-card card">
      <div class="grid">
        <div v-for="f in features" :key="f.t" class="feat">
          <b>{{ f.t }}</b>
          <small>{{ f.d }}</small>
        </div>
      </div>
    </div>

    <p class="sec-t">部署形态</p>
    <div class="ep-card card">
      <div class="tags"><span>Docker</span><span>群晖 / NAS</span><span>云服务器</span><span>本地部署</span></div>
      <p class="note">API 穿透与数据库直读双模式，适配几乎所有部署环境。</p>
    </div>

    <p class="sec-t">合作生态</p>
    <div class="ep-card card">
      <div class="tags"><span>Emby</span><span>TMDB</span><span>MoviePilot</span><span>qBittorrent</span><span>Transmission</span></div>
      <p class="note">围绕媒体生态深度联动，打通从数据到补货的完整链路。</p>
    </div>
  </div>
</template>

<style scoped>
.about { max-width: 1080px; color: var(--j-ink); }
.brand { display: flex; align-items: center; gap: 12px; margin-top: 14px; padding: 14px 16px; }
.logo { width: 56px; height: 56px; flex: 0 0 auto; border-radius: 16px; overflow: hidden; background: var(--j-card-3); }
.logo img { width: 100%; height: 100%; object-fit: cover; display: block; }
.brand-main { min-width: 0; }
.brand-t { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 17px; font-weight: 800; }
.ver { padding: 1px 7px; border-radius: 999px; background: var(--j-leaf-soft); font-size: 10px; font-weight: 700; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.brand p { margin: 5px 0 0; font-size: 12px; line-height: 1.55; color: var(--j-ink-3); }
.sec-t { margin: 16px 4px 8px; font-size: 12px; font-weight: 700; color: var(--j-ink-3); }
.card { padding: 4px 16px; }
.link { display: flex; align-items: center; gap: 10px; padding: 12px 0; color: var(--j-ink); }
.link + .link { border-top: 1px solid var(--j-line-soft); }
.ic {
  display: inline-flex; width: 34px; height: 34px; flex: 0 0 auto; align-items: center; justify-content: center;
  border-radius: 10px; background: var(--j-leaf-soft); color: var(--j-leaf-deep); font-size: 15px;
}
.link-main { flex: 1 1 auto; min-width: 0; }
.link-main b { display: block; font-size: 14px; font-weight: 700; }
.link-main small { display: block; margin-top: 1px; font-size: 11.5px; color: var(--j-ink-3); }
.chev { flex: 0 0 auto; color: var(--j-ink-3); font-size: 16px; }
.donate-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 12px 0; }
.donate-row b { display: block; font-size: 14.5px; font-weight: 700; }
.donate-row p { margin: 3px 0 0; font-size: 11.5px; color: var(--j-ink-3); }
.donate-btn {
  flex: 0 0 auto; display: inline-flex; align-items: center; gap: 5px; padding: 8px 12px; border: none; border-radius: 999px;
  background: linear-gradient(135deg, #f7d774, #eeb84a); color: var(--j-amber-deep); font-size: 12px; font-weight: 800; cursor: pointer;
  box-shadow: 0 3px 10px rgba(238, 184, 74, .26);
}
.donate-body { display: grid; grid-template-rows: 0fr; transition: grid-template-rows .4s ease; }
.donate-body.open { grid-template-rows: 1fr; }
.donate-body > * { overflow: hidden; }
.qr {
  display: flex; flex-direction: column; align-items: center; gap: 8px; margin-bottom: 12px; padding: 12px;
  border-radius: 14px; background: var(--j-card-3);
}
.qr p { margin: 0; font-size: 12px; font-weight: 700; }
.qr img { width: 168px; max-width: 100%; border-radius: 12px; display: block; }
.grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; padding: 10px 0 12px; }
.feat { padding: 10px 12px; border-radius: 14px; background: var(--j-card-3); }
.feat b { display: block; font-size: 13px; font-weight: 700; }
.feat small { display: block; margin-top: 2px; font-size: 11px; color: var(--j-ink-3); }
.tags { display: flex; flex-wrap: wrap; gap: 6px; padding: 12px 0 0; }
.tags span { padding: 3px 9px; border-radius: 999px; background: var(--j-card-3); font-size: 11px; font-weight: 600; }
.note { margin: 10px 0 12px; font-size: 11.5px; line-height: 1.6; color: var(--j-ink-3); }
@media (min-width: 768px) {
  .grid { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
}
</style>
