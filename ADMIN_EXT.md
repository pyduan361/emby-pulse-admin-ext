# 管理增强版说明（EmbyPulse + Admin Ext）

在 EmbyPulse 原版基础上直接改源码，新增一套「账号 / 设备 / 禁播」的管理能力，
Telegram 机器人和网页后台两个入口共用同一套实现。

原版所有功能保持不变，本文件只记录新增与修改的部分。

---

## 零、一键部署（最快路径）

仓库自带部署脚本，新机器只需要 Docker：

```bash
git clone https://github.com/pyduan361/emby-pulse-admin-ext.git
cd emby-pulse-admin-ext
./deploy.sh          # 第一次会自动生成 .env 并停下来
vi .env              # 只填两项：EMBY_HOST、EMBY_API_KEY
./deploy.sh          # 再跑一次 → 构建镜像 → 起容器 → 等 /login 返回 200 → 打印入口
```

升级：`./deploy.sh --update`（git pull + 重建）。
只重启：`./deploy.sh --no-build`。换端口：`./deploy.sh --port=10309`。

| 文件 | 作用 |
|---|---|
| `deploy.sh` | 一站式：环境检查 → `.env` 引导 → 建 `config/`、`data/` → 构建启动 → 健康等待 |
| `docker-compose.prod.yml` | 生产 compose：从本仓库源码构建，数据落在 `./config`、`./data`，端口由 `APP_PORT` 决定 |
| `.env.example` | 环境变量模板（`EMBY_HOST` / `EMBY_API_KEY` / 端口 / 时区），`deploy.sh` 会自动复制成 `.env` |
| `docs/使用说明.md` | 线上那台服务器的完整部署与功能说明（含常见问题、数据口径） |

数据只有一处：`./data/emby_pulse.db`，备份拷它就行；`./config` 存面板设置与 `secret.key`。

> 同目录的 `docker-compose.yml` 是原版 NAS / host 模式示例（用 `zeyu8023/emby-stats` 镜像），
> 保持原样没动；本增强版一律用 `docker-compose.prod.yml`。

---

## 一、新增了什么

### 1. Telegram 机器人：从「只读」变成「可管理」

原版机器人只有 `/search`、`/stats`、`/now` 这类只读查询，一个写操作都没有 ——
开户、改密、封设备全部只能登录网页后台操作。

现在补上了 **22 条管理命令**，手机上就能完成日常运维。

### 2. 「禁用播放器」这件事真正生效

原版的风控只做一件事：数并发，超了就发个告警让人去点确认。`ban_user()` 也只是把
`IsDisabled` 设成 true —— 封的是账号，不是客户端，而且没有设备级能力。

现在给了三层，从软到硬：

| 层 | 命令 | 原理 | 特点 |
|---|---|---|---|
| 一 | `/banclient Infuse` | 后台线程每 15 秒扫 `/Sessions`，命中客户端名立刻中断播放 | 秒级生效，但属于「事后踢出」，对方会重试 |
| 二 | `/lockdev 用户 on` + `/allowdev 用户 序号` | 关掉 `EnableAllDevices`，只允许白名单里的 DeviceId | **Emby 原生能力，重装 App 生成的新 DeviceId 不在名单里，天然进不来** |
| 三 | `/noplay 用户 on` | `EnableMediaPlayback=false` | 直接剥夺播放权限，客户端连起播都做不到 |

想让他能登录看片库但不能播 → 第三层；想彻底不让连 → 第二层；只想封某个 App → 第一层。

`/why 用户名` 会直接把当前策略摊开，告诉你「他现在为什么还能播」。

### 3. 风控从「只告警」升级为「可自动处置」

新增配置 `risk_auto_action`：

| 值 | 行为 |
|---|---|
| `off` | 原版行为，只发告警 |
| `kick` | 保留最早的 N 路播放，踢掉后来居上的，并写入系统通知 |
| `ban` | 直接停用账号并中断全部播放 |

