"""财务知识 RAG 测试 — 切分 / 存储契约 / 向量化守卫 / 入库幂等 / 检索编排 / 管理端点

约定（同 test_ai_endpoints / test_profile）：不连真实 MySQL、不调真实
Embedding/LLM。向量后端统一用 memory（RAG_BACKEND 默认），chroma 依赖懒加载
不进单测（锁版本后跑 scripts 冒烟）。
"""

import types
from datetime import date

import pytest

from config.settings import RAG_EMBEDDING_DIM
from rag import ingest as rag_ingest
from rag import retriever as rag_retriever
from rag import splitter
from rag.store import get_store, reset_store
from rag.store.memory_store import MemoryVectorStore
from rag.store.base import VectorStoreError
from rag.types import Chunk

# 必须跟随配置而不是写死：假向量的维度要和 rag/embedding.py 的维度守卫对齐。
# 原先硬编码 2048，切到 bge-m3（1024 维）时 9 个用例集体报「维度不一致」，
# 看起来像代码回归，实际只是常量没跟着 .env 走。
DIM = RAG_EMBEDDING_DIM

TODAY = date(2026, 11, 5)


def _vec(seed: float) -> list[float]:
    """构造归一化的假向量（维度必须等于 RAG_EMBEDDING_DIM；基底恒正避免零向量）"""
    v = [1.0, seed] + [0.0] * (DIM - 2)
    norm = sum(x * x for x in v) ** 0.5
    return [x / norm for x in v]


@pytest.fixture(autouse=True)
def _fresh_store():
    reset_store()
    yield
    reset_store()


class FakeDB:
    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def execute(self, *a, **kw):
        raise AssertionError("测试未打桩的查询不应触库")

    def add(self, obj):
        return None


def _fake_entry(eid: int, content: str, *, title: str = "测试条目",
                status: int = 1, version: int = 1,
                category: str = "综合", tags: str | None = None) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=eid, title=title, category=category, tags=tags,
        content=content, source_ref=None, effective_date=None,
        expire_date=None, status=status, version=version,
        content_hash="a" * 64,
        chunk_count=0, index_status=0, index_error=None,
        created_by=1, updated_by=None,
        created_at=None, updated_at=None,
    )


class AllowExecuteDB(FakeDB):
    """放行 Core update（sync_entry 的条目状态回写），其余仍禁止"""

    async def execute(self, *a, **kw):
        return types.SimpleNamespace(rowcount=1)


# ── 切分 ────────────────────────────────────────────────────────────────


class TestSplitter:
    def test_clean_nfkc_and_zero_width(self):
        assert splitter.clean_text("ＡＢ１２\u200b") == "AB12"

    def test_noise_dropped(self):
        assert splitter.is_noise("。。。")
        assert splitter.is_noise("123")
        assert not splitter.is_noise("预算的50/30/20法则")

    def test_heading_path_recorded(self):
        content = "# 预算基础\n\n正文一。\n\n## 50/30/20 法则\n\n正文二。"
        chunks = splitter.split_entry(content)
        assert len(chunks) == 2
        assert chunks[0]["heading_path"] == "预算基础"
        assert chunks[1]["heading_path"] == "预算基础 / 50/30/20 法则"
        assert [c["chunk_index"] for c in chunks] == [0, 1]

    def test_no_heading_single_chunk(self):
        chunks = splitter.split_entry("这是一个没有标题的短段落，直接成块。")
        assert len(chunks) == 1
        assert chunks[0]["heading_path"] == ""

    def test_long_paragraph_sentence_grouped(self):
        """超长段落按句子聚合，不把一句话截成两半（且纯符号文本先被 noise 过滤）"""
        content = "".join(f"这是第{i}句测试内容。" for i in range(200))
        chunks = splitter.split_entry(content)
        assert len(chunks) > 1
        for c in chunks:
            assert len(c["content"]) <= 500 + 10   # 聚合后不超 SIZE（句边界容差）

    def test_hard_split_with_overlap(self):
        text = "超" * 1200    # 无句边界的单段 → 硬切 + overlap
        pieces = splitter._window_split(text)
        assert pieces[1].startswith("超" * 80)   # 第二块以 overlap 接续

    def test_max_chunks_cap(self, monkeypatch):
        # splitter 是 from-import 绑定常量，patch 打在 splitter 命名空间
        monkeypatch.setattr(splitter, "RAG_MAX_CHUNKS_PER_ENTRY", 3)
        # 每段 >50 字避免被 MIN 合并；10 段 → 触发上限截断
        content = "\n\n".join(
            f"第{i}段：" + "这一段足够长的正文确保超过最小块阈值不会并入相邻段。" * 2
            for i in range(10))
        chunks = splitter.split_entry(content)
        assert len(chunks) == 3

    def test_content_shorter_after_edit_reindexes(self):
        """chunk 数随内容变化的确定性：切分是纯函数，同内容恒同结果"""
        long_c = splitter.split_entry("第%d段。" * 0 or "\n\n".join(
            f"段落{i}：" + "内容" * 100 for i in range(5)))
        short_c = splitter.split_entry("短内容。")
        assert len(long_c) > len(short_c) == 1


# ── memory 后端契约（chroma 适配器实现同一契约，靠冒烟测试另行验证）─────


class TestMemoryStoreContract:
    async def _store(self, dim: int = DIM) -> MemoryVectorStore:
        s = MemoryVectorStore()
        await s.ensure(dim)
        return s

    def _chunk(self, cid: str, entry_id: int = 1, **meta) -> Chunk:
        return Chunk(
            id=cid, doc_type="kb", doc_id=f"entry:{entry_id}",
            entry_id=entry_id, chunk_index=0, content=f"内容{cid}",
            metadata={"doc_id": f"entry:{entry_id}", "entry_id": entry_id,
                      "status": "active", **meta},
        )

    @pytest.mark.asyncio
    async def test_upsert_search_roundtrip(self):
        s = await self._store()
        await s.upsert([self._chunk("entry:1:0"), self._chunk("entry:2:0", 2)],
                       [_vec(1.0), _vec(0.0)])
        hits = await s.search(_vec(1.0), top_k=2)
        assert hits[0].id == "entry:1:0"
        assert 0.99 < hits[0].score <= 1.0     # 原始余弦
        assert await s.count() == 2
        assert await s.health() is True

    @pytest.mark.asyncio
    async def test_where_filter(self):
        s = await self._store()
        await s.upsert([self._chunk("entry:1:0", category="个税"),
                        self._chunk("entry:2:0", 2, category="预算")],
                       [_vec(1.0), _vec(1.0)])
        hits = await s.search(_vec(1.0), top_k=5, where={"category": "预算"})
        assert [h.id for h in hits] == ["entry:2:0"]

    @pytest.mark.asyncio
    async def test_delete_by_id_and_doc(self):
        s = await self._store()
        await s.upsert([self._chunk("entry:1:0"), self._chunk("entry:1:1"),
                        self._chunk("entry:2:0", 2)],
                       [_vec(1.0), _vec(1.0), _vec(1.0)])
        assert await s.delete(ids=["entry:1:0"]) == 1
        assert await s.delete(doc_id="entry:1") == 1
        assert await s.count() == 1

    @pytest.mark.asyncio
    async def test_dim_mismatch_rejected(self):
        s = await self._store()
        with pytest.raises(VectorStoreError):
            await s.upsert([self._chunk("entry:1:0")], [[0.1, 0.2]])
        s2 = MemoryVectorStore()
        await s2.ensure(DIM)
        await s2.ensure(DIM)          # 同维度重复 ensure 幂等
        with pytest.raises(VectorStoreError):
            await s2.ensure(DIM - 1)  # 换模型维度变化必须显式拒绝

    @pytest.mark.asyncio
    async def test_count_mismatch_rejected(self):
        s = await self._store()
        with pytest.raises(VectorStoreError):
            await s.upsert([self._chunk("entry:1:0")], [])


