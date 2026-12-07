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

    # ---------- 审计 Agent 的模型（OpenAI 兼容协议）----------
    # 三段链路里只有「还原」和「写说明」会用到模型，且都是可降级的旁路。
    #
    # 三种用法：
    #   1) 什么都不填 → 走本机 Ollama（deepseek-r1:7b）。零成本、不联网。
    #   2) 只填 AUDIT_LLM_API_KEY + AUDIT_LLM_PROVIDER → 走对应云服务。
    #   3) 三个都写死（BASE_URL / MODEL / API_KEY）→ 走任何 OpenAI 兼容端点。
    AUDIT_LLM_ENABLED: bool = True
    # auto = 有 Key 就当云端（默认 openai 口径），没 Key 就用本机 ollama
    AUDIT_LLM_PROVIDER: str = "auto"
    # 留空表示按 provider 取默认值（见 core/audit/llm.py 的 PROVIDERS）
    AUDIT_LLM_BASE_URL: str = ""
    AUDIT_LLM_MODEL: str = ""
    AUDIT_LLM_API_KEY: str = ""
    # 下面四项留 0 表示「自动」：按本地/云端给不同默认值（见 llm.limits()）。
    # 本地 7B 一次推理 10~20 秒，上限必须收紧；云端快一个数量级，可以放开。
    #
    # 单次调用超时（秒）
    AUDIT_LLM_TIMEOUT: float = 0.0
    # 一次请求里塞多少条日志去还原。太大 7B 会开始漏条
    AUDIT_LLM_BATCH_SIZE: int = 0
    # 单次扫描最多送多少行走模型。超出的不报错，
    # 只是如实记进覆盖度「有 N 条未做模型补全」
    AUDIT_LLM_MAX_ROWS: int = 0
    # 一次扫描最多让模型为多少条「发现」写说明/取证（按严重度取前 N 条）
    AUDIT_LLM_MAX_FINDINGS: int = 0
    # Critic 打回后允许重写的轮数。0 表示「一次不成就退回模板」
    AUDIT_LLM_MAX_ROUNDS: int = 2
    # 是否允许模型为发现补充取证（Investigator）
    AUDIT_LLM_ALLOW_PROBE: bool = True


settings = Settings()
