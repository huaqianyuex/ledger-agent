"""管理后台 service — 用户管理 / 账单管理 / 概览 / FAQ

从 routers/admin.py 搬出的业务判断与副作用：

- **禁用 / 删除用户的两道守卫**（不能动管理员、不能禁用自己）——这是「可逆但致命」
  的操作，守卫必须在同一处，新增入口时才不会漏；
- **FAQ 增删改后的 ``mark_stale``**——知识库变更必须通知检索层，否则新增的条目
  立即搜不到，且系统无法感知索引已过期；
- **faq 双写（P1，开关默认关）**——``_sync_faq_vector`` 额外维护一份向量库副本，
  只写不切读；失败不影响 FAQ 的 MySQL 写入，由 outbox 重试；
- 分页组包与 ``(Record, Category, username)`` 三元组包装。

鉴权（``Depends(get_current_admin)``）仍留在路由：那是 HTTP 层关注点。
"""

import logging
import re

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ai import faq_retriever
from crud import admin as admin_crud
from crud import user as user_crud
from models.chat import Faq
from schemas.admin import AdminRecordOut, AdminUserOut
from schemas.admin import FaqIn

logger = logging.getLogger(__name__)

# month 参数格式预检（yyyy-MM），与 services/record.py 同款
MONTH_RE = re.compile(r"^(19|20)\d{2}-(0[1-9]|1[0-2])$")


def _page_data(rows: list, total: int, page: int, size: int) -> dict:
    """组包分页结构（records/total/pages/current/size），前端分页器全量读取"""
    return {
        "records": rows,
        "total": total,
        "pages": (total + size - 1) // size,
        "current": page,
        "size": size,
    }


def _admin_record_out(record_obj, category, username: str | None) -> AdminRecordOut:
    """(Record, Category | None, username) 组包成 AdminRecordOut

    ORM 对象不能直接进响应（jsonable_encoder 处理不了 ``_sa_instance_state``）；
    categoryName/categoryType 来自 JOIN，分类被物理删除时为 null。
    """
    out = AdminRecordOut.model_validate(record_obj)
    if category is not None:
        out.category_name = category.name
        out.category_type = category.type
    out.username = username
    return out


# ── 用户管理 ────────────────────────────────────────────────────────────


async def list_users(
    db: AsyncSession, page: int, size: int, keyword: str | None
) -> dict:
    """用户分页：会员标识由 member_map 注入（只含生效中的，过期由 crud 惰性过滤）。"""
    res = await admin_crud.list_users(db, page=page, size=size, keyword=keyword)
    member_map = res.get("member_map", {})

    users = []
    for row in res["rows"]:
        out = AdminUserOut.model_validate(row)
        member = member_map.get(row.id)
        out.membership_tier = 1 if member else 0
        out.membership_expires_at = member.expires_at if member else None
        users.append(out)
    return _page_data(users, res["total"], page, size)


async def get_user_detail(db: AsyncSession, user_id: int) -> AdminUserOut:
    user_obj = await user_crud.get_user_by_id(db, user_id)
    if user_obj is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    return AdminUserOut.model_validate(user_obj)


async def update_user_status(
    db: AsyncSession, user_id: int, status: int, admin_id: int
) -> None:
    """启用/禁用用户。

    禁用（status=0）是**可逆但致命**的操作：管理员一旦被禁就再也进不了后台。
    两道保护与删除同口径：
    1. 目标是管理员（role=1）→ 400，避免误锁唯一管理员；
    2. 目标是自己 → 400，即便目标 role=0，靠 id 比对也能拦住「手滑禁用自己」。

    启用（status=1）不受限制：把被禁账号放回来是恢复动作，风险与收益相反。
    """
    user_obj = await user_crud.get_user_by_id(db, user_id)
    if user_obj is None:
        raise HTTPException(status_code=404, detail="用户不存在")

    if status == 0:
        if user_obj.role == 1:
            raise HTTPException(
                status_code=400, detail="不能禁用管理员账户（与删除同口径）"
            )
        # 与上一条并列而非替代：目标已被降级为 role=0 时这条仍能拦住「禁用自己」
        if user_id == admin_id:
            raise HTTPException(status_code=400, detail="不能禁用自己的账号")

    await admin_crud.update_user_status(db, user_id, status)

    # 与封禁记录保持一致：从用户列表手动启用时，关闭仍标记为生效的封禁记录。
    # best-effort：新表未迁移/测试替身环境下不能让启用管理员失败。
    if status == 1:
        from datetime import datetime

        from crud import admin_assistant as admin_assistant_crud

        try:
            await admin_assistant_crud.close_active_bans(
                db, user_id, status=2, lifted_at=datetime.now(), lifted_by=admin_id
            )
            await db.commit()
        except Exception:
            logger.warning("close active bans failed user=%s", user_id, exc_info=True)


async def delete_user(db: AsyncSession, user_id: int) -> None:
    """删除用户：管理员账户拒绝，其余级联清理账单/分类/AI 数据（单事务）。"""
    user_obj = await user_crud.get_user_by_id(db, user_id)
    if user_obj is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if user_obj.role == 1:
        raise HTTPException(status_code=400, detail="不能删除管理员账户")
    await admin_crud.delete_user_cascade(db, user_id)


