"""D6 双契约兜底 —— `/api/ai/**` 一律裸 JSON，其余路由仍是 `{code,message,data}` 信封

为什么需要兜底（证据链）：
1. `routers/ai.py` 模块铁律 1 要求业务失败 `return ai_error(...)`（HTTP 200），
   但 `services/ai_chat.py:169` 的 `_ensure_chat_input` 仍会
   `raise HTTPException(400)`，鉴权依赖也会抛 401/403 —— 这些异常全部落到
   `utils/exception.py` 的全局 handler，被包成信封；
2. 前端 `src/pages/AiChat.jsx:209-217` 在非 200 时读的是 `j.error`，信封里
   只有 `message` → 用户永远只看到笼统的「对话失败」，真实原因丢失；
3. 但 `src/api/request.js:22` 靠 `status === 401` 清 token 跳登录，所以兜底
   **只允许改 body 结构，不允许改 HTTP 状态码**。

实现不依赖 FastAPI 版本：本环境实测 fastapi 0.109.0，
`APIRouter.add_exception_handler` 是 0.122 才有的能力，计划里的写法会直接
AttributeError；改用 `APIRouter(route_class=<APIRoute 子类>)` + 覆写
`get_route_handler()`（官方推荐做法）。

覆盖六个面：
- 422 参数校验（Query 约束）→ 裸 error；
- HTTPException（服务层真实抛出的 400）→ 裸 error + 保留状态码；
- 未捕获异常 → 裸 error + 保留 500 + 必须落 ERROR 日志（不能静默吞）；
- 鉴权 401 → 状态码不变（前端跳登录的唯一依据）；
- 非 ai 路由 → 信封不变（不能顺手把全局契约改掉）；
- ai 路由正常 200 → 既有返回结构不变（兜底不能干扰主路径）。
"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from config.db_config import get_db
from main import app
from routers import ai as ai_router
from utils import auth as auth_utils
from utils.auth import get_current_user


class FakeDB:
    """假 AsyncSession：未打桩的查询一律失败，防止测试偷偷触库"""

    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def refresh(self, obj):
        return None

    async def execute(self, *args, **kwargs):
        raise AssertionError("测试未 monkeypatch 的查询不应触库")


def _patch_role(monkeypatch, role: int = 0):
    """固定登录态用户（role=0 普通用户），同 test_permissions.py 模式"""

    async def _fake_get_user(db, user_id):
        return SimpleNamespace(id=user_id, role=role, status=1)

    monkeypatch.setattr(auth_utils, "get_user_by_id", _fake_get_user)


@pytest.fixture()
def client(monkeypatch):
    _patch_role(monkeypatch)

    async def _override_get_db():
        yield FakeDB()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = lambda: 1   # 登录态：固定 user_id=1
    # raise_server_exceptions=False：未捕获异常要断言 body 结构，而不是让
    # TestClient 直接把异常抛成测试错误（此时看不到响应内容）。
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture()
def anonymous_client(monkeypatch):
    """不覆写鉴权依赖：用于验证 401 状态码没被兜底改掉"""
    _patch_role(monkeypatch)

    async def _override_get_db():
        yield FakeDB()

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    app.dependency_overrides.clear()


def _assert_naked(body: dict) -> None:
    """裸契约：必须有字符串 error，且不含信封键（前端据此区分两种契约）"""
    assert isinstance(body.get("error"), str) and body["error"], body
    assert "message" not in body, f"ai 路由不应返回信封字段 message: {body}"
    assert "data" not in body, f"ai 路由不应返回信封字段 data: {body}"


# ── ai 路由：三类异常都必须裸化 ──────────────────────────────────────────


def test_ai_validation_error_is_naked(client):
    """Query 约束失败（page>=1）：状态码仍 422，body 换成裸 error"""
    res = client.get("/api/ai/sessions?page=0")
    assert res.status_code == 422
    body = res.json()
    _assert_naked(body)
    assert "page" in body["error"]
    assert body.get("code") == "VALIDATION_ERROR"


def test_ai_http_exception_is_naked_and_keeps_status(client, monkeypatch):
    """服务层抛出的 HTTPException(400)：body 裸化，状态码保持 400

    D7 之后 schema 已挡住空白 sessionId/message（→ 422），本条不再借
    `_ensure_chat_input` 的 400 触发，而是直接 monkeypatch service 抛
    `HTTPException(400)`——兜底逻辑与「哪个 service 抛的」无关，这样测更稳定。
    """
    from fastapi import HTTPException

    async def _reject(*args, **kwargs):
        raise HTTPException(400, "业务性 400")

    monkeypatch.setattr(ai_router.ai_session_service, "create_session", _reject)

    res = client.post("/api/ai/sessions", json={})
    assert res.status_code == 400
    body = res.json()
    _assert_naked(body)
    assert body["error"] == "业务性 400"


def test_ai_unhandled_exception_is_naked_and_logged(client, monkeypatch, caplog):
    """未捕获异常：500 + 裸 error，且必须落 ERROR 日志（不能静默吞掉堆栈）"""
    async def _boom(db, user_id, title):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(ai_router.ai_session_service, "create_session", _boom)

    with caplog.at_level("ERROR", logger="routers.ai"):
        res = client.post("/api/ai/sessions", json={})

    assert res.status_code == 500
    _assert_naked(res.json())
    assert any(r.levelname == "ERROR" for r in caplog.records), "异常必须记日志"


# ── 边界：状态码与其它路由不能被顺手改掉 ────────────────────────────────


def test_ai_unauthorized_keeps_status_code(anonymous_client):
    """无 token → 401（前端 request.js 只认这个状态码跳登录），body 也要裸化"""
    res = anonymous_client.get("/api/ai/sessions")
    assert res.status_code == 401
    body = res.json()
    _assert_naked(body)
    assert body["error"] == "未提供认证令牌"


def test_non_ai_route_keeps_envelope(client):
    """非 ai 路由的 422 仍是 {code,message,data} 信封（兜底不能外溢）"""
    res = client.get("/api/statistics/monthly")
    assert res.status_code == 422
    body = res.json()
    assert set(body) == {"code", "message", "data"}, body
    assert "error" not in body
    assert body["code"] == 422


def test_ai_success_path_unchanged(client, monkeypatch):
    """ai 路由的 200 计费路径不受 route handler 影响（ai_error 原样返回）"""
    async def _bad_request(db, user_id, title):
        return ai_router.ai_error("标题不能为空", code="BAD_TITLE")

    monkeypatch.setattr(ai_router.ai_session_service, "create_session", _bad_request)

    res = client.post("/api/ai/sessions", json={"title": "x"})
    assert res.status_code == 200
    assert res.json() == {"error": "标题不能为空", "code": "BAD_TITLE"}
