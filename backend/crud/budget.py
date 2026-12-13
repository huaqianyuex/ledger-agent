"""预算管理数据访问层

事务口径（对齐 crud/record.py）：写函数内部 commit；读函数不 commit。
唯一键与软删的配合见 scripts/migrate_budget.sql 头注——**软删行占唯一键**，
因此「重建」一律走 UPSERT 恢复原行（status=1 + 覆盖字段），不做物理删除。

执行进度不建快照表：实时聚合 records（status=1、type=0），口径与
crud/statistics.py::get_range_summary 一致（[月初, 次月初) 半开区间）。
"""

from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.budget import Budget, BudgetAlertLog, BudgetItem
from models.category import Category
from models.record import Record
from schemas.budget import BudgetItemIn


async def _get_validated_expense_category(
    db: AsyncSession,
    category_id: int,
    user_id: int,
    ledger_id: int | None = None,
) -> None:
    """校验预算分类可用性（口径对齐 crud/record.py::_get_validated_category）：

    - 分类不存在 / 禁用 / 属于他人（且非系统预设）→ 404「分类不存在」；
    - 预算仅针对支出分类，收入分类 → 400。校验通过无返回值。
    """
    result = await db.execute(
        select(Category).where(Category.id == category_id, Category.status == 1)
    )
    category = result.scalar_one_or_none()
    if category is None:
        raise HTTPException(status_code=404, detail="分类不存在")
    is_system = category.ledger_id is None and category.user_id is None
    if ledger_id is None:
        allowed = is_system or (category.ledger_id is None and category.user_id == user_id)
    else:
        allowed = is_system or category.ledger_id == ledger_id
    if not allowed:
        raise HTTPException(status_code=404, detail="分类不存在")
    if category.type != 0:
        raise HTTPException(status_code=400, detail="仅支出分类可设置预算")


async def get_budget_by_period(
    db: AsyncSession,
    user_id: int,
    year: int,
    month: int,
    ledger_id: int | None = None,
) -> Budget | None:
    """按账本作用域与年月查预算行（含软删），UPSERT 判定用。"""
    if ledger_id is None:
        conditions = [Budget.ledger_id.is_(None), Budget.user_id == user_id]
    else:
        conditions = [Budget.ledger_id == ledger_id]
    result = await db.execute(
        select(Budget).where(*conditions, Budget.year == year, Budget.month == month)
    )
    return result.scalar_one_or_none()


async def get_budget_any_by_id(db: AsyncSession, budget_id: int) -> Budget | None:
    """按 ID 查预算行，不做作用域校验；供 service 先解析账本。"""
    return (await db.execute(select(Budget).where(Budget.id == budget_id))).scalar_one_or_none()


async def get_budget_by_id(
    db: AsyncSession,
    user_id: int,
    budget_id: int,
    ledger_id: int | None = None,
) -> Budget:
    """按 ID 查预算行，带账本作用域与软删校验。"""
    result = await db.execute(select(Budget).where(Budget.id == budget_id))
    budget = result.scalar_one_or_none()
    if budget is None or budget.status != 1:
        raise HTTPException(status_code=404, detail="预算不存在")
    if ledger_id is None:
        if budget.ledger_id is not None or budget.user_id != user_id:
            raise HTTPException(status_code=404, detail="预算不存在")
    elif budget.ledger_id != ledger_id:
        raise HTTPException(status_code=404, detail="预算不存在")
    return budget


async def get_active_items(
    db: AsyncSession, budget_id: int
) -> list[tuple[BudgetItem, Category | None]]:
    """预算的生效明细行 + LEFT JOIN 分类（分类被禁用时行保留，name 照常带出）"""
    result = await db.execute(
        select(BudgetItem, Category)
        .outerjoin(Category, Category.id == BudgetItem.category_id)
        .where(BudgetItem.budget_id == budget_id, BudgetItem.status == 1)
        .order_by(BudgetItem.id.asc())
    )
    return result.all()


async def get_spent_map(
    db: AsyncSession,
    user_id: int,
    start_date: date,
    end_date: date,
    ledger_id: int | None = None,
) -> dict[int, Decimal]:
    """当月各分类实际支出（status=1、type=0），返回 {category_id: 总额}

    与 get_range_category_stats 同口径，但只按 category_id 聚合、不做排序——
    预算明细直接按 id 取值，分类名由 budget_items JOIN categories 带出。
    """
    stmt = (
        select(Record.category_id, func.sum(Record.amount))
        .where(
            *([Record.ledger_id.is_(None), Record.user_id == user_id]
              if ledger_id is None else [Record.ledger_id == ledger_id]),
            Record.status == 1,
            Record.type == 0,
            Record.date >= start_date,
            Record.date < end_date,
        )
        .group_by(Record.category_id)
    )
    rows = (await db.execute(stmt)).all()
    return {category_id: Decimal(total) for category_id, total in rows}


