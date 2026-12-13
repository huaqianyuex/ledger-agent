"""分类数据访问层

职责：分类的查询（含系统预设 user_id IS NULL 的可见性合并）、新增、按需更新与软删；
归属/禁用校验与记账模块同口径（见 crud/record.py::_get_validated_category）。
"""
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.category import Category
from schemas.category import CategoryUpdate, CategoryCreate


async def get_categories_by_user(
    db: AsyncSession,
    user_id: int,
    type: int | None = None,
    ledger_id: int | None = None,
):
    """查询当前账本可见分类。

    个人账本：系统预设 + 本人分类；
    家庭账本：系统预设 + 当前家庭分类。
    """
    if ledger_id is None:
        visibility = (Category.ledger_id.is_(None)) & (
            (Category.user_id == user_id) | Category.user_id.is_(None)
        )
    else:
        visibility = (Category.ledger_id == ledger_id) | (
            Category.ledger_id.is_(None) & Category.user_id.is_(None)
        )
    stmt = select(Category).where(
        visibility,
        Category.status == 1,
    ).order_by(Category.type.asc(), Category.sort_order.asc(), Category.id.asc())
    if type is not None:
        stmt = stmt.where(Category.type == type)
    result = await db.execute(stmt)
    return result.scalars().all()


async def get_category_by_id(db: AsyncSession, category_id: int):
    """根据 ID 查询分类"""
    result = await db.execute(select(Category).where(Category.id == category_id))
    return result.scalar_one_or_none()


async def create_category(
    db: AsyncSession,
    data: CategoryCreate,
    user_id: int,
    ledger_id: int | None = None,
    creator_name_snapshot: str | None = None,
) -> Category:
    """新增分类"""
    values = data.model_dump(exclude_unset=True)
    values.pop("ledger_id", None)
    category = Category(
        user_id=user_id,
        ledger_id=ledger_id,
        creator_name_snapshot=creator_name_snapshot,
        **values,
    )
    db.add(category)
    await db.commit()
    await db.refresh(category)
    return category


async def update_category(
    db: AsyncSession,
    category_id: int,
    data: CategoryUpdate,
    user_id: int,
    ledger_id: int | None = None,
    allow_manager: bool = False,
):
    existing = await get_category_by_id(db, category_id)
    if not existing:
        raise HTTPException(status_code=404, detail="分类不存在")
    # 系统预设不可修改；个人分类仅本人；家庭分类创建人或 Owner/管理员可修改。
    existing_ledger_id = getattr(existing, "ledger_id", None)
    if existing_ledger_id is None and existing.user_id is None:
        raise HTTPException(status_code=404, detail="分类不存在")
    if ledger_id is None:
        if existing_ledger_id is not None or existing.user_id != user_id:
            raise HTTPException(status_code=404, detail="分类不存在")
    else:
        if existing_ledger_id != ledger_id:
            raise HTTPException(status_code=404, detail="分类不存在")
        if not allow_manager and existing.user_id != user_id:
            raise HTTPException(status_code=403, detail="无权修改该分类")
    values = data.model_dump(exclude_unset=True, exclude_none=True)
    if not values:
        raise HTTPException(status_code=400, detail="没有需要更新的内容")
    stmt = update(Category).where(Category.id == category_id).values(**values)
    await db.execute(stmt)
    await db.commit()
    return await get_category_by_id(db, category_id)


async def delete_category(
    db: AsyncSession,
    category_id: int,
    user_id: int,
    ledger_id: int | None = None,
    allow_manager: bool = False,
):
    """删除分类（软删）"""
    existing = await get_category_by_id(db, category_id)
    if not existing:
        raise HTTPException(status_code=404, detail="分类不存在")
    existing_ledger_id = getattr(existing, "ledger_id", None)
    if existing_ledger_id is None and existing.user_id is None:
        raise HTTPException(status_code=404, detail="分类不存在")
    if ledger_id is None:
        if existing_ledger_id is not None or existing.user_id != user_id:
            raise HTTPException(status_code=404, detail="分类不存在")
    else:
        if existing_ledger_id != ledger_id:
            raise HTTPException(status_code=404, detail="分类不存在")
        if not allow_manager and existing.user_id != user_id:
            raise HTTPException(status_code=403, detail="无权删除该分类")
    # 软删（status=0）：与账单口径一致。物理删除在存在引用时会被
    # records 外键 RESTRICT 拒绝，只报出一个难懂的 500。
    existing.status = 0
    await db.commit()