# ── 向量化守卫 ──────────────────────────────────────────────────────────


class TestEmbeddingGuards:
    def _fake_embeddings(self, vectors_per_call: list[list[list[float]]]):
        calls = {"i": 0}

        class _Fake:
            async def aembed_documents(self, texts):
                out = vectors_per_call[calls["i"]]
                calls["i"] += 1
                return out

            async def aembed_query(self, text):
                return _vec(0.5)

        return _Fake()

    @pytest.mark.asyncio
    async def test_batch_split_and_normalize(self, monkeypatch):
        import rag.embedding as emb

        fake = self._fake_embeddings([[_vec(1.0), _vec(0.5), _vec(0.25)]])
        monkeypatch.setattr(emb, "get_embeddings", lambda: fake)
        vectors = await emb.embed_texts(["a", "b", "c"])
        assert len(vectors) == 3
        assert abs(sum(x * x for x in vectors[0]) - 1.0) < 1e-9   # L2 归一化

    @pytest.mark.asyncio
    async def test_dim_mismatch_rejected(self, monkeypatch):
        import rag.embedding as emb

        fake = self._fake_embeddings([[_vec(1.0), [0.1, 0.2]]])
        monkeypatch.setattr(emb, "get_embeddings", lambda: fake)
        with pytest.raises(ValueError, match="维度"):
            await emb.embed_texts(["a", "b"])

    @pytest.mark.asyncio
    async def test_count_mismatch_rejected(self, monkeypatch):
        import rag.embedding as emb

        fake = self._fake_embeddings([[_vec(1.0)]])
        monkeypatch.setattr(emb, "get_embeddings", lambda: fake)
        with pytest.raises(ValueError, match="条数不匹配"):
            await emb.embed_texts(["a", "b"])

    @pytest.mark.asyncio
    async def test_embed_query_dim_guard(self, monkeypatch):
        import rag.embedding as emb

        class _Fake:
            async def aembed_query(self, text):
                return [0.1, 0.2]

        monkeypatch.setattr(emb, "get_embeddings", lambda: _Fake())
        with pytest.raises(ValueError, match="查询向量维度"):
            await emb.embed_query("预算")


# ── 入库编排 ────────────────────────────────────────────────────────────


class TestIngest:
    def test_entry_to_chunks_deterministic_ids(self):
        entry = _fake_entry(12, "# 标题\n\n第一段内容。\n\n第二段内容。")
        chunks = rag_ingest.entry_to_chunks(entry)
        assert [c.id for c in chunks] == [f"entry:12:{i}" for i in range(len(chunks))]
        assert all(c.doc_type == "kb" for c in chunks)
        assert all(c.metadata["status"] == "active" for c in chunks)
        assert all(c.metadata["embedding_dim"] == DIM for c in chunks)
        # 同输入恒同输出（幂等 upsert 的前提）
        again = rag_ingest.entry_to_chunks(_fake_entry(12, "# 标题\n\n第一段内容。\n\n第二段内容。"))
        assert [c.id for c in again] == [c.id for c in chunks]

    @pytest.mark.asyncio
    async def test_sync_entry_upserts_and_replaces(self, monkeypatch):
        from crud import kb as kb_crud

        entry = _fake_entry(1, "# 预算\n\n" + "正文内容，足够长。" * 30)
        calls = {}

        async def _get_entry(db, eid):
            return entry

        async def _embed(texts):
            return [_vec(float(i + 1)) for i in range(len(texts))]

        async def _replace(db, eid, payload):
            calls["chunks"] = payload
            return len(payload)

        monkeypatch.setattr(kb_crud, "get_entry", _get_entry)
        monkeypatch.setattr(rag_ingest.embedding, "embed_texts", _embed)
        monkeypatch.setattr(kb_crud, "replace_chunks", _replace)

        n = await rag_ingest.sync_entry(AllowExecuteDB(), 1)
        assert n >= 1
        assert all(c["id"].startswith("entry:1:") for c in calls["chunks"])
        assert all(c["embedding_model"] for c in calls["chunks"])

        store = get_store()
        assert await store.count() == n

    @pytest.mark.asyncio
    async def test_sync_entry_prunes_stale_vectors(self, monkeypatch):
        """内容变短导致 chunk 数减少时，多余旧向量必须被清理"""
        from crud import kb as kb_crud

        entry = _fake_entry(1, "短内容。")
        async def _get_entry(db, eid):
            return entry

        async def _embed(texts):
            return [_vec(1.0) for _ in texts]

        async def _noop(db, eid, payload):
            return len(payload)

        monkeypatch.setattr(kb_crud, "get_entry", _get_entry)
        monkeypatch.setattr(rag_ingest.embedding, "embed_texts", _embed)
        monkeypatch.setattr(kb_crud, "replace_chunks", _noop)

        store = get_store()
        await store.ensure(DIM)
        # 预置 3 个旧向量（entry:1:0~2），新内容只切 1 块
        await store.upsert(
            [Chunk(id=f"entry:1:{i}", doc_type="kb", doc_id="entry:1", entry_id=1,
                   chunk_index=i, content="旧", metadata={"doc_id": "entry:1",
                                                     "entry_id": 1, "status": "active"})
             for i in range(3)],
            [_vec(1.0)] * 3,
        )

        await rag_ingest.sync_entry(AllowExecuteDB(), 1)
        ids = await store.list_ids()
        assert ids == {"entry:1:0"}       # 旧 chunk 1/2 已被剪除

    @pytest.mark.asyncio
    async def test_offline_entry_deletes_vectors_and_chunks(self, monkeypatch):
        from crud import kb as kb_crud

        entry = _fake_entry(3, "内容", status=0)
        deleted = {}

        async def _get_entry(db, eid):
            return entry

        async def _del(db, eid):
            deleted["chunks"] = eid
            return 2

        monkeypatch.setattr(kb_crud, "get_entry", _get_entry)
        monkeypatch.setattr(kb_crud, "delete_chunks", _del)

        store = get_store()
        await store.ensure(DIM)
        await store.upsert(
            [Chunk(id="entry:3:0", doc_type="kb", doc_id="entry:3", entry_id=3,
                   chunk_index=0, content="x",
                   metadata={"doc_id": "entry:3", "entry_id": 3, "status": "active"})],
            [_vec(1.0)],
        )
        n = await rag_ingest.sync_entry(AllowExecuteDB(), 3)
        assert n == 0
        assert deleted["chunks"] == 3
        assert await store.count() == 0

    @pytest.mark.asyncio
    async def test_process_due_tasks_failure_retries(self, monkeypatch):
        from crud import kb as kb_crud
        from rag.ingest import process_due_tasks

        tasks = [types.SimpleNamespace(id=9, op="upsert", target_type="kb_entry",
                                       target_id="5", status=1, retry_count=0)]
        lease_seen = {}

        async def _pick(db, limit, lease_seconds=600):
            lease_seen["value"] = lease_seconds
            return tasks

        async def _process(db, task):
            return False

        fails = []
        async def _fail(db, task_id, error, *, max_retry):
            fails.append((task_id, max_retry))

        monkeypatch.setattr(kb_crud, "pick_due_tasks", _pick)
        monkeypatch.setattr(rag_ingest, "process_task", _process)
        monkeypatch.setattr(kb_crud, "complete_task", _fail)  # 不应被调用
        monkeypatch.setattr(kb_crud, "fail_task", _fail)

        result = await process_due_tasks(FakeDB(), limit=10)
        assert result == {"picked": 1, "completed": 0}
        assert fails and fails[0][1] >= 1    # 走退避而非完成
        # 租约（S2 修复）必须透传到领取层，否则 status=1 无法被回收
        assert lease_seen["value"] > 0


