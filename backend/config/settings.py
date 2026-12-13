"""应用配置 — 使用 os.getenv 读取 .env，对齐参考项目配置风格

参考项目用 os.getenv + 硬编码常量；这里统一用 os.getenv 承载更丰富的配置项。

安全提醒：
- DEBUG_MODE 默认 false，生产环境不该将 traceback/内部路径暴露给调用方；
- JWT_SECRET 为必填项（且不再是仓库中公开的默认值），缺失时启动即报错；
- 设 JWT_SECRET_INSECURE_OK=1 可以跳过检查，仅用于本地开发。
"""

import hashlib
import os
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

# 加载 .env 配置文件
load_dotenv()

# 项目根（config/ 的上一级）：相对上传路径统一锚定到这里，避免随启动 CWD 漂移
_BASE_DIR = Path(__file__).resolve().parent.parent


def _anchored_path(raw: str) -> str:
    p = Path(raw)
    return str(p if p.is_absolute() else _BASE_DIR / p)

# ---- 服务 ----
APP_HOST = os.getenv("APP_HOST", "0.0.0.0")
APP_PORT = int(os.getenv("APP_PORT", "8080"))
# CORS 允许的来源（逗号分隔，仅允许前端开发服务器）
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",")
    if origin.strip()
]

# ---- 上传（头像）----
AVATAR_DIR = _anchored_path(os.getenv("AVATAR_DIR", "uploads/avatars"))
AVATAR_URL_PREFIX = os.getenv("AVATAR_URL_PREFIX", "/uploads/avatars/")
MAX_AVATAR_SIZE = int(os.getenv("MAX_AVATAR_SIZE", str(2 * 1024 * 1024)))

# ---- JWT ----
# JWT_SECRET 为必填项，不提供仓库中公开的默认值；
# 早期版本曾内置固定默认密钥（现已从仓库历史清除），启动校验会按指纹拒绝。
JWT_SECRET = os.getenv("JWT_SECRET", "")

# 早期版本内置默认密钥的 SHA-256 指纹（刻意不重现明文），用于启动校验拒绝该已作废值
_BURNED_JWT_SECRET_SHA256 = (
    "307db649133770dc57dfa40ac63c8b861e1c7fe1274d45d06b903e558a1766ba"
)
JWT_EXPIRE_SECONDS = int(os.getenv("JWT_EXPIRE_SECONDS", "86400"))

# ---- AI ----
# 主用新名 ZHIPU_API_KEY；兼容旧部署仍读 AGNES_API_KEY（历史遗留：key 原本取自 Agnes 网关，现已切到智谱）
AGNES_API_KEY = os.getenv("AGNES_API_KEY", "")
ZHIPU_API_KEY = os.getenv("ZHIPU_API_KEY", "") or AGNES_API_KEY
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://apihub.agnes-ai.com/v1")
CHAT_MODEL = os.getenv("CHAT_MODEL", "agnes-2.5-flash")
ANALYZE_MODEL = os.getenv("ANALYZE_MODEL", "agnes-2.0-flash")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "text-embedding-3-small")

# ---- Embedding 独立后端（可选）----
# 对话/分析固定走上面的 OPENAI_BASE_URL + ZHIPU_API_KEY；向量化允许单独指向别的
# OpenAI 兼容服务（模力方舟 / 硅基流动的免费 bge-m3）。两者解耦，换 embedding
# 不会把对话模型一起带跑。
# 留空即回退主配置 —— 不填时行为与旧版完全一致，存量部署零改动。
# ⚠️ 换 embedding 模型 = 换向量空间：EMBEDDING_MODEL 与 RAG_EMBEDDING_DIM 必须
#    成对修改，且 RAG_BACKEND=chroma 时已有 collection 必须全量重建（维度不符会被
#    rag/embedding.py 的维度守卫直接拒绝；memory 后端无此问题，重启即清空）。
EMBEDDING_BASE_URL = os.getenv("EMBEDDING_BASE_URL", "") or OPENAI_BASE_URL
EMBEDDING_API_KEY = os.getenv("EMBEDDING_API_KEY", "") or ZHIPU_API_KEY

