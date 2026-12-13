"""单 worker 前提守卫（整改 D1 方案 A）

配额、并发槽、限流、FAQ 内存索引、画像缓存、观测聚合全是**进程内**状态。
多 worker 或多副本时各进程各算各的：同一用户打到两个 worker 就能绕过并发
上限、配额翻倍。本模块不修正这些状态（那要迁 Redis，见方案 B），只把
「本后端要求单 worker」从部署约定变成**启动时可失败的前置条件**。

口径：
- ``WORKER_CONCURRENCY_LOCK`` 默认 false —— 不改变现有部署的启动行为；
  开启后检测到多 worker 直接 RuntimeError 拒绝启动，关闭时只记 warning。
- 只看启动参数与 ``WEB_CONCURRENCY``，不探测进程树（跨平台不可靠）。
- 解析容错优先：拿不准一律按 1，宁可少告警也不误伤单进程部署。
"""

import logging
import os
import sys
from collections.abc import Mapping, Sequence

from config.settings import WORKER_CONCURRENCY_LOCK

logger = logging.getLogger(__name__)


def _positive_int(raw: object) -> int | None:
    """能解析成正整数就返回，否则 None（"0"/"-2"/"abc"/None 一律 None）"""
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 1 else None


def detect_workers(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """预期 worker 数。优先级：``--workers`` > ``WEB_CONCURRENCY`` > 1。

    与 uvicorn 口径一致：命令行显式给出即忽略环境变量。命令行取值非法时
    直接按 1 处理（不回落 env —— 显式参数才权威，混着读只会更难排查）。
    """
    args = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ if env is None else env

    cli_raw: str | None = None
    for i, token in enumerate(args):
        if token == "--workers" and i + 1 < len(args) and not args[i + 1].startswith("-"):
            cli_raw = args[i + 1]
        elif token.startswith("--workers="):
            cli_raw = token.split("=", 1)[1]
    if cli_raw is not None:
        return _positive_int(cli_raw) or 1

    return _positive_int(environ.get("WEB_CONCURRENCY")) or 1


def assert_single_worker(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    lock: bool | None = None,
) -> int:
    """启动前置条件：多 worker 时按 ``WORKER_CONCURRENCY_LOCK`` 拒绝或告警。

    返回检测到的 worker 数，便于启动日志与测试断言。
    """
    if lock is None:
        lock = WORKER_CONCURRENCY_LOCK

    workers = detect_workers(argv, env)
    if workers <= 1:
        logger.info("单 worker 模式：进程内配额/并发槽/限流/FAQ 索引按单进程生效")
        return workers

    reason = (
        f"检测到 {workers} 个 worker，但本后端要求单 worker：配额/并发槽/限流/"
        "FAQ 索引/画像缓存全部是进程内状态，多 worker 会互相独立计"
        "（同一用户可绕过并发上限、配额翻倍）。"
        "请以 --workers 1 启动；若确需多 worker，先按整改计划 D1 方案 B 迁 Redis。"
    )
    if lock:
        raise RuntimeError(f"拒绝启动：{reason}")
    logger.warning("%s（WORKER_CONCURRENCY_LOCK=false，本次放行）", reason)
    return workers