改 `config.json` 即可生效，不需要重启。

### 4. 网页后台多了一个「账号与设备」页

地址 `/admin_ext`，侧边栏「风险管控」下面。可以直接：开户、禁播/恢复、停用/恢复、
看设备列表并逐台封禁或放行、切换白名单模式、看当前播放并踢人、管理客户端封禁。

### 5. 顺手修掉的两个上游 Bug

**到期停用会清空用户策略。** 原实现向 `POST /Users/{id}/Policy` 只提交
`{"IsDisabled": true}`，而 Emby 这个接口是**覆盖式写入** —— 提交局部字段会把
`EnableAllDevices`、`EnableContentDownloading`、`MaxParentalRating` 等全部抹掉。
到期停用的用户等于被重置成默认权限。现在改为读全量 → 改一个字段 → 整份回写。

**到期检查一天只跑一次。** 原逻辑挂在 `now.hour == 9 and now.minute == 0` 上，
服务器 9 点没开机就当天不执行。现在由守护线程每 5 分钟扫一次。

### 6. 其它细节

- 命令兼容 `/new@MyBot` 这种带机器人用户名的下发形式
- 开户默认克隆管理员策略，但强制剔除 `IsAdministrator` / `IsHidden` 等危险字段
- 所有管理动作写入 `admin_audit` 表，可按时间倒序查
- 网页端所有 `/api/ext/*` 接口沿用项目原有的 session 登录态

---

## 二、机器人命令表

| 命令 | 说明 |
|---|---|
| `/new 用户名 [天数] [密码]` | 一键开户，不填密码自动生成，不填天数则长期有效 |
| `/reset 用户名 [新密码]` | 重置密码，不填则随机生成 |
| `/renew 用户名 天数` | 在原到期日上叠加，若因到期被停用会自动解停 |
| `/expire 用户名 2026-12-31` | 指定到期日；`/expire 用户名 clear` 清除 |
| `/users [关键词]` | 账号总览（到期 / 停用 / VIP / 并发） |
| `/user 用户名` | 单账号详情（策略、设备数、是否管理员） |
| `/del 用户名 confirm` | 删除账号，必须带 confirm |
| `/ban 用户名` / `/unban 用户名` | 停用 / 恢复账号（保留数据） |
| `/cap 用户名 数字` | 并发上限 |
| `/vip 用户名 on\|off` | VIP 标记 |
| `/invite 天数 [数量]` | 生成邀请码 |
| `/devices 用户名` | 设备列表，标注是否在白名单 |
| `/bandev 用户名 序号` | 封禁单台设备（移出白名单 + 踢下线） |
| `/allowdev 用户名 序号` | 放行单台设备 |
| `/lockdev 用户名 on\|off` | 白名单模式开关，`on` 会清空名单 |
| `/noplay 用户名 on\|off` | 开关播放权限 |
| `/banclient 客户端名` | 按播放器名封禁并立即踢出 |
| `/unbanclient 客户端名` | 解封客户端 |
| `/clients` | 已封客户端列表 |
| `/sessions` | 当前播放会话（用户 / 设备 / 客户端 / 片名） |
| `/kick 序号` | 踢掉某一路播放 |
| `/why 用户名` | 诊断「为什么他还能播」 |
| `/testchan` | 逐个试发到「通知频道」，回显 Telegram 原始报错（`/chan` 同义） |
| `/adminhelp` | 管理命令速查 |

> 管理命令只在 `tg_chat_id` 白名单内的聊天里生效。**白名单为空时命令全部拒绝执行** ——
> 原版在这种情况下会对所有人开放，这个洞一并堵上了。

---

## 三、网页入口

`/admin_ext` —— 需要登录后台。

功能：概览卡片、正在播放（一键踢出）、账号列表（开户 / 禁播 / 停用）、
设备弹窗（逐台封禁或放行、切白名单）、客户端封禁管理。