# ---- AI 调用护栏 ----
# 之前 ChatOpenAI / OpenAIEmbeddings 全部不设上限：输出无界、单请求无超时、
# 失败不重试，配额闸门只能限「次数」限不住「单次烧多少」，且网关挂起时会
# 长时间占住并发槽（concurrency 是进程内槽位，占住即对用户限流）。
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "60"))
# 上游失败时的**额外重试次数**（总尝试次数 = 1 + 本值），由 ai/retry.with_retry 执行
# 指数退避（0.8s→1.6s→3.2s，±25% 抖动）。
# ⚠️ 语义变更：此值原先直接交给 openai SDK 的 max_retries，SDK 重试与自研重试若同时
# 开启会**相乘**放大上游调用量，故 ai/llm.py 已把 SDK 重试统一关掉（max_retries=0），
# 本值现在只由 ai/retry 消费。
# 为什么要重试：Agnes 网关在模型过载时返回 429 + code 1305「该模型当前访问量过大」，
# 属持续数秒的瞬时故障；只重试 1 次（SDK 默认退避约 0.5s）几乎必然再失败，
# 表现为记账「解析失败」+ 对话直接报错。
LLM_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "2"))
# 重试累计等待上限（秒）：超预算就放弃重试、快速失败，避免把请求拖过前端 timeout
# （记账 60s / 对话 120s），也不该长时间占着 ai_concurrency 并发槽。
LLM_RETRY_TOTAL_BUDGET_SECONDS = float(os.getenv("LLM_RETRY_TOTAL_BUDGET_SECONDS", "8"))
# 按用途分档：对话要说人话给上限，结构化抽取输出短，超限会被截断成非法 JSON。
CHAT_MAX_TOKENS = int(os.getenv("CHAT_MAX_TOKENS", "1024"))
ANALYZE_MAX_TOKENS = int(os.getenv("ANALYZE_MAX_TOKENS", "1536"))
# SSE 心跳间隔（秒，整改 D3）：流式对话在上游沉默期间按此间隔发
# ``data: {"type":"heartbeat"}\n\n``，让中间代理与前端能区分「还在生成」与
# 「连接已死」。设 <= 0 关闭心跳（退化为只等不超时）。
# 取值权衡：太短会刷屏（每个心跳都是一次写 socket），太长则代理先超时
# （常见反代 60s 空闲断连，15s 留了 4 次余量）。
SSE_HEARTBEAT_SECONDS = float(os.getenv("SSE_HEARTBEAT_SECONDS", "15"))

# ---- 语音转写（STT）----
# 放在 AI 块之后：STT_BASE_URL / STT_API_KEY 引用上面的 OPENAI_BASE_URL / ZHIPU_API_KEY。
# Provider 可替换（ai/stt.py 注册表）：agnes 网关若不支持 /audio/transcriptions，
# 在 .env 中改 STT_BASE_URL 指向 OpenAI 官方或自建 faster-whisper 即可，代码零改动。
STT_ENABLED = os.getenv("STT_ENABLED", "true").lower() == "true"
STT_PROVIDER = os.getenv("STT_PROVIDER", "openai_whisper")
STT_MODEL = os.getenv("STT_MODEL", "whisper-1")
STT_BASE_URL = os.getenv("STT_BASE_URL", OPENAI_BASE_URL)   # 可独立覆盖
STT_API_KEY = os.getenv("STT_API_KEY", ZHIPU_API_KEY)       # 可独立覆盖
STT_TIMEOUT_SECONDS = int(os.getenv("STT_TIMEOUT_SECONDS", "30"))
STT_MAX_SECONDS = int(os.getenv("STT_MAX_SECONDS", "60"))       # 客户端录音上限（recorder.duration）
STT_MAX_SIZE_MB = int(os.getenv("STT_MAX_SIZE_MB", "5"))
STT_LOW_CONFIDENCE = float(os.getenv("STT_LOW_CONFIDENCE", "0.4"))  # 低于该值前端提示「请核对」
VOICE_RATE_LIMIT_PER_MIN = int(os.getenv("VOICE_RATE_LIMIT_PER_MIN", "5"))

# ---- 会员 ----
# 会员对话走的高级模型；未配置时回退 CHAT_MODEL（以 Agnes 平台实际可用模型为准），
# 在 .env 中按需开启：CHAT_MODEL_PREMIUM=agnes-2.5-pro
CHAT_MODEL_PREMIUM = os.getenv("CHAT_MODEL_PREMIUM", "")

# 权益矩阵：数值即口径，前端权益表从 GET /api/membership/status 动态取，不硬编码。
# tier 为生效等级（0=免费 1=会员）；会员过期由查询时惰性降级（docs/membership-plan.md §0）。
MEMBERSHIP_PLANS = {
    0: {
        "name": "免费版",
        "daily_chat": 10,
        "concurrency": 1,
        "daily_analyze": 2,
        "daily_bookkeeping": 5,
        "premium_model": False,
    },
    1: {
        "name": "会员",
        "daily_chat": 100,
        "concurrency": 3,
        "daily_analyze": 30,
        "daily_bookkeeping": 50,
        "premium_model": True,
    },
}

