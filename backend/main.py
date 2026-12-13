"""FastAPI 应用入口 — 对齐参考项目 toutiao_backend 的 main.py 风格

启动方式：
    uvicorn main:app --reload
"""

import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from config.settings import CORS_ORIGINS, DEBUG_MODE
from routers import (
    admin,
    admin_assistant,
    agent as agent_router,
    ai,
    budgets,
    category,
    kb,
    ledger,
    membership,
    record,
    recharge,
    statistics,
    user,
)
from utils.exception_handlers import register_exception_handlers
from utils.response import success_response
from utils.worker_guard import assert_single_worker

logger = logging.getLogger(__name__)

# 项目根（本文件所在目录）：uploads 相关路径一律锚定到这里，
# 之前用相对路径挂载/落盘，uvicorn 换个 CWD 启动就 404 或写错位置
BASE_DIR = Path(__file__).resolve().parent

# Windows 控制台默认 GBK，日志里的 emoji（📊 等）会触发 UnicodeEncodeError。
# 统一切到 UTF-8 且不可编码字符降级为占位符，保证日志永不中断业务流程。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


@asynccontextmanager
async def lifespan(_: FastAPI):
    # 前置条件：配额/并发槽/限流/FAQ 索引/画像缓存均为进程内状态，
    # 多 worker 会各算各的（同一用户可绕过并发上限、配额翻倍）。
    # WORKER_CONCURRENCY_LOCK=true 时检测到多 worker 直接拒绝启动。
    assert_single_worker()

    # 启动兜底：FAQ 内存向量索引随进程重启清空，这里先装填关键词索引
    # （零 API 成本），语义索引仍由管理员调 /api/ai/faq/rebuild 全量重建。
    try:
        from ai import faq_retriever
        from config.db_config import AsyncSessionLocal
        from crud import ai as ai_crud

        async with AsyncSessionLocal() as session:
            rows = await ai_crud.list_faq(session)
            count = await faq_retriever.ensure_index(rows)
            logger.info("startup: FAQ keyword index loaded, %d rows", count)
    except Exception:
        logger.exception("startup: FAQ index preload failed (FAQ 检索暂不可用)")

    # 软删物理清理（可选依赖）：APScheduler 未安装时返回 False，仅少一项增强，
    # 不影响服务启动。
    try:
        from tasks.purge import start_scheduler

        if start_scheduler():
            logger.info("startup: purge scheduler enabled")
    except Exception:
        logger.exception("startup: purge scheduler 启动异常（不影响服务）")

    # 财务画像每日任务（M2）：默认 PROFILE_JOB_ENABLED=false，灰度时在 .env 打开；
    # 未安装 APScheduler 同样只是少一项增强，不影响服务启动。
    try:
        from tasks.profile import start_profile_scheduler

        if start_profile_scheduler():
            logger.info("startup: profile scheduler enabled")
    except Exception:
        logger.exception("startup: profile scheduler 启动异常（不影响服务）")

    # 预算预警每日扫描（P1）：默认 BUDGET_ALERT_JOB_ENABLED=false；查询侧预警
    # 级别（/budgets 的 level 字段）实时现算，不依赖本任务——任务只负责把提醒
    # 落到预警中心（budget_alert_logs）供用户回看。
    try:
        from tasks.budget import start_budget_alert_scheduler

        if start_budget_alert_scheduler():
            logger.info("startup: budget alert scheduler enabled")
    except Exception:
        logger.exception("startup: budget alert scheduler 启动异常（不影响服务）")

    # 知识索引 outbox 轮询（M3）：写后即同步是主路径，轮询是失败重试兜底
    try:
        from tasks.rag_sync import start_rag_sync_scheduler

        if start_rag_sync_scheduler():
            logger.info("startup: rag sync scheduler enabled")
    except Exception:
        logger.exception("startup: rag sync scheduler 启动异常（不影响服务）")

    # 管理助手批量任务 + 到期解封（规划 §4.5）：默认开启；APScheduler 缺失时只 warning。
    try:
        from tasks.admin_tasks import start_admin_task_scheduler

        if start_admin_task_scheduler():
            logger.info("startup: admin task scheduler enabled")
    except Exception:
        logger.exception("startup: admin task scheduler 启动异常（不影响服务）")

    # 管理助手内置模板（封禁/解封/会员到期）：幂等写入，失败不阻断启动。
    try:
        from config.db_config import AsyncSessionLocal
        from services.admin_email import ensure_seed_templates

        async with AsyncSessionLocal() as session:
            await ensure_seed_templates(session)
    except Exception:
        logger.warning("startup: admin email template seed skipped", exc_info=True)

    # 向量后端启动校验（C4 维度守卫的「启动」一环）：memory 只记录维度；
    # chroma 会打开持久化 collection 并比对已有维度。不一致/依赖缺失只 warning，
    # 检索路径（ensure 失败 → 关键词降级）仍能兜住，不阻断启动。
    try:
        import asyncio

        from config.settings import RAG_EMBEDDING_DIM
        from rag.store import get_store

        store = get_store()
        await asyncio.wait_for(store.ensure(RAG_EMBEDDING_DIM), timeout=2.0)
        logger.info("startup: vector store %s ready (dim=%d)",
                    store.name, RAG_EMBEDDING_DIM)
    except Exception as e:
        logger.warning("startup: 向量后端未就绪（%s），知识检索将降级关键词",
                       type(e).__name__)

    # faq 切读的前置条件检查：读向量库但双写没开时，向量可能缺失/过期，
    # 只警告不阻断（读路径失败会回落内存索引）。
    try:
        from config.settings import (
            RAG_FAQ_DUAL_WRITE_ENABLED, RAG_FAQ_READ_ENABLED,
        )

        if RAG_FAQ_READ_ENABLED and not RAG_FAQ_DUAL_WRITE_ENABLED:
            logger.warning(
                "startup: RAG_FAQ_READ_ENABLED=true 但 RAG_FAQ_DUAL_WRITE_ENABLED=false——"
                "FAQ 向量可能不完整，建议先开双写并跑 /api/ai/faq/rebuild?scope=all"
            )
    except Exception:
        logger.warning("startup: faq 切读前置检查失败（不影响启动）")

    # DDL 漂移巡检（M4 / 方案 §8 R8）：只读检查画像与 kb 四表。
    # 缺表/缺列只 warning（不阻断启动），数据库不可达同样跳过——开发环境
    # 没起 MySQL 是常态，巡检不该成为启动失败的新原因。
    try:
        import asyncio

        from config.db_config import async_engine
        from utils.schema_check import check_ai_schema, log_missing

        missing = await asyncio.wait_for(check_ai_schema(async_engine), timeout=2.0)
        if missing is not None:      # None = 本进程已巡检过，跳过
            log_missing(missing)
    except Exception as e:
        logger.warning("startup: AI 表结构巡检跳过（数据库不可达或权限不足）: %s",
                       type(e).__name__)

    try:
        yield
    finally:
        try:
            from tasks.purge import stop_scheduler
            from tasks.profile import stop_profile_scheduler
            from tasks.rag_sync import stop_rag_sync_scheduler
            from tasks.budget import stop_budget_alert_scheduler
            from tasks.admin_tasks import stop_admin_task_scheduler

            stop_scheduler()
            stop_profile_scheduler()
            stop_rag_sync_scheduler()
            stop_budget_alert_scheduler()
            stop_admin_task_scheduler()
        except Exception:
            logger.exception("shutdown: 停止 purge scheduler 失败")

        # 释放 STT provider 持有的 httpx 连接池（连接复用后需显式关闭，
        # 否则停机时会留 unclosed client 警告）。未启用 STT 时是空操作。
        try:
            from ai.stt import aclose_stt_provider

            await aclose_stt_provider()
        except Exception:
            logger.exception("shutdown: 关闭 STT 连接池失败（不影响停机）")


