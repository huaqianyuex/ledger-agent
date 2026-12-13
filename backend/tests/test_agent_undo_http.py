"""撤销端点与账本列表工具的 HTTP 覆盖。"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from main import app
from agent import store
from agent.schemas import RunContext
from agent.tools import ledger as ledger_tools  # noqa: F401  （注册）
from agent.tools.schemas import DeleteTransactionIn
from agent.confirm import issue as issue_confirmation
from agent.undo import issue as issue_undo
from models.base import Base
from models.category import Category
from models.chat import ChatMessage, ChatSession, Faq, Feedback
from models.ledger import Ledger, LedgerInvite, LedgerMember
from models.record import Record
from models.user import User, UserToken
from services.ledger_scope import personal_scope
from utils.auth import get_current_regular_user
from config.db_config import get_db


@pytest_asyncio.fixture()
async def client():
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

        async def _override_get_db():
            yield session

        app.dependency_overrides[get_db] = _override_get_db
        app.dependency_overrides[get_current_regular_user] = lambda: 1
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c, session
        app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_undo_deleted_record_via_http(client):
    http, session = client
    record = Record(user_id=1, ledger_id=None, category_id=1, type=0,
                    amount=35, date=date(2026, 12, 10), remark="午饭", status=1)
    session.add(record)
    await session.commit()
    await session.refresh(record)

    ctx = RunContext(db=session, user_id=1, run_id="r_seed", session_id=None,
                     channel="web", scope=personal_scope(1),
                     today=date(2026, 12, 10), idempotency_key="r_seed")
    deleted = await ledger_tools.delete_transaction(
        ctx, DeleteTransactionIn(recordId=record.id, idempotencyKey="r_seed")
    )
    assert deleted.ok

    token, _ = await issue_undo(
        session, user_id=1, record_id=record.id, action="delete",
        snapshot=deleted.data["before"], ttl=timedelta(days=7),
    )
    res = await http.post("/api/agent/undo", json={"undoToken": token})
    assert res.status_code == 200, res.text
    assert f"记录 #{record.id} 已恢复" in res.json()["data"]["message"]

    row = (
        await session.execute(select(Record).where(Record.id == record.id))
    ).scalar_one()
    assert row.status == 1


@pytest.mark.asyncio
async def test_confirm_applies_overrides(client):
    http, session = client
    await store.create_run(
        session, run_id="r_conf", user_id=1, channel="web", session_id=None,
        ledger_id=None, client_msg_id=None, expires_at=None,
    )
    token, _ = await issue_confirmation(
        session, run_id="r_conf", risk="amount",
        payload={
            "tool": "ledger.create_transactions",
            "args": {
                "items": [{
                    "index": 0, "amount": "35.00", "type": 0,
                    "categoryId": 1, "date": "2026-12-10",
                }],
                "idempotencyKey": "r_conf", "source": "text",
            },
        },
    )
    res = await http.post("/api/agent/confirm", json={
        "token": token,
        "overrides": [{"index": 0, "amount": "40.00"}],
    })
    assert res.status_code == 200, res.text
    row = (
        await session.execute(select(Record).order_by(Record.id.desc()).limit(1))
    ).scalar_one()
    assert row.amount == Decimal("40.00")


@pytest.mark.asyncio
async def test_undo_rejects_unknown_token(client):
    res = await client[0].post("/api/agent/undo", json={"undoToken": "nope-token-1234"})
    assert res.status_code == 400