import os
import json
from fastapi.templating import Jinja2Templates

# ================= 路径配置 =================
# 允许用 EP_CONFIG_DIR 覆盖配置目录：测试/调试必须指向临时目录，
# 否则在容器内跑回归测试会把真实的 /app/config/config.json（含各类密钥）覆盖成测试数据。
CONFIG_DIR = (os.environ.get("EP_CONFIG_DIR") or "/app/config").strip() or "/app/config"
if not os.path.exists(CONFIG_DIR):
    os.makedirs(CONFIG_DIR, exist_ok=True)

CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
FONT_DIR = os.path.join(CONFIG_DIR, "fonts")
if not os.path.exists(FONT_DIR):
    os.makedirs(FONT_DIR, exist_ok=True)

# ================= 资源常量 =================
FONT_URL = "https://raw.githubusercontent.com/googlefonts/noto-cjk/main/Sans/SubsetOTF/SC/NotoSansSC-Bold.otf"
FONT_PATH = os.path.join(FONT_DIR, "NotoSansCJKsc-Bold.otf")
REPORT_COVER_URL = "https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?q=80&w=1200&auto=format&fit=crop"
FALLBACK_IMAGE_URL = "https://img.hotimg.com/a444d32a033994d5b.png"

TMDB_FALLBACK_POOL = [
    "https://image.tmdb.org/t/p/original/zfbjgQE1uSd9wiPTX4VzsLi0rGG.jpg",
    "https://image.tmdb.org/t/p/original/rLb2cs785pePbIKYQz1CADtovh7.jpg",
    "https://image.tmdb.org/t/p/original/tmU7GeKVybMWFButWEGl2M4GeiP.jpg",
    "https://image.tmdb.org/t/p/original/kXfqcdQKsToO0OUXHcrrNCHDBzO.jpg",
    "https://image.tmdb.org/t/p/original/zb6fM1CX41D9rF9hdgclu0peUmy.jpg"
]

THEMES = {
    "black_gold": {"bg": (26, 26, 26), "text": (255, 255, 255), "card": (255, 255, 255, 20), "highlight": (234, 179, 8)},
    "cyber":      {"bg": (46, 16, 101), "text": (255, 255, 255), "card": (255, 255, 255, 20), "highlight": (0, 255, 255)},
    "ocean":      {"bg": (15, 23, 42),  "text": (255, 255, 255), "card": (255, 255, 255, 20), "highlight": (56, 189, 248)},
    "aurora":     {"bg": (6, 78, 59),   "text": (255, 255, 255), "card": (255, 255, 255, 20), "highlight": (52, 211, 153)},
    "magma":      {"bg": (127, 29, 29), "text": (255, 255, 255), "card": (255, 255, 255, 20), "highlight": (251, 146, 60)},
    "sunset":     {"bg": (124, 45, 18), "text": (255, 255, 255), "card": (255, 255, 255, 20), "highlight": (253, 186, 116)},
    "concrete":   {"bg": (82, 82, 82),  "text": (255, 255, 255), "card": (255, 255, 255, 20), "highlight": (212, 212, 216)},
    "white":      {"bg": (255, 255, 255), "text": (51, 51, 51), "card": (0, 0, 0, 10), "highlight": (234, 179, 8)}
}

