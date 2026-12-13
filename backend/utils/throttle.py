"""登录频率限制 —— 防在线爆破的兜底措施（P2-4.1）

后端口径（多 worker 就绪）：
- REDIS_URL 未配置（默认）：进程内滑动窗口（`{username|ip: (fails, last_ts)}`），
  单 worker 行为与旧版完全一致；
- REDIS_URL 已配置：登录三桶与邀请/导出滑动窗口限流切到 Redis 共享计数
  （RedisLoginThrottle / RedisSlidingWindowRateLimiter），多 worker 各算各的
  问题消除；redis 未安装或连接失败时自动回退进程内并记 warning（可用性优先，
  Redis 抖动不应把登录/导出主链路一起拖死）。
- Redis 路径为同步单往返（EVAL / INCR），会短暂阻塞事件循环；局域网 Redis
  通常 <1ms。若要彻底消除阻塞，后续可整体切 redis.asyncio，接口形状不变。

调用侧：
    from utils.throttle import login_throttle
    ...
    locked, remain = login_throttle.is_locked(key)
    if locked:
        raise HTTPException(429, f"尝试过于频繁，请 {remain} 秒后再试")
    if not password_ok:
        login_throttle.record_fail(key)
    else:
        login_throttle.reset(key)
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass

from config import settings as cfg_settings
from config.settings import VOICE_RATE_LIMIT_PER_MIN

logger = logging.getLogger(__name__)

try:  # redis 是可选依赖：未安装时所有限流回退进程内（单 worker 行为不变）
    import redis as redis_mod
except ImportError:  # pragma: no cover - 取决于部署环境
    redis_mod = None


@dataclass
class _Bucket:
    fails: int
    first_ts: float


class LoginThrottle:
    """滑动窗口计数器：同 key 在 window 秒内累计 max_fails 次失败即锁 throttle_seconds 秒"""

    def __init__(
        self,
        max_fails: int = 5,
        window: int = 300,           # 失败计数窗口：5 分钟
        throttle_seconds: int = 900,  # 触发阈值后锁定：15 分钟
        gc_interval: int = 600,       # 桶清理间隔
    ) -> None:
        self.max_fails = max_fails
        self.window = window
        self.throttle_seconds = throttle_seconds
        self.gc_interval = gc_interval
        self._buckets: dict[str, _Bucket] = {}
        self._locked: dict[str, float] = {}  # key -> 解锁时间戳
        self._last_gc = time.time()
        self._lock = threading.Lock()

    def _gc_if_needed(self) -> None:
        now = time.time()
        if now - self._last_gc < self.gc_interval:
            return
        cutoff = now - max(self.window, self.throttle_seconds)
        self._buckets = {k: v for k, v in self._buckets.items() if v.first_ts > cutoff}
        self._locked = {k: v for k, v in self._locked.items() if v > now}
        self._last_gc = now

    def is_locked(self, key: str) -> tuple[bool, int]:
        """返回 (是否被锁, 剩余秒数)；剩余秒数为 0 表示未锁"""
        with self._lock:
            self._gc_if_needed()
            until = self._locked.get(key, 0)
            now = time.time()
            if until > now:
                return True, int(until - now) + 1
            if until:
                # 已过期，清理
                self._locked.pop(key, None)
                self._buckets.pop(key, None)
            return False, 0

    def record_fail(self, key: str) -> None:
        with self._lock:
            self._gc_if_needed()
            now = time.time()
            bucket = self._buckets.get(key)
            if bucket is None or now - bucket.first_ts > self.window:
                self._buckets[key] = _Bucket(fails=1, first_ts=now)
                return
            bucket.fails += 1
            if bucket.fails >= self.max_fails:
                self._locked[key] = now + self.throttle_seconds
                self._buckets.pop(key, None)

    def reset(self, key: str) -> None:
        """登录成功时清空计数与锁，避免正常用户被误伤"""
        with self._lock:
            self._buckets.pop(key, None)
            self._locked.pop(key, None)


_REDIS_WARNED = False


def _connect_shared_redis():
    """按 REDIS_URL 建立共享 Redis 客户端（from_url 惰性连接，导入期不阻塞）。"""
    url = cfg_settings.REDIS_URL
    if not url:
        return None
    if redis_mod is None:
        return None
    try:
        return redis_mod.Redis.from_url(
            url, socket_timeout=2, socket_connect_timeout=2, decode_responses=True,
        )
    except Exception as exc:  # pragma: no cover - 取决于部署环境
        logger.warning("Redis 客户端创建失败（%s）：%s", url, exc)
        return None


_shared_redis_client = None
_shared_redis_checked = False


def _shared_redis():
    """进程内共享 Redis 客户端（只创建一次）；不可用时返回 None 并记一次 warning。"""
    global _shared_redis_client, _shared_redis_checked
    if _shared_redis_checked:
        return _shared_redis_client
    _shared_redis_checked = True
    client = _connect_shared_redis()
    if client is None and cfg_settings.REDIS_URL:
        global _REDIS_WARNED
        if not _REDIS_WARNED:
            _REDIS_WARNED = True
            logger.warning(
                "REDIS_URL 已配置但 Redis 不可用（未安装 redis 或连接失败），"
                "限流回退进程内滑动窗口——多 worker 部署下各 worker 计数独立，"
                "请修复 Redis 后重启。",
            )
    _shared_redis_client = client
    return client


class RedisSlidingWindowRateLimiter:
    """滑动窗口放行计数的 Redis 版：与 SlidingWindowRateLimiter 同接口。

    - 单键 zset（score=时间戳，member=唯一 token），EVAL 一次原子完成
      「清理过期成员 + 计数 + 占位」，多 worker 共享同一窗口；
    - PEXPIRE 随每次 allow 刷新键 TTL（window 的 2 倍），避免活跃键无限堆积；
    - Redis 不可用时 fail-open（记 error 日志后放行）：限流器故障不应把
      登录/导出主链路一起拖死；生产上 Redis 抖动应由监控告警兜底。
    """

    _ALLOW_LUA = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local cutoff = now - window
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', cutoff)
local count = redis.call('ZCARD', KEYS[1])
if count >= tonumber(ARGV[3]) then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local wait = tonumber(oldest[2]) + window - now
  return {0, math.ceil(wait)}
end
redis.call('ZADD', KEYS[1], now, ARGV[4])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[5]))
return {1, 0}
"""

    _REFUND_LUA = """
local last = redis.call('ZRANGE', KEYS[1], -1, -1)
if last then
  redis.call('ZREM', KEYS[1], last[1])
end
return 1
"""

    def __init__(self, client=None, max_calls: int = 5, window: int = 60) -> None:
        self.max_calls = max_calls
        self.window = window
        self._client = client if client is not None else _shared_redis()
        if self._client is None:  # pragma: no cover - 工厂保证已判空
            raise RuntimeError("RedisSlidingWindowRateLimiter 需要可用的 Redis 客户端")

    def allow(self, key: str) -> tuple[bool, int]:
        """返回 (是否放行, 还需等待秒数)；与进程内版同口径"""
        try:
            now = time.time()
            member = f"{now:.6f}:{uuid.uuid4().hex}"
            ok, retry = self._client.eval(
                self._ALLOW_LUA, 1, f"rl:sw:{key}",
                now, self.window, self.max_calls, member, int(self.window * 2 * 1000),
            )
            return bool(ok), int(retry)
        except Exception:
            logger.error("Redis 滑动窗口限流失败，fail-open 放行：key=%s", key, exc_info=True)
            return True, 0

    def refund(self, key: str) -> None:
        """退还最近一次占位（score 最大者），语义同进程内版"""
        try:
            self._client.eval(self._REFUND_LUA, 1, f"rl:sw:{key}")
        except Exception:
            logger.error("Redis 滑动窗口退还失败（不影响主流程）：key=%s", key, exc_info=True)


