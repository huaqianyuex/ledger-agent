"""审核问题回归测试 — 资金留痕 / 延迟回调 / RAG 恢复 / 画像租约 / 统计口径。"""

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config import settings
from crud import admin as admin_crud
from crud import kb as kb_crud
from crud import profile as profile_crud
from crud import record as record_crud
from crud import recharge as recharge_crud
from models.base import Base
from models.category import Category
from models.kb import KbEntry, KbIndexTask
from models.profile import UserFinancialProfile
from models.record import Record
from models.recharge import RechargeAuditLog, RechargeOrder
from models.user import User
from rag import ingest as rag_ingest
from rag import retriever as rag_retriever
from rag.store import get_store, reset_store
from rag.store.memory_store import MemoryVectorStore
from rag.types import Chunk
from schemas.record import RecordCreate
from services import kb as kb_service
from services import profile as profile_service
from utils.recharge_security import PaymentEvent


@pytest_asyncio.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


class _Result:
    def __init__(self, rows):
        self.rows = list(rows)

    def scalars(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None


class _CallbackDB:
    def __init__(self, *results):
        self.results = list(results)
        self.added = []
        self.commits = 0

    async def execute(self, _stmt):
        assert self.results, "测试未打桩的查询不应触库"
        return self.results.pop(0)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1

    async def refresh(self, _obj):
        return None


@pytest.mark.asyncio
async def test_batch_delete_blocks_paid_orders_and_preserves_audit(db):
    db.add(User(id=1, username="paid_user", password="x", role=0, status=1))
    await db.flush()
    db.add(RechargeOrder(
        id=1, order_no="RCH1", user_id=1, plan_id="month", plan_name="月卡",
        days=30, amount=Decimal("18.00"), status=recharge_crud.STATUS_PAID, pay_method=0,
    ))
    await db.flush()
    db.add(RechargeAuditLog(
        order_id=1, order_no="RCH1", actor_type=1, action="PAY_SUCCESS", to_status=2,
    ))
    await db.commit()

    with pytest.raises(HTTPException) as exc:
        await admin_crud.batch_delete_users(db, [1])

    assert exc.value.status_code == 400
    assert await db.scalar(select(func.count(RechargeOrder.id))) == 1
    assert await db.scalar(select(func.count(RechargeAuditLog.id))) == 1


@pytest.mark.asyncio
async def test_late_success_callback_moves_to_manual_review():
    row = SimpleNamespace(
        id=1, order_no="RCH1", user_id=1, amount=Decimal("18.00"),
        status=recharge_crud.STATUS_PENDING_PAY, expires_at=datetime(2000, 1, 1),
        paid_at=None, risk_flags=None,
    )
    db = _CallbackDB(_Result([row]), _Result([SimpleNamespace(id=1)]))

    ok, msg, order = await recharge_crud.apply_payment_callback(
        db, PaymentEvent("RCH1", "18.00", "success"), None,
    )

    assert ok is True
    assert order.status == recharge_crud.STATUS_PENDING_REVIEW
    assert order.paid_at is not None
    assert "EXPIRED_CALLBACK" in (order.risk_flags or "")
    assert any(getattr(log, "action", None) == "RISK_HOLD" for log in db.added)


@pytest.mark.asyncio
async def test_memory_rag_restart_falls_back_to_keyword(monkeypatch):
    reset_store()
    monkeypatch.setattr(settings, "RAG_BACKEND", "memory")
    store = get_store()
    await store.ensure(settings.RAG_EMBEDDING_DIM)
    vec = [1.0] + [0.0] * (settings.RAG_EMBEDDING_DIM - 1)
    chunk = Chunk(
        id="entry:1:0", doc_type="kb", doc_id="entry:1", entry_id=1, chunk_index=0,
        content="预算法则：50/30/20",
        metadata={"doc_type": "kb", "status": "active", "title": "预算法则",
                  "embedding_model": settings.EMBEDDING_MODEL},
    )
    await store.upsert([chunk], [vec])
    reset_store()
    assert await get_store().count() == 0

    called = {"keyword": False}

    async def _embed(_query):
        return vec

    async def _has_chunks(_db):
        return 1

    async def _active(_db, ids, _today):
        return set(ids)

    async def _keyword(_db, _query):
        called["keyword"] = True
        return [{"chunk_id": "entry:1:0", "entry_id": 1,
                 "content": "预算法则：50/30/20", "score": 0.9,
                 "meta": {"title": "预算法则"}}]

    monkeypatch.setattr(rag_retriever.embedding, "embed_query", _embed)
    monkeypatch.setattr(rag_retriever, "_has_chunks", _has_chunks)
    monkeypatch.setattr(rag_retriever, "_keyword_search", _keyword)
    monkeypatch.setattr(kb_crud, "filter_active_entry_ids", _active)
    rag_retriever._query_cache.clear()

    results, mode = await rag_retriever.search_knowledge(object(), "预算法则怎么用")
    assert mode == "keyword"
    assert called["keyword"] is True
    assert results and results[0]["entry_id"] == 1
    reset_store()


@pytest.mark.asyncio
async def test_stale_generating_profile_is_reclaimed(db):
    db.add(User(id=1, username="u", password="x", role=0, status=1))
    await db.flush()
    row = UserFinancialProfile(
        id=1, user_id=1, period_start=date(2026, 1, 1), period_end=date(2026, 1, 30),
        stats_snapshot={}, title_code="pending", title_label="生成中",
        status=2, retry_count=1, version=1, generated_by=0,
    )
    db.add(row)
    await db.commit()
    await profile_crud.mark_running(db, 1)
    row.updated_at = datetime(2000, 1, 1)
    await db.commit()

    reclaimed = await profile_service.reclaim_stale_generations(db, user_id=1)

    assert reclaimed == 1
    await db.refresh(row)
    assert row.status == 2
    assert row.retry_count == 2
    assert "租约" in (row.last_error or "")


@pytest.mark.asyncio
async def test_record_type_must_match_category(db):
    db.add(User(id=1, username="u", password="x", role=0, status=1))
    db.add(Category(id=1, user_id=None, name="餐饮", type=0, status=1))
    await db.commit()

    with pytest.raises(HTTPException) as exc:
        await record_crud.create_record(
            db, RecordCreate(categoryId=1, amount=Decimal("10.00"),
                             recordDate=date(2026, 12, 1), type=1), 1,
        )

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_record_update_type_must_match_current_category(db):
    db.add(User(id=1, username="u", password="x", role=0, status=1))
    db.add(Category(id=1, user_id=None, name="餐饮", type=0, status=1))
    await db.flush()
    db.add(Record(id=1, user_id=1, category_id=1, type=0,
                  amount=Decimal("10.00"), date=date(2026, 12, 1), status=1))
    await db.commit()

    with pytest.raises(HTTPException) as exc:
        await record_crud.update_record(db, 1, 1, type=1)

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_admin_overview_uses_record_type(db):
    db.add(User(id=1, username="u", password="x", role=0, status=1))
    db.add(Category(id=1, user_id=None, name="餐饮", type=0, status=1))
    await db.flush()
    db.add(Record(id=1, user_id=1, category_id=1, type=1,
                  amount=Decimal("10.00"), date=date(2026, 12, 1), status=1))
    await db.commit()

    overview = await admin_crud.get_overview(db)
    assert overview["totalIncome"] == Decimal("10.00")
    assert overview["totalExpense"] == Decimal("0.00")


@pytest.mark.asyncio
async def test_kb_metadata_update_syncs_and_null_clears(db, monkeypatch):
    db.add(KbEntry(
        id=1, title="旧标题", category="综合", tags="旧标签", content="正文内容",
        content_hash="a" * 64, status=1, version=1, chunk_count=1,
        index_status=1, created_by=1,
    ))
    await db.commit()

    async def _no_sync(*_args, **_kwargs):
        return None

    monkeypatch.setattr(kb_service, "_sync_after_commit", _no_sync)
    await kb_service.update_entry(db, 1, admin_id=1, title="新标题", tags=None)

    entry = await db.get(KbEntry, 1)
    tasks = (await db.execute(select(KbIndexTask))).scalars().all()
    assert entry.title == "新标题"
    assert entry.tags is None
    assert len(tasks) == 1
    assert tasks[0].op == "metadata"


@pytest.mark.asyncio
async def test_kb_metadata_task_updates_payload_without_embedding(db, monkeypatch):
    reset_store()
    store = get_store()
    await store.ensure(settings.RAG_EMBEDDING_DIM)
    vec = [1.0] + [0.0] * (settings.RAG_EMBEDDING_DIM - 1)
    old = Chunk(
        id="entry:1:0", doc_type="kb", doc_id="entry:1", entry_id=1, chunk_index=0,
        content="正文内容",
        metadata={"doc_type": "kb", "status": "active", "title": "旧标题",
                  "embedding_model": settings.EMBEDDING_MODEL},
    )
    await store.upsert([old], [vec])
    db.add(KbEntry(
        id=1, title="新标题", category="综合", tags=None, content="正文内容",
        content_hash="a" * 64, status=1, version=1, chunk_count=1,
        index_status=1, created_by=1,
    ))
    await db.commit()

    async def _no_embed(*_args, **_kwargs):
        raise AssertionError("元数据同步不应调用 Embedding")

    monkeypatch.setattr(rag_ingest.embedding, "embed_texts", _no_embed)
    task = SimpleNamespace(id=1, op="metadata", target_type="kb_entry", target_id="1")
    assert await rag_ingest.process_task(db, task) is True
    hits = await store.search(vec, top_k=1, where={"doc_type": "kb"})
    assert hits and hits[0].metadata["title"] == "新标题"
    reset_store()


@pytest.mark.asyncio
async def test_memory_store_list_ids_can_filter_by_doc():
    store = MemoryVectorStore()
    chunks = [
        Chunk(id="entry:1:0", doc_type="kb", doc_id="entry:1", entry_id=1,
              chunk_index=0, content="a", metadata={}),
        Chunk(id="entry:2:0", doc_type="kb", doc_id="entry:2", entry_id=2,
              chunk_index=0, content="b", metadata={}),
    ]
    await store.upsert(chunks, [[1.0], [1.0]])
    assert await store.list_ids(doc_id="entry:1") == {"entry:1:0"}
