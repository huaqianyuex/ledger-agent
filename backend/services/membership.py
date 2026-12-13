"""会员 service — 状态查询 / 兑换 / 兑换码管理 / 手工开通

从 routers/membership.py 搬出的编排：

- ``status_view``：tier + 到期 + 今日用量 + 权益矩阵，四次查询合成一个视图；
- ``redeem``：限流 → 核销（行锁 + 会员期 UPSERT 在 crud 内同事务）；
- 管理侧：生成/列表/作废/手工开通，分页组包统一走 ``_page``。

权益数值唯一来源 ``config.settings.MEMBERSHIP_PLANS``，本模块不硬编码任何额度。
"""

import logging
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import MEMBERSHIP_PLANS
from crud import membership as membership_crud
from schemas.membership import (
    CodeGenerateIn,
    GrantIn,
    MembershipCodeOut,
    MembershipStatusOut,
    UserRedemptionOut,
)
from utils.benefits import benefits
from utils.throttle import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

# 兑换码核销限流：redeem 是「SELECT ... FOR UPDATE 行锁 + 会员期 UPSERT」的写操作。
# 16 位码取自 32 字符表（32^16 ≈ 1.2e24）本就无法爆破，这里挡的是**脚本高频空转打库**
# ——行锁请求堆积会拖慢同库其他事务。口径与语音限流一致（成功也计数）。
# ⚠️ 进程内存态（同 LoginThrottle / ai_concurrency）：多 worker 部署时需换 Redis。
# ⚠️ 本名字被 tests/conftest.py 与 test_membership_redeem.py 按模块路径清空，改名要同步。
redeem_rate_limiter = SlidingWindowRateLimiter(max_calls=10, window=60)


def _page(rows: list, total: int, page: int, size: int) -> dict:
    """PageResult 结构（records/total/pages/current/size），前端分页器全量读取"""
    return {
        "records": rows,
        "total": total,
        "pages": (total + size - 1) // size,
        "current": page,
        "size": size,
    }


async def status_view(db: AsyncSession, user_id: int) -> dict:
    """等级 + 到期时间 + 今日用量 + 权益矩阵（会员中心与 AI 页额度角标的数据源）。

    ``benefits`` 原样下发 ``MEMBERSHIP_PLANS[tier]``，前端权益表动态渲染、不硬编码；
    查不到会员行/用量行都按免费与 0 组包，本用例无业务失败分支。
    """
    tier = await membership_crud.get_tier(db, user_id)
    plan = MEMBERSHIP_PLANS[tier]
    membership = await membership_crud.get_effective_membership(db, user_id)
    usage_row = await membership_crud.get_usage_row(db, user_id)

    def _item(kind: str) -> dict:
        used = getattr(usage_row, f"{kind}_count", 0) if usage_row is not None else 0
        return {"used": used or 0, "limit": plan[f"daily_{kind}"]}

    return MembershipStatusOut(
        tier=tier,
        tier_name=plan["name"],
        expires_at=membership.expires_at.isoformat() if membership else None,
        benefits=benefits(plan),
        usage={
            "date": datetime.now().strftime("%Y-%m-%d"),
            "chat": _item("chat"),
            "analyze": _item("analyze"),
            "bookkeeping": _item("bookkeeping"),
        },
    ).model_dump(by_alias=True)


async def redeem(db: AsyncSession, user_id: int, code: str) -> tuple[str, dict]:
    """核销兑换码：限流先于业务（带行锁的写操作，超频直接 429）。

    叠加语义：从 ``max(NOW, 现有到期)`` 起加天数，未过期续费不损失剩余天数。
    返回 (提示文案, {tier, expiresAt})。
    """
    ok, retry_after = redeem_rate_limiter.allow(f"redeem:{user_id}")
    if not ok:
        raise HTTPException(status_code=429, detail=f"操作过于频繁，请 {retry_after} 秒后再试")

    ok, msg, membership = await membership_crud.redeem_code(db, user_id, code)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)

    return msg, {
        "tier": 1,
        "expiresAt": membership.expires_at.isoformat() if membership else None,
    }


async def my_redemptions(
    db: AsyncSession, user_id: int, page: int, size: int
) -> dict:
    """我的核销记录（体验资格的来源追溯），id 倒序分页。"""
    result = await membership_crud.list_user_redemptions(db, user_id, page, size)
    return _page(
        [UserRedemptionOut.model_validate(r).model_dump(by_alias=True) for r in result["rows"]],
        result["total"], page, size,
    )


async def generate_codes(db: AsyncSession, body: CodeGenerateIn) -> tuple[str, dict]:
    """批量生成兑换码（count 1-500、days 1-3650 由 schema 校验）。"""
    rows = await membership_crud.generate_codes(db, body.count, body.days, body.batch_no)
    return f"已生成 {len(rows)} 张兑换码", {
        "batchNo": rows[0].batch_no if rows else None,
        "codes": [MembershipCodeOut.model_validate(r).model_dump(by_alias=True) for r in rows],
    }


async def list_codes(
    db: AsyncSession, page: int, size: int, status: int | None
) -> dict:
    """兑换码分页列表；status 只允许 0/1/2，其余按参数错误拒绝。"""
    if status is not None and status not in (0, 1, 2):
        raise HTTPException(status_code=400, detail="参数错误")
    result = await membership_crud.list_codes(db, page, size, status)
    return _page(
        [MembershipCodeOut.model_validate(r).model_dump(by_alias=True) for r in result["rows"]],
        result["total"], page, size,
    )


async def void_code(db: AsyncSession, code_id: int) -> str:
    """作废兑换码：仅未使用（status=0）可作废，判定在 crud 内。"""
    ok, msg = await membership_crud.void_code(db, code_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return msg


async def grant(db: AsyncSession, body: GrantIn) -> tuple[str, dict]:
    """管理员手工开通/延期（叠加语义）；用户不存在返回 404（会员模块有意选择）。"""
    membership = await membership_crud.grant_membership(db, body.user_id, body.days)
    if membership is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    return f"已为用户 {body.user_id} 开通/延期 {body.days} 天", {
        "tier": membership.tier,
        "expiresAt": membership.expires_at.isoformat() if membership.expires_at else None,
    }
