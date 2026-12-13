"""APScheduler 定时任务 — 预算预警扫描（P1）

职责（每日 BUDGET_ALERT_JOB_HOUR:MINUTE Asia/Shanghai 一轮）：

1. 取所有生效预算（禁用用户跳过，见 crud.budget.list_active_budgets）；
2. 逐预算现算执行率（复用 services/budget.py::collect_alert_candidates，
   与查询接口同一套规则引擎口径）；
3. level≥1 写 budget_alert_logs：uk(budget_id, item_id, alert_level) 去重，
   同级只留一条（不刷屏），级别升级（接近→超支）自然产生新行。

依赖与降级（口径同 tasks/profile.py）：
- APScheduler 为可选依赖，未安装只 warning，不阻断启动；
- ``BUDGET_ALERT_JOB_ENABLED=false``（默认）时调度器不启动，预警只在
  前端查询进度时以 level 字段实时呈现（查询现算不依赖本任务）；
- 预警扫描纯 SQL/规则计算、无 LLM 调用，成本为零。
"""

import logging

from config.db_config import AsyncSessionLocal
from config.settings import (
    BUDGET_ALERT_JOB_ENABLED, BUDGET_ALERT_JOB_HOUR, BUDGET_ALERT_JOB_MINUTE,
)
from services.budget import scan_budget_alerts

logger = logging.getLogger(__name__)

_scheduler = None

# 最近一轮执行摘要（/api/health 的 budgetAlert.lastRun 数据源；进程内存态）
_last_run: dict | None = None


async def run_alert_scan() -> dict:
    """跑一轮扫描（独立短会话；任何异常吞掉不中断调度）"""
    try:
        async with AsyncSessionLocal() as db:
            summary = await scan_budget_alerts(db)
        _set_last_run(summary)
        if summary["budgets"]:
            logger.info("budget alert scan done: %s", summary)
        return summary
    except Exception:
        logger.exception("budget alert scan failed（本次跳过，等待下一轮）")
        return {"budgets": 0, "created": 0, "failed": -1}


def _set_last_run(summary: dict) -> None:
    global _last_run
    import time as _time

    _last_run = {
        "at": int(_time.time() * 1000),
        **summary,
    }


def last_run() -> dict | None:
    """最近一轮扫描摘要（/api/health 只读展示；未跑过为 None）"""
    return _last_run


def start_budget_alert_scheduler() -> bool:
    """启动预警扫描任务。返回 True=已启动；False=未启动（开关关闭 / APScheduler
    未安装 / 无运行中事件循环 / 启动异常）。调用方不应因 False 中断应用启动。"""
    global _scheduler
    if not BUDGET_ALERT_JOB_ENABLED:
        logger.info("budget alert scheduler disabled (BUDGET_ALERT_JOB_ENABLED=false)")
        return False
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
    except ImportError:
        logger.warning(
            "APScheduler 未安装，预算预警扫描未启动（查询侧预警级别不受影响）。"
            "需要启用请执行：pip install apscheduler>=3.10"
        )
        return False

    if _scheduler is not None and _scheduler.running:
        return True

    scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
    scheduler.add_job(
        run_alert_scan,
        trigger=CronTrigger(hour=BUDGET_ALERT_JOB_HOUR, minute=BUDGET_ALERT_JOB_MINUTE,
                            timezone="Asia/Shanghai"),
        id="budget_alert_scan",
        replace_existing=True,
        max_instances=1,          # 上一轮没跑完就不叠加
        coalesce=True,            # 积压的多次触发合并成一次
    )
    try:
        scheduler.start()
    except RuntimeError as e:
        logger.warning("budget alert scheduler 未启动（需在事件循环内调用）: %s", e)
        return False
    except Exception:
        logger.exception("APScheduler 启动失败，预算预警扫描未启用")
        return False

    _scheduler = scheduler
    logger.info("budget alert scheduler started: daily %02d:%02d",
                BUDGET_ALERT_JOB_HOUR, BUDGET_ALERT_JOB_MINUTE)
    return True


def stop_budget_alert_scheduler():
    """停止定时调度器（应用关闭时调用）。任何异常都吞掉，不影响应用退出。"""
    global _scheduler
    try:
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
            logger.info("budget alert scheduler stopped")
        _scheduler = None
    except Exception:
        logger.exception("停止 budget alert scheduler 失败")
        _scheduler = None
