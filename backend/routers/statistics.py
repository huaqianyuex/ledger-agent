"""统计模块路由 — /api/statistics

只做依赖注入与信封包装；占比计算与出参组装在 services/statistics.py。
导出端点是本模块唯一的非信封响应（CSV 文件流）。
"""

import logging

from fastapi import APIRouter, HTTPException, Query
from fastapi.params import Depends
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from crud import record as record_crud
from services import statistics as statistics_service
from services.ledger_scope import resolve_ledger_scope
from utils.auth import get_current_regular_user
from utils.response import success_response
from utils.throttle import make_sliding_rate_limiter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/statistics", tags=["statistics"])

# 导出限流：6 次/分钟/用户，防脚本批量拉取；生成失败时 refund，不把失败算进
# 配额（口径同 services/ai_support.py）。走工厂：REDIS_URL 配置后多 worker
# 共享计数，否则进程内滑动窗口（单 worker 行为不变）。
export_rate_limiter = make_sliding_rate_limiter(max_calls=6, window=60)


# ⚠️ 路径必须是 /monthly：Web 端与 uni-app 的 api/statistics.js 都调
#    `request.get('/statistics/monthly')`，04 §4.1 与 10 §四 也都是 /monthly。
#    原来写成 /summary 会让首页统计卡片直接 404。
@router.get("/monthly")
async def get_summary(
        year: int = Query(..., ge=2000, le=2100, description="年份"),
        month: int = Query(..., ge=1, le=12, description="月份 1-12"),
        user_id: int = Depends(get_current_regular_user),
        db: AsyncSession = Depends(get_db),
        ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """月度收支汇总（API文档.md §四.1）"""
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    data = await statistics_service.monthly_summary(db, user_id, year, month) if scope.ledger_id is None else await statistics_service.monthly_summary(
        db, user_id, year, month, ledger_id=scope.ledger_id
    )
    return success_response(data=data)


# GET /trend（收支趋势）：2026-11 随预算模块恢复。此前曾以「文档与前端未定义」
#     为由移除（Web 端被迫循环调 6 次 /monthly 拼 6 月趋势，N+1 请求）；本次
#     按 routers 注释要求**先补接口文档 §4.3 与两端前端**，再新增本端点。


@router.get("/trend")
async def get_trend(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    months: int = Query(6, ge=1, le=12, description="回溯月数 1-12，含终点月"),
    year: int | None = Query(None, ge=2000, le=2100, description="终点年份，缺省当月"),
    month: int | None = Query(None, ge=1, le=12, description="终点月份，缺省当月"),
    ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """近 N 个月收支趋势（含终点月，按月升序，逐点带支出环比）

    服务端统一口径取代前端拼接：Web Dashboard 与 uni-app 概览的趋势图
    数据源均切换到本端点；Dashboard 切历史月时以所选月为终点回看。
    """
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    data = await statistics_service.trend_summary(db, user_id, months, year, month) if scope.ledger_id is None else await statistics_service.trend_summary(
        db, user_id, months, year, month, ledger_id=scope.ledger_id
    )
    return success_response(data=data)


@router.get("/annual")
async def get_annual(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    year: int = Query(..., ge=2000, le=2100, description="年份"),
    ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """年度现金流视图：指定年 12 个月的收支/结余序列（逐点带支出环比）

    复用 trend_summary（锚定 12 月、回溯 12 个月 = 完整自然年），出参同 6.3。
    """
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    data = await statistics_service.trend_summary(db, user_id, 12, year, 12) if scope.ledger_id is None else await statistics_service.trend_summary(
        db, user_id, 12, year, 12, ledger_id=scope.ledger_id
    )
    return success_response(data=data)


@router.get("/category")
async def get_category_stats(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    year: int = Query(..., ge=2000, le=2100, description="年份"),
    month: int = Query(..., ge=1, le=12, description="月份 1-12"),
    type: int = Query(0, ge=0, le=1, description="0=支出 / 1=收入，默认 0"),
    ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """分类统计（API文档.md §4.2）：统计页的分类占比饼图 / 排行条形图"""
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    data = await statistics_service.category_breakdown(db, user_id, year, month, type) if scope.ledger_id is None else await statistics_service.category_breakdown(
        db, user_id, year, month, type, ledger_id=scope.ledger_id
    )
    return success_response(data=data)


@router.get("/export")
async def export_records(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    year: int | None = Query(None, ge=2000, le=2100, description="年份，与 month 同时提供时限定该月；缺省导出全部"),
    month: int | None = Query(None, ge=1, le=12, description="月份 1-12"),
    ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """导出账单 CSV（**非信封响应**：文件流，Excel 友好）

    - year+month 都传 → 该月账单；都缺省 → 全部有效记录；
    - 文件内容含备注原文，属用户本人敏感数据：直接流式返回不落盘
      （不进 uploads 静态目录，避免可枚举下载），并做公式注入防护与限流；
    - 限流 429 与统计信封同口径（code/message/data）。
    """
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    rate_key = f"export:{user_id}" if scope.ledger_id is None else f"export:family:{scope.ledger_id}"
    ok, retry_after = export_rate_limiter.allow(rate_key)
    if not ok:
        return JSONResponse(status_code=429, content={
            "code": 429,
            "message": f"导出太频繁，请 {retry_after} 秒后再试",
            "data": None,
        })
    try:
        rows = await record_crud.get_records_for_export(db, user_id, year, month) if scope.ledger_id is None else await record_crud.get_records_for_export(
            db, user_id, year, month, ledger_id=scope.ledger_id
        )
        content, filename = statistics_service.export_records_csv(rows, year, month)
    except HTTPException:
        # 业务性错误（如参数校验层抛出的 404/400）透传给全局处理器，
        # 但失败同样不占配额（refund 后 re-raise）
        export_rate_limiter.refund(rate_key)
        raise
    except Exception:
        export_rate_limiter.refund(rate_key)   # 失败不占配额
        logger.exception("export records failed, user_id=%s", user_id)
        return JSONResponse(status_code=500, content={
            "code": 500, "message": "导出失败，请稍后重试", "data": None,
        })
    return Response(
        content=content.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/forecast")
async def get_forecast(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    ledgerId: int | None = Query(None, ge=0, description="家庭账本 ID；缺省/0=个人账本"),
):
    """下月收支预测（确定性线性回归，近 6 个月样本；样本不足时 data=null）"""
    scope = await resolve_ledger_scope(db, user_id, ledgerId)
    data = await statistics_service.forecast_next_month(db, user_id) if scope.ledger_id is None else await statistics_service.forecast_next_month(
        db, user_id, ledger_id=scope.ledger_id
    )
    return success_response(data=data)