# ---- 充值/审批 ----
# 套餐目录：服务端唯一定价源，客户端只传套餐 ID（杜绝金额篡改）。
# price 用字符串承载 Decimal（金额全链路禁 float）；days 与会员兑换码同口径（叠加语义）。
RECHARGE_PLANS = {
    "month":   {"name": "月卡", "days": 30,  "price": "18.00"},
    "quarter": {"name": "季卡", "days": 90,  "price": "45.00"},
    "year":    {"name": "年卡", "days": 365, "price": "158.00"},
}
# 待支付订单有效期（秒）：超时由读/支付路径懒关闭，无定时任务（与会员惰性降级同思路）
RECHARGE_ORDER_TTL_SECONDS = int(os.getenv("RECHARGE_ORDER_TTL_SECONDS", "900"))
# 风控阈值：单笔金额 ≥ 单笔阈值，或当日累计（已支付+待审批）≥ 累计阈值 → 支付后转人工审批。
# 阈值不下发前端（防止探测后拆单绕过），用户端只展示"大额订单需人工审核"的通用文案。
RECHARGE_MANUAL_REVIEW_AMOUNT = os.getenv("RECHARGE_MANUAL_REVIEW_AMOUNT", "100")
RECHARGE_DAILY_REVIEW_AMOUNT = os.getenv("RECHARGE_DAILY_REVIEW_AMOUNT", "200")
# 幂等/防刷：同一用户进行中（待支付）订单上限；创建订单频率；模拟支付连续失败冷却
RECHARGE_MAX_PENDING_ORDERS = int(os.getenv("RECHARGE_MAX_PENDING_ORDERS", "1"))
RECHARGE_RATE_MAX_CREATE = int(os.getenv("RECHARGE_RATE_MAX_CREATE", "3"))
RECHARGE_RATE_WINDOW_SECONDS = int(os.getenv("RECHARGE_RATE_WINDOW_SECONDS", "60"))
RECHARGE_PAY_FAIL_LIMIT = int(os.getenv("RECHARGE_PAY_FAIL_LIMIT", "5"))
RECHARGE_PAY_FAIL_COOLDOWN_SECONDS = int(os.getenv("RECHARGE_PAY_FAIL_COOLDOWN_SECONDS", "900"))
# 支付回调 HMAC 密钥：回调是充值链路唯一能推进订单到「已支付/待审批」的闸口，
# 密钥只在服务端（客户端拿不到 → 无法伪造"支付成功"）。未配置时从 JWT_SECRET 派生
# （每个部署唯一、不入仓库）；生产环境建议在 .env 中显式设置独立随机值。
RECHARGE_CALLBACK_SECRET = os.getenv("RECHARGE_CALLBACK_SECRET", "")
# 模拟收银台第一道闸门：默认关闭。该端点由**服务端**用回调密钥自签事件，
# 任何登录用户调用都能把自己的订单推到已支付——本质是「免费充值」。
# ⚠️ 单独开它无效：端点要求本项与 DEBUG_MODE **同时**为真才生效（services/recharge.mock_pay），
# 因为本仓库 .env 就显式开过这项，单开关防护已经不可靠。真实渠道接入后由
# 第三方收银台 + /callback 替代。
RECHARGE_MOCK_PAY_ENABLED = os.getenv("RECHARGE_MOCK_PAY_ENABLED", "false").lower() == "true"

# ---- 部署形态 ----
# 单 worker 前提守卫（整改 D1 方案 A）。配额/并发槽/限流/FAQ 内存索引/画像缓存
# 都是进程内状态，多 worker 时各算各的。默认 false = 只记 warning 不阻断（不改变
# 现有部署的启动行为）；置为 true 后启动时检测到多 worker 直接拒绝启动。
WORKER_CONCURRENCY_LOCK = os.getenv("WORKER_CONCURRENCY_LOCK", "false").lower() == "true"

# ---- 限流后端 ----
# REDIS_URL 留空（默认）= 进程内滑动窗口，单 worker 口径，行为与旧版完全一致；
# 多 worker / 多副本部署时设置（如 redis://localhost:6379/0），邀请创建/接受、
# 登录三桶、CSV 导出三处限流自动切到 Redis 共享计数（utils/throttle.py 的
# RedisSlidingWindowRateLimiter / RedisLoginThrottle），各 worker 不再各算各的。
# redis 未安装时自动回退进程内并记 warning（不阻断启动；生产多 worker 必须装
# redis，requirements.txt 已按可选依赖声明）。
REDIS_URL = os.getenv("REDIS_URL", "")

# ---- 对话记忆 ----
MAX_HISTORY_TOKENS = int(os.getenv("MAX_HISTORY_TOKENS", "2000"))
KEEP_RECENT_MESSAGES = int(os.getenv("KEEP_RECENT_MESSAGES", "6"))

# ---- 上下文统一预算（整改 D5）----
# system prompt 的全部注入块（日期锚点 / 财务数据 / 画像 / FAQ / 财务知识 RAG）
# 共享这一份额度，含基础约束与分隔标记。单位与 MAX_HISTORY_TOKENS 同口径
# （中文 1 字 ≈ 1 token 的保守估算），裁剪策略见 ai/context_budget.py。
# 历史窗口的 MAX_HISTORY_TOKENS 是独立的一份，两者相加才是整轮请求的上下文量。
CONTEXT_TOTAL_TOKEN_BUDGET = int(os.getenv("CONTEXT_TOTAL_TOKEN_BUDGET", "4000"))

