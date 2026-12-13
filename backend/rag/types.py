"""RAG 数据结构 — Chunk（写入侧）与 Hit（检索命中）

``Chunk.id`` 即向量库中的向量 ID，**确定性生成**（如 ``entry:12:0``）：
同 ID upsert 天然幂等，更新内容不需要先删后插。
``Hit.score`` 统一为**原始余弦**（值域 [-1,1]）；展示分由调用方换算，
阈值过滤也用原始余弦（口径与 ai/faq_retriever 一致，勿混用）。
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Chunk:
    """待向量化的知识片段（写入侧）"""

    id: str                 # 向量 ID，确定性：entry:{entry_id}:{n}
    doc_type: str           # kb | faq（faq 迁移期预留）
    doc_id: str             # entry:{id}
    entry_id: int           # kb_entry.id / faq.id
    chunk_index: int
    content: str
    metadata: dict = field(default_factory=dict)
    # metadata 约定字段：title/category/tags/heading_path/version/status/
    # embedding_model/embedding_dim/updated_at（见方案 §4.2 payload 表）


@dataclass(frozen=True)
class Hit:
    """向量检索命中（score = 原始余弦 [-1,1]）"""

    id: str                 # chunk id（向量 ID）
    doc_id: str
    entry_id: int
    score: float
    content: str
    metadata: dict = field(default_factory=dict)