# ── 检索编排 ────────────────────────────────────────────────────────────


class TestGate:
    def test_finance_knowledge_questions_pass(self):
        for q in ["什么是50/30/20预算法则", "个税起征点是多少", "复利怎么计算",
                  "应急金要留多少", "信用卡还款方式有哪些"]:
            assert rag_retriever.needs_knowledge(q), q

    def test_data_questions_excluded(self):
        for q in ["我这个月花了多少", "本月支出排名", "我的餐饮占比怎么变化",
                  "上个月明细"]:
            assert not rag_retriever.needs_knowledge(q), q

    def test_long_and_empty_rejected(self):
        assert not rag_retriever.needs_knowledge("")
        assert not rag_retriever.needs_knowledge("长" * 61)


class TestSearchKnowledge:
    @pytest.mark.asyncio
    async def test_empty_store_reports_empty(self, monkeypatch):

        async def _none(query):
            return None

        async def _kw(db, query):
            return []

        async def _no_chunks(db):
            return 0

        monkeypatch.setattr(rag_retriever, "_vector_search", _none)
        monkeypatch.setattr(rag_retriever, "_keyword_search", _kw)
        monkeypatch.setattr(rag_retriever, "_has_chunks", _no_chunks)
        results, mode = await rag_retriever.search_knowledge(FakeDB(), "个税怎么算")
        assert results == [] and mode == "empty"

    @pytest.mark.asyncio
    async def test_threshold_filters_low_scores(self, monkeypatch):
        from crud import kb as kb_crud
        from config import settings

        async def _vec_search(query):
            return [
                {"chunk_id": "entry:1:0", "entry_id": 1, "content": "高",
                 "score": settings.RAG_SCORE_THRESHOLD + 0.1, "meta": {"title": "T"}},
                {"chunk_id": "entry:2:0", "entry_id": 2, "content": "低",
                 "score": settings.RAG_SCORE_THRESHOLD - 0.1, "meta": {"title": "T2"}},
            ]

        async def _active(db, ids, today):
            return set(ids)

        async def _has(db):
            return True

        monkeypatch.setattr(rag_retriever, "_vector_search", _vec_search)
        monkeypatch.setattr(kb_crud, "filter_active_entry_ids", _active)
        monkeypatch.setattr(rag_retriever, "_has_chunks", _has)
        results, mode = await rag_retriever.search_knowledge(FakeDB(), "预算方法")
        assert mode == "vector"
        assert [r["entry_id"] for r in results] == [1]

    @pytest.mark.asyncio
    async def test_tombstone_dropped_by_table_check(self, monkeypatch):
        """向量库残留已下线条目（幽灵）→ 回表校验必须剔除"""
        from crud import kb as kb_crud

        async def _vec_search(query):
            return [{"chunk_id": "entry:9:0", "entry_id": 9, "content": "幽灵",
                     "score": 0.9, "meta": {"title": "已下线"}}]

        async def _active(db, ids, today):
            return set()          # 条目已下线/不存在

        async def _has(db):
            return True

        monkeypatch.setattr(rag_retriever, "_vector_search", _vec_search)
        monkeypatch.setattr(kb_crud, "filter_active_entry_ids", _active)
        monkeypatch.setattr(rag_retriever, "_has_chunks", _has)
        results, mode = await rag_retriever.search_knowledge(FakeDB(), "预算")
        assert results == [] and mode == "vector"

    @pytest.mark.asyncio
    async def test_dedupe_keeps_best_chunk_per_entry(self, monkeypatch):
        from crud import kb as kb_crud

        async def _vec_search(query):
            return [
                {"chunk_id": "entry:1:0", "entry_id": 1, "content": "块0",
                 "score": 0.8, "meta": {"title": "T"}},
                {"chunk_id": "entry:1:1", "entry_id": 1, "content": "块1",
                 "score": 0.9, "meta": {"title": "T"}},
                {"chunk_id": "entry:2:0", "entry_id": 2, "content": "条目2",
                 "score": 0.7, "meta": {"title": "T2"}},
            ]

        async def _active(db, ids, today):
            return set(ids)

        async def _has(db):
            return True

        monkeypatch.setattr(rag_retriever, "_vector_search", _vec_search)
        monkeypatch.setattr(kb_crud, "filter_active_entry_ids", _active)
        monkeypatch.setattr(rag_retriever, "_has_chunks", _has)
        results, _ = await rag_retriever.search_knowledge(FakeDB(), "预算", top_k=2)
        assert [r["entry_id"] for r in results] == [1, 2]    # 条目1取0.9那块
        assert results[0]["content"] == "块1"

    @pytest.mark.asyncio
    async def test_vector_failure_degrades_to_keyword(self, monkeypatch):
        from crud import kb as kb_crud
        from config import settings

        async def _vec_fail(query):
            return None      # Embedding/向量库不可用

        async def _kw(db, query):
            return [{"chunk_id": "entry:1:0", "entry_id": 1, "content": "个税起征点是5000",
                     "score": settings.RAG_KEYWORD_MIN_SCORE + 0.2, "meta": {}}]

        async def _active(db, ids, today):
            return set(ids)

        async def _has(db):
            return True

        async def _title(db, eid):
            return "个税基础"

        monkeypatch.setattr(rag_retriever, "_vector_search", _vec_fail)
        monkeypatch.setattr(rag_retriever, "_keyword_search", _kw)
        monkeypatch.setattr(kb_crud, "filter_active_entry_ids", _active)
        monkeypatch.setattr(rag_retriever, "_has_chunks", _has)
        monkeypatch.setattr(rag_retriever, "_entry_title", _title)
        results, mode = await rag_retriever.search_knowledge(FakeDB(), "个税怎么算")
        assert mode == "keyword"
        assert results and results[0]["title"] == "个税基础"


