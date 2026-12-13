"""撤销令牌：删除 7 天 / 修改 5 分钟内恢复，单次消费、过期失效。"""

import pytest
import pytest_asyncio
from datetime import date, timedelta
from decimal import Decimal
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent import undo
from agent.executor import execute
from agent.schemas import RunContext
from agent.tools import ledger as ledger_tools  # noqa: F401  （注册）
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
            ]
        )
        await session.commit()
        yield session
    await engine.dispose()


def ctx(db, run_id="r_1") -> RunContext:
    return RunContext(
        db=db, user_id=1, run_id=run_id, session_id=None, channel="web",
        scope=personal_scope(1), today=TODAY, idempotency_key=run_id,
    )


async def _create(db):
    result = await execute(
        ctx(db, "r_c"),
        "ledger.create_transactions",
        {"items": [{"amount": "35.00", "type": 0, "categoryId": 1,
                    "date": TODAY.isoformat(), "remark": "午饭"}],
         "idempotencyKey": "r_c", "source": "text"},
    )
    return result.data["created"][0]["id"]


@pytest.mark.asyncio
async def test_delete_restorable_within_window(db):
    record_id = await _create(db)
    deleted = await execute(
        ctx(db, "r_d"),
        "ledger.delete_transaction",
        {"recordId": record_id, "idempotencyKey": "r_d"},
    )
    assert deleted.ok
    token = deleted.data["undoToken"]

    restored = await execute(
        ctx(db, "r_r"),
        "ledger.restore_transaction",
        {"undoToken": token},
    )
    assert restored.ok, restored.error
    record = (
        await db.execute(select(Record).where(Record.id == record_id))
    ).scalar_one()
    assert record.status == 1

    # 第二次撤销：幂等，不报错也不重复写
    again = await execute(
        ctx(db, "r_r2"),
        "ledger.restore_transaction",
        {"undoToken": token},
    )
    assert again.ok and again.data["alreadyRestored"] is True


@pytest.mark.asyncio
async def test_update_restores_before_value(db):
    record_id = await _create(db)
    updated = await execute(
        ctx(db, "r_u"),
        "ledger.update_transaction",
        {"recordId": record_id, "patch": {"amount": "38.00"},
         "idempotencyKey": "r_u"},
    )
    assert updated.ok
    restored = await execute(
        ctx(db, "r_ru"),
        "ledger.restore_transaction",
        {"undoToken": updated.data["undoToken"]},
    )
    assert restored.ok, restored.error
    record = (
        await db.execute(select(Record).where(Record.id == record_id))
    ).scalar_one()
    assert record.amount == Decimal("35.00")


@pytest.mark.asyncio
async def test_expired_undo_is_rejected(db):
    record_id = await _create(db)
    deleted = await execute(
        ctx(db, "r_te"),
        "ledger.delete_transaction",
        {"recordId": record_id, "idempotencyKey": "r_te"},
    )
    token, _ = await undo.issue(
        db, user_id=1, record_id=record_id, action="delete",
        snapshot=deleted.data["before"], ttl=timedelta(seconds=-1),
    )
    assert (await undo.consume(db, token)).expired is True
    result = await execute(
        ctx(db, "r_te2"),
        "ledger.restore_transaction",
        {"undoToken": token},
    )
    assert not result.ok
    assert result.error.code.value == "NOT_FOUND"