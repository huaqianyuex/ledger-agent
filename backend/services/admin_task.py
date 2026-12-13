"""管理助手批量任务 —— 预览、确认、异步执行、取消/重试/补偿、自动解封。

状态机与口径见规划 §4.3~§4.9。关键约束：

- 预览只写 draft 任务与明细，不修改 ``users``、不发信；
- 确认走“任务条件更新 + 确认令牌原子消费”双闸，重复点击回放；
- 执行由 APScheduler 每 2 秒领取一批，租约过期可回收；
- 邮件不可撤回；封禁可补偿解封；解封不自动反封。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime, time, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent import confirm as confirm_service
from config.settings import (
    ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS,
    ADMIN_ASSISTANT_EMAIL_DAILY_LIMIT,
    ADMIN_ASSISTANT_EMAIL_PER_RECIPIENT_DAILY,
    ADMIN_ASSISTANT_ITEM_BATCH_SIZE,
    ADMIN_ASSISTANT_PASSWORD_LOCK_SECONDS,
    ADMIN_ASSISTANT_PASSWORD_MAX_FAILS,
    ADMIN_ASSISTANT_RETRY_MAX,
    ADMIN_ASSISTANT_TASK_LEASE_SECONDS,
)
from crud import admin_assistant as admin_crud
from models.admin_assistant import AdminTask, AdminTaskItem, UserBan
from models.membership import UserMembership
from models.user import User, UserToken
from services import admin_email
from services.admin_permissions import require_action_permission, require_permissions
from services.admin_targets import (
    action_limit,
    ban_expires_at,
    build_conditions,
    dedup_by_email,
    hash_email,
    is_valid_email,
    mask_email,
)
from utils import security
from utils.throttle import LoginThrottle

logger = logging.getLogger(__name__)

admin_password_throttle = LoginThrottle(
    max_fails=ADMIN_ASSISTANT_PASSWORD_MAX_FAILS,
    window=300,
    throttle_seconds=ADMIN_ASSISTANT_PASSWORD_LOCK_SECONDS,
)


class AdminTaskError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


ACTION_LABELS = {
    "email_send": "批量发信",
    "user_ban": "批量封禁",
    "user_unban": "批量解封",
}


def risk_for(action: str, count: int) -> str:
    if action == "email_send":
        if count > 50:
            return "admin_high"
        if count > 20:
            return "admin_medium"
        return "admin_low"
    if action == "user_ban":
        return "admin_high" if count > 20 else "admin_medium"
    if action == "user_unban":
        if count > 50:
            return "admin_high"
        if count > 20:
            return "admin_medium"
        return "admin_low"
    return "admin_low"


def requires_password(risk: str) -> bool:
    return risk == "admin_high"


def _canonical_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now()


def _today_key(now: datetime | None = None) -> str:
    return (now or _now()).strftime("%Y%m%d")


def _parse_ban_until(params: dict[str, Any]) -> datetime | None:
    raw = params.get("banUntil")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError:
        return None


def _task_params(task: AdminTask) -> dict[str, Any]:
    return dict(task.params_json or {})


def _task_preview(task: AdminTask) -> dict[str, Any]:
    return dict(task.preview_json or {})


def _exclusion_reason(user: User, action: str, admin_id: int) -> str | None:
    if user.role == 1:
        return "USER_IS_ADMIN"
    if user.id == admin_id:
        return "SELF_TARGET"
    if action == "user_ban" and user.status != 1:
        return "ALREADY_BANNED"
    if action == "user_unban" and user.status != 0:
        return "ALREADY_ACTIVE"
    return None


async def create_preview(
    db: AsyncSession,
    *,
    admin: User,
    action: str,
    users: list[User],
    matched_count: int | None = None,
    filters: dict[str, Any] | None = None,
    target_mode: str = "filter",
    template_key: str | None = None,
    template_vars: dict[str, str] | None = None,
    ban_reason: str | None = None,
    duration_days: int | None = None,
    force_duplicate: bool = False,
) -> AdminTask:
    """解析目标 → 冻结参数 → 写 draft/awaiting_confirm 任务与明细 → 返回任务。

    调用方负责签发确认令牌（需要 run_id）。
    """
    if action not in ACTION_LABELS:
        raise AdminTaskError("INVALID_ACTION", f"不支持的动作：{action}", status_code=400)

    await require_action_permission(db, admin.id, action)

    if matched_count is not None and matched_count > 5000:
        raise AdminTaskError(
            "TARGET_TOO_MANY",
            f"命中 {matched_count} 人，超过单次扫描上限 5000，请收窄条件",
            status_code=400,
        )

    # 模板先校验，避免建了任务才发现模板不存在
    template = None
    if action == "email_send":
        if not template_key:
            raise AdminTaskError("TEMPLATE_NOT_FOUND", "请选择一个邮件模板", status_code=400)
        template = await admin_crud.get_template_by_key(db, template_key)
        if template is None or template.status != 1:
            raise AdminTaskError(
                "TEMPLATE_NOT_FOUND", f"模板 {template_key} 不存在或已停用", status_code=400
            )
        try:
            admin_email.validate_template_text(
                template.subject, template.body, list(template.variables_json or [])
            )
        except admin_email.TemplateError as exc:
            raise AdminTaskError(exc.code, exc.message, status_code=422) from exc

    snapshots = await admin_crud.get_user_snapshots(db, [u.id for u in users])
    exclusions: dict[str, int] = {}
    eligible: list[dict[str, Any]] = []

    def _exclude(reason: str) -> None:
        exclusions[reason] = exclusions.get(reason, 0) + 1

    for user in users:
        reason = _exclusion_reason(user, action, admin.id)
        if reason:
            _exclude(reason)
            continue
        if action == "email_send":
            if not user.email:
                _exclude("NO_EMAIL")
                continue
            if not is_valid_email(user.email):
                _exclude("INVALID_EMAIL")
                continue
        eligible.append(
            {
                "user": user,
                "membership": (snapshots.get(user.id) or {}).get("membership"),
            }
        )

    if action == "email_send":
        kept, duplicate = dedup_by_email([i["user"] for i in eligible])
        if duplicate:
            exclusions["DUPLICATE_EMAIL"] = exclusions.get("DUPLICATE_EMAIL", 0) + len(duplicate)
            kept_ids = {u.id for u in kept}
            eligible = [i for i in eligible if i["user"].id in kept_ids]

    eligible_count = len(eligible)
    if eligible_count == 0:
        raise AdminTaskError("TARGET_EMPTY", "没有可执行的目标用户，请调整筛选条件", status_code=400)
    limit = action_limit(action)
    if eligible_count > limit:
        raise AdminTaskError(
            "CAP_EXCEEDED",
            f"可执行 {eligible_count} 人，超过单次上限 {limit} 人，请收窄条件或分批执行",
            status_code=400,
        )

    # 先建任务，拿到 task_id 供强制重发的 dedup_key 使用
    params: dict[str, Any] = {
        "action": action,
        "filters": filters or {},
        "targetMode": target_mode,
        "targetIds": [i["user"].id for i in eligible],
        "operator": admin.username,
    }
    if action == "email_send":
        params.update(
            {
                "templateKey": template.template_key,
                "templateVersion": template.version,
                "variables": template_vars or {},
                "forceDuplicate": bool(force_duplicate),
            }
        )
    else:
        params.update(
            {
                "banReason": (ban_reason or "管理员操作")[:200],
                "durationDays": duration_days,
                "banUntil": (
                    ban_expires_at(duration_days).isoformat()
                    if action == "user_ban" and duration_days
                    else None
                ),
            }
        )

    content_snapshot = None
    if action == "email_send":
        content_snapshot = json.dumps(
            {
                "subject": template.subject,
                "body": template.body,
                "variables": list(template.variables_json or []),
            },
            ensure_ascii=False,
        )

    task = await admin_crud.create_task(
        db,
        admin=admin,
        action=action,
        params=params,
        status="draft",
        content_snapshot=content_snapshot,
    )

    # email 去重：同日同模板同用户只发一次；强制重发时键里带 task_id
    dedup_keys: dict[int, str] = {}
    if action == "email_send":
        day = _today_key()
        for item in eligible:
            uid = item["user"].id
            key = f"email:{uid}:{template.template_key}:{day}"
            if force_duplicate:
                key = f"{key}:force:{task.task_id}"
            dedup_keys[uid] = key
        existing = await admin_crud.existing_dedup_keys(db, list(dedup_keys.values()))
        if existing:
            skipped_ids: set[int] = set()
            for uid, key in list(dedup_keys.items()):
                status = existing.get(key)
                if status == "success":
                    skipped_ids.add(uid)
                elif status:
                    # 上次失败/取消留下的键：换一个带任务后缀的键，既保留当日去重
                    # 的成功口径，又不撞唯一索引。
                    dedup_keys[uid] = f"{key}:re:{task.task_id}"
            if skipped_ids:
                exclusions["ALREADY_SENT_TODAY"] = len(skipped_ids)
                eligible = [i for i in eligible if i["user"].id not in skipped_ids]
                eligible_count = len(eligible)
                if eligible_count == 0:
                    await admin_crud.update_task(
                        db, task.task_id, status="failed", error_code="ALREADY_SENT_TODAY",
                        error_message="这些用户今天已收到同一模板",
                    )
                    raise AdminTaskError(
                        "DUPLICATE_EMAIL", "这些用户今天已收到同一模板，未创建任务", status_code=400
                    )

    items: list[dict[str, Any]] = []
    for item in eligible:
        user = item["user"]
        items.append(
            {
                "user_id": user.id,
                "username": user.username,
                "recipient_masked": mask_email(user.email) if action == "email_send" else None,
                "recipient_hash": hash_email(user.email) if action == "email_send" else None,
                "dedup_key": dedup_keys.get(user.id),
            }
        )
    await admin_crud.add_items(db, task.task_id, items)

    # 预览样例与模板渲染
    samples = []
    template_preview = None
    warnings: list[str] = []
    if action == "email_send":
        first = eligible[0]
        ctx = admin_email.build_context(
            first["user"],
            first["membership"],
            extra={**(template_vars or {}), "reason": ban_reason or "管理员操作"},
            operator=admin.username,
        )
        # 预览样例里 email 也脱敏
        ctx["email"] = mask_email(first["user"].email) or ""
        try:
            rendered = admin_email.render_template(template.subject, template.body, ctx)
        except admin_email.TemplateError as exc:
            await admin_crud.update_task(
                db, task.task_id, status="failed", error_code=exc.code, error_message=exc.message
            )
            raise AdminTaskError(exc.code, exc.message, status_code=422) from exc
        template_preview = {
            "key": template.template_key,
            "name": template.name,
            "subject": rendered.subject,
            "bodySample": rendered.body,
        }
        if rendered.missing:
            warnings.append(f"模板变量缺失：{', '.join(rendered.missing)}")

    for item in eligible[:20]:
        user = item["user"]
        membership = item["membership"]
        samples.append(
            {
                "userId": user.id,
                "username": user.username,
                "emailMasked": mask_email(user.email),
                "status": user.status,
                "membershipTier": 1 if membership and membership.expires_at else 0,
                "membershipExpiresAt": (
                    membership.expires_at.isoformat() if membership and membership.expires_at else None
                ),
            }
        )
    if exclusions:
        labels = {
            "USER_IS_ADMIN": "管理员账号",
            "SELF_TARGET": "当前管理员自己",
            "NO_EMAIL": "无邮箱",
            "INVALID_EMAIL": "邮箱格式非法",
            "DUPLICATE_EMAIL": "邮箱重复",
            "ALREADY_SENT_TODAY": "今天已发过同模板",
            "ALREADY_BANNED": "已是禁用状态",
            "ALREADY_ACTIVE": "已是启用状态",
        }
        warnings.extend(f"{labels.get(k, k)}：{v} 人" for k, v in exclusions.items())
    if action == "email_send" and any(i["user"].status == 0 for i in eligible):
        warnings.append("目标中含已禁用用户，请确认是否要给他们发信")

    params["targetIds"] = [i["user"].id for i in eligible]
    risk = risk_for(action, eligible_count)
    preview = {
        "action": action,
        "targetCount": matched_count if matched_count is not None else len(users),
        "eligibleCount": eligible_count,
        "excluded": exclusions,
        "samples": samples,
        "template": template_preview,
        "warnings": warnings,
        "risk": risk,
        "requiresPassword": requires_password(risk),
        "banReason": ban_reason,
        "durationDays": duration_days,
    }
    preview_hash = _canonical_hash(
        {
            "adminId": admin.id,
            "action": action,
            "taskId": task.task_id,
            "targetIds": [i["user"].id for i in eligible],
            "params": params,
            "content": content_snapshot,
        }
    )
    await admin_crud.update_task(
        db,
        task.task_id,
        status="awaiting_confirm",
        target_count=eligible_count,
        preview_json=preview,
        preview_hash=preview_hash,
        risk_level=risk,
        params_json=params,
    )
    await admin_crud.add_log(
        db,
        action=action,
        phase="preview",
        task_id=task.task_id,
        admin=admin,
        target_count=eligible_count,
        detail={"excluded": exclusions, "risk": risk},
    )
    return await admin_crud.get_task(db, task.task_id)


async def issue_confirm_token(db: AsyncSession, task: AdminTask, run_id: str) -> str:
    token, _ = await confirm_service.issue(
        db,
        run_id=run_id,
        risk=task.risk_level,
        payload={
            "kind": "execute_task",
            "taskId": task.task_id,
            "previewHash": task.preview_hash,
        },
        ttl_seconds=ADMIN_ASSISTANT_CONFIRM_TTL_SECONDS,
    )
    return token


def _verify_password(admin: User, password: str | None, ip: str | None) -> None:
    key = f"admin_confirm:{admin.id}:{ip or '-'}"
    locked, retry_after = admin_password_throttle.is_locked(key)
    if locked:
        raise AdminTaskError(
            "RATE_LIMITED", f"密码尝试过于频繁，请 {retry_after} 秒后再试", status_code=429
        )
    if not password or not security.verify_password(password, admin.password):
        admin_password_throttle.record_fail(key)
        raise AdminTaskError("PASSWORD_INVALID", "管理员密码错误", status_code=400)
    admin_password_throttle.reset(key)


async def confirm_task(
    db: AsyncSession,
    *,
    admin: User,
    token: str,
    password: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
) -> tuple[AdminTask, bool]:
    """确认并启动/取消/重试任务；返回 (task, replayed)。"""
    row = await confirm_service.peek(db, token)
    if row is None:
        raise AdminTaskError("CONFIRM_EXPIRED", "确认已失效，请重新发起", status_code=404)
    now = _now()
    if row.expires_at < now:
        raise AdminTaskError("CONFIRM_EXPIRED", "确认已过期，请重新发起", status_code=410)
    payload = dict(row.payload_json or {})
    kind = payload.get("kind", "execute_task")
    task_id = payload.get("taskId")
    task = await admin_crud.get_task(db, task_id) if task_id else None
    if task is None or task.admin_id != admin.id:
        raise AdminTaskError("TASK_NOT_FOUND", "任务不存在", status_code=404)

    if kind == "execute_task":
        if task.status in ("queued", "running", "cancel_requested", "succeeded", "partial", "failed", "cancelled"):
            return task, True
        if task.status != "awaiting_confirm":
            raise AdminTaskError("TASK_STATE_CONFLICT", "任务当前状态不能确认", status_code=409)
        if task.preview_hash != payload.get("previewHash"):
            raise AdminTaskError("TASK_STATE_CONFLICT", "预览已变化，请重新生成", status_code=409)
        await require_action_permission(db, admin.id, task.action)
        if requires_password(task.risk_level):
            _verify_password(admin, password, ip)

        key = _canonical_hash(
            f"{admin.id}:{task.task_id}:{task.preview_hash}"
        )
        result = await db.execute(
            update(AdminTask)
            .where(
                AdminTask.task_id == task.task_id,
                AdminTask.status == "awaiting_confirm",
            )
            .values(
                status="queued",
                idempotency_key=key,
                confirmed_at=now,
                error_code=None,
                error_message=None,
            )
        )
        await db.commit()
        if result.rowcount != 1:
            latest = await admin_crud.get_task(db, task.task_id)
            if latest and latest.status in ("queued", "running", "cancel_requested"):
                return latest, True
            raise AdminTaskError("TASK_STATE_CONFLICT", "任务状态已变化，请刷新", status_code=409)

        consumed = await confirm_service.consume(db, token)
        if consumed.confirmation is None:
            await admin_crud.update_task(
                db, task.task_id, status="awaiting_confirm", idempotency_key=None
            )
            raise AdminTaskError("CONFIRM_EXPIRED", "确认已过期，请重新发起", status_code=410)
        if consumed.replayed:
            # 并发请求已经消费：任务已 queued，回放即可
            pass
        await admin_crud.add_log(
            db,
            action=task.action,
            phase="confirmed",
            task_id=task.task_id,
            admin=admin,
            target_count=task.target_count,
            detail={"risk": task.risk_level},
            ip=ip,
            user_agent=user_agent,
            request_id=request_id,
        )
        return await admin_crud.get_task(db, task.task_id), False

    # 对话里的取消/重试：令牌同样一次性消费
    consumed = await confirm_service.consume(db, token)
    if consumed.confirmation is None:
        raise AdminTaskError("CONFIRM_EXPIRED", "确认已过期，请重新发起", status_code=410)
    if consumed.replayed:
        return task, True
    if kind == "task_cancel":
        await require_permissions(db, admin.id, ["assistant.task.cancel"])
        task = await cancel_task(
            db, task, admin=admin, ip=ip, user_agent=user_agent, request_id=request_id
        )
        return task, False
    if kind == "task_retry":
        await require_permissions(db, admin.id, ["assistant.task.retry"])
        task = await retry_task(
            db, task, admin=admin, ip=ip, user_agent=user_agent, request_id=request_id
        )
        return task, False
    raise AdminTaskError("INVALID_ACTION", "确认内容不完整", status_code=400)


async def cancel_task(
    db: AsyncSession,
    task: AdminTask,
    *,
    admin: User,
    ip: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
) -> AdminTask:
    if task.status in ("succeeded", "partial", "failed", "cancelled", "expired"):
        raise AdminTaskError("TASK_STATE_CONFLICT", "任务已结束，不能取消", status_code=409)
    now = _now()
    if task.status == "running":
        await admin_crud.update_task(
            db, task.task_id, status="cancel_requested", lease_expires_at=task.lease_expires_at
        )
        await admin_crud.add_log(
            db, action=task.action, phase="task_cancelled", task_id=task.task_id,
            admin=admin, target_count=task.target_count, detail={"mode": "requested"},
            ip=ip, user_agent=user_agent, request_id=request_id,
        )
        return await admin_crud.get_task(db, task.task_id)

    cancelled = await admin_crud.cancel_pending_items(db, task.task_id)
    await admin_crud.update_task(
        db,
        task.task_id,
        status="cancelled",
        cancelled_count=cancelled,
        finished_at=now,
        lease_expires_at=None,
    )
    await admin_crud.add_log(
        db, action=task.action, phase="task_cancelled", task_id=task.task_id,
        admin=admin, target_count=task.target_count, detail={"cancelled": cancelled},
        ip=ip, user_agent=user_agent, request_id=request_id,
    )
    return await admin_crud.get_task(db, task.task_id)


async def retry_task(
    db: AsyncSession,
    task: AdminTask,
    *,
    admin: User,
    ip: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
) -> AdminTask:
    if task.status not in ("partial", "failed"):
        raise AdminTaskError("TASK_STATE_CONFLICT", "只有部分失败/失败的任务可以重试", status_code=409)
    reset = await admin_crud.reset_failed_items(db, task.task_id, ADMIN_ASSISTANT_RETRY_MAX)
    if reset == 0:
        raise AdminTaskError("ITEM_RETRY_EXHAUSTED", "没有可重试的失败项", status_code=400)
    await admin_crud.recount_task(db, task.task_id)
    await admin_crud.update_task(
        db,
        task.task_id,
        status="queued",
        attempt=(task.attempt or 0) + 1,
        finished_at=None,
        error_code=None,
        error_message=None,
        lease_expires_at=None,
        next_retry_at=None,
    )
    await admin_crud.add_log(
        db, action=task.action, phase="task_retry", task_id=task.task_id,
        admin=admin, target_count=reset, detail={"reset": reset},
        ip=ip, user_agent=user_agent, request_id=request_id,
    )
    return await admin_crud.get_task(db, task.task_id)


async def create_compensation_preview(
    db: AsyncSession, *, admin: User, source: AdminTask
) -> AdminTask:
    if source.action != "user_ban":
        raise AdminTaskError("INVALID_ACTION", "只有封禁任务可以补偿解封", status_code=400)
    if source.status not in ("succeeded", "partial", "failed", "cancelled"):
        raise AdminTaskError("TASK_STATE_CONFLICT", "任务尚未结束", status_code=409)
    items = list(
        (
            await db.execute(
                select(AdminTaskItem).where(
                    AdminTaskItem.task_id == source.task_id,
                    AdminTaskItem.status == "success",
                )
            )
        ).scalars().all()
    )
    if not items:
        raise AdminTaskError("TARGET_EMPTY", "该任务没有成功封禁的用户", status_code=400)
    users = list(
        (
            await db.execute(
                select(User).where(
                    User.id.in_([i.user_id for i in items]),
                    User.status == 0,
                    User.role == 0,
                )
            )
        ).scalars().all()
    )
    if not users:
        raise AdminTaskError("TARGET_EMPTY", "成功封禁的用户已全部恢复", status_code=400)
    task = await create_preview(
        db,
        admin=admin,
        action="user_unban",
        users=users,
        matched_count=len(users),
        target_mode="ids",
        ban_reason=f"补偿：{source.task_id}",
    )
    await admin_crud.update_task(
        db, task.task_id, retry_of_task_id=source.task_id
    )
    await admin_crud.add_log(
        db, action="user_unban", phase="task_compensate", task_id=task.task_id,
        admin=admin, target_count=task.target_count, detail={"sourceTaskId": source.task_id},
    )
    return await admin_crud.get_task(db, task.task_id)


# ── worker ──────────────────────────────────────────────────────────────


async def process_tick(db: AsyncSession) -> dict[str, Any]:
    """APScheduler 每 2 秒调用一次：回收 + 领取一个任务 + 处理一批。"""
    now = _now()
    recovered = await admin_crud.reclaim_stale_tasks(db, now)
    task = await admin_crud.claim_task(
        db, now, now + timedelta(seconds=ADMIN_ASSISTANT_TASK_LEASE_SECONDS)
    )
    if task is None:
        return {"recovered": recovered, "taskId": None, "processed": 0}
    processed = await _process_batch(db, task)
    return {"recovered": recovered, "taskId": task.task_id, "processed": processed}


async def _admin_still_allowed(db: AsyncSession, task: AdminTask) -> tuple[User | None, str | None]:
    admin = (
        await db.execute(select(User).where(User.id == task.admin_id))
    ).scalar_one_or_none()
    if admin is None or admin.role != 1 or admin.status != 1:
        return None, "ADMIN_DISABLED"
    try:
        await require_permissions(
            db, task.admin_id, ["assistant.use", _action_permission(task.action)]
        )
    except HTTPException:
        return None, "PERMISSION_REVOKED"
    return admin, None


def _action_permission(action: str) -> str:
    return {
        "email_send": "assistant.email.send",
        "user_ban": "assistant.user.ban",
        "user_unban": "assistant.user.unban",
    }.get(action, "assistant.use")


async def _process_batch(db: AsyncSession, task: AdminTask) -> int:
    admin, reason = await _admin_still_allowed(db, task)
    if admin is None:
        await admin_crud.cancel_pending_items(db, task.task_id)
        await admin_crud.recount_task(db, task.task_id)
        await admin_crud.update_task(
            db, task.task_id, status="cancelled", finished_at=_now(),
            error_code=reason, error_message="管理员状态或权限已变化，任务已停止",
        )
        await admin_crud.add_log(
            db, action=task.action, phase="task_finished", task_id=task.task_id,
            admin_id=task.admin_id, admin_username=task.admin_username,
            detail={"stopped": reason},
        )
        return 0

    if task.status == "cancel_requested":
        cancelled = await admin_crud.cancel_pending_items(db, task.task_id)
        await admin_crud.recount_task(db, task.task_id)
        await admin_crud.update_task(
            db, task.task_id, status="cancelled", cancelled_count=cancelled,
            finished_at=_now(), lease_expires_at=None,
        )
        await admin_crud.add_log(
            db, action=task.action, phase="task_finished", task_id=task.task_id,
            admin_id=task.admin_id, admin_username=task.admin_username,
            detail={"status": "cancelled", "cancelled": cancelled},
        )
        return 0

    if task.action == "email_send":
        since = datetime.combine(date.today(), time.min)
        sent_today = await admin_crud.count_success_email_items_since(db, since)
        if sent_today >= ADMIN_ASSISTANT_EMAIL_DAILY_LIMIT:
            await _skip_remaining(db, task, "DAILY_LIMIT_EXCEEDED", "今日全站发信量已达上限")
            await admin_crud.recount_task(db, task.task_id)
            await admin_crud.update_task(
                db, task.task_id, status="partial", finished_at=_now(),
                error_code="DAILY_LIMIT_EXCEEDED", error_message="今日全站发信量已达上限",
                lease_expires_at=None,
            )
            return 0

    items = await admin_crud.get_pending_items(db, task.task_id, ADMIN_ASSISTANT_ITEM_BATCH_SIZE)
    processed = 0
    for item in items:
        latest = await admin_crud.get_task(db, task.task_id)
        if latest and latest.status == "cancel_requested":
            break
        await _execute_item(db, task, item)
        processed += 1

    latest = await admin_crud.get_task(db, task.task_id)
    if latest is None:
        return processed
    if latest.status == "cancel_requested":
        cancelled = await admin_crud.cancel_pending_items(db, task.task_id)
        counts = await admin_crud.recount_task(db, task.task_id)
        await admin_crud.update_task(
            db, task.task_id, status="cancelled", cancelled_count=cancelled,
            finished_at=_now(), lease_expires_at=None,
        )
        await admin_crud.add_log(
            db, action=task.action, phase="task_finished", task_id=task.task_id,
            admin_id=task.admin_id, admin_username=task.admin_username,
            target_count=task.target_count, success_count=counts.get("success", 0),
            failed_count=counts.get("failed", 0), skipped_count=counts.get("skipped", 0),
            detail={"status": "cancelled"},
        )
        return processed

    counts = await admin_crud.recount_task(db, task.task_id)
    pending = counts.get("pending", 0)
    if pending > 0:
        await admin_crud.update_task(
            db, task.task_id, status="running",
            lease_expires_at=_now() + timedelta(seconds=ADMIN_ASSISTANT_TASK_LEASE_SECONDS),
        )
        return processed

    success = counts.get("success", 0)
    failed = counts.get("failed", 0)
    skipped = counts.get("skipped", 0)
    if success == 0 and failed > 0:
        status = "failed"
    elif failed > 0 or skipped > 0:
        status = "partial"
    else:
        status = "succeeded"
    await admin_crud.update_task(
        db, task.task_id, status=status, finished_at=_now(), lease_expires_at=None
    )
    await admin_crud.add_log(
        db, action=task.action, phase="task_finished", task_id=task.task_id,
        admin_id=task.admin_id, admin_username=task.admin_username,
        target_count=task.target_count, success_count=success,
        failed_count=failed, skipped_count=skipped, detail={"status": status},
    )
    return processed


async def _skip_remaining(db: AsyncSession, task: AdminTask, code: str, message: str) -> None:
    items = await admin_crud.get_pending_items(db, task.task_id, 10000)
    for item in items:
        await admin_crud.update_item(
            db, item.id, status="skipped", error_code=code, error_message=message,
            processed_at=_now(),
        )


async def _fresh_user(db: AsyncSession, user_id: int) -> User | None:
    return (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()


async def _execute_item(db: AsyncSession, task: AdminTask, item: AdminTaskItem) -> None:
    user = await _fresh_user(db, item.user_id)
    if user is None:
        await _finish_item(db, item, "skipped", "USER_NOT_FOUND", "用户不存在")
        return
    if user.role == 1:
        await _finish_item(db, item, "skipped", "USER_IS_ADMIN", "不能操作管理员账号")
        return
    if user.id == task.admin_id:
        await _finish_item(db, item, "skipped", "SELF_TARGET", "不能操作当前管理员自己")
        return

    if task.action == "email_send":
        await _execute_email(db, task, item, user)
    elif task.action == "user_ban":
        await _execute_ban(db, task, item, user)
    elif task.action == "user_unban":
        await _execute_unban(db, task, item, user)
    else:
        await _finish_item(db, item, "failed", "INVALID_ACTION", "未知动作", retryable=False)


async def _finish_item(
    db: AsyncSession,
    item: AdminTaskItem,
    status: str,
    code: str | None = None,
    message: str | None = None,
    *,
    result: dict[str, Any] | None = None,
    retryable: bool = False,
    recipient_masked: str | None = None,
    recipient_hash: str | None = None,
) -> None:
    if status == "failed" and retryable:
        await admin_crud.update_item(
            db, item.id, status=status, error_code=code, error_message=message,
            result=result, processed_at=_now(), increment_attempt=True,
            recipient_masked=recipient_masked, recipient_hash=recipient_hash,
        )
    else:
        await admin_crud.update_item(
            db, item.id, status=status, error_code=code, error_message=message,
            result=result, processed_at=_now(),
            recipient_masked=recipient_masked, recipient_hash=recipient_hash,
        )


async def _execute_email(
    db: AsyncSession, task: AdminTask, item: AdminTaskItem, user: User
) -> None:
    if not user.email:
        await _finish_item(db, item, "skipped", "NO_EMAIL", "用户无邮箱")
        return
    if not is_valid_email(user.email):
        await _finish_item(db, item, "skipped", "INVALID_EMAIL", "邮箱格式非法")
        return
    params = _task_params(task)
    template_key = params.get("templateKey")
    if item.dedup_key:
        existing = await admin_crud.existing_dedup_keys(db, [item.dedup_key])
        if existing.get(item.dedup_key) == "success":
            await _finish_item(db, item, "skipped", "ALREADY_SENT_TODAY", "今天已发过同模板")
            return
    since = datetime.combine(date.today(), time.min)
    per_recipient = await admin_crud.count_recipient_email_since(
        db, user.id, since, str(template_key)
    )
    if per_recipient >= ADMIN_ASSISTANT_EMAIL_PER_RECIPIENT_DAILY:
        await _finish_item(
            db, item, "skipped", "ALREADY_SENT_TODAY", "该用户今日收信已达上限"
        )
        return

    snapshot = {}
    try:
        snapshot = json.loads(task.content_snapshot or "{}")
    except ValueError:
        await _finish_item(db, item, "failed", "TEMPLATE_ERROR", "模板快照损坏", retryable=False)
        return
    membership = (
        await db.execute(
            select(UserMembership).where(UserMembership.user_id == user.id)
        )
    ).scalar_one_or_none()
    extra = {
        **(params.get("variables") or {}),
        "reason": params.get("banReason") or "管理员操作",
    }
    ban_until = _parse_ban_until(params)
    if ban_until:
        extra["banUntil"] = ban_until.strftime("%Y-%m-%d %H:%M")
    ctx = admin_email.build_context(
        user, membership, extra=extra, operator=params.get("operator") or "管理员"
    )
    try:
        rendered = admin_email.render_template(
            snapshot.get("subject", ""), snapshot.get("body", ""), ctx
        )
    except admin_email.TemplateError as exc:
        await _finish_item(db, item, "failed", exc.code, exc.message, retryable=False)
        return
    try:
        result = await admin_email.send_one(user.email, rendered.subject, rendered.body)
    except admin_email.EmailSendError as exc:
        await _finish_item(
            db, item, "failed", exc.code, exc.message, retryable=exc.retryable
        )
        return
    except Exception:
        logger.exception("admin email send failed task=%s user=%s", task.task_id, user.id)
        await _finish_item(db, item, "failed", "INTERNAL", "发信失败", retryable=True)
        return
    await _finish_item(
        db, item, "success", result={
            **result,
            "templateKey": template_key,
        },
        recipient_masked=mask_email(user.email),
        recipient_hash=hash_email(user.email),
    )


async def _execute_ban(
    db: AsyncSession, task: AdminTask, item: AdminTaskItem, user: User
) -> None:
    if user.status == 0:
        await _finish_item(db, item, "skipped", "ALREADY_BANNED", "用户已是禁用状态")
        return
    params = _task_params(task)
    expires = _parse_ban_until(params)
    now = _now()
    result = await db.execute(
        update(User)
        .where(User.id == user.id, User.role == 0, User.status == 1)
        .values(status=0)
    )
    if result.rowcount != 1:
        await db.commit()
        await _finish_item(db, item, "skipped", "STATUS_CHANGED", "用户状态已变化")
        return
    await db.execute(delete(UserToken).where(UserToken.user_id == user.id))
    await admin_crud.close_active_bans(db, user.id, status=4, lifted_at=now, lifted_by=task.admin_id)
    db.add(
        await admin_crud.create_ban(
            db,
            user_id=user.id,
            task_id=task.task_id,
            reason=params.get("banReason"),
            expires_at=expires,
            created_by=task.admin_id,
        )
    )
    await db.commit()
    await _finish_item(
        db, item, "success",
        result={"status": 0, "expiresAt": expires.isoformat() if expires else None},
    )


async def _execute_unban(
    db: AsyncSession, task: AdminTask, item: AdminTaskItem, user: User
) -> None:
    if user.status == 1:
        await _finish_item(db, item, "skipped", "ALREADY_ACTIVE", "用户已是启用状态")
        return
    now = _now()
    result = await db.execute(
        update(User)
        .where(User.id == user.id, User.role == 0, User.status == 0)
        .values(status=1)
    )
    if result.rowcount != 1:
        await db.commit()
        await _finish_item(db, item, "skipped", "STATUS_CHANGED", "用户状态已变化")
        return
    await admin_crud.close_active_bans(db, user.id, status=2, lifted_at=now, lifted_by=task.admin_id)
    await db.commit()
    await _finish_item(db, item, "success", result={"status": 1})


async def run_auto_unban(db: AsyncSession, now: datetime | None = None, limit: int = 100) -> int:
    """系统自动解封到期临时封禁；返回处理条数。"""
    now = now or _now()
    due = await admin_crud.list_due_bans(db, now, limit=limit)
    count = 0
    for ban in due:
        user = await _fresh_user(db, ban.user_id)
        if user is None or user.role == 1:
            await admin_crud.close_active_bans(
                db, ban.user_id, status=3, lifted_at=now, lifted_by=None
            )
            await db.commit()
            continue
        if user.status == 0:
            await db.execute(
                update(User)
                .where(User.id == user.id, User.role == 0, User.status == 0)
                .values(status=1)
            )
        await admin_crud.close_active_bans(
            db, ban.user_id, status=3, lifted_at=now, lifted_by=None
        )
        await db.commit()
        await admin_crud.add_log(
            db,
            action="user_auto_unban",
            phase="auto_unban",
            task_id=ban.task_id,
            admin_id=None,
            admin_username="system",
            target_count=1,
            detail={"userId": ban.user_id, "banId": ban.id},
        )
        count += 1
    return count
