"""APScheduler 定时任务 — 知识索引 outbox 轮询（M3，RAG 方案 §5.3/§5.9）

职责：每 RAG_SYNC_INTERVAL_SECONDS 秒领取一批到期任务（status=0 且到时），
执行入库/删除同步。写路径（services/kb.py）在事务提交后也会**立即**尝试
process_due_tasks——成功则用户几乎无感（秒级可检索），失败留给本轮轮询重试。

降级与边界：
- APScheduler 未安装 → 不启动，仅 warning（写后即同步仍在，只是没有兜底轮询）；
- `RAG_SYNC_INTERVAL_SECONDS<=0` → 轮询不启动（只靠写后即同步），无独立 ENABLED 开关；
- 积压/失败超阈值 → check_backlog 告警（节流重申，见下方说明）；
- 与 tasks/purge.py / tasks/profile.py 一样：任何异常吞掉记日志，不停调度。

租约回收（整改 S2）：领取即置 status=1 是「防并发重复领取」的标记，但进程在
领取后崩溃会让任务永久停在 1 —— 条目「已录入但检索不到」且无告警。现在领取时
把 ``next_retry_at`` 写成「now + RAG_SYNC_LEASE_SECONDS」作为租约，
每轮轮询开头先调 :func:`crud.kb.reclaim_stale_claims` 把超时未完成的放回待处理。

⚠️ 单进程假设：多实例会各自轮询 outbox——pick_due_tasks 的条件更新保证任务不会被
重复执行，但会重复扫描；多实例部署属于切 Qdrant 的同一话题。
"""

import logging
import time

from config.settings import (
    RAG_OUTBOX_FAILED_ALERT, RAG_OUTBOX_PENDING_ALERT,
    RAG_SYNC_INTERVAL_SECONDS, RAG_SYNC_LEASE_SECONDS, RAG_SYNC_MAX_RETRY,
)

logger = logging.getLogger(__name__)

_scheduler = None

# 告警节流：积压持续存在时每轮（默认 30s）都 warning 会刷屏，且同一份
# 「pending=120, failed=3」重复 200 次不会带来新信息。计数不变时 10 分钟
# 重申一次，计数变化立即告警——既能看到恶化，也不会被噪音淹没。
_ALERT_REPEAT_SECONDS = 600
_last_alert: tuple[tuple[int, int], float] | None = None


def _should_alert(stats: dict) -> bool:
    global _last_alert
    key = (stats["pending"], stats["failed"])
    now = time.time()
    if _last_alert and _last_alert[0] == key and now - _last_alert[1] < _ALERT_REPEAT_SECONDS:
        return False
    _last_alert = (key, now)
    return True


def reset_alert_state() -> None:
    """测试隔离用：清空告警节流状态"""
    global _last_alert
    _last_alert = None


async def check_backlog() -> dict | None:
    """读取 outbox 计数，超阈值记一条 warning 日志（不抛错、不阻断轮询）。

    阈值是「积压多少算异常」而不是「多大算正常」：Embedding 慢/上游限流时
    积压几十条是暂时的，超过 ``RAG_OUTBOX_PENDING_ALERT`` 才值得叫人；
    失败数 ≥ ``RAG_OUTBOX_FAILED_ALERT``（默认 1）说明已有条目重试耗尽，
    知识库出现「已录入但检索不到」的静默缺口。"""
    from config.db_config import AsyncSessionLocal
    from crud import kb as kb_crud

    async with AsyncSessionLocal() as db:
        stats = await kb_crud.count_tasks_by_status(db)
    if stats["pending"] < RAG_OUTBOX_PENDING_ALERT \
            and stats["failed"] < RAG_OUTBOX_FAILED_ALERT:
        return stats
    if _should_alert(stats):
        logger.warning(
            "[RAG outbox] 积压/失败超阈值：pending=%d（阈值 %d）"
            " failed=%d（阈值 %d）completed=%d —— 检查向量库可用性与 "
            "Embedding 配额，失败任务需 /api/admin/kb/entries 核对后重建",
            stats["pending"], RAG_OUTBOX_PENDING_ALERT,
            stats["failed"], RAG_OUTBOX_FAILED_ALERT,
            stats["completed"],
        )
    return stats


