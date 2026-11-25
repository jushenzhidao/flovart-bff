"""BFF 配置（解析约定与 hewapi-bff 一致）。

生产环境务必用环境变量注入 BFF_SECRET_KEY / NEWAPI_ADMIN_*。
弱值（默认 SECRET_KEY、空管理员凭证）由 /readyz 语义校验拦截。
"""
import os
from pathlib import Path

# 加载项目根 .env。必须在本模块任何 os.getenv 之前执行。
# override=False 是刻意的：真实环境变量（compose environment、CI secrets）的
# 优先级必须高于 .env。BFF_SKIP_DOTENV=1 用于测试：测试结论只由夹具决定，
# 不能随开发者本机 .env 的内容而变。
if os.getenv("BFF_SKIP_DOTENV") != "1":
    try:
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
    except ImportError:
        pass


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    """解析布尔环境变量；未设置或留空时回落到 default（空值不能当 False）。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _choice(name: str, default: str, allowed: tuple[str, ...]) -> str:
    raw = (os.getenv(name) or "").strip().lower()
    return raw if raw in allowed else default


# ---------- new-api 网关 ----------
# 本地默认 127.0.0.1:3000（new-api 常用端口）。部署时不注入即为默认，
# 显式打标供启动日志与 /readyz 告警，别让默认值悄悄生效。
NEWAPI_BASE_URL: str = os.getenv("NEWAPI_BASE_URL", "http://127.0.0.1:3000")
NEWAPI_BASE_URL_IS_DEFAULT: bool = "NEWAPI_BASE_URL" not in os.environ

# 管理员凭证：PAT（推荐，不碰会话系统）> 落盘缓存 > 账密 login 兜底。
# 不留默认值：源码里的默认账密会随仓库分发。未配置时由
# newapi_client._admin_login() 在真正需要管理员权限的调用上报错。
#
# ⚠️ 多业务隔离（踩坑结论 2026-09-07）：每个业务应用必须使用【独立】的 new-api
# 管理员账号（独立 uid），严禁多个 BFF / 业务应用共用同一管理员账号！原因：
#   1) PAT 是账号级、每次 /api/user/token 调用都会重新生成并【作废旧 PAT】。
#      共用账号时，任一业务换 PAT 会瞬间踢掉其他所有业务持有的 PAT，引发
#      401→重登→再互踢的雪崩（flovart-bff 与 hewapi-bff 曾写死同一 PAT 即此坑）。
#   2) new-api 会话上限 50 且【硬拒绝、不淘汰最旧】，共用账号会互相挤占配额，
#      峰值打满直接 409 AUTH_SESSION_LIMIT，建号/加额度/管理台全瘫痪。
# 正确姿势：在 new-api 用 root 后台为 flovart 另建专属管理员账号（role>=10、独立强密码），
# 本仓库 .env 只填该账号的 NEWAPI_ADMIN_PAT/UID（或专属账密）。独立账号后
# request_as_user 代用户发请求的隔离逻辑完全不变（New-Api-User 仍指向目标用户 uid）。
NEWAPI_ADMIN_USERNAME: str = os.getenv("NEWAPI_ADMIN_USERNAME", "").strip()
NEWAPI_ADMIN_PASSWORD: str = os.getenv("NEWAPI_ADMIN_PASSWORD", "")
NEWAPI_ADMIN_PAT: str = os.getenv("NEWAPI_ADMIN_PAT", "").strip()
NEWAPI_ADMIN_UID: int = _int("NEWAPI_ADMIN_UID", 0)

# 管理员 PAT 落盘缓存：进程重启后直接复用，避免每次冷启都 login 消耗一个会话。
# ⭐ 同机多实例（蓝绿/灰度）场景：把多个实例的 BFF_ADMIN_CRED_FILE 指到同一个文件，
#   任一方兜底轮换出新 PAT 都会强制落盘，另一方 401 时重读该文件即可自愈。
#   ⚠️ 跨服务器部署无法共享文件 —— 靠 NEWAPI_ADMIN_PAT_READBACK（读回恢复）兜底。
ADMIN_CRED_FILE: str = os.getenv(
    "BFF_ADMIN_CRED_FILE",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "admin_cred.json"),
)
# ⭐ 跨机互踢根治（2026-09-20）：401 自愈时优先「读回」——login 拿会话后用
#   GET /api/user/self 把账号当前 access_token 原样读回来（读操作不轮换、不作废
#   旧值，其他服务器上共用该账号的 BFF 零感知）。只有账号压根没设过 access_token
#   才最后走轮换兜底。设 NEWAPI_ADMIN_PAT_READBACK=0 可关闭读回（直接轮换，不推荐）。
NEWAPI_ADMIN_PAT_READBACK: bool = os.getenv("NEWAPI_ADMIN_PAT_READBACK", "1").strip() not in ("0", "false", "no")
# PAT 401 且读回/凭据文件均无法自愈时，是否允许账密兜底登录（会轮换 PAT + 消耗一个会话）。
# 默认允许；设 NEWAPI_ADMIN_LOGIN_FALLBACK=0 可彻底禁用自动轮换（401 直接报错转人工）。
NEWAPI_ADMIN_LOGIN_FALLBACK: bool = os.getenv("NEWAPI_ADMIN_LOGIN_FALLBACK", "1").strip() not in ("0", "false", "no")
# 🔴 兜底轮换冷静期（2026-09-22 三应用共用 uid=1 血案）：跨机/跨容器 + 上游
#   /api/user/self 不回 access_token 时，读回恢复必失败 → 谁兜底轮换谁把共用
#   同一账号的其他应用全踢下线 → 对方 401 再轮换 → 无限乒乓，每轮烧一个登录
#   会话 + 签发额度（USER_SESSION_ISSUANCE_LIMIT 按账号计，打满全员登不进）。
#   冷静期内（默认 900s）本进程已轮换过仍 401 → 不再轮换，503 转人工，把
#   「无限互踢」压成「每实例每窗口至多一次」。设 0 关闭（单应用独占账号时可关）。
NEWAPI_ADMIN_ROTATE_COOLDOWN: int = _int("NEWAPI_ADMIN_ROTATE_COOLDOWN", 900)

# BFF 管理员的静态名单兜底（普通判定走上游 user.role >= 10）。
ADMIN_USERNAMES: frozenset = frozenset(
    u.strip() for u in os.getenv("BFF_ADMIN_USERNAMES", "").split(",") if u.strip()
)

# ---------- 会话 Cookie ----------
SECRET_KEY_DEFAULT = "dev-only-secret-change-me"  # noqa: S105 —— /readyz 黑名单哨兵值
SECRET_KEY: str = os.getenv("BFF_SECRET_KEY", SECRET_KEY_DEFAULT)

COOKIE_NAME = "bff_session"
COOKIE_MAX_AGE = 7 * 24 * 3600  # 7 天；PAT 长期有效，不受 15min access_token 限制

# 明文 uid 镜像 Cookie：前端首屏同步读取，用于给本地存储挑命名空间（多账号隔离）。
# 非凭据 —— 服务端一律以会话 Cookie 内的 uid 为准，不读这个值。
UID_COOKIE_NAME = "bff_uid"

# Secure 默认 True：Cookie 载荷含用户 PAT，明文 HTTP 下会被泄露。
# 唯一该置 0 的场景是本地开发 http://127.0.0.1。
COOKIE_SECURE: bool = _bool("BFF_COOKIE_SECURE", True)

# SameSite 默认 lax：写操作全是 POST，防护足够；详见 hewapi config 注释。
COOKIE_SAMESITE: str = _choice("BFF_COOKIE_SAMESITE", "lax", ("lax", "strict", "none"))

# ---------- 积分体系（对外唯一计价单位）----------
# new-api 内部余额单位是 quota，1 元 = QUOTA_PER_CNY（其 QuotaPerUnit 默认值）。
# 对外统一「积分」：1 元 = POINTS_PER_CNY 积分。
QUOTA_PER_CNY: int = _int("BFF_QUOTA_PER_CNY", 500000)
POINTS_PER_CNY: int = _int("BFF_POINTS_PER_CNY", 10000)
POINTS_UNIT_NAME: str = os.getenv("BFF_POINTS_UNIT_NAME", "积分")

# MCP 生图默认模型（2026-11-03 外部接入）：agent 不传 model 时的兜底。
# 需是平台目录已发布、且当前网关分组有渠道的模型；留空则 MCP 内部启发式挑选。
MCP_DEFAULT_IMAGE_MODEL: str = os.getenv("BFF_MCP_DEFAULT_IMAGE_MODEL", "gpt-image-2.5-flare").strip()

# ---------- 团队（工作室主子账号，飞哥 2026-10-09 拍板）----------
# 子账号消费仍由 new-api 扣自己 quota（网关语义零改动）；BFF 做「低水位自动划转」：
# 子账号 quota 低于阈值 → 从主账号池划一块过去（管理员 API 两步非原子，失败记日志人工对账）。
# 阈值/块额均以对外积分计（经 points_to_quota 换算）；块额设 0 可整体关闭划转。
TEAM_TOPUP_THRESHOLD_POINTS: int = _int("BFF_TEAM_TOPUP_THRESHOLD_POINTS", 200)
TEAM_TOPUP_CHUNK_POINTS: int = _int("BFF_TEAM_TOPUP_CHUNK_POINTS", 1000)

# ---------- 行为埋点（自建事件流，飞哥 2026-10-13 拍板）----------
# 上报端点 POST /api/events 允许匿名（登录/注册事件发生在登录前）；靠批量上限 + 滑窗限速防刷。
# BFF_EVENTS_ENABLED=false 一键关闭（上报端点直接丢弃，返回 202 不让前端重试堆积）。
EVENTS_ENABLED: bool = _bool("BFF_EVENTS_ENABLED", True)
EVENTS_BATCH_MAX: int = _int("BFF_EVENTS_BATCH_MAX", 50)
EVENTS_RATE_PER_MIN: int = _int("BFF_EVENTS_RATE_PER_MIN", 120)  # 每 client 每分钟事件上限
EVENTS_MAX_PROPS_BYTES: int = _int("BFF_EVENTS_MAX_PROPS_BYTES", 2048)  # 单条 props 上限


def quota_to_points(quota) -> int:
    """内部 quota → 对外积分（向下取整，绝不虚报余额）。用于余额、聚合。"""
    if not QUOTA_PER_CNY:
        return 0
    return int(float(quota or 0) / QUOTA_PER_CNY * POINTS_PER_CNY)


def quota_to_points_exact(quota) -> float:
    """quota → 积分（保留 4 位小数）。单条日志明细必用：1 积分 = 50 quota，
    小请求的 quota 常在 10~49 之间，整数取整后恒为 0，明细会全是「-」。
    """
    if not QUOTA_PER_CNY:
        return 0.0
    return round(float(quota or 0) / QUOTA_PER_CNY * POINTS_PER_CNY, 4)


def points_to_quota(points) -> int:
    """对外积分 → 内部 quota（四舍五入，赠送场景宁可多给一点点）。"""
    if not POINTS_PER_CNY:
        return 0
    return int(round(float(points or 0) * QUOTA_PER_CNY / POINTS_PER_CNY))


# ---------- 注册赠送 ----------
PROMO_SIGNUP_ENABLED: bool = _bool("BFF_PROMO_SIGNUP_ENABLED", True)
PROMO_SIGNUP_POINTS: int = _int("BFF_PROMO_SIGNUP_POINTS", 20000)  # 2 万积分（=¥2）

# 注册赠送幂等账本（BFF 无 DB，用本地 JSON 保证 add_quota 不重复发放）
SIGNUP_STATE_FILE: str = os.getenv(
    "BFF_SIGNUP_STATE_FILE",
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "data", "signup_bonus.json",
    ),
)

# ---------- 可写数据目录 ----------
# 运行期写入的状态文件都落这里。容器以 read_only 根文件系统运行时用
# BFF_DATA_DIR 指向挂载卷（默认是仓库下 data/）。
DATA_DIR: str = os.getenv("BFF_DATA_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
)

# ---------- 外部对象存储（OSS / COS / S3 兼容）—— 媒体字节层 ----------
# 创作产物（图片/视频/音频二进制）统一落外部对象存储，BFF 联网读写，不落本地磁盘。
# 用同一套 boto3 S3 协议接入三大云，差异靠以下 env 消除：
#   腾讯云 COS：OSS_ENDPOINT=https://cos.<region>.myqcloud.com  OSS_ADDRESSING_STYLE=virtual
#   阿里云 OSS：OSS_ENDPOINT=https://oss-<region>.aliyuncs.com   OSS_ADDRESSING_STYLE=path
#    AWS S3   ：不填 OSS_ENDPOINT，OSS_REGION=ap-xxx            OSS_ADDRESSING_STYLE=auto
OSS_ENABLED: bool = _bool("OSS_ENABLED", False)          # 关闭则回落本地文件（开发用）
OSS_PROVIDER: str = os.getenv("OSS_PROVIDER", "cos").strip()   # cos / oss / s3（仅文档/默认值提示）
OSS_ENDPOINT: str = os.getenv("OSS_ENDPOINT", "").strip()
OSS_REGION: str = os.getenv("OSS_REGION", "ap-guangzhou").strip()
OSS_BUCKET: str = os.getenv("OSS_BUCKET", "").strip()
OSS_ACCESS_KEY: str = os.getenv("OSS_ACCESS_KEY", "").strip()    # AK/SK 访问密钥
OSS_SECRET_KEY: str = os.getenv("OSS_SECRET_KEY", "").strip()
OSS_PREFIX: str = os.getenv("OSS_PREFIX", "flovart").strip()     # 对象键前缀（同桶多环境隔离）
OSS_ADDRESSING_STYLE: str = os.getenv("OSS_ADDRESSING_STYLE", "auto").strip()
OSS_PRESIGN_TTL: int = _int("OSS_PRESIGN_TTL", 3600)             # 前端读取 presigned URL 有效期（秒）
# ⭐ 2026-09-21 飞哥拍板：**默认不限配额，靠清理机制控制磁盘增长**。
#    OSS_ENFORCE_QUOTA 仅作为应急保险丝保留（要启用才在 .env 里配 OSS_ENFORCE_QUOTA=1
#    并给 OSS_QUOTA_BYTES），避免磁盘被单用户塞满殃及同机 PG/其他服务。
OSS_ENFORCE_QUOTA: bool = _bool("OSS_ENFORCE_QUOTA", False)
OSS_QUOTA_BYTES: int = _int("OSS_QUOTA_BYTES", 5 * 1024 * 1024 * 1024)  # 每用户配额（0=不限，仅 ENFORCE=1 时生效）
# 媒体自动清理：created_at 超过 RETENTION_DAYS 的媒体行（含字节对象）定期删除。
# 0=关闭清理。取舍：一刀切按时间过期、不追溯引用——被清理的媒体在项目/历史里
# 走既有的 recoverable shell（「媒体文件不存在，请重新选择文件」）。
OSS_RETENTION_DAYS: int = _int("OSS_RETENTION_DAYS", 90)
OSS_CLEANUP_INTERVAL_HOURS: int = _int("OSS_CLEANUP_INTERVAL_HOURS", 24)   # 后台循环周期
OSS_CLEANUP_BATCH: int = _int("OSS_CLEANUP_BATCH", 500)                    # 单轮最多删多少条，防长事务

# 请求日志自动清理 + 表大小监控（2026-11-23 23GB TOAST 事故防御）：
# created_at 超过 REQLOG_RETENTION_DAYS 的 cloud_request_log 行定期删除；
# 表总大小超过 REQLOG_ALERT_MB 时打 ERROR 告警（管理台 /api/console/db-stats 可查）。
# 0=关闭清理（不推荐）。单轮分批删防长事务/锁表。
REQLOG_RETENTION_DAYS: int = _int("REQLOG_RETENTION_DAYS", 90)
REQLOG_CLEANUP_BATCH: int = _int("REQLOG_CLEANUP_BATCH", 5000)             # 单轮最多删多少行
REQLOG_ALERT_MB: int = _int("REQLOG_ALERT_MB", 2048)                       # 表大小告警阈值（MB）
REQLOG_MAINTENANCE_INTERVAL_HOURS: int = _int("REQLOG_MAINTENANCE_INTERVAL_HOURS", 24)

# ---------- PostgreSQL（元数据/索引层）----------
# 结构化元数据（KV 文档 + 媒体索引 + 配额）落 PostgreSQL，替代本地 SQLite（多副本可共享）。
# 优先用 POSTGRES_DSN；缺省时由分项拼装。二者皆空 → 回落本地 SQLite（开发用）。
POSTGRES_DSN: str = os.getenv("POSTGRES_DSN", "").strip()
POSTGRES_HOST: str = os.getenv("POSTGRES_HOST", "localhost").strip()
POSTGRES_PORT: int = _int("POSTGRES_PORT", 5432)
POSTGRES_USER: str = os.getenv("POSTGRES_USER", "").strip()
POSTGRES_PASSWORD: str = os.getenv("POSTGRES_PASSWORD", "").strip()
POSTGRES_DB: str = os.getenv("POSTGRES_DB", "flovart").strip()


def _postgres_dsn() -> str:
    if POSTGRES_DSN:
        return POSTGRES_DSN
    if POSTGRES_USER and POSTGRES_HOST:
        return f"postgresql://{POSTGRES_USER}:{POSTGRES_PASSWORD}@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"
    return ""


POSTGRES_DSN_RESOLVED: str = _postgres_dsn()
USE_PG: bool = bool(POSTGRES_DSN_RESOLVED)

# ---------- 品牌与站点 ----------
BRAND_NAME: str = os.getenv("BFF_BRAND_NAME", "Flovart")
BRAND_TAGLINE: str = os.getenv("BFF_BRAND_TAGLINE", "Workflow · 在线创作站")
BRAND_ICP: str = os.getenv("BFF_BRAND_ICP", "").strip()          # 备案号，留空不显示
BRAND_CONTACT: str = os.getenv("BFF_BRAND_CONTACT", "").strip()  # 客服联系方式

# 创作站前端直连 new-api 时展示/注入的 API 地址（{base}/v1 OpenAI 兼容端点）
API_BASE_URL: str = os.getenv("BFF_API_BASE_URL", NEWAPI_BASE_URL.rstrip("/") + "/v1")

# ---------- 平台 Key 计费模式（飞哥 2026-09-28）----------
# GET /api/platform/services 下发条目时 key/baseUrl 用谁的：
#   shared（默认，现状）= 下发管理员配置的共享 key —— 真实调用走平台侧凭证，
#     用户不真实扣费（成本平台担）。
#   user = 真实扣费：上架条目下发的 key 替换为【调用者自己】的平台 Key
#     （与 /api/me/ensure-key 同源的用户 sk-），baseUrl 替换为网关基址，
#     调用扣用户自己账号配额 —— 用户没配额就调不通，充值后才可用。
# 管理台可在 /api/console/platform-key-mode 动态切换（云端覆盖 > env 初始默认），
# 切换即时生效（每次 GET 都读），无需重启。仅 env 演示：PLATFORM_KEY_MODE=user
PLATFORM_KEY_MODE: str = (
    "user" if os.getenv("PLATFORM_KEY_MODE", "").strip().lower() == "user" else "shared"
)

APP_VERSION: str = os.getenv("BFF_VERSION", "dev")

# ---------- 可观测性（Logfire，留空即关闭）----------
LOGFIRE_TOKEN: str = os.getenv("LOGFIRE_TOKEN", "").strip()
LOGFIRE_ENVIRONMENT: str = os.getenv("LOGFIRE_ENVIRONMENT", "local").strip()
LOGFIRE_ENABLED: bool = bool(LOGFIRE_TOKEN)

# Logfire 里的服务名（决定控制台按 service 过滤时归到哪一堆）。
# ⚠️ 2026-09-16 血案：本项目与 hewapi-bff **都部署在同一台机器上**，且两边的
#    .env 一度用的是**同一个 LOGFIRE_TOKEN + 同一个 environment=local**；而
#    hewapi 的 observability.py 把 service_name 写死成 "newapi-bff"。若这边照抄，
#    两套服务的 trace / 日志会在 Logfire 控制台里混成一坨 —— 按服务名过滤不出
#    任何一条边界，排查线上问题时无法判断某条报错到底出自哪套 BFF。
#    故此处**必须从环境变量读，绝不在代码里写死**。
# 更彻底的做法是给本项目**单开一个 Logfire 项目、换独立 token**：只改 service_name
#    仍与对端共用同一个额度池与数据留存策略，隔离不完整。
SERVICE_NAME: str = os.getenv("BFF_SERVICE_NAME", "flovart-bff").strip() or "flovart-bff"

# ---------- 图片任务（BFF 同时兼容同步 / 异步，见 IMAGE-ASYNC-TASKS-CONTRACT.md）----------
# 异步：真正执行方是网关侧（new-api 兼容）。BFF 透传「提交→轮询→取消」，不存任务状态。
# 同步：网关部分模型更适合同步直出（转异步成本高），BFF 阻塞调用网关同步接口、
#       拿到结果后立即把产物落 BFF 云盘并回写请求日志。前端走同一套「提交→轮询」。
#
# ⭐⭐ 2026-09-15 关键修复：**所有 GATEWAY_*_PATH 必须带 `v1/` 前缀**。
#   网关（new-api）的 OpenAI 兼容端点全部挂在 **`/v1/*`** 下，`base_url` 是
#   `NEWAPI_BASE_URL`（不带 /v1），故相对路径必须自带 `v1/`。
#   ⛔ 漏掉 `/v1` 的后果（飞哥 2026-09-15 实报）：请求打到 `{base}/images/generations`
#   —— 该路径在 nginx 上**不存在** → 被兜底给 new-api 的**前端 SPA** →
#   返回 `200 text/html`（`<title>New API</title>`）而非 JSON →
#   BFF 解析失败 → 前端看到 **502 Bad Gateway** + 「网关未实现该图片端点」。
#   📌 免责提醒：报错文案里的「网关未实现该端点」是**误判**，实际是路径缺 /v1。
#   实测对照（2026-09-15）：
#     POST /v1/images/generations  → 401 application/json  ✅ 端点存在
#     POST /images/generations     → 200 text/html         ❌ 前端页面兜底
#   同族正确用法参考：newapi_client 里 "/v1/models"、chat.py 里 "/v1/chat/completions"
#   都显式带 `v1/` —— 各 env 仍可覆盖（填值时**也别忘了 v1/**）。
# ⭐⭐ 2026-09-15 二次修复：**异步任务端点是 `v1/video/generations`，不是
#   `v1/contents/generations/tasks`**。原默认值系早期按契约文档（未实测）填写，
#   实测 `POST /v1/contents/generations/tasks` → **404 application/json**（路径不存在）。
#   依据 new-api 源码 `router/video-router.go`（SetVideoRouter）：
#     POST   /v1/video/generations             ← 提交异步任务（controller.RelayTask）
#     GET    /v1/video/generations/:task_id    ← 轮询任务（controller.RelayTaskFetch）
#     POST   /v1/videos                        ← OpenAI 兼容别名（同样走 RelayTask）
#     GET    /v1/videos/:video_id              ← OpenAI 兼容别名轮询
#   四个端点 2026-09-15 实测均返回 `401 application/json`（= 端点存在，仅缺有效 token）✅
#   note：new-api 的「图片/视频异步任务」**共用同一个 video 路由组**，靠请求体里的
#   模型/type 分流，BFF 无需为图片另开端点 —— 故 image / video 两个 env 默认同值。
GATEWAY_IMAGE_TASKS_PATH: str = os.getenv(
    "GATEWAY_IMAGE_TASKS_PATH", "v1/video/generations"
).strip().strip("/")  # 异步 tasks 端点（相对 NEWAPI_BASE_URL，含 v1 前缀）
# 视频异步：与图片共用 new-api 的统一 video 任务端点（BFF 不感知具体分流）。
# 若网关后续把视频拆到独立端点，用此 env 覆盖。
GATEWAY_VIDEO_TASKS_PATH: str = os.getenv(
    "GATEWAY_VIDEO_TASKS_PATH", "v1/video/generations"
).strip().strip("/")
# 同步端点（相对 NEWAPI_BASE_URL，含 v1 前缀）。
#
# ⭐ 2026-09-14 收敛（飞哥拍板）：**所有图片能力统一走 `v1/images/generations`**。
#   理由：上游网关（如 api.chatfire.cn）**只实现 `/images/generations`，
#   不实现 `/images/edits` 等语义化端点**（打过去必 404）。文生图 / 图生图 / 编辑
#   在上游本就是同一个端点，靠入参（`image` 数组 / `mask` / `variant` / `task`）区分。
#   因此这里不再为每个能力分配独立路径 —— 具体能力由请求体里的字段表达，
#   网关侧按字段翻译到上游。各 env 仍保留（便于个别能力后续若真拆出独立端点时覆盖）。
GATEWAY_SYNC_IMAGE_PATH: str = os.getenv("GATEWAY_SYNC_IMAGE_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_UPSCALE_PATH: str = os.getenv("GATEWAY_SYNC_UPSCALE_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_REMOVE_BG_PATH: str = os.getenv("GATEWAY_SYNC_REMOVE_BG_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_SPLIT_PATH: str = os.getenv("GATEWAY_SYNC_SPLIT_PATH", "v1/images/generations").strip().strip("/")
# 图片编辑类（原纯 BYOK 直连，现走 BFF→网关，用户免 Key）：
# 扩展画面 / 编辑蒙版 / 标注涂鸦 / 打光面板 / 通用编辑（换装预处理等）。
# 同上：统一打 v1/images/generations，靠 body 里的 variant 字段区分具体编辑能力。
GATEWAY_SYNC_OUTPAINT_PATH: str = os.getenv("GATEWAY_SYNC_OUTPAINT_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_MASK_PATH: str = os.getenv("GATEWAY_SYNC_MASK_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_ANNOTATE_PATH: str = os.getenv("GATEWAY_SYNC_ANNOTATE_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_RELIGHT_PATH: str = os.getenv("GATEWAY_SYNC_RELIGHT_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_EDIT_PATH: str = os.getenv("GATEWAY_SYNC_EDIT_PATH", "v1/images/generations").strip().strip("/")
# ⭐ 2026-09-24 新增（baidu-wenxin 接入，规格书 §5.3）：上游能力档案开关，按能力粒度
#   控制「flovart params → wenxin:* 上游 body」的适配是否生效。
#   语法：PROFILE_<KIND大写下划线>=off|baidu；默认全 off —— off 时 adapt() 原样返回
#   params（逐字节等价，既有链路零影响，回归红线）。示例：PROFILE_REMOVE_BACKGROUND=baidu
UPSTREAM_PROFILES: dict[str, str] = {
    k.removeprefix("PROFILE_").lower().replace("_", "-"): v.strip().lower()
    for k, v in os.environ.items()
    if k.startswith("PROFILE_") and v.strip().lower() in ("off", "baidu")
}
# wenxin 新增能力的 sync 端点（与既有能力同构：统一 v1/images/generations，
# 靠 body.model=wenxin:* 区分；保留 env 覆盖口便于将来拆独立端点）。
GATEWAY_SYNC_DEWATERMARK_PATH: str = os.getenv("GATEWAY_SYNC_DEWATERMARK_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_REMOVETEXT_PATH: str = os.getenv("GATEWAY_SYNC_REMOVETEXT_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_ERASE_PATH: str = os.getenv("GATEWAY_SYNC_ERASE_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_BEAUTY_PATH: str = os.getenv("GATEWAY_SYNC_BEAUTY_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_FILTER_PATH: str = os.getenv("GATEWAY_SYNC_FILTER_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_RESTORE_PATH: str = os.getenv("GATEWAY_SYNC_RESTORE_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_SKETCH_PATH: str = os.getenv("GATEWAY_SYNC_SKETCH_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_TEXTREPLACE_PATH: str = os.getenv("GATEWAY_SYNC_TEXTREPLACE_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_BGREPLACE_PATH: str = os.getenv("GATEWAY_SYNC_BGREPLACE_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_RESTYLE_PATH: str = os.getenv("GATEWAY_SYNC_RESTYLE_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_REDRAW_PATH: str = os.getenv("GATEWAY_SYNC_REDRAW_PATH", "v1/images/generations").strip().strip("/")
GATEWAY_SYNC_SIMILAR_PATH: str = os.getenv("GATEWAY_SYNC_SIMILAR_PATH", "v1/images/generations").strip().strip("/")
# image-gen 的提交模式。
#
# ⭐⭐ 2026-09-15 实测改为默认 **sync**（此前默认 async，导致用户生图必失败）：
#   本网关（new-api 兼容层）的**图片模型只支持同步端点 `v1/images/generations`**。
#   而异步端点 `v1/video/generations` 是**视频任务语义**，网关会按 video 方式拼上游
#   URL → 图片模型打过去必然 `404 fail_to_fetch_task`（上游 Not Found）。
#   实测（用户 sk-，同一模型 gpt-image-2.5-flare）：
#     POST /v1/images/generations  → **200**，63.5s 真实出图（返回 b64_json）✅
#     POST /v1/video/generations   → 404 fail_to_fetch_task（上游 Not Found）❌
#   ⚠️ 除非网关为图片实现真正的异步任务端点，否则**不要改回 async**。
#   sync 模式下前端体验不变（仍是「提交 → 轮询 /api/tasks/{id}」），
#   只是 BFF 在后台阻塞等待网关出图（`_run_sync` + 后台任务，不占用前端连接）。
GATEWAY_IMAGE_GEN_MODE: str = _choice("GATEWAY_IMAGE_GEN_MODE", "sync", ("async", "sync"))
# ⭐ 2026-09-20 新增：Chatfire 风格「真异步」生图（Apifox 文档 oneapis/515490684e0）。
#   POST {submit_path}  body={model,prompt,image[]} → 202 {task_id,status=QUEUED,...}
#   GET  {submit_path}/{task_id} → 处理中 202 {status:QUEUED|IN_PROGRESS}（无 data）；
#                                  完成 200 {data:[{url|b64_json}],created,usage}（无 status）。
#   与 new-api 统一 tasks 端点（{type,params} 包裹体 + status==succeeded 判终态）不兼容，
#   tasks.py 单独分支（_submit_chatfire_async_image / _poll_chatfire_async_image）。
#   ⚠️ 网关对 POST /async/* 是盲透传（假模型也 202），查询才按 model 走渠道路由 ——
#   模型必须挂在用户分组的启用渠道下，否则查询 503 model_not_found。
GATEWAY_ASYNC_IMAGE_SUBMIT_PATH: str = os.getenv(
    "GATEWAY_ASYNC_IMAGE_SUBMIT_PATH", "async/v1/images/generations"
).strip().strip("/")
# 走 Chatfire 异步分支的模型（前缀匹配，逗号分隔，大小写不敏感）。
# 前端该模型的服务配置仍需 mode=async（params.mode 或管理台 image_model_modes）。
#
# ⭐ 2026-11-25：把 gpt-image / nano-banana 也纳入。原因不是「按模型名猜异步」——
#   异步与否仍由前端「请求方式」勾选（params.mode）决定，这里只决定 **异步时走哪个
#   协议**。网关 fork 的 async 端点（/async/v1/images/generations → 静态路由
#   /v1/images/generations/async）在 distributor 侧只放行 8001「高级自定义异步」
#   渠道；而统一 tasks 端点（v1/video/generations，体为 {type,params}）恰恰把 8001
#   排除在外。于是「只挂在 8001 渠道上的模型」一旦勾异步，旧走法必然 503/无任务号
#   （2026-11-25 生产实证：gpt-image-2 报「未指定模型名称」）。
#   这些模型在网关里只存在于 8001 渠道，只有图片异步协议能打到它。
GATEWAY_ASYNC_IMAGE_MODELS: list = [
    p.strip().lower()
    for p in os.getenv(
        "GATEWAY_ASYNC_IMAGE_MODELS",
        "doubao-seedream,gpt-image,nano-banana",
    ).split(",")
    if p.strip()
]
# 同步调用网关的阻塞超时（秒）：同步生成可能较长，给足余量（前端仍走轮询，BFF 内部 await）。
# 单 worker 下用异步 httpx 长超时不会阻塞事件循环，其他请求仍可并发处理。
GATEWAY_SYNC_TIMEOUT: int = _int("GATEWAY_SYNC_TIMEOUT", 300)
# 异步代理（提交/查询/取消）的 HTTP 超时（秒）。网关应快速 ACK（异步立即返回 task_id），
# 默认 60s 已留足排队校验余量。
GATEWAY_PROXY_TIMEOUT: int = _int("BFF_GATEWAY_PROXY_TIMEOUT", 60)

# ---------- 聊天补全代理（/api/chat/completions，走 new-api 网关，用户免 Key）----------
# 文本聊天 SSE 流式代理的 HTTP 超时（秒）。聊天可能较长，给足余量。
CHAT_STREAM_TIMEOUT: int = _int("BFF_CHAT_STREAM_TIMEOUT", 300)
# 前端未指定 model 时使用的默认聊天模型（需是网关已接入的模型名）。
# 留空则要求前端每次显式传 model；两者皆空 → 400。
CHAT_DEFAULT_MODEL: str = os.getenv("BFF_CHAT_DEFAULT_MODEL", "").strip()
# 引用图片（多模态）时使用的视觉模型：当聊天请求 messages 含 image 内容，
# 自动回退到此模型（即使前端传的是纯文本默认模型），避免纯文本模型吃图 400。
# 需是网关已接入的视觉模型名（如 gpt-4.1-mini / claude-sonnet-4-5）。
# 留空则不做自动切换，由前端显式传 vision 模型名。
CHAT_VISION_MODEL: str = os.getenv("BFF_CHAT_VISION_MODEL", "").strip()

# ---------- 第三方直连 Provider（绕过 new-api 网关，用于网关未接入的能力）----------
# 用途：new-api 网关未接入多视角 / 3D / 视频特效等能力时，BFF 直连第三方 API。
# 当前落地：wavespeed.ai（多角度 multi-angle）。
# ⚠️ Key 仅存 env，BFF 注入 Authorization header，绝不进代码、绝不暴露给前端。
WAVESPEED_API_KEY: str = os.getenv("WAVESPEED_API_KEY", "").strip()
WAVESPEED_BASE_URL: str = os.getenv("WAVESPEED_BASE_URL", "https://api.wavespeed.ai/api").rstrip("/")
# 多角度默认模型：FLUX Kontext Max Multi（多参考图上下文、主体一致性最强，$0.08/run）。
# 备选：wavespeed-ai/uno（角色/商品一致性 $0.05）、wavespeed-ai/flux-kontext-dev/multi。
WAVESPEED_MULTIANGLE_MODEL: str = os.getenv(
    "WAVESPEED_MULTIANGLE_MODEL", "wavespeed-ai/flux-kontext-max/multi").strip()
WAVESPEED_SPLIT_MODEL: str = os.getenv(
    "WAVESPEED_SPLIT_MODEL", "wavespeed-ai/qwen-image/layered").strip()
# 分层 Pro 模型（2026-09-21 接入，仅管理员可用）：字节 Seedream V5.0 Pro Layer Decomposition。
# 前端只发语义值 model:'pro'，BFF 在此映射真实模型 id —— 模型名永远不进前端。
# 参数形态与 qwen 不同：不吃 num_layers，吃 prompt/resolution/output_format（必须 png 保透明）。
# 价格 $0.765/次(1k/1.5k)、$1.53(2k)，约为 qwen 的 8~15 倍 —— 这是「仅管理员可见」的主因。
WAVESPEED_SPLIT_MODEL_PRO: str = os.getenv(
    "WAVESPEED_SPLIT_MODEL_PRO", "bytedance/seedream-v5.0-pro/layer-decomposition").strip()
WAVESPEED_SPLIT_PRO_RESOLUTION: str = os.getenv(
    "WAVESPEED_SPLIT_PRO_RESOLUTION", "1k").strip()  # 1k | 1.5k | 2k
# 高清放大模型（2026-10-21 接入）：网关 images 通道对 gemini 系模型
# （渠道 type=24）的 images/generations 转换只支持 imagen → convert_request_failed，
# 平台链路 upscale 改道 wavespeed 直连。备选：wavespeed-ai/real-esrgan（更便宜）。
WAVESPEED_UPSCALE_MODEL: str = os.getenv(
    "WAVESPEED_UPSCALE_MODEL", "wavespeed-ai/image-upscaler").strip()
WAVESPEED_TIMEOUT: int = _int("WAVESPEED_TIMEOUT", 300)            # 单次提交/轮询 HTTP 超时（秒）
WAVESPEED_POLL_INTERVAL: int = _int("WAVESPEED_POLL_INTERVAL", 2)  # 轮询间隔（秒）
WAVESPEED_POLL_MAX: int = _int("WAVESPEED_POLL_MAX", 120)          # 最大轮询次数（≈ MAX*INTERVAL 秒）
WAVESPEED_ENABLED: bool = bool(WAVESPEED_API_KEY)                  # 无 key 时 /readyz 提示但不崩

# SenseAudio TTS 直连（商汤，2026-10-20 接入）。
# 协议 = MiniMax t2a_v2 私有形态（非 OpenAI audio/speech），走不了网关渠道 → 照抄
# wavespeed 范式 BFF 直连。文档：https://docs.senseaudio.cn/api-reference/endpoint/tts/synthesize
# 模型（就 2 个）：sensenova-tts-2.0（推荐，支持克隆/文生音色）、senseaudio-tts-1.5-260319。
# 计费按合成字符数（上游套餐定音色可用范围，音色清单运行时从 /v1/get_voice 拉）。
SENSEAUDIO_API_KEY: str = os.getenv("SENSEAUDIO_API_KEY", "").strip()
SENSEAUDIO_BASE_URL: str = os.getenv("SENSEAUDIO_BASE_URL", "https://api.senseaudio.cn").rstrip("/")
SENSEAUDIO_TTS_MODEL: str = os.getenv("SENSEAUDIO_TTS_MODEL", "sensenova-tts-2.0").strip()
SENSEAUDIO_TIMEOUT: int = _int("SENSEAUDIO_TIMEOUT", 120)              # 单次合成 HTTP 超时（秒）
SENSEAUDIO_MAX_TEXT_CHARS: int = _int("SENSEAUDIO_MAX_TEXT_CHARS", 10000)  # 与上游文档一致
SENSEAUDIO_ENABLED: bool = bool(SENSEAUDIO_API_KEY)                # 无 key 时 TTS 能力 503，不崩