---

## 四、REST 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/ext/overview` | 账号数 / 播放数 / 封禁数 / 自动处置策略 |
| GET | `/api/ext/users?kw=` | 账号列表 |
| POST | `/api/ext/user/new` | 开户 |
| POST | `/api/ext/user/reset` | 重置密码 |
| POST | `/api/ext/user/renew` | 续期 |
| POST | `/api/ext/user/expire` | 设置到期日 |
| POST | `/api/ext/user/disable` | 启用 / 停用 |
| POST | `/api/ext/user/concurrent` | 并发上限 |
| DELETE | `/api/ext/user/{user}` | 删除账号 |
| GET | `/api/ext/devices/{user}` | 设备列表与白名单状态 |
| POST | `/api/ext/device/ban` | 封禁设备 |
| POST | `/api/ext/device/allow` | 放行设备 |
| POST | `/api/ext/device/lock` | 切换白名单模式 |
| POST | `/api/ext/playback` | 开关播放权限 |
| GET | `/api/ext/sessions` | 会话列表 |
| POST | `/api/ext/kick` | 踢出会话 |
| GET | `/api/ext/clients` | 已封客户端 |
| POST | `/api/ext/clients/ban` | 封禁客户端 |
| DELETE | `/api/ext/clients/{name}` | 解封客户端 |
| GET | `/api/ext/why/{user}` | 诊断 |
| POST | `/api/ext/invites` | 生成邀请码 |
| GET | `/api/ext/audit?limit=50` | 操作审计 |

返回统一为 `{"status": "success", "data": ...}` 或 `{"status": "error", "message": "..."}`。

---

## 五、改动清单

新增文件：

```
app/services/admin_ops.py     管理操作层（Emby 用户/设备/权限/封禁/诊断）
app/services/bot_admin.py     Telegram 命令解析与渲染
app/routers/admin_ext.py      管理增强 REST 接口
templates/admin_ext.html      账号与设备页面
ADMIN_EXT.md                  本文件
```

修改文件：

```
app/services/bot_service.py   挂载管理命令 + 修复到期停用策略被清空
app/services/risk_service.py  新增 auto_enforce，支持 kick / ban 自动处置
app/core/config.py            新增 risk_auto_action、default_max_concurrent
app/core/database.py          新增 blocked_clients、admin_audit 表
app/main.py                   注册路由、启动守护线程、启动横幅
app/routers/views.py          新增 /admin_ext 页面路由
templates/layout.html         侧边栏与移动端菜单加入口
```

---

## 六、新增配置项

写在 `config.json`（面板的配置文件）里，缺省值如下：

```json
{
  "risk_auto_action": "off",
  "default_max_concurrent": 2,
  "notify_channels": "[{\"chat_id\":\"-1001234567890\",\"name\":\"入库通知\",\"enabled\":true,\"notify_types\":[\"movie\",\"series\",\"episode\"]}]",
  "library_notify_channels": "[\"tg_bot\",\"tg_channel\"]"
}
```

`risk_auto_action` 可选 `off` / `kick` / `ban`。

- **`notify_channels`**：频道列表，JSON 数组字符串。每项
  `chat_id`（`-100...`）、`name`（备注）、`enabled`（布尔）、`notify_types`
  （`movie` / `series` / `episode`，空数组 = 全收）。在「机器人设置 → 频道列表」里可视化维护，一般不用手改。
- **`library_notify_channels`**：入库通知投递到哪些渠道，JSON 数组字符串，取值
  `tg_bot`（管理员私聊）/ `tg_channel`（上面那些频道）/ `wecom`（企业微信）。
  缺省 `["tg_bot"]`，与升级前行为一致。
- **`channel_bot_token`**：发频道时用的 bot token。留空 = 用 `tg_bot_token`。
  用途：Telegram 要求发件 bot 必须是频道成员，主 bot 不方便加进频道时，
  可填一个「已在频道里」的 bot 的 token 代发，其余通知不受影响。
