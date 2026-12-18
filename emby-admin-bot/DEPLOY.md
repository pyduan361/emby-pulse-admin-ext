# 部署手册

面向：已在跑 Emby + FlixPilot、服务器能装 Docker 的 Linux / NAS 环境（群晖、威联通、Unraid、VPS 都一样）。Windows 见文末。

整包在 `emby-admin-bot.zip` 里，14KB，解压即用。

---

## 第 0 步：三条命令摸清现状

SSH 登进服务器，先确认三件事，后面每一步都依赖它：

```bash
# 1. Docker 在不在
docker version --format '{{.Server.Version}}'

# 2. Emby 的 8096 绑在哪个地址（关键）
ss -tlnp | grep 8096

# 3. 现在 9532 是谁在监听
ss -tlnp | grep 9532
```

`8096` 那行如果是 `0.0.0.0:8096` 或 `[::]:8096`，说明公网可以直连绕开反代——后面第 6 步要收掉。如果是 `127.0.0.1:8096`，已经很干净。

---

## 第 1 步：传上去

任选一种：

```bash
# A. 本地有 ssh 的话，直接在本地机器执行
scp emby-admin-bot.zip root@你的服务器IP:/opt/

# B. 群晖/威联通：File Station 上传到 docker 共享目录，再 SSH 解压
# C. 有 Git/网盘就随意，能落到服务器上就行
```

解压并进入：

```bash
cd /opt
unzip emby-admin-bot.zip
cd emby-admin-bot
```

> 群晖的实际路径通常是 `/volume1/docker/emby-admin-bot`，威联通是 `/share/CACHEDEV1_DATA/docker/...`，按你 Docker 的共享目录放即可。

---

## 第 2 步：备齐三个凭证

**① Bot Token**

Telegram 里找 `@BotFather` → 发 `/newbot` → 起个名字（例如 `MyEmbyBot`）→ 用户名必须以 `bot` 结尾 → 它会回你一串 `123456789:AAH...`，这就是 Token。

**② 你自己的 Telegram 数字 ID**

私聊 `@userinfobot`，它回的第一行 `Id: 123456789` 就是。**这一步别跳过**——`ADMIN_IDS` 留空等于把开户、改密、删号权限开放给所有能找到这个 bot 的人。

**③ Emby API Key**

Emby 后台 → 右上角齿轮 → 高级 → API 密钥 → 新建，随便起个名字（比如 `bot`）→ 复制那串 32 位字符。

---

## 第 3 步：填配置

```bash
cp .env.example .env
chmod 600 .env
vi .env
```

改这四行，其余保持默认：

```ini
BOT_TOKEN=123456789:AAHxxxxxxxxxxxxxxxxxxxxxx
ADMIN_IDS=123456789
EMBY_BASE=http://127.0.0.1:8096
EMBY_API_KEY=你复制的32位key
```

如果服务器在国内，再加一行换源，构建能快十倍：

```ini
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
```

---

## 第 4 步：构建并启动

```bash
docker compose up -d --build
docker compose logs -f
```

看到 `bot 启动，管理员 {123456789}` 就成功了，`Ctrl+C` 退出日志不影响运行。

第一次构建要下 python 镜像 + 装依赖，1~3 分钟。失败常见于拉不到镜像，配个 Docker 镜像加速器再试。

---

## 第 5 步：在 Telegram 里验收

按顺序在 bot 里发，每步都有预期结果：

| 命令 | 预期 |
|---|---|
| `/start` | 返回命令列表，且能看到管理员命令段 |
| `/new 测试号 7` | 返回用户名、随机密码、7 天后到期 |
| `/devices 测试号` | 该用户还没有设备，返回"没有设备记录" |
| `/lockdev 测试号 on` | 提示已开启白名单 |
| `/noplay 测试号 on` | 提示已禁用播放权限 |
| `/list` | 能看到"测试号 — 7 天后到期" |
| `/reset 测试号` | 返回新密码 |

然后用手机 Emby 客户端登 `测试号`，应该连播放都起不来——这就证明禁播是真生效的，不是摆设。测完 `/noplay 测试号 off` 恢复，或者 `/del 测试号` 删掉。

---

## 第 6 步：反代加两条规则

先判断你现在用的是哪个，别盲目替换。

### 情况 A：宝塔 / 原生 Nginx

**不要**直接覆盖现有站点配置，否则 9532 会起冲突。只把下面两段并进 `/www/server/panel/vhost/nginx/你的站点.conf`：

文件顶部（`server {` 外面）加 `map`：

```nginx
map $http_user_agent $emby_bad_client {
    default 0;
    "~*infuse"     1;
    "~*vidhub"     1;
    "~*senplayer"  1;
    "~*fileball"   1;
    "~*kodi"       1;
}
```