# 文档端点随 DEBUG_MODE 开关（P1-13 / P2-10）：/docs + /openapi.json 是完整的
# 端点清单与参数模型，未授权访问者据此可直接枚举出全部业务接口（含 /api/admin/*
# 与支付回调），属零成本信息泄露；生产（DEBUG_MODE=false）下三者一律关闭，
# 本地调试时在 .env 设 DEBUG_MODE=true 即可恢复。
# redoc_url 与 docs_url 同进同退：留一个开着等于没关。
app = FastAPI(
    title="记账管理系统 API",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if DEBUG_MODE else None,
    redoc_url="/redoc" if DEBUG_MODE else None,
    openapi_url="/openapi.json" if DEBUG_MODE else None,
)

# 注册全局异常处理器
register_exception_handlers(app)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,  # 允许的前端来源
    allow_credentials=True,  # 允许携带 cookie
    allow_methods=["*"],  # 允许所有请求方法
    allow_headers=["*"],  # 允许所有请求头
)

# 静态资源（头像）：锚定 BASE_DIR，不随启动 CWD 变化
(BASE_DIR / "uploads").mkdir(parents=True, exist_ok=True)


class _NoSniffStaticMiddleware(BaseHTTPMiddleware):
    """给 /uploads 静态挂载追加 X-Content-Type-Options: nosniff。

    用户上传的图片在未认证路由上以原始 Content-Type 提供，
    无 nosniff 时浏览器可能做 MIME 嗅探（XSS 向量之一）。
    """

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/uploads/"):
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response


