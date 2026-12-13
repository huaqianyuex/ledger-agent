"""记账记录路由 — /api/records

只做依赖注入与信封包装。month 预检、归属校验、(Record, Category) 组包
全部在 services/record.py。
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from schemas.record import RecordCreate, RecordUpdate
from services import record as record_service
from services.ledger_scope import resolve_ledger_scope
from utils.auth import get_current_regular_user
from utils.response import success_response

router = APIRouter(prefix="/api/records", tags=["record"])


@router.get("")
async def list_records(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1, description="页码"),
    size: int = Query(10, ge=1, le=100, description="每页条数"),
    categoryId: int | None = Query(None, description="按分类筛选"),
    type: int | None = Query(None, ge=0, le=1, description="0支出 1收入"),
    month: str | None = Query(None, description="按月份筛选，格式 yyyy-MM"),
    ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """分页查询记账记录"""
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    data = await record_service.list_records(
        db, user_id,
        page=page, size=size, category_id=categoryId, type_=type, month=month,
        ledger_id=scope.ledger_id,
    )
    return success_response(message="获取成功", data=data)


@router.post("")
async def create_record(
    data: RecordCreate,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """新增记账记录（契约规定成功时 data 为 null）"""
    scope = await resolve_ledger_scope(db, user_id, data.ledger_id)
    await record_service.create_record(db, user_id, data, scope.ledger_id)
    return success_response(message="记账成功")


@router.get("/{record_id}")
async def get_record(
    record_id: int,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """获取账单详情（非本人或已软删统一 404）"""
    out = await record_service.get_record(db, user_id, record_id)
    return success_response(message="获取成功", data=out)


@router.put("/{record_id}")
async def update_record(
    record_id: int,
    data: RecordUpdate,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """更新记账记录（部分更新，未传字段保持原值）"""
    out = await record_service.update_record(db, user_id, record_id, data)
    return success_response(message="更新成功", data=out)


@router.delete("/{record_id}")
async def delete_record(
    record_id: int,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """删除记账记录（软删除 status=0）"""
    await record_service.delete_record(db, user_id, record_id)
    return success_response(message="删除成功")
