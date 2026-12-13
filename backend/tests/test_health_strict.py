"""D8 health 严格模式 —— `?strict=1` 才把向量库故障升级为 503

口径（plan/remediation-plan.md D8）：
- **默认行为逐字节不变**：向量库探测失败只降级成 `rag.ok=false`，整体仍 200。
  现有前端、探活脚本、负载均衡都吃这条「不摘实例」的语义——向量库抖动不该
  让整个 API 实例被踢出流量。
- **`?strict=1`**：向量库（memory/chroma 后端）是对话检索的关键依赖，探测失败
  即 503，给发布校验 / readiness 这类「宁可拦下也别放进去」的场景用。
- **信封形状不变**：仍是 `{code, message, data}` 三个键；503 时 `code` 跟随 HTTP
  状态码（与 `utils/exception.py` 的全局错误信封同口径，不能出现「HTTP 503 +
  body code=200」这种自相矛盾），`data.status` 由 `ok` 变为 `degraded`。
- **profile 段不参与判定**：画像定时任务不是服务依赖，它失败只降级
  `jobEnabled/lastRun`，strict 下也不该把实例判死。

覆盖：健康/故障 × 默认/strict 四种组合，另加 `strict=true` 的 bool 解析与
profile 故障不误报两条边界。
"""

import pytest
from fastapi.testclient import TestClient

from main import app
from rag.store.base import VectorStoreError


class _BrokenStore:
    """向量库后端全挂：health/count 都抛 VectorStoreError"""

    name = "broken"

    async def health(self):
        raise VectorStoreError("down")

    async def count(self):
        raise VectorStoreError("down")


@pytest.fixture()
def client():
    # health 是公开端点，不需要覆写鉴权依赖
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def broken_rag(monkeypatch):
    """patch 模块属性：main.health 在函数内 `from rag.store import get_store`"""
    import rag.store as store_mod

    monkeypatch.setattr(store_mod, "get_store", lambda: _BrokenStore())


def _assert_envelope_shape(body: dict, code: int = 200) -> None:
    """信封键集固定为 code/message/data（strict 不能顺手改契约）；code 跟随状态码"""
    assert set(body) == {"code", "message", "data"}, body
    assert body["code"] == code, body


# ── 默认行为：不摘实例 ──────────────────────────────────────────────────


def test_healthy_default_is_200(client):
    res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    _assert_envelope_shape(body)
    assert body["data"]["status"] == "ok"
    assert body["data"]["rag"]["ok"] is True


def test_healthy_strict_is_200(client):
    """健康时 strict 不能误报 503"""
    res = client.get("/api/health", params={"strict": "1"})
    assert res.status_code == 200
    body = res.json()
    assert body["data"]["status"] == "ok"
    assert body["data"]["rag"]["ok"] is True


def test_broken_rag_default_stays_200(client, broken_rag):
    """兼容面：默认请求下向量库故障仍是 200（既有测试与探活依赖此语义）"""
    res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    _assert_envelope_shape(body)
    assert body["data"]["status"] == "ok"
    assert body["data"]["rag"]["ok"] is False


# ── strict：关键依赖故障即 503 ─────────────────────────────────────────


def test_broken_rag_strict_is_503(client, broken_rag):
    res = client.get("/api/health", params={"strict": "1"})
    assert res.status_code == 503
    body = res.json()
    _assert_envelope_shape(body, code=503)   # 键集不动，code 跟随状态码
    assert body["data"]["status"] == "degraded"
    assert body["data"]["rag"]["ok"] is False
    # 探针细节仍在：运维要能一眼看出是哪个后端挂了
    assert body["data"]["rag"]["backend"] == "unknown"


def test_broken_rag_strict_true_spelling(client, broken_rag):
    """`strict=true` 与 `strict=1` 等价（bool 查询参数的两种常见写法）"""
    res = client.get("/api/health", params={"strict": "true"})
    assert res.status_code == 503


def test_profile_probe_failure_does_not_trip_strict(client, monkeypatch):
    """画像定时任务不是关键依赖：strict 下也不判 503"""
    import tasks.profile as profile_task

    def _boom():
        raise RuntimeError("scheduler down")

    monkeypatch.setattr(profile_task, "last_run", _boom)

    res = client.get("/api/health", params={"strict": "1"})
    assert res.status_code == 200
    body = res.json()
    assert body["data"]["profile"] == {"jobEnabled": False, "lastRun": None}
