"""管理助手工具级权限 —— 定义、读取、授予与校验。

设计口径（规划 §5.1）：

- 权限键是工具级而不是角色级：一个 ``role=1`` 管理员可以被授予“只能查用户、
  不能发信/封禁”等组合；
- **默认回退**：``admin_permissions`` 里没有任何该管理员的记录时，回退到
  ``ADMIN_ASSISTANT_DEFAULT_PERMISSIONS``（默认全量），保证现有单管理员升级后
  立即可用；
- **显式空权限**：一旦管理员在权限页保存过（哪怕全部取消），写入
  ``__configured__`` 哨兵行，避免“空列表 = 没配置 = 又回退全量”的锁死/越权。
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import ADMIN_ASSISTANT_DEFAULT_PERMISSIONS
from models.admin_assistant import AdminPermission
from models.user import User

CONFIGURED_SENTINEL = "__configured__"

PERMISSION_LABELS: dict[str, str] = {
    "assistant.use": "使用管理助手",
    "assistant.email.send": "批量发送邮件",
    "assistant.user.ban": "批量封禁用户",
    "assistant.user.unban": "批量解封用户",
    "assistant.task.read": "查看任务",
    "assistant.task.cancel": "取消任务",
    "assistant.task.retry": "重试失败项",
    "assistant.template.manage": "管理邮件模板",
    "assistant.permission.manage": "管理管理员权限",
    "assistant.audit.read": "查看操作日志",
}
PERMISSION_KEYS: tuple[str, ...] = tuple(PERMISSION_LABELS)

# 允许写操作的动作 → 所需权限
ACTION_PERMISSIONS: dict[str, str] = {
    "email_send": "assistant.email.send",
    "user_ban": "assistant.user.ban",
    "user_unban": "assistant.user.unban",
}


@dataclass
class PermissionView:
    admin_id: int
    username: str
    permissions: list[str]
    configured: bool


def _default_permissions() -> set[str]:
    return {p for p in ADMIN_ASSISTANT_DEFAULT_PERMISSIONS if p in PERMISSION_KEYS}


def validate_keys(keys: list[str]) -> list[str]:
    """去重并校验权限键；未知键直接 422，避免写入 forever-unused 的脏数据。"""
    cleaned = list(dict.fromkeys(k for k in keys if k))
    unknown = [k for k in cleaned if k not in PERMISSION_KEYS]
    if unknown:
        raise HTTPException(status_code=422, detail=f"未知权限键：{', '.join(unknown)}")
    return cleaned


async def get_permissions(db: AsyncSession, admin_id: int) -> list[str]:
    """读取管理员权限；无任何记录时回退默认全量。"""
    rows = (
        await db.execute(
            select(AdminPermission.permission_key).where(
                AdminPermission.admin_id == admin_id
            )
        )
    ).scalars().all()
    if not rows:
        return sorted(_default_permissions())
    return sorted(k for k in set(rows) if k != CONFIGURED_SENTINEL)


async def get_permission_view(db: AsyncSession, admin_id: int) -> PermissionView:
    user = (await db.execute(select(User).where(User.id == admin_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="管理员不存在")
    rows = (
        await db.execute(
            select(AdminPermission.permission_key).where(
                AdminPermission.admin_id == admin_id
            )
        )
    ).scalars().all()
    configured = bool(rows)
    permissions = (
        sorted(k for k in set(rows) if k != CONFIGURED_SENTINEL)
        if configured
        else sorted(_default_permissions())
    )
    return PermissionView(
        admin_id=admin_id,
        username=user.username,
        permissions=permissions,
        configured=configured,
    )


async def require_permissions(
    db: AsyncSession, admin_id: int, keys: list[str] | tuple[str, ...]
) -> None:
    owned = set(await get_permissions(db, admin_id))
    missing = [k for k in keys if k not in owned]
    if missing:
        raise HTTPException(
            status_code=403,
            detail=f"缺少管理助手权限：{', '.join(PERMISSION_LABELS.get(k, k) for k in missing)}",
        )


async def require_action_permission(db: AsyncSession, admin_id: int, action: str) -> None:
    key = ACTION_PERMISSIONS.get(action)
    if key is None:
        raise HTTPException(status_code=400, detail=f"未知动作：{action}")
    await require_permissions(db, admin_id, [key])


async def list_admins(db: AsyncSession) -> list[PermissionView]:
    """所有 role=1 管理员及其有效权限（显式或默认）。"""
    admins = (
        await db.execute(
            select(User).where(User.role == 1).order_by(User.id.asc())
        )
    ).scalars().all()
    return [await get_permission_view(db, a.id) for a in admins]


async def set_permissions(
    db: AsyncSession,
    admin_id: int,
    keys: list[str],
    *,
    granted_by: int,
) -> PermissionView:
    """覆盖式保存权限。

    保护：
    - 目标必须是 role=1；
    - 不允许移除自己的 ``assistant.permission.manage``；
    - 保存自己时强制保留 ``assistant.use``，否则下一次连页面都进不去。
    """
    target = (await db.execute(select(User).where(User.id == admin_id))).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="管理员不存在")
    if target.role != 1:
        raise HTTPException(status_code=400, detail="目标账号不是管理员")

    cleaned = set(validate_keys(keys))
    if admin_id == granted_by:
        if "assistant.permission.manage" not in cleaned:
            raise HTTPException(
                status_code=400,
                detail="不能移除自己的「管理管理员权限」权限",
            )
        cleaned.add("assistant.use")

    await db.execute(
        delete(AdminPermission).where(AdminPermission.admin_id == admin_id)
    )
    db.add(
        AdminPermission(
            admin_id=admin_id,
            permission_key=CONFIGURED_SENTINEL,
            granted_by=granted_by,
        )
    )
    for key in sorted(cleaned):
        db.add(
            AdminPermission(
                admin_id=admin_id,
                permission_key=key,
                granted_by=granted_by,
            )
        )
    await db.commit()
    return await get_permission_view(db, admin_id)
