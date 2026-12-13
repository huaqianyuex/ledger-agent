"""D3 SSE 断连检测与心跳 —— 客户端走了别再烧 token，连接活着要让前端看得出来

问题证据链：
1. ``_event_gen`` 从不检查 ``request.is_disconnected()``：前端关页面 / 网络中断后，
   生成器仍把整段 LLM 回复跑完（真实计费），并发槽也要等到 finally 才释放；
2. 没有心跳帧：长思考或上游慢时，中间代理与手写 ReadableStream 的前端都无从区分
   「还在生成」与「连接已死」，只能干等到超时；
3. 用 ``asyncio.wait_for(anext(agen), timeout)`` 做超时会**取消** anext —— 底层
   生成器随之关闭，那是掐断上游流而不是发心跳。实现必须持有 task、用
   ``asyncio.wait`` 只等不取消。

覆盖四个面：
- 上游空闲超过心跳间隔 → 期间发 ``{"type":"heartbeat"}``，恢复产出后 content/done 照常；
- 客户端断开 → 停止消费上游、不落库半截回答、并发槽已归还；
- 未传 request（既有直接调用路径）→ 行为不变、不因断连探测崩溃；
- 路由层真的把 Request 注入并透传给 service（否则前面几条全是死代码）。
"""

import asyncio
import json
import types

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from config.db_config import get_db
from main import app
from schemas.ai import ChatIn
from services import ai_chat as ai_chat_service
from utils.auth import get_current_regular_user, get_current_user


# ── 桩 ──────────────────────────────────────────────────────────────────


class _FakeCtx:
    """AsyncSessionLocal 替身：生成器为流单独开会话，测试只需一个空壳 db"""

    async def __aenter__(self):
        return types.SimpleNamespace()

    async def __aexit__(self, *exc):
        return False


class _FakeRequest:
    """可编排的 Request 替身：第 n 次探测起报告断开（n=None 表示永不断开）"""

    def __init__(self, disconnect_after: int | None = None):
        self.calls = 0
        self._disconnect_after = disconnect_after

    async def is_disconnected(self) -> bool:
        self.calls += 1
        return self._disconnect_after is not None and self.calls > self._disconnect_after


def _patch_stream_env(monkeypatch, stream, *, saved, assembled_sources=None,
                      heartbeat=60.0):
    """把 _event_gen 的外部依赖全部打桩，只留被测的流式编排本身"""

    async def _assemble(db, user_id, session_id, message):
        return [], assembled_sources or []

    async def _add_message(db, session_id, role, content):
        saved.append((role, content))
        return types.SimpleNamespace(id="m1")

    monkeypatch.setattr(ai_chat_service, "AsyncSessionLocal", lambda: _FakeCtx())
    monkeypatch.setattr(ai_chat_service, "_assemble_messages", _assemble)
    monkeypatch.setattr(ai_chat_service.ai_crud, "add_message", _add_message)
    monkeypatch.setattr(ai_chat_service.chat_chain, "chat_stream", stream)
    monkeypatch.setattr(ai_chat_service, "SSE_HEARTBEAT_SECONDS", heartbeat)


async def _drain(request, *, released):
    """跑一遍 _event_gen，返回解析后的 SSE 事件列表"""
    body = ChatIn(session_id="s1", message="你好")
    raw = [
        event
        async for event in ai_chat_service._event_gen(
            user_id=1,
            body=body,
            plan={"premium_model": False},
            release=lambda: released.append(True),
            request=request,
        )
    ]
    return [json.loads(line[len("data: "):]) for line in raw]


# ── 心跳 ────────────────────────────────────────────────────────────────


