"""知识条目入库编排 — MySQL 提交 → outbox → 向量化 → 向量库 upsert（M3）

流程（RAG 方案 §5.3，写库先于向量、事务内无网络调用）：

1. 业务写 MySQL（services/kb.py 完成条目 CRUD + enqueue_task，同一事务提交）；
2. sync worker（tasks/rag_sync.py）或写后即同步领取任务 → :func:`sync_entry`；
3. 切分 → 批量 embed（维度守卫）→ 向量库 upsert（确定性 ID 幂等）→
   MySQL chunk 批量替换 + entry.index_status 回写 → 任务完成；
4. 任一步失败：任务退避重试，entry.index_status=2 + index_error 可观测。

faq 双写（P1）：复用同一 outbox，``target_type=faq`` 走 :func:`sync_faq`——
faq 表即真源，**不落 kb_chunk**；向量 ID ``faq:{id}:{n}``、payload
``doc_type=faq``，与 kb 向量靠该字段隔离（kb 检索固定加 doc_type=kb）。

确定性 ID：``entry:{entry_id}:{n}``——同 ID upsert 幂等，更新不需要先删；
但 chunk 数变少时多余旧向量需显式删除（见 :func:`sync_entry` 的对账删除）。
"""

import logging

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ai import observability as ai_obs
from config import settings
from crud import kb as kb_crud
from models.kb import KbEntry
from rag import embedding
from rag.splitter import clean_text, split_entry
from rag.store import get_store
from rag.store.base import VectorStoreError
from rag.types import Chunk

logger = logging.getLogger(__name__)


def compute_content_hash(text: str) -> str:
    """与 crud.kb.compute_content_hash 同口径（先 clean 再 hash）"""
    return kb_crud.compute_content_hash(clean_text(text))


# faq 向量 ID 前缀：与 kb 的 ``entry:`` 并列，便于对账脚本按前缀分流
FAQ_DOC_PREFIX = "faq:"


def entry_to_chunks(entry) -> list[Chunk]:
    """kb_entry 行 → Chunk 列表（确定性 ID + payload 元数据）"""
    pieces = split_entry(entry.content, title=entry.title)
    chunks: list[Chunk] = []
    for p in pieces:
        chunks.append(Chunk(
            id=f"entry:{entry.id}:{p['chunk_index']}",
            doc_type="kb",
            doc_id=f"entry:{entry.id}",
            entry_id=int(entry.id),
            chunk_index=p["chunk_index"],
            content=p["content"],
            metadata={
                "doc_type": "kb",
                "doc_id": f"entry:{entry.id}",
                "entry_id": int(entry.id),
                "chunk_index": p["chunk_index"],
                "title": entry.title or "",
                "category": entry.category or "",
                "tags": entry.tags or "",
                "heading_path": p.get("heading_path") or "",
                "version": int(entry.version or 1),
                "status": "active",
                "embedding_model": settings.EMBEDDING_MODEL,
                "embedding_dim": settings.RAG_EMBEDDING_DIM,
            },
        ))
    return chunks


async def sync_entry(db: AsyncSession, entry_id: int) -> int:
    """把一个条目同步到向量库，返回同步 chunk 数。

    - 生效条目：切分 → embed → upsert → MySQL chunk 替换（同事务）→ 状态回写；
      chunk 数变少时删除多余旧向量（如 answer 变短，RAG 方案 §5.6）；
    - 下线条目：删向量 + 删 chunk 行；
    - 任何失败向上抛（调用方 fail_task 退避重试）。"""
    entry = await kb_crud.get_entry(db, entry_id)
    if entry is None:
        # 条目已被物理删除（当前是软下线，防御性兜底）：删向量即完成
        await _delete_vectors(f"entry:{entry_id}")
        return 0

    if entry.status != 1:
        # 下线：向量库删除 + chunk 行删除；条目行保持 status=0（软下线可恢复）
        await _delete_vectors(f"entry:{entry_id}")
        await kb_crud.delete_chunks(db, entry_id)
        await db.execute(
            update(KbEntry).where(KbEntry.id == entry_id)
            .values(chunk_count=0, index_status=1, index_error=None)
        )
        await db.commit()
        return 0

    chunks = entry_to_chunks(entry)
    texts = [c.content for c in chunks]
    vectors = await embedding.embed_texts(texts) if texts else []

    store = get_store()
    await store.ensure(settings.RAG_EMBEDDING_DIM)
    await store.upsert(chunks, vectors)

    # MySQL 侧 chunk 替换（同事务）+ 条目状态回写
    # （Column.onupdate 对 Core update 同样生效，updated_at 无需手动赋值）
    replace_payload = [
        {
            "id": c.id,
            "chunk_index": c.chunk_index,
            "heading_path": c.metadata.get("heading_path"),
            "content": c.content,
            "content_hash": kb_crud.compute_content_hash(clean_text(c.content)),
            "char_count": len(c.content),
            "embedding_model": settings.EMBEDDING_MODEL,
            "embedding_dim": settings.RAG_EMBEDDING_DIM,
        }
        for c in chunks
    ]
    await kb_crud.replace_chunks(db, entry_id, replace_payload)
    await db.execute(
        update(KbEntry).where(KbEntry.id == entry_id)
        .values(chunk_count=len(chunks), index_status=1, index_error=None)
    )
    await db.commit()

    # 清理多余旧向量（旧 chunk 数 > 新 chunk 数时）
    await _prune_stale_vectors(store, f"entry:{entry_id}",
                               {c.id for c in chunks})
    return len(chunks)