class RedisLoginThrottle:
    """LoginThrottle 的 Redis 版：多 worker 共享失败计数与锁，接口形状不变。

    键设计：
    - ``lt:cnt:{key}`` 失败计数，INCR 原子累加，TTL=window（随最近一次失败
      滑动刷新）；
    - ``lt:lock:{key}`` 锁值 1，TTL=throttle_seconds，到期自动解锁。

    与进程内版的口径差异：进程内版窗口锚定在**首次**失败时刻，Redis 版每次
    失败刷新 TTL、窗口随失败活动滑动——两者都是「window 内累计 max_fails 次
    即锁」，对爆破防护等效，Redis 版不会因窗口锚定低估持续型攻击。
    Redis 命令失败时 fail-open（记 error 日志后按未锁处理）。
    """

    def __init__(
        self,
        client=None,
        max_fails: int = 5,
        window: int = 300,
        throttle_seconds: int = 900,
    ) -> None:
        self.max_fails = max_fails
        self.window = window
        self.throttle_seconds = throttle_seconds
        self._client = client if client is not None else _shared_redis()
        if self._client is None:  # pragma: no cover - 工厂保证已判空
            raise RuntimeError("RedisLoginThrottle 需要可用的 Redis 客户端")

    def is_locked(self, key: str) -> tuple[bool, int]:
        """返回 (是否被锁, 剩余秒数)；锁键带 TTL，到期自动解锁"""
        try:
            ttl = self._client.ttl(f"lt:lock:{key}")
            if ttl is not None and ttl > 0:
                return True, int(ttl) + 1
            return False, 0
        except Exception:
            logger.error("Redis 登录锁查询失败，fail-open 按未锁处理：key=%s", key, exc_info=True)
            return False, 0

    def record_fail(self, key: str) -> None:
        try:
            cnt = self._client.incr(f"lt:cnt:{key}")
            if int(cnt) == 1:
                self._client.expire(f"lt:cnt:{key}", self.window)
            if int(cnt) >= self.max_fails:
                self._client.set(f"lt:lock:{key}", 1, ex=self.throttle_seconds)
        except Exception:
            logger.error("Redis 登录失败计数失败，fail-open 跳过计数：key=%s", key, exc_info=True)

    def reset(self, key: str) -> None:
        """登录成功时清空计数与锁，避免正常用户被误伤"""
        try:
            self._client.delete(f"lt:cnt:{key}", f"lt:lock:{key}")
        except Exception:
            logger.error("Redis 登录计数重置失败（不影响登录）：key=%s", key, exc_info=True)