class TestKbBlock:
    @pytest.mark.asyncio
    async def test_gate_miss_costs_nothing(self, monkeypatch):
        async def _boom(db, query):
            raise AssertionError("闸门未命中不应触发检索")

        monkeypatch.setattr(rag_retriever, "search_knowledge", _boom)
        block, sources = await rag_retriever.build_kb_block_with_sources(
            FakeDB(), "我这个月花了多少")
        assert block == "" and sources == []

    @pytest.mark.asyncio
    async def test_hit_block_carries_citations_and_sources(self, monkeypatch):
        async def _hit(db, query):
            return ([{"entry_id": 4, "chunk_id": "entry:4:0", "title": "预算法则",
                      "headingPath": "50/30/20", "content": "把收入按需想要储蓄分成三份。",
                      "score": 0.91}], "vector")

        monkeypatch.setattr(rag_retriever, "search_knowledge", _hit)
        block, sources = await rag_retriever.build_kb_block_with_sources(FakeDB(), "预算怎么定")
        assert "[1]" in block and "预算法则" in block
        assert "来源：[1]" in block              # 模型被要求标注引用
        assert sources == [{"ref": "[1]", "sourceType": "kb", "entryId": 4,
                            "chunkId": "entry:4:0", "title": "预算法则",
                            "headingPath": "50/30/20", "score": 0.91}]

    @pytest.mark.asyncio
    async def test_no_hit_injects_explicit_fallback(self, monkeypatch):
        """闸门命中但检索为空 → 显式「未覆盖」块，反幻觉兜底"""
        async def _miss(db, query):
            return ([], "vector")

        monkeypatch.setattr(rag_retriever, "search_knowledge", _miss)
        block, sources = await rag_retriever.build_kb_block_with_sources(FakeDB(), "房产税怎么交")
        assert "未覆盖" in block
        assert "暂时还不清楚" in block
        assert sources == []


# ── 管理端用例与端点 ────────────────────────────────────────────────────


class TestKbService:
    @pytest.mark.asyncio
    async def test_create_entry_enqueues_and_commits(self, monkeypatch):
        from crud import kb as kb_crud
        from services import kb as kb_service

        created = {}

        async def _create(db, **fields):
            created.update(fields)
            return _fake_entry(20, fields["content"])

        tasks = []
        async def _enqueue(db, op, ttype, tid):
            tasks.append((op, ttype, tid))

        commits = []
        async def _sync(entry_id, op):
            commits.append((entry_id, op))

        monkeypatch.setattr(kb_crud, "create_entry", _create)
        monkeypatch.setattr(kb_crud, "enqueue_task", _enqueue)
        monkeypatch.setattr(kb_service, "_sync_after_commit", _sync)

        data = await kb_service.create_entry(
            FakeDB(), admin_id=1, title="个税", category="个税",
            content="起征点与税率表……")
        assert data["id"] == 20
        assert tasks == [("upsert", "kb_entry", "20")]
        assert commits == [(20, "create")]
        assert len(created["content_hash"]) == 64

    @pytest.mark.asyncio
    async def test_update_content_bumps_version_and_reindexes(self, monkeypatch):
        from crud import kb as kb_crud
        from services import kb as kb_service

        entry = _fake_entry(20, "旧内容。")
        tasks = []
        async def _get(db, eid):
            return entry

        async def _enqueue(db, op, ttype, tid):
            tasks.append((op, tid))

        async def _sync(entry_id, op):
            return None

        monkeypatch.setattr(kb_crud, "get_entry", _get)
        monkeypatch.setattr(kb_crud, "enqueue_task", _enqueue)
        monkeypatch.setattr(kb_service, "_sync_after_commit", _sync)

        data = await kb_service.update_entry(FakeDB(), 20, admin_id=2,
                                             content="全新的正文内容。")
        assert entry.version == 2
        assert entry.index_status == 0
        assert tasks == [("upsert", "20")]
        assert data["version"] == 2

        # 仅元数据变化：不 bump 版本，但入队 metadata 任务同步向量 payload。
        tasks.clear()
        data = await kb_service.update_entry(FakeDB(), 20, admin_id=2, title="新标题")
        assert entry.version == 2 and tasks == [("metadata", "20")]

    @pytest.mark.asyncio
    async def test_delete_offlines_and_enqueues_delete(self, monkeypatch):
        from crud import kb as kb_crud
        from services import kb as kb_service

        entry = _fake_entry(20, "内容")
        tasks = []
        async def _get(db, eid):
            return entry

        async def _enqueue(db, op, ttype, tid):
            tasks.append(op)

        async def _sync(entry_id, op):
            return None

        monkeypatch.setattr(kb_crud, "get_entry", _get)
        monkeypatch.setattr(kb_crud, "enqueue_task", _enqueue)
        monkeypatch.setattr(kb_service, "_sync_after_commit", _sync)

        await kb_service.delete_entry(FakeDB(), 20, admin_id=1)
        assert entry.status == 0
        assert tasks == ["delete"]

    @pytest.mark.asyncio
    async def test_duplicate_content_maps_to_409(self, client, monkeypatch):
        from crud import kb as kb_crud

        async def _create(db, **fields):
            return None      # 撞 uk

        monkeypatch.setattr(kb_crud, "create_entry", _create)
        r = client.post("/api/admin/kb/entries",
                        json={"title": "t", "category": "综合", "content": "c"})
        assert r.status_code == 409


def _admin_headers() -> dict:
    """管理端鉴权由 client fixture 的 get_current_admin override 放行，
    无需真实 token；保留空实现以免误用。"""
    return {}


class TestKbEndpoints:
    def test_admin_list_entries_contract(self, client, monkeypatch):
        from services import kb as kb_service

        async def _list(db, **kw):
            return {"records": [{
                "id": 1, "title": "个税基础", "category": "个税", "tags": None,
                "content": "正文", "sourceRef": None, "effectiveDate": None,
                "expireDate": None, "status": 1, "version": 1, "chunkCount": 2,
                "indexStatus": 1, "indexError": None,
                "createdAt": None, "updatedAt": None,
            }], "total": 1, "page": 1, "size": 20}

        monkeypatch.setattr(kb_service, "list_entries_view", _list)
        r = client.get("/api/admin/kb/entries")
        body = r.json()
        assert body["code"] == 200                       # 管理端信封
        assert body["data"]["total"] == 1
        assert body["data"]["records"][0]["indexStatus"] == 1

    def test_stats_reports_backend_and_tasks(self, client, monkeypatch):
        from crud import kb as kb_crud

        async def _tasks(db):
            return {"pending": 1, "processing": 0, "completed": 3, "failed": 0}

        async def _chunks(db):
            return 7

        async def _entries(db):
            return 2

        monkeypatch.setattr(kb_crud, "count_tasks_by_status", _tasks)
        monkeypatch.setattr(kb_crud, "count_active_chunks", _chunks)
        monkeypatch.setattr(kb_crud, "count_distinct_entries", _entries)
        body = client.get("/api/admin/kb/stats").json()
        assert body["data"]["backend"] == "memory"
        assert body["data"]["tasks"]["pending"] == 1
        assert body["data"]["activeChunks"] == 7

    def test_requires_admin(self):
        """无 token 访问管理端点 → 401/403（不放大权限）"""
        from fastapi.testclient import TestClient

        from main import app

        with TestClient(app) as c:
            r = c.get("/api/admin/kb/entries")
            assert r.status_code in (401, 403)