- **`library_scan_enable`** / **`library_scan_interval`** / **`library_scan_limit`** /
  **`library_push_delay`**：库扫描兜底。定时查 Emby `DateCreated` 倒序条目，与
  `library_seen` 表比对后推送。首次运行只建基线不发消息；
  `library_scan_limit` 默认 `0` = **不限，新增多少推多少**（填正数才限量）；
  `library_push_delay` 默认 3 秒，连发多条时逐条间隔，撞 429 会按 `retry_after` 自动重试。
  扫描是**条目级**的：拉 Movie + Episode，按 `DateCreated` 倒序逐条比对，
  所以一部在播剧新增一集（`Series.DateCreated` 不会变）也能被发现。
  除了「新条目」，已记过的条目若 **Size 变化（>5MB 且 >1%）** 或 **Path 变化**，
  会按「资源已更新」推送 —— 换片源、洗版、补档都能看见。
  拉取窗口为最近 5000 条；库很大时不会全量翻页拖慢循环。

配套新增表 `library_seen(item_id PRIMARY KEY, item_type, name, date_created, source, seen_at,
size, path, series_id, series_name, season, episode)`，webhook 与扫描共用它做去重，
`size` / `path` 是「换源检测」的指纹。另有 `library_scan_state(k, v)` 记录一次性
基线是否做完（`ep_bootstrap=done`），避免每次重启都重扫基线。
首次切到条目级口径时只补推最近 15 分钟，更早的只记账，防止整库刷屏。

两个键都可以在网页「机器人设置」里改；接口对 `null` 是"不覆盖"语义，
所以老版本页面保存时不会把已配好的频道清空。

---

## 七、已知限制

- **`/banclient` 是反应式的**：靠每 15 秒轮询踢人，最长 15 秒延迟，对方看到的是
  「播放被中断」而不是「连不上」。要连接层就拒绝，得在反代按 UA 拦。
- **设备白名单依赖 Emby 版本**：`EnableAllDevices` / `EnabledDevices` 在 4.7+ 稳定存在。
  如果你的版本没有这两个字段，`/lockdev` 会返回成功但实际不生效 —— 用 `/why` 复查。
- **设备列表来自 `/Devices`**：只反映曾经登录过的设备，从没登录过的新设备不会出现。
- **只在假 Emby 上验证过逻辑**：`admin_ops` 与 `bot_admin` 跑了 25 项断言（开户、封设备、
  禁播、诊断、续期、删号、客户端封禁、审计），但真实 Emby 的字段差异需要你第一次
  跑 `/why` 和 `/devices` 时确认。

---

## 八、安全加固（对外多用户部署）

面板是「一个人管、多个人用」，所以顺手补了三处对外服务的薄弱点：

| 项 | 改动 | 为什么 |
|---|---|---|
| 会话密钥 | `SECRET_KEY` 不再有硬编码默认值，改为 环境变量 → `config/secret.key` → 随机生成落盘 | 旧默认值 `embypulse_secret_key_2026` 写在公开源码里，任何用户可据此伪造管理员 Cookie |
| 登录限流 | 新增 `app/core/guard.py`，后台 `/api/login` 与门户 `/api/requests/auth` 共用 | 公网入口可被暴力破解；按「IP+账号」计数，避免反代下误伤全站 |
| 鉴权纵深 | `admin_ext._guard()` 除校验登录态，还校验 `is_admin` | 普通用户的 `req_user` 会话与后台 `user` 会话虽已隔离，但不该只依赖这一层 |

Cookie 额外加了 `same_site=lax`，并把 `Secure` 属性做成 `COOKIE_SECURE` 开关
（默认关，因为 10308 门户常走明文 http，开了会导致用户登录不上）。

部署要点见 [DEPLOY.md](DEPLOY.md) 第 8 节。