DEFAULT_CONFIG = {
    "emby_host": os.getenv("EMBY_HOST", "http://127.0.0.1:8096").rstrip('/'),
    "emby_api_key": os.getenv("EMBY_API_KEY", "").strip(),
    "emby_public_host": "",
    # ===== 单面板多 Emby：追新 Emby（两台同名用户合并管理）=====
    # 配好 emby2_host 与 emby2_api_key 后自动启用；留空则保持单台行为
    "emby2_host": os.getenv("EMBY2_HOST", "").strip().rstrip('/'),
    "emby2_api_key": os.getenv("EMBY2_API_KEY", "").strip(),
    "emby2_public_url": "",
    "emby2_label": "追新",
    # 普通（免邀请码）注册默认创建到哪几台：both=两台都有 / 1=仅常规 / 2=仅追新
    "open_reg_emby_scope": "both",
    "tmdb_api_key": os.getenv("TMDB_API_KEY", "").strip(),
    "proxy_url": "",
    "hidden_users": [],
    "tg_bot_token": "",
    "tg_chat_id": "",     
    # ===== 定向赠予（群聊回复 /kk 发放专属注册资格）=====
    # 默认有效期天数 / 线路（1=仅常规 2=仅追新 both=通用；默认通用）/ 群内领取时限 / 领取后完成注册时限
    "gift_days": 30,
    "gift_scope": "both",
    "gift_claim_ttl_hours": 24,
    "gift_register_ttl_hours": 168,
    "enable_bot": False,  
    "enable_notify": False,
    "enable_library_notify": False,
    # 通知频道列表（JSON 字符串）：[{"chat_id":"-100...","name":"入库通知","enabled":true,"notify_types":["movie","series","episode"]}]
    "notify_channels": "",
    # 入库通知走哪些渠道（JSON 字符串）：["tg_bot","tg_channel","wecom"]
    "library_notify_channels": '["tg_bot"]',
    # 发到频道时用哪个 bot。留空 = 用主 token。
    # 用途：主 bot 不方便加进频道时，填一个「已经在频道里」的 bot 的 token 代发。
    "channel_bot_token": "",
    # 库扫描兜底：不依赖 Emby Webhook，定时比对库里的新增条目
    "library_scan_enable": True,
    "library_scan_interval": 10,
    "library_probe_interval": 10,  # 热探针：每 N 秒问一次 Emby「最近这批变了没」，变了立刻比对
    "library_probe_debounce": 3,   # 探针发现变化后等这一小拍收齐同批多集再比对（原固定 20 秒）
    "library_probe_window": 20,    # 探针指纹覆盖最近 N 条，兼顾新集与近期换源
    "library_notify_debounce": 2,  # Webhook 入库去抖：最后一条进来后等 N 秒即推（原 15 秒）
    "library_notify_maxwait": 10,  # Webhook 持续涌入时最多等 N 秒必发（原 120 秒）
    "library_scan_limit": 0,      # 0 = 不限，新增多少条就推多少条
    "library_push_delay": 3,      # 连发多条时每条之间停几秒，避开频道限流
    # 播放榜单定时推送：日榜（每天，口径=昨天）/ 周榜（每周某天，口径=近 7 天）
    "stats_push_enable": False,
    "stats_push_daily": True,
    "stats_push_day": "",
    "stats_push_weekly": True,
    "stats_push_weekday": 0,          # 0=未选择；1=周一 ... 7=周日
    "stats_push_week_time": "",
    # 榜单走哪些渠道（JSON 字符串）：["tg_bot","tg_channel","wecom"]
    "stats_push_channels": '["tg_channel"]',
    # ===== 求片自动入库识别 =====
    # 管理员点「接单」后定时比对 Emby 片库：命中即自动把工单推进到「已入库」
    "request_auto_arrive": True,
    "request_auto_arrive_interval": 180,   # 后台巡检间隔（秒）
    "request_auto_arrive_delay": 120,      # 接单后至少等待多少秒才判入库（秒）
    # ===== 求片自然语言识别 / 多数据源匹配 =====
    "request_intent_enabled": False,          # 自然语言求片总开关
    "request_intent_plain_text": True,       # 允许绑定用户直接发片名（无需「求片」前缀）
    "request_search_sources": '["library", "tmdb"]',  # 数据源顺序，可扩展注册新源
    "request_search_limit": 5,               # 最多返回条数
    "request_search_fuzzy_min": 0.20,          # 模糊匹配最低分（0-1）
    "notify_user_login": False,   
    "notify_item_deleted": False, 
    "webhook_token": "embypulse",
    "calendar_cache_ttl": 86400,
    "scheduled_tasks": [],
    "emby_public_url": "", 
    "welcome_message": "",
    "client_download_url": "",
    "moviepilot_url": "",
    "moviepilot_token": "",
    # 面板对外地址：bot 生成的注册/邀请链接统一用这个域名（保留 panel_url 字段名）
    "panel_url": "http://mibn.mlhyy.top:10309",
    "pulse_url": "http://mibn.mlhyy.top:10309",
    "server_type": "emby",
    # 🔥 管理增强：并发越界的自动处置策略 off / kick / ban
    # 默认 ban：并发超过限额立即停用账号并中断播放（与面板规则一致）
    "risk_auto_action": "ban",
    # 风控总开关：默认开启，全链路统一（scan/get_config/schema 同此值）
    "enable_risk_control": True,
    # 共享号自动处置：同一账号「同时在线播放设备 > shared_min_devs-1 台」
    # 且连续同播 >= shared_min_minutes 分钟，判定为共享号。
    # off / kick / ban（默认 kick：踢下线不封号，可重新登录；风控页可改）
    "shared_auto_action": "kick",
    "shared_min_devs": 3,       # 同时播放设备数阈值：> 2 台即命中
    "shared_min_minutes": 10,   # 连续同播时长阈值（分钟）
    # 未单独设置并发上限时的兜底值
    "default_max_concurrent": 2,
    # 开放注册：>0 表示最多允许这么多用户，0 表示不限（但需邀请码）
    "reg_limit": 0,
    # 自由注册总开关：1=任何未注册的人都能在 Bot 里直接建号（仍受 reg_limit 约束）
    "open_reg": 0,
    # 自助建号 / 邀请码默认时长（天）
    "open_days": 30,
    # ===== 卡密系统 =====
    "card_prefix": "ML",           # 卡密前缀，形如 ML-3F7K-9Q2X
    "card_default_days": 30,       # 生成时默认天数
    # ===== 公告中心 =====
    # 公告一键推送到哪些频道（JSON 字符串）
    "announce_push_channels": '["tg_channel"]',
    # 门户顶部公告条最多显示几条
    "announce_portal_limit": 3,
    # ===== 智能追剧订阅 =====
    "watch_sub_enable": True,      # 总开关
    "watch_sub_per_user": 30,      # 每人最多订阅多少部，0 = 不限
    # ===== 弱密码绑定宽限管控 =====
    # 新用户用弱密码 /bind：先允许绑定成功，宽限天数内提醒改强密码；到期未改自动封禁
    "weak_pw_grace_days": 3,       # 弱密码允许修改的天数（默认 3 天）
    "weak_pw_auto_ban": True,      # 自动封禁权限：到期未改强密码是否自动停用该账号
    # ===== 钉钉渠道 =====
    "dingtalk_webhook": "",        # https://oapi.dingtalk.com/robot/send?access_token=xxx
    "dingtalk_secret": "",         # 加签密钥（SEC 开头），没开加签就留空
    "dingtalk_enable": False,
    # ===== TG 强制加频道/群验证 =====
    # 开启后，未加入以下全部频道/群的 TG 用户不能用 Bot（管理员豁免）。
    # force_join_chats 支持 [["显示名","chat_id"], ...] 或 "显示名:chat_id,..."，
    # 频道/超级群可只填纯数字，程序会自动补 -100 前缀。
    "force_join_enable": False,
    "force_join_chats": [
        ["茉莉emby", "4362551388"],
        ["茉莉众筹频道", "4264678058"],
    ],
    # 私有频道/群没有公开用户名时，可在这里给每个 chat_id 指定加入链接（按钮跳转用）：
    # {"4264678058": "https://t.me/+xxxx"}；不填则该频道只显示名称、不出按钮
    "force_join_links": {},
    # ===== 用户双门禁（成员资格 + 安全码）=====
    # 在 force_join_enable 打开时自动启用；也可用 gate_enable 单独打开（此时若没配群，
    # 成员资格一项视为不启用，只校验安全码）。
    "gate_enable": False,
    # 未设置安全码 → 账号标记「暂停」并强制引导设置（已加入频道也仍受限）
    "gate_require_safecode": True,
    # 管理员（tg 白名单 + 绑定账号为 Emby 管理员）豁免门禁
    "gate_admin_exempt": True,
    # 后台巡检间隔（秒）：自动复检已绑定账号的成员资格/安全码，发现已加入/已设好即自动恢复
    "gate_sweep_interval": 600,
    # 退出指定群组/频道后的「重新加入宽限期」（小时）：期间只提醒不删号，逾期仍未加入才封禁删除
    "gate_leave_grace_hours": 72,
    # 同一条门禁提示的冷却时间（秒）：重复触发/连点/重试时不重复发同一提示
    "gate_notice_cooldown": 60,
}

