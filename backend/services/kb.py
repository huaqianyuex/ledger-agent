"""知识库管理用例 — 条目 CRUD + 索引同步编排（M3，管理端信封契约）

写路径（RAG 方案 §5.3「先 MySQL 后向量库，事务内无网络调用」）：

1. create/update/delete：MySQL 条目表写入（同一事务内 enqueue outbox 任务）；
2. 提交后**立即**尝试 process_due_tasks（写后即同步，秒级可检索）；
   失败不回滚业务写入——任务留给轮询 worker 退避重试；
3. hash 未变的 PUT 只更新元数据不重新 embed（内容变了才会出 upsert 任务）。

管理端接口走 ``success_response`` 信封（与 /api/admin/faq 一致），
异常统一映射：hash 重复 409 / 不存在 404 / 其余 500 兜底不回显内部信息。
"""

import logging

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ai.security import scan_pii
from crud import kb as kb_crud
from rag.ingest import compute_content_hash
from rag.splitter import clean_text

logger = logging.getLogger(__name__)


class KbDuplicated(Exception):
    """content_hash 冲突（uk_kb_entry_hash）"""


def _pii_warnings(entry) -> list[str]:
    """入库 PII 扫描（方案 §8 R1）：命中即告警，**不阻断**录入。

    kb 正文是对外回答的公共知识，正常不该出现手机号/卡号/身份证；一旦出现，
    既可能被注入 prompt、也可能随 sources 透出。这里只做「发现并让人看见」：
    - 日志只记条目 id 与命中类型，绝不回显原文；
    - 管理端响应新增 piiWarnings（增量字段），录入者能当场修正。
    """
    kinds = scan_pii(f"{entry.title or ''}\n{entry.content or ''}")
    if kinds:
        logger.warning("kb entry %s contains PII: %s（请核对正文/标题）",
                       getattr(entry, "id", None), kinds)
    return kinds


async def _sync_after_commit(entry_id: int, op: str) -> None:
    """写后即同步（尽力而为）：失败只记日志，outbox 会重试。"""
    try:
        from config.db_config import AsyncSessionLocal
        from rag.ingest import process_due_tasks

        async with AsyncSessionLocal() as db:
            result = await process_due_tasks(db, limit=10)
        if result["picked"] and not result["completed"]:
            logger.warning("kb sync after %s incomplete: %s", op, result)
    except Exception:
        logger.exception("kb sync after %s failed (outbox will retry)", op)


async def create_entry(
    db: AsyncSession, *, admin_id: int,
    title: str, category: str, content: str,
    tags: str | None = None, source_ref: str | None = None,
    effective_date=None, expire_date=None,
) -> dict:
    """新增条目 + 入队索引。返回 {id, chunkCount(预估0), indexStatus}。"""
    content = clean_text(content)
    if not content:
        raise HTTPException(400, "正文不能为空")
    if expire_date and effective_date and expire_date < effective_date:
        raise HTTPException(400, "失效日期不能早于生效日期")

    entry = await kb_crud.create_entry(
        db, title=title.strip(), category=category or "综合",
        tags=(tags or "").strip() or None,
        content=content, source_ref=(source_ref or "").strip() or None,
        effective_date=effective_date, expire_date=expire_date,
        content_hash=compute_content_hash(content),
        status=1, version=1, chunk_count=0, index_status=0,
        created_by=admin_id,
    )
    if entry is None:
        raise KbDuplicated()
    await kb_crud.enqueue_task(db, "upsert", "kb_entry", str(entry.id))
    await db.commit()
    await _sync_after_commit(entry.id, "create")
    return {"id": entry.id, "chunkCount": entry.chunk_count,
            "indexStatus": entry.index_status, "piiWarnings": _pii_warnings(entry)}


