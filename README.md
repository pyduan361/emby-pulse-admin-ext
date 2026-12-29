# 🎬 EmbyPulse（映迹）

> **本仓库是二次开发版本（Derivative Fork）**
> 上游项目：[zeyu8023/emby-pulse](https://github.com/zeyu8023/emby-pulse)，版权归 EmbyPulse Team 所有
> 本版新增的管理增强功能见 [ADMIN_EXT.md](ADMIN_EXT.md)，许可证为 MIT + 上游附加条款（详见 [NOTICE](NOTICE)）

<div align="center">
  <img src="static/img/logo-light.png" alt="EmbyPulse Logo" width="200" />

  <h3>Emby 服务器的高级伴侣：数据洞察、全能管理与下载自动化助手</h3>

  <a href="https://t.me/Emby_Pulse">
    <img src="https://img.shields.io/badge/Telegram-加入交流群-2CA5E0?style=for-the-badge&logo=telegram" alt="Telegram Group">
  </a>
  <br/>
  <p align="center">
    <a href="https://github.com/zeyu8023/emby-pulse/wiki"><img src="https://img.shields.io/badge/Wiki%20文档-5E7380?style=for-the-badge&labelColor=3F5561" alt="Wiki 文档" /></a>
    <a href="#-亮点速览"><img src="https://img.shields.io/badge/亮点速览-5B6B8C?style=for-the-badge&labelColor=3E4C6D" alt="亮点速览" /></a>
    <a href="#-界面预览"><img src="https://img.shields.io/badge/界面预览-587D7E?style=for-the-badge&labelColor=3E5C5D" alt="界面预览" /></a>
    <a href="#-核心功能特性全览"><img src="https://img.shields.io/badge/核心功能-6B7280?style=for-the-badge&labelColor=4B5563" alt="核心功能" /></a>
    <a href="#-快速部署"><img src="https://img.shields.io/badge/快速部署-6F6AB1?style=for-the-badge&labelColor=4F4A8C" alt="快速部署" /></a>
    <a href="#️-配置说明"><img src="https://img.shields.io/badge/配置说明-5F8F6D?style=for-the-badge&labelColor=3F6B4D" alt="配置说明" /></a>
    <a href="#-常见问题-faq"><img src="https://img.shields.io/badge/常见问题-8A6B5A?style=for-the-badge&labelColor=6A4B3A" alt="常见问题" /></a>
    <a href="#-赞赏支持"><img src="https://img.shields.io/badge/赞赏支持-7A6C8E?style=for-the-badge&labelColor=5A4C6E" alt="赞赏支持" /></a>
    <a href="#-许可证与开源协议"><img src="https://img.shields.io/badge/许可证-6B7A8F?style=for-the-badge&labelColor=4B5A6F" alt="许可证" /></a>
  </p>
</div>

## 📖 项目简介

EmbyPulse（映迹）是专为 Emby 服主打造的现代化“第二控制台”。它不仅提供了极致的数据可视化大盘，还深度集成了用户管理、追剧日历、缺集自动补货、求片流转及媒体报告生成等核心运维功能。

核心革新：本系统独家支持“API 穿透”与“数据库直读”双擎路由。这意味着您无需强制挂载 Emby 的数据库文件，仅凭 API Key 即可点亮全站统计，完美适配极空间、群晖、云服务器等各种复杂部署环境。

## ⭐ 亮点速览

- 双擎数据路由：API 模式 / SQLite 模式一键切换，部署环境更自由
- 全面运维面板：播放统计、用户管理、请求系统、任务与缺集全链路
- 自动化闭环：缺集补货 + 求片流转 + 入库反馈一气呵成
- 视觉化报表：日报、周报、月报、年度总结一键生成长图
- 机器人协同：Telegram 交互、推送与实时告警

## 🖼️ 界面预览

<div align="center">
  <img src="static/img/PC/1.png" alt="Dashboard" width="48%" />
  <img src="static/img/PC/2.png" alt="Gaps" width="48%" />
  <img src="static/img/PC/3.png" alt="Requests" width="48%" />
  <img src="static/img/PC/4.png" alt="Insights" width="48%" />
  <img src="static/img/PC/5.png" alt="User Center" width="48%" />
</div>

## ✨ 核心功能特性全览

### 📊 1. 全景仪表盘（Dashboard）

- 实时监控：秒级同步当前并发播放人数、客户端类型、IP 地址及转码实时负荷。
- 资源概览：直观展示电影、剧集、单集总数，以及总播放次数、累计时长和活跃用户数。
- 趋势分析：集成 ECharts 动态图表，支持按天、周、月统计服务器播放热度变化走势。

### 🔍 2. 缺集管理（Gap Management）—— 强迫症福音

- 全库扫描：智能比对 Emby 现有剧集与 TMDB 全量数据，精准定位已上线但库内缺失的集数。
- MoviePilot 联动：一键调用 MP 搜索接口，支持根据库内已有版本自动匹配 4K / 1080P / HDR 等基因配型。
- 底层下载截胡：推送到 MP 下载整季包时，系统自动切入 qBittorrent / Transmission，物理切除非必要文件，实现“只下载缺的那几集”。
- 状态心跳同步：采用焦点唤醒机制，入库后前端数据零延迟自动核销变色。

### 📅 3. 追剧日历（TV Calendar）

- 全球排期：自动同步本周全球热播剧集更新时间。
- 红绿灯状态：🟢 已入库点击直达 Emby 播放；🔴 缺失集数点击自动复制搜索指令。

### 🎬 4. 求片系统（Request Center）

- 用户求片：支持用户提交电影、剧集、季度等求片请求，统一流转到后台处理。
- 状态追踪：支持待处理、已下载、已入库、已拒绝等完整状态链路。
- 自动联动：媒体一旦成功入库，可自动完成对应求片工单闭环。
- 机器人协同：支持通过 Telegram 等渠道触发求片反馈与处理提醒。

### 👤 5. 用户中心（User Center）

- 账号信息：集中展示用户基础资料、到期时间、备注等关键信息。
- 权限与期限管理：支持账号续期、到期控制、状态管理与生命周期维护。
- 行为回看：结合统计系统查看用户活跃度、观影偏好与使用趋势。
- 统一入口：将用户、邀请、求片、统计等能力收拢到一个面板中管理。

### 🕵️ 6. 数据洞察（Insights）

- 用户画像：分析用户习惯，解锁“深夜修仙”“带薪观影”“全平台制霸”等趣味成就勋章。
- 入驻溯源：直接读取 Emby 官方 API 注册时间，精准还原用户入驻服务器的真实天数。
- 画质审计：盘点媒体库 4K、HDR、杜比视界占比；自动筛选低画质资源（SD / 480P），方便服主进行洗版优化。

### 🎨 7. 映迹工坊（Report Generator）

- 多维报表：自动生成日报、周报、月报及年度总结。
- 网易云风格：内置黑金、赛博、极光、落日等精美视觉主题，支持一键生成长图。
- 社群互动：支持将报表长图自动推送到关联的 Telegram 频道。

### 🎟️ 8. 用户与邀请系统

- 邀请注册：支持生成带有效期的邀请链接，如 7 天、30 天、永久。
- 自助注册页：用户可通过邀请链接自助建号，无需管理员干预。
- 过期管理：支持账号自动到期锁定、批量续期及强制重置密码。

### 🤖 9. Telegram 机器人助理

- 实时推送：入库自动发送精美海报磁贴，播放 / 停止状态实时反馈。
- 防御引擎：毫秒级识别并拦截黑名单客户端，保护服务器资源。
- 便捷交互：支持 `/search` 搜片、`/stats` 数据盘点、`/check` 系统诊断。

### 🛠️ 10. 系统运维

- 任务管理：可视化管理 Emby 所有计划任务，支持手动触发与执行状态监控。
- 智能缓存：前端自定义缓存策略，兼顾响应速度与数据新鲜度。

## 🚀 快速部署

> ⚠️ **不要用 `zeyu8023/emby-stats` 官方镜像**：那是上游原版，里面没有本仓库新增的
> 管理增强功能（机器人建号 / 改密 / 安全码 / 设备管理 / 禁播）。本仓库必须**本地构建**。

### 一键部署（推荐，只要装了 Docker）

```bash
git clone https://github.com/pyduan361/emby-pulse-admin-ext.git
cd emby-pulse-admin-ext

./deploy.sh          # 第一次运行会生成 .env 并停下来等你填
vi .env              # 只需填两行：EMBY_HOST、EMBY_API_KEY
./deploy.sh          # 再跑一次：构建镜像 → 起容器 → 等到 /login 返回 200 → 打印入口
```

跑完会打印类似 `http://服务器IP:10309`，用 **Emby 管理员账号密码**登录，
再进「机器人设置」填 TG bot token 和你的 chat_id，机器人即可用。

| 命令 | 作用 |
|---|---|
| `./deploy.sh` | 首次部署 / 有代码更新后重建 |
| `./deploy.sh --update` | `git pull` + 重建镜像 |
| `./deploy.sh --no-build` | 只重启容器（改了 `.env` 时用） |
| `./deploy.sh --port=10309` | 换对外端口 |
| `./deploy.sh --logs` | 看实时日志 |

数据落在 `./data/emby_pulse.db`，配置在 `./config/`，**备份只拷这两个目录**。
升级/迁移不会动它们。

### 手动 compose（想自己控制时）

```bash
cp .env.example .env && vi .env      # 填 EMBY_HOST / EMBY_API_KEY
docker compose -f docker-compose.prod.yml up -d --build
```

端口默认 `10309`（备用 `10310`），对应容器内 `10307`；改 `.env` 里的 `APP_PORT` 即可。
`config/` 与 `data/` 必须以**可写**方式挂进去，否则建号、到期日、邀请码这些写库操作会静默失败。

更细的坑（`/emby-data` 只读问题、API 模式与 SQLite 模式怎么选、反代 WebSocket 配置）
见 [DEPLOY.md](DEPLOY.md)；本版新增功能清单见 [ADMIN_EXT.md](ADMIN_EXT.md)。

## 🧩 新版前端（Vue 3，`/ui/`）

项目自带一套 Vue 3 + Vite + Vue Router + Pinia 的新版界面，与原有 Jinja 页面并行、共用同一套后端接口与登录态：

- **访问地址**：`http://<host>:<port>/ui/`（旧版侧栏底部「新版界面」可直接进入；旧版页面全部保留，未迁移入口自动整页跳转旧页面，功能不回退）
- **已迁移页面**：登录、个人中心、媒体库排序、请求频率、工单反馈、修改密码、茉莉币流水、我的求片
- **响应式**：同一套 DOM 适配三档断点 —— 桌面（≥1024px）展开侧栏、平板（768–1023px）图标侧栏、手机（<768px）顶栏 + 底部导航栏 + 抽屉菜单；弹层在手机为底部抽屉、桌面为居中对话框
- **主题**：与旧版共用 `--j-*` 设计令牌与 `localStorage` 主题键，深浅色切换两端互通
- **源码位置**：`frontend/`；后端将 `frontend/dist` 挂载到 `/ui`（带哈希静态资源长缓存、`index.html` 不缓存、前端 history 路由直链刷新回退）

```bash
cd frontend
npm install          # 安装依赖（忽略 node_modules 入库）
npm run dev          # 本地开发：5173 端口，/api 等代理到 127.0.0.1:10307
npm run build        # 构建到 frontend/dist（Dockerfile 直接 COPY 该产物，无需镜像内装 Node）
```

后续迁移新页面：在 `frontend/src/views/` 新增视图、在 `frontend/src/router/index.js` 注册路由，并把 `frontend/src/config/nav.js` 中对应条目的 `href` 改为 `to` 即可。

## ⚙️ 配置说明

以下为部署后建议优先检查的核心配置项：

### Emby 基础配置

- `emby_host`：Emby 服务器地址，例如 `http://127.0.0.1:8096`
- `emby_api_key`：Emby 后台生成的 API Key
- `webhook_token`：Webhook 安全校验令牌，需与 Emby Webhook 地址中的 `token` 保持一致
- `emby_public_url`：对外访问 Emby 的公网地址，用于生成跳转链接

### 多 Emby 实例配置（可选）

面板支持接入追新 Emby（常规 / 追新 两台），同名用户自动合并为同一账号管理：

- `emby2_host`：追新 Emby 地址，例如 `http://192.168.1.20:8096`（也可用环境变量 `EMBY2_HOST`）
- `emby2_api_key`：追新 Emby 的 API Key（也可用环境变量 `EMBY2_API_KEY`）
- `emby2_public_url`：追新 Emby 对外访问地址（跳转播放时使用）
- `emby2_label`：追新 Emby 的显示名称，默认「追新」（旧值「第二台 Emby」会自动识别为「追新」）
- `open_reg_emby_scope`：开放注册默认创建到哪几台，`1`=仅常规 / `2`=仅追新 / `both`=常规、追新（默认 `both`）；追新未配置时 `both` 自动降为仅常规，`2` 会提示未启用而不是改落到常规

> `emby2_host` 与 `emby2_api_key` 留空即保持单台行为；两处配置（系统设置页与 `config.json`）里系统设置页保存的值优先。

### 播放统计配置

- `playback_data_mode`：播放数据模式，支持 `sqlite` 或 `api`
- `DB_PATH`：本地模式下 Playback Reporting 数据库文件路径
- `hidden_users`：需要在大盘中隐藏的用户 ID 列表

#### 🧩 两种模式如何选择（小白必看）

**API 模式（推荐：不方便挂载数据库时）**
- 适合：极空间、群晖、云服务器、容器里拿不到数据库文件的环境
- 优点：部署最省心，只要填 `EMBY_API_KEY` 即可启动
- 注意：需要安装 Emby 官方 Playback Reporting 插件（两种模式都需要）

**本地数据库模式（推荐：可挂载数据库时）**
- 适合：本地 Docker 或能挂载 Emby 数据目录的 NAS
- 优点：查询性能更高，统计更及时
- 注意：必须正确填写 `DB_PATH`，且容器内要能访问该文件

说明：
- `sqlite` 模式直接读取数据库文件，性能更高，适合本地 Docker 挂载场景
- `api` 模式通过 Emby 插件接口穿透查询，部署最轻量，适合无法挂载数据库的环境

### Telegram 配置

- `tg_bot_token`：Telegram Bot Token
- `tg_chat_id`：接收主动通知的目标聊天 ID
- `proxy_url`：Telegram 网络代理，可选

支持能力：
- 播放开始 / 停止推送
- 入库通知推送
- 报表推送
- 机器人指令交互

### 企业微信配置

- `wecom_corpid`：企业 ID
- `wecom_corpsecret`：应用 Secret
- `wecom_agentid`：应用 AgentId
- `wecom_touser`：默认推送目标，通常可填 `@all`
- `wecom_proxy_url`：企业微信 API 地址，默认 `https://qyapi.weixin.qq.com`

支持能力：
- 文本与图文通知
- 自定义菜单
- 播放与入库事件推送

### MoviePilot 配置

- `moviepilot_url`：MoviePilot 服务地址
- `moviepilot_token`：MoviePilot API Token

支持能力：
- 缺集搜索
- 一键下发下载任务
- 与缺集管理联动完成补货流程

### 下载器截胡配置

当前支持：
- qBittorrent
- Transmission

常用配置项：
- `client_type`：下载器类型
- `client_url`：下载器地址，例如 `http://127.0.0.1:8080`
- `client_user`：下载器账号
- `client_pass`：下载器密码

支持能力：
- 季包推送后自动锁定下载任务
- 根据目标集数筛出 wanted 文件
- 自动剔除非目标集文件，实现精准补集

## ❓ 常见问题 FAQ

### Q: 是否必须安装 Playback Reporting 插件？

A: 是的。无论使用本地模式还是 API 模式，Emby 都必须安装此官方插件以生成历史播放流水。

### Q: API 模式和本地模式有什么区别？

A:

- 本地模式：直接读取数据库文件，性能最高，适合能挂载目录的 Docker 环境。
- API 模式：通过 API 穿透查询，部署最简单，适合极空间、远程云服等无法直接映射文件的环境。

### Q: 为什么我的“入驻天数”显示不准确？

A: 系统默认会去请求 Emby 官方账号的真实注册时间。如果该账号是早期手动导入的，可能存在偏差；您可以前往 Emby 后台 -> 用户设置中核实。

### Q: 如何开启“缺集管理”的截胡功能？

A: 在系统设置 -> 缺集配置中填写您的 qBittorrent 或 Transmission 地址、账号及密码即可开启。

### Q: 搜索框为什么会默认填充我的管理员名字？

A: 这是浏览器的自动填充策略。本项目已在最新版本中加入了 `autocomplete="off"` 防填充伪装，建议更新至最新镜像。

## ☕ 赞赏支持

如果您觉得 EmbyPulse 好用，欢迎赞赏支持作者的持续迭代！

<div align="center">
  <img src="static/img/zanshangma.png" alt="赞赏码" width="280" />

  <sub>（扫码赞赏，请备注您的 Telegram ID）</sub>
</div>

## 🙏 鸣谢

<div align="center">
  <a href="https://newnei.apifast.top/register?aff=rPv1">
    <img src="https://img.shields.io/badge/云AI-API%20平台-6366F1?style=for-the-badge&labelColor=4F46E5" alt="云AI" />
  </a>
  <br/>
  <sub>感谢 <a href="https://newnei.apifast.top/register?aff=rPv1">云AI</a> 对本项目的赞助支持</sub>
  <br/>
  <sub>云AI 致力于为开发者提供快速、便捷的 Web API 接口调用方案，一站式集成几乎所有 AI 大模型</sub>
</div>

## 📄 许可证与开源协议

本项目基于 MIT 许可证开源，但必须遵守以下附加条款：

- 强制开源：任何基于本项目进行的二次开发、修改或衍生作品，必须保持开源，并使用同样的协议发布。
- 保留版权：修改后的作品必须在显著位置保留原项目 EmbyPulse（映迹）的版权声明及仓库链接。
- 商业禁令：严禁将本项目及其修改版进行闭源封装、捆绑销售或任何形式的非法盈利。

<div align="center">
  <sub>Designed & Developed by EmbyPulse Team</sub>
</div>