# ---- FAQ 检索 ----
FAQ_TOP_K = int(os.getenv("FAQ_TOP_K", "3"))
# ⚠️ 口径：这是**原始余弦**阈值（值域 [-1,1]，实际有效区间约 0.2~0.9），不是归一化值。
# 历史 bug：_cosine() 返回 (cos+1)/2 归一化到 [0,1]，而阈值也写 0.5，等价于
# 「原始余弦 ≥ 0 即通过」，过滤形同虚设、top_k 退化成「任意 3 条」。
# 现已改为用原始余弦比较，此处默认值 0.45 对应归一化 0.725。
FAQ_SIMILARITY_THRESHOLD = float(os.getenv("FAQ_SIMILARITY_THRESHOLD", "0.45"))
# 关键词降级模式的命中阈值：低于此分直接丢弃，避免「有一个字重合」就返回噪音条目
# （实测「这个怎么弄」靠一个「么」字能命中「什么是储蓄率」得 0.2 分）。
# 只作用于 Embedding 不可用时的降级路径，不影响正常向量检索。
# 取值依据见 docs/AI模块优化实施方案_P0-P2.md §4.6：无评测基线时不要往上调。
FAQ_KEYWORD_MIN_SCORE = float(os.getenv("FAQ_KEYWORD_MIN_SCORE", "0.3"))
# query→向量 的进程内 LRU 缓存条目数：FAQ 问题重复率极高（"怎么记账"会被反复问），
# 命中即省一次 Embedding 调用（真金白银），进程内即可，索引重建后自然失效。
FAQ_QUERY_CACHE_SIZE = int(os.getenv("FAQ_QUERY_CACHE_SIZE", "256"))
# 对话链路是否把 FAQ 命中注入 system prompt
# （见 ai/faq_retriever.build_knowledge_block_with_sources）。
FAQ_INJECT_ENABLED = os.getenv("FAQ_INJECT_ENABLED", "true").lower() == "true"
# GET /faq/search 的 per-user 滑动窗口限流（次/分钟）：cache miss 即一次 Embedding 计费，
# 认证用户可无限刷 /faq/search 放大成本（审查报告 P0-4），需独立成本防护（口径同语音限流）。
FAQ_RATE_LIMIT_PER_MIN = int(os.getenv("FAQ_RATE_LIMIT_PER_MIN", "30"))
# POST /bookkeeping 的 dryRun=true 预览请求限流（次/分钟）。
# 预览只解析不入账，故**不计入 daily_bookkeeping 配额**（否则「预览 + 确认」一次记账
# 要扣 2 次额度，免费档 daily_bookkeeping=5 实际只剩 2.5 次）。但预览仍会真实调用
# 一次 LLM 解析，不是免费操作，故用独立滑动窗口限流防刷（口径同 FAQ / 语音限流）。
BK_PREVIEW_RATE_LIMIT_PER_MIN = int(os.getenv("BK_PREVIEW_RATE_LIMIT_PER_MIN", "20"))
# 记账预览结果缓存：dryRun 预览已真实跑过一次 LLM 解析，确认时按 previewId 读回同一份
# Parsed，**省掉第二次模型调用**（确认请求从「1 次 LLM + 若干 DB」降到「若干 DB」）。
# TTL 与弱幂等窗口（find_recent_by_dedup 的 300s）对齐：超过这个窗口，用户重发同一条
# 消息本就该重新解析。容量上限防「只预览不确认」的请求把进程内存撑大。
BK_PREVIEW_CACHE_TTL_SECONDS = int(os.getenv("BK_PREVIEW_CACHE_TTL_SECONDS", "300"))
BK_PREVIEW_CACHE_MAX_ENTRIES = int(os.getenv("BK_PREVIEW_CACHE_MAX_ENTRIES", "500"))
# 低于该 confidence 的记账条目在响应里给出「请核对」提示（不阻断入账）
BK_LOW_CONFIDENCE = float(os.getenv("BK_LOW_CONFIDENCE", "0.5"))

# ---- 用户财务画像 ----
# 触发口径（方案 C2 默认）：存在连续 PROFILE_REQUIRED_DAYS 个自然日的窗口、
# 每天至少 1 条 status=1 记录即具备资格；资格一旦达成不因后续断记消失。
# 统计窗口 = 生成日往前 PROFILE_WINDOW_DAYS 天（不足则取全部记账史）。
PROFILE_REQUIRED_DAYS = int(os.getenv("PROFILE_REQUIRED_DAYS", "30"))
PROFILE_WINDOW_DAYS = int(os.getenv("PROFILE_WINDOW_DAYS", "90"))
# 自动刷新周期：生效画像超过该天数后由每日任务重算（版本 +1，旧行归档）
PROFILE_REFRESH_DAYS = int(os.getenv("PROFILE_REFRESH_DAYS", "30"))
# 每日任务开关与时刻（Asia/Shanghai）。默认关闭，灰度时在 .env 打开；
# 未安装 APScheduler 时同样只是少一项增强，不影响服务启动（同 tasks/purge.py）。
PROFILE_JOB_ENABLED = os.getenv("PROFILE_JOB_ENABLED", "false").lower() == "true"
PROFILE_JOB_HOUR = int(os.getenv("PROFILE_JOB_HOUR", "3"))
PROFILE_JOB_MINUTE = int(os.getenv("PROFILE_JOB_MINUTE", "30"))
# 单轮任务处理上限：画像生成每人 1 次 LLM 调用，上限即单轮成本护栏
PROFILE_BATCH_PER_RUN = int(os.getenv("PROFILE_BATCH_PER_RUN", "50"))
# 生成中状态（status=0）的租约：超过该时长仍未完成，视为进程崩溃并转为失败重试。
# 必须大于单次统计 + LLM 重试的最坏耗时，默认 10 分钟。
PROFILE_GENERATION_LEASE_SECONDS = int(os.getenv("PROFILE_GENERATION_LEASE_SECONDS", "600"))
# 失败重试：指数退避（分钟），重试次数用尽置死（status=2 且不再自动重试）
PROFILE_MAX_RETRY = int(os.getenv("PROFILE_MAX_RETRY", "3"))
PROFILE_RETRY_BACKOFF_MINUTES = [10, 60, 360]
# 手动刷新冷却（小时）：按 generated_by=1 的当日记录判重，DB 时钟口径
PROFILE_MANUAL_COOLDOWN_HOURS = int(os.getenv("PROFILE_MANUAL_COOLDOWN_HOURS", "24"))
# 对话注入开关（灰度）：关闭时对话链路完全无画像块
PROFILE_INJECT_ENABLED = os.getenv("PROFILE_INJECT_ENABLED", "false").lower() == "true"
# 画像进程内 TTL 缓存：命中时聊天路径零 DB 查询；未命中一次索引点查
PROFILE_CACHE_TTL_SECONDS = int(os.getenv("PROFILE_CACHE_TTL_SECONDS", "600"))
PROFILE_CACHE_MAX_ENTRIES = int(os.getenv("PROFILE_CACHE_MAX_ENTRIES", "1000"))

