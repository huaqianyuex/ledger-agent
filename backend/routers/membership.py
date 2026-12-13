"""会员模块路由 — 用户侧 /api/membership + 管理侧 /api/admin/membership

两个 router 在 main.py 一并 include（prefix 不同、同一 tag 便于 Swagger 分组）。

约定：
- 走标准 ``{code, message, data}`` 信封；业务失败用 HTTPException（全局处理器转信封）；
- 权益数值唯一来源 ``config.settings.MEMBERSHIP_PLANS``，本文件不硬编码；
- 限流、兑换核销、分页组包、状态视图全部在 services/membership.py。
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from schemas.membership import CodeGenerateIn, GrantIn, RedeemIn
from services import membership as membership_service
from utils.auth import get_current_admin, get_current_user
from utils.response import success_response

router = APIRouter(prefix="/api/membership", tags=["membership"])
admin_router = APIRouter(prefix="/api/admin/membership", tags=["membership"])


@router.get("/status", summary="我的会员状态与今日用量")
async def membership_status(
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """等级 + 到期时间 + 今日用量 + 权益矩阵（会员中心与 AI 页额度角标的数据源）"""
    return success_response(data=await membership_service.status_view(db, user_id))


@router.post("/redeem", summary="兑换码开通/续费")
async def redeem(
    body: RedeemIn,
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """兑换码核销：叠加语义从 max(NOW, 现有到期) 起加天数（未过期续费不损失剩余天数）。

    完整链路：管理员 `POST /api/admin/membership/codes` 生成码 →
    用户 `POST /api/membership/redeem` 核销 → `crud.redeem_code` 行锁置 status=1
    并与会员期 UPSERT 同事务提交 → 用户即获得会员资格。
    """
    msg, data = await membership_service.redeem(db, user_id, body.code)
    return success_response(message=msg, data=data)


@router.get("/redemptions", summary="我的兑换记录")
async def my_redemptions(
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=100),
):
    """普通用户查看自己核销过的兑换码（体验资格的来源追溯），id 倒序分页。

    与 /status 同属「账号自身」功能，故用 get_current_user 而非
    get_current_regular_user —— 角色功能范围矩阵见 utils/auth.py 模块 docstring。
    """
    return success_response(
        data=await membership_service.my_redemptions(db, user_id, page, size)
    )


@admin_router.post("/codes", summary="批量生成兑换码")
async def generate_codes(
    body: CodeGenerateIn,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """批量生成（count 1-500、days 1-3650 由 schema 校验）。"""
    msg, data = await membership_service.generate_codes(db, body)
    return success_response(message=msg, data=data)


@admin_router.get("/codes", summary="兑换码列表")
async def list_codes(
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=100),
    status: int | None = Query(None, description="0未使用 1已使用 2已作废；缺省全部"),
):
    """兑换码分页列表（id 倒序，PageResult 结构）。"""
    return success_response(
        data=await membership_service.list_codes(db, page, size, status)
    )


@admin_router.put("/codes/{code_id}/void", summary="作废兑换码")
async def void_code(
    code_id: int,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """作废：仅未使用（status=0）可作废。"""
    return success_response(message=await membership_service.void_code(db, code_id))


@admin_router.post("/grant", summary="手动开通/延期会员")
async def grant(
    body: GrantIn,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员开通/延期（叠加语义）；用户不存在返回 404（会员模块有意选择）。"""
    msg, data = await membership_service.grant(db, body)
    return success_response(message=msg, data=data)