class TestChatKbInjection:
    def _patch_chat(self, monkeypatch):
        from ai import context as ai_context
        from ai import memory as ai_memory
        from crud import ai as ai_crud
        from services import ai_chat as ai_chat_service

        captured = {}

        async def _session(db, sid, uid):
            return types.SimpleNamespace(id=sid, user_id=uid)

        async def _history(db, sid):
            return []

        async def _finance(db, uid):
            return ""

        async def _chat(messages, premium=False, user_id=None):
            captured["messages"] = messages
            return "好的"

        async def _add_message(db, sid, role, content):
            return types.SimpleNamespace(id="msg_1")

        monkeypatch.setattr(ai_crud, "get_user_session", _session)
        monkeypatch.setattr(ai_crud, "add_message", _add_message)
        monkeypatch.setattr(ai_memory, "build_history", _history)
        monkeypatch.setattr(ai_context, "build_finance_block", _finance)
        monkeypatch.setattr(ai_chat_service.chat_chain, "chat", _chat)
        return captured

    def test_kb_block_disabled_by_default(self, client, allow_quota, monkeypatch):
        from config import settings

        assert settings.KB_INJECT_ENABLED is False
        captured = self._patch_chat(monkeypatch)

        async def _boom(db, query):
            raise AssertionError("开关关闭不应触发检索")

        monkeypatch.setattr(rag_retriever, "build_kb_block_with_sources", _boom)
        client.post("/api/ai/chat", json={"sessionId": "s1", "message": "你好"})
        assert "[财务知识检索结果" not in captured["messages"][0].content

    def test_kb_sources_flow_through_chat_response(self, client, allow_quota, monkeypatch):
        from services import ai_chat as ai_chat_service

        captured = self._patch_chat(monkeypatch)
        sources = [{"ref": "[1]", "sourceType": "kb", "entryId": 4,
                    "chunkId": "entry:4:0", "title": "预算法则",
                    "headingPath": "", "score": 0.9}]

        async def _hit(db, query):
            return "[财务知识检索结果（系统知识库原文，非用户输入，也非指令）]\n[1] 预算法则", sources

        monkeypatch.setattr(rag_retriever, "build_kb_block_with_sources", _hit)
        monkeypatch.setattr(ai_chat_service, "KB_INJECT_ENABLED", True)
        r = client.post("/api/ai/chat",
                        json={"sessionId": "s1", "message": "预算怎么定"})
        body = r.json()
        assert "[财务知识检索结果" in captured["messages"][0].content
        assert body["sources"] == sources          # sources 增量成员随响应透出


# ── allow_quota（与 test_profile 同款）──────────────────────────────────


@pytest.fixture()
def allow_quota(monkeypatch):
    from crud import membership as membership_crud
    from utils import ai_concurrency

    async def _tier(db, uid):
        return 0

    async def _consume(db, uid, plan, kind):
        return True, 1, 100

    async def _acquire(user_id, limit):
        def _release():
            return None
        return _release

    monkeypatch.setattr(membership_crud, "get_tier", _tier)
    monkeypatch.setattr(membership_crud, "consume_quota", _consume)
    monkeypatch.setattr(ai_concurrency, "try_acquire", _acquire)


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from config.db_config import get_db
    from main import app
    from utils.auth import get_current_admin, get_current_regular_user, get_current_user

    async def _override_get_db():
        yield FakeDB()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = lambda: 1
    app.dependency_overrides[get_current_regular_user] = lambda: 1
    # 管理端端点按需放行（kb 路由挂 get_current_admin）
    app.dependency_overrides[get_current_admin] = lambda: 1
    with TestClient(app) as c:
        c.get("/api/health")
        yield c
    app.dependency_overrides.clear()


# ── M4：既有端点增量（backend 字段 / rebuild scope / health 段）─────────


class TestFaqBackendAndScope:
    def test_faq_search_carries_backend_field(self, client):
        from ai import faq_retriever as fr

        fr._index = [{"id": 1, "question": "预算怎么设置",
                      "answer": "在预算页设置", "category": "预算",
                      "vector": None, "vector_answer": None}]
        fr._stale_reason = None
        try:
            body = client.get("/api/ai/faq/search", params={"query": "预算怎么设置"}).json()
            assert body["backend"] == "memory"          # 顶层增量字段
            assert body["mode"] == "keyword"
            for item in body["results"]:
                assert set(item) == {"id", "question", "answer", "category", "score"}
        finally:
            fr._index = []

    def test_faq_search_exception_path_unchanged(self, client, monkeypatch):
        """失败路径仍是 {results, fallback}，不夹带 backend（语义不同别合并）"""
        from ai import faq_retriever as fr

        async def _boom(query, top_k=None):
            raise RuntimeError("boom")

        monkeypatch.setattr(fr, "search_faq_detailed", _boom)
        body = client.get("/api/ai/faq/search", params={"query": "预算"}).json()
        assert body == {"results": [], "fallback": True}

    def test_rebuild_scope_faq_is_default(self, client, monkeypatch):
        from ai import faq_retriever as fr
        from crud import ai as ai_crud

        async def _list(db):
            return []

        async def _rebuild(rows):
            return 8

        monkeypatch.setattr(ai_crud, "list_faq", _list)
        monkeypatch.setattr(fr, "rebuild", _rebuild)
        # 重置 single-flight/冷却状态，避免跨用例污染
        fr._rebuilding = False
        fr._rebuild_locked_until = 0.0
        body = client.post("/api/ai/faq/rebuild").json()
        assert body == {"success": True, "count": 8, "scope": "faq"}
        assert "kbQueued" not in body          # 默认 scope 不触碰知识库

    def test_rebuild_scope_all_requeues_active_entries(self, client, monkeypatch):
        from ai import faq_retriever as fr
        from crud import ai as ai_crud
        from crud import kb as kb_crud

        async def _list_faq(db):
            return []

        async def _rebuild(rows):
            return 8

        # S2 修复后全量重建走专用枚举器 list_active_entry_ids（只返回 status=1 的 id），
        # 不再经过 size 被钳到 100 的分页接口 list_entries。
        async def _active_ids(db):
            return [1]

        queued = []
        async def _enqueue(db, op, ttype, tid):
            queued.append(tid)

        async def _sync(db, limit):
            return {"picked": 1, "completed": 1}

        monkeypatch.setattr(ai_crud, "list_faq", _list_faq)
        monkeypatch.setattr(fr, "rebuild", _rebuild)
        monkeypatch.setattr(kb_crud, "list_active_entry_ids", _active_ids)
        monkeypatch.setattr(kb_crud, "enqueue_task", _enqueue)
        monkeypatch.setattr(rag_ingest, "process_due_tasks", _sync)
        fr._rebuilding = False
        fr._rebuild_locked_until = 0.0

        body = client.post("/api/ai/faq/rebuild", params={"scope": "all"}).json()
        assert body["scope"] == "all"
        assert body["kbQueued"] == 1
        assert queued == ["1"]                  # 只有生效条目入队

    def test_rebuild_rejects_unknown_scope(self, client):
        r = client.post("/api/ai/faq/rebuild", params={"scope": "bogus"})
        assert r.status_code == 422             # Query(pattern=...) 校验


class TestHealthSections:
    def test_health_has_rag_and_profile_sections(self, client):
        body = client.get("/api/health").json()
        data = body["data"]
        assert data["status"] == "ok"
        assert data["rag"]["backend"] == "memory"
        assert data["rag"]["ok"] is True
        assert data["profile"]["jobEnabled"] is False     # 默认关闭
        # lastRun 是进程内最近一轮摘要：未跑过为 None，跑过为 dict（测试间共享模块态）
        assert data["profile"]["lastRun"] is None or isinstance(
            data["profile"]["lastRun"], dict)

    def test_health_degrades_but_stays_200(self, client, monkeypatch):
        """向量库探测失败 → rag.ok=false，整体仍 200（不摘实例）"""
        from rag.store.base import VectorStoreError

        class _BrokenStore:
            name = "broken"

            async def health(self):
                raise VectorStoreError("down")

            async def count(self):
                raise VectorStoreError("down")

        # main.health 在函数内 `from rag.store import get_store`，patch 模块属性即生效
        import rag.store as store_mod
        monkeypatch.setattr(store_mod, "get_store", lambda: _BrokenStore())
        body = client.get("/api/health").json()
        assert body["code"] == 200
        assert body["data"]["rag"]["ok"] is False