async def upsert_budget(
    db: AsyncSession,
    user_id: int,
    year: int,
    month: int,
    total_amount: Decimal,
    note: str | None,
    items: list[BudgetItemIn],
    ledger_id: int | None = None,
    creator_name_snapshot: str | None = None,
) -> Budget:
    """创建或更新月度预算（POST 语义），主行 + 明细同一事务提交

    - 主行：无行则插入；软删行恢复；生效行覆盖字段（uk(user_id, year, month) 保证
      每月一份，前端无需区分「新建/修改」）；
    - 明细全量同步：新集合内的行恢复/更新，集合外的行软删（含软删行占唯一键的
      问题由此消化）；新增明细先逐条校验分类可用性（存在 / 启用 / 本人或系统预设 /
      支出类型）。
    """
    for item in items:
        await _get_validated_expense_category(db, item.category_id, user_id, ledger_id)

    budget = await get_budget_by_period(db, user_id, year, month, ledger_id)
    if budget is None:
        # 家庭账本预算行的 user_id 必须为 NULL:服务端同时挂着
        # uk_budget_user_period(user_id, year, month) 与 uk_budget_ledger_period
        # (ledger_id, year, month) 两个唯一键,家庭行若写入创建人 user_id,
        # 同一成员加入两个家庭账本且同月各设预算时旧键会先撞唯一约束报 500。
        # 个人账本 user_id 照常写入(NULL 的 ledger_id 不受 ledger 键约束)。
        budget = Budget(user_id=user_id if ledger_id is None else None,
                        ledger_id=ledger_id,
                        creator_name_snapshot=creator_name_snapshot,
                        year=year, month=month,
                        total_amount=total_amount, note=note, status=1)
        db.add(budget)
        await db.flush()  # 取自增 id，明细外键要用
    else:
        budget.total_amount = total_amount
        budget.note = note
        budget.status = 1
        await db.flush()

    await _sync_items(db, budget.id, items)
    await db.commit()
    await db.refresh(budget)
    return budget


async def update_budget(
    db: AsyncSession,
    user_id: int,
    budget_id: int,
    total_amount: Decimal,
    note: str | None,
    items: list[BudgetItemIn],
    ledger_id: int | None = None,
) -> Budget:
    """更新预算（PUT /{id}）：年月不可改，仅覆盖总额 / 备注 / 明细"""
    budget = await get_budget_by_id(db, user_id, budget_id, ledger_id)
    for item in items:
        await _get_validated_expense_category(db, item.category_id, user_id, ledger_id)

    budget.total_amount = total_amount
    budget.note = note
    await db.flush()
    await _sync_items(db, budget.id, items)
    await db.commit()
    await db.refresh(budget)
    return budget


async def _sync_items(
    db: AsyncSession, budget_id: int, items: list[BudgetItemIn]
) -> None:
    """明细全量同步（只 flush 不 commit，由调用方收口事务）

    先取该预算**全部**行（含软删）建 category_id → row 映射：
    - 在新集合：status=1 + 覆盖 amount（软删行由此恢复，消化唯一键占位）；
    - 不在新集合：status=0 软删；
    - 集合新增：插入新行。
    """
    result = await db.execute(
        select(BudgetItem).where(BudgetItem.budget_id == budget_id)
    )
    existing = {row.category_id: row for row in result.scalars()}
    incoming = {item.category_id: item for item in items}

    for category_id, item in incoming.items():
        row = existing.get(category_id)
        if row is None:
            db.add(BudgetItem(budget_id=budget_id, category_id=category_id,
                              amount=item.amount, status=1))
        else:
            row.amount = item.amount
            row.status = 1
    for category_id, row in existing.items():
        if category_id not in incoming and row.status == 1:
            row.status = 0
    await db.flush()


async def soft_delete_budget(
    db: AsyncSession,
    user_id: int,
    budget_id: int,
    ledger_id: int | None = None,
) -> None:
    """软删预算（主行 + 明细行同置 status=0，口径同 crud/record.py，防越权）"""
    budget = await get_budget_by_id(db, user_id, budget_id, ledger_id)
    await db.execute(
        update(BudgetItem).where(BudgetItem.budget_id == budget.id).values(status=0)
    )
    budget.status = 0
    await delete_alerts_for_budget(db, budget.id)   # 预警随预算删除清理


# ── 预警留痕（P1：每日扫描任务 + 预警中心）──────────────────────────────────