app.add_middleware(_NoSniffStaticMiddleware)
app.mount("/uploads", StaticFiles(directory=BASE_DIR / "uploads"), name="uploads")


# 健康检查
@app.get("/api/health")
async def health(strict: bool = Query(False)):
    """基础健康 + rag/profile 只读观测段（M4）；`?strict=1` 升级向量库故障（D8）。

    默认（不带参数）**恒 200**，rag/profile 段任何失败都只降级为 ok=false/None：
    向量库/调度器故障应通过监控告警发现，而不是让负载均衡把整个实例摘掉。

    `?strict=1` 供发布校验 / readiness 使用：向量库（memory/chroma 后端）是对话
    检索的关键依赖，探测失败即 503。**信封键集不变**（`code/message/data`），
    只是 `code` 跟随状态码、`data.status` 标为 `degraded`——按信封解析的调用方
    不会因为一次严格探活就断链。profile 段（画像定时任务）不是服务依赖，不参与判定。
    """
    data: dict = {"status": "ok", "version": "1.0.0"}

    try:
        import asyncio

        from config.settings import RAG_BACKEND, RAG_EMBEDDING_DIM
        from rag.store import get_store

        store = get_store()
        data["rag"] = {
            "backend": RAG_BACKEND,
            "dim": RAG_EMBEDDING_DIM,
            "ok": await asyncio.wait_for(store.health(), timeout=1.0),
            "count": await asyncio.wait_for(store.count(), timeout=1.0),
        }
    except Exception:
        logger.warning("health: rag probe failed", exc_info=True)
        data["rag"] = {"backend": "unknown", "ok": False}

    try:
        from config.settings import PROFILE_JOB_ENABLED
        from tasks.profile import last_run

        data["profile"] = {
            "jobEnabled": PROFILE_JOB_ENABLED,
            "lastRun": last_run(),
        }
    except Exception:
        logger.warning("health: profile probe failed", exc_info=True)
        data["profile"] = {"jobEnabled": False, "lastRun": None}

    # 严格模式（D8）：只认向量库。`ok` 非 True 覆盖两种情况——探测抛错被降级成
    # unknown / 以及 store.health() 自己返回 False，两者的运维含义相同。
    # 信封三键不变，但 code 跟随 HTTP 状态码：与 utils/exception.py 的全局错误信封
    # 同口径，否则会出现「HTTP 503 + body code=200」的自相矛盾。
    if strict and data["rag"].get("ok") is not True:
        data["status"] = "degraded"
        return JSONResponse(
            status_code=503,
            content=jsonable_encoder(
                {"code": 503, "message": "向量库不可用", "data": data}
            ),
        )

    return success_response(data=data)


# 挂载路由（每个 router 自带 prefix="/api/<resource>" 与 tags）
app.include_router(user.router)
app.include_router(category.router)
app.include_router(record.router)
app.include_router(ledger.router)              # /api/ledgers（家庭共享账本）
app.include_router(statistics.router)
app.include_router(budgets.router)            # /api/budgets（月度预算：编制/进度/预警级别）
app.include_router(admin.router)
app.include_router(admin_assistant.router)    # /api/admin/assistant（管理助手）
app.include_router(ai.router)
app.include_router(agent_router.router)        # /api/agent（Agent 编排：run/confirm）
app.include_router(kb.router)                 # /api/admin/kb（M3 知识库管理端）
app.include_router(membership.router)         # /api/membership（用户侧）
app.include_router(membership.admin_router)   # /api/admin/membership（管理侧）
app.include_router(recharge.router)           # /api/recharge（用户侧 + 支付回调闸口）
app.include_router(recharge.admin_router)     # /api/admin/recharges（充值审批）
