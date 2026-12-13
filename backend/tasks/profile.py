"""APScheduler 定时任务 — 财务画像生成/刷新/重试（M2，方案 §5.1）

职责（每日 PROFILE_JOB_HOUR:PROFILE_JOB_MINUTE Asia/Shanghai 一轮）：

1. **重试到期**：status=2 且 retry_count<上限 且 next_retry_at<=now 的失败行；
2. **新用户**：有记账、无生效画像、无置死失败行的用户（资格判定通过才生成）；
3. **周期刷新**：生效画像超过 PROFILE_REFRESH_DAYS 天的用户（版本 +1，旧行归档）。

依赖与降级
----
- APScheduler 为可选依赖：未安装时 :func:`start_profile_scheduler` 返回 False
  并只记 warning，绝不因缺可选依赖而让服务起不来（口径同 tasks/purge.py）；
- ``PROFILE_JOB_ENABLED=false``（默认）时调度器不启动，画像只能手动刷新；
- 逐人生成、每人独立短会话/短事务：一个人失败不影响其他人（口径同 purge
  的「一轮清理 = 一个短事务」）；
- 单轮处理上限 PROFILE_BATCH_PER_RUN（默认 50 人），即单轮 LLM 成本护栏；
  处理不完的候选下一轮自然续上。

⚠️ 多实例部署时本任务会每实例各跑一份——占单飞锁（uk(user_id,version) 与
status=0 行）保证不会重复生成，只会浪费一次候选查询；与进程内限流/索引一样，
多 worker 属于需要 Qdrant/Redis 的另一个话题。
"""

import logging

from config.db_config import AsyncSessionLocal
from config.settings import (
    PROFILE_BATCH_PER_RUN, PROFILE_JOB_ENABLED, PROFILE_JOB_HOUR,
    PROFILE_JOB_MINUTE, PROFILE_MAX_RETRY, PROFILE_REFRESH_DAYS,
)
from crud import profile as profile_crud
from services.profile import (
    ProfileError, ProfileFailed, generate_profile, reclaim_stale_generations,
)

logger = logging.getLogger(__name__)

_scheduler = None

# 最近一轮执行摘要（/api/health 的 profile.lastRun 数据源；进程内存态）
_last_run: dict | None = None


async def generate_due_profiles() -> dict:
    """跑一轮：重试 → 新用户 → 周期刷新。返回计数汇总（日志/测试断言用）。"""
    summary = {"generated": 0, "failed": 0, "retries": 0}

    async with AsyncSessionLocal() as db:
        # 崩溃残留的 status=0 行不回收的话，候选查询会永远跳过这些用户。
        await reclaim_stale_generations(db)
        retry_rows = await profile_crud.list_retry_due_profiles(
            db, max_retry=PROFILE_MAX_RETRY, limit=PROFILE_BATCH_PER_RUN,
        )
        candidate_ids = await profile_crud.list_candidate_user_ids(
            db, max_retry=PROFILE_MAX_RETRY, limit=PROFILE_BATCH_PER_RUN,
        )
        refresh_ids = await profile_crud.list_refresh_due_user_ids(
            db, refresh_days=PROFILE_REFRESH_DAYS, limit=PROFILE_BATCH_PER_RUN,
        )

    # 重试优先（已有半成品），其次新用户，最后周期刷新；去重后统一截断
    ordered: list[int] = [r.user_id for r in retry_rows]
    ordered += [uid for uid in candidate_ids if uid not in ordered]
    ordered += [uid for uid in refresh_ids if uid not in ordered]
    ordered = ordered[:PROFILE_BATCH_PER_RUN]
    summary["retries"] = len(retry_rows)

    for user_id in ordered:
        # 每人独立短会话：生成内部自提交（占锁/失败标记/收尾各自 commit），
        # 一个人失败不影响队列里其他人。
        try:
            async with AsyncSessionLocal() as db:
                await generate_profile(db, user_id, generated_by=0)
            summary["generated"] += 1
        except ProfileFailed:
            # 失败已按退避标记并记 last_error，这里只计数，不刷屏
            summary["failed"] += 1
        except ProfileError as e:
            logger.warning("profile job skipped user_id=%s: %s", user_id, e.code)
        except Exception:
            logger.exception("profile job unexpected error, user_id=%s", user_id)
            summary["failed"] += 1

    if ordered:
        logger.info("profile job done: %s", summary)
    _set_last_run(summary, total=len(ordered))
    return summary


def _set_last_run(summary: dict, *, total: int) -> None:
    global _last_run
    import time as _time

    _last_run = {
        "at": int(_time.time() * 1000),
        "total": total,
        "generated": summary.get("generated", 0),
        "failed": summary.get("failed", 0),
    }


def last_run() -> dict | None:
    """最近一轮画像任务的摘要（/api/health 只读展示；未跑过为 None）"""
    return _last_run


async def _profile_job() -> None:
    """调度器回调：任何异常都吞掉，避免一次失败导致 APScheduler 停止后续调度。"""
    try:
        await generate_due_profiles()
    except Exception:
        logger.exception("profile job failed（本次跳过，等待下一轮）")


def start_profile_scheduler() -> bool:
    """启动画像定时任务。返回 True=已启动；False=未启动（开关关闭 / APScheduler
    未安装 / 无运行中事件循环 / 启动异常）。调用方不应因 False 中断应用启动。"""
    global _scheduler
    if not PROFILE_JOB_ENABLED:
        logger.info("profile scheduler disabled (PROFILE_JOB_ENABLED=false)")
        return False
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
    except ImportError:
        logger.warning(
            "APScheduler 未安装，画像定时任务未启动（用户仍可手动刷新）。"
            "需要启用请执行：pip install apscheduler>=3.10"
        )
        return False

    if _scheduler is not None and _scheduler.running:
        return True

    scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
    scheduler.add_job(
        _profile_job,
        trigger=CronTrigger(hour=PROFILE_JOB_HOUR, minute=PROFILE_JOB_MINUTE,
                            timezone="Asia/Shanghai"),
        id="generate_due_profiles",
        replace_existing=True,
        max_instances=1,          # 上一轮没跑完就不叠加
        coalesce=True,            # 积压的多次触发合并成一次
    )
    try:
        scheduler.start()
    except RuntimeError as e:
        # 最常见原因：无运行中的事件循环（从同步上下文调用）。属用法问题，降级为 warning
        logger.warning("profile scheduler 未启动（需在事件循环内调用）: %s", e)
        return False
    except Exception:
        logger.exception("APScheduler 启动失败，画像定时任务未启用")
        return False

    _scheduler = scheduler
    logger.info("profile scheduler started: daily %02d:%02d, batch=%d, refresh=%dd",
                PROFILE_JOB_HOUR, PROFILE_JOB_MINUTE, PROFILE_BATCH_PER_RUN,
                PROFILE_REFRESH_DAYS)
    return True


def stop_profile_scheduler():
    """停止定时调度器（应用关闭时调用）。任何异常都吞掉，不影响应用退出。"""
    global _scheduler
    try:
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
            logger.info("profile scheduler stopped")
        _scheduler = None
    except Exception:
        logger.exception("停止 profile scheduler 失败")
        _scheduler = None
