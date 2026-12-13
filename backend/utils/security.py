"""安全工具 — bcrypt 密码哈希 + JWT 令牌

对齐参考项目 utils/security.py（仅 bcrypt），并按既定决策保留 JWT。
bcrypt 使用 $2a$ 前缀，兼容旧 Spring BCryptPasswordEncoder 数据。
"""

import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from config.settings import JWT_EXPIRE_SECONDS, JWT_SECRET

ALGORITHM = "HS256"


def hash_password(plain: str) -> str:
    """bcrypt 哈希，$2a$ 前缀兼容旧数据"""
    salt = bcrypt.gensalt(rounds=10, prefix=b"2a")
    return bcrypt.hashpw(plain.encode(), salt).decode()


def verify_password(plain: str, hashed: str) -> bool:
    """校验密码"""

    # checkpw 会从 hashed里把盐解析出来 用同一个盐重算，再比对摘要部分。所以盐不需要单独存一列，它本来就在哈希串里。
    try:
        return bcrypt.checkpw(plain.encode(), hashed.encode())
    except ValueError:
        return False


def create_access_token(subject, expires_delta: timedelta | None = None) -> str:
    """签发 JWT，subject 写入 sub，jti 保证每次登录令牌唯一

    jti 是令牌吊销的前提：没有它，同一秒内对同一用户签发两次的 JWT 完全相同，
    旧会话无法与新会话区分。user_token 白名单表按整串 token 存，靠 jti 区分。
    """
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(seconds=JWT_EXPIRE_SECONDS)
    )
    payload = {"sub": str(subject), "exp": expire, "jti": secrets.token_hex(16)}
    return jwt.encode(payload, JWT_SECRET, algorithm=ALGORITHM)


def token_expiry(token: str) -> datetime:
    """取 JWT 的 exp（UTC aware → naive UTC），供 user_token.expires_at 落库

    只在本项目自签的令牌上调用；调用前已 decode 验签，这里不再重复验签。
    """
    payload = jwt.decode(token, JWT_SECRET, algorithms=[ALGORITHM], options={"verify_exp": False})
    exp = payload["exp"]
    return datetime.fromtimestamp(exp, tz=timezone.utc).replace(tzinfo=None)


def decode_access_token(token: str) -> dict:
    """解码并校验 JWT，失败抛异常"""
    return jwt.decode(token, JWT_SECRET, algorithms=[ALGORITHM])


def escape_like(keyword: str) -> str:
    r"""转义 LIKE/ILIKE 中的元字符：\% 、\_ 以及 \ 自身。

    使用方式：`Model.col.like(f"%{escape_like(kw)}%", escape="\\")`。
    不转义时，用户输入 `%` 会命中全部行、`_` 会命中任意单字符，
    导致过滤失效或与预期不符。
    """
    if not keyword:
        return ""
    return (
        keyword.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
