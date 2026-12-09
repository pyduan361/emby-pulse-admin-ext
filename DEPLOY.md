# 部署手册（源码版）

本仓库是 [EmbyPulse](https://github.com/zeyu8023/emby-pulse) 的二次开发版，**必须自己构建镜像**——
官方镜像 `zeyu8023/emby-stats` 里没有本仓库新增的管理增强功能。

- 仓库：https://github.com/pyduan361/emby-pulse-admin-ext
- 新增功能清单：见 [ADMIN_EXT.md](ADMIN_EXT.md)

---

## 0. 和官方镜像版的三个差别

| 项 | 官方 compose | 本仓库 | 说明 |
|---|---|---|---|
| 镜像 | 拉 `zeyu8023/emby-stats` | 本地 `build` | 否则没有新功能 |
| `/emby-data` | `:ro` 只读 | **`:rw` 必须可写** | 见下方「坑一」 |
| `/app/config` | 未挂载 | **必须挂出来** | 见下方「坑二」 |

### 坑一：`/emby-data` 必须可写

EmbyPulse 的 `users_meta`、`invitations`、`media_requests`、`tv_calendar_cache` 等表，全部建在
`playback_reporting.db` 这同一个 SQLite 文件里（`app/core/database.py` 的 `init_db()`）。

官方 compose 把目录挂成 `:ro`，启动时 `CREATE TABLE` 会静默失败，表现是：

- 能登录、能看统计（只读查询正常）
- **建号报错 / 到期日存不住 / 邀请码生成后消失 / 求片提交后列表为空**

所以这里必须改成 `:rw`。写法上有两个选择：

```yaml
# 方案 A：整个目录读写（简单，推荐）
- /volume1/docker/emby/data:/emby-data:rw

# 方案 B：只放开那一个文件（更保守，但 SQLite 会生成 -wal/-shm 需要同目录可写，不推荐）
```

> 注意：写入的是 **Emby 播放统计插件自己的库**。升级/重装 Playback Reporting 插件时如果选择重置，
> 面板的用户元数据（到期日、并发上限、备注）会一起没掉。部署前先备份这个文件。

### 坑二：`/app/config` 不挂载就会丢配置

配置存在容器的 `/app/config/config.json`（`app/core/config.py` 的 `CONFIG_DIR`）。
官方 compose 没挂这个目录，`docker compose down` 重建容器后，Emby API Key、TG Token、TMDB Key 全部清零。

---

## 1. 前置条件

- 一台能跑 Docker 的机器（NAS / Linux / 小主机均可）
- Docker Compose v2（`docker compose version` 有输出）
- **Emby 已安装 Playback Reporting 插件**——面板所有数据都从这个插件的库里读，没装则面板全空
- 约 1GB 空闲磁盘（镜像 ~300MB + 构建缓存）

确认一下两件事：

```bash
docker compose version
ls -l /volume1/docker/emby/data/playback_reporting.db   # 换成你真实的 Emby 数据路径
```

第二条如果提示文件不存在，先在 Emby 后台 → 插件 → 安装 Playback Reporting，播一次视频让库生成。

---

## 2. 拉源码

```bash
cd /opt
git clone https://github.com/pyduan361/emby-pulse-admin-ext.git
cd emby-pulse-admin-ext
```

没装 git 的话，网页上 `Code → Download ZIP` 传上去解压，效果一样（但没有 git 就没法升级，后面第 9 节用不了）。

---

## 3. 写 compose 文件

在源码根目录新建 `docker-compose.local.yml`（不要覆盖仓库里的 `docker-compose.yml`，那个是官方镜像版，留着做对照）：

```yaml
services:
  emby-pulse:
    build:
      context: .
      args:
        APP_VERSION: "1.2.0-admin-ext"
    image: emby-pulse-admin-ext:local
    container_name: emby-pulse
    restart: unless-stopped

    # Host 模式：面板要访问 127.0.0.1:8096 的 Emby，用 host 模式最省事
    network_mode: host

    volumes:
      # ⚠️ 改成你自己的 Emby 数据目录，必须 rw
      - /volume1/docker/emby/data:/emby-data:rw
      # ⚠️ 配置持久化，不挂会丢
      - /volume1/docker/emby-pulse/config:/app/config

    environment:
      - TZ=Asia/Shanghai
      - DB_PATH=/emby-data/playback_reporting.db
      - EMBY_HOST=http://127.0.0.1:8096
      - EMBY_API_KEY=
      # ⚠️ 必须改！留空会用源码里的硬编码密钥，见第 8 节
      - SECRET_KEY=
```

生成一个随机密钥填进 `SECRET_KEY`：

```bash
openssl rand -hex 32
```

> 非 host 模式的机器（比如面板和 Emby 不在同一台），把 `network_mode: host` 换成
> `ports: ["10307:10307", "10308:10308"]`，并把 `EMBY_HOST` 改成 Emby 的实际地址。
> **10308 不能省**，那是独立求片门户，不映射用户就进不去。

---

## 4. 构建

```bash
docker compose -f docker-compose.local.yml build
```

国内网络大概率卡在 `pip install`。Dockerfile 里那行没有走镜像源，改一行即可：

```diff
- RUN pip install --no-cache-dir -r requirements.txt
+ RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
```

首次构建约 1–3 分钟（依赖装好后，改代码重建只要几秒，因为 `COPY . .` 在 pip 之后）。

---

## 5. 启动

```bash
docker compose -f docker-compose.local.yml up -d
docker compose -f docker-compose.local.yml logs -f
```

正常会看到类似：

```
👁️ [风险管控] 并发天眼已开启，时刻监控越界行为！
🎈 [用户中心] 独立求片门户运行在端口: 10308
Uvicorn running on http://0.0.0.0:10307
```

`Ctrl+C` 退出日志（不会停容器）。

三个探针确认服务活着：

```bash
curl -s -o /dev/null -w "面板 %{http_code}\n" http://127.0.0.1:10307/
curl -s http://127.0.0.1:10307/api/ext/overview          # 未登录时应返回 {"status":"error","message":"未登录"}
curl -s -o /dev/null -w "门户 %{http_code}\n" http://127.0.0.1:10308/
```

第一条返回 `200` 或 `302`、第二条返回「未登录」JSON，说明应用和新增的管理接口都正常工作。

---

## 6. 首次配置

1. 浏览器打开 `http://你的IP:10307`
2. 登录用 **Emby 管理员账号密码**（面板直接拿这组账号去 Emby 验证身份，不是单独注册）
3. 进「设置」填三项：
   - `EMBY_HOST`：`http://127.0.0.1:8096`（host 模式下就是本机）
   - `EMBY_API_KEY`：Emby 后台 → 高级 → API 密钥 → 新建
   - `TMDB_API_KEY`（可选，求片/日历/海报需要）
4. 要开机器人再填 `tg_bot_token`、`tg_chat_id`，并打开 `enable_bot`

> `tg_chat_id` 必须填。本版管理命令只在白名单内生效，**白名单为空时所有管理命令一律拒绝**——
> 这是刻意收紧的（上游此时对所有聊天开放，等于把开户权限公开）。

---

## 7. 验收：新增功能是否真的生效

### 7.1 网页端

左侧栏「风险管控」下面多了一项 **账号与设备**，地址 `/admin_ext`。打开后应能看到：

- 顶部概览：用户数 / 正在播放 / 已封客户端 / 已过期
- 账号卡片：建号、改密、续期、到期日、并发上限、VIP、停用、删除
- 设备卡片：设备列表、逐台封禁/放行、白名单模式开关
- 客户端卡片：封禁某个播放器、正在播放会话中断

### 7.2 机器人（`/adminhelp` 可列出全部）

按这个顺序试，能覆盖大部分接口兼容问题：

```
/why 某个测试账号          # 把该用户的策略原样摊开，确认字段是否齐
/devices 某个测试账号      # 确认能读到设备列表
/lockdev 某个测试账号 on   # 开白名单，此时应为 0 台可用
/new 测试号 7              # 建号，返回账号+密码+到期日
/noplay 测试号 on          # 关播放权限
```

`/why` 的输出最重要：它会显示 `EnableAllDevices`、`EnabledDevices`、`EnableMediaPlayback`
这几个字段在你这台 Emby 上到底存不存在。如果某项显示「该版本不支持」，就走 `/noplay` 这条路。

最后用手机登「测试号」验证：`/noplay on` 之后应该连起播都做不到，而不是「能播但被踢」。

### 7.3 风控自动处置

默认是 `off`（只告警，和原版一致）。要让它动手，在设置里把 `risk_auto_action` 改成：

- `kick`：并发越界时中断后来居上的那路播放
- `ban`：直接停用该账号（会保留其余策略字段）

---

## 8. 安全：三件必须做的事

**① `SECRET_KEY` 一定要改。** 源码默认值是硬编码的 `embypulse_secret_key_2026`，
谁看过这个仓库都能拿它伪造一个管理员会话 Cookie，直接绕过登录进 `/admin_ext`。
面板只要碰公网就必须设。

**② 面板端口不要直接暴露公网。** 10307/10308 是管理面，建议只在内网或经反代加认证后访问。
你的 Emby 公网入口（9532 → 8096）是另一回事，面板不需要跟它同域。

**③ 收掉 Emby 8096 的直连。** 这是「禁播不生效」的根因之一：
只要客户端还能直连 8096，绕过反代，那一切基于反代/网关的拦截都是摆设。
Docker 装的 Emby 把 `-p 8096:8096` 改成 `-p 127.0.0.1:8096:8096` 再重建即可，客户端照旧走 9532。

> 本版的 `/lockdev`、`/noplay`、`/banclient` 走的是 **Emby 原生策略**，不依赖反代，
> 即使不收端口也生效。但如果你还在用反代做 UA 拦截，那一条必须收端口。

---

## 9. 升级与回滚

```bash
cd /opt/emby-pulse-admin-ext
git pull
docker compose -f docker-compose.local.yml build
docker compose -f docker-compose.local.yml up -d
```

改动集中在 `app/` 和 `templates/`，重建只重跑 `COPY` 那层，几秒钟完成，配置不会丢（因为 `/app/config` 已挂出）。

回滚到上一个版本：

```bash
git log --oneline -5
git checkout <上一个提交号>
docker compose -f docker-compose.local.yml build && docker compose -f docker-compose.local.yml up -d
```

同步上游更新（本仓库是 fork，`upstream` 指向原作者）：

```bash
git remote add upstream https://github.com/zeyu8023/emby-pulse.git   # 只第一次需要
git fetch upstream
git merge upstream/main      # 冲突大概率落在 bot_service.py 的分发链
```

---

## 10. 备份

要备份的就两样：

```bash
# 1. 面板配置（API Key、TG Token 等）
tar czf emby-pulse-config-$(date +%F).tgz /volume1/docker/emby-pulse/config

# 2. 播放统计库（含面板的用户元数据：到期日、并发上限、VIP）
cp /volume1/docker/emby/data/playback_reporting.db /somewhere/backup-$(date +%F).db
```

第二个是重点——用户到期日、邀请码、求片记录都在这一个文件里，丢了等于用户管理全归零。

---

## 11. 排错

| 现象 | 原因 | 处理 |
|---|---|---|
| 面板全空、图表无数据 | 没装 Playback Reporting 插件 | Emby 后台装插件，播一次视频 |
| 建号报错 / 到期日存不住 | `/emby-data` 挂成 `:ro` | 改 `:rw` 后重建 |
| 容器重建后配置清零 | `/app/config` 没挂 | 按第 3 节补挂载 |
| `/admin_ext` 提示未登录但已登录面板 | `SECRET_KEY` 每次重建都不同（未设环境变量） | 固定 `SECRET_KEY` |
| 机器人命令无响应 | `tg_chat_id` 为空（本版会静默拒绝） | 填上自己的 Telegram 数字 ID |
| 机器人回「无权限」 | 你的 TG ID 不在 `tg_chat_id` 里 | 追加 ID，逗号分隔 |
| `/lockdev` 提示只关了一半 | 你的 Emby 版本没有 `EnabledDevices` 字段 | 以 `/noplay` 为主 |
| 禁播后客户端照样能播 | 8096 被直连绕过 | 按第 8 节③ 收端口 |
| 用户 IP 显示成内网/网关地址 | 反代改写了来源 | 反代加 `X-Forwarded-For` 透传，或别用 IP 做风控判断 |
| 求片门户打不开 | 10308 没映射（非 host 模式） | compose 里加 `10308:10308` |

---

## 12. 说明

本手册基于源码核对写成（Dockerfile、compose、`config.py`、`database.py`、路由前缀都逐一确认过），
但**编写环境没有 Docker 也没有 Emby 实例**，所以命令未在真机跑通。

第一次部署建议严格按顺序：构建 → 启动 → 三个探针 → `/why` → `/devices` → `/lockdev`。
`/why` 能一眼暴露接口字段差异，比在群里问「为什么不生效」快得多。
