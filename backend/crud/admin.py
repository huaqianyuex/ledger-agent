"""管理后台数据访问层

口径说明（10-实现骨架.md §五）：
- 管理端删除用户/账单是**物理删除**（区别于用户侧账单软删 status=0 的 B2 口径——
  那条规则约束的是用户自己的删除接口；管理端清理账号/违规流水按规格物理删行）；
- 删用户按「records → categories → users」顺序先子表后主表（records.category_id
  是 RESTRICT 外键，必须先清账单）；sessions/messages/feedback/ai_bookkeeping_logs/
  user_token 对 users.id 均为 ON DELETE CASCADE，随 users 行由数据库级联清理；
- 删除前有**资金闸门**：存在已支付/待审批充值订单的用户拒绝删除（400），
  否则订单与审计留痕会随 users 级联一起消失，资金无法对账（见 delete_user_cascade）；
- 全站统计一律过滤软删（status=1），与 crud/statistics.py 口径一致。
"""

from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.budget import Budget, BudgetAlertLog
from models.chat import Faq
from models.category import Category
from models.ledger import Ledger
from models.membership import UserMembership
from models.recharge import RechargeOrder
from models.record import Record
from models.user import User
from utils.security import escape_like

# 订单状态常量单一来源：直接复用充值模块的定义（DDL / 模型注释同口径）。
# crud.recharge 不 import crud.admin，故此模块级导入不构成循环依赖。
from crud.recharge import STATUS_PAID, STATUS_PENDING_REVIEW