class TestHeartbeat:
    @pytest.mark.asyncio
    async def test_heartbeat_sent_while_upstream_idle(self, monkeypatch):
        """上游迟迟不出字时，用心跳帧证明连接还活着；恢复产出后 done 照常"""

        async def _slow_stream(messages, premium=False, user_id=None):
            await asyncio.sleep(0.05)
            yield "好"
            yield "的"

        saved: list[tuple[str, str]] = []
        _patch_stream_env(monkeypatch, _slow_stream, saved=saved, heartbeat=0.01)

        released: list[bool] = []
        events = await _drain(None, released=released)

        types_seen = [e["type"] for e in events]
        assert "heartbeat" in types_seen, "上游空闲期间没有心跳帧，前端无法判断连接存活"
        assert types_seen[-1] == "done", "心跳不得吃掉收尾的 done 事件"
        assert types_seen.index("heartbeat") < types_seen.index("content"), \
            "心跳应出现在第一个内容块之前（那正是上游沉默的时段）"
        assert "".join(e.get("content", "") for e in events) == "好的"
        assert released == [True], "流结束后必须归还并发槽"

    @pytest.mark.asyncio
    async def test_zero_heartbeat_disables_the_timer(self, monkeypatch):
        """SSE_HEARTBEAT_SECONDS <= 0 退化为「只等不超时」，不产生心跳帧"""

        async def _stream(messages, premium=False, user_id=None):
            yield "答"

        saved: list[tuple[str, str]] = []
        _patch_stream_env(monkeypatch, _stream, saved=saved, heartbeat=0)

        released: list[bool] = []
        events = await _drain(None, released=released)

        assert [e["type"] for e in events] == ["content", "done"]


# ── 断连 ────────────────────────────────────────────────────────────────


class TestDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_stops_upstream_and_releases_slot(self, monkeypatch):
        """客户端断开 → 停止消费上游（不再为没人看的回复付费）+ 归还并发槽"""
        consumed: list[int] = []

        async def _endless(messages, premium=False, user_id=None):
            for i in range(100):
                consumed.append(i)
                yield "字"

        saved: list[tuple[str, str]] = []
        # 心跳拉长，让断连探测落在「拿到 chunk」这条分支上
        _patch_stream_env(monkeypatch, _endless, saved=saved, heartbeat=60)

        released: list[bool] = []
        request = _FakeRequest(disconnect_after=2)
        events = await _drain(request, released=released)

        assert len(consumed) < 100, "客户端已断开，上游生成器仍被整段跑完（白烧 token）"
        assert len(consumed) <= 5, f"断连后应立即停止消费，实际消费 {len(consumed)} 块"
        assert "done" not in [e["type"] for e in events], \
            "断连后不该再给一个已经不存在的客户端发 done"
        assert released == [True], "断连路径必须归还并发槽（否则用户被永久限流）"

    @pytest.mark.asyncio
    async def test_disconnect_skips_persisting_partial_answer(self, monkeypatch):
        """半截回答不入库：历史里出现不完整回复会让下次对话被误导"""

        async def _endless(messages, premium=False, user_id=None):
            for _ in range(100):
                yield "字"

        saved: list[tuple[str, str]] = []
        _patch_stream_env(monkeypatch, _endless, saved=saved, heartbeat=60)

        released: list[bool] = []
        await _drain(_FakeRequest(disconnect_after=2), released=released)

        assert ("user", "你好") in saved, "断连前用户消息已落库，不应回滚"
        assert not [r for r, _ in saved if r == "assistant"], \
            "断连时不得把不完整的回答写进会话历史"

    @pytest.mark.asyncio
    async def test_no_request_keeps_existing_behaviour(self, monkeypatch):
        """既有路径直接调 service（不带 request）：照常落库、发 done、不探测断连"""

        async def _stream(messages, premium=False, user_id=None):
            yield "答"

        saved: list[tuple[str, str]] = []
        _patch_stream_env(monkeypatch, _stream, saved=saved, heartbeat=60)

        released: list[bool] = []
        events = await _drain(None, released=released)

        assert [e["type"] for e in events] == ["content", "done"]
        assert saved == [("user", "你好"), ("assistant", "答")]
        assert released == [True]


# ── 路由层真的注入了 Request ────────────────────────────────────────────


@pytest.fixture()
def client():
    async def _override_get_db():
        yield types.SimpleNamespace()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = lambda: 1
    app.dependency_overrides[get_current_regular_user] = lambda: 1
    with TestClient(app) as c:
        c.get("/api/health")
        yield c
    app.dependency_overrides.clear()


class TestRouterWiring:
    def test_router_passes_request_to_service(self, client, monkeypatch):
        """没有这条，`request` 根本没被注入 → 断连检测与心跳全是死代码"""
        seen: dict = {}

        async def _fake(db, user_id, body, request=None):
            seen["request"] = request
            return {"content": "ok"}

        monkeypatch.setattr(ai_chat_service, "chat_stream", _fake)

        r = client.post("/api/ai/chat/stream",
                        json={"sessionId": "s1", "message": "你好"})
        assert r.status_code == 200
        assert isinstance(seen.get("request"), Request), \
            "路由层必须把注入的 Request 透传给 service，否则断连无法检测"