# ---- 财务知识 RAG（M3）----
# 后端选择：memory（默认，进程内，重启即丢，开发/回滚用）| chroma（持久化，
# 仅单进程；docs/RAG向量数据库接入方案.md §3.3）| qdrant（多实例，P2）。
RAG_BACKEND = os.getenv("RAG_BACKEND", "memory")
RAG_COLLECTION = os.getenv("RAG_COLLECTION", "kb_chunks_v1")
# ⚠️ 必须与 EMBEDDING_MODEL 实际返回维度一致，且必须成对修改。
# 已于 2026-11-05 用 scripts/rag_probe_dim.py 实测：BAAI/bge-m3 → 1024 维
# （原 embedding-3 为 2048 维，但该模型 0.5 元/百万 token，已弃用）。
# 换模型后必须重跑该脚本并把结果同时写回这里与 .env，否则写入/查询会被
# rag/embedding.py 的维度守卫拒绝。启动时另与后端 collection size 比对，
# 不一致只禁用向量后端并降级关键词检索，不阻断服务。
RAG_EMBEDDING_DIM = int(os.getenv("RAG_EMBEDDING_DIM", "1024"))
# 检索：候选 top_k*multiplier，阈值用**原始余弦**（口径同 FAQ_SIMILARITY_THRESHOLD，
# 勿改回归一化值）；kb 块独立阈值，用评测集调参后再改。
RAG_TOP_K = int(os.getenv("RAG_TOP_K", "3"))
RAG_CANDIDATE_MULTIPLIER = int(os.getenv("RAG_CANDIDATE_MULTIPLIER", "4"))
RAG_SCORE_THRESHOLD = float(os.getenv("RAG_SCORE_THRESHOLD", "0.45"))
RAG_KEYWORD_MIN_SCORE = float(os.getenv("RAG_KEYWORD_MIN_SCORE", "0.3"))
RAG_SEARCH_TIMEOUT_SECONDS = float(os.getenv("RAG_SEARCH_TIMEOUT_SECONDS", "2"))
# 切分（中文按字符计）
RAG_CHUNK_SIZE = int(os.getenv("RAG_CHUNK_SIZE", "500"))
RAG_CHUNK_OVERLAP = int(os.getenv("RAG_CHUNK_OVERLAP", "80"))
RAG_CHUNK_MIN = int(os.getenv("RAG_CHUNK_MIN", "50"))
RAG_MAX_CHUNKS_PER_ENTRY = int(os.getenv("RAG_MAX_CHUNKS_PER_ENTRY", "500"))
# 入库：批大小 / outbox 轮询间隔 / 重试上限；写后即同步失败进 outbox 重试
RAG_EMBED_BATCH = int(os.getenv("RAG_EMBED_BATCH", "32"))
RAG_SYNC_INTERVAL_SECONDS = int(os.getenv("RAG_SYNC_INTERVAL_SECONDS", "30"))
RAG_SYNC_MAX_RETRY = int(os.getenv("RAG_SYNC_MAX_RETRY", "5"))
# outbox 领取租约（秒）：任务被领取（status 0→1）时把 ``next_retry_at`` 写成
# 「now + 本值」作为租约到期时间；超过它仍是 status=1，说明领取它的进程已崩溃
# （重启/OOM/异常退出），由 ``crud.kb.reclaim_stale_claims`` 放回待处理。
# ⚠️ 必须显著大于单批 process_due_tasks 的耗时（含 Embedding 网络调用）：
#    租约越短，正常处理中的任务越容易被回收并重复执行一遍（幂等，但白烧配额）。
RAG_SYNC_LEASE_SECONDS = int(os.getenv("RAG_SYNC_LEASE_SECONDS", "600"))
# outbox 告警阈值（M4）：每轮轮询后核对一次积压，超阈值只记 warning 日志，
# 由日志平台转告警——不阻断轮询、不影响写路径（积压 ≠ 故障，可能是 Embedding 慢）。
RAG_OUTBOX_PENDING_ALERT = int(os.getenv("RAG_OUTBOX_PENDING_ALERT", "100"))
RAG_OUTBOX_FAILED_ALERT = int(os.getenv("RAG_OUTBOX_FAILED_ALERT", "1"))
# faq 双写新向量后端（P1，方案 §4.4/§10.2 D3）：默认关闭。
# 开启后管理员增删改 FAQ 会额外入队一条 faq 向量任务（doc_type="faq"），
# 与 kb 条目共用向量库、按 doc_type 隔离；读路径仍走 faq_retriever 内存索引，
# 直到「切读」上线（切读需影子对比，不在本开关范围内）。
RAG_FAQ_DUAL_WRITE_ENABLED = os.getenv(
    "RAG_FAQ_DUAL_WRITE_ENABLED", "false"
).lower() == "true"
# faq 切读（P1 收尾）：true 时 /faq/search 与对话 FAQ 块改走向量库
# （doc_type=faq），失败/空结果自动回落内存索引。前置条件：
#   1. RAG_FAQ_DUAL_WRITE_ENABLED 已开且 FAQ 已全量入向量库；
#   2. 跑过影子对比（RAG_FAQ_SHADOW_ENABLED）确认两路一致性。
# 默认 false，保持重构前行为；可随时关回内存索引。
RAG_FAQ_READ_ENABLED = os.getenv(
    "RAG_FAQ_READ_ENABLED", "false"
).lower() == "true"
# 影子对比：切读开启时额外跑一次内存检索，只记日志（命中集合重叠度），
# 不影响返回结果。验证期打开，稳定后关闭。默认 false 避免双倍 CPU。
RAG_FAQ_SHADOW_ENABLED = os.getenv(
    "RAG_FAQ_SHADOW_ENABLED", "false"
).lower() == "true"
# 对话注入开关（灰度）：关闭时对话链路完全无 kb 知识块
KB_INJECT_ENABLED = os.getenv("KB_INJECT_ENABLED", "false").lower() == "true"

