"""APScheduler 定时任务 — 物理清除过期软删数据

背景
----
AI 会话是**软删**（``sessions.deleted_at > 0``），消息、反馈、记账日志也都带
软删/回滚语义。此前本模块是空桩，导致：

- 被删除的会话与它的 messages **永久堆积**，AI 相关表体积只增不减；
- ``settings.PURGE_INTERVAL_HOURS`` / ``PURGE_DELAY_DAYS`` 定义了却无人读取。

口径（07 §1 + D9）
------------------
- 每 ``PURGE_INTERVAL_HOURS`` 小时跑一次；
- 只清理**删除时间早于 ``PURGE_DELAY_DAYS`` 天**的记录，给用户留反悔窗口
  （也避免删掉正在被 ``draft_id`` 追问续写引用的草稿）；
- 另有一条**会话保留期**：``updated_at`` 早于 ``SESSION_RETENTION_DAYS`` 天且
  **未软删**的会话也物理清掉（用户从不删除的会话否则永久累积）。两者语义不同：
  前者是用户主动删除后的反悔窗口，后者是存储上限；
- ``messages`` 通过 ``ON DELETE CASCADE`` 随会话一起消失，无需单独删；
- ``feedback`` 的外键指向 ``messages``，同样级联；
- ``ai_bookkeeping_logs.session_id|message_id`` 是 ``ON DELETE SET NULL``——
  会话被清后审计日志保留、只断开引用，所以物理删会话不会撞外键。

依赖
----
APScheduler 为**可选依赖**（``requirements.txt`` 里默认注释）。未安装时
:func:`start_scheduler` 返回 ``False`` 并只记一条 warning——**绝不因为缺可选
依赖而让服务起不来**。安装：``pip install apscheduler>=3.10``。
"""

import logging
import time

from config.settings import PURGE_DELAY_DAYS, PURGE_INTERVAL_HOURS, SESSION_RETENTION_DAYS

logger = logging.getLogger(__name__)

# 孤儿消息单轮清理上限：一次最多删除的行数（分批，避免大表被全扫长时间持锁）
ORPHAN_BATCH_SIZE = 1000

# 保留期会话单轮清理上限：同上，剩余的在下一轮继续
RETENTION_BATCH_SIZE = 1000

# 软删阈值（毫秒）。deleted_at 存的是毫秒时间戳，0 表示未删。
def _cutoff_ms() -> int:
    return int((time.time() - PURGE_DELAY_DAYS * 86400) * 1000)


# 保留期阈值（毫秒），对 `updated_at` 生效。SESSION_RETENTION_DAYS <= 0 表示关闭。
def _retention_cutoff_ms() -> int:
    return int((time.time() - SESSION_RETENTION_DAYS * 86400) * 1000)


