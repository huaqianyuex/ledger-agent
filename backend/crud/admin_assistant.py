"""管理助手数据访问层 —— 任务 / 明细 / 审计 / 模板 / 封禁 / 上传批次。

约定：
- 所有写操作显式 ``commit``，与项目现有 crud 风格一致；
- 任务领取/状态迁移使用**条件 UPDATE**，保证单 worker 与并发请求下只有一个执行者；
- 邮箱明文不落在任务/明细表，只有 ``recipient_masked/hash``。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import ADMIN_ASSISTANT_RETRY_MAX
from crud.ai import new_id
from models.admin_assistant import (
    AdminEmailTemplate,
    AdminOperationLog,
    AdminTask,
    AdminTaskItem,
    AdminUploadBatch,
    UserBan,
)
from models.membership import UserMembership
from models.user import User


def new_task_id() -> str:
    return new_id("at")


def new_upload_id() -> str:
    return new_id("up")


# ── 任务 ────────────────────────────────────────────────────────────────


async def create_task(
    db: AsyncSession,
    *,
    admin: User,
    action: str,
    params: dict[str, Any],
    status: str = "draft",
    content_snapshot: str | None = None,
) -> AdminTask:
    task = AdminTask(
        task_id=new_task_id(),
        admin_id=admin.id,
        admin_username=admin.username,
        action=action,
        status=status,
        params_json=params,
        content_snapshot=content_snapshot,
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return task


async def get_task(db: AsyncSession, task_id: str) -> AdminTask | None:
    return (
        await db.execute(select(AdminTask).where(AdminTask.task_id == task_id))
    ).scalar_one_or_none()


async def update_task(db: AsyncSession, task_id: str, **values: Any) -> None:
    await db.execute(
        update(AdminTask).where(AdminTask.task_id == task_id).values(**values)
    )
    await db.commit()


async def list_tasks(
    db: AsyncSession,
    *,
    page: int = 1,
    size: int = 20,
    status: str | None = None,
    action: str | None = None,
    admin_id: int | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> tuple[list[AdminTask], int]:
    conditions = []
    if status:
        conditions.append(AdminTask.status == status)
    if action:
        conditions.append(AdminTask.action == action)
    if admin_id:
        conditions.append(AdminTask.admin_id == admin_id)
    if date_from:
        conditions.append(AdminTask.created_at >= date_from)
    if date_to:
        conditions.append(AdminTask.created_at <= date_to)
    total = (
        await db.execute(select(func.count(AdminTask.id)).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(AdminTask)
            .where(*conditions)
            .order_by(AdminTask.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
    ).scalars().all()
    return list(rows), int(total)


async def claim_task(db: AsyncSession, now: datetime, lease_until: datetime) -> AdminTask | None:
    """原子领取一个 queued 任务。返回 None 表示没有可执行任务。"""
    candidate = (
        await db.execute(
            select(AdminTask.task_id)
            .where(
                AdminTask.status == "queued",
                (AdminTask.next_retry_at.is_(None)) | (AdminTask.next_retry_at <= now),
            )
            .order_by(AdminTask.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if candidate is None:
        return None

    result = await db.execute(
        update(AdminTask)
        .where(AdminTask.task_id == candidate, AdminTask.status == "queued")
        .values(
            status="running",
            lease_expires_at=lease_until,
            started_at=func.coalesce(AdminTask.started_at, now),
            next_retry_at=None,
        )
    )
    await db.commit()
    if result.rowcount != 1:
        return None
    return await get_task(db, candidate)


async def reclaim_stale_tasks(
    db: AsyncSession, now: datetime, max_attempt: int = ADMIN_ASSISTANT_RETRY_MAX
) -> int:
    """回收租约过期的 running 任务：attempt+1；超过上限置 failed。"""
    stale = (
        await db.execute(
            select(AdminTask.task_id, AdminTask.attempt).where(
                AdminTask.status == "running",
                AdminTask.lease_expires_at.is_not(None),
                AdminTask.lease_expires_at < now,
            )
        )
    ).all()
    recovered = 0
    for task_id, attempt in stale:
        if (attempt or 0) >= max_attempt:
            await update_task(
                db,
                task_id,
                status="failed",
                error_code="LEASE_LOST",
                error_message="任务执行多次中断，已停止",
                finished_at=now,
                lease_expires_at=None,
            )
        else:
            await update_task(
                db,
                task_id,
                status="queued",
                attempt=(attempt or 0) + 1,
                lease_expires_at=None,
                started_at=None,
            )
            recovered += 1
    return recovered


async def count_running_tasks(db: AsyncSession, admin_id: int | None = None) -> int:
    conditions = [AdminTask.status.in_(("running", "queued", "cancel_requested"))]
    if admin_id is not None:
        conditions.append(AdminTask.admin_id == admin_id)
    return int(
        (
            await db.execute(select(func.count(AdminTask.id)).where(*conditions))
        ).scalar_one()
    )


async def count_tasks_created_since(
    db: AsyncSession, admin_id: int, since: datetime
) -> int:
    return int(
        (
            await db.execute(
                select(func.count(AdminTask.id)).where(
                    AdminTask.admin_id == admin_id,
                    AdminTask.created_at >= since,
                )
            )
        ).scalar_one()
    )


# ── 明细 ────────────────────────────────────────────────────────────────


async def add_items(db: AsyncSession, task_id: str, items: list[dict[str, Any]]) -> None:
    for chunk_start in range(0, len(items), 200):
        chunk = items[chunk_start: chunk_start + 200]
        db.add_all(
            [
                AdminTaskItem(
                    task_id=task_id,
                    user_id=item["user_id"],
                    username_snapshot=item.get("username"),
                    recipient_masked=item.get("recipient_masked"),
                    recipient_hash=item.get("recipient_hash"),
                    dedup_key=item.get("dedup_key"),
                    status=item.get("status", "pending"),
                    error_code=item.get("error_code"),
                    error_message=item.get("error_message"),
                )
                for item in chunk
            ]
        )
    await db.commit()


async def list_items(
    db: AsyncSession,
    task_id: str,
    *,
    page: int = 1,
    size: int = 50,
    status: str | None = None,
) -> tuple[list[AdminTaskItem], int]:
    conditions = [AdminTaskItem.task_id == task_id]
    if status:
        conditions.append(AdminTaskItem.status == status)
    total = (
        await db.execute(select(func.count(AdminTaskItem.id)).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(AdminTaskItem)
            .where(*conditions)
            .order_by(AdminTaskItem.id.asc())
            .offset((page - 1) * size)
            .limit(size)
        )
    ).scalars().all()
    return list(rows), int(total)


async def get_items_by_ids(
    db: AsyncSession, task_id: str, item_ids: list[int]
) -> list[AdminTaskItem]:
    if not item_ids:
        return []
    return list(
        (
            await db.execute(
                select(AdminTaskItem).where(
                    AdminTaskItem.task_id == task_id,
                    AdminTaskItem.id.in_(item_ids),
                )
            )
        ).scalars().all()
    )


async def get_pending_items(
    db: AsyncSession, task_id: str, limit: int
) -> list[AdminTaskItem]:
    return list(
        (
            await db.execute(
                select(AdminTaskItem)
                .where(AdminTaskItem.task_id == task_id, AdminTaskItem.status == "pending")
                .order_by(AdminTaskItem.id.asc())
                .limit(limit)
            )
        ).scalars().all()
    )


async def update_item(
    db: AsyncSession,
    item_id: int,
    *,
    status: str,
    error_code: str | None = None,
    error_message: str | None = None,
    result: dict[str, Any] | None = None,
    recipient_masked: str | None = None,
    recipient_hash: str | None = None,
    processed_at: datetime | None = None,
    increment_attempt: bool = False,
) -> None:
    values: dict[str, Any] = {
        "status": status,
        "error_code": error_code,
        "error_message": (error_message or None) and str(error_message)[:500],
        "result_json": result,
        "processed_at": processed_at,
    }
    if recipient_masked is not None:
        values["recipient_masked"] = recipient_masked
    if recipient_hash is not None:
        values["recipient_hash"] = recipient_hash
    if increment_attempt:
        values["attempts"] = AdminTaskItem.attempts + 1
    await db.execute(
        update(AdminTaskItem).where(AdminTaskItem.id == item_id).values(**values)
    )
    await db.commit()


async def reset_failed_items(
    db: AsyncSession, task_id: str, max_attempt: int = ADMIN_ASSISTANT_RETRY_MAX
) -> int:
    """把可重试失败项放回 pending；返回重置数量。"""
    result = await db.execute(
        update(AdminTaskItem)
        .where(
            AdminTaskItem.task_id == task_id,
            AdminTaskItem.status == "failed",
            AdminTaskItem.attempts < max_attempt,
            AdminTaskItem.error_code.notin_(
                ("USER_NOT_FOUND", "USER_IS_ADMIN", "SELF_TARGET", "NO_EMAIL",
                 "INVALID_EMAIL", "TEMPLATE_ERROR", "WORKER_INTERRUPTED")
            ),
        )
        .values(status="pending", error_code=None, error_message=None, processed_at=None)
    )
    await db.commit()
    return int(result.rowcount or 0)


async def cancel_pending_items(db: AsyncSession, task_id: str) -> int:
    result = await db.execute(
        update(AdminTaskItem)
        .where(AdminTaskItem.task_id == task_id, AdminTaskItem.status == "pending")
        .values(status="cancelled", processed_at=datetime.now())
    )
    await db.commit()
    return int(result.rowcount or 0)


async def item_counts(db: AsyncSession, task_id: str) -> dict[str, int]:
    rows = (
        await db.execute(
            select(AdminTaskItem.status, func.count(AdminTaskItem.id))
            .where(AdminTaskItem.task_id == task_id)
            .group_by(AdminTaskItem.status)
        )
    ).all()
    return {status: int(count) for status, count in rows}


async def recount_task(db: AsyncSession, task_id: str) -> dict[str, int]:
    counts = await item_counts(db, task_id)
    total = sum(counts.values())
    values = {
        "target_count": total,
        "success_count": counts.get("success", 0),
        "failed_count": counts.get("failed", 0),
        "skipped_count": counts.get("skipped", 0),
        "cancelled_count": counts.get("cancelled", 0),
    }
    await update_task(db, task_id, **values)
    return counts


async def count_success_email_items_since(db: AsyncSession, since: datetime) -> int:
    """全站当日已成功发信数（dry-run 也计入，防止演示模式绕过限额）。"""
    return int(
        (
            await db.execute(
                select(func.count(AdminTaskItem.id))
                .join(AdminTask, AdminTask.task_id == AdminTaskItem.task_id)
                .where(
                    AdminTask.action == "email_send",
                    AdminTaskItem.status == "success",
                    AdminTaskItem.processed_at.is_not(None),
                    AdminTaskItem.processed_at >= since,
                )
            )
        ).scalar_one()
    )


async def count_recipient_email_since(
    db: AsyncSession, user_id: int, since: datetime, template_key: str
) -> int:
    return int(
        (
            await db.execute(
                select(func.count(AdminTaskItem.id))
                .join(AdminTask, AdminTask.task_id == AdminTaskItem.task_id)
                .where(
                    AdminTask.action == "email_send",
                    AdminTaskItem.user_id == user_id,
                    AdminTaskItem.status == "success",
                    AdminTaskItem.processed_at.is_not(None),
                    AdminTaskItem.processed_at >= since,
                    AdminTaskItem.dedup_key.like(f"email:{user_id}:{template_key}:%"),
                )
            )
        ).scalar_one()
    )


async def existing_dedup_keys(db: AsyncSession, keys: list[str]) -> dict[str, str]:
    """返回 dedup_key → 明细状态；用于区分“今天已成功发送”和“上次失败可重发”。"""
    if not keys:
        return {}
    rows = (
        await db.execute(
            select(AdminTaskItem.dedup_key, AdminTaskItem.status).where(
                AdminTaskItem.dedup_key.in_(keys)
            )
        )
    ).all()
    return {key: status for key, status in rows if key}


# ── 审计日志 ────────────────────────────────────────────────────────────


async def add_log(
    db: AsyncSession,
    *,
    action: str,
    phase: str,
    task_id: str | None = None,
    admin: User | None = None,
    admin_id: int | None = None,
    admin_username: str | None = None,
    target_count: int = 0,
    success_count: int = 0,
    failed_count: int = 0,
    skipped_count: int = 0,
    detail: dict[str, Any] | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
) -> AdminOperationLog:
    log = AdminOperationLog(
        task_id=task_id,
        admin_id=admin.id if admin is not None else admin_id,
        admin_username=admin.username if admin is not None else admin_username,
        action=action,
        phase=phase,
        target_count=target_count,
        success_count=success_count,
        failed_count=failed_count,
        skipped_count=skipped_count,
        detail_json=detail,
        ip=ip,
        user_agent=(user_agent or None) and str(user_agent)[:255],
        request_id=request_id,
    )
    db.add(log)
    await db.commit()
    await db.refresh(log)
    return log


async def list_logs(
    db: AsyncSession,
    *,
    page: int = 1,
    size: int = 20,
    task_id: str | None = None,
    admin_id: int | None = None,
    action: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> tuple[list[AdminOperationLog], int]:
    conditions = []
    if task_id:
        conditions.append(AdminOperationLog.task_id == task_id)
    if admin_id:
        conditions.append(AdminOperationLog.admin_id == admin_id)
    if action:
        conditions.append(AdminOperationLog.action == action)
    if date_from:
        conditions.append(AdminOperationLog.created_at >= date_from)
    if date_to:
        conditions.append(AdminOperationLog.created_at <= date_to)
    total = (
        await db.execute(select(func.count(AdminOperationLog.id)).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(AdminOperationLog)
            .where(*conditions)
            .order_by(AdminOperationLog.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
    ).scalars().all()
    return list(rows), int(total)


async def get_log(db: AsyncSession, log_id: int) -> AdminOperationLog | None:
    return (
        await db.execute(select(AdminOperationLog).where(AdminOperationLog.id == log_id))
    ).scalar_one_or_none()


# ── 邮件模板 ────────────────────────────────────────────────────────────


async def list_templates(db: AsyncSession, include_disabled: bool = True) -> list[AdminEmailTemplate]:
    conditions = [] if include_disabled else [AdminEmailTemplate.status == 1]
    return list(
        (
            await db.execute(
                select(AdminEmailTemplate)
                .where(*conditions)
                .order_by(AdminEmailTemplate.id.asc())
            )
        ).scalars().all()
    )


async def get_template(db: AsyncSession, template_id: int) -> AdminEmailTemplate | None:
    return (
        await db.execute(
            select(AdminEmailTemplate).where(AdminEmailTemplate.id == template_id)
        )
    ).scalar_one_or_none()


async def get_template_by_key(db: AsyncSession, key: str) -> AdminEmailTemplate | None:
    return (
        await db.execute(
            select(AdminEmailTemplate).where(AdminEmailTemplate.template_key == key)
        )
    ).scalar_one_or_none()


async def create_template(db: AsyncSession, admin_id: int, **values: Any) -> AdminEmailTemplate:
    tpl = AdminEmailTemplate(created_by=admin_id, updated_by=admin_id, **values)
    db.add(tpl)
    await db.commit()
    await db.refresh(tpl)
    return tpl


async def update_template(
    db: AsyncSession, template_id: int, admin_id: int, **values: Any
) -> AdminEmailTemplate | None:
    tpl = await get_template(db, template_id)
    if tpl is None:
        return None
    for key, value in values.items():
        setattr(tpl, key, value)
    tpl.updated_by = admin_id
    tpl.version = (tpl.version or 1) + 1
    await db.commit()
    await db.refresh(tpl)
    return tpl


async def delete_template(db: AsyncSession, template_id: int) -> bool:
    result = await db.execute(
        delete(AdminEmailTemplate).where(AdminEmailTemplate.id == template_id)
    )
    await db.commit()
    return bool(result.rowcount)


# ── 上传批次 ────────────────────────────────────────────────────────────


async def create_upload_batch(
    db: AsyncSession,
    *,
    admin_id: int,
    payload: dict[str, Any],
    expires_at: datetime,
) -> AdminUploadBatch:
    batch = AdminUploadBatch(
        id=new_upload_id(), admin_id=admin_id, payload_json=payload, expires_at=expires_at
    )
    db.add(batch)
    await db.commit()
    await db.refresh(batch)
    return batch


async def get_upload_batch(db: AsyncSession, batch_id: str) -> AdminUploadBatch | None:
    return (
        await db.execute(
            select(AdminUploadBatch).where(AdminUploadBatch.id == batch_id)
        )
    ).scalar_one_or_none()


async def delete_upload_batch(db: AsyncSession, batch_id: str) -> None:
    await db.execute(delete(AdminUploadBatch).where(AdminUploadBatch.id == batch_id))
    await db.commit()


# ── 封禁记录 ────────────────────────────────────────────────────────────


async def get_active_ban(db: AsyncSession, user_id: int) -> UserBan | None:
    return (
        await db.execute(
            select(UserBan)
            .where(UserBan.user_id == user_id, UserBan.status == 1)
            .order_by(UserBan.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def close_active_bans(
    db: AsyncSession,
    user_id: int,
    *,
    status: int,
    lifted_at: datetime,
    lifted_by: int | None = None,
) -> int:
    result = await db.execute(
        update(UserBan)
        .where(UserBan.user_id == user_id, UserBan.status == 1)
        .values(status=status, lifted_at=lifted_at, lifted_by=lifted_by)
    )
    return int(result.rowcount or 0)


async def create_ban(
    db: AsyncSession,
    *,
    user_id: int,
    task_id: str | None,
    reason: str | None,
    expires_at: datetime | None,
    created_by: int | None,
) -> UserBan:
    ban = UserBan(
        user_id=user_id,
        task_id=task_id,
        reason=(reason or None) and str(reason)[:200],
        expires_at=expires_at,
        status=1,
        created_by=created_by,
    )
    db.add(ban)
    return ban


async def list_due_bans(
    db: AsyncSession, now: datetime, limit: int = 100
) -> list[UserBan]:
    return list(
        (
            await db.execute(
                select(UserBan)
                .where(
                    UserBan.status == 1,
                    UserBan.expires_at.is_not(None),
                    UserBan.expires_at <= now,
                )
                .order_by(UserBan.expires_at.asc())
                .limit(limit)
            )
        ).scalars().all()
    )


# ── 用户快照（预览/执行共用） ──────────────────────────────────────────


async def get_user_snapshots(
    db: AsyncSession, user_ids: list[int]
) -> dict[int, dict[str, Any]]:
    if not user_ids:
        return {}
    rows = (
        await db.execute(
            select(User, UserMembership)
            .outerjoin(UserMembership, UserMembership.user_id == User.id)
            .where(User.id.in_(user_ids))
        )
    ).all()
    out: dict[int, dict[str, Any]] = {}
    for user, membership in rows:
        out[user.id] = {"user": user, "membership": membership}
    return out
