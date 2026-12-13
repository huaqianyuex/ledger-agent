"""充值 service — 套餐目录 / 下单 / 支付 / 审批

状态机、风控、审计、验签仍在 ``crud.recharge`` 与 ``utils.recharge_security``
（它们已按领域服务组织，不重复上移）；本层负责：开关守卫、失败冷却、归属校验、
支付事件构造、出参组包。

⚠️ 金额口径：出参一律 ``str(order.amount)``。``jsonable_encoder`` 会把 Decimal
转成 float，破坏「金额字符串」契约，故这里手工组包、不走 Pydantic 的 ORM 序列化。
"""

import logging

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import (
    DEBUG_MODE,
    MEMBERSHIP_PLANS,
    RECHARGE_MOCK_PAY_ENABLED,
    RECHARGE_PLANS,
)
from crud import recharge as recharge_crud
from schemas.recharge import (
    OrderCreateIn,
    RechargeApproveIn,
    RechargeRejectIn,
)
from utils.benefits import benefits
from utils.recharge_security import build_payment_event, callback_sign

logger = logging.getLogger(__name__)

# 订单状态 → 用户可读文案（列表/详情 Tag 用；与管理端口径一致）
STATUS_TEXT = {
    0: "待支付",
    1: "待审批",
    2: "已支付",
    3: "已拒绝",
    4: "已取消",
    5: "已关闭",
}


def _order_out(order, username: str | None = None) -> dict:
    """订单行出参（camelCase；金额转字符串保口径）"""
    data = {
        "id": order.id,
        "orderNo": order.order_no,
        "planId": order.plan_id,
        "planName": order.plan_name,
        "days": order.days,
        "amount": str(order.amount),
        "status": order.status,
        "statusText": STATUS_TEXT.get(order.status, str(order.status)),
        "payMethod": order.pay_method,
        "riskFlags": order.risk_flags,
        "paidAt": order.paid_at.isoformat() if order.paid_at else None,
        "reviewedAt": order.reviewed_at.isoformat() if order.reviewed_at else None,
        "reviewNote": order.review_note,
        "expiresAt": order.expires_at.isoformat() if order.expires_at else None,
        "createdAt": order.created_at.isoformat() if order.created_at else None,
    }
    if username is not None:
        data["userId"] = order.user_id
        data["username"] = username
    return data


def _log_out(log) -> dict:
    """审计行出参（camelCase）"""
    return {
        "id": log.id,
        "orderNo": log.order_no,
        "actorType": log.actor_type,
        "actorId": log.actor_id,
        "action": log.action,
        "fromStatus": log.from_status,
        "toStatus": log.to_status,
        "detail": log.detail,
        "ip": log.ip,
        "createdAt": log.created_at.isoformat() if log.created_at else None,
    }


def _page(rows: list, total: int, page: int, size: int) -> dict:
    return {
        "records": rows,
        "total": total,
        "pages": (total + size - 1) // size,
        "current": page,
        "size": size,
    }


# ── 用户侧 ──────────────────────────────────────────────────────────────


async def list_plans() -> dict:
    """服务端定价的套餐列表 + 两档权益矩阵——充值前信息展示的唯一数据源。

    价格与额度均取自 settings，前端禁止硬编码。
    """
    return {
        "plans": [
            {"planId": pid, "name": p["name"], "days": p["days"], "price": p["price"]}
            for pid, p in RECHARGE_PLANS.items()
        ],
        "benefits": {
            "free": benefits(MEMBERSHIP_PLANS[0]),
            "member": benefits(MEMBERSHIP_PLANS[1]),
        },
    }


async def create_order(
    db: AsyncSession, user_id: int, body: OrderCreateIn, client_ip: str
) -> tuple[str, dict]:
    """只收 planId：金额/天数服务端定价并快照进订单；频率与进行中订单校验在 crud。"""
    ok, msg, order = await recharge_crud.create_order(db, user_id, body.plan_id, client_ip)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return msg, _order_out(order)


