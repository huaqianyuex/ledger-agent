"""Chroma 向量后端 — PersistentClient 适配（RAG_BACKEND=chroma）

约束（RAG 向量库接入方案 §3.3/§7）：
- 仅**单进程**：同一持久化目录多进程写会锁冲突/损坏；多实例必须换 Qdrant；
- 依赖懒加载：chromadb 放 requirements-rag.txt，未安装只影响本后端；
- Chroma 客户端是同步的，全部调用走 ``asyncio.to_thread``；
- ``embedding_function=None``：向量由业务层传入，**绝不允许** Chroma 偷偷调
  默认模型（不同版本 API 行为有差异，锁版本后先跑冒烟测试）；
- 距离换算：Chroma cosine ``distance = 1 - cosine`` → ``score = 1 - distance``。
"""

import asyncio
import logging

from rag.store.base import EnsureDimMismatch, VectorStoreError
from rag.types import Chunk, Hit

logger = logging.getLogger(__name__)


def _to_where(where: dict | None) -> dict | None:
    """中性 where 字典 → Chroma 方言。

    Chroma 只接受「单键等值」或显式 ``$and``；多键直接传会报
    "Expected where to have exactly one operator"。这里统一翻译，
    让调用方（如 kb 检索的 status + doc_type 双条件）无需感知后端差异。
    """
    if not where:
        return None
    if any(str(k).startswith("$") for k in where):
        return where          # 调用方已使用 Chroma 原生语法，原样透传
    if len(where) == 1:
        return dict(where)
    return {"$and": [{k: v} for k, v in where.items()]}


