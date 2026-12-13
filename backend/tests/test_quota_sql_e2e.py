"""配额原子性的**真实 MySQL** 回归（crud.membership.consume_quota）

为什么单测不够
--------------
`consume_quota` 的条件自增（`UPDATE ... WHERE col < limit`）是配额唯一防线，
它的正确性完全依赖 **InnoDB 行锁 + MySQL 的 ON DUPLICATE KEY UPDATE 语义**——
这两样在假 session / SQLite 上都不存在，所以之前的用例只能断言「调了哪些语句」，
从未真正证明「50 并发只放行 limit 次」。

本用例做什么
------------
1. 连 ``.env`` 里 DATABASE_URL 指向的真实 MySQL；
2. 建一个**独立 scratch 库**，把 ``ai_usage_daily`` 用 ``CREATE TABLE ... LIKE``
   复制过去（只复制列/索引/唯一键，**不复制外键**，因此不依赖 users 表，
   也绝不碰业务库里的数据）；
3. 50 个协程各自独立连接并发调 ``consume_quota``，断言准入次数**严格等于** limit；
4. 再打一轮，断言全部拒绝（额度已满）；
5. 结束时 DROP 掉整个 scratch 库。

门控
----
默认不跑（pytest 基线必须与 MySQL 是否可用解耦）：
    RUN_E2E=1 pytest tests/test_quota_sql_e2e.py -q
"""

import asyncio
import os
import secrets

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 门控：默认跳过，避免 CI/无 MySQL 环境出现环境性失败
pytestmark = pytest.mark.skipif(
    os.getenv("RUN_E2E") != "1",
    reason="需要真实 MySQL：设 RUN_E2E=1 开启（连 .env 的 DATABASE_URL）",
)

# 并发规模与临时库名
CONCURRENCY = 50
_SCRATCH_DB = "bookkeeping_fastapi_quota_e2e"

# ai_usage_daily 的建表来源（业务库里的真实表结构，用 LIKE 复制）
_SOURCE_TABLE = "ai_usage_daily"


def _base_database_url() -> str | None:
    """取真实库连接串：优先环境变量，其次 .env 文件（conftest 会把 env 设成 unit_test）"""
    env_url = os.getenv("E2E_DATABASE_URL")
    if env_url:
        return env_url
    try:
        from dotenv import dotenv_values
    except ImportError:          # python-dotenv 未装：无法确定真实库
        return None
    values = dotenv_values(os.path.join(_PROJECT_ROOT, ".env"))
    return values.get("DATABASE_URL") or None


def _split_url(url: str) -> tuple[str, str, str]:
    """拆成 (server_url, db_name, query)：server_url 不带库名，用于 CREATE/DROP DATABASE"""
    head, _, query = url.partition("?")
    prefix, _, db_name = head.rpartition("/")
    return prefix + "/", db_name, query


def _scratch_url(server_url: str, query: str) -> str:
    return f"{server_url}{_SCRATCH_DB}" + (f"?{query}" if query else "")


def _require_asyncmy_available() -> None:
    """库驱动缺失时跳过（例如只装了 aiomysql 之外的驱动）"""
    pytest.importorskip("aiomysql")


@pytest.mark.asyncio
async def test_consume_quota_admits_exactly_limit_under_50_concurrency():
    """50 并发抢 limit 个额度：准入次数必须严格等于 limit，且计数不超限"""
    _require_asyncmy_available()
    base_url = _base_database_url()
    if not base_url:
        pytest.skip("未找到 DATABASE_URL（.env 缺失或未配置），无法连接真实 MySQL")

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from config.settings import MEMBERSHIP_PLANS
    from crud import membership as membership_crud

    server_url, source_db, query = _split_url(base_url)
    if not source_db:
        pytest.skip(f"DATABASE_URL 未指定库名，无法定位 {_SOURCE_TABLE} 的表结构")

    limit = MEMBERSHIP_PLANS[0]["daily_chat"]
    plan = dict(MEMBERSHIP_PLANS[0])          # 真实权益口径，不硬编码额度
    kind = "chat"
    # user_id 用随机大整数：scratch 表无外键，不必造 users 行；也不会与历史行撞唯一键
    user_id = secrets.randbelow(2_000_000_000) + 1

    server_engine = create_async_engine(server_url, isolation_level="AUTOCOMMIT")
    # pool_size 必须 ≥ 并发数，否则会话在连接池上排队 → 变成串行，测不出竞态
    scratch_engine = create_async_engine(
        _scratch_url(server_url, query), pool_size=CONCURRENCY, max_overflow=0
    )
    session_factory = async_sessionmaker(scratch_engine, expire_on_commit=False)

    try:
        # ---- 1. 建独立 scratch 库 + 按真实表结构复制 ai_usage_daily ----
        async with server_engine.connect() as conn:
            await conn.execute(text(f"CREATE DATABASE IF NOT EXISTS `{_SCRATCH_DB}`"))
            await conn.execute(text(
                f"CREATE TABLE IF NOT EXISTS `{_SCRATCH_DB}`.`{_SOURCE_TABLE}` "
                f"LIKE `{source_db}`.`{_SOURCE_TABLE}`"
            ))

        async with session_factory() as db:
            await db.execute(text(f"DELETE FROM `{_SOURCE_TABLE}`"))
            await db.commit()

        # ---- 2. 50 并发抢额度 ----
        async def _one_attempt() -> bool:
            async with session_factory() as db:
                admitted, _, _ = await membership_crud.consume_quota(db, user_id, plan, kind)
                return admitted

        admitted_flags = await asyncio.gather(*[_one_attempt() for _ in range(CONCURRENCY)])
        admitted = sum(1 for ok in admitted_flags if ok)

        async with session_factory() as db:
            final_count = (await db.execute(text(
                f"SELECT chat_count FROM `{_SOURCE_TABLE}` "
                "WHERE user_id = :uid AND usage_date = CURDATE()"
            ), {"uid": user_id})).scalar_one()

        assert admitted == limit, (
            f"{CONCURRENCY} 并发抢 {limit} 个额度，实际准入 {admitted} 次"
            f"（>limit 说明条件自增不是原子的，配额形同虚设）"
        )
        assert final_count == limit, f"计数应与准入次数一致，实际 chat_count={final_count}"

        # ---- 3. 额度已满：再打一轮必须全部拒绝 ----
        second_round = await asyncio.gather(*[_one_attempt() for _ in range(CONCURRENCY // 2)])
        assert not any(second_round), "额度已满后不应再有任何准入"
    finally:
        await scratch_engine.dispose()
        # 清理：无论断言是否失败都删掉 scratch 库，绝不在业务库留下残留
        try:
            async with server_engine.connect() as conn:
                await conn.execute(text(f"DROP DATABASE IF EXISTS `{_SCRATCH_DB}`"))
        finally:
            await server_engine.dispose()