def make_login_throttle(
    max_fails: int = 5,
    window: int = 300,
    throttle_seconds: int = 900,
) -> LoginThrottle | RedisLoginThrottle:
    """登录限流器工厂：REDIS_URL 配置且 redis 可用 → Redis 共享计数，否则进程内。"""
    client = _shared_redis()
    if client is not None:
        return RedisLoginThrottle(
            client=client, max_fails=max_fails,
            window=window, throttle_seconds=throttle_seconds,
        )
    return LoginThrottle(max_fails=max_fails, window=window, throttle_seconds=throttle_seconds)


login_throttle = make_login_throttle()

# IP 维度兜底：`ip|username` 键换用户名即重置计数，分布式撞库 6 位数字口令
# 可以在每个用户名下都只失败 4 次。纯 IP 桶阈值更高（校内/公司 NAT 出口共享 IP，
# 太低会误锁一整片正常用户），只拦"同 IP 高频扫不同用户名"的脚本。
login_ip_throttle = make_login_throttle(max_fails=20, window=300, throttle_seconds=900)

# 账号维度兜底：`ip|username` 桶换 IP 即重置，分布式撞库可在每个 IP 下只失败 4 次。
# 本桶跨 IP 累计同一账号的失败，window 放宽到 15 分钟、阈值 20 次，
# 兼顾 NAT 共享出口下的正常用户（同一账号被 20 次打错密码已属异常）。
login_user_throttle = make_login_throttle(max_fails=20, window=900, throttle_seconds=900)


class SlidingWindowRateLimiter:
    """滑动窗口放行计数：window 秒内同 key 最多 max_calls 次。

    与 LoginThrottle 的区别：这里是「成功也计数」的放行限流，
    不涉及锁定与失败累积，用于高频调用的外部服务入口（如语音转写）。
    """

    def __init__(self, max_calls: int = 5, window: int = 60, gc_interval: int = 300) -> None:
        self.max_calls = max_calls
        self.window = window
        self.gc_interval = gc_interval
        self._hits: dict[str, deque[float]] = {}
        self._last_gc = time.time()
        self._lock = threading.Lock()

    def _gc_if_needed(self, now: float) -> None:
        if now - self._last_gc < self.gc_interval:
            return
        cutoff = now - self.window
        self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > cutoff}
        self._last_gc = now

    def allow(self, key: str) -> tuple[bool, int]:
        """返回 (是否放行, 还需等待秒数)；放行时等待秒数为 0"""
        with self._lock:
            now = time.time()
            self._gc_if_needed(now)
            dq = self._hits.setdefault(key, deque())
            cutoff = now - self.window
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_calls:
                return False, int(dq[0] + self.window - now) + 1
            dq.append(now)
            return True, 0

    def refund(self, key: str) -> None:
        """退还一次占位：外部调用**失败**时调用，撤销本次 allow 记下的命中。

        为什么是「先占后还」而不是「成功才记」
        ------------------------------------
        早先的实现是 check()（只查）+ record()（只记），两次各自加锁、中间隔着
        一次 await 外部调用。单事件循环下 N 个并发请求可以全部通过 check（发生在
        任何一次 record 落地之前）再依次执行，限流额度被放大 N 倍——而并发刷量
        恰恰是限流要防的攻击形态，等于护栏在真正需要时失效。

        现在改为 allow()（原子「查 + 记」）+ 失败时 refund()：
        占位发生在进入临界区时，不再有 check→await→record 的窗口；失败路径退还，
        既保证「失败不消耗成本额度」的原有语义，又不会把并发放行量放大。
        """
        with self._lock:
            dq = self._hits.get(key)
            if dq:
                dq.pop()
                if not dq:
                    self._hits.pop(key, None)