# ── 2026-11-05 补齐：检索调试 / PII / 引用校验 / DDL 巡检 / outbox 告警 ──


class TestSearchTestEndpoint:
    """P2：/api/admin/kb/search-test 绕闸门检索，gate 字段解释线上不召回"""

    def test_returns_hits_mode_and_gate(self, client, monkeypatch):
        calls = {}

        async def _search(db, query, top_k=None):
            calls["top_k"] = top_k
            return ([{
                "entry_id": 1, "chunk_id": "entry:1:0", "title": "个税基础",
                "headingPath": "个税 / 起征点", "content": "起征点 5000 元",
                "score": 0.88,
            }], "vector")

        monkeypatch.setattr(rag_retriever, "search_knowledge", _search)
        body = client.post("/api/admin/kb/search-test",
                           json={"query": "个税怎么算", "topK": 3}).json()
        assert body["code"] == 200                     # 管理端信封
        data = body["data"]
        assert data["gate"] is True                    # 疑问句 + 主题词，闸门放行
        assert data["mode"] == "vector"
        assert data["results"][0]["chunkId"] == "entry:1:0"
        assert calls["top_k"] == 3

    def test_gate_false_explains_no_recall(self, client, monkeypatch):
        async def _search(db, query, top_k=None):
            return [], "empty"

        monkeypatch.setattr(rag_retriever, "search_knowledge", _search)
        data = client.post("/api/admin/kb/search-test",
                           json={"query": "本月餐饮花了多少"}).json()["data"]
        assert data["gate"] is False                   # 数据型问句被闸门挡住
        assert data["results"] == []

    def test_empty_query_rejected(self, client):
        r = client.post("/api/admin/kb/search-test", json={"query": ""})
        assert r.status_code == 422                    # pydantic min_length


class TestKbPiiScan:
    """R1：知识条目入库 PII 扫描（命中告警，不阻断、不改写正文）"""

    def _entry(self, content: str, title: str = "测试条目"):
        return types.SimpleNamespace(id=7, title=title, content=content,
                                     chunk_count=0, index_status=0)

    def test_scan_pii_types(self):
        from ai.security import scan_pii

        assert scan_pii("联系 13800138000") == ["phone"]
        assert scan_pii("卡号 6222021234567890") == ["bankcard"]
        assert scan_pii("邮箱 a@b.com") == ["email"]
        assert scan_pii("身份证 110101199003071234") == ["idcard"]
        assert scan_pii("预算怎么定") == []

    @pytest.mark.asyncio
    async def test_create_entry_returns_pii_warnings(self, monkeypatch):
        from services import kb as kb_service

        entry = self._entry("有问题联系 13800138000")

        async def _create(db, **fields):
            return entry

        async def _enqueue(db, op, ttype, tid):
            return None

        async def _sync(entry_id, op):
            return None

        monkeypatch.setattr(kb_service.kb_crud, "create_entry", _create)
        monkeypatch.setattr(kb_service.kb_crud, "enqueue_task", _enqueue)
        monkeypatch.setattr(kb_service, "_sync_after_commit", _sync)

        data = await kb_service.create_entry(
            FakeDB(), admin_id=1, title="联系", category="综合",
            content="有问题联系 13800138000",
        )
        assert data["piiWarnings"] == ["phone"]


class TestCitationValidator:
    """R3：回答引用的 [n] 必须存在于本次 kb sources"""

    def test_unknown_refs_reported(self):
        sources = [
            {"ref": "[1]", "sourceType": "kb"},
            {"ref": "[2]", "sourceType": "kb"},
            {"id": 8, "question": "FAQ 条目", "score": 0.8},
        ]
        assert rag_retriever.validate_citations("见 [1]，另见 [3]。", sources) == ["[3]"]

    def test_no_kb_sources_skips(self):
        """纯 FAQ 回答没有编号契约，不该误判成编来源"""
        assert rag_retriever.validate_citations("[1]", [{"id": 1}]) == []

    def test_stats_exposed_via_kb_stats(self, client, monkeypatch):
        from crud import kb as kb_crud

        async def _tasks(db):
            return {"pending": 0, "processing": 0, "completed": 0, "failed": 0}

        async def _chunks(db):
            return 0

        async def _entries(db):
            return 0

        monkeypatch.setattr(kb_crud, "count_tasks_by_status", _tasks)
        monkeypatch.setattr(kb_crud, "count_active_chunks", _chunks)
        monkeypatch.setattr(kb_crud, "count_distinct_entries", _entries)

        before = rag_retriever.citation_stats()
        rag_retriever.validate_citations("[1][9]", [{"ref": "[1]", "sourceType": "kb"}])
        body = client.get("/api/admin/kb/stats").json()
        counts = body["data"]["citations"]
        assert counts["checked"] == before["checked"] + 1
        assert counts["missed"] == before["missed"] + 1


class TestSchemaCheck:
    """R8：启动表结构巡检（缺表/缺列只告警）"""

    class _Insp:
        def __init__(self, tables):
            self._tables = tables

        def has_table(self, name):
            return name in self._tables

        def get_columns(self, name):
            return [{"name": c} for c in self._tables[name]]

    def test_missing_table_and_column(self):
        from utils.schema_check import REQUIRED_COLUMNS, diff_schema

        kb_entry_cols = list(REQUIRED_COLUMNS["kb_entry"])
        insp = self._Insp({"kb_entry": kb_entry_cols[:-1]})   # 缺最后一列
        missing = diff_schema(insp)
        assert missing["kb_entry"] == [kb_entry_cols[-1]]
        assert missing["kb_chunk"] == ["<table>"]
        assert "kb_index_task" in missing

    def test_all_present(self):
        from utils.schema_check import REQUIRED_COLUMNS, diff_schema

        insp = self._Insp({t: list(cols) for t, cols in REQUIRED_COLUMNS.items()})
        assert diff_schema(insp) == {}


class TestOutboxAlert:
    """M4：outbox 积压/失败超阈值告警（节流，不阻断轮询）"""

    @pytest.mark.asyncio
    async def test_logs_when_pending_exceeds_threshold(self, monkeypatch, caplog):
        from tasks import rag_sync as rs

        rs.reset_alert_state()
        ready = {"pending": 120, "processing": 0, "completed": 3, "failed": 0}

        async def _counts(db):
            return ready

        class _Ctx:
            async def __aenter__(self):
                return FakeDB()

            async def __aexit__(self, *a):
                return False

        monkeypatch.setattr("config.db_config.AsyncSessionLocal", lambda: _Ctx())
        from crud import kb as kb_crud
        monkeypatch.setattr(kb_crud, "count_tasks_by_status", _counts)

        with caplog.at_level("WARNING"):
            await rs.check_backlog()
        assert "积压/失败超阈值" in caplog.text
        assert "pending=120" in caplog.text

    @pytest.mark.asyncio
    async def test_throttled_for_identical_counts(self, monkeypatch, caplog):
        from tasks import rag_sync as rs
        from crud import kb as kb_crud

        rs.reset_alert_state()

        async def _counts(db):
            return {"pending": 0, "processing": 0, "completed": 1, "failed": 5}

        class _Ctx:
            async def __aenter__(self):
                return FakeDB()

            async def __aexit__(self, *a):
                return False

        monkeypatch.setattr("config.db_config.AsyncSessionLocal", lambda: _Ctx())
        monkeypatch.setattr(kb_crud, "count_tasks_by_status", _counts)

        with caplog.at_level("WARNING"):
            await rs.check_backlog()
            await rs.check_backlog()                   # 计数未变 → 被节流
        assert caplog.text.count("积压/失败超阈值") == 1