async def mock_pay(
    db: AsyncSession, user_id: int, order_no: str, result: str, client_ip: str
) -> tuple[str, dict]:
    """模拟收银台：服务端用回调密钥自签事件 → 走与真实回调完全相同的处理路径。

    真实渠道接入后本用例由第三方收银台 + /callback 替代，代码零改动。

    ⚠️ 双闸门 ``RECHARGE_MOCK_PAY_ENABLED and DEBUG_MODE``：签名由服务端自己生成，
    任何登录用户都能把自己的订单推到已支付 → 生产环境等同「免费充值」。
    只开一个开关不足以暴露入口（本仓库 .env 就显式写着 RECHARGE_MOCK_PAY_ENABLED=true，
    靠部署约定不可靠）；任一为假统一 404（不暴露「有这个接口只是没开」）。
    """
    if not (RECHARGE_MOCK_PAY_ENABLED and DEBUG_MODE):
        raise HTTPException(status_code=404, detail="Not Found")

    # 连续失败冷却：先于一切支付动作（防暴力重试/探测风控阈值）
    locked, retry_after = recharge_crud.pay_fail_throttle.is_locked(
        f"recharge:payfail:{user_id}"
    )
    if locked:
        raise HTTPException(status_code=429, detail=f"支付尝试过于频繁，请 {retry_after} 秒后重试")

    # 归属校验：只能支付自己的订单（回调路径无用户概念，签名即信任根）
    order = await recharge_crud.get_user_order(db, user_id, order_no)
    if order is None:
        raise HTTPException(status_code=404, detail="订单不存在")

    amount = str(order.amount)
    sign = callback_sign(order_no, amount, result)
    event = build_payment_event(order_no, amount, result, sign)
    if event is None:   # 理论不可达（签名刚生成），防御性兜底
        raise HTTPException(status_code=401, detail="回调签名无效")

    ok, msg, order = await recharge_crud.apply_payment_callback(db, event, client_ip)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return msg, _order_out(order)


async def cancel_order(
    db: AsyncSession, user_id: int, order_no: str, client_ip: str
) -> str:
    ok, msg = await recharge_crud.cancel_order(db, order_no, user_id, client_ip)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return msg


async def list_my_orders(
    db: AsyncSession, user_id: int, page: int, size: int
) -> dict:
    result = await recharge_crud.list_user_orders(db, user_id, page, size)
    return _page(
        [_order_out(r) for r in result["rows"]],
        result["total"], page, size,
    )


async def get_order(db: AsyncSession, user_id: int, order_no: str) -> dict:
    """订单详情：归属校验在 crud 查询条件里，跨用户一律 404（不暴露存在性）。"""
    order = await recharge_crud.get_user_order(db, user_id, order_no)
    if order is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    return _order_out(order)


async def payment_callback(
    db: AsyncSession, order_no: str, amount: str, status: str, sign: str, client_ip: str
) -> tuple[str, dict]:
    """唯一能把订单推进到「已支付/待审批」的入口：验签 → 金额核对 → 行锁状态机 → 审计。

    签名无效固定 401（客户端无密钥，无法伪造支付成功）。
    """
    event = build_payment_event(order_no, amount, status, sign)
    if event is None:
        raise HTTPException(status_code=401, detail="回调签名无效")

    ok, msg, order = await recharge_crud.apply_payment_callback(db, event, client_ip)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return msg, _order_out(order)


# ── 管理侧 ──────────────────────────────────────────────────────────────


async def admin_list_orders(
    db: AsyncSession, *, page: int, size: int,
    status: int | None, keyword: str | None,
) -> dict:
    """订单分页 + 筛选；审批工作台默认按 status=1 过滤使用。"""
    if status is not None and status not in (0, 1, 2, 3, 4, 5):
        raise HTTPException(status_code=400, detail="参数错误")

    result = await recharge_crud.admin_list_orders(db, page, size, status, keyword)
    return _page(
        [_order_out(order, username) for order, username in result["rows"]],
        result["total"], page, size,
    )


async def admin_order_logs(db: AsyncSession, order_id: int) -> dict:
    """某订单全链路审计时间线（创建/支付/风控/审批/延期，append-only）。"""
    if await recharge_crud.get_order_by_id(db, order_id) is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    logs = await recharge_crud.list_order_logs(db, order_id)
    return {"records": [_log_out(log) for log in logs]}


async def approve_order(
    db: AsyncSession, order_id: int, admin_id: int,
    body: RechargeApproveIn | None, client_ip: str,
) -> str:
    """放行到账：状态流转 + 审计 + 会员延期同一事务（风控拦截的订单到此终审）。"""
    note = body.note if body else None
    ok, msg = await recharge_crud.approve_order(db, order_id, admin_id, note, client_ip)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return msg


async def reject_order(
    db: AsyncSession, order_id: int, admin_id: int,
    body: RechargeRejectIn, client_ip: str,
) -> str:
    """拒绝：原因必填（schema 层校验），写入订单 review_note 与审计留痕。"""
    ok, msg = await recharge_crud.reject_order(
        db, order_id, admin_id, body.reason, client_ip
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return msg
