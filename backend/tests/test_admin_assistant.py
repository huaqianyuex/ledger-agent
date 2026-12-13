"""管理助手核心链路：目标解析 → 预览 → 确认 → worker 执行 → 自动解封。"""

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent import confirm as confirm_service
from config.settings import ADMIN_EMAIL_DRY_RUN
from crud import admin_assistant as admin_crud
from models.admin_assistant import AdminTask, UserBan
from models.agent import AgentConfirmation, AgentRun, AgentStep
from models.base import Base
from models.membership import UserMembership
from models.user import User, UserToken
from services import admin_task as task_service
from services import admin_permissions
from services.admin_targets import mask_email
from utils import security


TABLES = [
    AdminTask.__table__,
    UserBan.__table__,
    UserMembership.__table__,
    User.__table__,
    UserToken.__table__,
    AgentRun.__table__,
    AgentStep.__table__,
    AgentConfirmation.__table__,
]


@pytest_asyncio.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def _user(session, username, *, role=0, status=1, email=None):
    user = User(
        username=username,
        password=security.hash_password("123456"),
        nickname=username,
        email=email,
        role=role,
        status=status,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


@pytest.mark.asyncio
async def test_default_permissions_include_all_tools(db):
    admin = await _user(db, "admin", role=1)
    perms = await admin_permissions.get_permissions(db, admin.id)
    assert "assistant.use" in perms
    assert "assistant.user.ban" in perms
    assert "assistant.email.send" in perms
    assert "assistant.permission.manage" in perms


@pytest.mark.asyncio
async def test_self_permission_protection(db):
    admin = await _user(db, "admin", role=1)
    with pytest.raises(HTTPException) as exc:
        await admin_permissions.set_permissions(
            db, admin.id, ["assistant.use"], granted_by=admin.id
        )
    assert exc.value.status_code == 400
    view = await admin_permissions.get_permission_view(db, admin.id)
    assert "assistant.permission.manage" in view.permissions
    assert "assistant.use" in view.permissions


@pytest.mark.asyncio
async def test_ban_preview_confirm_and_execute(db):
    admin = await _user(db, "admin", role=1)
    target = await _user(db, "alice", email="alice@example.com")
    other = await _user(db, "bob", email="bob@example.com")
    other.status = 0
    await db.commit()

    task = await task_service.create_preview(
        db,
        admin=admin,
        action="user_ban",
        users=[target, other, admin],
        matched_count=3,
        target_mode="ids",
        ban_reason="测试封禁",
        duration_days=7,
    )
    assert task.status == "awaiting_confirm"
    assert task.target_count == 1
    assert task.preview_json["excluded"]["ALREADY_BANNED"] == 1
    assert task.preview_json["excluded"]["USER_IS_ADMIN"] == 1
    assert task.risk_level == "admin_medium"

    task, replayed = await task_service.confirm_task(db, admin=admin, token=await _issue(db, task))
    assert replayed is False
    assert task.status == "queued"

    rounds = 0
    while task.status in ("queued", "running", "cancel_requested") and rounds < 10:
        result = await task_service.process_tick(db)
        task = await admin_crud.get_task(db, result["taskId"])
        rounds += 1
    assert task.status == "succeeded"
    assert task.success_count == 1

    refreshed = await _get(db, target.id)
    assert refreshed.status == 0
    assert not (await db.execute(select(UserToken).where(UserToken.user_id == target.id))).scalars().all()
    active_ban = await admin_crud.get_active_ban(db, target.id)
    assert active_ban is not None
    assert active_ban.expires_at is not None


@pytest.mark.asyncio
async def test_unban_and_auto_unban(db):
    admin = await _user(db, "admin", role=1)
    target = await _user(db, "alice")
    target.status = 0
    await db.commit()
    ban = UserBan(user_id=target.id, task_id="old", reason="旧封禁", status=1)
    db.add(ban)
    await db.commit()

    # 手动解封
    task = await task_service.create_preview(
        db, admin=admin, action="user_unban", users=[target], matched_count=1, target_mode="ids"
    )
    task, _ = await task_service.confirm_task(db, admin=admin, token=await _issue(db, task))
    rounds = 0
    while task.status in ("queued", "running") and rounds < 10:
        result = await task_service.process_tick(db)
        task = await admin_crud.get_task(db, result["taskId"])
        rounds += 1
    assert task.status == "succeeded"
    refreshed = await _get(db, target.id)
    assert refreshed.status == 1
    latest_ban = (
        await db.execute(select(UserBan).where(UserBan.user_id == target.id).order_by(UserBan.id.desc()).limit(1))
    ).scalar_one()
    assert latest_ban.status == 2

    # 到期自动解封
    target.status = 0
    await db.commit()
    expired = UserBan(user_id=target.id, task_id="old", reason="临时", status=1)
    from datetime import datetime, timedelta

    expired.expires_at = datetime.now() - timedelta(minutes=1)
    db.add(expired)
    await db.commit()
    count = await task_service.run_auto_unban(db)
    assert count == 1
    refreshed = await _get(db, target.id)
    assert refreshed.status == 1


@pytest.mark.asyncio
async def test_email_preview_confirm_dry_run_and_mask(db):
    admin = await _user(db, "admin", role=1)
    alice = await _user(db, "alice", email="alice@example.com")
    bob = await _user(db, "bob", email="bob@example.com")
    await admin_crud.create_template(
            db, admin_id=admin.id, template_key="welcome", name="欢迎",
            subject="你好 {username}", body="欢迎使用{appName}",
            variables_json=["username", "appName"], is_system=0, status=1,
        )
    task = await task_service.create_preview(
        db,
        admin=admin,
        action="email_send",
        users=[alice, bob],
        matched_count=2,
        target_mode="ids",
        template_key="welcome",
        template_vars={"reason": "测试"},
    )
    assert task.status == "awaiting_confirm"
    assert task.target_count == 2
    assert mask_email("alice@example.com") == "a***@example.com"

    task, _ = await task_service.confirm_task(db, admin=admin, token=await _issue(db, task))
    rounds = 0
    while task.status in ("queued", "running") and rounds < 10:
        result = await task_service.process_tick(db)
        task = await admin_crud.get_task(db, result["taskId"])
        rounds += 1
    assert task.status == "succeeded"
    assert task.success_count == 2
    items, _ = await admin_crud.list_items(db, task.task_id, size=50)
    assert all(i.status == "success" for i in items)
    assert all(i.result_json.get("dryRun") for i in items)
    # 审计/明细不应保存完整邮箱
    assert all(i.recipient_masked == "a***@example.com" or i.recipient_masked == "b***@example.com" for i in items)


async def _issue(db, task):
    token, _ = await confirm_service.issue(
        db, run_id=task.task_id, risk=task.risk_level,
        payload={"kind": "execute_task", "taskId": task.task_id, "previewHash": task.preview_hash},
    )
    return token


async def _get(db, user_id):
    return (
        await db.execute(select(User).where(User.id == user_id))
    ).scalar_one()
