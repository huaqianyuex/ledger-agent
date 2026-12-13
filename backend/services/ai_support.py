"""AI 辅助用例 — FAQ 检索 / 索引重建 / 反馈 / 使用统计

这几组端点的共同点是「薄查询 + 一个横切关注点」：限流、single-flight 重建、
失败回滚、进程内聚合。没有多步业务编排，但堆在路由里会让路由直接依赖 crud，
所以收在这里。

AI 模块是裸 JSON 契约：本层返回裸 dict（或 429 的 JSONResponse），不套信封。
"""

import logging

from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ai import faq_retriever
from ai import observability as ai_obs
from config.settings import FAQ_RATE_LIMIT_PER_MIN
from crud import ai as ai_crud
from schemas.ai import FeedbackIn
from utils.throttle import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

# /faq/search 是认证用户可直调的 Embedding 计费口：cache miss 即一次 Embedding 调用
# （真金白银）。挂独立滑动窗口限流（P0-4，口径同语音转写）。
# ⚠️ 进程内存态；本名字被测试按模块路径 monkeypatch，改名要同步。
faq_search_rate_limiter = SlidingWindowRateLimiter(
    max_calls=FAQ_RATE_LIMIT_PER_MIN, window=60
)

# 全量重建的入队批大小（见 _requeue_all_kb_entries）：只为限制单事务锁/undo
# 规模，不是功能上限——条目数不设上限，翻多少批就入多少。
_REQUEUE_COMMIT_BATCH = 200


async def search_faq(user_id: int, query: str) -> dict | JSONResponse:
    """6.11 FAQ 检索：正常 ``{results, mode}``，超频 429，检索异常 ``{results: [], fallback: true}``。

    mode 口径：
    - ``vector``  向量检索命中（score 为归一化余弦，0~1）
    - ``keyword`` 降级为字符重合度检索（Embedding 不可用或向量索引未构建）
    - ``empty``   空 query / 索引为空
    - ``stale``   知识库已变更但索引未重建，结果不可信，故不返回结果

    无命中**没有** fallback 键；只有整体抛异常才有——两者语义不同，别合并。
    """
    ok, retry_after = faq_search_rate_limiter.allow(f"faq:{user_id}")
    if not ok:
        return JSONResponse(status_code=429, content={
            "error": f"检索太频繁，请 {retry_after} 秒后再试",
            "code": "RATE_LIMIT",
        })

    try:
        # top_k 不传，用 search_faq_detailed 默认值（读 FAQ_TOP_K）
        results, mode = await faq_retriever.search_faq_detailed(query)
        # M4（方案 §3.3）：顶层新增 backend 供前端/运维知道当前走哪个向量后端。
        # 纯增量字段：既有 results 条目字段与 mode 四态不变。
        from config.settings import RAG_BACKEND

        return {"results": results, "mode": mode, "backend": RAG_BACKEND}
    except Exception:
        # 失败不产生 Embedding 计费 → 退还本次占位，避免把用户的每分钟名额
        # 耗在注定失败的请求上（占位在 allow 里是原子的，不存在 check→record 并发窗口）
        faq_search_rate_limiter.refund(f"faq:{user_id}")
        logger.exception("faq search failed, query_len=%d", len(query or ""))
        return {"results": [], "fallback": True}


async def rebuild_index(db: AsyncSession, user_id: int, scope: str = "faq") -> dict:
    """6.12 重建索引：成功 ``{success, count, scope, kbQueued?}``；忙碌 ``{error, retryAfter}``。

    重建调全量 embedding，仅管理员可调；异常详情只记日志，不透出原始报错。
    并发保护在 ``faq_retriever.rebuild`` 内部（single-flight + 60s 冷却）。

    ``scope``（M4，方案 §3.3）：
    - ``faq``（默认）= 只重建 FAQ 内存索引，行为与重构前完全一致；
    - ``all`` = 先重建 FAQ 索引，再把**全部生效知识条目**重新入队并立即同步
      一批（换 Embedding 模型/换向量后端后的一次性全量重建入口）。"""
    try:
        rows = await ai_crud.list_faq(db)
        count = await faq_retriever.rebuild(rows)
        result: dict = {"success": True, "count": count, "scope": scope}
        if scope == "all":
            result["kbQueued"] = await _requeue_all_kb_entries(db)
        return result
    except faq_retriever.RebuildBusy as e:
        # 并发/冷却属正常业务提示，不是系统故障
        return {"error": str(e), "retryAfter": await faq_retriever.rebuild_cooldown_left()}
    except Exception:
        logger.exception("FAQ rebuild failed, user_id=%s scope=%s", user_id, scope)
        return {"error": "重建失败"}


