"""知识库数据访问层 — 条目 CRUD / chunk 批量替换 / outbox 任务（M3）

口径（models/kb.py 头注释）：
- MySQL 唯一真源；content_hash 冲突由 uk 约束兜底（返回 None，调用方转 409）；
- 条目 PUT：version+1 + index_status 置 0 + 重新入队（内容变了才重嵌，
  hash 未变只更新元数据不重新 embed，见 rag/ingest.py）；
- chunk 批量替换在**同一事务**内「删旧插新」，与条目状态更新一起提交——
  中途失败整体回滚，不留半新半旧；
- outbox 领取：status=0 且 next_retry_at<=now，领取即置 1 并把 next_retry_at
  写成「now + 租约」——既是领取标记（防并发重复领取），也是崩溃回收依据
  （见 :func:`reclaim_stale_claims`）。
"""

import hashlib
import logging
import time

from sqlalchemy import delete, distinct, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.kb import KbChunk, KbEntry, KbIndexTask

logger = logging.getLogger(__name__)


def now_ms() -> int:
    """outbox 的毫秒时钟（AI 族口径）"""
    return int(time.time() * 1000)


def compute_content_hash(text: str) -> str:
    """sha256(NFKC+空白折叠后正文)。调用方应先过 rag.splitter.clean_text"""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


# ── kb_entry ────────────────────────────────────────────────────────────

async def create_entry(db: AsyncSession, **fields) -> KbEntry | None:
    """新增条目。content_hash 撞 uk（重复内容）→ 返回 None（调用方转 409）"""
    entry = KbEntry(**fields)
    db.add(entry)
    try:
        await db.flush()
        return entry
    except IntegrityError:
        await db.rollback()
        return None


async def get_entry(db: AsyncSession, entry_id: int) -> KbEntry | None:
    result = await db.execute(select(KbEntry).where(KbEntry.id == entry_id))
    return result.scalar_one_or_none()


async def get_active_entry(db: AsyncSession, entry_id: int) -> KbEntry | None:
    """status=1 的生效条目（回表校验用）"""
    result = await db.execute(
        select(KbEntry).where(KbEntry.id == entry_id, KbEntry.status == 1)
    )
    return result.scalar_one_or_none()


async def filter_active_entry_ids(db: AsyncSession, entry_ids: list[int],
                                  today) -> set[int]:
    """回表校验：批量取「生效且未过期」的条目 id（向量库可能有幽灵条目）"""
    if not entry_ids:
        return set()
    result = await db.execute(
        select(KbEntry.id).where(
            KbEntry.id.in_(entry_ids),
            KbEntry.status == 1,
        ).where(
            (KbEntry.expire_date.is_(None)) | (KbEntry.expire_date >= today),
        ).where(
            (KbEntry.effective_date.is_(None)) | (KbEntry.effective_date <= today),
        )
    )
    return {int(i) for i in result.scalars().all()}


async def list_active_entry_ids(db: AsyncSession) -> list[int]:
    """全部生效条目的 id（全量重建专用枚举器）。

    为什么不用 :func:`list_entries`：后者是管理端分页接口，``size`` 被硬钳位到
    100（见其 ``min(max(size, 1), 100)``）。全量重建若按它翻页，一页拿满、循环
    条件又依赖调用方自己算页数，很容易退化成「只重建前 100 条」——条目再多也
    不报错，只是大部分永远检索不到。这里只取 ``id``，无 ORM 实体开销，
    条目数级（千级）可一次取完。

    不按 ``effective_date/expire_date`` 过滤：时效过滤是**读路径**的事
    （``filter_active_entry_ids``），写路径全量重建应覆盖所有 status=1 的行，
    否则「当前不生效但将来生效」的条目会漏掉向量。
    """
    result = await db.execute(
        select(KbEntry.id).where(KbEntry.status == 1).order_by(KbEntry.id.asc())
    )
    return [int(i) for i in result.scalars().all()]


