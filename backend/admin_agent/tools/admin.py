"""管理助手只读/预览工具。

预览工具只创建 draft 任务与明细，不修改 users、不发信；真正的执行在确认后
由 ``services.admin_task`` 的 worker 完成。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from admin_agent.registry import admin_tool
from admin_agent.schemas import AdminFilters, AdminRunContext, AdminToolResult
from crud import admin_assistant as admin_crud
from models.user import User
from services import admin_task as task_service
from services.admin_targets import (
    build_conditions,
    mask_email,
    resolve_by_filters,
    resolve_by_ids,
)


class QueryUsersIn(BaseModel):
    filters: AdminFilters = Field(default_factory=AdminFilters)
    limit: int = Field(50, ge=1, le=50)


class PreviewIn(BaseModel):
    action: Literal["email_send", "user_ban", "user_unban"]
    filters: AdminFilters = Field(default_factory=AdminFilters)
    user_ids: list[int] = Field(default_factory=list, alias="userIds", max_length=2000)
    template_key: str | None = Field(None, alias="templateKey", max_length=64)
    template_vars: dict[str, str] = Field(default_factory=dict, alias="templateVars")
    ban_reason: str | None = Field(None, alias="banReason", max_length=200)
    duration_days: int | None = Field(None, alias="durationDays", ge=1, le=3650)
    force_duplicate: bool = Field(False, alias="forceDuplicate")
    matched_count: int | None = Field(None, alias="matchedCount", ge=0)

    model_config = {"populate_by_name": True, "extra": "forbid"}


class TaskGetIn(BaseModel):
    task_id: str | None = Field(None, alias="taskId", max_length=40)


class TaskListIn(BaseModel):
    page: int = Field(1, ge=1)
    size: int = Field(10, ge=1, le=50)
    status: str | None = Field(None, max_length=20)
    action: str | None = Field(None, max_length=20)


def _task_summary(task) -> dict:
    return {
        "taskId": task.task_id,
        "action": task.action,
        "status": task.status,
        "risk": task.risk_level,
        "targetCount": task.target_count,
        "successCount": task.success_count,
        "failedCount": task.failed_count,
        "skippedCount": task.skipped_count,
        "cancelledCount": task.cancelled_count,
        "createdAt": task.created_at.isoformat() if task.created_at else None,
        "finishedAt": task.finished_at.isoformat() if task.finished_at else None,
    }


@admin_tool(
    "admin.users.query",
    QueryUsersIn,
    permission="assistant.use",
)
async def query_users(ctx: AdminRunContext, args: QueryUsersIn) -> AdminToolResult:
    filters = args.filters.model_dump(by_alias=True, exclude_none=True)
    conditions = build_conditions(filters, "query")
    total = int(
        (
            await ctx.db.execute(select(func.count(User.id)).where(*conditions))
        ).scalar_one()
    )
    users = list(
        (
            await ctx.db.execute(
                select(User)
                .where(*conditions)
                .order_by(User.id.asc())
                .limit(args.limit)
            )
        ).scalars().all()
    )
    snapshots = await admin_crud.get_user_snapshots(ctx.db, [u.id for u in users])
    rows = []
    for user in users:
        membership = (snapshots.get(user.id) or {}).get("membership")
        rows.append(
            {
                "userId": user.id,
                "username": user.username,
                "nickname": user.nickname,
                "status": user.status,
                "role": user.role,
                "emailMasked": mask_email(user.email),
                "membershipTier": 1 if membership and membership.expires_at else 0,
                "membershipExpiresAt": (
                    membership.expires_at.isoformat()
                    if membership and membership.expires_at
                    else None
                ),
                "createdAt": user.created_at.isoformat() if user.created_at else None,
                "lastLoginAt": user.last_login_at.isoformat() if user.last_login_at else None,
            }
        )
    return AdminToolResult.success(
        {"total": total, "rows": rows, "returned": len(rows)}
    )


@admin_tool(
    "admin.users.preview",
    PreviewIn,
    permission="assistant.use",
    write=True,
    timeout_ms=10000,
)
async def preview_action(ctx: AdminRunContext, args: PreviewIn) -> AdminToolResult:
    filters = args.filters.model_dump(by_alias=True, exclude_none=True)
    if args.user_ids:
        resolution = await resolve_by_ids(ctx.db, args.user_ids)
    else:
        resolution = await resolve_by_filters(ctx.db, filters, args.action)
    if resolution.scan_limited:
        return AdminToolResult.failure(
            "TARGET_TOO_MANY",
            f"命中 {resolution.matched_count} 人，超过单次扫描上限，请收窄条件",
        )
    try:
        task = await task_service.create_preview(
            ctx.db,
            admin=ctx.admin,
            action=args.action,
            users=resolution.users,
            matched_count=args.matched_count or resolution.matched_count,
            filters=filters,
            target_mode="ids" if args.user_ids else "filter",
            template_key=args.template_key,
            template_vars=args.template_vars,
            ban_reason=args.ban_reason,
            duration_days=args.duration_days,
            force_duplicate=args.force_duplicate,
        )
    except task_service.AdminTaskError as exc:
        return AdminToolResult.failure(exc.code, exc.message)
    return AdminToolResult.success(
        {
            "taskId": task.task_id,
            "action": task.action,
            "risk": task.risk_level,
            "preview": task.preview_json,
            "requiresPassword": task_service.requires_password(task.risk_level),
        }
    )


@admin_tool(
    "admin.task.get",
    TaskGetIn,
    permission="assistant.task.read",
)
async def get_task(ctx: AdminRunContext, args: TaskGetIn) -> AdminToolResult:
    if args.task_id:
        task = await admin_crud.get_task(ctx.db, args.task_id)
        if task is None or task.admin_id != ctx.admin_id:
            return AdminToolResult.failure("NOT_FOUND", "任务不存在")
    else:
        rows, _ = await admin_crud.list_tasks(
            ctx.db, page=1, size=1, admin_id=ctx.admin_id
        )
        if not rows:
            return AdminToolResult.success({"task": None})
        task = rows[0]
    return AdminToolResult.success({"task": _task_summary(task)})


@admin_tool(
    "admin.task.list",
    TaskListIn,
    permission="assistant.task.read",
)
async def list_tasks(ctx: AdminRunContext, args: TaskListIn) -> AdminToolResult:
    rows, total = await admin_crud.list_tasks(
        ctx.db,
        page=args.page,
        size=args.size,
        status=args.status,
        action=args.action,
        admin_id=ctx.admin_id,
    )
    return AdminToolResult.success(
        {"items": [_task_summary(t) for t in rows], "total": total}
    )