async def batch_delete_users(db: AsyncSession, ids: list[int]) -> None:
    """批量删除（不存在的 ID 跳过；命中管理员 400 并整体回滚）。"""
    await admin_crud.batch_delete_users(db, ids)


# ── 账单管理 ────────────────────────────────────────────────────────────


async def list_records(
    db: AsyncSession, *, page: int, size: int,
    type_: int | None, month: str | None, user_id: int | None,
) -> dict:
    """全站账单分页（type 过滤在 SQL 层完成，total 正确）。"""
    if month is not None and not MONTH_RE.match(month):
        raise HTTPException(status_code=422, detail="month 格式应为 yyyy-MM，如 2026-06")

    res = await admin_crud.get_all_records(
        db, page=page, size=size, type_=type_, month=month, user_id=user_id,
    )
    return _page_data(
        [_admin_record_out(r, c, username) for r, c, username in res["rows"]],
        res["total"], page, size,
    )


async def batch_delete_records(db: AsyncSession, ids: list[int]) -> None:
    """批量删除账单（未命中的 id 静默忽略）。"""
    await admin_crud.batch_delete_records(db, ids)


# ── 概览 ────────────────────────────────────────────────────────────────


async def overview(db: AsyncSession) -> dict:
    """管理后台首页统计卡片（用户数/账单数/分类数/全站收支）"""
    return await admin_crud.get_overview(db)


# ── FAQ ─────────────────────────────────────────────────────────────────


async def list_faq(db: AsyncSession) -> list:
    """FAQ 全量列表（知识库条目少，不分页）。"""
    return await admin_crud.list_faq(db)


async def _sync_faq_vector(db: AsyncSession, faq_id: int, op: str) -> None:
    """faq 双写新向量后端（P1，方案 §10.2 D3）：入队 + 尽力立即同步。

    ``RAG_FAQ_DUAL_WRITE_ENABLED`` 关闭时零成本（默认关闭）。开启后：
    - 只增向量，不切读——检索仍走 ``faq_retriever`` 内存索引，直到「切读」上线；
    - 任何失败都不影响 FAQ 的 MySQL 写入（向量是派生索引），
      任务留在 outbox 由 ``tasks/rag_sync.py`` 退避重试。
    """
    from config.settings import RAG_FAQ_DUAL_WRITE_ENABLED

    if not RAG_FAQ_DUAL_WRITE_ENABLED:
        return
    try:
        from crud import kb as kb_crud

        await kb_crud.enqueue_task(db, op, "faq", str(faq_id))
        await db.commit()
        from rag.ingest import process_due_tasks

        await process_due_tasks(db, limit=5)
    except Exception:
        logger.exception("faq dual-write failed faq_id=%s op=%s（outbox 会重试）",
                         faq_id, op)
        # 入队/同步在 FAQ 主事务提交之后：失败时回滚本次副作用的残留语句，
        # 否则会话停在「需回滚」状态，请求收尾 commit 会抛 PendingRollbackError
        try:
            await db.rollback()
        except Exception:   # pragma: no cover - 连接已断时回滚也会失败
            pass


async def create_faq(db: AsyncSession, body: FaqIn) -> Faq:
    """新增 FAQ：写库 + commit + 标记索引过期。

    ``mark_stale`` 不能省：此前 CRUD 不通知检索层，管理员新增一条 FAQ 后
    ``/faq/search`` 立即搜不到，且系统无法感知自己已过期。标记后检索返回
    ``mode="stale"``，提示去重建索引，而不是让人以为「知识库里没有这条」。
    """
    if not (body.question and body.answer and body.category):
        raise HTTPException(status_code=422, detail="question/answer/category 均必填")

    faq = await admin_crud.create_faq(
        db, Faq(question=body.question, answer=body.answer, category=body.category)
    )
    await db.commit()
    await faq_retriever.mark_stale("faq_created")
    await _sync_faq_vector(db, faq.id, "upsert")
    return faq


async def update_faq(db: AsyncSession, faq_id: int, body: FaqIn) -> Faq:
    """修改 FAQ（仅更新传入字段）+ 标记索引过期。"""
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(status_code=422, detail="缺少修改内容")

    faq = await admin_crud.update_faq(db, faq_id, **fields)
    if faq is None:
        raise HTTPException(status_code=404, detail="FAQ 不存在")
    await db.commit()
    await faq_retriever.mark_stale("faq_updated")
    await _sync_faq_vector(db, faq.id, "upsert")
    return faq


async def delete_faq(db: AsyncSession, faq_id: int) -> None:
    """删除 FAQ（物理删除）+ 标记索引过期 + 双写删除向量。"""
    if not await admin_crud.delete_faq(db, faq_id):
        raise HTTPException(status_code=404, detail="FAQ 不存在")
    await db.commit()
    await faq_retriever.mark_stale("faq_deleted")
    await _sync_faq_vector(db, faq_id, "delete")
