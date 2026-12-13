"""财务知识库模型 — kb_entry / kb_chunk / kb_index_task（M3，DDL 见
scripts/migrate_profile_rag.sql §2/§3）

口径：
- **MySQL 是唯一真源**，向量库是派生索引（可从 kb_chunk 全量重建）；
- ``kb_chunk.id`` 即向量库中的向量 ID，确定性 ``entry:{entry_id}:{n}``，
  upsert 幂等、免先删后插；
- ``kb_index_task`` 是 outbox：业务写 MySQL 提交后入队，索引 worker 领取执行，
  失败退避重试（RAG_SYNC_MAX_RETRY 次置死）；``next_retry_at`` 用 **BIGINT 毫秒**
  （任务表随 AI 族口径），与画像表的 DATETIME 口径互不影响。领取时它被改写为
  **租约到期时刻**（status=1），超时未完成由 ``crud.kb.reclaim_stale_claims``
  放回待处理——防「领取后进程崩溃 → 任务永久卡死」；
- ``embedding_model/embedding_dim`` 随 chunk 落库：检索时与查询向量模型比对，
  不一致直接跳过——防止换模型后混算出全错的相似度。
"""

from datetime import date

from sqlalchemy import (
    BigInteger, Date, Index, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, IdMixin, TimestampMixin


class KbEntry(Base, IdMixin, TimestampMixin):
    """财务知识条目（管理员录入的结构化知识，RAG 真源）"""
    __tablename__ = "kb_entry"

    __table_args__ = (
        UniqueConstraint("content_hash", name="uk_kb_entry_hash"),
        Index("idx_kb_entry_status", "status", "category"),
        Index("idx_kb_entry_index_status", "index_status"),
    )

    title: Mapped[str] = mapped_column(String(200), nullable=False, comment="条目标题")
    category: Mapped[str] = mapped_column(String(50), nullable=False, default="综合",
                                           comment="分类：个税/预算/储蓄/信用/综合…")
    tags: Mapped[str | None] = mapped_column(String(255), nullable=True,
                                              comment="逗号分隔标签（进向量 payload 供过滤）")
    content: Mapped[str] = mapped_column(Text, nullable=False,
                                          comment="markdown 结构化正文（切分真源）")
    source_ref: Mapped[str | None] = mapped_column(String(500), nullable=True,
                                                    comment="引用依据：文档名/章节/官方链接")
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True,
                                                         comment="生效日期（时效过滤，NULL=不限）")
    expire_date: Mapped[date | None] = mapped_column(Date, nullable=True,
                                                      comment="失效日期（时效过滤，NULL=不过期）")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False,
                                               comment="sha256(NFKC+空白折叠后正文)")
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=1,
                                         comment="1生效 0下线（下线立即从读路径消失）")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1,
                                          comment="版本，每次 PUT +1（审计）")
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                              comment="切分出的 chunk 数")
    index_status: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                               comment="0待索引 1已索引 2失败")
    index_error: Mapped[str | None] = mapped_column(String(255), nullable=True,
                                                     comment="最近一次索引失败原因")
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False,
                                             comment="创建管理员（审计）")
    updated_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True,
                                                    comment="最后修改管理员（审计）")

    def __repr__(self) -> str:
        return f"<KbEntry(id={self.id}, title='{self.title}', status={self.status})>"


class KbChunk(Base, TimestampMixin):
    """知识切分片段（向量库的重建依据）。id 即向量 ID；不建外键（多态 doc_type 预留）

    时间列复用 TimestampMixin（DATETIME + server_default），与 DDL 一致。"""
    __tablename__ = "kb_chunk"

    __table_args__ = (
        UniqueConstraint("entry_id", "chunk_index", name="uk_kb_chunk_pos"),
        Index("idx_kb_chunk_status", "status"),
        Index("idx_kb_chunk_entry", "entry_id"),
    )

    id: Mapped[str] = mapped_column(String(160), primary_key=True,
                                     comment="即向量 ID：entry:{entry_id}:{n}")
    entry_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="所属 kb_entry.id")
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                              comment="条目内序号（0 起）")
    heading_path: Mapped[str | None] = mapped_column(String(500), nullable=True,
                                                      comment="章节路径（引用展示用）")
    content: Mapped[str] = mapped_column(Text, nullable=False,
                                          comment="原文片段（引用/重建真源）")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False,
                                               comment="sha256，NFKC+空白折叠后计算")
    char_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                             comment="片段字符数")
    embedding_model: Mapped[str] = mapped_column(String(64), nullable=False,
                                                  comment="向量化模型（检索时比对，不一致跳过）")
    embedding_dim: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                                comment="向量维度（防混算守卫）")
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                         comment="0待索引 1已索引 2失败")

    def __repr__(self) -> str:
        return f"<KbChunk(id='{self.id}', entry_id={self.entry_id}, idx={self.chunk_index})>"


class KbIndexTask(Base, IdMixin, TimestampMixin):
    """向量索引 outbox 任务（失败重试与对账依据）"""
    __tablename__ = "kb_index_task"

    __table_args__ = (
        Index("idx_kb_task_pick", "status", "next_retry_at"),
    )

    op: Mapped[str] = mapped_column(String(16), nullable=False,
                                     comment="upsert/delete/metadata")
    target_type: Mapped[str] = mapped_column(String(16), nullable=False, default="kb_entry",
                                              comment="kb_entry/faq（faq 双写）")
    target_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="目标 ID")
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                         comment="0待处理 1处理中 2完成 3失败(重试耗尽)")
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                              comment="重试次数")
    next_retry_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0,
                                                comment="毫秒时间戳：status=0=最早可领取时刻，"
                                                        "status=1=本次领取的租约到期时刻")
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True,
                                                    comment="最近一次失败原因")

    def __repr__(self) -> str:
        return (f"<KbIndexTask(id={self.id}, op='{self.op}', target='{self.target_id}', "
                f"status={self.status})>")
