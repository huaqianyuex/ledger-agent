"""Agent 审计存储：run/step/confirm 的落库、幂等与过期。"""

from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent import confirm as confirm_service
from agent import store
from agent.schemas import RiskLevel
from models.agent import AgentConfirmation, AgentRun, AgentStep
from models.base import Base

_TABLES = [AgentRun.__table__, AgentStep.__table__, AgentConfirmation.__table__]


@pytest_asyncio.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_TABLES)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def _run(db, run_id="r_1", client="c_1"):
    return await store.create_run(
        db,
        run_id=run_id,
        user_id=1,
        channel="web",
        session_id=None,
        ledger_id=None,
        client_msg_id=client,
        expires_at=datetime.now() + timedelta(minutes=30),
    )


@pytest.mark.asyncio
async def test_create_and_find_by_client_msg(db):
    run = await _run(db)
    assert run.status == "received"
    found = await store.find_by_client_msg(db, 1, "c_1")
    assert found is not None and found.run_id == "r_1"


@pytest.mark.asyncio
async def test_update_and_release_client_msg(db):
    await _run(db)
    await store.update_run(db, "r_1", status="done", response="ok")
    run = await store.get_run(db, "r_1")
    assert run.status == "done" and run.response == "ok"

    await store.release_client_msg(db, "r_1")
    run = await store.get_run(db, "r_1")
    assert run.client_msg_id is None


@pytest.mark.asyncio
async def test_step_sequence_is_unique(db):
    await _run(db)
    await store.add_step(
        db, run_id="r_1", seq=1, tool="bookkeeping.parse",
        args={"message": "午饭35"}, result={"ok": True}, ok=True, duration_ms=1,
    )
    with pytest.raises(IntegrityError):
        await store.add_step(
            db, run_id="r_1", seq=1, tool="bookkeeping.parse",
            args={}, result={}, ok=True,
        )
    await db.rollback()


@pytest.mark.asyncio
async def test_recent_created_records_reads_step_payload(db):
    await _run(db)
    await store.add_step(
        db,
        run_id="r_1",
        seq=1,
        tool="ledger.create_transactions",
        args={},
        result={"data": {"created": [{"id": 10, "amount": "35.00"}]}},
        ok=True,
    )
    assert await store.recent_created_records(db, 1, None) == []

    run = await store.get_run(db, "r_1")
    run.session_id = "s_1"
    await db.commit()
    records = await store.recent_created_records(db, 1, "s_1")
    assert records and records[0]["id"] == 10


@pytest.mark.asyncio
async def test_confirmation_single_use_and_replay(db):
    await _run(db)
    token, conf = await confirm_service.issue(
        db, run_id="r_1", risk=RiskLevel.AMOUNT, payload={"tool": "x", "args": {}}
    )
    first = await confirm_service.consume(db, token)
    assert first.confirmation is not None and not first.replayed
    assert first.confirmation.risk_level == "amount"

    second = await confirm_service.consume(db, token)
    assert second.confirmation is not None and second.replayed
    assert second.confirmation.consumed_at is not None

    await confirm_service.save_result(db, conf.id, {"ok": True})
    row = (
        await db.execute(
            select(AgentConfirmation).where(AgentConfirmation.id == conf.id)
        )
    ).scalar_one()
    assert row.result_json == {"ok": True}


@pytest.mark.asyncio
async def test_expired_confirmation_is_not_consumed(db):
    await _run(db)
    token, _ = await confirm_service.issue(
        db, run_id="r_1", risk=RiskLevel.HISTORY,
        payload={"tool": "x", "args": {}}, ttl_seconds=-1,
    )
    result = await confirm_service.consume(db, token)
    assert result.confirmation is not None
    assert result.confirmation.consumed_at is None
    assert not result.replayed