async def sync_metadata(db: AsyncSession, entry_id: int) -> int:
    """标题/分类/标签变化时只更新向量 payload，不调用 Embedding。"""
    entry = await kb_crud.get_entry(db, entry_id)
    if entry is None or entry.status != 1:
        return 0
    chunks = entry_to_chunks(entry)
    store = get_store()
    await store.ensure(settings.RAG_EMBEDDING_DIM)
    updated = await store.update_metadata(
        doc_id=f"entry:{entry_id}",
        metadata={chunk.id: chunk.metadata for chunk in chunks},
    )
    await db.execute(
        update(KbEntry).where(KbEntry.id == entry_id)
        .values(index_status=1, index_error=None)
    )
    await db.commit()
    return updated


async def _prune_stale_vectors(store, doc_id: str, keep_ids: set[str]) -> None:
    """删除该 doc_id 下不在 keep_ids 里的残留向量（内容变短/重切导致）"""
    try:
        existing = await store.list_ids(doc_id=doc_id)
    except Exception:   # pragma: no cover - 对账脚本兜底，失败不阻塞
        logger.warning("prune: list_ids failed for %s", doc_id, exc_info=True)
        return
    prefix = f"{doc_id}:"
    stale = [i for i in existing if i.startswith(prefix) and i not in keep_ids]
    if stale:
        await store.delete(ids=stale)
        logger.info("prune %d stale vectors for %s", len(stale), doc_id)


async def _delete_vectors(doc_id: str) -> None:
    try:
        store = get_store()
        await store.ensure(settings.RAG_EMBEDDING_DIM)
        await store.delete(doc_id=doc_id)
    except VectorStoreError:
        # 向量库不可用时删除暂缓：读路径有回表校验兜底（幽灵不可见），
        # outbox 重试与对账脚本负责最终清理
        logger.warning("delete vectors deferred for %s (store unavailable)", doc_id)


# ── faq 双写（P1，方案 §10.2 D3）────────────────────────────────────────
# faq 表本身是真源，**不落 kb_chunk**：切分结果只在向量库里存在，重建按
# faq.id 重跑即可。因此本路径不需要给 faq 加列（DDL §4 保持不执行），
# 也不需要维护 content_hash——FAQ 条数少、改动低频，每次改动全量重嵌可接受。
#
# 与 kb 共用同一 collection，靠 metadata.doc_type 隔离：kb 检索固定加
# where={"doc_type": "kb"}，faq 向量不会挤占候选位。

def faq_to_chunks(faq) -> list[Chunk]:
    """faq 行 → Chunk 列表（question 作标题，question + answer 作正文）。

    ``answer`` 也写进 payload：faq 没有 chunk 表可回表，切读时要靠它拼回
    ``{id, question, answer, category, score}`` 契约；FAQ 是公开知识，不存在
    kb 正文那种「敏感字段不进 payload」的顾虑。"""
    title = (faq.question or "").strip()
    content = f"{title}\n\n{(faq.answer or '').strip()}".strip()
    pieces = split_entry(content, title=title)
    chunks: list[Chunk] = []
    for p in pieces:
        chunks.append(Chunk(
            id=f"{FAQ_DOC_PREFIX}{faq.id}:{p['chunk_index']}",
            doc_type="faq",
            doc_id=f"{FAQ_DOC_PREFIX}{faq.id}",
            entry_id=int(faq.id),
            chunk_index=p["chunk_index"],
            content=p["content"],
            metadata={
                "doc_type": "faq",
                "doc_id": f"{FAQ_DOC_PREFIX}{faq.id}",
                "faq_id": int(faq.id),
                "entry_id": int(faq.id),
                "chunk_index": p["chunk_index"],
                "title": title,
                "question": title,
                "answer": (faq.answer or "").strip(),
                "category": getattr(faq, "category", "") or "",
                "tags": "",
                "heading_path": p.get("heading_path") or "",
                "version": 1,
                "status": "active",
                "embedding_model": settings.EMBEDDING_MODEL,
                "embedding_dim": settings.RAG_EMBEDDING_DIM,
            },
        ))
    return chunks


