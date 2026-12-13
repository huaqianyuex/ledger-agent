"""登录唯一性（单会话白名单）单元测试

不连 MySQL：验证令牌层的两个不变式——
1. 每次登录签发的 JWT 必须唯一（jti），否则同一秒内两次登录生成相同 token，
   user_token 白名单无法区分新旧会话，旧设备踢不掉；
2. token_expiry 必须与 JWT 的 exp 一致，白名单的过期判定才不会早/晚于令牌本身。

HTTP 层的「新登录踢旧登录 / logout 吊销 / 改密吊销」由
manual_e2e_session_uniqueness.py 走真实后端验证（需要 MySQL）。
"""

from datetime import datetime, timedelta, timezone

import jwt

from config.settings import JWT_SECRET
from utils.security import create_access_token, decode_access_token, token_expiry


def test_tokens_are_unique_within_same_second():
    """同一用户连续签发 20 次，令牌必须两两不同（jti 生效）"""
    tokens = [create_access_token(42) for _ in range(20)]
    assert len(set(tokens)) == 20


def test_jti_present_in_payload():
    payload = decode_access_token(create_access_token(42))
    assert payload["jti"]
    assert payload["sub"] == "42"


def test_token_expiry_matches_jwt_exp():
    token = create_access_token(42, expires_delta=timedelta(hours=2))
    raw_exp = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])["exp"]
    expected = datetime.fromtimestamp(raw_exp, tz=timezone.utc).replace(tzinfo=None)
    assert token_expiry(token) == expected


def test_token_expiry_works_for_expired_token():
    """过期令牌仍可取 exp（关掉 verify_exp），用于白名单落库后由查询判定过期"""
    token = create_access_token(42, expires_delta=timedelta(seconds=-10))
    exp = token_expiry(token)
    assert exp < datetime.utcnow()