# ---- 清理任务 ----
PURGE_INTERVAL_HOURS = int(os.getenv("PURGE_INTERVAL_HOURS", "6"))
PURGE_DELAY_DAYS = int(os.getenv("PURGE_DELAY_DAYS", "7"))

# 会话保留期（D9）：`updated_at` 早于 N 天且**未软删**的会话连消息一起物理清掉。
# 与 PURGE_DELAY_DAYS 是两条独立语义——后者是「用户主动删除后的反悔窗口」，
# 本项是「不删也留不住」的存储上限。设 0 或负数 = 关闭（误配 0 不能清空全表）。
SESSION_RETENTION_DAYS = int(os.getenv("SESSION_RETENTION_DAYS", "180"))

# ---- 家庭共享账本 ----
# 默认关闭：数据库迁移完成并由运维显式开启后，家庭账本接口才可用。
FAMILY_LEDGER_ENABLED = os.getenv("FAMILY_LEDGER_ENABLED", "false").lower() == "true"
FAMILY_LEDGER_MAX_MEMBERS = int(os.getenv("FAMILY_LEDGER_MAX_MEMBERS", "10"))
FAMILY_LEDGER_INVITE_TTL_SECONDS = int(os.getenv("FAMILY_LEDGER_INVITE_TTL_SECONDS", str(7 * 24 * 3600)))
FAMILY_LEDGER_COPY_MAX_MONTHS = int(os.getenv("FAMILY_LEDGER_COPY_MAX_MONTHS", "12"))
FAMILY_LEDGER_COPY_MAX_RECORDS = int(os.getenv("FAMILY_LEDGER_COPY_MAX_RECORDS", "5000"))

# ---- 调试 ----
# 生产部署默认 false；设为 true 后 500 响应会携带 traceback / 内部路径，
# 仅供本地调试使用。开发环境可 .env 中显式 DEBUG_MODE=true。
DEBUG_MODE = os.getenv("DEBUG_MODE", "false").lower() == "true"