async def list_entries(db: AsyncSession, *, keyword: str = "",
                       category: str = "", index_status: int | None = None,
                       page: int = 1, size: int = 20) -> tuple[list, int]:
    """管理端条目列表（分页），含索引状态与 chunk 数"""
    conds = []
    if keyword:
        from utils.security import escape_like

        kw = f"%{escape_like(keyword)}%"
        conds.append(or_(
            KbEntry.title.like(kw, escape="\\"),
            KbEntry.content.like(kw, escape="\\"),
            KbEntry.tags.like(kw, escape="\\"),
        ))
    if category:
        conds.append(KbEntry.category == category)
    if index_status is not None:
        conds.append(KbEntry.index_status == index_status)

    total = (await db.execute(
        select(func.count()).select_from(KbEntry).where(*conds)
    )).scalar_one()
    rows = (await db.execute(
        select(KbEntry).where(*conds)
        .order_by(KbEntry.id.desc())
        .offset((max(page, 1) - 1) * min(max(size, 1), 100))
        .limit(min(max(size, 1), 100))
    )).scalars().all()
    return list(rows), int(total)


# ── kb_chunk ────────────────────────────────────────────────────────────

async def replace_chunks(db: AsyncSession, entry_id: int,
                         chunks: list[dict]) -> int:
    """同事务「删旧插新」。chunks 形如 splitter 输出 + hash/model/dim 字段。"""
    await db.execute(delete(KbChunk).where(KbChunk.entry_id == entry_id))
    for c in chunks:
        db.add(KbChunk(
            id=c["id"], entry_id=entry_id, chunk_index=c["chunk_index"],
            heading_path=c.get("heading_path"), content=c["content"],
            content_hash=c["content_hash"], char_count=c["char_count"],
            embedding_model=c["embedding_model"], embedding_dim=c["embedding_dim"],
            status=1,
        ))
    return len(chunks)


async def delete_chunks(db: AsyncSession, entry_id: int) -> int:
    result = await db.execute(delete(KbChunk).where(KbChunk.entry_id == entry_id))
    return result.rowcount or 0


async def list_chunks_by_entry(db: AsyncSession, entry_id: int) -> list[KbChunk]:
    result = await db.execute(
        select(KbChunk).where(KbChunk.entry_id == entry_id)
        .order_by(KbChunk.chunk_index.asc())
    )
    return list(result.scalars().all())


async def list_active_chunks_for_keyword(db: AsyncSession, limit: int = 2000):
    """关键词降级检索的语料：生效条目的 chunk（id/entry_id/content）。
    上限护栏：小规模（≤10k chunk）内全量可接受，超限只取前 limit 条。"""
    result = await db.execute(
        select(KbChunk.id, KbChunk.entry_id, KbChunk.content)
        .where(KbChunk.status == 1)
        .limit(limit)
    )
    return [(r[0], r[1], r[2]) for r in result.all()]


async def all_chunk_ids(db: AsyncSession) -> set[str]:
    """对账脚本用：MySQL 侧全部 chunk id"""
    result = await db.execute(select(KbChunk.id))
    return {str(i) for i in result.scalars().all()}


async def count_active_chunks(db: AsyncSession) -> int:
    return int(await db.scalar(
        select(func.count()).select_from(KbChunk).where(KbChunk.status == 1)
    ) or 0)


# ── outbox：kb_index_task ───────────────────────────────────────────────

async def enqueue_task(db: AsyncSession, op: str, target_type: str,
                       target_id: str) -> KbIndexTask:
    """写入 outbox（与业务写同一事务提交——本函数不 commit，调用方统一提交）"""
    task = KbIndexTask(op=op, target_type=target_type, target_id=target_id,
                       status=0, retry_count=0, next_retry_at=now_ms())
    db.add(task)
    await db.flush()
    return task


