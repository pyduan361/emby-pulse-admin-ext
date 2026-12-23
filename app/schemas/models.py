from pydantic import BaseModel
from typing import Optional, List

class LoginModel(BaseModel):
    username: str
    password: str

class SettingsModel(BaseModel):
    emby_host: str
    emby_api_key: str
    tmdb_api_key: Optional[str] = ""
    proxy_url: Optional[str] = ""
    webhook_token: Optional[str] = "embypulse"
    hidden_users: List[str] = []
    emby_public_url: Optional[str] = ""  
    welcome_message: Optional[str] = ""  
    client_download_url: Optional[str] = ""
    moviepilot_url: Optional[str] = ""
    moviepilot_token: Optional[str] = ""
    pulse_url: Optional[str] = ""
    # 🔥 新增：双引擎模式开关
    playback_data_mode: Optional[str] = "sqlite"
    server_type: str = "emby"
    notify_user_login: bool = False     # 🔥 补上这行
    notify_item_deleted: bool = False   # 🔥 补上这行
# 🔥 新增风控全局字段
    enable_risk_control: Optional[bool] = False         # 全局风控总开关
    default_max_concurrent: Optional[int] = 2           # 全局默认允许并发数
    reg_limit: Optional[int] = 0                        # 开放注册名额，0 = 不限
    open_reg: Optional[int] = 0                         # 后台开放注册入口开关：1=开启，0=关闭（关闭仍可用邀请码注册）
    # ===== 单面板多 Emby：第二台 Emby 配置 =====
    emby2_host: Optional[str] = ""
    emby2_api_key: Optional[str] = ""
    emby2_public_url: Optional[str] = ""
    emby2_label: Optional[str] = "第二台 Emby"
    # 普通（免邀请码）注册默认创建到哪几台：1=仅第一台 / 2=仅第二台 / both=两台都有
    open_reg_emby_scope: Optional[str] = "both"

class BotSettingsModel(BaseModel):
    tg_bot_token: str
    tg_chat_id: str
    enable_bot: bool
    enable_notify: bool
    enable_library_notify: Optional[bool] = False
    # 通知频道列表 / 入库通知渠道（JSON 字符串，前端直接给字符串）
    notify_channels: Optional[str] = None
    library_notify_channels: Optional[str] = None
    # 频道发送专用 bot token；留空则用主 token
    channel_bot_token: Optional[str] = None
    # 库扫描兜底
    library_scan_enable: Optional[bool] = None
    library_scan_interval: Optional[int] = None
    # 播放榜单定时推送
    stats_push_enable: Optional[bool] = None
    stats_push_daily: Optional[bool] = None
    stats_push_day: Optional[str] = None
    stats_push_weekly: Optional[bool] = None
    stats_push_weekday: Optional[int] = None
    stats_push_week_time: Optional[str] = None
    stats_push_channels: Optional[str] = None
    
    wecom_corpid: Optional[str] = ""
    wecom_corpsecret: Optional[str] = ""
    wecom_agentid: Optional[str] = ""
    wecom_touser: Optional[str] = "@all"
    wecom_proxy_url: Optional[str] = "https://qyapi.weixin.qq.com"
    wecom_token: Optional[str] = ""
    wecom_aeskey: Optional[str] = ""
    # 钉钉自定义机器人（webhook + 可选加签）
    dingtalk_enable: Optional[bool] = None
    dingtalk_webhook: Optional[str] = None
    dingtalk_secret: Optional[str] = None

class PushRequestModel(BaseModel):
    user_id: str
    period: str
    theme: str

class ScheduleRequestModel(BaseModel):
    user_id: str
    period: str
    theme: str

# 🔥 更新：为编辑用户增加高级权限字段
class UserUpdateModel(BaseModel):
    user_id: str
    password: Optional[str] = None
    is_disabled: Optional[bool] = None
    expire_date: Optional[str] = None 
    enable_all_folders: Optional[bool] = None
    enabled_folders: Optional[List[str]] = None
    excluded_sub_folders: Optional[List[str]] = None
    # 高级控制
    enable_downloading: Optional[bool] = None
    enable_video_transcoding: Optional[bool] = None
    enable_audio_transcoding: Optional[bool] = None
    max_parental_rating: Optional[int] = None
# 🔥 新增单用户风控字段
    max_concurrent: Optional[int] = None   # 该用户的专属最大并发数
    is_vip: Optional[bool] = False
    risk_level: Optional[str] = None       # 风控状态(例如：safe, banned)

# 🔥 更新：为新建/套用模板增加颗粒度控制选项
class NewUserModel(BaseModel):
    name: str
    password: Optional[str] = None 
    expire_date: Optional[str] = None
    template_user_id: Optional[str] = None 
    # 颗粒度复制选项
    copy_library: Optional[bool] = True
    copy_policy: Optional[bool] = True
    copy_parental: Optional[bool] = True
# 🔥 新增单用户风控字段
    max_concurrent: Optional[int] = None   # 新用户的默认最大并发数
    is_vip: Optional[bool] = False

class InviteGenModel(BaseModel):
    days: int 
    template_user_id: Optional[str] = None 
    count: Optional[int] = 1

class UserRegisterModel(BaseModel):
    code: Optional[str] = ""     # 邀请码；留空表示普通（开放）注册，需后台开启注册入口
    username: str
    password: str

class BatchActionModel(BaseModel):
    user_ids: List[str]
    action: str  
    value: Optional[str] = None  

class MediaRequestSubmitModel(BaseModel):
    tmdb_id: int
    media_type: str  
    title: str
    year: str = ""
    poster_path: str = ""
    overview: str = ""

class MediaRequestStatusUpdateModel(BaseModel):
    tmdb_id: int
    status: int  

# 🔥 更新：为批量操作新增颗粒度选项参数
class BatchActionModel(BaseModel):
    user_ids: List[str]
    action: str  
    value: Optional[str] = None  
    copy_library: Optional[bool] = False
    copy_policy: Optional[bool] = False
    copy_parental: Optional[bool] = False