`server {` 里面、`location /` 之前加：

```nginx
if ($emby_bad_client) {
    return 403 "该客户端已被禁用";
}

location ~* ^/(emby/)?Users/ForgotPassword {
    return 403;
}
```

重载：

```bash
nginx -t && nginx -s reload
```

宝塔用户直接在面板「网站 → 设置 → 配置文件」里改，保存时它会自动校验并重载。

### 情况 B：Caddy

Caddy 不能叠加站点块，要替换现有的 9532 块。完整内容在 `proxy/Caddyfile`，改完：

```bash
caddy validate --config /etc/caddy/Caddyfile && systemctl reload caddy
```

### 情况 C：群晖 / 威联通自带的反向代理

界面版做不了按 UA 拦截，也没有自定义 `if` 的能力。这种情况下：

- 第 6 步跳过，UA 拦截这层放弃；
- 禁播完全依赖 bot 的 `/lockdev` 和 `/noplay`——**这两个是 Emby 原生策略，不经过反代也生效**，所以核心功能不受影响；
- `ForgotPassword` 仍然建议拦，群晖可以在「反向代理 → 自定义标题」里加一条规则，或者干脆保持 8096 不对公网开放（第 7 步），风险就小很多。

---

## 第 7 步：把 8096 收回来

这是让上面所有拦截真正有意义的前提。

**Emby 在 Docker 里**（最常见）：编辑 Emby 的 compose，把端口映射改成只绑本机：

```yaml
ports:
  - "127.0.0.1:8096:8096"     # 原来是 "8096:8096"
```

然后 `docker compose up -d` 重建 Emby 容器。手机客户端仍然走 9532，不受影响。

**Emby 是原生安装**：用防火墙挡外部访问 8096：

```bash
# 有 ufw 的话
ufw deny 8096/tcp
ufw allow 9532/tcp
```

**注意**：路由器上如果做过 `9532 → 8096` 的端口转发（DNAT），那是端口映射不是反代，UA 规则和 ForgotPassword 拦截**完全不存在**。这种情况必须删掉那条转发规则，改让反代监听 9532。

---

## 第 8 步：验证收尾

```bash
# 1. ForgotPassword 应该返回 403（返回 200 就是没拦住）
curl -s -o /dev/null -w "%{http_code}\n" "http://127.0.0.1:9532/emby/Users/ForgotPassword"

# 2. 8096 应该只在本机（不应该再看到 0.0.0.0）
ss -tlnp | grep 8096

# 3. bot 健康
docker compose ps
docker compose logs --tail=20
```

---

## 出了事看这里

| 现象 | 原因 | 处理 |
|---|---|---|
| `docker compose up` 报 8096 连不上 | bot 不是 host 网络，或 Emby 在别的机器 | 确认 compose 里 `network_mode: host`；Emby 在别处就把 `EMBY_BASE` 改成局域网 IP |
| 日志刷 `Unauthorized` | API Key 错或已失效 | 重新生成 Key，注意别把前后空格复制进去 |
| `/start` 有反应但管理命令说没权限 | `ADMIN_IDS` 填错了 | 确认是数字 ID 不是用户名；多个用英文逗号 |
| `/lockdev` 提示"该版本无 EnabledDevices" | Emby 版本较老 | 改用 `/noplay`，同样能封死 |
| 反代改完 502 | 上游地址写错或 Emby 没起来 | 先 `curl 127.0.0.1:8096` 确认 Emby 通 |
| 播放卡顿、播一半断 | 反代缓冲没关 | 确认 `proxy_buffering off` 和长超时都在 |

---

## 日常维护

```bash
# 备份（绑定关系和到期日都在这里）
tar czf bot-data-$(date +%Y%m%d).tar.gz data/

# 改完代码后重启
docker compose up -d --build

# 只重启不重建
docker compose restart
```

FlixPilot 和这个 bot 可以同时管同一批用户，互不冲突，因为都走 Emby 原生接口。到期禁用由 bot 每天 09:00 自动跑，也可以随时 `/expire` 手动触发。

---

## Windows 部署

服务器如果是 Windows：装 Docker Desktop 后步骤完全一样，只是把 `chmod`、`ss`、`tar` 换成对应命令。路径改用 `C:\docker\emby-admin-bot`，反代通常还是 Nginx（Windows 版），配置文件位置看你的安装目录。

---

## 想让我按你的实际环境重写一份？

告诉我这三个就行，我把命令换成能直接粘的：

1. 服务器系统（群晖 DSM / 威联通 QTS / Linux / Windows）
2. 反代是哪一个（宝塔 / Nginx / Caddy / 群晖自带）
3. Emby 是 Docker 装的还是直接装的
