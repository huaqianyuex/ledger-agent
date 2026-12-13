"""用户模块 service — 注册 / 登录 / 资料 / 头像

从 routes 搬出的业务编排：注册限流与查重、登录三桶限流与验密、JWT 签发、
最后登录时间、头像落盘与旧文件清理。路由只保留依赖注入和信封包装。

⚠️ 错误信号口径：与 crud 层一致，抛 ``HTTPException``，由全局处理器转成
``{code, message, data}`` 信封。理想分层应返回领域错误、由路由映射 HTTP，
但本项目所有既有错误语义都是 HTTPException（``crud/user.py``、``crud/recharge.py``
都在抛），换一套会牵动异常处理器与全部既有断言，收益不抵风险。
"""

import asyncio
import logging

from fastapi import HTTPException, UploadFile
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from crud import membership as membership_crud
from crud import user as user_crud
from schemas.user import (
    LoginRequest,
    PasswordChangeRequest,
    RegisterRequest,
    UserOut,
    UserUpdateRequest,
)
from utils import security
from utils.throttle import (
    SlidingWindowRateLimiter,
    login_ip_throttle,
    login_throttle,
    login_user_throttle,
)
from utils.upload import delete_old_avatar, save_avatar

logger = logging.getLogger(__name__)

# 注册限流（P1-03）：注册即白拿 daily_chat=10 / analyze=2 / bookkeeping=5，
# 免费额度本质是「按账号发放的付费资源」，不限流就等于让脚本批量注册无限套利。
# 3 次/小时/IP：NAT 出口下的正常用户不会连开 3 个号，脚本批量注册被压到 3/h；
# 登录限流已支持 REDIS_URL 多 worker 共享计数（见 utils/throttle.py），本注册
# 限流仍是进程内滑动窗口（未在本次 Redis 化范围；多 worker 语义同登录限流的
# 历史口径，如需可复用 make_sliding_rate_limiter 工厂迁移）。
#
# ⚠️ 本名字被 tests/conftest.py 按模块路径清空 _hits，改名或搬家要同步改测试。
register_rate_limiter = SlidingWindowRateLimiter(max_calls=3, window=3600)

# 头像上传限流：每用户每小时最多 20 次，防止磁盘填充
avatar_rate_limiter = SlidingWindowRateLimiter(max_calls=20, window=3600)


async def register_user(db: AsyncSession, data: RegisterRequest, client_ip: str) -> None:
    """注册：限流 → 用户名查重 → 建号。

    注册不签发令牌、不返回用户对象；前端注册成功后跳转登录页。
    """
    allowed, retry_after = register_rate_limiter.allow(f"register:{client_ip}")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"注册过于频繁，请 {retry_after} 秒后再试",
        )

    if await user_crud.get_user_by_username(db, data.username):
        raise HTTPException(status_code=400, detail="用户名已存在")

    await user_crud.create_user(db, data)


async def login_user(db: AsyncSession, data: LoginRequest, client_ip: str) -> str:
    """登录：三桶限流 → 验密 → 状态检查 → 清计数 → 签发 JWT → 记最后登录时间。

    三桶分工（口径见 utils/throttle.py）：
    - ``ip|username``：防单账号爆破；
    - ``ip``：防「换用户名轮着试」绕过前者；
    - ``user|username``：跨 IP 累计同一账号的失败——分布式撞库可在每个 IP 下
      只失败 4 次，6 位数字口令必须补这层兜底。

    ``client_ip`` 在反向代理后恒为代理 IP，NAT/代理部署需在入口透传真实 IP。
    返回 access token；用户信息由 GET /api/user/info 另行获取。
    """
    ip_key = f"ip|{client_ip}"
    throttle_key = f"{client_ip}|{data.username}"
    user_key = f"user|{data.username}"

    # 三桶一次遍历：任一把锁都直接 429
    for locked, retry_after in (
        login_throttle.is_locked(throttle_key),
        login_ip_throttle.is_locked(ip_key),
        login_user_throttle.is_locked(user_key),
    ):
        if locked:
            raise HTTPException(
                status_code=429,
                detail=f"尝试过于频繁，请 {retry_after} 秒后重试",
            )

    def _fail() -> None:
        login_throttle.record_fail(throttle_key)
        login_ip_throttle.record_fail(ip_key)
        login_user_throttle.record_fail(user_key)

    # 查用户；不存在与密码错误统一文案，避免泄露用户是否存在
    user_obj = await user_crud.get_user_by_username(db, data.username)
    if not user_obj or not security.verify_password(data.password, user_obj.password):
        _fail()
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    # 禁用账号同样计入失败，防止拿禁用账号名无限探测密码
    if user_obj.status != 1:
        _fail()
        raise HTTPException(status_code=403, detail="账号已被禁用")

    # 登录成功：清零账号维度计数。IP 全局桶不重置——攻击者可自注册账号，
    # 成功登录一次就洗白计数会让兜底桶形同虚设。
    login_throttle.reset(throttle_key)
    login_user_throttle.reset(user_key)

    token = await user_crud.create_token(db, user_obj.id)
    # 最后登录时间用 DB 时钟，避免应用与数据库钟差
    user_obj.last_login_at = func.now()
    await db.commit()
    return token


