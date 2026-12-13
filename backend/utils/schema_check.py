"""启动时数据表/列存在性巡检（方案 §8 R8：DDL 漂移只告警不阻断）

项目无 Alembic，DDL 靠 ``scripts/migrate_profile_rag.sql`` 人工执行。漏执行时
应用不会启动失败，而是会在第一次访问画像/知识库时抛 ``Unknown column`` 500——
用户看到的是「AI 功能坏了」，运维却拿不到任何启动期线索。这里在启动后做一次
**只读**巡检：

- 缺表/缺列 → 一条 warning 列出清单，**绝不 raise**；
- 数据库连不上/权限不足 → 记 warning 跳过（本地开发没起 MySQL 时很常见）；
- 只检查重构新增的 4 张表；既有表结构由各自建表语句负责，不在本清单内。

拆出 :func:`diff_schema` 是为了单测：传入任何实现 ``has_table/get_columns``
的 inspector 即可，不需要真实数据库。
"""

import logging

from sqlalchemy import inspect

logger = logging.getLogger(__name__)

# 本进程是否已巡检过（见 check_ai_schema）
_checked = False

# 只列「代码强依赖」的列：漏了会 500；可选/审计列不在此处制造噪音。
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "user_financial_profile": (
        "user_id", "period_start", "period_end", "stats_snapshot",
        "title_code", "title_label", "risk_level", "status", "version",
    ),
    "kb_entry": (
        "title", "category", "content", "content_hash", "status",
        "version", "chunk_count", "index_status", "index_error",
    ),
    "kb_chunk": (
        "id", "entry_id", "chunk_index", "content", "content_hash",
        "embedding_model", "embedding_dim", "status",
    ),
    "kb_index_task": (
        "op", "target_type", "target_id", "status",
        "retry_count", "next_retry_at",
    ),
}

# 缺表时该跑哪一段 DDL（提示运维，不自动执行）
_TABLE_HINTS = {
    "user_financial_profile": "scripts/migrate_profile_rag.sql §1",
    "kb_entry": "scripts/migrate_profile_rag.sql §2",
    "kb_chunk": "scripts/migrate_profile_rag.sql §2",
    "kb_index_task": "scripts/migrate_profile_rag.sql §3",
}


def diff_schema(insp) -> dict[str, list[str]]:
    """对比期望与实际结构，返回 ``{表名: [缺失列]}``；整表缺失记为 ``["<table>"]``。"""
    missing: dict[str, list[str]] = {}
    for table, columns in REQUIRED_COLUMNS.items():
        if not insp.has_table(table):
            missing[table] = ["<table>"]
            continue
        have = {c["name"] for c in insp.get_columns(table)}
        lack = [c for c in columns if c not in have]
        if lack:
            missing[table] = lack
    return missing


async def check_ai_schema(engine) -> dict[str, list[str]] | None:
    """异步入口：借一条连接跑同步 inspect（SQLAlchemy 2.0 run_sync）。

    同一进程只真正巡检一次：测试套件会反复创建 TestClient（每次触发 lifespan），
    生产也可能挂多个子应用，重复建连没有新信息，只会拖慢启动。
    返回 ``None`` 表示本次跳过。
    """
    global _checked
    if _checked:
        return None
    _checked = True
    async with engine.connect() as conn:
        return await conn.run_sync(lambda sync_conn: diff_schema(inspect(sync_conn)))


def log_missing(missing: dict[str, list[str]]) -> None:
    """把巡检结果写成一条可告警的 warning（不逐表刷屏）。"""
    if not missing:
        logger.info("startup: AI 表结构巡检通过（profile/kb 四表齐备）")
        return
    details = "；".join(
        f"{table}: {', '.join(cols)}（{_TABLE_HINTS.get(table, '见 DDL')}）"
        for table, cols in missing.items()
    )
    logger.warning(
        "startup: AI 表结构缺失，相关功能会在首次访问时报 500 —— %s。"
        "请执行 scripts/migrate_profile_rag.sql 对应段落（缺列只告警，不阻断启动）",
        details,
    )
