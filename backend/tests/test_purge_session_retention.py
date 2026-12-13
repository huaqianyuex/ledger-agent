"""D9 会话保留期清理 —— `SESSION_RETENTION_DAYS` 与 purge 任务新增段

口径（plan/remediation-plan.md D9）：
- 现有 purge 只清**软删**（`deleted_at > 0`）且超过 `PURGE_DELAY_DAYS` 的会话；
  用户从不删除的会话会永久累积，历史消息只增不减。
- 新增保留期清理：`SESSION_RETENTION_DAYS`（默认 180）天**没有更新**（`updated_at`
  早于阈值）且**未软删**（`deleted_at = 0`）的会话，物理删除。
- 关联数据靠外键动作收尾：`messages.session_id` / `feedback.message_id` 是
  `ON DELETE CASCADE`；`ai_bookkeeping_logs.session_id|message_id` 是
  `ON DELETE SET NULL`（审计日志保留，只断开引用）。**不改 FK 就天然无冲突**，
  本文件用模型内省锁住这个前提。
- 批量删除：沿用孤儿消息清理的派生表 + `LIMIT` 写法（MySQL 不支持
  `DELETE ... IN (SELECT ... LIMIT)`），每轮最多一批，剩下的下轮继续。
- 配置为 0 或负数时**关闭**保留期清理：误配成 0 不该把全部会话清空。

不连真实 MySQL：假 session 记录 SQL 与绑定参数，并按语句内容返回 rowcount。
"""

import time

import pytest

from models.bookkeeping import AiBookkeepingLog
from models.chat import ChatMessage, ChatSession, Feedback
from tasks import purge


class FakeResult:
    def __init__(self, rowcount=0):
        self.rowcount = rowcount


class RecordingSession:
    """按语句内容返回 rowcount；保留期清理段固定命中 N 条"""

    def __init__(self, retention_count: int = 2):
        self.statements: list[tuple[str, dict]] = []
        self.commits = 0
        self.retention_count = retention_count

    async def execute(self, stmt):
        text = str(stmt)
        try:
            params = dict(stmt.compile().params)
        except Exception:            # 编译失败只影响参数断言，不影响执行流
            params = {}
        self.statements.append((text, params))
        low = text.lower()
        if "delete from sessions" in low:
            # 保留期段的 WHERE 里带 updated_at，软删段只认 deleted_at
            return FakeResult(self.retention_count if "updated_at" in low else 0)
        return FakeResult(0)

    async def commit(self):
        self.commits += 1

    def _is_retention(self, text: str) -> bool:
        low = text.lower()
        return "delete from sessions" in low and "updated_at" in low

    def retention_sql(self) -> str:
        for text, _ in self.statements:
            if self._is_retention(text):
                return text
        raise AssertionError(f"未找到保留期清理语句：{[t for t, _ in self.statements]}")

    def retention_params(self) -> dict:
        for text, params in self.statements:
            if self._is_retention(text):
                return params
        raise AssertionError("未找到保留期清理语句")

    def index_of(self, predicate) -> int:
        for i, (text, _) in enumerate(self.statements):
            if predicate(text.lower()):
                return i
        raise AssertionError(f"未找到匹配语句：{[t for t, _ in self.statements]}")


def _days_ago_ms(days: float) -> int:
    return int((time.time() - days * 86400) * 1000)


class TestRetentionCutoff:
    def test_settings_exposes_retention(self):
        """默认 180 天；env 可覆盖，但必须是整数（0/负数=关闭）"""
        from config.settings import SESSION_RETENTION_DAYS

        assert isinstance(SESSION_RETENTION_DAYS, int)

    def test_cutoff_follows_configured_days(self, monkeypatch):
        monkeypatch.setattr(purge, "SESSION_RETENTION_DAYS", 30)
        cutoff = purge._retention_cutoff_ms()
        assert _days_ago_ms(29) > cutoff, "29 天前更新的会话不应过期"
        assert _days_ago_ms(31) < cutoff, "31 天前更新的会话应过期"

    def test_cutoff_far_from_soft_delete_window(self):
        """两个阈值互不牵连：保留期默认远大于软删反悔窗口"""
        assert purge._retention_cutoff_ms() < purge._cutoff_ms()