async def update_entry(
    db: AsyncSession, entry_id: int, *, admin_id: int, **fields,
) -> dict:
    """部分更新：正文变化重新向量化；标题/分类/标签变化只同步向量元数据。"""
    allowed = {"title", "category", "content", "tags", "source_ref",
               "effective_date", "expire_date"}
    unknown = set(fields) - allowed
    if unknown:
        raise TypeError(f"未知知识条目字段: {sorted(unknown)}")

    entry = await kb_crud.get_entry(db, entry_id)
    if entry is None:
        raise HTTPException(404, "知识条目不存在")

    changed_content = False
    changed_metadata = False
    if "content" in fields:
        content = fields["content"]
        if content is None:
            raise HTTPException(400, "正文不能为空")
        content = clean_text(content)
        if not content:
            raise HTTPException(400, "正文不能为空")
        new_hash = compute_content_hash(content)
        changed_content = new_hash != entry.content_hash
        entry.content = content
        entry.content_hash = new_hash
    if "title" in fields:
        if fields["title"] is None:
            raise HTTPException(400, "标题不能为空")
        title = fields["title"].strip()
        changed_metadata = changed_metadata or title != entry.title
        entry.title = title
    if "category" in fields:
        if fields["category"] is None:
            raise HTTPException(400, "分类不能为空")
        category = fields["category"].strip()
        changed_metadata = changed_metadata or category != entry.category
        entry.category = category
    if "tags" in fields:
        tags = fields["tags"]
        tags = tags.strip() or None if tags is not None else None
        changed_metadata = changed_metadata or tags != entry.tags
        entry.tags = tags
    if "source_ref" in fields:
        source_ref = fields["source_ref"]
        entry.source_ref = source_ref.strip() or None if source_ref is not None else None
    if "effective_date" in fields:
        entry.effective_date = fields["effective_date"]
    if "expire_date" in fields:
        entry.expire_date = fields["expire_date"]
    if entry.expire_date and entry.effective_date \
            and entry.expire_date < entry.effective_date:
        raise HTTPException(400, "失效日期不能早于生效日期")

    entry.updated_by = admin_id
    if changed_content:
        entry.version += 1
        entry.index_status = 0
        await kb_crud.enqueue_task(db, "upsert", "kb_entry", str(entry.id))
    elif changed_metadata:
        await kb_crud.enqueue_task(db, "metadata", "kb_entry", str(entry.id))
    await db.commit()
    if changed_content or changed_metadata:
        await _sync_after_commit(entry.id, "update")
    return {"id": entry.id, "version": entry.version,
            "indexStatus": entry.index_status, "piiWarnings": _pii_warnings(entry)}


async def delete_entry(db: AsyncSession, entry_id: int, *, admin_id: int) -> dict:
    """软下线（status=0）：读路径回表校验立即不可见；向量异步删除。"""
    entry = await kb_crud.get_entry(db, entry_id)
    if entry is None:
        raise HTTPException(404, "知识条目不存在")
    entry.status = 0
    entry.updated_by = admin_id
    await kb_crud.enqueue_task(db, "delete", "kb_entry", str(entry.id))
    await db.commit()
    await _sync_after_commit(entry.id, "delete")
    return {"success": True}


async def reindex_entry(db: AsyncSession, entry_id: int) -> dict:
    """单条目强制重建索引（管理员修数/换模型后使用）。"""
    from rag.ingest import sync_entry

    entry = await kb_crud.get_entry(db, entry_id)
    if entry is None:
        raise HTTPException(404, "知识条目不存在")
    if entry.status != 1:
        raise HTTPException(400, "条目已下线，请先恢复后再重建索引")
    try:
        count = await sync_entry(db, entry_id)
    except Exception as e:
        logger.exception("kb reindex failed entry_id=%s", entry_id)
        raise HTTPException(500, "索引重建失败，请稍后重试") from e
    return {"success": True, "chunkCount": count}


async def get_entry_detail(db: AsyncSession, entry_id: int) -> dict:
    """条目详情 + chunk 列表 + 索引进度。"""
    entry = await kb_crud.get_entry(db, entry_id)
    if entry is None:
        raise HTTPException(404, "知识条目不存在")
    chunks = await kb_crud.list_chunks_by_entry(db, entry_id)
    return {
        "entry": _entry_out(entry),
        "chunks": [
            {
                "id": c.id, "chunkIndex": c.chunk_index,
                "headingPath": c.heading_path, "charCount": c.char_count,
                "status": c.status,
                "embeddingModel": c.embedding_model, "embeddingDim": c.embedding_dim,
            }
            for c in chunks
        ],
    }