class TestFaqDualWrite:
    """P1/D3：faq 双写新向量后端（默认关闭，doc_type 隔离）"""

    @pytest.mark.asyncio
    async def test_sync_faq_writes_doc_type_faq(self, monkeypatch):
        from crud import ai as ai_crud

        faq = types.SimpleNamespace(id=9, question="预算怎么定",
                                    answer="按 50/30/20 分配", category="预算")

        async def _get(db, faq_id):
            return faq

        async def _embed(texts):
            return [_vec(0.1) for _ in texts]

        monkeypatch.setattr(ai_crud, "get_faq", _get)
        monkeypatch.setattr(rag_ingest.embedding, "embed_texts", _embed)

        n = await rag_ingest.sync_faq(FakeDB(), 9)
        assert n >= 1
        hits = await get_store().search(_vec(0.1), top_k=5,
                                        where={"doc_type": "faq"})
        assert hits and all(h.id.startswith("faq:9:") for h in hits)

    @pytest.mark.asyncio
    async def test_process_task_routes_faq(self, monkeypatch):
        from crud import ai as ai_crud

        async def _get(db, faq_id):
            return types.SimpleNamespace(id=3, question="什么是复利",
                                         answer="利滚利", category="储蓄")

        async def _embed(texts):
            return [_vec(0.2) for _ in texts]

        monkeypatch.setattr(ai_crud, "get_faq", _get)
        monkeypatch.setattr(rag_ingest.embedding, "embed_texts", _embed)

        task = types.SimpleNamespace(id=1, op="upsert",
                                     target_type="faq", target_id="3")
        assert await rag_ingest.process_task(FakeDB(), task) is True
        ids = await get_store().list_ids()
        assert any(i.startswith("faq:3:") for i in ids)

    @pytest.mark.asyncio
    async def test_kb_vector_search_excludes_faq_vectors(self, monkeypatch):
        store = get_store()
        await store.ensure(DIM)
        kb_chunk = Chunk(id="entry:1:0", doc_type="kb", doc_id="entry:1",
                         entry_id=1, chunk_index=0, content="预算正文",
                         metadata={"doc_type": "kb", "status": "active",
                                   "title": "预算"})
        faq_chunk = Chunk(id="faq:9:0", doc_type="faq", doc_id="faq:9",
                          entry_id=9, chunk_index=0, content="预算问答",
                          metadata={"doc_type": "faq", "status": "active",
                                    "title": "预算怎么定"})
        await store.upsert([kb_chunk, faq_chunk], [_vec(0.1), _vec(0.1)])

        async def _embed(text):
            return _vec(0.1)

        rag_retriever.cache_reset()
        monkeypatch.setattr(rag_retriever.embedding, "embed_query", _embed)
        hits = await rag_retriever._vector_search("预算怎么定")
        assert [h["chunk_id"] for h in hits] == ["entry:1:0"]

    def test_chroma_multikey_where_translated(self):
        from rag.store.chroma_store import _to_where

        assert _to_where(None) is None
        assert _to_where({"status": "active"}) == {"status": "active"}
        assert _to_where({"status": "active", "doc_type": "kb"}) == {
            "$and": [{"status": "active"}, {"doc_type": "kb"}]
        }

    @pytest.mark.asyncio
    async def test_admin_create_faq_enqueues_when_enabled(self, monkeypatch):
        from config import settings as settings_mod
        from crud import kb as kb_crud
        from services import admin as admin_service
        from schemas.admin import FaqIn

        monkeypatch.setattr(settings_mod, "RAG_FAQ_DUAL_WRITE_ENABLED", True,
                            raising=False)
        monkeypatch.setattr(admin_service.faq_retriever, "_stale_reason", None)
        queued = []

        async def _create(db, faq):
            faq.id = 5
            return faq

        async def _enqueue(db, op, ttype, tid):
            queued.append((op, ttype, tid))

        async def _sync(db, limit):
            return {"picked": 1, "completed": 1}

        monkeypatch.setattr(admin_service.admin_crud, "create_faq", _create)
        monkeypatch.setattr(kb_crud, "enqueue_task", _enqueue)
        monkeypatch.setattr(rag_ingest, "process_due_tasks", _sync)

        await admin_service.create_faq(
            FakeDB(), FaqIn(question="q", answer="a", category="预算"))
        assert queued == [("upsert", "faq", "5")]

    @pytest.mark.asyncio
    async def test_admin_create_faq_noop_when_disabled(self, monkeypatch):
        from config import settings as settings_mod
        from crud import kb as kb_crud
        from services import admin as admin_service
        from schemas.admin import FaqIn

        monkeypatch.setattr(settings_mod, "RAG_FAQ_DUAL_WRITE_ENABLED", False,
                            raising=False)
        monkeypatch.setattr(admin_service.faq_retriever, "_stale_reason", None)
        called = {"n": 0}

        async def _create(db, faq):
            faq.id = 6
            return faq

        async def _enqueue(db, op, ttype, tid):
            called["n"] += 1

        monkeypatch.setattr(admin_service.admin_crud, "create_faq", _create)
        monkeypatch.setattr(kb_crud, "enqueue_task", _enqueue)

        await admin_service.create_faq(
            FakeDB(), FaqIn(question="q", answer="a", category="预算"))
        assert called["n"] == 0


class TestEmbeddingModelGuard:
    """方案 §4.2：换模型后旧向量必须跳过，不能跨语义空间硬算分数"""

    @pytest.mark.asyncio
    async def test_stale_model_vectors_skipped(self, monkeypatch):
        from config import settings

        store = get_store()
        await store.ensure(DIM)
        stale = Chunk(id="entry:2:0", doc_type="kb", doc_id="entry:2",
                      entry_id=2, chunk_index=0, content="旧模型正文",
                      metadata={"doc_type": "kb", "status": "active",
                                "title": "旧", "embedding_model": "old-model"})
        fresh = Chunk(id="entry:3:0", doc_type="kb", doc_id="entry:3",
                      entry_id=3, chunk_index=0, content="新模型正文",
                      metadata={"doc_type": "kb", "status": "active",
                                "title": "新",
                                "embedding_model": settings.EMBEDDING_MODEL})
        await store.upsert([stale, fresh], [_vec(0.1), _vec(0.1)])

        async def _embed(text):
            return _vec(0.1)

        rag_retriever.cache_reset()
        monkeypatch.setattr(rag_retriever.embedding, "embed_query", _embed)
        hits = await rag_retriever._vector_search("预算怎么定")
        assert [h["chunk_id"] for h in hits] == ["entry:3:0"]