async def pick_due_tasks(db: AsyncSession, limit: int,
                         lease_seconds: int = 600) -> list[KbIndexTask]:
    """领取到期任务：status=0 且到时 → 置 1，并把 ``next_retry_at`` 改写为租约到期时刻。

    为什么领取时要动 ``next_retry_at``：``status=1`` 只能表达「有人拿了」，表达不了
    「拿了多久」。进程在领取后、``complete_task`` 前崩溃（部署重启/OOM/异常退出），
    该任务就永久卡在 1 —— 知识条目从此「已录入但检索不到」，**不报错、不告警**。
    把租约写进``next_retry_at``后，超时的 status=1 行可被
    :func:`reclaim_stale_claims` 识别并放回 status=0。

    领取条件只认 status=0，因此回收行（已回到 0）会被正常再次领取，无需额外分支。
    """
    now = now_ms()
    lease_until = now + max(int(lease_seconds), 1) * 1000
    ids_result = await db.execute(
        select(KbIndexTask.id)
        .where(KbIndexTask.status == 0, KbIndexTask.next_retry_at <= now)
        .order_by(KbIndexTask.id.asc())
        .limit(limit)
    )
    ids = [int(i) for i in ids_result.scalars().all()]
    if not ids:
        return []
    await db.execute(
        update(KbIndexTask)
        .where(KbIndexTask.id.in_(ids), KbIndexTask.status == 0)
        .values(status=1, next_retry_at=lease_until)
    )
    await db.commit()
    # 只回传**本次真正领到**的行：多进程同时领取时，条件更新只会有一批生效，
    # 用（status=1, next_retry_at=租约值）近似区分「我领的」与「别人领的」。
    # 极端情况（两进程同一毫秒取到同一租约值）会重复返回同一批任务，
    # 但入库是确定性 ID 的 upsert，重复执行幂等，代价仅一次多余 Embedding。
    rows = (await db.execute(
        select(KbIndexTask).where(
            KbIndexTask.id.in_(ids),
            KbIndexTask.status == 1,
            KbIndexTask.next_retry_at == lease_until,
        )
    )).scalars().all()
    return list(rows)


async def reclaim_stale_claims(db: AsyncSession, lease_seconds: int = 600) -> int:
    """回收租约过期的「处理中」任务（status=1 → 0），返回回收条数。

    依据：领取时写入的 ``next_retry_at = 领取时刻 + 租约``；超过它仍是 1，
    说明持有者已不再推进（崩溃/被杀/卡死）。

    ``retry_count`` 不递增：崩溃是**环境故障**，不是任务自身失败。若把它算进
    重试次数，反复崩溃会让健康任务被置死（status=3），反而更难恢复。

    与 ``pick_due_tasks`` 的条件更新同一模式（``WHERE status=1``），多进程同时
    回收时只会有一批真正生效，重复回收幂等。
    """
    cutoff = now_ms() - max(int(lease_seconds), 1) * 1000
    result = await db.execute(
        update(KbIndexTask)
        .where(KbIndexTask.status == 1, KbIndexTask.next_retry_at < cutoff)
        .values(status=0, next_retry_at=now_ms())
    )
    reclaimed = int(result.rowcount or 0)
    await db.commit()
    if reclaimed:
        logger.warning(
            "outbox: 回收 %d 条租约过期的处理中任务（持有进程已退出/卡死，"
            "将重新入队；租约 %ds）", reclaimed, lease_seconds,
        )
    return reclaimed


async def complete_task(db: AsyncSession, task_id: int) -> None:
    await db.execute(
        update(KbIndexTask).where(KbIndexTask.id == task_id)
        .values(status=2, last_error=None)
    )
    await db.commit()


async def fail_task(db: AsyncSession, task_id: int, error: str, *,
                    max_retry: int) -> None:
    """失败退避：next_retry_at = now + 60s * 2^retry_count；耗尽置 3（不再领取）"""
    task = (await db.execute(
        select(KbIndexTask).where(KbIndexTask.id == task_id)
    )).scalar_one_or_none()
    if task is None:
        return
    count = (task.retry_count or 0) + 1
    if count >= max_retry:
        values = {"status": 3, "retry_count": count, "last_error": (error or "")[:500]}
    else:
        values = {
            "status": 0,
            "retry_count": count,
            "next_retry_at": now_ms() + 60_000 * (2 ** count),
            "last_error": (error or "")[:500],
        }
    await db.execute(
        update(KbIndexTask).where(KbIndexTask.id == task_id).values(**values)
    )
    await db.commit()


async def count_tasks_by_status(db: AsyncSession) -> dict:
    result = await db.execute(
        select(KbIndexTask.status, func.count())
        .group_by(KbIndexTask.status)
    )
    mapping = {int(s): int(c) for s, c in result.all()}
    return {
        "pending": mapping.get(0, 0),
        "processing": mapping.get(1, 0),
        "completed": mapping.get(2, 0),
        "failed": mapping.get(3, 0),
    }


async def count_distinct_entries(db: AsyncSession) -> int:
    return int(await db.scalar(
        select(func.count(distinct(KbChunk.entry_id)))
    ) or 0)