def _entry_out(entry) -> dict:
    return {
        "id": entry.id,
        "title": entry.title,
        "category": entry.category,
        "tags": entry.tags,
        "content": entry.content,
        "sourceRef": entry.source_ref,
        "effectiveDate": entry.effective_date.isoformat() if entry.effective_date else None,
        "expireDate": entry.expire_date.isoformat() if entry.expire_date else None,
        "status": entry.status,
        "version": entry.version,
        "chunkCount": entry.chunk_count,
        "indexStatus": entry.index_status,
        "indexError": entry.index_error,
        "createdAt": entry.created_at.isoformat() if entry.created_at else None,
        "updatedAt": entry.updated_at.isoformat() if entry.updated_at else None,
    }


async def list_entries_view(db: AsyncSession, *, keyword: str = "",
                            category: str = "", index_status: int | None = None,
                            page: int = 1, size: int = 20) -> dict:
    rows, total = await kb_crud.list_entries(
        db, keyword=keyword, category=category, index_status=index_status,
        page=page, size=size,
    )
    return {
        "records": [_entry_out(r) for r in rows],
        "total": total,
        "page": page,
        "size": size,
    }


async def search_test(db: AsyncSession, query: str, top_k: int = 5) -> dict:
    """检索调试（方案 §3.2，P2）：绕过对话闸门直接跑一次检索。

    与对话注入的唯一差别是**不做闸门判断**——运维要验证「知识库里到底有没有
    这条」时，闸门挡掉就失去调试意义；``gate`` 字段单独透出，用来解释线上
    为什么没召回（如问句被 ``_KB_EXCLUDE`` 判定为数据型问题）。

    返回的 ``mode`` 与 ``/faq/search`` 同口径：vector / keyword / empty。
    """
    from rag import retriever as rag_retriever

    q = (query or "").strip()
    if not q:
        raise HTTPException(400, "query 不能为空")
    results, mode = await rag_retriever.search_knowledge(db, q, top_k=top_k)
    return {
        "query": q,
        "gate": rag_retriever.needs_knowledge(q),
        "mode": mode,
        # 与 sources[] 同口径的 camelCase（管理端前端按该命名解析）
        "results": [
            {"entryId": r["entry_id"], "chunkId": r["chunk_id"],
             "title": r["title"], "headingPath": r["headingPath"],
             "content": r["content"], "score": r["score"]}
            for r in results
        ],
    }


async def kb_stats(db: AsyncSession) -> dict:
    """向量库/索引队列健康度（管理端运维面板）。向量库不可用不抛错。"""
    from config import settings
    from rag import retriever as rag_retriever
    from rag.store import get_store
    from rag.store.base import VectorStoreError

    backend = settings.RAG_BACKEND
    stats = {
        "backend": backend,
        "ok": False,
        "vectorCount": 0,
        "dim": settings.RAG_EMBEDDING_DIM,
        "embeddingModel": settings.EMBEDDING_MODEL,
        "faqDualWrite": settings.RAG_FAQ_DUAL_WRITE_ENABLED,
        "faqRead": settings.RAG_FAQ_READ_ENABLED,
        "faqShadow": settings.RAG_FAQ_SHADOW_ENABLED,
        "tasks": await kb_crud.count_tasks_by_status(db),
        "activeChunks": await kb_crud.count_active_chunks(db),
        "entries": await kb_crud.count_distinct_entries(db),
        # R3：回答引用校验计数（进程内）。checked=有 kb 来源的回答数，
        # missed=其中引用了不存在编号的回答数；非零说明模型在编来源。
        "citations": rag_retriever.citation_stats(),
    }
    try:
        store = get_store()
        stats["ok"] = await store.health()
        stats["vectorCount"] = await store.count()
    except VectorStoreError as e:
        logger.warning("kb stats store unavailable: %s", e)
    return stats
