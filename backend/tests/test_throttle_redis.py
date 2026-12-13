"""Redis 限流后端单元测试 —— 用假 Redis 覆盖 utils/throttle 的 Redis 实现。

不依赖真实 Redis 服务：FakeRedis 只实现本模块用到的命令集（eval / incr /
expire / get / set / delete / ttl），按与 Lua 脚本等价的 Python 语义执行，
保证多 worker 共享计数逻辑可回归。真实 Redis 上的行为由部署验收覆盖。

conftest 已强制 REDIS_URL=""，应用单例全部是进程内实现；本文件直接实例化
Redis 限流器并注入 FakeRedis，绕开工厂的环境判定。
"""

import math

import pytest

from config import settings as cfg_settings
from utils import throttle


class FakeRedis:
    """仅实现 utils.throttle Redis 限流器用到的命令集。"""

    def __init__(self):
        self.zsets: dict[str, dict[str, float]] = {}
        self.strings: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def eval(self, script, numkeys, *keys_and_args):
        keys = list(keys_and_args[:numkeys])
        args = list(keys_and_args[numkeys:])
        if "ZRANGE" in script and "ZREM" in script and "ZADD" not in script:
            return self._refund_eval(keys[0])
        if "ZREMRANGEBYSCORE" in script:
            return self._sliding_window_eval(keys[0], args)
        raise AssertionError(f"未识别的脚本: {script[:48]!r}")

    def _sliding_window_eval(self, key, args):
        now, window, max_calls, member, ttl_ms = args
        zset = self.zsets.setdefault(key, {})
        cutoff = float(now) - float(window)
        for m in [m for m, s in zset.items() if s <= cutoff]:
            del zset[m]
        if len(zset) >= int(max_calls):
            oldest = min(zset.values())
            wait = oldest + float(window) - float(now)
            return [0, math.ceil(wait)]
        zset[member] = float(now)
        return [1, 0]

    def _refund_eval(self, key):
        zset = self.zsets.get(key)
        if zset:
            last = max(zset, key=zset.get)
            del zset[last]
        return [1]

    def incr(self, key):
        self.strings[key] = str(int(self.strings.get(key, "0")) + 1)
        return int(self.strings[key])

    def expire(self, key, ttl):
        self.ttls[key] = int(ttl)
        return 1

    def get(self, key):
        return self.strings.get(key)

    def set(self, key, value, ex=None):
        self.strings[key] = str(value)
        if ex is not None:
            self.ttls[key] = int(ex)
        return True

    def delete(self, *keys):
        n = 0
        for k in keys:
            if k in self.strings:
                del self.strings[k]
                n += 1
            if k in self.zsets:
                del self.zsets[k]
                n += 1
            self.ttls.pop(k, None)
        return n

    def ttl(self, key):
        if key not in self.strings:
            return -2
        return self.ttls.get(key, -1)


def test_redis_sliding_window_allows_up_to_max_then_denies():
    limiter = throttle.RedisSlidingWindowRateLimiter(
        client=FakeRedis(), max_calls=3, window=60,
    )
    for _ in range(3):
        assert limiter.allow("k") == (True, 0)
    ok, retry = limiter.allow("k")
    assert ok is False
    assert retry > 0  # retry_after 指向窗口内最早一次占位


def test_redis_sliding_window_refund_restores_quota():
    limiter = throttle.RedisSlidingWindowRateLimiter(
        client=FakeRedis(), max_calls=1, window=60,
    )
    assert limiter.allow("k")[0] is True
    assert limiter.allow("k")[0] is False
    limiter.refund("k")
    assert limiter.allow("k")[0] is True  # 退还后配额恢复


def test_redis_login_throttle_locks_after_max_fails_and_reset_clears():
    t = throttle.RedisLoginThrottle(
        client=FakeRedis(), max_fails=3, window=300, throttle_seconds=900,
    )
    t.record_fail("user|bob")
    t.record_fail("user|bob")
    assert t.is_locked("user|bob") == (False, 0)
    t.record_fail("user|bob")  # 第 3 次触及阈值 → 锁
    locked, remain = t.is_locked("user|bob")
    assert locked is True and 0 < remain <= 901
    t.reset("user|bob")
    assert t.is_locked("user|bob") == (False, 0)


def test_redis_login_throttle_lock_isolates_keys():
    t = throttle.RedisLoginThrottle(
        client=FakeRedis(), max_fails=2, window=300, throttle_seconds=900,
    )
    for _ in range(2):
        t.record_fail("user|alice")
    assert t.is_locked("user|alice")[0] is True
    assert t.is_locked("user|carol") == (False, 0)  # 键之间互不误伤


def test_factory_uses_redis_when_client_available(monkeypatch):
    monkeypatch.setattr(throttle, "_shared_redis", lambda: FakeRedis())
    limiter = throttle.make_sliding_rate_limiter(max_calls=2, window=60)
    login = throttle.make_login_throttle(max_fails=5, window=300, throttle_seconds=900)
    assert isinstance(limiter, throttle.RedisSlidingWindowRateLimiter)
    assert isinstance(login, throttle.RedisLoginThrottle)


def test_factory_falls_back_to_memory_without_redis(monkeypatch):
    monkeypatch.setattr(cfg_settings, "REDIS_URL", "")
    monkeypatch.setattr(throttle, "_shared_redis_checked", False)
    monkeypatch.setattr(throttle, "_shared_redis_client", None)
    limiter = throttle.make_sliding_rate_limiter(max_calls=2, window=60)
    login = throttle.make_login_throttle()
    assert isinstance(limiter, throttle.SlidingWindowRateLimiter)
    assert isinstance(login, throttle.LoginThrottle)
    assert hasattr(limiter, "_hits") and hasattr(login, "_buckets")  # conftest 隔离依赖这些属性