# ---- 启动后安全校验 ----
def _validate_security() -> None:
    """JWT_SECRET 缺失/过短/使用仓库公开默认值 → 启动即报错。

    开发环境如需跳过校验，设置环境变量 JWT_SECRET_INSECURE_OK=1。
    """
    global JWT_SECRET
    insecure_ok = os.getenv("JWT_SECRET_INSECURE_OK", "").lower() in ("1", "true", "yes")
    weak_defaults = {"secret", "changeme", "dev-insecure-secret-please-change-me"}
    if not JWT_SECRET:
        if insecure_ok:
            # 必须直接给模块常量赋值：JWT_SECRET 在模块导入时已读取为空串，
            # 仅回写 os.environ 不会生效，security.py 会用空密钥签发 token。
            JWT_SECRET = "dev-insecure-secret-please-change-me"
            return
        raise RuntimeError(
            "JWT_SECRET 未设置：请在 .env 中提供一个至少 32 位的随机字符串。\n"
            "开发环境如需跳过检查，设置环境变量 JWT_SECRET_INSECURE_OK=1。"
        )
    burned_fingerprint = hashlib.sha256(JWT_SECRET.encode("utf-8")).hexdigest()
    if (
        JWT_SECRET in weak_defaults
        or len(JWT_SECRET) < 32
        or burned_fingerprint == _BURNED_JWT_SECRET_SHA256
    ):
            if not insecure_ok:
                raise RuntimeError(
                    "JWT_SECRET 强度不足：不允许使用仓库公开默认值或小于 32 位的字符串。\n"
                    "开发环境如需跳过检查，设置环境变量 JWT_SECRET_INSECURE_OK=1。"
                )


_validate_security()

# ---- 充值回调密钥兜底（必须在 _validate_security() 之后）----
# JWT_SECRET 可能在上面的启动校验里才被赋予开发兜底值，派生放在这里才能拿到最终值；
# 显式配置了 RECHARGE_CALLBACK_SECRET 的部署不受影响。
if not RECHARGE_CALLBACK_SECRET:
    RECHARGE_CALLBACK_SECRET = f"recharge-callback:{JWT_SECRET}"

# ---- 预算预警（P1）----
# 预算预警扫描任务（灰度开关，默认关闭）：每日 BUDGET_ALERT_JOB_HOUR:MINUTE 一轮，
# 对所有生效预算现算执行率，level>=1 的写 budget_alert_logs（uk 去重不刷屏）。
# 未安装 APScheduler 时仅少一项增强，不影响服务启动（口径同画像任务）。
BUDGET_ALERT_JOB_ENABLED = os.getenv("BUDGET_ALERT_JOB_ENABLED", "false").lower() == "true"
BUDGET_ALERT_JOB_HOUR = int(os.getenv("BUDGET_ALERT_JOB_HOUR", "8"))
BUDGET_ALERT_JOB_MINUTE = int(os.getenv("BUDGET_ALERT_JOB_MINUTE", "0"))

# ---- Agent 编排（P0）----
# 单 Agent + 确定性工具层。阈值决定「自动入账 / 确认 / 追问」，全部可用环境变量覆盖。
# 金额一律 Decimal（records.amount 是 Numeric(10,2)，禁止 float 比较）。
AGENT_ENABLED = os.getenv("AGENT_ENABLED", "true").lower() == "true"
AGENT_AUTO_CONFIRM_AMOUNT = Decimal(os.getenv("AGENT_AUTO_CONFIRM_AMOUNT", "200"))
AGENT_HARD_CONFIRM_AMOUNT = Decimal(os.getenv("AGENT_HARD_CONFIRM_AMOUNT", "2000"))
# 单次超过 N 笔必须确认；单条消息最多 M 笔（与现有记账链上限一致）
AGENT_CONFIRM_BATCH = int(os.getenv("AGENT_CONFIRM_BATCH", "3"))
AGENT_MAX_BATCH = int(os.getenv("AGENT_MAX_BATCH", "10"))
# 置信度：低于 clarify 走确认卡，低于 reject 直接追问不写库
AGENT_CLARIFY_CONFIDENCE = float(os.getenv("AGENT_CLARIFY_CONFIDENCE", "0.8"))
AGENT_REJECT_CONFIDENCE = float(os.getenv("AGENT_REJECT_CONFIDENCE", "0.5"))
# 单轮计划最多步骤 / 单 run 最多工具调用
AGENT_MAX_STEPS = int(os.getenv("AGENT_MAX_STEPS", "4"))
AGENT_MAX_TOOL_CALLS = int(os.getenv("AGENT_MAX_TOOL_CALLS", "6"))
# 确认令牌与追问草稿有效期
AGENT_CONFIRM_TTL_SECONDS = int(os.getenv("AGENT_CONFIRM_TTL_SECONDS", "300"))
AGENT_RUN_TTL_MINUTES = int(os.getenv("AGENT_RUN_TTL_MINUTES", "30"))
# 软删可恢复窗口（P1 撤销工具用）
AGENT_UNDO_TTL_DAYS = int(os.getenv("AGENT_UNDO_TTL_DAYS", "7"))

