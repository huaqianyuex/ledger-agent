"""AI 会话 service — 会话 CRUD 与消息列表

AI 模块是**裸 JSON 契约**（不套 ``{code,message,data}`` 信封），本层直接返回
裸 dict / list，HTTP 状态码由路由决定（这六个用例全是 200，业务失败也是）。

口径（models/chat.py）：
- 四张 AI 表**没有 status 列**，会话软删用 ``deleted_at``（0=未删，>0=删除毫秒）；
- 主键是业务字符串 ID，时间列是 BIGINT 毫秒——出参不要转 ISO 字符串，前端按
  ``Date.now()`` 直接比对。
"""

from sqlalchemy.ext.asyncio import AsyncSession

from crud import ai as ai_crud
from schemas.ai import MessageOut, SessionListItem, SessionOut


async def create_session(db: AsyncSession, user_id: int, title: str | None) -> dict:
    """新建会话：空标题回落「新对话」，标题截 50 字（与 SessionCreateIn 上限一致）。"""
    normalized = (title or "").strip() or "新对话"
    session = await ai_crud.create_session(db, user_id, normalized[:50])
    return SessionOut.model_validate(session).model_dump(by_alias=True)


async def list_sessions(
    db: AsyncSession, user_id: int, *,
    keyword: str, sort: str, order: str, page: int, size: int,
) -> dict:
    """会话列表：返回 ``{items, total}``，**不是** PageResult 的 records/total/pages。

    preview 取末条消息并把 role 渲染成「你: 」/「AI: 」前缀，截 50 字。
    """
    rows, total = await ai_crud.list_sessions(
        db, user_id, keyword, sort, order, page, size
    )

    items = []
    for session, preview_content, preview_role, message_count in rows:
        preview = preview_content or ""
        prefix = "你: " if preview_role == "user" else "AI: "
        items.append(SessionListItem(
            id=session.id,
            title=session.title,
            preview=(prefix + preview)[:50],
            message_count=message_count,
            created_at=session.created_at,
            updated_at=session.updated_at,
        ).model_dump(by_alias=True))

    return {"items": items, "total": total}


async def batch_delete_sessions(
    db: AsyncSession, user_id: int, ids: list[str]
) -> dict:
    """批量软删：先去重，空列表或超 50 条拒绝（防一次误删整页数据）。"""
    unique = list(dict.fromkeys(ids))
    if not unique or len(unique) > 50:
        return {"error": "最多删除50条"}

    deleted = await ai_crud.batch_soft_delete_sessions(db, user_id, unique)
    return {"success": True, "deleted": deleted}


async def rename_session(
    db: AsyncSession, user_id: int, session_id: str, title: str
) -> dict:
    """重命名：``auto_title`` 置 0 锁定标题（AI 不再自动覆盖），由 crud 完成。"""
    session = await ai_crud.rename_session(db, session_id, user_id, title)
    if session is None:
        return {"error": "会话不存在"}
    return {
        "success": True,
        "session": SessionOut.model_validate(session).model_dump(by_alias=True),
    }


async def delete_session(db: AsyncSession, user_id: int, session_id: str) -> dict:
    """软删单个会话（``deleted_at=毫秒``），幂等：重复删返回 ``success=False``。"""
    ok = await ai_crud.soft_delete_session(db, session_id, user_id)
    return {"success": ok}


async def list_session_messages(
    db: AsyncSession, user_id: int, session_id: str
) -> list:
    """会话消息：返回**裸数组**，按 timestamp 升序。

    会话不存在 / 非本人 / 已删一律返回 ``[]``——不区分错误类型，避免探测他人会话 ID。
    """
    session = await ai_crud.get_user_session(db, session_id, user_id)
    if session is None:
        return []

    msgs = await ai_crud.list_messages(db, session_id)
    return [MessageOut.model_validate(m).model_dump(by_alias=True) for m in msgs]
