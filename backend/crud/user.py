"""用户数据访问层

职责：账号的查询/注册写入、资料与头像更新、改密码（bcrypt 校验+换哈希）、
JWT 签发与单会话白名单（user_token）。密码与令牌的加解密细节全部在
utils/security.py，本层不做算法选择。
"""

from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.user import User, UserToken
from schemas.user import PasswordChangeRequest, RegisterRequest, UserUpdateRequest
from utils import security


async def get_user_by_id(db: AsyncSession, user_id: int):
    """根据 ID 查询用户"""
    result = await db.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def get_user_by_username(db: AsyncSession, username: str):
    """根据用户名查询用户"""
    result = await db.execute(select(User).where(User.username == username))
    return result.scalar_one_or_none()


async def create_user(db: AsyncSession, data: RegisterRequest) -> User:
    """新增用户

    修正点（原实现有三处会直接报错/丢数据）：
    1. `User(user.username, hash)` 这种位置参数写法在 SQLAlchemy 2.0 声明式模型上不成立，
       会抛 TypeError —— 必须全部用关键字参数；
    2. 原实现少了 `db.add(user)`，commit 时没有任何待写入对象，用户根本存不进库；
    3. `security.get_password_hash` 不存在，`utils/security.py` 里叫 `hash_password`。
    """
    user = User(
        username=data.username,
        password=security.hash_password(data.password),
        nickname=data.nickname,
        role=0,      # 0=普通用户，1=管理员（前端按 role === 1 判管理员，见 02 §0）
        status=1,
    )
    db.add(user)
    await db.commit()
    # 回读主键与 DB 侧默认值（created_at / updated_at 由 DDL 填充）
    await db.refresh(user)
    return user


async def update_user(db: AsyncSession, user_id: int, user_data: UserUpdateRequest):
    """更新用户信息（按用户 ID 更新，不依赖用户名）"""
    existing = await get_user_by_id(db, user_id)
    if not existing:
        raise HTTPException(status_code=404, detail="用户不存在")

    values = user_data.model_dump(exclude_unset=True, exclude_none=True)
    if not values:
        raise HTTPException(status_code=400, detail="没有需要更新的内容")

    stmt = update(User).where(User.id == user_id).values(**values)
    await db.execute(stmt)
    await db.commit()
    # 回读更新后的用户
    updated_user = await get_user_by_id(db, user_id)
    return updated_user


async def update_avatar_url(db: AsyncSession, user_id: int, avatar_url: str) -> User:
    """更新头像 URL：写库前先读出旧 avatar，供路由层删旧物理文件"""
    existing = await get_user_by_id(db, user_id)
    if not existing:
        raise HTTPException(status_code=404, detail="用户不存在")

    stmt = update(User).where(User.id == user_id).values(avatar=avatar_url)
    await db.execute(stmt)
    await db.commit()
    return await get_user_by_id(db, user_id)


async def create_token(db: AsyncSession, user_id: int) -> str:
    """签发登录令牌并落 user_token 白名单（单会话：新登录踢掉旧登录）

    同账号只保留一条有效令牌：先删该用户全部旧 token，再写入新 token。
    鉴权侧 `utils/auth.py::get_current_user` 会查白名单校验，因此旧设备
    在下一次请求时拿到 401「会话已失效」，实现单点登录。

    注意本函数**不提交事务**，由调用方（login_user）在同一事务里连同
    last_login_at 一起 commit，避免令牌落库与登录时间写库分成两次提交。
    """
    token = security.create_access_token(user_id)
    await db.execute(delete(UserToken).where(UserToken.user_id == user_id))
    db.add(UserToken(
        user_id=user_id,
        token=token,
        expires_at=security.token_expiry(token),
    ))
    return token


async def is_token_active(db: AsyncSession, token: str) -> bool:
    """令牌是否在白名单内且未过期（会话唯一性与主动失效的判定依据）"""
    result = await db.execute(
        select(UserToken.id).where(
            UserToken.token == token,
            UserToken.expires_at > datetime.utcnow(),
        )
    )
    return result.scalar_one_or_none() is not None


async def revoke_token(db: AsyncSession, token: str) -> None:
    """吊销单个令牌（退出登录 / 被顶号时清理）"""
    await db.execute(delete(UserToken).where(UserToken.token == token))


async def revoke_all_user_tokens(db: AsyncSession, user_id: int) -> None:
    """吊销该用户全部令牌（改密码 / 禁用账号时使所有会话立即失效）"""
    await db.execute(delete(UserToken).where(UserToken.user_id == user_id))



# 更新密码
async def update_password(db: AsyncSession, user_id: int, user_data: PasswordChangeRequest):
    """修改密码：校验旧密码 -> bcrypt 哈希新密码 -> 按用户 ID 更新"""
    existing = await get_user_by_id(db, user_id)
    if not existing:
        raise HTTPException(status_code=404, detail="用户不存在")

    # 旧密码校验：失败必须明确告知「旧密码错误」。登录接口已经用统一文案避免
    # 「用户名是否存在」的枚举（见 routers/user.py），那是**未认证**场景；本接口的
    # 调用方已持有效令牌、只可能是本人，明确文案不泄露新信息，反而能避免用户
    # 误以为系统故障而反复重试。
    if not security.verify_password(user_data.old_password, existing.password):
        raise HTTPException(status_code=400, detail="旧密码错误")

    stmt = (
        update(User)
        .where(User.id == user_id)
        .values(password=security.hash_password(user_data.new_password))
    )
    await db.execute(stmt)
    await db.commit()