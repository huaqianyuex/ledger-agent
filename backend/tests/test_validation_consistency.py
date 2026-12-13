"""D7 输入校验一致性 —— 越界输入统一走 Pydantic Field → 422

整改前的形态：同一个「输入不合法」有四种出口——
1. `services/ai_chat._ensure_chat_input` 抛 **400**（纯空白 message/sessionId）；
2. `routers/kb.py` 的 handler 手工判必填抛 **400**、`_parse_date` 手工解析抛 **400**；
3. 业务层兜底返回 **HTTP 200 裸 error**（`batch_delete` 超 50 条、`bookkeeping_amend`
   超 500 字），前端拿不到状态码，只能读文案；
4. `crud` 内部静默夹取/降级（`size>100` 被夹到 100、`sort=xxx` 退化成 created）；
还有一类根本没有校验：`CategoryCreate.name=""`、`RecordCreate.type=7` 直写 ORM
污染统计，`SessionRenameIn.title="   "` 把空白标题入库。

本文件锁两组契约（不能混）：
- **ai 模块**（`/api/ai/**`）＝ 裸 JSON：`{"error": "参数错误：<字段>", "code": "VALIDATION_ERROR"}`
  （D6 的 `_NakedJSONRoute` 已定型）；
- **其它模块** ＝ `{code, message, data}` 信封，`code == 422`。

`month` 参数（record/admin）与 FAQ 缺字段**整改前就已达标**（service 层抛 422），
这里只做回归锁，别再改代码。
"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from config.db_config import get_db
from main import app
from utils import auth as auth_utils
from utils.auth import get_current_admin, get_current_regular_user, get_current_user


class FakeDB:
    """假 AsyncSession：未打桩的查询一律失败。

    校验类用例必须在进 handler / 触库**之前**就返回 422，触库即测试写错了。
    """

    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def refresh(self, obj):
        return None

    async def execute(self, *args, **kwargs):
        raise AssertionError("校验失败的请求不应触库")


def _patch_role(monkeypatch, role: int = 0):
    async def _fake_get_user(db, user_id):
        return SimpleNamespace(id=user_id, role=role, status=1)

    monkeypatch.setattr(auth_utils, "get_user_by_id", _fake_get_user)


@pytest.fixture()
def client(monkeypatch):
    _patch_role(monkeypatch)

    async def _override_get_db():
        yield FakeDB()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = lambda: 1
    app.dependency_overrides[get_current_regular_user] = lambda: 1
    app.dependency_overrides[get_current_admin] = lambda: 1
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    app.dependency_overrides.clear()


# ── 断言助手：两套契约 ──────────────────────────────────────────────────

def _assert_naked_422(res, field: str) -> None:
    """ai 裸契约：422 + error/code，且不得带信封键"""
    assert res.status_code == 422, res.text
    body = res.json()
    assert isinstance(body.get("error"), str) and body["error"], body
    assert "message" not in body, f"ai 路由不应返回信封字段 message: {body}"
    assert "data" not in body, f"ai 路由不应返回信封字段 data: {body}"
    assert body.get("code") == "VALIDATION_ERROR"
    assert field in body["error"], f"错误信息应指出字段 {field}: {body['error']}"


def _assert_envelope_422(res) -> dict:
    """信封契约：422 + {code,message,data}"""
    assert res.status_code == 422, res.text
    body = res.json()
    assert set(body) == {"code", "message", "data"}, body
    assert body["code"] == 422
    return body


# ── ai 裸契约 ───────────────────────────────────────────────────────────

def test_chat_blank_message_rejected(client):
    """`min_length=1` 挡不住纯空白，strip 后为空必须 422（原为 400）"""
    res = client.post(
        "/api/ai/chat/stream", json={"sessionId": "s-1", "message": "   "}
    )
    _assert_naked_422(res, "message")


def test_chat_blank_session_id_rejected(client):
    res = client.post(
        "/api/ai/chat/stream", json={"sessionId": "  ", "message": "你好"}
    )
    _assert_naked_422(res, "sessionId")


def test_session_rename_blank_title_rejected(client):
    """注释承诺「trim 后 1–50 字」，但此前没有 strip → 空白标题入库"""
    res = client.patch("/api/ai/sessions/s-1", json={"title": "   "})
    _assert_naked_422(res, "title")


def test_batch_delete_rejects_more_than_50_ids(client):
    """此前由 service 返回 HTTP 200 裸 error（`{"error": "最多删除50条"}`）"""
    res = client.post(
        "/api/ai/sessions/batch-delete", json={"ids": [f"s-{i}" for i in range(51)]}
    )
    _assert_naked_422(res, "ids")


def test_list_sessions_size_upper_bound(client):
    """此前 crud 静默把 size 夹到 100，客户端以为自己拿到了 500 条"""
    res = client.get("/api/ai/sessions?size=101")
    _assert_naked_422(res, "size")


def test_list_sessions_sort_enum(client):
    """此前非法 sort 静默降级成 created_at，排序错了也无声"""
    res = client.get("/api/ai/sessions?sort=bad")
    _assert_naked_422(res, "sort")


def test_bookkeeping_amend_too_long(client):
    """此前由 service 返回 200 裸 error「消息过长，最多 500 字」"""
    res = client.patch("/api/ai/bookkeeping/1", json={"message": "x" * 501})
    _assert_naked_422(res, "message")


# ── 信封契约 ────────────────────────────────────────────────────────────

def test_category_blank_name_rejected(client):
    """空名此前可直写 crud 入库"""
    res = client.post("/api/categories", json={"name": "   ", "type": 0})
    _assert_envelope_422(res)


def test_record_type_out_of_range(client):
    """type=7 此前可直写 ORM，污染收支统计"""
    res = client.post("/api/records", json={
        "categoryId": 1, "amount": "10.00", "recordDate": "2026-01-01", "type": 7,
    })
    _assert_envelope_422(res)


def test_faq_question_max_length(client):
    res = client.post("/api/admin/faq", json={
        "question": "x" * 501, "answer": "a", "category": "c",
    })
    _assert_envelope_422(res)


def test_kb_create_missing_title_rejected(client):
    """此前由 handler 手工判必填抛 400；收敛到 schema 后必须是 422"""
    res = client.post(
        "/api/admin/kb/entries", json={"category": "c", "content": "正文"}
    )
    _assert_envelope_422(res)


def test_kb_invalid_effective_date_rejected(client):
    """此前 `_parse_date` 手工解析抛 400；改 `date | None` 后由 Pydantic 报 422"""
    res = client.post("/api/admin/kb/entries", json={
        "title": "t", "category": "c", "content": "正文",
        "effectiveDate": "2026-13-01",
    })
    _assert_envelope_422(res)


def test_kb_search_blank_query_rejected(client):
    res = client.post("/api/admin/kb/search-test", json={"query": "   "})
    _assert_envelope_422(res)


def test_kb_list_keyword_max_length(client):
    res = client.get("/api/admin/kb/entries", params={"keyword": "x" * 101})
    _assert_envelope_422(res)


# ── 已达标项回归锁（不改代码，防止回退） ────────────────────────────────

def test_record_month_format_regression(client):
    """`services/record.py` 已用 MONTH_RE 预检抛 422，这里锁住不出 500"""
    _assert_envelope_422(client.get("/api/records", params={"month": "abc"}))


def test_faq_missing_required_field_regression(client):
    """`services/admin.py` 已抛 422「question/answer/category 均必填」"""
    _assert_envelope_422(client.post("/api/admin/faq", json={"question": "q"}))
