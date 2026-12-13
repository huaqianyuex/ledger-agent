"""用户财务画像数据访问层 — 生成单飞锁 / 归档 / 重试字段（M2）

口径（scripts/migrate_profile_rag.sql §1）：
- 生效画像 = ``user_id + status=1``，按 id DESC 取 1 条；
- status=0 为生成中，兼单飞锁：uk(user_id, version) 冲突 = 他人在生成，
  ``create_generation_row`` 撞键返回 None，由 service 转成 PROFILE_GENERATING；
- 失败 status=2 + retry_count/next_retry_at（退避见 settings，重试用尽置死，
  next_retry_at 置 NULL 表示「不再自动重试」）；
- 版本只增不减：新版本生效时旧行置 status=3 归档保留（历史可回溯）。

时间比较统一用 **DB 时钟**（func.now()/func.curdate()），与 crud/ai.py
find_recent_by_dedup 的口径一致——应用与 DB 的钟差不应影响冷却/退避判断。
"""

from datetime import date, datetime, timedelta

from sqlalchemy import distinct, exists, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.profile import UserFinancialProfile
from models.record import Record


async def get_active_profile(db: AsyncSession, user_id: int) -> UserFinancialProfile | None:
    """当前生效画像：status=1 按 id DESC 取 1 条（历史归档行不参与）"""
    result = await db.execute(
        select(UserFinancialProfile)
        .where(UserFinancialProfile.user_id == user_id,
               UserFinancialProfile.status == 1)
        .order_by(UserFinancialProfile.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def list_history(db: AsyncSession, user_id: int, limit: int = 10):
    """画像版本历史（含归档行，新→旧）。GET /api/ai/profile/history 用"""
    result = await db.execute(
        select(UserFinancialProfile)
        .where(UserFinancialProfile.user_id == user_id,
               UserFinancialProfile.status.in_((1, 2, 3)))
        .order_by(UserFinancialProfile.id.desc())
        .limit(max(1, min(limit, 50)))
    )
    return list(result.scalars().all())


async def list_admin_profiles(
    db: AsyncSession, *, user_id: int | None = None,
    status: int | None = None, page: int = 1, size: int = 20,
):
    """管理端画像列表（可按用户/状态过滤，按 id 倒序分页）"""
    conds = []
    if user_id is not None:
        conds.append(UserFinancialProfile.user_id == user_id)
    if status is not None:
        conds.append(UserFinancialProfile.status == status)
    total = int(await db.scalar(
        select(func.count()).select_from(UserFinancialProfile).where(*conds)
    ) or 0)
    rows = (await db.execute(
        select(UserFinancialProfile).where(*conds)
        .order_by(UserFinancialProfile.id.desc())
        .offset((max(page, 1) - 1) * min(max(size, 1), 100))
        .limit(min(max(size, 1), 100))
    )).scalars().all()
    return list(rows), total


async def archive_failed_rows(db: AsyncSession, user_id: int) -> int:
    """管理员强制重建前释放置死失败行：status 2→3（归档），返回受影响行数。

    置死行（retry_count>=上限）会阻止 generate_profile（ProfileFailed），
    管理员确认要重建时先把旧的失败行归档，让新版本可以插入。"""
    result = await db.execute(
        update(UserFinancialProfile)
        .where(UserFinancialProfile.user_id == user_id,
               UserFinancialProfile.status == 2)
        .values(status=3, next_retry_at=None)
    )
    await db.commit()
    return result.rowcount or 0


async def reclaim_stale_generating_profiles(
    db: AsyncSession, *, cutoff: datetime, user_id: int | None = None,
    max_retry: int, backoff_minutes: list[int], limit: int = 100,
) -> int:
    """把超过租约仍为 status=0 的画像行转为失败，并安排退避重试。"""
    conds = [UserFinancialProfile.status == 0, UserFinancialProfile.updated_at < cutoff]
    if user_id is not None:
        conds.append(UserFinancialProfile.user_id == user_id)
    rows = (await db.execute(
        select(UserFinancialProfile).where(*conds).order_by(UserFinancialProfile.id).limit(limit)
    )).scalars().all()
    for row in rows:
        count = (row.retry_count or 0) + 1
        next_retry = None
        if count < max_retry and backoff_minutes:
            minutes = backoff_minutes[min(count, len(backoff_minutes)) - 1]
            next_retry = datetime.now() + timedelta(minutes=minutes)
        await db.execute(
            update(UserFinancialProfile).where(UserFinancialProfile.id == row.id).values(
                status=2, retry_count=count, next_retry_at=next_retry,
                last_error="生成租约过期（进程可能已退出），已安排重试",
            )
        )
    if rows:
        await db.commit()
    return len(rows)


async def get_generating_profile(db: AsyncSession, user_id: int) -> UserFinancialProfile | None:
    """生成中的行（status=0）。存在即说明上一次生成尚未结束（或已僵死）"""
    result = await db.execute(
        select(UserFinancialProfile)
        .where(UserFinancialProfile.user_id == user_id,
               UserFinancialProfile.status == 0)
        .order_by(UserFinancialProfile.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_failed_profile(db: AsyncSession, user_id: int) -> UserFinancialProfile | None:
    """最近一次失败行（status=2）。是否可重试由调用方比对 retry_count 与上限"""
    result = await db.execute(
        select(UserFinancialProfile)
        .where(UserFinancialProfile.user_id == user_id,
               UserFinancialProfile.status == 2)
        .order_by(UserFinancialProfile.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def has_manual_generation_today(db: AsyncSession, user_id: int) -> bool:
    """今日是否已有手动刷新（generated_by=1）。日期边界用 DB 的 CURDATE()，
    避免应用与 DB 钟差导致冷却窗口漂移"""
    result = await db.execute(
        select(func.count())
        .select_from(UserFinancialProfile)
        .where(UserFinancialProfile.user_id == user_id,
               UserFinancialProfile.generated_by == 1,
               UserFinancialProfile.created_at >= func.curdate())
    )
    return (result.scalar_one() or 0) > 0


async def next_version(db: AsyncSession, user_id: int) -> int:
    """下一个画像版本号 = 当前最大版本 + 1（无历史从 1 起）"""
    result = await db.execute(
        select(func.coalesce(func.max(UserFinancialProfile.version), 0))
        .where(UserFinancialProfile.user_id == user_id)
    )
    return int(result.scalar_one() or 0) + 1


async def create_generation_row(
    db: AsyncSession, user_id: int, version: int,
) -> UserFinancialProfile | None:
    """插入 status=0 的生成中行（占单飞锁）。

    撞 uk(user_id, version)（并发刷新算出同一 version）→ 回滚并返回 None，
    调用方据此返回「正在生成中」。NOT NULL 列先落占位值，生成成功时整体回写。
    """
    row = UserFinancialProfile(
        user_id=user_id,
        # period 先占位为今天；成功路径会以真实窗口整体回写
        period_start=date.today(),
        period_end=date.today(),
        stats_snapshot={},
        title_code="pending",
        title_label="生成中",
        generated_by=0,
        status=0,
        version=version,
    )
    db.add(row)
    try:
        await db.flush()
        return row
    except IntegrityError:
        await db.rollback()
        return None


async def mark_running(db: AsyncSession, row_id: int) -> UserFinancialProfile | None:
    """失败行重试：status 2→0（retry_count 不变，本次再失败时才 +1）。
    行已被并发改走时返回 None，调用方按「正在生成中」处理"""
    result = await db.execute(
        update(UserFinancialProfile)
        .where(UserFinancialProfile.id == row_id,
               UserFinancialProfile.status == 2)
        .values(status=0)
    )
    await db.commit()
    if result.rowcount == 0:
        return None
    return await get_profile_row(db, row_id)


async def mark_failed(
    db: AsyncSession, row_id: int, error: str, *,
    max_retry: int, backoff_minutes: list[int],
) -> int:
    """标记失败并安排重试：retry_count+1；未达上限设 next_retry_at（DB 时钟
    + INTERVAL），达上限置死（next_retry_at=NULL，不再自动重试）。
    返回新的 retry_count。内部自提交：一次失败 = 一个短事务。"""
    row = await get_profile_row(db, row_id)
    if row is None:
        return 0
    count = (row.retry_count or 0) + 1
    values: dict = {
        "status": 2,
        "retry_count": count,
        "last_error": (error or "unknown")[:250],
    }
    if count < max_retry and backoff_minutes:
        minutes = backoff_minutes[min(count, len(backoff_minutes)) - 1]
        # minutes 为 int，拼 INTERVAL 字面量无注入面（口径同 crud/ai.py）
        values["next_retry_at"] = func.date_add(
            func.now(), text(f"INTERVAL {int(minutes)} MINUTE")
        )
    else:
        # 置死：清空 next_retry_at，调度器的重试查询按 IS NOT NULL 过滤
        values["next_retry_at"] = None
    await db.execute(
        update(UserFinancialProfile).where(UserFinancialProfile.id == row_id).values(**values)
    )
    await db.commit()
    return count


async def finalize_profile(
    db: AsyncSession, row_id: int, user_id: int, **fields
) -> UserFinancialProfile:
    """生成成功收尾：归档旧生效行（status=3）→ 本行回写载荷并置 status=1。

    两步同一事务：任一失败整体回滚，不会出现「新旧同时生效」或「全部失效」。
    内部自提交。"""
    await db.execute(
        update(UserFinancialProfile)
        .where(UserFinancialProfile.user_id == user_id,
               UserFinancialProfile.status == 1,
               UserFinancialProfile.id != row_id)
        .values(status=3)
    )
    await db.execute(
        update(UserFinancialProfile)
        .where(UserFinancialProfile.id == row_id)
        .values(status=1, **fields)
    )
    await db.commit()
    return await get_profile_row(db, row_id)


async def get_profile_row(db: AsyncSession, row_id: int) -> UserFinancialProfile | None:
    result = await db.execute(
        select(UserFinancialProfile).where(UserFinancialProfile.id == row_id)
    )
    return result.scalar_one_or_none()


# ── 资格判定 / 统计的底层数据 ───────────────────────────────────────────

async def get_distinct_record_dates(db: AsyncSession, user_id: int) -> list[date]:
    """该用户全部有记账的自然日（status=1），升序。走 idx_records_user_date 前缀"""
    result = await db.execute(
        select(Record.date)
        .distinct()
        .where(Record.user_id == user_id, Record.status == 1)
        .order_by(Record.date.asc())
    )
    return list(result.scalars().all())


async def get_first_record_date(db: AsyncSession, user_id: int) -> date | None:
    result = await db.execute(
        select(func.min(Record.date))
        .where(Record.user_id == user_id, Record.status == 1)
    )
    return result.scalar_one_or_none()


async def get_window_day_stats(
    db: AsyncSession, user_id: int, start: date, end: date,
) -> tuple[int, int]:
    """窗口 [start, end) 内的 (记账自然日数, 记录笔数)，单条聚合"""
    result = await db.execute(
        select(
            func.count(distinct(Record.date)),
            func.count(Record.id),
        ).where(
            Record.user_id == user_id,
            Record.status == 1,
            Record.date >= start,
            Record.date < end,
        )
    )
    days, count = result.one()
    return int(days or 0), int(count or 0)


# ── 每日任务的候选查询 ──────────────────────────────────────────────────

async def list_candidate_user_ids(
    db: AsyncSession, *, max_retry: int, limit: int,
) -> list[int]:
    """从未生成过画像（无 status∈{0,1} 行）且不存在「置死」失败行的记账用户。

    有可重试失败行（status=2 且 retry_count<上限）的用户**也在此列**：
    service 的占锁逻辑会优先复用失败行，不会重复插新版本。
    """
    active_or_running = exists(
        select(UserFinancialProfile.id).where(
            UserFinancialProfile.user_id == Record.user_id,
            UserFinancialProfile.status.in_((0, 1)),
        )
    )
    dead = exists(
        select(UserFinancialProfile.id).where(
            UserFinancialProfile.user_id == Record.user_id,
            UserFinancialProfile.status == 2,
            UserFinancialProfile.retry_count >= max_retry,
        )
    )
    result = await db.execute(
        select(distinct(Record.user_id))
        .where(Record.status == 1, ~active_or_running, ~dead)
        .limit(limit)
    )
    return [int(uid) for uid in result.scalars().all()]


async def list_refresh_due_user_ids(
    db: AsyncSession, *, refresh_days: int, limit: int,
) -> list[int]:
    """生效画像超过 refresh_days 天未更新的用户（自动刷新周期）"""
    result = await db.execute(
        select(UserFinancialProfile.user_id)
        .where(
            UserFinancialProfile.status == 1,
            # refresh_days 为 int，拼 INTERVAL 字面量无注入面（口径同 crud/ai.py）
            UserFinancialProfile.updated_at <= func.date_sub(
                func.now(), text(f"INTERVAL {int(refresh_days)} DAY")
            ),
        )
        .limit(limit)
    )
    return [int(uid) for uid in result.scalars().all()]


async def list_retry_due_profiles(
    db: AsyncSession, *, max_retry: int, limit: int,
) -> list[UserFinancialProfile]:
    """到达退避时间、仍在重试预算内的失败行"""
    result = await db.execute(
        select(UserFinancialProfile)
        .where(
            UserFinancialProfile.status == 2,
            UserFinancialProfile.retry_count < max_retry,
            UserFinancialProfile.next_retry_at.isnot(None),
            UserFinancialProfile.next_retry_at <= func.now(),
        )
        .limit(limit)
    )
    return list(result.scalars().all())