async def list_users(db: AsyncSession, page: int = 1, size: int = 20, keyword: str | None = None):
    """分页查询用户列表（username 模糊搜索，created_at 倒序）

    返回 {"rows": [User, ...], "total": int, "member_map": {user_id: UserMembership}}
    —— member_map 只含**生效中**的会员（tier==1 且未过期），由路由层注入会员标识；
    COUNT 查询不变，不做 JOIN（列表页每页 ≤100，一次 IN 查询即可）。
    """
    conditions = []
    if keyword and keyword.strip():
        # 转义 LIKE 通配符，防用户输入 % / _ 导致全量匹配（P2-4.2）
        kw = f"%{escape_like(keyword.strip())}%"
        conditions.append(User.username.like(kw, escape="\\"))

    total = (
        await db.execute(select(func.count(User.id)).where(*conditions))
    ).scalar_one()
    result = await db.execute(
        select(User)
        .where(*conditions)
        .order_by(User.created_at.desc(), User.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    rows = result.scalars().all()

    member_map: dict[int, UserMembership] = {}
    if rows:
        # 过期判定下推到 DB 时钟（与 crud/membership.get_effective_membership 同口径）：
        # 应用进程与 DB 的钟差会让会员在管理端「提前失效」或「延后失效」，
        # 与用户端读到的会员状态打架。这里把 tier/非空/未过期三条件全部写进 SQL，
        # 由 NOW() 判定——查回来的行就是生效中的会员，调用方不再用应用时钟二次裁剪。
        member_rows = (await db.execute(
            select(UserMembership).where(
                UserMembership.user_id.in_([u.id for u in rows]),
                UserMembership.tier == 1,
                UserMembership.expires_at.is_not(None),
                UserMembership.expires_at > func.now(),
            )
        )).scalars().all()
        member_map = {m.user_id: m for m in member_rows}

    return {"rows": rows, "total": total, "member_map": member_map}


async def update_user_status(db: AsyncSession, user_id: int, status: int):
    """启用/禁用用户（status: 0=禁用 1=启用）"""
    stmt = update(User).where(User.id == user_id).values(status=status)
    result = await db.execute(stmt)
    await db.commit()
    return result.rowcount > 0


async def get_all_records(
    db: AsyncSession,
    page: int = 1,
    size: int = 10,
    type_: int | None = None,
    month: str | None = None,
    user_id: int | None = None,
):
    """全站账单分页列表（联 users / categories）

    修复 B6：type 过滤在 SQL 层完成（旧 Java 分页后内存过滤导致 total 失真）；
    month 转半开日期区间 [当月1号, 次月1号)，可命中 idx_records_user_date。
    口径（P1-11）：type 过滤落在 **records.type**，与用户端 crud/record.py 同口径。
    此前用 categories.type，分类的 type 被改过后，管理端与用户端对同一批数据给出
    不同结果（甚至互相矛盾）；而且 `WHERE categories.type = ?` 会把 LEFT JOIN
    退化成 INNER JOIN，且过滤条件不在 records 上，走不了
    idx_records_user_status_date ——count 语句因此不再 JOIN categories。
    返回 {"rows": [(Record, Category | None, username | None), ...], "total": int}
    """
    conditions = [Record.status == 1]
    if type_ is not None:
        conditions.append(Record.type == type_)
    if user_id is not None:
        conditions.append(Record.user_id == user_id)
    if month is not None:
        year, m = month.split("-")
        start = date(int(year), int(m), 1)
        end = date(int(year) + 1, 1, 1) if int(m) == 12 else date(int(year), int(m) + 1, 1)
        conditions.append(Record.date >= start)
        conditions.append(Record.date < end)

    # count 不需要 categories：type 过滤已落在 records 上（见上方口径说明），
    # 少一次 JOIN 才能让优化器用上 idx_records_user_status_date。
    total = (
        await db.execute(
            select(func.count(Record.id))
            .select_from(Record)
            .where(*conditions)
        )
    ).scalar_one()

    # 列表仍需 LEFT JOIN categories 取 categoryName/categoryType（出参字段来源）
    result = await db.execute(
        select(Record, Category, User.username)
        .select_from(Record)
        .outerjoin(Category, Record.category_id == Category.id)
        .outerjoin(User, Record.user_id == User.id)
        .where(*conditions)
        .order_by(Record.date.desc(), Record.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    return {"rows": result.all(), "total": total}


async def _assert_no_fund_orders(db: AsyncSession, user_ids: list[int]) -> None:
    """资金留痕闸门：已支付/待审批订单随用户级联删除会破坏对账与审计。"""
    if not user_ids:
        return
    blocking = (await db.execute(
        select(func.count(RechargeOrder.id)).where(
            RechargeOrder.user_id.in_(user_ids),
            # 状态常量取自 crud.recharge（DDL/模型注释同口径，勿在此硬编码 1/2）
            RechargeOrder.status.in_((STATUS_PAID, STATUS_PENDING_REVIEW)),
        )
    )).scalar_one()
    if blocking:
        raise HTTPException(
            status_code=400,
            detail="该用户存在已支付或待审批订单，不能删除（资金对账需要留痕）",
        )


async def _assert_no_owned_ledgers(db: AsyncSession, user_ids: list[int]) -> None:
    """Owner 删号前必须先转让或解散家庭，避免共享数据失去管理主体。"""
    if not user_ids:
        return
    blocking = (await db.execute(
        select(func.count(Ledger.id)).where(
            Ledger.owner_id.in_(user_ids),
            Ledger.status == 1,
        )
    )).scalar_one()
    if blocking:
        raise HTTPException(
            status_code=400,
            detail="该用户是家庭账本 Owner，请先转让或解散家庭后再删除账号",
        )


async def _detach_shared_creator(db: AsyncSession, user_ids: list[int]) -> None:
    """共享记录/分类/预算保留，仅断开创建人外键。"""
    if not user_ids:
        return
    await db.execute(
        update(Record).where(Record.user_id.in_(user_ids), Record.ledger_id.is_not(None))
        .values(user_id=None)
    )
    await db.execute(
        update(Category).where(Category.user_id.in_(user_ids), Category.ledger_id.is_not(None))
        .values(user_id=None)
    )
    await db.execute(
        update(Budget).where(Budget.user_id.in_(user_ids), Budget.ledger_id.is_not(None))
        .values(user_id=None)
    )


async def delete_user_cascade(db: AsyncSession, user_id: int) -> None:
    """删除用户及其全部业务数据（单事务，先子表后主表）。

    资金闸门（P0-3）：`recharge_orders.user_id` 与 `recharge_audit_logs.order_id`
    都是 `ON DELETE CASCADE`，直接物理删号会把该用户的订单、以及订单上的审计留痕
    一并带走——「钱收过、日志没了」既无法对账也无法追责。故删除前先查该用户是否
    存在**已支付 / 待审批**订单（这两种状态代表钱已入账或已收待放行），命中即 400。
    未支付 / 已拒绝 / 已取消 / 超时关闭的订单不涉及资金留存，允许随号删除
    （闸门不误伤正常清理）。
    """
    await _assert_no_fund_orders(db, [user_id])
    await _assert_no_owned_ledgers(db, [user_id])

    await db.execute(delete(BudgetAlertLog).where(
        BudgetAlertLog.user_id == user_id, BudgetAlertLog.ledger_id.is_(None)
    ))
    await db.execute(delete(Budget).where(Budget.user_id == user_id, Budget.ledger_id.is_(None)))
    await db.execute(delete(Record).where(Record.user_id == user_id, Record.ledger_id.is_(None)))
    await db.execute(delete(Category).where(Category.user_id == user_id, Category.ledger_id.is_(None)))
    await _detach_shared_creator(db, [user_id])
    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()


async def batch_delete_users(db: AsyncSession, ids: list[int]) -> int:
    """批量删除用户

    语义（对齐 10 §5.4）：不存在的 ID 跳过；命中管理员账户立即抛错，
    不产生任何删除（先全量校验再统一执行，等价于"已处理的删除随事务回滚"）。
    返回实际删除的用户数。
    """
    rows = (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()
    by_id = {u.id: u for u in rows}

    to_delete: list[int] = []
    for uid in dict.fromkeys(ids):  # 去重且保持请求顺序
        u = by_id.get(uid)
        if u is None:
            continue
        if u.role == 1:
            raise HTTPException(status_code=400, detail=f"不能删除管理员账户: {u.username}")
        to_delete.append(uid)

    if not to_delete:
        return 0
    await _assert_no_fund_orders(db, to_delete)
    await _assert_no_owned_ledgers(db, to_delete)
    await db.execute(delete(BudgetAlertLog).where(
        BudgetAlertLog.user_id.in_(to_delete), BudgetAlertLog.ledger_id.is_(None)
    ))
    await db.execute(delete(Budget).where(
        Budget.user_id.in_(to_delete), Budget.ledger_id.is_(None)
    ))
    await db.execute(delete(Record).where(
        Record.user_id.in_(to_delete), Record.ledger_id.is_(None)
    ))
    await db.execute(delete(Category).where(
        Category.user_id.in_(to_delete), Category.ledger_id.is_(None)
    ))
    await _detach_shared_creator(db, to_delete)
    await db.execute(delete(User).where(User.id.in_(to_delete)))
    await db.commit()
    return len(to_delete)


async def batch_delete_records(db: AsyncSession, ids: list[int]) -> int:
    """批量物理删除账单（未命中的 id 静默忽略），返回删除条数"""
    result = await db.execute(delete(Record).where(Record.id.in_(ids)))
    await db.commit()
    return result.rowcount


async def get_overview(db: AsyncSession) -> dict:
    """系统概览：三个 COUNT + 一次 LEFT JOIN 聚合收支（10 §5.7，共 4 条 SQL）

    收支只统计未软删记录；无数据时 SUM 为 NULL，COALESCE 兜底为 0；
    COALESCE 落到 0 字面量时驱动可能返回 int，统一转 Decimal（禁止 float 算钱）。
    """
    total_users = (await db.execute(select(func.count(User.id)))).scalar_one()
    total_records = (
        await db.execute(select(func.count(Record.id)).where(Record.status == 1))
    ).scalar_one()
    total_categories = (await db.execute(select(func.count(Category.id)))).scalar_one()

    result = await db.execute(
        select(
            func.coalesce(func.sum(case((Record.type == 1, Record.amount), else_=0)), 0),
            func.coalesce(func.sum(case((Record.type == 0, Record.amount), else_=0)), 0),
        )
        .select_from(Record)
        .where(Record.status == 1)
    )
    total_income, total_expense = result.one()
    return {
        "totalUsers": total_users,
        "totalRecords": total_records,
        "totalCategories": total_categories,
        "totalIncome": Decimal(str(total_income)),
        "totalExpense": Decimal(str(total_expense)),
    }


async def list_faq(db: AsyncSession):
    """查询 FAQ 全量列表（faq 表无 status 列，物理删除）"""
    result = await db.execute(select(Faq))
    return result.scalars().all()


async def create_faq(db: AsyncSession, faq: Faq):
    """新增 FAQ"""
    db.add(faq)
    await db.flush()
    return faq


async def update_faq(db: AsyncSession, faq_id: int, **fields):
    """更新 FAQ（fields 仅含调用方传入的非空字段）"""
    faq = await db.get(Faq, faq_id)
    if faq is None:
        return None
    for key, value in fields.items():
        setattr(faq, key, value)
    await db.flush()
    return faq


async def delete_faq(db: AsyncSession, faq_id: int):
    """物理删除 FAQ（faq 表无 status 列，D32 口径在此为物理删），返回是否命中"""
    faq = await db.get(Faq, faq_id)
    if faq is None:
        return False
    await db.delete(faq)
    await db.flush()
    return True
