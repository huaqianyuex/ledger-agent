"""充值模块路由 — 用户侧 /api/recharge + 支付回调闸口 + 管理侧 /api/admin/recharges

约定：
- 走标准 ``{code, message, data}`` 信封；业务失败用 HTTPException；
  回调签名无效固定 401；
- 状态机、风控、审计、验签在 ``crud.recharge`` / ``utils.recharge_security``；
- 开关守卫、失败冷却、归属校验、支付事件构造、出参组包在 ``services/recharge.py``。
  本文件只做参数解析、鉴权与 HTTP 语义映射——保持闸口薄、可审计。
"""

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from schemas.recharge import (
    MockPayIn,
    OrderCreateIn,
    PaymentCallbackIn,
    RechargeApproveIn,
    RechargeRejectIn,
)
from services import recharge as recharge_service
from utils.auth import get_current_admin, get_current_user
from utils.response import success_response

router = APIRouter(prefix="/api/recharge", tags=["recharge"])
admin_router = APIRouter(prefix="/api/admin/recharges", tags=["recharge"])


def _client_ip(request: Request) -> str:
    # ⚠️ request.client.host 在反向代理后恒为代理 IP（与登录限流同口径）
    return request.client.host if request.client else "unknown"


# ── 用户侧 ──────────────────────────────────────────────────────────────


@router.get("/plans", summary="充值套餐目录")
async def list_plans(
    _: int = Depends(get_current_user),
):
    """服务端定价的套餐列表 + 两档权益矩阵（价格与额度均取自 settings）"""
    return success_response(data=await recharge_service.list_plans())


@router.post("/orders", summary="创建充值订单")
async def create_order(
    body: OrderCreateIn,
    request: Request,
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """只收 planId：金额/天数服务端定价并快照进订单"""
    msg, data = await recharge_service.create_order(
        db, user_id, body, _client_ip(request)
    )
    return success_response(message=msg, data=data)


@router.post("/orders/{order_no}/mock-pay", summary="模拟收银台支付")
async def mock_pay(
    order_no: str,
    body: MockPayIn,
    request: Request,
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """模拟支付网关：服务端自签事件，走与真实回调完全相同的处理路径。

    ⚠️ 仅 RECHARGE_MOCK_PAY_ENABLED=true 时可用；关闭时统一 404。
    真实渠道接入后由第三方收银台 + /callback 替代。
    """
    msg, data = await recharge_service.mock_pay(
        db, user_id, order_no, body.result, _client_ip(request)
    )
    return success_response(message=msg, data=data)


@router.post("/orders/{order_no}/cancel", summary="取消待支付订单")
async def cancel_order(
    order_no: str,
    request: Request,
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    msg = await recharge_service.cancel_order(
        db, user_id, order_no, _client_ip(request)
    )
    return success_response(message=msg)


@router.get("/orders", summary="我的充值记录")
async def list_my_orders(
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
):
    """当前用户的充值订单分页（id 倒序，PageResult 结构）"""
    return success_response(
        data=await recharge_service.list_my_orders(db, user_id, page, size)
    )


@router.get("/orders/{order_no}", summary="订单详情")
async def get_order(
    order_no: str,
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """归属校验在 crud 查询条件里，跨用户查询一律 404"""
    return success_response(
        data=await recharge_service.get_order(db, user_id, order_no)
    )


# ── 支付回调闸口（真实渠道适配器与模拟网关共用）────────────────────────


@router.post("/callback", summary="支付网关回调")
async def payment_callback(
    body: PaymentCallbackIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """唯一能把订单推进到「已支付/待审批」的 HTTP 闸口：HMAC 验签 → 金额核对 →
    行锁状态机 → 审计。签名无效固定 401。"""
    msg, data = await recharge_service.payment_callback(
        db, body.order_no, body.amount, body.status, body.sign, _client_ip(request)
    )
    return success_response(message=msg, data=data)


# ── 管理侧（审批）───────────────────────────────────────────────────────


@admin_router.get("", summary="充值订单列表（管理端）")
async def admin_list_orders(
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=100),
    status: int | None = Query(None, description="0待支付 1待审批 2已支付 3已拒绝 4已取消 5已关闭"),
    keyword: str | None = Query(None, max_length=64, description="用户名/订单号/套餐名模糊"),
):
    """订单分页 + 筛选；审批工作台默认按 status=1 过滤使用"""
    return success_response(
        data=await recharge_service.admin_list_orders(
            db, page=page, size=size, status=status, keyword=keyword,
        )
    )


@admin_router.get("/{order_id}/logs", summary="订单审计轨迹")
async def admin_order_logs(
    order_id: int,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """某订单全链路审计时间线（创建/支付/风控/审批/延期，append-only）"""
    return success_response(
        data=await recharge_service.admin_order_logs(db, order_id)
    )


@admin_router.post("/{order_id}/approve", summary="通过待审批订单")
async def admin_approve(
    order_id: int,
    request: Request,
    body: RechargeApproveIn | None = None,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """放行到账：状态流转 + 审计 + 会员延期同一事务（风控拦截的订单到此终审）"""
    msg = await recharge_service.approve_order(
        db, order_id, admin_id, body, _client_ip(request)
    )
    return success_response(message=msg)


@admin_router.post("/{order_id}/reject", summary="拒绝待审批订单")
async def admin_reject(
    order_id: int,
    body: RechargeRejectIn,
    request: Request,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """拒绝：原因必填（schema 层校验），写入订单 review_note 与审计留痕"""
    msg = await recharge_service.reject_order(
        db, order_id, admin_id, body, _client_ip(request)
    )
    return success_response(message=msg)