class ConfigManager:
    def __init__(self):
        self.config = DEFAULT_CONFIG.copy()
        self.load()

    def load(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                    saved = json.load(f)
                    self.config.update(saved)
            except Exception as e: 
                print(f"⚠️ Config Load Error: {e}")
    
    def save(self):
        try:
            data = json.dumps(self.config, indent=4, ensure_ascii=False)
            # 覆盖前把旧文件留一份 .prev：任何误写/误覆盖都能秒回滚（含各类密钥）
            if os.path.exists(CONFIG_FILE):
                try:
                    with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                        old = f.read()
                    if old.strip() and old != data:
                        prev = CONFIG_FILE + ".prev"
                        with open(prev, 'w', encoding='utf-8') as bf:
                            bf.write(old)
                        try:
                            os.chmod(prev, 0o600)
                        except Exception:
                            pass
                except Exception:
                    pass
            tmp = CONFIG_FILE + ".tmp"
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(data)
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, CONFIG_FILE)
        except Exception as e: 
            print(f"⚠️ Config Save Error: {e}")

    def get(self, key, default=None): 
        return self.config.get(key, default if default is not None else DEFAULT_CONFIG.get(key))
    
    def get_main_public_url(self):
        raw_url_str = self.get("emby_public_url", "")
        if not raw_url_str:
            return ""
        try:
            routes = json.loads(raw_url_str)
            if isinstance(routes, list) and len(routes) > 0:
                # 🔥 铁律：无视所有旧的 is_main 标记，永远只取第 1 个网址！
                return routes[0].get("url", "").rstrip('/')
        except Exception:
            pass
        return raw_url_str.strip().rstrip('/')

    def __getitem__(self, key):
        return self.config.get(key, DEFAULT_CONFIG.get(key))

    def __setitem__(self, key, value):
        self.config[key] = value
        self.save()

    def set(self, key, value): 
        self.config[key] = value
        self.save()
    
    def get_all(self): 
        return self.config

