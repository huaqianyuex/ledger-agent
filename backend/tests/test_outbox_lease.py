"""outbox 租约回收（S1）与全量重建不再截断 100 条（S2）的回归测试

S1：``pick_due_tasks`` 领取即置 status=1，但此前没有租约，进程崩溃后任务永久卡死。
   现在领取时把 ``next_retry_at`` 写成「now + 租约」，``reclaim_stale_claims``
   把超时的 1 放回 0。用**真实 SQLite**（aiosqlite）跑 SQL 语义——条件更新与
   WHERE 过滤是这条修复的核心，FakeDB 无法验证。

S2：``_requeue_all_kb_entries`` 此前走 ``list_entries(page=1, size=100)``，
   而该接口 size 硬钳位 100 → 「全量重建」只覆盖前 100 条。现在改用
   ``list_active_entry_ids``，条目数不再影响覆盖率。
"""


import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from models.base import Base
from models.kb import KbIndexTask

# ── S1：租约语义（真实 SQL）──────────────────────────────────────────────


@pytest_asyncio.fixture()
async def db_session():
    """独立内存库：只建 kb_index_task，不连 MySQL、不碰业务库。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[KbIndexTask.__table__])
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


def _task(db, tid: int, *, status: int = 0, next_retry_at: int = 0,
          retry_count: int = 0) -> KbIndexTask:
    task = KbIndexTask(
        id=tid, op="upsert", target_type="kb_entry", target_id=str(tid),
        status=status, retry_count=retry_count, next_retry_at=next_retry_at,
    )
    db.add(task)
    return task


class TestPickDueTasksLease:
    @pytest.mark.asyncio
    async def test_claim_writes_lease_into_next_retry_at(self, db_session):
        """领取后 next_retry_at 必须变成「未来某刻」——这是回收的判据"""
        from crud import kb as kb_crud

        _task(db_session, 1, next_retry_at=0)
        await db_session.commit()

        before = kb_crud.now_ms()
        picked = await kb_crud.pick_due_tasks(db_session, limit=10, lease_seconds=600)
        after = kb_crud.now_ms()

        assert [t.id for t in picked] == [1]
        assert picked[0].status == 1
        # 租约落在 [before+600s, after+600s] 内（留 1s 容差给时钟调用）
        assert before + 600_000 - 1000 <= picked[0].next_retry_at <= after + 600_000 + 1000

    @pytest.mark.asyncio
    async def test_claimed_task_not_picked_again(self, db_session):
        """租约未过期时第二轮领取拿不到（防并发重复执行的既有语义不能丢）"""
        from crud import kb as kb_crud

        _task(db_session, 1, next_retry_at=0)
        await db_session.commit()

        assert len(await kb_crud.pick_due_tasks(db_session, 10, lease_seconds=600)) == 1
        assert await kb_crud.pick_due_tasks(db_session, 10, lease_seconds=600) == []

    @pytest.mark.asyncio
    async def test_future_retry_task_skipped(self, db_session):
        """退避未到点的任务（status=0 但 next_retry_at 在未来）不被领取"""
        from crud import kb as kb_crud

        _task(db_session, 1, next_retry_at=kb_crud.now_ms() + 999_999)
        await db_session.commit()
        assert await kb_crud.pick_due_tasks(db_session, 10) == []


class TestReclaimStaleClaims:
    @pytest.mark.asyncio
    async def test_expired_claim_returned_to_pending(self, db_session):
        """模拟崩溃：领取后不 complete，租约过期 → 回到 status=0 并被重新领取"""
        from crud import kb as kb_crud

        _task(db_session, 1, next_retry_at=0)
        await db_session.commit()
        await kb_crud.pick_due_tasks(db_session, 10, lease_seconds=600)

        # 时间推进到租约过期之后：直接把租约改成「10 分钟前」
        await db_session.execute(
            KbIndexTask.__table__.update()
            .where(KbIndexTask.id == 1)
            .values(next_retry_at=kb_crud.now_ms() - 700_000)
        )
        await db_session.commit()

        assert await kb_crud.reclaim_stale_claims(db_session, lease_seconds=600) == 1

        row = await db_session.get(KbIndexTask, 1)
        await db_session.refresh(row)
        assert row.status == 0
        assert row.retry_count == 0          # 崩溃不算任务失败，不消耗重试次数
        # 回收后立即可被领取
        assert [t.id for t in await kb_crud.pick_due_tasks(db_session, 10)] == [1]

    @pytest.mark.asyncio
    async def test_live_claim_untouched(self, db_session):
        """租约未过期的处理中任务不得被回收（否则正常处理会被另一轮重复执行）"""
        from crud import kb as kb_crud

        _task(db_session, 1, next_retry_at=0)
        await db_session.commit()
        await kb_crud.pick_due_tasks(db_session, 10, lease_seconds=600)

        assert await kb_crud.reclaim_stale_claims(db_session, lease_seconds=600) == 0
        row = await db_session.get(KbIndexTask, 1)
        await db_session.refresh(row)
        assert row.status == 1

    @pytest.mark.asyncio
    async def test_pending_and_done_untouched(self, db_session):
        """回收只动 status=1：待处理、已完成、已置死一律不受影响"""
        from crud import kb as kb_crud

        old = kb_crud.now_ms() - 700_000
        _task(db_session, 1, status=0, next_retry_at=old)
        _task(db_session, 2, status=2, next_retry_at=old)
        _task(db_session, 3, status=3, next_retry_at=old)
        await db_session.commit()

        assert await kb_crud.reclaim_stale_claims(db_session, lease_seconds=600) == 0

    @pytest.mark.asyncio
    async def test_scheduler_job_reclaims_before_sync(self, monkeypatch):
        """_sync_job 每轮先回收、再领取；回收失败不阻断本轮同步"""
        from tasks import rag_sync as rs

        calls: list[str] = []

        async def _reclaim():
            calls.append("reclaim")
            return 1

        async def _sync(limit=10):
            calls.append("sync")
            return {"picked": 0, "completed": 0}

        async def _noop_check():
            return None

        monkeypatch.setattr(rs, "reclaim_stale", _reclaim)
        monkeypatch.setattr(rs, "sync_pending", _sync)
        monkeypatch.setattr(rs, "check_backlog", _noop_check)

        await rs._sync_job()
        assert calls == ["reclaim", "sync"]

    @pytest.mark.asyncio
    async def test_reclaim_failure_does_not_block_sync(self, monkeypatch):
        from tasks import rag_sync as rs

        calls: list[str] = []

        async def _boom():
            raise RuntimeError("db down")

        async def _sync(limit=10):
            calls.append("sync")
            return {"picked": 0, "completed": 0}

        async def _noop_check():
            return None

        monkeypatch.setattr(rs, "reclaim_stale", _boom)
        monkeypatch.setattr(rs, "sync_pending", _sync)
        monkeypatch.setattr(rs, "check_backlog", _noop_check)

        await rs._sync_job()
        assert calls == ["sync"]


# ── S2：全量重建覆盖全部生效条目 ────────────────────────────────────────


class _FakeDB:
    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def execute(self, *a, **kw):
        raise AssertionError("本用例不应触库")


class TestRequeueAllEntries:
    @pytest.mark.asyncio
    async def test_requeues_beyond_100(self, monkeypatch):
        """150 条生效条目必须入队 150 条（旧实现被 size=100 钳位截断）"""
        from crud import kb as kb_crud
        from services import ai_support

        async def _ids(db):
            return list(range(1, 151))

        queued: list[str] = []

        async def _enqueue(db, op, ttype, tid):
            queued.append(tid)

        async def _sync(db, limit=10):
            return {"picked": 0, "completed": 0}

        monkeypatch.setattr(kb_crud, "list_active_entry_ids", _ids)
        monkeypatch.setattr(kb_crud, "enqueue_task", _enqueue)
        import rag.ingest as rag_ingest
        monkeypatch.setattr(rag_ingest, "process_due_tasks", _sync)

        n = await ai_support._requeue_all_kb_entries(_FakeDB())
        assert n == 150
        assert len(queued) == 150
        assert queued[0] == "1" and queued[-1] == "150"

    @pytest.mark.asyncio
    async def test_does_not_use_paginated_list_entries(self, monkeypatch):
        """回归钉子：不得再退回分页接口（size 会被钳到 100）"""
        from crud import kb as kb_crud
        from services import ai_support

        async def _boom(db, **kw):
            raise AssertionError("全量重建不得使用分页 list_entries")

        async def _ids(db):
            return [7]

        async def _enqueue(db, op, ttype, tid):
            return None

        async def _sync(db, limit=10):
            return {"picked": 0, "completed": 0}

        monkeypatch.setattr(kb_crud, "list_entries", _boom)
        monkeypatch.setattr(kb_crud, "list_active_entry_ids", _ids)
        monkeypatch.setattr(kb_crud, "enqueue_task", _enqueue)
        import rag.ingest as rag_ingest
        monkeypatch.setattr(rag_ingest, "process_due_tasks", _sync)

        assert await ai_support._requeue_all_kb_entries(_FakeDB()) == 1

    def test_list_active_entry_ids_filters_offline(self):
        """枚举器只看 status=1（下线条目不重建），且不按时效过滤"""
        import inspect

        from crud import kb as kb_crud

        body = inspect.getsource(kb_crud.list_active_entry_ids)
        code_part = body.split('"""')[-1]      # 去掉 docstring，只看代码
        assert "KbEntry.status == 1" in code_part
        assert "expire_date" not in code_part      # 时效是读路径的事
        assert "effective_date" not in code_part