class ChromaVectorStore:
    name = "chroma"

    def __init__(self, path: str, collection: str):
        self._path = path
        self._collection_name = collection
        self._client = None
        self._col = None
        self._dim: int | None = None
        self._write_lock = asyncio.Lock()   # SQLite 写串行化

    def _lazy_init(self):
        if self._col is not None:
            return
        try:
            import chromadb
        except ImportError as e:   # pragma: no cover - 依赖未装时明确报错
            raise VectorStoreError(
                "chromadb 未安装：pip install -r requirements-rag.txt"
            ) from e
        self._client = chromadb.PersistentClient(path=self._path)
        # embedding_function=None：业务层传向量，禁用默认 embedding
        try:
            self._col = self._client.get_or_create_collection(
                name=self._collection_name,
                metadata={"hnsw:space": "cosine"},
                embedding_function=None,
            )
        except TypeError:
            # 旧版本不接受 None：传一个只抛错的假函数兜底，确保不会偷偷下载模型
            self._col = self._client.get_or_create_collection(
                name=self._collection_name,
                metadata={"hnsw:space": "cosine"},
                embedding_function=lambda _input: (_ for _ in ()).throw(
                    VectorStoreError("禁止 Chroma 内置 embedding：向量必须由业务层传入")),
            )

    async def ensure(self, dim: int) -> None:
        self._lazy_init()
        existing = await self._get_collection_dim()
        if existing is not None and existing != dim:
            raise EnsureDimMismatch(
                f"collection 维度不一致：已有 {existing}，请求 {dim}——"
                "疑似 EMBEDDING_MODEL 已变更，请换 collection 名全量重建"
            )
        self._dim = dim

    async def _get_collection_dim(self) -> int | None:
        """从已有向量推断 collection 维度（空 collection 返回 None）"""
        res = await asyncio.to_thread(
            self._col.get, include=["embeddings"], limit=1,
        )
        # ⚠️ 不能写 `res.get("embeddings") or []`：chromadb 1.x 返回的是 numpy
        # ndarray，空数组参与布尔求值会抛
        # ValueError("The truth value of an empty array is ambiguous")。
        # 空 collection 恰恰是最常见的情形（首次建库），必须显式判长度。
        embeddings = res.get("embeddings")
        if embeddings is None or len(embeddings) == 0:
            return None
        first = embeddings[0]
        # 新版 chroma 返回 numpy array，旧版返回 list of list
        if hasattr(first, "tolist"):
            first = first.tolist()
        return len(first[0]) if first and hasattr(first[0], "__len__") else len(first)

    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]]) -> None:
        if len(chunks) != len(vectors):
            raise VectorStoreError(
                f"chunk/vector 数量不匹配：{len(chunks)} vs {len(vectors)}"
            )
        self._lazy_init()
        for c, v in zip(chunks, vectors):
            if self._dim is not None and len(v) != self._dim:
                raise VectorStoreError(
                    f"向量维度不一致：collection={self._dim}，输入={len(v)}"
                )
        ids = [c.id for c in chunks]
        metadatas = [_sanitize_metadata(c.metadata) for c in chunks]
        documents = [c.content for c in chunks]
        async with self._write_lock:
            await asyncio.to_thread(
                self._col.upsert, ids=ids, embeddings=[list(v) for v in vectors],
                documents=documents, metadatas=metadatas,
            )

    async def update_metadata(self, *, doc_id: str, metadata: dict[str, dict]) -> int:
        """只更新指定 doc 的向量 payload，不重新计算 embedding。"""
        self._lazy_init()
        existing = await self.list_ids(doc_id=doc_id)
        ids = [cid for cid in existing if cid in metadata]
        if not ids:
            return 0
        async with self._write_lock:
            await asyncio.to_thread(
                self._col.update, ids=ids,
                metadatas=[_sanitize_metadata(metadata[cid]) for cid in ids],
            )
        return len(ids)

    async def delete(self, *, ids: list[str] | None = None,
                     doc_id: str | None = None) -> int:
        self._lazy_init()
        if ids is not None:
            before = await self.count()
            await asyncio.to_thread(self._col.delete, ids=ids)
            after = await self.count()
            return max(before - after, 0)
        if doc_id is not None:
            before = await self.count()
            await asyncio.to_thread(self._col.delete, where={"doc_id": doc_id})
            after = await self.count()
            return max(before - after, 0)
        raise VectorStoreError("delete 需要 ids 或 doc_id 之一")

    async def search(self, vector: list[float], *, top_k: int,
                     where: dict | None = None) -> list[Hit]:
        self._lazy_init()
        res = await asyncio.to_thread(
            self._col.query,
            query_embeddings=[list(vector)],
            n_results=top_k,
            where=_to_where(where),
            include=["documents", "metadatas", "distances"],
        )
        hits: list[Hit] = []
        for i, cid in enumerate(res["ids"][0]):
            distance = res["distances"][0][i]
            meta = dict(res["metadatas"][0][i] or {})
            hits.append(Hit(
                id=cid,
                doc_id=str(meta.get("doc_id", "")),
                entry_id=int(meta.get("entry_id", 0)),
                score=1.0 - distance,   # cosine distance → 原始余弦
                content=res["documents"][0][i] or "",
                metadata=meta,
            ))
        return hits

    async def count(self) -> int:
        self._lazy_init()
        return int(await asyncio.to_thread(self._col.count))

    async def health(self) -> bool:
        try:
            self._lazy_init()
            await asyncio.to_thread(self._col.count)
            return True
        except Exception:
            logger.exception("chroma health check failed")
            return False

    async def list_ids(self, doc_id: str | None = None) -> set[str]:
        """对账/清理用：可按 doc_id 过滤，避免每次同步全量扫描 collection。"""
        self._lazy_init()
        ids: set[str] = set()
        offset = 0
        batch = 1000
        where = {"doc_id": doc_id} if doc_id is not None else None
        while True:
            res = await asyncio.to_thread(
                self._col.get, include=[], limit=batch, offset=offset, where=where,
            )
            page = list(res.get("ids") or [])
            if not page:
                break
            ids.update(page)
            offset += len(page)
            if len(page) < batch:
                break
        return ids


def _sanitize_metadata(meta: dict) -> dict:
    """Chroma metadata 只接受 str/int/float/bool，None 会报错——统一转空串/剔除"""
    out = {}
    for k, v in (meta or {}).items():
        if v is None:
            continue
        if isinstance(v, (str, int, float, bool)):
            out[k] = v
        else:
            out[k] = str(v)
    return out
