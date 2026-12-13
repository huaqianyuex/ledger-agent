"""分类模块路由 — /api/categories

只做依赖注入与信封包装；分类的增删改查与序列化在 services/category.py。
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from schemas.category import CategoryCreate, CategoryUpdate
from services import category as category_service
from services.ledger_scope import resolve_ledger_scope
from utils.auth import get_current_regular_user
from utils.response import success_response

router = APIRouter(prefix="/api/categories", tags=["category"])


@router.get("")
async def list_categories(
        user_id: int = Depends(get_current_regular_user),
        db: AsyncSession = Depends(get_db),
        type_: int | None = Query(None, alias="type", ge=0, le=1),
        ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """获取分类列表"""
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    data = await category_service.list_categories(db, user_id, type_, scope.ledger_id)
    return success_response(message="获取成功", data=data)


@router.post("")
async def create_category(
    data: CategoryCreate,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """新增分类（回传创建后的对象，前端需要 id）"""
    scope = await resolve_ledger_scope(db, user_id, data.ledger_id)
    created = await category_service.create_category(db, user_id, data, scope.ledger_id)
    return success_response(message="创建成功", data=created)


@router.put("/{category_id}")
async def update_category(
    category_id: int,
    data: CategoryUpdate,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """更新分类"""
    updated = await category_service.update_category(db, user_id, category_id, data)
    return success_response(message="更新成功", data=updated)


@router.delete("/{category_id}")
async def delete_category(
    category_id: int,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """删除分类"""
    await category_service.delete_category(db, user_id, category_id)
    return success_response(message="删除成功")