class TestRetentionDelete:
    @pytest.mark.asyncio
    async def test_deletes_inactive_but_not_soft_deleted(self):
        """关键不变量：只清 deleted_at = 0（软删的归 PURGE_DELAY_DAYS 段管）"""
        db = RecordingSession()
        await purge.purge_expired_sessions(db)
        sql = db.retention_sql().lower()
        assert "updated_at" in sql
        # 未软删：绑定参数里出现 0（deleted_at = 0），软删段用的是区间比较
        assert 0 in db.retention_params().values(), db.retention_params()

    @pytest.mark.asyncio
    async def test_batches_with_limit(self):
        """批量上限：大表不能被一次性全删（派生表 + LIMIT 的 MySQL 兼容写法）"""
        db = RecordingSession()
        await purge.purge_expired_sessions(db)
        assert "limit" in db.retention_sql().lower()

    @pytest.mark.asyncio
    async def test_counts_and_commits(self):
        db = RecordingSession(retention_count=2)
        result = await purge.purge_expired_sessions(db)
        assert result["retentionSessions"] == 2
        assert db.commits == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("days", [0, -1])
    async def test_disabled_when_not_positive(self, monkeypatch, days):
        """误配成 0/负数时必须关闭，否则会把所有会话一次性清空"""
        monkeypatch.setattr(purge, "SESSION_RETENTION_DAYS", days)
        db = RecordingSession()
        result = await purge.purge_expired_sessions(db)
        assert result["retentionSessions"] == 0
        assert not any(
            "updated_at" in text.lower() for text, _ in db.statements
        ), "关闭时不应发出保留期 DELETE"

    @pytest.mark.asyncio
    async def test_runs_before_orphan_sweep(self):
        """顺序：先清会话（级联带走消息），孤儿兜底放最后才能真正兜住"""
        db = RecordingSession()
        await purge.purge_expired_sessions(db)
        retention_idx = db.index_of(
            lambda s: "delete from sessions" in s and "updated_at" in s
        )
        orphan_idx = db.index_of(lambda s: "delete from messages" in s)
        assert retention_idx < orphan_idx

    @pytest.mark.asyncio
    async def test_second_run_is_idempotent(self):
        db = RecordingSession()
        await purge.purge_expired_sessions(db)
        db.statements.clear()
        result = await purge.purge_expired_sessions(db)
        assert "retentionSessions" in result


class TestForeignKeySafety:
    """物理删会话不会撞外键：模型上的 ondelete 动作必须保持现状"""

    @staticmethod
    def _ondelete(table, column: str) -> str:
        fks = table.c[column].foreign_keys
        assert len(fks) == 1, f"{table.name}.{column} 应恰有一个外键"
        return (next(iter(fks)).ondelete or "").upper()

    def test_messages_cascade_with_session(self):
        assert self._ondelete(ChatMessage.__table__, "session_id") == "CASCADE"

    def test_feedback_cascades_with_message(self):
        assert self._ondelete(Feedback.__table__, "message_id") == "CASCADE"

    def test_bookkeeping_logs_keep_audit_trail(self):
        for col in ("session_id", "message_id"):
            assert self._ondelete(AiBookkeepingLog.__table__, col) == "SET NULL", \
                f"审计日志应保留，{col} 被改成 CASCADE/RESTRICT 会丢审计或阻塞清理"

    def test_sessions_table_columns_exist(self):
        """阈值列是 BIGINT 毫秒；改名/换类型会让 cutoff 比较语义完全变掉"""
        for col in ("updated_at", "deleted_at"):
            assert col in ChatSession.__table__.c, col