async def purge_expired_sessions(db) -> dict:
    """物理删除过期 AI 会话，返回清理条数。

    两类过期：
    1. **软删过期**——``deleted_at > 0`` 且早于 ``PURGE_DELAY_DAYS`` 天；
    2. **保留期过期**——``deleted_at = 0``（用户没删）但 ``updated_at`` 早于
       ``SESSION_RETENTION_DAYS`` 天；``SESSION_RETENTION_DAYS <= 0`` 时本段关闭。

    消息随会话级联删除；孤儿消息兜底放在最后，才能真正兜住上面两段的残留。

    **内部自提交**（末尾 ``await db.commit()``）：调用方不要再外包一层事务或
    再 commit 一次——本函数以「一轮清理 = 一个短事务」为粒度，早提交才能尽早
    释放行锁，避免大表删除长时间持锁拖慢线上请求。
    返回值形如 ``{"sessions": n, "retentionSessions": m, "orphanMessages": k}``。
    """
    from sqlalchemy import delete, select

    from models.chat import ChatMessage, ChatSession

    cutoff = _cutoff_ms()

    # 先算条数用于日志/监控，再删——两条 SQL 都带 deleted_at > 0，
    # 绝不会误删未删除的会话。
    deleted = await db.execute(
        delete(ChatSession).where(
            ChatSession.deleted_at > 0,
            ChatSession.deleted_at < cutoff,
        )
    )
    session_count = deleted.rowcount or 0

    # 会话保留期（D9）：用户从不删除的会话否则永久累积、历史消息只增不减。
    # `deleted_at = 0` 与上一段互补——已软删的走反悔窗口，这里只管「没删但也没动」。
    # 同样用派生表 + LIMIT：MySQL 不支持 `DELETE ... IN (SELECT ... LIMIT)`
    # （错误 1235），套一层子查询才能让 LIMIT 生效；每轮最多一批，剩余下轮继续。
    retention_count = 0
    if SESSION_RETENTION_DAYS > 0:
        retention_cutoff = _retention_cutoff_ms()
        stale_ids = (
            select(ChatSession.id)
            .where(
                ChatSession.deleted_at == 0,
                ChatSession.updated_at < retention_cutoff,
            )
            .limit(RETENTION_BATCH_SIZE)
            .subquery()
        )
        retention_deleted = await db.execute(
            delete(ChatSession).where(ChatSession.id.in_(select(stale_ids.c.id)))
        )
        retention_count = retention_deleted.rowcount or 0

    # 兜底清理孤儿消息：sessions 已删但 messages 因历史原因残留。
    # **正常路径由 messages.session_id 的 ON DELETE CASCADE 处理**（删会话时消息
    # 同事务消失），本段纯粹是防御性兜底——外键被临时关闭、历史手工清理、或从
    # 备份恢复只回灌了 messages 表时，才会真的删到行；健康库里应恒为 0。
    #
    # 为什么套一层派生表（子查询里再 SELECT）：MySQL 不支持
    # `DELETE ... WHERE id IN (SELECT ... LIMIT n)`（错误 1235），而把 LIMIT 放在
    # 派生表里就能生效；`LIMIT 1000` 让每轮最多扫/删一批，避免大表被一次性全扫
    # 长时间持锁（剩余的在下一轮清理时继续）。
    orphan_ids = (
        select(ChatMessage.id)
        .where(ChatMessage.session_id.notin_(select(ChatSession.id)))
        .limit(ORPHAN_BATCH_SIZE)
        .subquery()
    )
    msg_deleted = await db.execute(
        delete(ChatMessage).where(ChatMessage.id.in_(select(orphan_ids.c.id)))
    )
    orphan_count = msg_deleted.rowcount or 0

    await db.commit()
    result = {
        "sessions": session_count,
        "retentionSessions": retention_count,
        "orphanMessages": orphan_count,
    }
    if session_count or retention_count or orphan_count:
        logger.info("purge expired sessions: %s", result)
    return result


async def _purge_job() -> None:
    """调度器回调：自己开一个会话，跑完即关。任何异常都吞掉，
    避免一次失败导致 APScheduler 停止后续调度。"""
    from config.db_config import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as session:
            await purge_expired_sessions(session)
    except Exception:
        logger.exception("purge job failed（本次跳过，等待下一轮）")


# 调度器实例的模块级引用。
# 不用 ``AsyncIOScheduler.get_instance()``：该类方法并非在所有 APScheduler
# 版本上都存在（实测当前环境直接抛 AttributeError），且模块级引用更可控。
_scheduler = None


def start_scheduler():
    """启动定时调度器。

    返回 True=已启动；False=未启动（APScheduler 未安装 / 无运行中的事件循环 / 启动异常）。
    调用方**不应**因返回 False 而中断应用启动——这是可选增强，不是硬依赖。

    ⚠️ 必须在**运行中的事件循环内**调用（AsyncIOScheduler 依赖它）。本项目由
    ``main.lifespan`` 调用，满足条件；同步上下文调用会返回 False 并记日志。
    """
    global _scheduler
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.interval import IntervalTrigger
    except ImportError:
        logger.warning(
            "APScheduler 未安装，软删清理任务未启动（会话数据将持续堆积）。"
            "需要清理请执行：pip install apscheduler>=3.10"
        )
        return False

    if _scheduler is not None and _scheduler.running:
        return True

    scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
    scheduler.add_job(
        _purge_job,
        trigger=IntervalTrigger(hours=PURGE_INTERVAL_HOURS),
        id="purge_expired_sessions",
        replace_existing=True,
        max_instances=1,          # 上一轮没跑完就不叠加
        coalesce=True,            # 积压的多次触发合并成一次
    )
    try:
        scheduler.start()
    except RuntimeError as e:
        # 最常见原因：无运行中的事件循环（从同步上下文调用）。属用法问题，降级为 warning
        logger.warning("purge scheduler 未启动（需在事件循环内调用）: %s", e)
        return False
    except Exception:
        logger.exception("APScheduler 启动失败，软删清理任务未启用")
        return False

    _scheduler = scheduler
    logger.info(
        "purge scheduler started: every %sh, soft-delete retain %sd, session retain %sd",
        PURGE_INTERVAL_HOURS, PURGE_DELAY_DAYS, SESSION_RETENTION_DAYS,
    )
    return True


def stop_scheduler():
    """停止定时调度器（应用关闭时调用）。任何异常都吞掉，不影响应用退出。"""
    global _scheduler
    try:
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
            logger.info("purge scheduler stopped")
        _scheduler = None
    except Exception:
        logger.exception("停止 purge scheduler 失败")
        _scheduler = None