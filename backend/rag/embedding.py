"""批量向量化 — 维度守卫 + L2 归一化 + 指数退避（复用 ai/llm 与 ai/retry）

口径（沿用 faq_retriever 已踩坑修正过的约定）：
- 显式 timeout、SDK 重试归零（``ai/llm.get_embeddings`` 已保证），瞬时 429/5xx
  由 ``ai/retry.with_retry`` 统一退避，两层重试相乘的放大问题不允许再引入；
- **维度守卫**：同批返回条数不符 / 维度不齐 / 与 RAG_EMBEDDING_DIM 不符，
  整批显式拒绝——绝不允许 zip() 静默截断算出「看似合理实则全错」的分数；
- **L2 归一化**：归一化后点积=余弦，换后端/换距离函数行为一致；
- 同批次分 32 条/批，避免单请求过大。
"""

import logging

from ai.llm import get_embeddings
from ai.retry import with_retry
from config.settings import RAG_EMBED_BATCH, RAG_EMBEDDING_DIM

logger = logging.getLogger(__name__)


def l2_normalize(vec: list[float]) -> list[float]:
    norm = sum(x * x for x in vec) ** 0.5
    if norm == 0:
        return vec
    return [x / norm for x in vec]


async def embed_texts(texts: list[str]) -> list[list[float]]:
    """批量向量化（自动分批）。任一批失败/校验不过 → 抛异常（调用方重试）。"""
    if not texts:
        return []
    embeddings = get_embeddings()
    vectors: list[list[float]] = []
    for start in range(0, len(texts), RAG_EMBED_BATCH):
        batch = texts[start:start + RAG_EMBED_BATCH]
        vecs = await with_retry(lambda b=batch: embeddings.aembed_documents(b))
        if len(vecs) != len(batch):
            raise ValueError(
                f"embedding 返回条数不匹配：请求 {len(batch)}，返回 {len(vecs)}"
            )
        dims = {len(v) for v in vecs if v is not None}
        if len(dims) > 1:
            raise ValueError(f"同批维度不一致：{sorted(dims)}")
        dim = dims.pop() if dims else 0
        if dim != RAG_EMBEDDING_DIM:
            raise ValueError(
                f"维度与 RAG_EMBEDDING_DIM 不一致：返回 {dim}，配置 {RAG_EMBEDDING_DIM}"
                "（请运行 scripts/rag_probe_dim.py 实测后修正 .env）"
            )
        vectors.extend(l2_normalize(v) for v in vecs)
    return vectors


async def embed_query(text: str) -> list[float]:
    """查询向量。失败由调用方降级关键词检索（不在此处吞异常——调用方要区分
    「向量不可用」与「空结果」以决定注入块与 mode）。"""
    vec = await with_retry(lambda: get_embeddings().aembed_query(text))
    if len(vec) != RAG_EMBEDDING_DIM:
        raise ValueError(
            f"查询向量维度异常：返回 {len(vec)}，配置 {RAG_EMBEDDING_DIM}"
        )
    return l2_normalize(vec)
