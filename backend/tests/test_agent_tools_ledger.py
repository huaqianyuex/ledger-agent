"""账本工具：批量原子性、幂等、改删回读（SQLite 内存库）。"""

from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent.executor import execute
from agent.schemas import RunContext
from agent.tools import ledger as ledger_tools  # noqa: F401  （注册）
from models.agent import AgentConfirmation, AgentRun, AgentStep
from models.base import Base
from models.category import Category
from models.ledger import Ledger, LedgerInvite, LedgerMember
from models.record import Record
from models.user import User, UserToken
from services.ledger_scope import personal_scope

TODAY = date(2026, 12, 10)


@pytest_asyncio.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        session.add_all(
            [
                Category(id=1, user_id=None, ledger_id=None, name="餐饮", type=0, status=1),
                Category(id=2, user_id=None, ledger_id=None, name="其他", type=0, status=1),
                Category(id=3, user_id=None, ledger_id=None, name="工资", type=1, status=1),
            ]
        )
        await session.commit()
        yield session
    await engine.dispose()


def ctx(db, run_id="r_1") -> RunContext:
    return RunContext(
        db=db,
        user_id=1,
        run_id=run_id,
        session_id=None,
        channel="web",
        scope=personal_scope(1),
        today=TODAY,
        idempotency_key=run_id,
    )


async def _create(db, run_id="r_1", **overrides):
    args = {
        "items": [{"amount": "35.00", "type": 0, "categoryId": 1,
                   "date": TODAY.isoformat(), "remark": "午饭"}],
        "idempotencyKey": run_id,
        "source": "text",
    }
    args.update(overrides)
    return await execute(ctx(db, run_id), "ledger.create_transactions", args)


async def _count(db) -> int:
    return (await db.execute(select(func.count(Record.id)))).scalar_one()


@pytest.mark.asyncio
async def test_create_persists_and_verifies(db):
    result = await _create(db)
    assert result.ok, result.error
    assert result.data["created"][0]["amount"] == "35.00"
    assert await _count(db) == 1

    record = (await db.execute(select(Record))).scalar_one()
    assert record.amount == Decimal("35.00")
    assert record.category_id == 1
    assert record.remark == "午饭"


@pytest.mark.asyncio
async def test_replay_same_run_does_not_duplicate(db):
    first = await _create(db)
    assert first.ok
    second = await _create(db, run_id="r_1")
    assert second.ok
    assert second.data["duplicates"]
    assert await _count(db) == 1


@pytest.mark.asyncio
async def test_batch_is_all_or_nothing(db):
    args = {
        "items": [
            {"amount": "35.00", "type": 0, "categoryId": 1, "date": TODAY.isoformat()},
            {"amount": "18.00", "type": 0, "categoryId": 999, "date": TODAY.isoformat()},
        ],
        "idempotencyKey": "r_bad",
        "source": "text",
    }
    result = await execute(ctx(db, "r_bad"), "ledger.create_transactions", args)
    assert not result.ok
    assert result.error.code.value == "INVALID_ARGUMENT"
    assert await _count(db) == 0


@pytest.mark.asyncio
async def test_update_writes_before_after_and_updates_row(db):
    created = await _create(db, run_id="r_upd")
    record_id = created.data["created"][0]["id"]
    result = await execute(
        ctx(db, "r_upd"),
        "ledger.update_transaction",
        {
            "recordId": record_id,
            "patch": {"amount": "38.00"},
            "reason": "用户修正",
            "idempotencyKey": "r_upd",
        },
    )
    assert result.ok, result.error
    assert result.data["before"]["amount"] == "35.00"
    row = (await db.execute(select(Record).where(Record.id == record_id))).scalar_one()
    assert row.amount == Decimal("38.00")


@pytest.mark.asyncio
async def test_delete_is_soft_and_idempotent(db):
    created = await _create(db, run_id="r_del")
    record_id = created.data["created"][0]["id"]
    first = await execute(
        ctx(db, "r_del"),
        "ledger.delete_transaction",
        {"recordId": record_id, "idempotencyKey": "r_del"},
    )
    assert first.ok, first.error
    row = (await db.execute(select(Record).where(Record.id == record_id))).scalar_one()
    assert row.status == 0

    second = await execute(
        ctx(db, "r_del"),
        "ledger.delete_transaction",
        {"recordId": record_id, "idempotencyKey": "r_del"},
    )
    assert second.ok
    assert second.data["alreadyDeleted"] is True