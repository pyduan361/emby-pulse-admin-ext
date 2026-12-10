#!/usr/bin/env bash
# ==============================================================
# EmbyPulse 管理增强版 · 一键部署 / 一键升级
# ==============================================================
# 首次部署（新机器）：
#   git clone <本仓库> && cd <仓库目录>
#   ./deploy.sh                 # 第一次会生成 .env 并提示你填两项
#   vi .env                     # 填 EMBY_HOST / EMBY_API_KEY
#   ./deploy.sh                 # 再跑一次，起来就完事
#
# 以后升级：
#   ./deploy.sh --update        # 拉最新代码 + 重建容器
#
# 常用参数：
#   --port=10309    改对外端口（等价于在 .env 里改 APP_PORT）
#   --no-build      只重启，不重新构建
#   --logs          起来后直接挂日志（Ctrl+C 退出，不影响容器）
# ==============================================================
set -euo pipefail
cd "$(dirname "$0")"

COMPOSE_FILE="docker-compose.prod.yml"
DO_UPDATE=0
DO_BUILD=1
SHOW_LOGS=0

for arg in "$@"; do
  case "$arg" in
    --update|update|pull) DO_UPDATE=1 ;;
    --port=*) COMPOSE_PORT="${arg#*=}" ;;
    --no-build) DO_BUILD=0 ;;
    --logs) SHOW_LOGS=1 ;;
    -h|--help) sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数：$arg（试试 --help）"; exit 1 ;;
  esac
done

say() { printf '%s\n' "$*"; }
die() { printf '\n❌ %s\n\n' "$*" >&2; exit 1; }

# ---------- 0. 环境检查 ----------
command -v docker >/dev/null 2>&1 || die "没装 Docker。先装：https://docs.docker.com/engine/install/"
if docker compose version >/dev/null 2>&1; then
  DC="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  DC="docker-compose"
else
  die "没装 Docker Compose（v2 插件即可）。装完再跑。"
fi
[ -f "$COMPOSE_FILE" ] || die "找不到 $COMPOSE_FILE，请在仓库根目录运行本脚本。"
docker info >/dev/null 2>&1 || die "Docker 没启动，或当前用户没有权限（试 sudo 或加 docker 组）。"

# ---------- 1. 可选：拉最新代码 ----------
if [ "$DO_UPDATE" = "1" ]; then
  if [ -d .git ]; then
    say "⬇️  拉取最新代码…"
    git pull --ff-only || die "git pull 失败，先手动处理冲突再重跑。"
  else
    say "⚠️  当前目录不是 git 仓库，跳过 --update。"
  fi
fi

# ---------- 2. .env ----------
if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env 2>/dev/null || true
  say ""
  say "📝 已生成 .env，还差两项要填："
  say "   EMBY_HOST     Emby 地址，例：http://127.0.0.1:8096"
  say "   EMBY_API_KEY  Emby 后台 → 高级 → API 密钥 里新建"
  say ""
  say "   编辑命令：vi .env        改完再跑一次 ./deploy.sh"
  say ""
  exit 1
fi

# 端口参数优先于 .env
if [ -n "${COMPOSE_PORT:-}" ]; then
  if grep -q '^APP_PORT=' .env; then
    sed -i "s|^APP_PORT=.*|APP_PORT=${COMPOSE_PORT}|" .env
  else
    printf '\nAPP_PORT=%s\n' "$COMPOSE_PORT" >> .env
  fi
fi

# 必填项校验（.env 里的值优先）
env_val() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs || true; }
EMBY_HOST="$(env_val EMBY_HOST)"
EMBY_KEY="$(env_val EMBY_API_KEY)"
PORT="$(env_val APP_PORT)"; PORT="${PORT:-10309}"

[ -n "$EMBY_HOST" ] || die ".env 里的 EMBY_HOST 还是空的。填成 http://你的Emby地址:8096 再跑。"
[ -n "$EMBY_KEY" ]  || say "⚠️  .env 里的 EMBY_API_KEY 是空的：面板能开，但统计/播放数据会拿不到。"

case "$EMBY_HOST" in
  *127.0.0.1*|*localhost*) say "ℹ️  EMBY_HOST 指向 127.0.0.1：容器内 127.0.0.1 指的是容器自己，"
                            say "   如果 Emby 在宿主机上，请改成 http://宿主机内网IP:8096 或 http://host.docker.internal:8096。" ;;
esac

# ---------- 3. 数据目录 ----------
mkdir -p config data
say "📁 数据目录：$(pwd)/config 、 $(pwd)/data"

# ---------- 4. 构建 + 启动 ----------
if [ "$DO_BUILD" = "1" ]; then
  say "🔨 构建镜像并启动（首次约 1-3 分钟，之后有缓存很快）…"
  $DC -f "$COMPOSE_FILE" up -d --build
else
  say "♻️  仅重启容器…"
  $DC -f "$COMPOSE_FILE" up -d
fi

# ---------- 5. 等它真能访问 ----------
say "⏳ 等待服务就绪…"
READY=0
for _ in $(seq 1 45); do
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}/login" 2>/dev/null || true)"
  if [ "$code" = "200" ] || [ "$code" = "302" ]; then READY=1; break; fi
  sleep 2
done

IP="$(curl -s -m 3 https://api.ipify.org 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}' || echo '服务器IP')"

say ""
if [ "$READY" = "1" ]; then
  say "✅ 部署完成"
else
  say "⚠️  容器起来了，但 90 秒内没等到 200。看日志排查："
  say "   $DC -f $COMPOSE_FILE logs --tail 80"
fi
say "   网页入口：http://${IP}:${PORT}"
say "   账号：用 Emby 管理员账号密码登录；登录后到「机器人设置」填 TG bot token 和你的 chat_id"
say "   数据：$(pwd)/data/emby_pulse.db（备份拷这个文件）"
say "   停止：$DC -f $COMPOSE_FILE down"
say "   升级：./deploy.sh --update"
say ""

if [ "$SHOW_LOGS" = "1" ]; then
  $DC -f "$COMPOSE_FILE" logs -f --tail 100
fi
