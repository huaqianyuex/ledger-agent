"""分类 service — 列表 / 增删改

四个用例都只有一次 crud 调用 + 序列化，看似可以留在路由。集中到这里的理由
是让路由层不出现 crud 依赖（分层边界统一），同时给「分类重名/系统预设不可改」
这类规则留出落点——当前它们写在 crud.category 内部。
"""

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from crud import category as category_crud
from crud import user as user_crud
from schemas.category import CategoryCreate, CategoryOut, CategoryUpdate
from services.ledger_scope import resolve_ledger_scope


async def list_categories(
    db: AsyncSession,
    user_id: int,
    type_: int | None,
    ledger_id: int | None = None,
) -> list[CategoryOut]:
    """当前账本可见的分类（含系统预设），经 CategoryOut 统一 camelCase 键。"""
    if ledger_id is None:
        rows = await category_crud.get_categories_by_user(db, user_id, type_)
    else:
        rows = await category_crud.get_categories_by_user(db, user_id, type_, ledger_id=ledger_id)
    return [CategoryOut.model_validate(x) for x in rows]


async def create_category(
    db: AsyncSession,
    user_id: int,
    data: CategoryCreate,
    ledger_id: int | None = None,
) -> CategoryOut:
    """新增分类：回传创建后的对象（前端需要 id，不能返回 null）。"""
    snapshot = None
    if ledger_id is not None:
        user = await user_crud.get_user_by_id(db, user_id)
        snapshot = (user.nickname or user.username) if user else None
        created = await category_crud.create_category(db, data, user_id, ledger_id, snapshot)
    else:
        created = await category_crud.create_category(db, data, user_id)
    return CategoryOut.model_validate(created)


async def update_category(
    db: AsyncSession, user_id: int, category_id: int, data: CategoryUpdate
) -> CategoryOut:
    existing = await category_crud.get_category_by_id(db, category_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="分类不存在")
    scope = await resolve_ledger_scope(db, user_id, getattr(existing, "ledger_id", None))
    updated = await category_crud.update_category(
        db, category_id, data, user_id, scope.ledger_id, scope.is_manager
    )
    return CategoryOut.model_validate(updated)


async def delete_category(
    db: AsyncSession, user_id: int, category_id: int
) -> None:
    """删除分类：已被账单引用的处理在 crud 内（拒绝或迁移，见其实现）。"""
    existing = await category_crud.get_category_by_id(db, category_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="分类不存在")
    scope = await resolve_ledger_scope(db, user_id, getattr(existing, "ledger_id", None))
    await category_crud.delete_category(db, category_id, user_id, scope.ledger_id, scope.is_manager)
