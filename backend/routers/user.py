"""用户模块路由 — /api/user

只做三件事：接依赖（鉴权 / DB）、把请求交给 services.user、按信封返回。
业务编排（注册限流、三桶登录、验密、JWT 签发、头像落盘顺序）全部在
services/user.py，本文件不直接调用 crud。
"""

from fastapi import APIRouter, Depends, File, Header, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from schemas.user import (
    LoginRequest,
    PasswordChangeRequest,
    RegisterRequest,
    UserUpdateRequest,
)
from services import user as user_service
from utils.auth import _extract_bearer_token, get_current_user
from utils.response import success_response

router = APIRouter(prefix="/api/user", tags=["user"])


def _client_ip(request: Request) -> str:
    """取客户端 IP。

    ⚠️ ``request.client.host`` 在反向代理后恒为代理 IP（与登录/注册限流同款约束），
    NAT/代理部署需在入口透传真实 IP。
    """
    return request.client.host if request.client else "unknown"


@router.post("/register")
async def register(
    data: RegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """用户注册（同 IP 每小时最多 3 次，防脚本批量注册套取免费额度）"""
    await user_service.register_user(db, data, _client_ip(request))
    return success_response(message="注册成功，请登录")


@router.post("/login")
async def login(
    data: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """用户登录：三桶限流（ip|用户名 / ip 全局 / 账号跨 IP），成功返回 access token"""
    token = await user_service.login_user(db, data, _client_ip(request))
    return success_response(message="登录成功", data={"token": token})


@router.post("/logout")
async def logout(
    user_id: int = Depends(get_current_user),
    authorization: str | None = Header(None, alias="Authorization"),
    db: AsyncSession = Depends(get_db),
):
    """退出登录：吊销当前令牌（单会话白名单），此后该 token 一律 401"""
    token = _extract_bearer_token(authorization)
    if token:
        await user_service.logout_user(db, token)
    return success_response(message="已退出登录")


@router.get("/info")
async def get_user_info(
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取当前用户信息（含会员标识，过期已惰性降级为免费）"""
    out = await user_service.get_profile(db, user_id)
    return success_response(message="获取成功", data=out)


# ⚠️ 路径必须是 /info：Web 端 api/user.js 里是
#    `request.put('/user/info', data)`，04 §1.4 与 10 §1.4 同样是 PUT /api/user/info。
#    原来写成 /update 会让「更新资料」直接 404。


@router.put("/info")
async def update_user(
    data: UserUpdateRequest,
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """更新当前用户信息（用户名/昵称/邮箱/手机号，按 JWT 中的用户 ID 更新）"""
    out = await user_service.update_profile(db, user_id, data)
    return success_response(message="更新用户信息成功", data=out)


@router.put("/password")
async def change_password(
    data: PasswordChangeRequest,
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """修改密码（新旧密码均要求 6 位数字，与注册同口径；旧密码校验不通过则拒绝）"""
    await user_service.change_password(db, user_id, data)
    return success_response(message="密码修改成功")


@router.post("/avatar")
async def upload_avatar(
    user_id: int = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    file: UploadFile = File(...),
):
    """上传/更换头像：校验 → 落盘 → 更新 users.avatar → 删除旧物理文件"""
    out = await user_service.update_avatar(db, user_id, file)
    return success_response(message="头像上传成功", data=out)