async def list_active_budgets(db: AsyncSession, limit: int | None = None) -> list[Budget]:
    """所有生效预算（跨用户）：每日扫描任务的候选集。

    JOIN users.status=1 过滤禁用用户——禁用用户不产生新账单，
    为其计算预警只会积压永不阅读的提醒。默认不设上限，避免静默漏扫。
    """
    from models.user import User

    stmt = (
        select(Budget)
        .outerjoin(User, User.id == Budget.user_id)
        .where(Budget.status == 1, or_(Budget.ledger_id.is_not(None), User.status == 1))
        .order_by(Budget.id.asc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await db.execute(stmt)).scalars())


async def upsert_alert(
    db: AsyncSession, user_id: int, budget_id: int, item_id: int,
    alert_level: int, spent_amount: Decimal, budget_amount: Decimal, message: str,
    ledger_id: int | None = None,
) -> bool:
    """写预警留痕（uk(budget_id, item_id, alert_level) 去重）

    应用层先查后写（任务单实例串行执行，无并发撞键风险；不用 dialect 特有的
    ON DUPLICATE KEY / ON CONFLICT 是为了 SQLite/MySQL 双测试后端兼容）：
    - 已有同键行 → 刷新快照与时间（预警持续期间 created_at 保持首触时间）；
    - 无 → 插入新行。
    返回是否新产生了一条提醒（日志/测试断言用）。
    """
    result = await db.execute(
        select(BudgetAlertLog).where(
            BudgetAlertLog.budget_id == budget_id,
            BudgetAlertLog.item_id == item_id,
            BudgetAlertLog.alert_level == alert_level,
            BudgetAlertLog.user_id == user_id,
        )
    )
    log = result.scalar_one_or_none()
    if log is not None:
        log.spent_amount = spent_amount
        log.budget_amount = budget_amount
        log.message = message
        await db.commit()
        return False
    db.add(BudgetAlertLog(
        user_id=user_id, ledger_id=ledger_id, budget_id=budget_id, item_id=item_id,
        alert_level=alert_level, spent_amount=spent_amount,
        budget_amount=budget_amount, message=message,
    ))
    await db.commit()
    return True


async def list_user_alerts(
    db: AsyncSession, user_id: int, page: int = 1, size: int = 10,
    unread_only: bool = False, ledger_id: int | None = None,
) -> dict:
    """用户预警列表（按时间倒序 + total 分页）"""
    conditions = [BudgetAlertLog.user_id == user_id]
    if ledger_id is None:
        conditions.append(BudgetAlertLog.ledger_id.is_(None))
    else:
        conditions.append(BudgetAlertLog.ledger_id == ledger_id)
    if unread_only:
        conditions.append(BudgetAlertLog.read_status == 0)
    total = (
        await db.execute(select(func.count(BudgetAlertLog.id)).where(*conditions))
    ).scalar_one()
    result = await db.execute(
        select(BudgetAlertLog)
        .where(*conditions)
        .order_by(BudgetAlertLog.created_at.desc(), BudgetAlertLog.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    return {"rows": list(result.scalars()), "total": total}


async def mark_alert_read(db: AsyncSession, user_id: int, alert_id: int) -> None:
    """标记单条预警已读（带归属校验，防水平越权）"""
    result = await db.execute(
        select(BudgetAlertLog).where(BudgetAlertLog.id == alert_id)
    )
    log = result.scalar_one_or_none()
    if log is None or log.user_id != user_id:
        raise HTTPException(status_code=404, detail="提醒不存在")
    if log.read_status != 1:
        log.read_status = 1
        await db.commit()


async def mark_all_alerts_read(
    db: AsyncSession, user_id: int, ledger_id: int | None = None
) -> int:
    """全部已读；返回受影响行数"""
    conditions = [BudgetAlertLog.user_id == user_id, BudgetAlertLog.read_status == 0]
    if ledger_id is None:
        conditions.append(BudgetAlertLog.ledger_id.is_(None))
    else:
        conditions.append(BudgetAlertLog.ledger_id == ledger_id)
    result = await db.execute(
        update(BudgetAlertLog).where(*conditions).values(read_status=1)
    )
    await db.commit()
    return result.rowcount or 0


async def delete_alerts_for_budget(db: AsyncSession, budget_id: int) -> None:
    """物理删除某预算的全部预警留痕

    预警以预算行为语境：预算软删后提醒失去意义；且预算行是 UPSERT 复用的
    （恢复原行时 budget_id 不变），不清留痕会让旧周期的预警混进新周期。
    预警属提醒类数据（扫描任务可再造），物理删除不违背账本软删口径。
    """
    await db.execute(
        delete(BudgetAlertLog).where(BudgetAlertLog.budget_id == budget_id)
    )
    await db.commit()