async def logout_user(db: AsyncSession, token: str) -> None:
    """退出登录：吊销当前令牌，使本会话立即失效（其他设备已被顶号无需处理）"""
    await user_crud.revoke_token(db, token)
    await db.commit()


async def get_profile(db: AsyncSession, user_id: int) -> UserOut:
    """当前用户资料 + 会员标识。

    会员不在 users 表，需查 user_membership 后注入（过期已由 crud 惰性降级为免费）。
    前端靠 ``user.role === 1`` 判管理员、``membershipTier`` 显示会员角标。
    """
    user_obj = await user_crud.get_user_by_id(db, user_id)
    if not user_obj:
        raise HTTPException(status_code=404, detail="用户不存在")

    out = UserOut.model_validate(user_obj)
    membership = await membership_crud.get_effective_membership(db, user_id)
    out.membership_tier = 1 if membership else 0
    out.membership_expires_at = membership.expires_at if membership else None
    return out


async def update_avatar(
    db: AsyncSession, user_id: int, file: UploadFile | None
) -> UserOut:
    """更换头像：限流 → 校验 → 落盘 → 更新 users.avatar → 删旧物理文件。

    顺序有讲究：先落盘再写库，写库失败时最多留一个孤儿文件（可清理）；
    反过来会留下指向不存在文件的 URL（前端必然 404）。旧文件只在新旧不同
    且落在本服务目录内时才删（delete_old_avatar 内部判定，防误删外链）。
    """
    if file is None or not file.filename:
        raise HTTPException(status_code=400, detail="请上传头像文件")

    # 按用户维度限流，防止脚本反复上传填满磁盘
    allowed, retry_after = avatar_rate_limiter.allow(f"avatar:{user_id}")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"上传过于频繁，请 {retry_after} 秒后再试",
        )

    avatar_url = await save_avatar(file)

    existing = await user_crud.get_user_by_id(db, user_id)
    old_avatar = existing.avatar if existing else None

    user_obj = await user_crud.update_avatar_url(db, user_id, avatar_url)

    if old_avatar and old_avatar != avatar_url:
        await asyncio.to_thread(delete_old_avatar, old_avatar)

    return UserOut.model_validate(user_obj)


async def update_profile(
    db: AsyncSession, user_id: int, data: UserUpdateRequest
) -> UserOut:
    """更新资料（用户名/昵称/邮箱/手机号），按 JWT 中的用户 ID 定位。"""
    user_obj = await user_crud.update_user(db, user_id, data)
    return UserOut.model_validate(user_obj)


async def change_password(
    db: AsyncSession, user_id: int, data: PasswordChangeRequest
) -> None:
    """修改密码：旧密码校验与换哈希都在 crud（bcrypt 细节不下沉到 service）。

    改密后吊销该用户全部令牌——旧 token 里仍是旧密码的会话必须立即失效，
    否则改密无法阻断已泄露令牌的继续使用。前端收到 401 会跳登录页重登。
    """
    await user_crud.update_password(db, user_id, data)
    await user_crud.revoke_all_user_tokens(db, user_id)
    await db.commit()
