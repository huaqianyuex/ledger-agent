"""预算管理模块路由 — /api/budgets

只做依赖注入与信封包装；预算的 UPSERT、执行进度聚合与预警级别判定在
services/budget.py。接口契约见 docs/后端接口文档.md「预算管理」章节。

GET "" 与 GET /current 的 data 在未设置预算时为 null（不是错误），前端据此
展示「未设置预算」引导页。
"""

from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from schemas.budget import BudgetAdoptIn, BudgetUpdateIn, BudgetUpsertIn
from services import budget as budget_service
from services.ledger_scope import resolve_ledger_scope
from utils.auth import get_current_regular_user
from utils.response import success_response

router = APIRouter(prefix="/api/budgets", tags=["budget"])


def _default_year_month(
    year: int | None, month: int | None
) -> tuple[int, int]:
    """查询不传年月时回落到服务器当前月（本地日期，与 records.date 口径一致）"""
    today = datetime.now().date()
    return (year if year is not None else today.year,
            month if month is not None else today.month)


@router.get("")
async def get_budget(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    year: int | None = Query(None, ge=2000, le=2100, description="年份，缺省当月"),
    month: int | None = Query(None, ge=1, le=12, description="月份 1-12，缺省当月"),
    ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """查询指定月份的预算执行视图（含进度与预警级别；未设置时 data=null）"""
    y, m = _default_year_month(year, month)
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    data = await budget_service.get_budget_view(db, user_id, y, m) if scope.ledger_id is None else await budget_service.get_budget_view(
        db, user_id, y, m, ledger_id=scope.ledger_id
    )
    return success_response(message="获取成功", data=data)


@router.get("/current")
async def get_current_budget(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """当前月份预算执行视图（首页进度条单次请求取全量）"""
    today = datetime.now().date()
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    data = await budget_service.get_budget_view(db, user_id, today.year, today.month) if scope.ledger_id is None else await budget_service.get_budget_view(
        db, user_id, today.year, today.month, ledger_id=scope.ledger_id
    )
    return success_response(message="获取成功", data=data)


@router.post("")
async def upsert_budget(
    data: BudgetUpsertIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """创建/更新预算（POST 即 UPSERT，每月每用户一份；允许为未来月份预设）"""
    scope = await resolve_ledger_scope(db, user_id, data.ledger_id)
    created = await budget_service.upsert_budget(db, user_id, data) if scope.ledger_id is None else await budget_service.upsert_budget(
        db, user_id, data, ledger_id=scope.ledger_id
    )
    return success_response(message="保存成功", data=created)


@router.put("/{budget_id}")
async def update_budget(
    budget_id: int,
    data: BudgetUpdateIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """更新预算（年月不可改，仅总额 / 备注 / 分类限额）"""
    updated = await budget_service.update_budget(db, user_id, budget_id, data)
    return success_response(message="更新成功", data=updated)


@router.delete("/{budget_id}")
async def delete_budget(
    budget_id: int,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """删除预算（软删，主行与明细行同置 status=0）"""
    await budget_service.delete_budget(db, user_id, budget_id)
    return success_response(message="删除成功")


@router.get("/{budget_id}/progress")
async def get_budget_progress(
    budget_id: int,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """按 ID 查执行进度（与 GET "" 输出同构，历史月份复盘用）"""
    data = await budget_service.get_budget_view_by_id(db, user_id, budget_id)
    return success_response(message="获取成功", data=data)


# ── 预警中心（P1）────────────────────────────────────────────────────────────

@router.get("/alerts")
async def list_budget_alerts(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1, description="页码"),
    size: int = Query(10, ge=1, le=50, description="每页条数"),
    unread_only: bool = Query(False, alias="unreadOnly", description="仅未读"),
    ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """我的预警列表（倒序分页；level=1 接近超支 / 2 已超支）"""
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    data = await budget_service.get_alert_list(db, user_id, page, size, unread_only) if scope.ledger_id is None else await budget_service.get_alert_list(
        db, user_id, page, size, unread_only, ledger_id=scope.ledger_id
    )
    return success_response(message="获取成功", data=data)


@router.put("/alerts/{alert_id}/read")
async def read_budget_alert(
    alert_id: int,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """标记单条预警已读（他人预警统一 404，防水平越权）"""
    await budget_service.mark_alert_read(db, user_id, alert_id)
    return success_response(message="已标记已读")


@router.post("/alerts/read-all")
async def read_all_budget_alerts(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """全部已读；返回本次标记条数"""
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    count = await budget_service.mark_all_alerts_read(db, user_id) if scope.ledger_id is None else await budget_service.mark_all_alerts_read(
        db, user_id, ledger_id=scope.ledger_id
    )
    return success_response(message="已全部标记已读", data={"count": count})


@router.post("/adopt-ai")
async def adopt_ai_budget(
    data: BudgetAdoptIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """AI 预算建议一键采纳：分类按名称映射（用户自定义优先），UPSERT 落库

    出参 = 预算执行视图 + `unmatchedCategories`（未能映射的分类名回告）。
    """
    await resolve_ledger_scope(db, user_id, data.ledger_id)
    created = await budget_service.adopt_ai_budget(db, user_id, data)
    return success_response(message="已采纳为预算", data=created)
