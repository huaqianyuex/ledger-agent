"""管理端 Agent 运行审计：只读列表 + 逐步时间线。"""

from datetime import datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from main import app
from models.agent import AgentRun, AgentStep
from models.base import Base
from utils.auth import get_current_admin
from config.db_config import get_db


@pytest_asyncio.fixture()
async def admin_client():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[AgentRun.__table__, AgentStep.__table__])
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        session.add_all(
            [
                AgentRun(
                    run_id="r_admin_1", user_id=1, channel="web",
                    intent="record", status="done", response="已记",
                    tokens_in=10, tokens_out=5, created_at=datetime.now(),
                ),
                AgentStep(run_id="r_admin_1", seq=1, tool="bookkeeping.parse",
                          args_json={"message": "午饭35"}, args_hash="a" * 64,
                          result_json={"ok": True}, result_hash="b" * 64,
                          ok=1, duration_ms=8),
            ]
        )
        await session.commit()

        async def _override_get_db():
            yield session

        app.dependency_overrides[get_db] = _override_get_db
        app.dependency_overrides[get_current_admin] = lambda: 1
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
        app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_list_runs_and_steps(admin_client):
    runs = await admin_client.get("/api/admin/agent/runs")
    assert runs.status_code == 200
    payload = runs.json()["data"]
    assert payload["total"] == 1
    assert payload["items"][0]["runId"] == "r_admin_1"
    assert payload["items"][0]["intent"] == "record"

    steps = await admin_client.get("/api/admin/agent/runs/r_admin_1/steps")
    assert steps.status_code == 200
    data = steps.json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["seq"] == 1
    assert data["items"][0]["tool"] == "bookkeeping.parse"
    # 审计不暴露入参/结果明文
    assert "args" not in data["items"][0]
    assert "result" not in data["items"][0]


@pytest.mark.asyncio
async def test_unknown_run_is_404(admin_client):
    res = await admin_client.get("/api/admin/agent/runs/nope/steps")
    assert res.status_code == 404
