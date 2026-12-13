"""预算审核回归测试 — 未跟踪预算模块暂不纳入本次提交，保留在工作区验证。"""

from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from crud import budget as budget_crud
from models.base import Base
from models.budget import Budget
from models.user import User
from services import budget as budget_service


@pytest_asyncio.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


def test_budget_alert_threshold_uses_unrounded_ratio():
    assert budget_service.calc_progress(Decimal("79.95"), Decimal("100"))[1] == 0
    assert budget_service.calc_progress(Decimal("99.95"), Decimal("100"))[1] == 1


@pytest.mark.asyncio
async def test_budget_scan_has_no_silent_1000_row_cap(db):
    db.add(User(id=1, username="u", password="x", role=0, status=1))
    await db.flush()
    db.add_all([
        Budget(user_id=1, year=2000 + i // 12, month=i % 12 + 1,
               total_amount=Decimal("1.00"), status=1)
        for i in range(1001)
    ])
    await db.commit()

    assert len(await budget_crud.list_active_budgets(db)) == 1001
