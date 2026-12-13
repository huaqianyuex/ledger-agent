"""编排器主链路：解析 → 分类 → 策略 → 写入 → 回执 → 幂等回放（SQLite）。"""

from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent.orchestrator import run_agent
from agent.schemas import AgentRunIn
from ai.bookkeeping_chain import Parsed, ParsedItem
from models.agent import AgentConfirmation, AgentRun, AgentStep
from models.base import Base
from models.category import Category
from models.chat import ChatMessage, ChatSession, Faq, Feedback
from models.ledger import Ledger, LedgerInvite, LedgerMember
from models.record import Record
from models.user import User, UserToken

TODAY = date.today()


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


@pytest.fixture()
def fake_parse(monkeypatch):
    async def _parse(message, today, categories, user_id=None):
        return Parsed(
            intent="bookkeeping",
            items=[
                ParsedItem(
                    amount=35,
                    type=0,
                    category_name="餐饮",
                    date=TODAY.isoformat(),
                    remark="午饭",
                    confidence=0.95,
                    is_expense_related=True,
                )
            ],
        )

    monkeypatch.setattr("agent.tools.bookkeeping.parse_bookkeeping", _parse)


async def _events(db, body):
    return [event async for event in run_agent(db, 1, body)]


@pytest.mark.asyncio
async def test_record_auto_writes_and_replays(db, fake_parse):
    events = await _events(db, AgentRunIn(message="午饭35块", clientMsgId="c-1"))
    kinds = [e["type"] for e in events]
    assert "run" in kinds and "content" in kinds and kinds[-1] == "done"
    content = next(e["delta"] for e in events if e["type"] == "content")
    assert "已记" in content and "35.00" in content

    count = (await db.execute(select(func.count(Record.id)))).scalar_one()
    assert count == 1

    # 同 clientMsgId 重放：只回放，不新增
    replay = await _events(db, AgentRunIn(message="午饭35块", clientMsgId="c-1"))
    replay_text = next(e["delta"] for e in replay if e["type"] == "content")
    assert replay_text == content
    count = (await db.execute(select(func.count(Record.id)))).scalar_one()
    assert count == 1


@pytest.mark.asyncio
async def test_large_amount_requests_confirmation_without_writing(db, monkeypatch):
    async def _parse(message, today, categories, user_id=None):
        return Parsed(
            intent="bookkeeping",
            items=[
                ParsedItem(
                    amount=680,
                    type=0,
                    category_name="餐饮",
                    date=TODAY.isoformat(),
                    remark="聚餐",
                    confidence=0.95,
                    is_expense_related=True,
                )
            ],
        )

    monkeypatch.setattr("agent.tools.bookkeeping.parse_bookkeeping", _parse)

    events = await _events(db, AgentRunIn(message="聚餐680"))
    confirm_event = next(e for e in events if e["type"] == "confirm")
    assert confirm_event["risk"] == "amount"
    count = (await db.execute(select(func.count(Record.id)))).scalar_one()
    assert count == 0

    run = (await db.execute(select(AgentRun))).scalar_one()
    assert run.status == "awaiting_confirm"