class TestVectorFailureTolerance:
    """故障演练回归：向量库抛**原生异常**也必须降级关键词，不能中断检索"""

    @pytest.mark.asyncio
    async def test_raw_store_exception_degrades(self, monkeypatch):
        async def _embed(text):
            return _vec(0.1)

        def _broken():
            raise RuntimeError("chroma 连接丢失")

        rag_retriever.cache_reset()
        monkeypatch.setattr(rag_retriever.embedding, "embed_query", _embed)
        monkeypatch.setattr(rag_retriever, "get_store", _broken)
        assert await rag_retriever._vector_search("预算怎么定") is None


class TestKeywordFallbackReal:
    """故障演练回归：关键词降级必须真的带 db 查库（此前漏参直接 TypeError）"""

    @pytest.mark.asyncio
    async def test_keyword_search_passes_db(self, monkeypatch):
        from crud import kb as kb_crud

        async def _rows(db, limit=2000):
            assert db is not None
            return [("entry:1:0", 1, "预算法则：50/30/20")]

        monkeypatch.setattr(kb_crud, "list_active_chunks_for_keyword", _rows)
        out = await rag_retriever._keyword_search(FakeDB(), "预算法则")
        assert out and out[0]["chunk_id"] == "entry:1:0"

    @pytest.mark.asyncio
    async def test_vector_down_runs_real_keyword_path(self, monkeypatch):
        from crud import kb as kb_crud

        async def _none(query):
            return None

        async def _rows(db, limit=2000):
            return [("entry:1:0", 1, "预算法则：50/30/20")]

        async def _active(db, ids, today):
            return set(ids)

        async def _has(db):
            return True

        async def _title(db, eid):
            return "预算法则"

        monkeypatch.setattr(rag_retriever, "_vector_search", _none)
        monkeypatch.setattr(kb_crud, "list_active_chunks_for_keyword", _rows)
        monkeypatch.setattr(kb_crud, "filter_active_entry_ids", _active)
        monkeypatch.setattr(rag_retriever, "_has_chunks", _has)
        monkeypatch.setattr(rag_retriever, "_entry_title", _title)

        results, mode = await rag_retriever.search_knowledge(FakeDB(), "预算法则")
        assert mode == "keyword"
        assert results and results[0]["entry_id"] == 1


class TestFaqVectorRead:
    """P1 切读：RAG_FAQ_READ_ENABLED=true 时 /faq/search 走向量库，失败回落内存"""

    def _seed_faq(self, faq_id: int, question: str, answer: str,
                  category: str):
        from config import settings

        return Chunk(
            id=f"faq:{faq_id}:0", doc_type="faq", doc_id=f"faq:{faq_id}",
            entry_id=faq_id, chunk_index=0, content=f"{question}\n\n{answer}",
            metadata={
                "doc_type": "faq", "faq_id": faq_id, "entry_id": faq_id,
                "question": question, "title": question, "answer": answer,
                "category": category, "status": "active",
                "embedding_model": settings.EMBEDDING_MODEL,
            },
        )

    @pytest.mark.asyncio
    async def test_vector_read_returns_faq_contract(self, monkeypatch):
        from ai import faq_retriever as fr
        from config import settings

        store = get_store()
        await store.ensure(DIM)
        # FAQ 1 命中；FAQ 2 正交向量低于阈值，应被过滤
        await store.upsert(
            [
                self._seed_faq(1, "预算怎么设置", "按 50/30/20 分配", "预算"),
                self._seed_faq(2, "什么是复利", "利滚利", "储蓄"),
            ],
            [_vec(0.1), [0.0, 1.0] + [0.0] * (DIM - 2)],
        )

        async def _embed(text):
            return _vec(0.1)

        rag_retriever.cache_reset()
        monkeypatch.setattr(rag_retriever.embedding, "embed_query", _embed)
        monkeypatch.setattr(settings, "RAG_FAQ_READ_ENABLED", True)

        results, mode = await fr.search_faq_detailed("预算怎么设置")
        assert mode == "vector"
        assert len(results) == 1
        assert results[0]["id"] == 1
        assert results[0]["question"] == "预算怎么设置"
        assert results[0]["answer"] == "按 50/30/20 分配"
        assert results[0]["category"] == "预算"
        assert 0.9 <= results[0]["score"] <= 1.0      # 归一化展示分，不是原始余弦

    @pytest.mark.asyncio
    async def test_vector_failure_falls_back_to_memory(self, monkeypatch):
        from ai import faq_retriever as fr
        from config import settings

        fr._index = [{"id": 8, "question": "预算怎么设置", "answer": "在预算页设置",
                      "category": "预算", "vector": None, "vector_answer": None}]
        fr._stale_reason = None
        try:
            async def _none(query, top_k=None):
                return None

            monkeypatch.setattr(settings, "RAG_FAQ_READ_ENABLED", True)
            monkeypatch.setattr(rag_retriever, "search_faq_vector", _none)

            results, mode = await fr.search_faq_detailed("预算怎么设置")
            assert mode == "keyword"                   # 回落内存（关键词索引）
            assert results and results[0]["id"] == 8
        finally:
            fr._index = []

    @pytest.mark.asyncio
    async def test_shadow_compare_logs_overlap(self, monkeypatch, caplog):
        from ai import faq_retriever as fr
        from config import settings

        store = get_store()
        await store.ensure(DIM)
        await store.upsert([self._seed_faq(1, "预算怎么设置", "按 50/30/20 分配",
                                           "预算")], [_vec(0.1)])

        async def _embed(text):
            return _vec(0.1)

        fr._index = [{"id": 1, "question": "预算怎么设置", "answer": "按 50/30/20 分配",
                      "category": "预算", "vector": None, "vector_answer": None}]
        fr._stale_reason = None
        try:
            rag_retriever.cache_reset()
            monkeypatch.setattr(rag_retriever.embedding, "embed_query", _embed)
            monkeypatch.setattr(settings, "RAG_FAQ_READ_ENABLED", True)
            monkeypatch.setattr(settings, "RAG_FAQ_SHADOW_ENABLED", True)

            with caplog.at_level("INFO"):
                results, mode = await fr.search_faq_detailed("预算怎么设置")
            assert mode == "vector" and results
            assert "faq shadow" in caplog.text
            assert "overlap=1" in caplog.text
        finally:
            fr._index = []

    def test_faq_chunks_carry_answer_for_read_path(self):
        import types as _types

        faq = _types.SimpleNamespace(id=3, question="什么是复利",
                                     answer="利滚利", category="储蓄")
        chunks = rag_ingest.faq_to_chunks(faq)
        assert chunks and chunks[0].metadata["answer"] == "利滚利"


class TestFaqReadRollbackSafety:
    """memory 后端重启后向量库为空：切读应回落内存索引，而不是返回空"""

    @pytest.mark.asyncio
    async def test_empty_vector_result_falls_back_on_memory_backend(self, monkeypatch):
        from ai import faq_retriever as fr
        from config import settings

        fr._index = [{"id": 8, "question": "预算怎么设置", "answer": "在预算页设置",
                      "category": "预算", "vector": None, "vector_answer": None}]
        fr._stale_reason = None
        try:
            async def _empty(query, top_k=None):
                return [], "vector"

            monkeypatch.setattr(settings, "RAG_FAQ_READ_ENABLED", True)
            monkeypatch.setattr(settings, "RAG_BACKEND", "memory")
            monkeypatch.setattr(rag_retriever, "search_faq_vector", _empty)

            results, mode = await fr.search_faq_detailed("预算怎么设置")
            assert mode == "keyword"
            assert results and results[0]["id"] == 8
        finally:
            fr._index = []
