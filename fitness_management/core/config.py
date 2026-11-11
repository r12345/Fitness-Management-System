"""应用配置。

支持用项目根目录下的 `.env` 覆盖任意字段（没有该文件时行为与以前完全一致）。
带默认值的字段即使不配也能启动，方便本地开发。
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # 允许 .env 覆盖；extra="ignore" 让 .env 里多出来的键不至于让启动失败
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    SECRET_KEY: str = "prod-secret-key-change-123456789"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    # 头像存储目录
    UPLOAD_DIR: str = "./uploads"

    # ---------- Redis：缓存 / 分布式锁 / 限流 ----------
    # 这三项能力都带降级（见 core/cache.py）：连不上 Redis 时自动退回进程内实现，
    # 服务照常可用。REDIS_URL 留空或 REDIS_ENABLED=false 可强制只用进程内实现。
    REDIS_URL: str = "redis://127.0.0.1:6379/0"
    REDIS_ENABLED: bool = True
    # 所有 key 的统一前缀，避免和同一台 Redis 上的其它项目撞名
    REDIS_KEY_PREFIX: str = "gym:"
    # 单次命令超时（秒）。取小值是为了「Redis 挂了也别拖慢接口」，
    # 真要存大对象时按需调大。
    REDIS_TIMEOUT: float = 0.5
    # 一次连接失败后，多少秒内不再尝试 Redis、直接走进程内实现
    REDIS_BREAKER_SECONDS: float = 10.0

    # 登录失败限流：同一「身份 + 账号」在窗口期内失败多少次后锁住
    LOGIN_FAIL_LIMIT: int = 8
    LOGIN_FAIL_WINDOW_SECONDS: int = 300

    # ---------- 扣子（Coze）AI 助手 ----------
    # 智能体 ID。默认值就是当前项目在用的那个，一般不用改。
    COZE_BOT_ID: str = "7687570944927531048"
    # OAuth 应用的 ID（JWT 的 iss），在扣子「API & SDK → 授权 → OAuth 应用」里看
    COZE_OAUTH_APP_ID: str = ""
    # OAuth 应用的公钥指纹（JWT header 的 kid），同一个页面能查到
    COZE_OAUTH_KID: str = ""
    # 私钥文件路径（控制台下载的 private_key.pem）。与下一项二选一即可。
    COZE_OAUTH_PRIVATE_KEY_PATH: str = ""
    # 也可以直接把 PEM 内容写进环境变量（适合部署时用密钥管理注入）
    COZE_OAUTH_PRIVATE_KEY: str = ""
    # 申请的 access_token 有效期上限 86399 秒（24 小时），这里默认 2 小时
    COZE_TOKEN_TTL_SECONDS: int = 7200
    # session_name 前缀，避免与同一个扣子账号下别的业务撞号
    COZE_SESSION_PREFIX: str = "gym-"
    # 用 JWT 换 access_token 的接口地址。
    # 扣子个人版与企业标准版用默认值；企业旗舰版多组织场景需要换成
    # https://api.coze.cn/api/permission/oauth2/account/{account_id}/token
    COZE_TOKEN_URL: str = "https://api.coze.cn/api/permission/oauth2/token"


settings = Settings()
