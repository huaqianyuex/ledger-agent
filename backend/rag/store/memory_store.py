"""memory 向量后端 — 进程内全量扫描，RAG_BACKEND=memory 时的默认实现

定位（RAG 向量库接入方案 §3.3「兜底」）：
- 与 faq_retriever 的内存索引同风格：Python dict + 手写余弦遍历；
- **不持久化**：进程重启即空，靠 MySQL（kb_chunk）+ outbox/对账重建；
- 单进程假设（与 ai_concurrency / throttle 一致）；多实例必须换 chroma/qdrant；
- 实现契约与 chroma_store 完全一致（参数化测试共用同一套用例）。

维度守卫：写入与检索双向校验长度，不一致抛 VectorStoreError——
杜绝 zip() 静默截断产生「看似合理实则全错」的分数。
"""

import asyncio
import math
from dataclasses import replace

from rag.store.base import VectorStoreError
from rag.types import Chunk, Hit


class MemoryVectorStore:
    """进程内向量库。语义上等价于一个 collection（dim 固定）。"""

    name = "memory"

    def __init__(self):
        # vector_id -> (vector, Chunk)；dict 保插入序，检索按分数排序
        self._vectors: dict[str, tuple[list[float], Chunk]] = {}
        self._dim: int | None = None
        self._lock = asyncio.Lock()   # 串行化写，避免并发重建撕裂状态

    async def ensure(self, dim: int) -> None:
        if self._dim is not None and self._dim != dim:
            raise VectorStoreError(
                f"memory 后端维度不一致：已有 {self._dim}，请求 {dim}——"
                "疑似 EMBEDDING_MODEL 已变更，请清理后重建"
            )
        self._dim = dim

    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]]) -> None:
        if len(chunks) != len(vectors):
            raise VectorStoreError(
                f"chunk/vector 数量不匹配：{len(chunks)} vs {len(vectors)}"
            )
        for c, v in zip(chunks, vectors):
            if self._dim is not None and len(v) != self._dim:
                raise VectorStoreError(
                    f"向量维度不一致：collection={self._dim}，输入={len(v)}"
                )
        async with self._lock:
            for c, v in zip(chunks, vectors):
                self._vectors[c.id] = (list(v), c)

    async def update_metadata(self, *, doc_id: str, metadata: dict[str, dict]) -> int:
        """只更新指定 doc 的向量 payload，不重新计算 embedding。"""
        updated = 0
        async with self._lock:
            for cid, (vec, chunk) in list(self._vectors.items()):
                if chunk.doc_id != doc_id or cid not in metadata:
                    continue
                merged = {**chunk.metadata, **metadata[cid]}
                self._vectors[cid] = (vec, replace(chunk, metadata=merged))
                updated += 1
        return updated

    async def delete(self, *, ids: list[str] | None = None,
                     doc_id: str | None = None) -> int:
        if ids is None and doc_id is None:
            raise VectorStoreError("delete 需要 ids 或 doc_id 之一")
        removed = 0
        async with self._lock:
            if ids is not None:
                for cid in ids:
                    if self._vectors.pop(cid, None) is not None:
                        removed += 1
            else:
                doomed = [cid for cid, (_, c) in self._vectors.items()
                          if c.doc_id == doc_id]
                for cid in doomed:
                    self._vectors.pop(cid, None)
                    removed += 1
        return removed

    async def search(self, vector: list[float], *, top_k: int,
                     where: dict | None = None) -> list[Hit]:
        if self._dim is not None and len(vector) != self._dim:
            raise VectorStoreError(
                f"查询维度不一致：collection={self._dim}，query={len(vector)}"
            )
        scored: list[tuple[float, str]] = []
        for cid, (vec, chunk) in self._vectors.items():
            if len(vec) != len(vector):
                continue
            if where and not _match_where(where, chunk.metadata):
                continue
            scored.append((_cosine(vector, vec), cid))
        scored.sort(key=lambda x: x[0], reverse=True)
        hits = []
        for score, cid in scored[:top_k]:
            vec, chunk = self._vectors[cid]
            hits.append(Hit(
                id=cid, doc_id=chunk.doc_id, entry_id=chunk.entry_id,
                score=score, content=chunk.content, metadata=dict(chunk.metadata),
            ))
        return hits

    async def count(self) -> int:
        return len(self._vectors)

    async def health(self) -> bool:
        return True

    async def list_ids(self, doc_id: str | None = None) -> set[str]:
        """对账/清理用：可按 doc_id 过滤，避免每次同步全量扫描 collection。"""
        if doc_id is None:
            return set(self._vectors.keys())
        return {cid for cid, (_, chunk) in self._vectors.items() if chunk.doc_id == doc_id}

    async def clear(self) -> None:
        async with self._lock:
            self._vectors.clear()
            self._dim = None


def _match_where(where: dict, metadata: dict) -> bool:
    """中性 where 翻译（memory 版）：等值匹配全部键。chroma/qdrant 各自翻译方言。"""
    return all(metadata.get(k) == v for k, v in where.items())


def _cosine(a: list[float], b: list[float]) -> float:
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na == 0 or nb == 0:
        return -1.0
    return dot / math.sqrt(na * nb)
