"""utils.security 单元测试 — 密码哈希 / JWT / LIKE 转义 / 登录限流桶

登录限流为何放在本文件：它防的是在线口令爆破（当前口令被限制为 6 位纯数字，
10^6 可枚举），属于账号安全机制而非业务逻辑。用例走**纯单元**而非 HTTP：
`ip|username` 桶在第 5 次就会先锁住，走 HTTP 永远测不到账号维度桶的 20 次阈值。
"""

from datetime import timedelta

import jwt
import pytest

from utils.security import (
    create_access_token,
    decode_access_token,
    escape_like,
    hash_password,
    verify_password,
)
from utils.throttle import LoginThrottle, login_user_throttle


class TestPassword:
    def test_hash_and_verify_roundtrip(self):
        hashed = hash_password("s3cret-密码")
        assert hashed.startswith("$2a$")  # 兼容旧 Spring BCrypt 前缀
        assert verify_password("s3cret-密码", hashed)

    def test_wrong_password_fails(self):
        hashed = hash_password("correct")
        assert not verify_password("wrong", hashed)

    def test_verify_malformed_hash_returns_false(self):
        """坏哈希不应抛异常，直接返回 False"""
        assert verify_password("x", "not-a-bcrypt-hash") is False


class TestJwt:
    def test_roundtrip(self):
        token = create_access_token(42)
        payload = decode_access_token(token)
        assert payload["sub"] == "42"

    def test_expired_token_rejected(self):
        token = create_access_token(1, expires_delta=timedelta(seconds=-10))
        with pytest.raises(jwt.ExpiredSignatureError):
            decode_access_token(token)

    def test_tampered_signature_rejected(self):
        token = create_access_token(1)
        with pytest.raises(jwt.InvalidSignatureError):
            decode_access_token(token[:-3] + "abc")


class TestEscapeLike:
    def test_escapes_meta_characters(self):
        assert escape_like("100%") == "100\\%"
        assert escape_like("a_b") == "a\\_b"
        assert escape_like("a\\b") == "a\\\\b"

    def test_empty_and_plain(self):
        assert escape_like("") == ""
        assert escape_like("普通关键词") == "普通关键词"


class TestLoginUserThrottle:
    """账号维度兜底桶：跨 IP 累计同一账号失败

    `ip|username` 桶换 IP 即重置 → 分布式撞库可在每个 IP 下只失败 4 次；
    本桶不区分 IP，只按账号累计，阈值放宽到 20 次 / 15 分钟窗口，
    兼顾 NAT 共享出口下「同一出口很多人共用一个账号」的正常场景。
    """

    def test_configured_looser_than_ip_bucket(self):
        """参数口径：阈值/窗口必须比 ip|username 的 5 次/5 分钟宽松"""
        assert (login_user_throttle.max_fails, login_user_throttle.window) == (20, 900)
        assert login_user_throttle.throttle_seconds == 900
        assert login_user_throttle.max_fails > LoginThrottle().max_fails

    def test_locks_on_20th_failure_only(self):
        key = "user|alice"

        for _ in range(19):
            login_user_throttle.record_fail(key)
        locked, retry_after = login_user_throttle.is_locked(key)
        assert (locked, retry_after) == (False, 0)   # 第 19 次仍未锁（防误伤）

        login_user_throttle.record_fail(key)         # 第 20 次触及阈值
        locked, retry_after = login_user_throttle.is_locked(key)
        assert locked is True
        assert retry_after > 0

    def test_reset_unlocks_account(self):
        """登录成功即洗清该账号计数（路由在成功分支调用 reset）"""
        key = "user|bob"
        for _ in range(login_user_throttle.max_fails):
            login_user_throttle.record_fail(key)
        assert login_user_throttle.is_locked(key)[0] is True

        login_user_throttle.reset(key)

        assert login_user_throttle.is_locked(key) == (False, 0)
        assert key not in login_user_throttle._buckets

    def test_buckets_are_per_account(self):
        """一个账号被锁不影响其它账号（本桶不能变成全局锁）"""
        for _ in range(login_user_throttle.max_fails):
            login_user_throttle.record_fail("user|carol")

        assert login_user_throttle.is_locked("user|carol")[0] is True
        assert login_user_throttle.is_locked("user|dave") == (False, 0)