async def reclaim_stale() -> int:
    """回收租约过期的处理中任务（S2）。供调度器每轮开头调用，也可在启动时手动调。

    独立成函数而非内联进 sync_pending：`process_due_tasks` 也被写路径（services/kb.py
    的写后即同步）调用，那里不需要回收——回收是「周期性巡检」的职责。
    """
    from config.db_config import AsyncSessionLocal
    from crud import kb as kb_crud

    async with AsyncSessionLocal() as db:
        return await kb_crud.reclaim_stale_claims(
            db, lease_seconds=RAG_SYNC_LEASE_SECONDS
        )


async def sync_pending(limit: int = 10) -> dict:
    """处理一批到期任务（供调度器与写后即同步共用）。
    失败任务在此退避重试（计数/置死在 crud.fail_task）。"""
    from config.db_config import AsyncSessionLocal
    from rag.ingest import process_due_tasks

    async with AsyncSessionLocal() as db:
        return await process_due_tasks(db, limit=limit, lease_seconds=RAG_SYNC_LEASE_SECONDS)


async def _sync_job() -> None:
    # 回收先于领取：崩溃残留的 status=1 行若在本轮之前就超时，本轮即可重新处理，
    # 不必再等一个租约周期。回收失败不影响本轮正常同步。
    try:
        await reclaim_stale()
    except Exception:
        logger.warning("rag outbox lease reclaim failed（本次跳过，下轮重试）", exc_info=True)

    try:
        result = await sync_pending()
        if result["picked"]:
            logger.info("rag sync job: %s", result)
    except Exception:
        logger.exception("rag sync job failed（本次跳过，等待下一轮）")

    # 告警独立 try：积压巡检失败不该被当成「同步失败」，更不该停调度
    try:
        await check_backlog()
    except Exception:
        logger.warning("rag outbox backlog check failed（本次跳过）", exc_info=True)


def start_rag_sync_scheduler() -> bool:
    """启动 outbox 轮询。返回 True=已启动；False=未启动（开关关闭 / APScheduler
    未安装 / 无事件循环 / 启动异常）。调用方不应因 False 中断应用启动。"""
    global _scheduler
    if not RAG_SYNC_INTERVAL_SECONDS or RAG_SYNC_INTERVAL_SECONDS <= 0:
        logger.info("rag sync scheduler disabled (RAG_SYNC_INTERVAL_SECONDS<=0)")
        return False
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.interval import IntervalTrigger
    except ImportError:
        logger.warning(
            "APScheduler 未安装，知识索引轮询未启动（写后即同步仍可用，"
            "失败任务不会自动重试）。需要启用请执行：pip install apscheduler>=3.10"
        )
        return False

    if _scheduler is not None and _scheduler.running:
        return True

    scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
    scheduler.add_job(
        _sync_job,
        trigger=IntervalTrigger(seconds=RAG_SYNC_INTERVAL_SECONDS),
        id="rag_sync_outbox",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    try:
        scheduler.start()
    except RuntimeError as e:
        logger.warning("rag sync scheduler 未启动（需在事件循环内调用）: %s", e)
        return False
    except Exception:
        logger.exception("APScheduler 启动失败，知识索引轮询未启用")
        return False

    _scheduler = scheduler
    logger.info("rag sync scheduler started: every %ds, max_retry=%d",
                RAG_SYNC_INTERVAL_SECONDS, RAG_SYNC_MAX_RETRY)
    return True


def stop_rag_sync_scheduler():
    global _scheduler
    try:
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
            logger.info("rag sync scheduler stopped")
        _scheduler = None
    except Exception:
        logger.exception("停止 rag sync scheduler 失败")
        _scheduler = None
