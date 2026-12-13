"""记账记录 service — 列表 / 详情 / 增删改

从 routers/record.py 搬出三件事：

1. ``month`` 预检（格式错 422，不让坏格式漏进日期运算）；
2. 归属校验（别人的账单、已软删的，一律 404，不区分「没有」与「不是你的」）；
3. ``(Record, Category) → RecordOut`` 组包——``categoryName/categoryType``
   来自 JOIN 结果，ORM 对象不能直接进响应（jsonable_encoder 处理不了
   ``_sa_instance_state``）。
"""

import re

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from crud import category as category_crud
from crud import record as record_crud
from crud.record import LedgerScopeRequired
from crud import user as user_crud
from schemas.record import RecordCreate, RecordOut, RecordUpdate
from services.ledger_scope import can_view_record, can_write_record, resolve_ledger_scope

# yyyy-MM 预检：1900–2099，堵住 0000 与 9999-12
MONTH_RE = re.compile(r"^(19|20)\d{2}-(0[1-9]|1[0-2])$")


def _record_out(record_obj, category) -> RecordOut:
    """把 (Record, Category) 组包成 RecordOut

    ``category`` 可能为 None（分类被删或未 JOIN 到），此时只保留记录本身的字段。
    """
    out = RecordOut.model_validate(record_obj)
    if category is not None:
        out.category_name = category.name
        out.category_type = category.type
    return out


async def list_records(
    db: AsyncSession,
    user_id: int,
    *,
    page: int,
    size: int,
    category_id: int | None,
    type_: int | None,
    month: str | None,
    ledger_id: int | None = None,
) -> dict:
    """分页查询：返回 {records, total}，前端分页器直接消费"""
    if month is not None and not MONTH_RE.match(month):
        raise HTTPException(status_code=422, detail="month 格式应为 yyyy-MM，如 2026-06")

    res = await record_crud.get_records_by_user(
        db, user_id, page=page, size=size,
        category_id=category_id, type_=type_, month=month, ledger_id=ledger_id,
    )
    return {
        "records": [_record_out(r, c) for r, c in res["rows"]],
        "total": res["total"],
    }


async def create_record(
    db: AsyncSession,
    user_id: int,
    data: RecordCreate,
    ledger_id: int | None = None,
) -> None:
    """新增记账：分类校验、type 推导、构造 ORM 都在 crud。"""
    if ledger_id is None:
        await record_crud.create_record(db, data, user_id)
    else:
        user = await user_crud.get_user_by_id(db, user_id)
        snapshot = (user.nickname or user.username) if user else None
        await record_crud.create_record(db, data, user_id, ledger_id, snapshot)


async def get_record(db: AsyncSession, user_id: int, record_id: int) -> RecordOut:
    """账单详情：按记录自身账本解析作用域，非成员/不可见统一 404。"""
    record_obj, category = await record_crud.get_record_with_category(db, record_id)
    if record_obj is None or record_obj.status != 1:
        raise HTTPException(status_code=404, detail="记录不存在")
    scope = await resolve_ledger_scope(db, user_id, record_obj.ledger_id)
    if not can_view_record(scope, record_obj):
        raise HTTPException(status_code=404, detail="记录不存在")
    return _record_out(record_obj, category)


async def update_record(
    db: AsyncSession, user_id: int, record_id: int, data: RecordUpdate
) -> RecordOut:
    """部分更新：``exclude_unset`` 保证用户没传的字段不被误清空。"""
    values = data.model_dump(exclude_unset=True)
    try:
        record_obj = await record_crud.update_record(db, record_id, user_id, **values)
    except LedgerScopeRequired:
        existing, _ = await record_crud.get_record_with_category(db, record_id)
        if existing is None or existing.status != 1:
            raise HTTPException(status_code=404, detail="记录不存在")
        scope = await resolve_ledger_scope(db, user_id, getattr(existing, "ledger_id", None))
        if not can_write_record(scope, existing):
            raise HTTPException(status_code=403, detail="只能修改自己创建的账单")
        record_obj = await record_crud.update_record(
            db, record_id, user_id,
            ledger_id=scope.ledger_id,
            allow_owner=scope.is_owner,
            **values,
        )
    # 出参补齐 categoryName/categoryType（与详情同源）；仅补字段，结构不变
    category = await category_crud.get_category_by_id(db, record_obj.category_id)
    return _record_out(record_obj, category)


async def delete_record(db: AsyncSession, user_id: int, record_id: int) -> None:
    """软删除（status=0）：按记录自身账本解析权限。"""
    try:
        await record_crud.soft_delete_record(db, record_id, user_id)
    except LedgerScopeRequired:
        existing, _ = await record_crud.get_record_with_category(db, record_id)
        if existing is None or existing.status != 1:
            raise HTTPException(status_code=404, detail="记录不存在")
        scope = await resolve_ledger_scope(db, user_id, getattr(existing, "ledger_id", None))
        if not can_write_record(scope, existing):
            raise HTTPException(status_code=403, detail="只能删除自己创建的账单")
        await record_crud.soft_delete_record(
            db, record_id, user_id,
            ledger_id=scope.ledger_id,
            allow_owner=scope.is_owner,
        )
