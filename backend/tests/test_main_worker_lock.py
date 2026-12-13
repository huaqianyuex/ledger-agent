"""单 worker 前提守卫（D1 方案 A）

配额 / 并发槽 / 限流 / FAQ 内存索引 / 画像缓存全是**进程内**状态。多 worker
或多副本时各进程各算各的：同一用户打到两个 worker 就能绕过并发上限、配额翻倍。
本模块不修正这些状态（那需要 Redis，见整改计划方案 B），只在启动时把
「本后端要求单 worker」这条前提变成**可失败的前置条件**，避免部署形态悄悄漂移。

约定：
- ``WORKER_CONCURRENCY_LOCK`` 默认 false —— 不改变现有部署的启动行为；
  开启后检测到多 worker 直接拒绝启动。
- 检测只看启动参数与环境变量，不探测进程树（跨平台不可靠）。
- 解析容错优先：拿不准一律按 1 处理，宁可少告警也不误伤单进程部署。
"""

import logging

import pytest
from fastapi.testclient import TestClient

import main
from utils import worker_guard
from utils.worker_guard import assert_single_worker, detect_workers


class TestDetectWorkers:
    """启动参数解析：CLI 优先于 WEB_CONCURRENCY，非法值一律回落 1"""

    def test_default_is_one(self):
        assert detect_workers([], {}) == 1

    def test_cli_separate_value(self):
        assert detect_workers(["--workers", "4"], {}) == 4

    def test_cli_equals_value(self):
        assert detect_workers(["--workers=3"], {}) == 3

    def test_cli_missing_value_falls_back(self):
        """`--workers` 落在末尾没有值：不抛 IndexError，按 1 处理"""
        assert detect_workers(["--workers"], {}) == 1

    def test_cli_non_numeric_falls_back(self):
        assert detect_workers(["--workers", "abc"], {}) == 1

    def test_cli_wins_over_env(self):
        """uvicorn 的 --workers 覆盖 WEB_CONCURRENCY，守卫口径保持一致"""
        assert detect_workers(["--workers=2"], {"WEB_CONCURRENCY": "8"}) == 2

    def test_env_used_when_cli_absent(self):
        assert detect_workers([], {"WEB_CONCURRENCY": "4"}) == 4

    def test_env_zero_or_negative_falls_back(self):
        assert detect_workers([], {"WEB_CONCURRENCY": "0"}) == 1
        assert detect_workers([], {"WEB_CONCURRENCY": "-2"}) == 1

    def test_no_implicit_sys_argv_leak(self):
        """显式传 argv/env 时不读真实进程参数，用例之间不互相污染"""
        assert detect_workers([], {"WEB_CONCURRENCY": ""}) == 1


class TestAssertSingleWorker:
    """闸门开关：lock 关闭只告警，打开则拒绝启动"""

    def test_lock_off_multi_worker_only_warns(self, caplog):
        with caplog.at_level(logging.WARNING):
            assert_single_worker(["--workers", "4"], {}, lock=False)
        assert any("worker" in r.message.lower() for r in caplog.records)

    def test_lock_on_multi_worker_raises(self):
        with pytest.raises(RuntimeError) as ei:
            assert_single_worker(["--workers", "4"], {}, lock=True)
        msg = str(ei.value)
        assert "4" in msg and "单 worker" in msg

    def test_lock_on_env_detected_multi_worker_raises(self):
        with pytest.raises(RuntimeError):
            assert_single_worker([], {"WEB_CONCURRENCY": "2"}, lock=True)

    def test_lock_on_single_worker_passes(self, caplog):
        with caplog.at_level(logging.INFO):
            assert_single_worker(["--workers", "1"], {}, lock=True)
        assert any("单 worker" in r.message for r in caplog.records)

    def test_lock_on_unparsable_args_does_not_block(self):
        """解析失败按 1 处理：宁可放行也不让错误解析卡死启动"""
        assert_single_worker(["--workers", "abc"], {}, lock=True)

    def test_lock_defaults_to_settings(self, monkeypatch):
        monkeypatch.setattr(worker_guard, "WORKER_CONCURRENCY_LOCK", True)
        with pytest.raises(RuntimeError):
            assert_single_worker(["--workers", "2"], {})


def test_lifespan_invokes_guard(monkeypatch):
    """守卫必须真的接在 lifespan 首部——写了不调用等于没写"""
    calls: list[int] = []
    monkeypatch.setattr(main, "assert_single_worker", lambda: calls.append(1))
    with TestClient(main.app):
        pass
    assert calls == [1]


def test_app_starts_as_single_worker(caplog):
    """默认配置下应用能正常启动（守卫不误伤单 worker 部署）"""
    with caplog.at_level(logging.INFO):
        with TestClient(main.app) as c:
            assert c.get("/api/health").status_code == 200