# ---- 管理助手 AI（admin 对话式批量管理）----
ADMIN_ASSISTANT_ENABLED = os.getenv("ADMIN_ASSISTANT_ENABLED", "true").lower() == "true"
# 可选：单独指定管理助手使用的分析模型；留空回退 ANALYZE_MODEL
ADMIN_ASSISTANT_MODEL = os.getenv("ADMIN_ASSISTANT_MODEL", "")
# 批量上限（硬上限，超过不截断而是让管理员收窄条件）
ADMIN_ASSISTANT_MAX_EMAIL_TARGETS = int(os.getenv("ADMIN_ASSISTANT_MAX_EMAIL_TARGETS", "200"))
ADMIN_ASSISTANT_MAX_BAN_TARGETS = int(os.getenv("ADMIN_ASSISTANT_MAX_BAN_TARGETS", "100"))
ADMIN_ASSISTANT_MAX_UNBAN_TARGETS = int(os.getenv("ADMIN_ASSISTANT_MAX_UNBAN_TARGETS", "100"))
ADMIN_ASSISTANT_MAX_SCAN_USERS = int(os.getenv("ADMIN_ASSISTANT_MAX_SCAN_USERS", "5000"))
# 速率/日限额
ADMIN_ASSISTANT_EMAIL_DAILY_LIMIT = int(os.getenv("ADMIN_ASSISTANT_EMAIL_DAILY_LIMIT", "1000"))
ADMIN_ASSISTANT_EMAIL_PER_RECIPIENT_DAILY = int(
    os.getenv("ADMIN_ASSISTANT_EMAIL_PER_RECIPIENT_DAILY", "3")
)
ADMIN_ASSISTANT_RATE_MESSAGES_PER_MIN = int(
    os.getenv("ADMIN_ASSISTANT_RATE_MESSAGES_PER_MIN", "10")
)
ADMIN_ASSISTANT_RATE_TASKS_PER_HOUR = int(
    os.getenv("ADMIN_ASSISTANT_RATE_TASKS_PER_HOUR", "5")
)
ADMIN_ASSISTANT_CONCURRENT_TASKS = int(os.getenv("ADMIN_ASSISTANT_CONCURRENT_TASKS", "1"))
# 确认/执行
ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS = int(
    os.getenv("ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS", "600")
)
ADMIN_ASSISTANT_TASK_POLL_SECONDS = int(os.getenv("ADMIN_ASSISTANT_TASK_POLL_SECONDS", "2"))
ADMIN_ASSISTANT_TASK_LEASE_SECONDS = int(
    os.getenv("ADMIN_ASSISTANT_TASK_LEASE_SECONDS", "120")
)
ADMIN_ASSISTANT_ITEM_BATCH_SIZE = int(os.getenv("ADMIN_ASSISTANT_ITEM_BATCH_SIZE", "10"))
ADMIN_ASSISTANT_EMAIL_CONCURRENCY = int(os.getenv("ADMIN_ASSISTANT_EMAIL_CONCURRENCY", "3"))
ADMIN_ASSISTANT_RETRY_MAX = int(os.getenv("ADMIN_ASSISTANT_RETRY_MAX", "3"))
ADMIN_ASSISTANT_AUTO_UNBAN_INTERVAL_SECONDS = int(
    os.getenv("ADMIN_ASSISTANT_AUTO_UNBAN_INTERVAL_SECONDS", "60")
)
# 临时封禁最长天数；缺省永久
ADMIN_ASSISTANT_BAN_MAX_DAYS = int(os.getenv("ADMIN_ASSISTANT_BAN_MAX_DAYS", "3650"))
# 高危密码失败锁定
ADMIN_ASSISTANT_PASSWORD_MAX_FAILS = int(
    os.getenv("ADMIN_ASSISTANT_PASSWORD_MAX_FAILS", "5")
)
ADMIN_ASSISTANT_PASSWORD_LOCK_SECONDS = int(
    os.getenv("ADMIN_ASSISTANT_PASSWORD_LOCK_SECONDS", "900")
)
# 权限默认回退：显式配置为空时，role=1 管理员拥有全部工具权限
ADMIN_ASSISTANT_DEFAULT_PERMISSIONS = tuple(
    p.strip()
    for p in os.getenv(
        "ADMIN_ASSISTANT_DEFAULT_PERMISSIONS",
        "assistant.use,assistant.email.send,assistant.user.ban,assistant.user.unban,"
        "assistant.task.read,assistant.task.cancel,assistant.task.retry,"
        "assistant.template.manage,assistant.permission.manage,assistant.audit.read",
    ).split(",")
    if p.strip()
)
# 审计/明细保留（天）；MVP 默认不自动清理，保留配置供 P1 使用
ADMIN_ASSISTANT_AUDIT_RETENTION_DAYS = int(
    os.getenv("ADMIN_ASSISTANT_AUDIT_RETENTION_DAYS", "365")
)
ADMIN_ASSISTANT_TASK_RETENTION_DAYS = int(
    os.getenv("ADMIN_ASSISTANT_TASK_RETENTION_DAYS", "180")
)

# ---- SMTP（批量邮件）----
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USER or "no-reply@example.com")
SMTP_FROM_NAME = os.getenv("SMTP_FROM_NAME", "记账本")
SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "true").lower() == "true"
SMTP_USE_SSL = os.getenv("SMTP_USE_SSL", "false").lower() == "true"
SMTP_TIMEOUT_SECONDS = int(os.getenv("SMTP_TIMEOUT_SECONDS", "10"))
# 未配置 SMTP_HOST 默认进入 dry-run（演示/开发）；生产显式设 false 且配好 SMTP。
ADMIN_EMAIL_DRY_RUN = os.getenv(
    "ADMIN_EMAIL_DRY_RUN", "true" if not SMTP_HOST else "false"
).lower() == "true"