cfg = ConfigManager()
templates = Jinja2Templates(directory="templates")
try:
    from app.core.assets import asset_v as _asset_v
    templates.env.globals["asset_v"] = _asset_v
except Exception:
    pass
def _load_secret_key() -> str:
    """会话签名密钥。

    优先级：环境变量 SECRET_KEY > config/secret.key > 首次启动随机生成并落盘。
    绝不再使用写死的默认值——源码是公开的，固定密钥等于任何人都能伪造管理员会话。
    """
    env_key = (os.getenv("SECRET_KEY") or "").strip()
    if env_key:
        return env_key

    key_file = os.path.join(CONFIG_DIR, "secret.key")
    try:
        if os.path.exists(key_file):
            with open(key_file, "r", encoding="utf-8") as f:
                saved = f.read().strip()
            if len(saved) >= 32:
                return saved
    except Exception as e:
        print(f"⚠️ [安全] 读取 secret.key 失败：{e}")

    import secrets as _secrets
    new_key = _secrets.token_hex(32)
    try:
        with open(key_file, "w", encoding="utf-8") as f:
            f.write(new_key)
        try:
            os.chmod(key_file, 0o600)
        except Exception:
            pass
        print(f"🔑 [安全] 未设置 SECRET_KEY，已生成随机密钥并保存到 {key_file}")
        print("   重启不会导致登录态失效；如需多实例共享会话，请显式设置 SECRET_KEY 环境变量")
    except Exception as e:
        print(f"⚠️ [安全] 无法写入 {key_file}（{e}），本次启动使用临时密钥，重启后需重新登录")
        print("   建议挂载 /app/config 或显式设置 SECRET_KEY 环境变量")
    return new_key


SECRET_KEY = _load_secret_key()
# 容器内默认监听端口（宿主机对外端口由 .env 的 APP_PORT 控制，默认 10309）
PORT = int(os.getenv("PORT", "10307"))
DB_PATH = os.getenv("DB_PATH", "/emby-data/playback_reporting.db")

def save_config():
    cfg.save()