async def _requeue_all_kb_entries(db: AsyncSession) -> int:
    """把全部生效知识条目重新入队（upsert），并立即同步一批。

    ⚠️ 必须枚举**全部**生效条目：此前按管理端分页接口取 ``page=1, size=100``，
    而该接口的 ``size`` 有 100 的硬上限——条目超过 100 时，「全量重建」只会重建
    前 100 条，其余条目在换 Embedding 模型后因维度/模型不符被检索路径跳过，
    **从此永久不可检索且没有任何报错**。这是「照运维指引操作反而致损」的路径，
    故改用 :func:`crud.kb.list_active_entry_ids` 专用枚举器。

    同步失败不影响本函数的成功返回：任务留在 outbox，由 tasks/rag_sync.py
    轮询重试（与写路径同一套失败语义）。

    ``RAG_FAQ_DUAL_WRITE_ENABLED`` 开启时一并重建 faq 向量——换 Embedding
    模型/换后端后，只重建 kb 会让 faq 向量与新模型的维度/语义空间不一致。"""
    from config import settings
    from crud import kb as kb_crud

    entry_ids = await kb_crud.list_active_entry_ids(db)
    queued = 0
    for eid in entry_ids:
        await kb_crud.enqueue_task(db, "upsert", "kb_entry", str(eid))
        queued += 1
        # 分批提交：条目上千时单事务塞几千行会把 undo log 与锁持有时间拉长，
        # 中途失败又整体回滚、一条都进不了 outbox。分批后已提交的批次保留，
        # 重跑本函数会再入队一次（确定性 upsert 幂等，只是多一次 Embedding）。
        if queued % _REQUEUE_COMMIT_BATCH == 0:
            await db.commit()
    if settings.RAG_FAQ_DUAL_WRITE_ENABLED:
        for faq in await ai_crud.list_faq(db):
            await kb_crud.enqueue_task(db, "upsert", "faq", str(faq.id))
            queued += 1
    await db.commit()
    if queued:
        logger.info("kb bulk resync: 入队 %d 条（生效条目 %d）",
                    queued, len(entry_ids))
        try:
            from rag.ingest import process_due_tasks

            await process_due_tasks(db, limit=max(queued, 10))
        except Exception:
            logger.exception("kb bulk resync failed (outbox will retry)")
    return queued


async def submit_feedback(db: AsyncSession, user_id: int, body: FeedbackIn) -> dict:
    """6.13 保存反馈：先校验消息归属，避免给他人消息打分。

    失败必须显式 rollback：``create_feedback`` 内部只 flush 不 commit，
    flush 失败（约束冲突、连接中断）会让会话停在「需回滚」状态；不回滚就返回，
    请求收尾时 ``get_db`` 的 commit 会抛 PendingRollbackError → 500，且被全局
    处理器包成 ``{code,message,data}`` 信封，破坏 /api/ai/** 的裸契约。
    """
    if not await ai_crud.check_message_owner(db, body.message_id, user_id):
        return {"error": "消息不存在"}

    try:
        await ai_crud.create_feedback(
            db, user_id, body.message_id, body.rating, body.comment
        )
        return {"success": True}
    except Exception:
        await db.rollback()
        logger.exception(
            "feedback save failed, user_id=%s message_id=%s", user_id, body.message_id
        )
        return {"error": "保存失败"}


async def admin_stats(db: AsyncSession) -> dict:
    """6.14 全站统计（仅管理员）：会话/消息/反馈计数 + 进程内 Token 与延迟报表。

    ``usage`` 是「本次进程启动后」的聚合（ai/observability.py），单 worker 内存态，
    进程重启即清零、不跨实例累加。它用于排障与调优的即时可见性，不是财务级账单。
    """
    stats = await ai_crud.ai_stats(db)
    return {
        "totalSessions": stats["totalSessions"],
        "totalMessages": stats["totalMessages"],
        "totalFeedback": stats["totalFeedback"],
        "averageRating": stats["averageRating"],
        "usage": ai_obs.recorder.snapshot(),
    }
