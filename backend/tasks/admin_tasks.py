"""APScheduler 任务 —— 管理助手批量执行 + 到期自动解封。

单进程假设与项目现有任务一致；任何异常只记日志，不停调度。
"""

from __future__ import annotations

import logging

from config.settings import (
    ADMIN_ASSISTANT_AUTO_UNBAN_INTERVAL_SECONDS,
    ADMIN_ASSISTANT_ENABLED,
    ADMIN_ASSISTANT_TASK_POLL_SECONDS,
)

logger = logging.getLogger(__name__)

_scheduler = None


async def _tick_job() -> None:
    from config.db_config import AsyncSessionLocal
    from services.admin_task import process_tick

    try:
        async with AsyncSessionLocal() as db:
            result = await process_tick(db)
        if result.get("taskId"):
            logger.info(
                "admin task tick: task=%s processed=%s recovered=%s",
                result["taskId"], result.get("processed"), result.get("recovered"),
            )
    except Exception:
        logger.exception("admin task tick failed（本次跳过，等待下一轮）")


async def _auto_unban_job() -> None:
    from config.db_config import AsyncSessionLocal
    from services.admin_task import run_auto_unban

    try:
        async with AsyncSessionLocal() as db:
            count = await run_auto_unban(db)
        if count:
            logger.info("admin auto unban: %d user(s) restored", count)
    except Exception:
        logger.exception("admin auto unban failed（本次跳过，等待下一轮）")


def start_admin_task_scheduler() -> bool:
    global _scheduler
    if not ADMIN_ASSISTANT_ENABLED:
        logger.info("admin task scheduler disabled (ADMIN_ASSISTANT_ENABLED=false)")
        return False
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.interval import IntervalTrigger
    except ImportError:
        logger.warning(
            "APScheduler 未安装，管理助手批量任务调度未启动；"
            "任务会停在 queued，安装 apscheduler>=3.10 后重启即可"
        )
        return False

    if _scheduler is not None and _scheduler.running:
        return True

    scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
    scheduler.add_job(
        _tick_job,
        trigger=IntervalTrigger(seconds=max(1, ADMIN_ASSISTANT_TASK_POLL_SECONDS)),
        id="admin_task_tick",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _auto_unban_job,
        trigger=IntervalTrigger(seconds=max(10, ADMIN_ASSISTANT_AUTO_UNBAN_INTERVAL_SECONDS)),
        id="admin_auto_unban",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    try:
        scheduler.start()
    except RuntimeError as exc:
        logger.warning("admin task scheduler 未启动（需在事件循环内调用）: %s", exc)
        return False
    except Exception:
        logger.exception("admin task scheduler 启动失败")
        return False
    _scheduler = scheduler
    logger.info(
        "admin task scheduler started: tick=%ss auto_unban=%ss",
        ADMIN_ASSISTANT_TASK_POLL_SECONDS,
        ADMIN_ASSISTANT_AUTO_UNBAN_INTERVAL_SECONDS,
    )
    return True


def stop_admin_task_scheduler() -> None:
    global _scheduler
    try:
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
            logger.info("admin task scheduler stopped")
    except Exception:
        logger.exception("停止 admin task scheduler 失败")
    finally:
        _scheduler = None
