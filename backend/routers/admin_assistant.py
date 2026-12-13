"""管理助手 HTTP/SSE 路由 —— /api/admin/assistant

全部端点只允许 ``role=1`` 管理员；工具级权限在 service 层二次校验。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from admin_agent.schemas import AdminFilters
from config.db_config import AsyncSessionLocal, get_db
from config.settings import (
    ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS,
    ADMIN_ASSISTANT_ENABLED,
)
from crud import admin_assistant as admin_crud
from crud import user as user_crud
from models.user import User
from schemas.admin_assistant import (
    AdminAssistantRunIn,
    AdminConfirmIn,
    AdminPermissionOut,
    AuditListOut,
    AuditOut,
    PermissionMeOut,
    PermissionUpdateIn,
    TargetParseOut,
    TaskItemListOut,
    TaskItemOut,
    TaskListOut,
    TaskOut,
    TemplateIn,
    TemplateOut,
    TemplatePreviewIn,
    TemplatePreviewOut,
)
from services import admin_assistant as assistant_service
from services import admin_email
from services import admin_permissions
from services import admin_task as task_service
from services.admin_targets import (
    mask_email,
    parse_upload_bytes,
    resolve_by_usernames,
)
from utils.auth import get_current_admin
from utils.response import success_response

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/assistant", tags=["admin-assistant"])

MAX_UPLOAD_BYTES = 1024 * 1024
MAX_UPLOAD_ROWS = 2000


def _fail(code: str, message: str, status: int = 400) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"code": code, "message": message, "data": {"code": code}},
    )


async def _admin(db: AsyncSession, admin_id: int) -> User:
    user = await user_crud.get_user_by_id(db, admin_id)
    if user is None or user.role != 1:
        raise HTTPException(status_code=403, detail="无管理员权限")
    return user


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _task_out(task) -> TaskOut:
    return TaskOut(
        taskId=task.task_id,
        adminId=task.admin_id,
        adminUsername=task.admin_username,
        action=task.action,
        status=task.status,
        riskLevel=task.risk_level,
        targetCount=task.target_count,
        successCount=task.success_count,
        failedCount=task.failed_count,
        skippedCount=task.skipped_count,
        cancelledCount=task.cancelled_count,
        preview=task.preview_json,
        params=task.params_json,
        errorCode=task.error_code,
        errorMessage=task.error_message,
        retryOfTaskId=task.retry_of_task_id,
        createdAt=task.created_at,
        confirmedAt=task.confirmed_at,
        startedAt=task.started_at,
        finishedAt=task.finished_at,
    )


def _item_out(item) -> TaskItemOut:
    return TaskItemOut(
        id=item.id,
        userId=item.user_id,
        username=item.username_snapshot,
        recipientMasked=item.recipient_masked,
        status=item.status,
        attempts=item.attempts,
        errorCode=item.error_code,
        errorMessage=item.error_message,
        result=item.result_json,
        updatedAt=item.updated_at,
    )


def _template_out(tpl) -> TemplateOut:
    return TemplateOut(
        id=tpl.id,
        templateKey=tpl.template_key,
        name=tpl.name,
        subject=tpl.subject,
        body=tpl.body,
        variables=list(tpl.variables_json or []),
        isSystem=bool(tpl.is_system),
        status=tpl.status,
        version=tpl.version,
        updatedAt=tpl.updated_at,
    )


def _audit_out(log) -> AuditOut:
    return AuditOut(
        id=log.id,
        taskId=log.task_id,
        adminId=log.admin_id,
        adminUsername=log.admin_username,
        action=log.action,
        phase=log.phase,
        targetCount=log.target_count,
        successCount=log.success_count,
        failedCount=log.failed_count,
        skippedCount=log.skipped_count,
        detail=log.detail_json,
        ip=log.ip,
        createdAt=log.created_at,
    )


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


# ── 对话 ────────────────────────────────────────────────────────────────


@router.post("/run", summary="管理助手对话入口（SSE）")
async def run(
    body: AdminAssistantRunIn,
    request: Request,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    if not ADMIN_ASSISTANT_ENABLED:
        return _fail("SERVICE_DISABLED", "管理助手未启用", 503)
    admin = await _admin(db, admin_id)
    ip = request.client.host if request.client else None

    async def event_gen():
        try:
            async with AsyncSessionLocal() as gen_db:
                async for event in assistant_service.run_admin_agent(
                    gen_db, admin, body,
                    ip=ip,
                    user_agent=request.headers.get("user-agent"),
                    request_id=request.headers.get("x-request-id"),
                ):
                    yield _sse(event)
        except Exception:
            logger.exception("admin assistant run failed admin=%s", admin.id)
            yield _sse({"type": "error", "code": "INTERNAL", "message": "管理助手暂不可用"})

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/confirm", summary="确认预览/取消/重试")
async def confirm(
    body: AdminConfirmIn,
    request: Request,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    try:
        task, replayed = await task_service.confirm_task(
            db,
            admin=admin,
            token=body.token,
            password=body.password,
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            request_id=request.headers.get("x-request-id"),
        )
    except task_service.AdminTaskError as exc:
        return _fail(exc.code, exc.message, exc.status_code)
    return success_response(
        message="已确认",
        data={
            "taskId": task.task_id,
            "status": task.status,
            "replayed": replayed,
            "risk": task.risk_level,
        },
    )


# ── 任务 ────────────────────────────────────────────────────────────────


@router.get("/tasks", summary="任务列表")
async def list_tasks(
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    status: str | None = Query(None),
    action: str | None = Query(None),
    adminId: int | None = Query(None, alias="adminId"),
    dateFrom: str | None = Query(None, alias="dateFrom"),
    dateTo: str | None = Query(None, alias="dateTo"),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.task.read"])
    rows, total = await admin_crud.list_tasks(
        db, page=page, size=size, status=status, action=action,
        admin_id=adminId, date_from=_dt(dateFrom), date_to=_dt(dateTo),
    )
    return success_response(
        message="获取成功",
        data=TaskListOut(items=[_task_out(t) for t in rows], total=total).model_dump(by_alias=True),
    )


@router.get("/tasks/{task_id}", summary="任务详情")
async def get_task(
    task_id: str,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.task.read"])
    task = await admin_crud.get_task(db, task_id)
    if task is None or (task.admin_id != admin.id and "assistant.audit.read" not in await admin_permissions.get_permissions(db, admin.id)):
        return _fail("TASK_NOT_FOUND", "任务不存在", 404)
    return success_response(message="获取成功", data=_task_out(task).model_dump(by_alias=True))


@router.get("/tasks/{task_id}/items", summary="任务逐项结果")
async def list_task_items(
    task_id: str,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    status: str | None = Query(None),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.task.read"])
    task = await admin_crud.get_task(db, task_id)
    if task is None or task.admin_id != admin.id:
        return _fail("TASK_NOT_FOUND", "任务不存在", 404)
    rows, total = await admin_crud.list_items(db, task_id, page=page, size=size, status=status)
    return success_response(
        message="获取成功",
        data=TaskItemListOut(items=[_item_out(i) for i in rows], total=total).model_dump(by_alias=True),
    )


@router.get("/tasks/{task_id}/events", summary="任务进度 SSE")
async def task_events(
    task_id: str,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.task.read"])
    task = await admin_crud.get_task(db, task_id)
    if task is None or task.admin_id != admin.id:
        return _fail("TASK_NOT_FOUND", "任务不存在", 404)

    async def event_gen():
        terminal = {"succeeded", "partial", "failed", "cancelled", "expired"}
        for _ in range(600):
            async with AsyncSessionLocal() as gen_db:
                current = await admin_crud.get_task(gen_db, task_id)
            if current is None:
                yield _sse({"type": "error", "code": "TASK_NOT_FOUND", "message": "任务不存在"})
                return
            yield _sse(
                {
                    "type": "progress",
                    "taskId": current.task_id,
                    "status": current.status,
                    "targetCount": current.target_count,
                    "successCount": current.success_count,
                    "failedCount": current.failed_count,
                    "skippedCount": current.skipped_count,
                    "cancelledCount": current.cancelled_count,
                }
            )
            if current.status in terminal:
                yield _sse({"type": "done", "taskId": current.task_id, "status": current.status})
                return
            await asyncio.sleep(1)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/tasks/{task_id}/cancel", summary="取消任务")
async def cancel_task(
    task_id: str,
    request: Request,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.task.cancel"])
    task = await admin_crud.get_task(db, task_id)
    if task is None or task.admin_id != admin.id:
        return _fail("TASK_NOT_FOUND", "任务不存在", 404)
    try:
        task = await task_service.cancel_task(
            db, task, admin=admin,
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            request_id=request.headers.get("x-request-id"),
        )
    except task_service.AdminTaskError as exc:
        return _fail(exc.code, exc.message, exc.status_code)
    return success_response(message="已取消", data=_task_out(task).model_dump(by_alias=True))


@router.post("/tasks/{task_id}/retry", summary="重试失败项")
async def retry_task(
    task_id: str,
    request: Request,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.task.retry"])
    task = await admin_crud.get_task(db, task_id)
    if task is None or task.admin_id != admin.id:
        return _fail("TASK_NOT_FOUND", "任务不存在", 404)
    try:
        task = await task_service.retry_task(
            db, task, admin=admin,
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            request_id=request.headers.get("x-request-id"),
        )
    except task_service.AdminTaskError as exc:
        return _fail(exc.code, exc.message, exc.status_code)
    return success_response(message="已重试", data=_task_out(task).model_dump(by_alias=True))


@router.post("/tasks/{task_id}/compensate", summary="补偿解封")
async def compensate_task(
    task_id: str,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.user.unban"])
    source = await admin_crud.get_task(db, task_id)
    if source is None or source.admin_id != admin.id:
        return _fail("TASK_NOT_FOUND", "任务不存在", 404)
    try:
        preview = await task_service.create_compensation_preview(db, admin=admin, source=source)
        token = await task_service.issue_confirm_token(db, preview, preview.task_id)
    except task_service.AdminTaskError as exc:
        return _fail(exc.code, exc.message, exc.status_code)
    return success_response(
        message="已生成补偿预览",
        data={
            "taskId": preview.task_id,
            "token": token,
            "risk": preview.risk_level,
            "requiresPassword": task_service.requires_password(preview.risk_level),
            "preview": preview.preview_json,
            "expiresIn": ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS,
        },
    )


# ── 上传名单 ────────────────────────────────────────────────────────────


@router.post("/targets/parse", summary="解析上传名单")
async def parse_targets(
    file: UploadFile = File(...),
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.use"])
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        return _fail("LIMIT_EXCEEDED", "文件超过 1MB 上限", 400)
    parsed = parse_upload_bytes(raw)
    if parsed.total_rows > MAX_UPLOAD_ROWS:
        return _fail("LIMIT_EXCEEDED", f"名单超过 {MAX_UPLOAD_ROWS} 行上限", 400)

    user_ids = list(dict.fromkeys(parsed.user_ids))
    invalid_samples = list(parsed.invalid_samples)
    username_resolution = await resolve_by_usernames(db, parsed.usernames)
    user_ids.extend(u.id for u in username_resolution.users if u.id not in user_ids)
    invalid_samples.extend(username_resolution.invalid_samples)
    invalid_samples = invalid_samples[:20]

    from datetime import timedelta

    batch = await admin_crud.create_upload_batch(
        db,
        admin_id=admin.id,
        payload={"userIds": user_ids, "usernames": parsed.usernames},
        expires_at=datetime.now() + timedelta(minutes=30),
    )
    return success_response(
        message="解析成功",
        data=TargetParseOut(
            uploadToken=batch.id,
            userIds=user_ids,
            validCount=len(user_ids),
            invalidCount=len(invalid_samples),
            duplicateCount=parsed.duplicate_count,
            invalidSamples=invalid_samples,
        ).model_dump(by_alias=True),
    )


# ── 邮件模板 ────────────────────────────────────────────────────────────


@router.get("/templates", summary="模板列表")
async def list_templates(
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.template.manage"])
    await admin_email.ensure_seed_templates(db)
    rows = await admin_crud.list_templates(db, include_disabled=True)
    return success_response(
        message="获取成功",
        data=[_template_out(t).model_dump(by_alias=True) for t in rows],
    )


@router.post("/templates", summary="新增模板")
async def create_template(
    body: TemplateIn,
    request: Request,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.template.manage"])
    if not (body.template_key and body.name and body.subject and body.body):
        return _fail("INVALID_ARGUMENT", "templateKey/name/subject/body 均必填", 422)
    try:
        used = admin_email.validate_template_text(body.subject, body.body, body.variables or [])
    except admin_email.TemplateError as exc:
        return _fail(exc.code, exc.message, 422)
    if await admin_crud.get_template_by_key(db, body.template_key):
        return _fail("CONFLICT", "templateKey 已存在", 409)
    tpl = await admin_crud.create_template(
        db,
        admin_id=admin.id,
        template_key=body.template_key,
        name=body.name,
        subject=body.subject,
        body=body.body,
        variables_json=used,
        is_system=0,
        status=body.status if body.status is not None else 1,
    )
    await admin_crud.add_log(
        db, action="template_changed", phase="template_changed", admin=admin,
        detail={"templateId": tpl.id, "op": "create"},
        ip=request.client.host if request.client else None,
    )
    return success_response(message="创建成功", data=_template_out(tpl).model_dump(by_alias=True))


@router.put("/templates/{template_id}", summary="编辑模板")
async def update_template(
    template_id: int,
    body: TemplateIn,
    request: Request,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.template.manage"])
    tpl = await admin_crud.get_template(db, template_id)
    if tpl is None:
        return _fail("TEMPLATE_NOT_FOUND", "模板不存在", 404)
    values = body.model_dump(exclude_none=True, by_alias=False)
    if "template_key" in values and tpl.is_system:
        return _fail("CONFLICT", "系统模板不能修改 templateKey", 409)
    if "subject" in values or "body" in values:
        try:
            used = admin_email.validate_template_text(
                values.get("subject", tpl.subject),
                values.get("body", tpl.body),
                body.variables or list(tpl.variables_json or []),
            )
        except admin_email.TemplateError as exc:
            return _fail(exc.code, exc.message, 422)
        values["variables_json"] = used
    values.pop("variables", None)
    updated = await admin_crud.update_template(db, template_id, admin.id, **values)
    await admin_crud.add_log(
        db, action="template_changed", phase="template_changed", admin=admin,
        detail={"templateId": template_id, "op": "update"},
        ip=request.client.host if request.client else None,
    )
    return success_response(message="更新成功", data=_template_out(updated).model_dump(by_alias=True))


@router.delete("/templates/{template_id}", summary="删除模板")
async def delete_template(
    template_id: int,
    request: Request,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.template.manage"])
    tpl = await admin_crud.get_template(db, template_id)
    if tpl is None:
        return _fail("TEMPLATE_NOT_FOUND", "模板不存在", 404)
    if tpl.is_system:
        return _fail("CONFLICT", "系统模板只能停用，不能删除", 409)
    await admin_crud.delete_template(db, template_id)
    await admin_crud.add_log(
        db, action="template_changed", phase="template_changed", admin=admin,
        detail={"templateId": template_id, "op": "delete"},
        ip=request.client.host if request.client else None,
    )
    return success_response(message="删除成功")


@router.post("/templates/{template_id}/preview", summary="模板预览")
async def preview_template(
    template_id: int,
    body: TemplatePreviewIn,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.template.manage"])
    tpl = await admin_crud.get_template(db, template_id)
    if tpl is None:
        return _fail("TEMPLATE_NOT_FOUND", "模板不存在", 404)
    sample = None
    if body.user_id:
        sample = await user_crud.get_user_by_id(db, body.user_id)
    else:
        sample = (
            await db.execute(select(User).where(User.role == 0).limit(1))
        ).scalar_one_or_none()
    if sample is None:
        return _fail("NOT_FOUND", "没有可用于预览的普通用户", 404)
    context = admin_email.build_context(
        sample, None, extra=body.variables, operator=admin.username
    )
    context["email"] = mask_email(sample.email) or ""
    try:
        rendered = admin_email.render_template(tpl.subject, tpl.body, context)
    except admin_email.TemplateError as exc:
        return _fail(exc.code, exc.message, 422)
    return success_response(
        message="预览成功",
        data=TemplatePreviewOut(
            subject=rendered.subject,
            body=rendered.body,
            missingVariables=rendered.missing,
        ).model_dump(by_alias=True),
    )


# ── 权限 ────────────────────────────────────────────────────────────────


@router.get("/permissions/me", summary="当前管理员权限")
async def my_permissions(
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    keys = await admin_permissions.get_permissions(db, admin.id)
    return success_response(
        message="获取成功",
        data=PermissionMeOut(permissions=keys).model_dump(by_alias=True),
    )


@router.get("/permissions", summary="管理员权限列表")
async def list_permissions(
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(
        db, admin.id, ["assistant.permission.manage"]
    )
    views = await admin_permissions.list_admins(db)
    data = [
        AdminPermissionOut(
            adminId=v.admin_id,
            username=v.username,
            permissions=v.permissions,
            configured=v.configured,
        ).model_dump(by_alias=True)
        for v in views
    ]
    return success_response(message="获取成功", data=data)


@router.put("/permissions/{target_admin_id}", summary="保存管理员权限")
async def update_permissions(
    target_admin_id: int,
    body: PermissionUpdateIn,
    request: Request,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(
        db, admin.id, ["assistant.permission.manage"]
    )
    try:
        view = await admin_permissions.set_permissions(
            db, target_admin_id, body.permissions, granted_by=admin.id
        )
    except HTTPException as exc:
        return _fail("INVALID_ARGUMENT", str(exc.detail), exc.status_code)
    await admin_crud.add_log(
        db, action="permission_changed", phase="permission_changed", admin=admin,
        target_count=1, detail={"targetAdminId": target_admin_id, "permissions": view.permissions},
        ip=request.client.host if request.client else None,
    )
    return success_response(
        message="保存成功",
        data=AdminPermissionOut(
            adminId=view.admin_id, username=view.username,
            permissions=view.permissions, configured=view.configured,
        ).model_dump(by_alias=True),
    )


# ── 审计 ────────────────────────────────────────────────────────────────


@router.get("/audit", summary="操作日志")
async def list_audit(
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    taskId: str | None = Query(None, alias="taskId"),
    adminId: int | None = Query(None, alias="adminId"),
    action: str | None = Query(None),
    dateFrom: str | None = Query(None, alias="dateFrom"),
    dateTo: str | None = Query(None, alias="dateTo"),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.audit.read"])
    rows, total = await admin_crud.list_logs(
        db, page=page, size=size, task_id=taskId, admin_id=adminId, action=action,
        date_from=_dt(dateFrom), date_to=_dt(dateTo),
    )
    return success_response(
        message="获取成功",
        data=AuditListOut(
            items=[_audit_out(x) for x in rows], total=total
        ).model_dump(by_alias=True),
    )


@router.get("/audit/{log_id}", summary="操作日志详情")
async def get_audit(
    log_id: int,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    admin = await _admin(db, admin_id)
    await admin_permissions.require_permissions(db, admin.id, ["assistant.audit.read"])
    log = await admin_crud.get_log(db, log_id)
    if log is None:
        return _fail("NOT_FOUND", "日志不存在", 404)
    return success_response(message="获取成功", data=_audit_out(log).model_dump(by_alias=True))