# 语音转写按用户限流：ASR 是按次计费的外部调用，先于配额闸门发生，需独立成本防护
voice_rate_limiter = SlidingWindowRateLimiter(
    max_calls=VOICE_RATE_LIMIT_PER_MIN, window=60
)


def make_sliding_rate_limiter(
    max_calls: int = 5, window: int = 60
) -> SlidingWindowRateLimiter | RedisSlidingWindowRateLimiter:
    """滑动窗口限流器工厂：REDIS_URL 配置且 redis 可用 → Redis 共享计数，否则进程内。

    邀请创建/接受（services/ledger.py）、CSV 导出（routers/statistics.py）等
    需要跨 worker 一致的限流点统一走本工厂；未配置 REDIS_URL 时返回进程内实例，
    行为、接口与旧版完全一致（单 worker 部署零改动）。
    """
    client = _shared_redis()
    if client is not None:
        return RedisSlidingWindowRateLimiter(client=client, max_calls=max_calls, window=window)
    return SlidingWindowRateLimiter(max_calls=max_calls, window=window)


class TtlCache:
    """带 TTL 的进程内键值缓存（单 worker 口径，与限流器同生命周期约束）。

    用途：把「一次昂贵计算的产物」在短时间内复用，避免同一业务流程重复付费。
    当前服务于记账预览——dryRun 预览已跑过一次 LLM 解析，确认时按 previewId
    读回同一份 Parsed，**省掉第二次模型调用**。

    设计取舍：
    - **有容量上限**：超过 max_entries 时按插入顺序淘汰最旧的一批（dict 保持
      插入序，等价 FIFO）。不设上限的话，被反复预览却从不确认的请求会把内存撑大。
    - **读取不删除**：确认请求可能因网络抖动重发，删掉就没得复用了；过期与容量
      淘汰已足以回收，无需 pop 语义。
    - **多 worker 部署命中率下降但不影响正确性**：各进程独立缓存，未命中一律
      回退到重新计算（调用方必须实现该回退），因此只是变慢、不会算错。
    """

    def __init__(self, ttl: float = 300.0, max_entries: int = 500,
                 gc_interval: int = 60) -> None:
        self.ttl = ttl
        self.max_entries = max_entries
        self.gc_interval = gc_interval
        self._store: dict[str, tuple[float, object]] = {}
        self._last_gc = time.time()
        self._lock = threading.Lock()

    def _purge_expired(self, now: float) -> None:
        expired = [k for k, (exp, _) in self._store.items() if exp <= now]
        for k in expired:
            self._store.pop(k, None)

    def _gc_if_needed(self, now: float) -> None:
        if now - self._last_gc < self.gc_interval:
            return
        self._purge_expired(now)
        self._last_gc = now

    def _evict_overflow(self) -> None:
        while len(self._store) > self.max_entries:
            oldest = next(iter(self._store), None)
            if oldest is None:
                return
            self._store.pop(oldest, None)

    def set(self, key: str, value: object) -> None:
        with self._lock:
            now = time.time()
            self._gc_if_needed(now)
            self._store[key] = (now + self.ttl, value)
            self._evict_overflow()

    def get(self, key: str) -> object | None:
        """命中且未过期则返回值；未命中/已过期返回 None（过期项顺手删除）"""
        with self._lock:
            item = self._store.get(key)
            if item is None:
                return None
            exp, value = item
            if exp <= time.time():
                self._store.pop(key, None)
                return None
            return value

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
