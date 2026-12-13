"""Agent 端点：开关、参数校验、确认失效。"""

import pytest
from fastapi.testclient import TestClient

import routers.agent as agent_router
from agent.confirm import ConsumeResult
from config.db_config import get_db
from main import app
from utils.auth import get_current_regular_user


class FakeDB:
    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def execute(self, *args, **kwargs):
        raise AssertionError("本用例不应触库")


@pytest.fixture()
def client():
    async def _override_get_db():
        yield FakeDB()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_regular_user] = lambda: 1
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_run_rejects_empty_message(client):
    res = client.post("/api/agent/run", json={"message": ""})
    assert res.status_code == 422


def test_run_returns_503_when_disabled(client, monkeypatch):
    monkeypatch.setattr(agent_router, "AGENT_ENABLED", False)
    res = client.post("/api/agent/run", json={"message": "午饭35块"})
    assert res.status_code == 503
    assert "未启用" in res.json()["message"]


def test_confirm_rejects_unknown_token(client, monkeypatch):
    async def _consume(db, token):
        return ConsumeResult(None, False)

    monkeypatch.setattr(agent_router.confirm_service, "consume", _consume)
    res = client.post("/api/agent/confirm", json={"token": "unknown-token-123"})
    assert res.status_code == 404