async def sync_faq(db: AsyncSession, faq_id: int) -> int:
    """把一条 FAQ 同步到向量库（双写）。faq 行不存在 = 已物理删除 → 删向量。"""
    from crud import ai as ai_crud

    faq = await ai_crud.get_faq(db, faq_id)
    doc_id = f"{FAQ_DOC_PREFIX}{faq_id}"
    if faq is None:
        await _delete_vectors(doc_id)
        return 0

    chunks = faq_to_chunks(faq)
    vectors = await embedding.embed_texts([c.content for c in chunks]) if chunks else []
    store = get_store()
    await store.ensure(settings.RAG_EMBEDDING_DIM)
    if chunks:
        await store.upsert(chunks, vectors)
    # answer 改短后 chunk 数变少：清掉超出的旧向量
    await _prune_stale_vectors(store, doc_id, {c.id for c in chunks})
    return len(chunks)


async def process_task(db: AsyncSession, task) -> bool:
    """处理一条 outbox 任务。返回是否成功；失败由调用方 fail_task 退避。

    ``target_type`` 区分 ``kb_entry`` 与 ``faq``（双写）：faq 任务不写
    kb_chunk、失败也不回写 index_status（faq 没有该列），失败原因只留在
    任务行 last_error 与日志里。"""
    target_type = getattr(task, "target_type", "kb_entry") or "kb_entry"
    target_id = int(task.target_id)
    doc_id = (f"{FAQ_DOC_PREFIX}{target_id}" if target_type == "faq"
              else f"entry:{target_id}")
    try:
        if task.op == "delete":
            await _delete_vectors(doc_id)
            if target_type != "faq":
                await kb_crud.delete_chunks(db, target_id)
                await db.commit()
        elif task.op == "metadata" and target_type != "faq":
            await sync_metadata(db, target_id)
        elif target_type == "faq":
            await sync_faq(db, target_id)
        else:   # upsert（默认）
            await sync_entry(db, target_id)
    except Exception as e:
        logger.warning("kb sync task %s failed: %s", task.id, e)
        # 条目侧可观测：失败原因回写（尽力而为，不影响任务退避）
        if target_type != "faq":
            try:
                await db.execute(
                    update(KbEntry).where(KbEntry.id == target_id)
                    .values(index_status=2, index_error=str(e)[:250])
                )
                await db.commit()
            except Exception:   # pragma: no cover
                await db.rollback()
        await ai_obs.record_call(
            ai_obs.KIND_EMBEDDING, settings.EMBEDDING_MODEL, None,
            ok=False, error=type(e).__name__,
        )
        return False
    return True


async def process_due_tasks(db: AsyncSession, limit: int = 10,
                            lease_seconds: int | None = None) -> dict:
    """领取并处理一批到期任务（sync worker 的循环体 / 写后即同步的快路径）

    ``lease_seconds`` 透传给 :func:`crud.kb.pick_due_tasks`：领取时把租约写进
    ``next_retry_at``，崩溃残留由 ``reclaim_stale_claims`` 回收（整改 S2）。
    默认取 ``RAG_SYNC_LEASE_SECONDS``。
    """
    if lease_seconds is None:
        lease_seconds = settings.RAG_SYNC_LEASE_SECONDS
    tasks = await kb_crud.pick_due_tasks(db, limit, lease_seconds=lease_seconds)
    done = 0
    for task in tasks:
        if await process_task(db, task):
            await kb_crud.complete_task(db, task.id)
            done += 1
        else:
            await kb_crud.fail_task(
                db, task.id, "sync failed", max_retry=settings.RAG_SYNC_MAX_RETRY,
            )
    return {"picked": len(tasks), "completed": done}
