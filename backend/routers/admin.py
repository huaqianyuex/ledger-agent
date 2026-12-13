"""管理后台路由 — /api/admin

鉴权：每个端点经 ``Depends(get_current_admin)`` 完成「登录 + role=1」校验
（依赖内部已链 get_current_user，勿再叠加）；返回值本模块基本用不到，按惯例
参数名写作 ``_``——``update_user_status`` 例外，它需要 admin_id 与目标 id 比对。

业务判断（禁用/删除守卫、FAQ 索引失效标记、分页组包）全部在 services/admin.py。
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from agent import store
from config.db_config import get_db
from schemas.admin import FaqIn, FaqOut, IdsIn, UserStatusUpdate
from services import admin as admin_service
from services import profile as profile_service
from services.profile import ProfileError
from utils.auth import get_current_admin
from utils.response import success_response

router = APIRouter(prefix="/api/admin", tags=["admin"])


# ---------- 用户管理 ----------


@router.get("/users", summary="用户列表")
async def list_users(
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1, description="页码"),
    size: int = Query(10, ge=1, le=100, description="每页条数"),
    keyword: str | None = Query(None, description="用户名模糊搜索"),
):
    """分页查询用户列表（含会员标识）"""
    return success_response(
        message="获取成功",
        data=await admin_service.list_users(db, page, size, keyword),
    )


@router.get("/users/{user_id}", summary="用户详情")
async def get_user_detail(
    user_id: int,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """用户详情"""
    return success_response(
        message="获取成功",
        data=await admin_service.get_user_detail(db, user_id),
    )


@router.put("/users/{user_id}/status", summary="启用/禁用用户")
async def update_user_status(
    user_id: int,
    body: UserStatusUpdate,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """启用/禁用用户（不能禁用管理员账户、不能禁用自己，守卫见 services/admin.py）"""
    await admin_service.update_user_status(db, user_id, body.status, admin_id)
    return success_response(message="操作成功")


@router.delete("/users/{user_id}", summary="删除用户")
async def delete_user(
    user_id: int,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """删除用户（级联清理其账单/分类/AI 数据，单事务）"""
    await admin_service.delete_user(db, user_id)
    return success_response(message="删除成功")


@router.post("/users/batch-delete", summary="批量删除用户")
async def batch_delete_users(
    body: IdsIn,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """批量删除用户（不存在的 ID 跳过；命中管理员账户 400 并整体回滚）"""
    await admin_service.batch_delete_users(db, body.ids)
    return success_response(message="批量删除成功")


# ---------- 账单管理 ----------


@router.get("/records", summary="账单列表")
async def list_records(
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1, description="页码"),
    size: int = Query(10, ge=1, le=100, description="每页条数"),
    type: int | None = Query(None, ge=0, le=1, description="0支出 1收入（按账单 type 过滤）"),
    month: str | None = Query(None, description="月份，格式 yyyy-MM"),
    userId: int | None = Query(None, description="指定用户 ID，缺省为全站"),
):
    """全站账单分页列表（type 过滤在 SQL 层完成，total 正确）"""
    return success_response(
        message="获取成功",
        data=await admin_service.list_records(
            db, page=page, size=size, type_=type, month=month, user_id=userId,
        ),
    )


@router.post("/records/batch-delete", summary="批量删除账单")
async def batch_delete_records(
    body: IdsIn,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """批量删除账单（未命中的 id 静默忽略）"""
    await admin_service.batch_delete_records(db, body.ids)
    return success_response(message="批量删除成功")


# ---------- 系统概览 ----------


@router.get("/statistics/overview", summary="系统概览")
async def overview(
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理后台首页统计卡片（用户数/账单数/分类数/全站收支）"""
    return success_response(message="获取成功", data=await admin_service.overview(db))


# ---------- FAQ 管理 ----------


@router.get("/agent/runs", summary="Agent 运行列表（只读）")
async def list_agent_runs(
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1, description="页码"),
    size: int = Query(20, ge=1, le=100, description="每页条数"),
    user_id: int | None = Query(None, description="按用户筛选"),
    channel: str | None = Query(None, description="按渠道筛选，如 admin_assistant"),
):
    """Agent 运行摘要：run_id、意图、状态、错误；不含入参/结果明文。"""
    return success_response(
        message="获取成功",
        data=await store.list_runs(
            db, page=page, size=size, user_id=user_id, channel=channel
        ),
    )


@router.get("/agent/runs/{run_id}/steps", summary="Agent 运行步骤（只读）")
async def list_agent_steps(
    run_id: str,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
):
    run = await store.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行不存在")
    return success_response(
        message="获取成功",
        data=await store.list_steps(db, run_id, page=page, size=size),
    )


@router.get("/faq", summary="FAQ 列表")
async def list_faq(
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """FAQ 全量列表（知识库条目少，不分页）"""
    rows = await admin_service.list_faq(db)
    return success_response(message="获取成功", data=[FaqOut.model_validate(r) for r in rows])


@router.post("/faq", summary="新增 FAQ")
async def create_faq(
    body: FaqIn,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """新增 FAQ（写库后标记检索索引过期，见 services/admin.py）"""
    faq = await admin_service.create_faq(db, body)
    return success_response(message="创建成功", data=FaqOut.model_validate(faq))


@router.put("/faq/{faq_id}", summary="修改 FAQ")
async def update_faq(
    faq_id: int,
    body: FaqIn,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """修改 FAQ（仅更新传入字段）"""
    faq = await admin_service.update_faq(db, faq_id, body)
    return success_response(message="更新成功", data=FaqOut.model_validate(faq))


@router.delete("/faq/{faq_id}", summary="删除 FAQ")
async def delete_faq(
    faq_id: int,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """删除 FAQ（物理删除）"""
    await admin_service.delete_faq(db, faq_id)
    return success_response(message="删除成功")


# ---------- 财务画像管理（M4，P2）----------


@router.get("/profiles", summary="画像列表")
async def list_profiles(
    userId: int | None = Query(None, description="按用户过滤"),
    status: int | None = Query(None, ge=0, le=3, description="0生成中 1生效 2失败 3归档"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """运维排查用：画像状态、重试次数、最近失败原因（跨用户聚合）。"""
    data = await profile_service.admin_list_profiles(
        db, user_id=userId, status=status, page=page, size=size)
    return success_response(message="获取成功", data=data)


@router.post("/profiles/{user_id}/regenerate", summary="强制重建用户画像")
async def regenerate_profile(
    user_id: int,
    _: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """强制重建：先归档置死失败行解锁，再按正常流程重新生成。

    资格不足/生成中/生成失败 → 400 + 中文原因（管理端信封）。"""
    try:
        data = await profile_service.admin_regenerate(db, user_id)
    except ProfileError as e:
        raise HTTPException(400, e.message)
    return success_response(message="重建完成", data=data)
