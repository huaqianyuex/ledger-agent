"""管理助手对话编排 —— 意图 → 槽位 → 预览 → 确认令牌 → 回执。

与用户侧 ``agent.orchestrator`` 的分工一致：
- LLM 只做意图/槽位；
- 预览与执行由确定性工具/服务完成；
- 确认端点不重新调 LLM。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, AsyncIterator

from sqlalchemy import select

from admin_agent.executor import execute as execute_tool
from admin_agent.router import clarify_text, classify_intent, missing_slots
from admin_agent.schemas import (
    AdminIntent,
    AdminIntentResult,
    AdminRunContext,
    AdminSlots,
)
from agent import confirm as confirm_service
from agent import store
from config.settings import (
    ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS,
    ADMIN_ASSISTANT_ENABLED,
    ADMIN_ASSISTANT_RATE_MESSAGES_PER_MIN,
    ADMIN_ASSISTANT_RATE_TASKS_PER_HOUR,
    AGENT_RUN_TTL_MINUTES,
)
from crud import admin_assistant as admin_crud
from crud import ai as ai_crud
from models.agent import AgentRun
from models.user import User
from schemas.admin_assistant import AdminAssistantRunIn
from services import admin_task as task_service
from services.admin_permissions import get_permissions
from services.admin_targets import resolve_upload_batch
from utils.throttle import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

message_rate_limiter = SlidingWindowRateLimiter(
    max_calls=ADMIN_ASSISTANT_RATE_MESSAGES_PER_MIN, window=60
)

_STATUS_LABELS = {
    "draft": "草稿",
    "awaiting_confirm": "待确认",
    "queued": "排队中",
    "running": "执行中",
    "cancel_requested": "取消中",
    "cancelled": "已取消",
    "succeeded": "成功",
    "partial": "部分成功",
    "failed": "失败",
    "expired": "已过期",
}

_ACTION_LABELS = {
    "email_send": "批量发信",
    "user_ban": "批量封禁",
    "user_unban": "批量解封",
}


def _ev(kind: str, **fields: Any) -> dict:
    return {"type": kind, **fields}


def _err(code: str, message: str) -> dict:
    return _ev("error", code=code, message=message)


def _text(message: str) -> dict:
    return _ev("content", delta=message)


async def _persist_done(db, run_id: str, text: str) -> None:
    await store.update_run(
        db, run_id, status="done", response=text, finished_at=datetime.now()
    )


async def _persist_failed(db, run_id: str, code: str, message: str) -> None:
    await store.update_run(
        db, run_id, status="failed", error_code=code, response=message,
        finished_at=datetime.now(), client_msg_id=None,
    )


async def _persist_clarify(
    db, run_id: str, intent: AdminIntent, slots: AdminSlots, text: str
) -> None:
    await store.update_run(
        db,
        run_id,
        status="clarifying",
        intent=intent.value,
        slots_json=slots.model_dump(by_alias=True),
        response=text,
        expires_at=datetime.now() + timedelta(minutes=AGENT_RUN_TTL_MINUTES),
    )


async def _latest_clarifying(db, session_id: str, admin_id: int) -> AgentRun | None:
    return (
        await db.execute(
            select(AgentRun)
            .where(
                AgentRun.session_id == session_id,
                AgentRun.user_id == admin_id,
                AgentRun.channel == "admin_assistant",
                AgentRun.status == "clarifying",
                AgentRun.expires_at.is_not(None),
                AgentRun.expires_at > datetime.now(),
            )
            .order_by(AgentRun.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _recent_text(db, session_id: str) -> list[str]:
    messages = await ai_crud.list_messages_tail(db, session_id, 3)
    return [m.content for m in messages if getattr(m, "role", "") == "user"]


def _query_answer(data: dict) -> str:
    total = data.get("total", 0)
    rows = data.get("rows") or []
    lines = [f"共找到 {total} 个用户，下面展示前 {len(rows)} 个："]
    for row in rows:
        status = "启用" if row.get("status") == 1 else "禁用"
        role = "管理员" if row.get("role") == 1 else "普通用户"
        member = "会员" if row.get("membershipTier") == 1 else "免费"
        lines.append(
            f"- #{row.get('userId')} {row.get('username')}｜{role}｜{status}｜{member}"
            f"｜{row.get('emailMasked') or '无邮箱'}"
        )
    if not rows:
        lines = ["没有找到符合条件的用户。可以放宽条件再试。"]
    return "\n".join(lines)


def _task_answer(task: dict | None) -> str:
    if not task:
        return "还没有任务记录。可以先说「给会员发到期提醒」或「封禁用户 12、15」。"
    return (
        f"任务 {task.get('taskId')}（{_ACTION_LABELS.get(task.get('action'), task.get('action'))}）"
        f"当前状态：{_STATUS_LABELS.get(task.get('status'), task.get('status'))}。\n"
        f"目标 {task.get('targetCount', 0)}，成功 {task.get('successCount', 0)}，"
        f"失败 {task.get('failedCount', 0)}，跳过 {task.get('skippedCount', 0)}。"
    )


def _help_text() -> str:
    return (
        "我是管理助手，可以帮你：\n"
        "1. 批量发邮件：例如「给 30 天内会员到期的用户发到期提醒」；\n"
        "2. 批量封禁：例如「封禁用户 12、15、18，原因刷单，7 天」；\n"
        "3. 批量解封：例如「把上个月因刷单封禁的账号解封」；\n"
        "4. 查询用户/任务进度/取消/重试。\n"
        "写操作都会先给预览，确认后才执行；删除用户、改角色、外部邮件不在我的能力范围。"
    )


async def _issue_action_token(
    db, *, run_id: str, kind: str, task_id: str
) -> str:
    token, _ = await confirm_service.issue(
        db,
        run_id=run_id,
        risk="admin_low",
        payload={"kind": kind, "taskId": task_id},
        ttl_seconds=ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS,
    )
    return token


async def run_admin_agent(
    db,
    admin: User,
    body: AdminAssistantRunIn,
    *,
    ip: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
) -> AsyncIterator[dict]:
    if not ADMIN_ASSISTANT_ENABLED:
        yield _err("SERVICE_DISABLED", "管理助手未启用")
        return

    text = (body.message or "").strip()
    if not text:
        yield _err("INVALID_ARGUMENT", "消息不能为空")
        return

    allowed, retry_after = message_rate_limiter.allow(f"admin_msg:{admin.id}")
    if not allowed:
        yield _err("RATE_LIMITED", f"操作过于频繁，请 {retry_after} 秒后再试")
        return

    permissions = set(await get_permissions(db, admin.id))
    if "assistant.use" not in permissions:
        yield _err("PERMISSION_DENIED", "没有管理助手使用权限")
        return

    if body.session_id:
        session = await ai_crud.get_user_session(db, body.session_id, admin.id)
        if session is None:
            yield _err("NOT_FOUND", "会话不存在")
            return
        session_id = session.id
    else:
        session = await ai_crud.create_session(db, admin.id, text[:20])
        session_id = session.id

    if body.client_msg_id:
        existing = await store.find_by_client_msg(db, admin.id, body.client_msg_id)
        if existing is not None:
            if existing.status == "done" and existing.response:
                yield _ev("run", runId=existing.run_id)
                yield _text(existing.response)
                yield _ev("done", runId=existing.run_id)
                return
            if existing.status in ("received", "routed", "clarifying", "planned", "executing", "awaiting_confirm"):
                yield _err("RUN_IN_PROGRESS", "上一次请求还在处理中，请稍后")
                return
            await store.release_client_msg(db, existing.run_id)

    run_id = ai_crud.new_id("r")
    await store.create_run(
        db,
        run_id=run_id,
        user_id=admin.id,
        channel="admin_assistant",
        session_id=session_id,
        ledger_id=None,
        client_msg_id=body.client_msg_id,
        expires_at=datetime.now() + timedelta(minutes=AGENT_RUN_TTL_MINUTES),
    )
    yield _ev("run", runId=run_id, sessionId=session_id)
    ctx = AdminRunContext(
        db=db,
        admin=admin,
        run_id=run_id,
        session_id=session_id,
        permissions=permissions,
        idempotency_key=run_id,
    )

    today = date.today()
    templates = [
        {"templateKey": t.template_key, "name": t.name}
        for t in await admin_crud.list_templates(db, include_disabled=False)
    ]

    # 续写：同一会话上一条 clarifying run 的槽位并入本轮
    inherited: AdminSlots | None = None
    prior = await _latest_clarifying(db, session_id, admin.id)
    if prior is not None:
        try:
            inherited = AdminSlots.model_validate(prior.slots_json or {})
        except Exception:
            inherited = None

    intent, confidence, slots, source = await classify_intent(
        text, today, templates=templates, recent=await _recent_text(db, session_id)
    )
    if inherited is not None:
        slots = inherited.merged(slots)

    # 上传批次优先于 LLM 抽出的 userIds
    if body.upload_token:
        upload = await resolve_upload_batch(db, admin.id, body.upload_token)
        if not upload.users:
            yield _err("TARGET_EMPTY", "上传名单没有可用用户，请检查后重新上传")
            await _persist_failed(db, run_id, "TARGET_EMPTY", "上传名单没有可用用户")
            return
        slots.target_mode = "upload"
        slots.user_ids = [u.id for u in upload.users]

    yield _ev("intent", intent=intent.value, confidence=confidence, source=source)

    await store.update_run(
        db,
        run_id,
        status="routed",
        intent=intent.value,
        intent_confidence=confidence,
        slots_json=slots.model_dump(by_alias=True),
    )

    if intent == AdminIntent.REFUSE:
        message = "这个我不能做。管理助手只支持批量发邮件、封禁、解封、查询用户和任务管理。"
        await _persist_done(db, run_id, message)
        await _save_messages(db, session_id, text, message)
        yield _text(message)
        yield _ev("done", runId=run_id)
        return

    if intent == AdminIntent.HELP:
        message = _help_text()
        await _persist_done(db, run_id, message)
        await _save_messages(db, session_id, text, message)
        yield _text(message)
        yield _ev("done", runId=run_id)
        return

    if intent == AdminIntent.QUERY_USERS:
        args = {"filters": slots.filters.model_dump(by_alias=True, exclude_none=True), "limit": 20}
        running = _ev("tool", name="admin.users.query", status="running")
        yield running
        result = await execute_tool(ctx, "admin.users.query", args)
        yield _ev("tool", name="admin.users.query", status="ok" if result.ok else "error",
                  summary=result.error.message if result.error else None)
        if not result.ok:
            await _persist_failed(db, run_id, result.error.code.value, result.error.message)
            yield _err(result.error.code.value, result.error.message)
            return
        message = _query_answer(result.data or {})
        await _persist_done(db, run_id, message)
        await _save_messages(db, session_id, text, message)
        yield _text(message)
        yield _ev("done", runId=run_id)
        return

    if intent == AdminIntent.TASK_STATUS:
        args = {"taskId": slots.task_id}
        yield _ev("tool", name="admin.task.get", status="running")
        result = await execute_tool(ctx, "admin.task.get", args)
        yield _ev("tool", name="admin.task.get", status="ok" if result.ok else "error",
                  summary=result.error.message if result.error else None)
        if not result.ok:
            await _persist_failed(db, run_id, result.error.code.value, result.error.message)
            yield _err(result.error.code.value, result.error.message)
            return
        task = (result.data or {}).get("task")
        message = _task_answer(task)
        await _persist_done(db, run_id, message)
        await _save_messages(db, session_id, text, message)
        yield _text(message)
        yield _ev("done", runId=run_id)
        return

    if intent in (AdminIntent.TASK_CANCEL, AdminIntent.TASK_RETRY):
        task = await _resolve_task(db, admin.id, slots.task_id)
        if task is None:
            message = "没找到可操作的任务，请在任务中心选择具体任务。"
            await _persist_done(db, run_id, message)
            await _save_messages(db, session_id, text, message)
            yield _text(message)
            yield _ev("done", runId=run_id)
            return
        kind = "task_cancel" if intent == AdminIntent.TASK_CANCEL else "task_retry"
        token = await _issue_action_token(db, run_id=run_id, kind=kind, task_id=task.task_id)
        preview = {
            "taskId": task.task_id,
            "action": task.action,
            "status": task.status,
            "targetCount": task.target_count,
            "successCount": task.success_count,
            "failedCount": task.failed_count,
            "skippedCount": task.skipped_count,
        }
        await store.update_run(
            db, run_id, status="awaiting_confirm",
            slots_json=slots.model_dump(by_alias=True),
            response="请确认",
            expires_at=datetime.now() + timedelta(seconds=ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS),
        )
        yield _ev(
            "preview", taskId=task.task_id, action=task.action, targetCount=task.target_count,
            eligibleCount=task.target_count, excluded={}, samples=[], template=None,
            warnings=[], risk="admin_low", requiresPassword=False, kind=kind,
            taskPreview=preview,
        )
        yield _ev("confirm", token=token, risk="admin_low", expiresIn=ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS, kind=kind)
        message = "请确认是否" + ("取消" if kind == "task_cancel" else "重试") + f"任务 {task.task_id}。"
        yield _text(message)
        yield _ev("done", runId=run_id)
        return

    # 写操作：先补槽位
    missing = missing_slots(intent, slots, templates=templates)
    if missing:
        message = clarify_text(missing)
        await _persist_clarify(db, run_id, intent, slots, message)
        await _save_messages(db, session_id, text, message)
        yield _text(message)
        yield _ev("done", runId=run_id)
        return

    if intent == AdminIntent.SEND_EMAIL and not slots.template_key:
        message = clarify_text(["邮件模板"])
        await _persist_clarify(db, run_id, intent, slots, message)
        await _save_messages(db, session_id, text, message)
        yield _text(message)
        yield _ev("done", runId=run_id)
        return

    # 建任务频率 / 并发限制
    since = datetime.now() - timedelta(hours=1)
    if await admin_crud.count_tasks_created_since(db, admin.id, since) >= ADMIN_ASSISTANT_RATE_TASKS_PER_HOUR:
        yield _err("RATE_LIMITED", f"每小时最多创建 {ADMIN_ASSISTANT_RATE_TASKS_PER_HOUR} 个任务，请稍后再试")
        await _persist_failed(db, run_id, "RATE_LIMITED", "建任务过于频繁")
        return
    if await admin_crud.count_running_tasks(db, admin.id) >= 1:
        yield _err("CONFLICT", "你已有任务在排队/执行中，请等待完成后再发起")
        await _persist_failed(db, run_id, "CONFLICT", "已有任务在执行")
        return

    action = {
        AdminIntent.SEND_EMAIL: "email_send",
        AdminIntent.BAN_USERS: "user_ban",
        AdminIntent.UNBAN_USERS: "user_unban",
    }[intent]
    preview_args = {
        "action": action,
        "filters": slots.filters.model_dump(by_alias=True, exclude_none=True),
        "userIds": slots.user_ids,
        "templateKey": slots.template_key,
        "templateVars": slots.template_vars,
        "banReason": slots.ban_reason,
        "durationDays": slots.duration_days,
        "forceDuplicate": False,
    }
    yield _ev("tool", name="admin.users.preview", status="running")
    result = await execute_tool(ctx, "admin.users.preview", preview_args)
    yield _ev("tool", name="admin.users.preview", status="ok" if result.ok else "error",
              summary=result.error.message if result.error else None)
    if not result.ok:
        code = result.error.code.value
        message = result.error.message
        await _persist_failed(db, run_id, code, message)
        yield _err(code, message)
        return

    data = result.data or {}
    task = await admin_crud.get_task(db, data["taskId"])
    if task is None:
        await _persist_failed(db, run_id, "TASK_NOT_FOUND", "任务创建失败")
        yield _err("TASK_NOT_FOUND", "任务创建失败")
        return
    token = await task_service.issue_confirm_token(db, task, run_id)
    await store.update_run(
        db,
        run_id,
        status="awaiting_confirm",
        slots_json=slots.model_dump(by_alias=True),
        response="已生成预览，等待确认",
        expires_at=datetime.now() + timedelta(seconds=ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS),
    )
    preview = task.preview_json or {}
    yield _ev(
        "preview",
        taskId=task.task_id,
        action=task.action,
        targetCount=preview.get("targetCount", task.target_count),
        eligibleCount=preview.get("eligibleCount", task.target_count),
        excluded=preview.get("excluded") or {},
        samples=preview.get("samples") or [],
        template=preview.get("template"),
        warnings=preview.get("warnings") or [],
        risk=task.risk_level,
        requiresPassword=task_service.requires_password(task.risk_level),
    )
    yield _ev(
        "confirm", token=token, risk=task.risk_level,
        expiresIn=ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS,
    )
    message = (
        f"已生成预览：可执行 {task.target_count} 人，风险等级 {task.risk_level}。"
        "请核对目标与内容后确认。"
    )
    await _save_messages(db, session_id, text, message)
    yield _text(message)
    yield _ev("done", runId=run_id)


async def _resolve_task(db, admin_id: int, task_id: str | None):
    if task_id:
        task = await admin_crud.get_task(db, task_id)
        return task if task and task.admin_id == admin_id else None
    rows, _ = await admin_crud.list_tasks(db, page=1, size=1, admin_id=admin_id)
    return rows[0] if rows else None


async def _save_messages(db, session_id: str, user_text: str, assistant_text: str) -> None:
    try:
        await ai_crud.add_message(db, session_id, "user", user_text)
        await ai_crud.add_message(db, session_id, "assistant", assistant_text)
    except Exception:
        logger.exception("admin assistant save messages failed session=%s", session_id)
