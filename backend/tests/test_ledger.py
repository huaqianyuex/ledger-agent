"""家庭共享账本回归测试 — SQLite 真库验证作用域、权限、邀请、复制与统计隔离。"""

from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ai import context as ai_context
from crud import admin as admin_crud
from crud import ledger as ledger_crud
from models.base import Base
from models.budget import Budget
from models.category import Category
from models.ledger import LedgerMember
from models.record import Record
from models.user import User
from schemas.budget import BudgetItemIn, BudgetUpsertIn
from schemas.ledger import LedgerCreateIn, LedgerInviteAcceptIn, LedgerTransferIn
from schemas.record import RecordUpdate
from services import budget as budget_service
from services import ledger as ledger_service
from services import record as record_service
from services import statistics as statistics_service
from services import ledger_scope as ledger_scope_service
from services.ledger_scope import resolve_ledger_scope


@pytest_asyncio.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


@pytest.fixture(autouse=True)
def _enable_family(monkeypatch):
    monkeypatch.setattr(ledger_scope_service, "FAMILY_LEDGER_ENABLED", True)
    monkeypatch.setattr(ledger_service, "FAMILY_LEDGER_ENABLED", True)
    ledger_service.invite_create_rate_limiter._hits.clear()
    ledger_service.invite_accept_rate_limiter._hits.clear()
    yield
    ledger_service.invite_create_rate_limiter._hits.clear()
    ledger_service.invite_accept_rate_limiter._hits.clear()


async def _seed_users(db):
    db.add_all([
        User(id=1, username="owner", nickname="Owner", password="x", role=0, status=1),
        User(id=2, username="member", nickname="Member", password="x", role=0, status=1),
        User(id=3, username="outsider", nickname="Outsider", password="x", role=0, status=1),
    ])
    await db.flush()


async def _seed_categories(db):
    db.add_all([
        Category(id=1, user_id=None, ledger_id=None, name="餐饮", type=0, status=1),
        Category(id=2, user_id=1, ledger_id=None, name="宠物", type=0, status=1),
    ])
    await db.flush()


@pytest.mark.asyncio
async def test_create_ledger_copies_selected_months_and_is_idempotent(db):
    await _seed_users(db)
    await _seed_categories(db)
    db.add_all([
        Record(id=1, user_id=1, category_id=1, type=0, amount=Decimal("10.00"),
               date=date(2026, 1, 1), status=1),
        Record(id=2, user_id=1, category_id=2, type=0, amount=Decimal("20.00"),
               date=date(2026, 1, 2), status=1),
        Record(id=3, user_id=1, category_id=1, type=0, amount=Decimal("30.00"),
               date=date(2026, 2, 1), status=1),
        Record(id=4, user_id=1, category_id=1, type=0, amount=Decimal("40.00"),
               date=date(2026, 1, 3), status=0),
    ])
    await db.commit()

    body = LedgerCreateIn(name="我们家", copyMonths=["2026-01"], clientRequestId="req-1")
    ledger, copied_records, copied_categories = await ledger_service.create_ledger(db, 1, body)
    assert copied_records == 2
    assert copied_categories == 1
    assert ledger.owner_id == 1

    rows = (await db.execute(select(Record).where(Record.ledger_id == ledger.id))).scalars().all()
    assert {r.copied_from_record_id for r in rows} == {1, 2}
    assert {r.category_id for r in rows} == {1, 3}

    again, again_records, _ = await ledger_service.create_ledger(db, 1, body)
    assert again.id == ledger.id
    assert again_records == 2
    total = (await db.execute(select(Record).where(Record.ledger_id == ledger.id))).scalars().all()
    assert len(total) == 2


@pytest.mark.asyncio
async def test_invite_approval_and_record_permissions(db):
    await _seed_users(db)
    await _seed_categories(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    owner_scope = await resolve_ledger_scope(db, 1, ledger.id)

    invite, code = await ledger_service.create_invite(db, owner_scope)
    await ledger_service.accept_invite(db, 2, LedgerInviteAcceptIn(code=code))
    await ledger_service.approve_invite(db, owner_scope, invite.id)
    member = await ledger_crud.get_membership(db, ledger.id, 2)
    assert member.status == 1 and member.role == 3

    db.add(Record(id=10, user_id=2, ledger_id=ledger.id, category_id=1, type=0,
                  amount=Decimal("18.00"), date=date(2026, 1, 1), status=1))
    await db.commit()

    await record_service.update_record(
        db, 2, 10, RecordUpdate(amount=Decimal("20.00"))
    )
    await record_service.update_record(
        db, 1, 10, RecordUpdate(remark="Owner 修改")
    )

    db.add(LedgerMember(id=20, ledger_id=ledger.id, user_id=3, role=3, status=1))
    await db.commit()
    with pytest.raises(HTTPException) as exc:
        await record_service.update_record(
            db, 3, 10, RecordUpdate(amount=Decimal("99.00"))
        )
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as exc:
        await resolve_ledger_scope(db, 3, ledger.id + 100)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_regenerate_invite_invalidates_old_code(db):
    await _seed_users(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    owner_scope = await resolve_ledger_scope(db, 1, ledger.id)
    old_invite, old_code = await ledger_service.create_invite(db, owner_scope)

    new_invite, new_code = await ledger_service.regenerate_invite(db, owner_scope, old_invite.id)
    assert new_code != old_code
    assert new_invite.id != old_invite.id
    assert old_invite.status == 3

    with pytest.raises(HTTPException) as exc:
        await ledger_service.accept_invite(db, 2, LedgerInviteAcceptIn(code=old_code))
    assert exc.value.status_code == 400

    await ledger_service.accept_invite(db, 2, LedgerInviteAcceptIn(code=new_code))
    pending = await ledger_crud.get_invite_by_id(db, new_invite.id)
    assert pending.status == 1 and pending.used_by == 2


@pytest.mark.asyncio
async def test_create_and_regenerate_invite_reject_when_members_at_limit(db, monkeypatch):
    """成员达上限时 create/regenerate 均预检拒绝（上限不再只在 accept/approve 才拒）。"""
    await _seed_users(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    owner_scope = await resolve_ledger_scope(db, 1, ledger.id)
    monkeypatch.setattr(ledger_service, "FAMILY_LEDGER_MAX_MEMBERS", 2)

    invite, _code = await ledger_service.create_invite(db, owner_scope)  # 1 名成员，未达上限

    db.add(LedgerMember(ledger_id=ledger.id, user_id=2, role=3, status=1))
    await db.commit()

    with pytest.raises(HTTPException) as exc:
        await ledger_service.create_invite(db, owner_scope)
    assert exc.value.status_code == 400
    assert exc.value.detail == "家庭成员数已达上限"
    with pytest.raises(HTTPException) as exc:
        await ledger_service.regenerate_invite(db, owner_scope, invite.id)
    assert exc.value.status_code == 400
    assert exc.value.detail == "家庭成员数已达上限"

    # 达上限后不再签发新码：库里仍只有最初那一条邀请
    rows = await ledger_crud.list_invites(db, ledger.id)
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_create_invite_retries_on_code_collision(db, monkeypatch):
    """code_hash 撞唯一约束时换新码重试，最终成功且只落一行邀请。"""
    await _seed_users(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    owner_scope = await resolve_ledger_scope(db, 1, ledger.id)

    real_create = ledger_crud.create_invite_row
    calls = {"n": 0}

    async def colliding_create(session, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise IntegrityError("INSERT", {}, Exception("uk_ledger_invite_code duplicate"))
        return await real_create(session, **kwargs)

    monkeypatch.setattr(ledger_crud, "create_invite_row", colliding_create)

    ledger_id = ledger.id  # create_invite 内部碰撞回滚会 expire ledger，先取快照
    invite, code = await ledger_service.create_invite(db, owner_scope)
    assert calls["n"] == 3  # 前两次碰撞后换码重试
    by_hash = await ledger_crud.get_invite_by_hash(db, ledger_service._invite_hash(code))
    assert by_hash is not None and by_hash.id == invite.id
    assert len(await ledger_crud.list_invites(db, ledger_id)) == 1


@pytest.mark.asyncio
async def test_create_invite_returns_409_when_collision_persistent(db, monkeypatch):
    """连续碰撞重试耗尽 → 409 而非未捕获 500，且半成品已回滚。"""
    await _seed_users(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    owner_scope = await resolve_ledger_scope(db, 1, ledger.id)

    async def always_colliding(session, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("uk_ledger_invite_code duplicate"))

    monkeypatch.setattr(ledger_crud, "create_invite_row", always_colliding)
    ledger_id = ledger.id  # 调用前取快照：create_invite 内部回滚会 expire ledger

    with pytest.raises(HTTPException) as exc:
        await ledger_service.create_invite(db, owner_scope)
    assert exc.value.status_code == 409
    assert await ledger_crud.list_invites(db, ledger_id) == []


@pytest.mark.asyncio
async def test_accept_invite_rejects_banned_user(db):
    await _seed_users(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    owner_scope = await resolve_ledger_scope(db, 1, ledger.id)
    _invite, code = await ledger_service.create_invite(db, owner_scope)

    member = (await db.execute(select(User).where(User.id == 2))).scalar_one()
    member.status = 0
    await db.commit()

    with pytest.raises(HTTPException) as exc:
        await ledger_service.accept_invite(db, 2, LedgerInviteAcceptIn(code=code))
    assert exc.value.status_code == 400
    assert await ledger_crud.get_membership(db, ledger.id, 2) is None


@pytest.mark.asyncio
async def test_approve_invite_rejects_banned_user(db):
    await _seed_users(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    owner_scope = await resolve_ledger_scope(db, 1, ledger.id)
    invite, code = await ledger_service.create_invite(db, owner_scope)
    await ledger_service.accept_invite(db, 2, LedgerInviteAcceptIn(code=code))

    member = (await db.execute(select(User).where(User.id == 2))).scalar_one()
    member.status = 0
    await db.commit()

    with pytest.raises(HTTPException) as exc:
        await ledger_service.approve_invite(db, owner_scope, invite.id)
    assert exc.value.status_code == 400
    assert await ledger_crud.get_membership(db, ledger.id, 2) is None


@pytest.mark.asyncio
async def test_revoke_pending_invite_marks_revoked_not_rejected(db):
    await _seed_users(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    owner_scope = await resolve_ledger_scope(db, 1, ledger.id)
    invite, code = await ledger_service.create_invite(db, owner_scope)
    await ledger_service.accept_invite(db, 2, LedgerInviteAcceptIn(code=code))
    assert invite.status == 1  # accept 后进入待审批

    await ledger_service.revoke_invite(db, owner_scope, invite.id)
    assert invite.status == 3  # 撤销而非拒绝（拒绝仅用于审批流）

    with pytest.raises(HTTPException) as exc:
        await ledger_service.approve_invite(db, owner_scope, invite.id)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_create_ledger_survives_unique_key_race(db, monkeypatch):
    """并发携带相同 client_request_id：IntegrityError 后回滚并按幂等路径返回既有账本。

    模拟竞态窗口：第一次 find_create_request 查不到（竞争者尚未提交可见），
    插入触发唯一键冲突；回滚后重查命中既有账本，按幂等返回。
    """
    await _seed_users(db)
    await _seed_categories(db)
    db.add(Record(id=1, user_id=1, category_id=1, type=0, amount=Decimal("10.00"),
                  date=date(2026, 1, 1), status=1))
    await db.commit()

    # 竞争者已插入同请求账本（但对本次事务不可见——模拟未提交窗口）
    await ledger_crud.create_ledger_row(
        db, name="我们家", owner_id=1, created_by=1, create_request_id="req-race"
    )
    await db.commit()
    existing = await ledger_crud.find_create_request(db, 1, "req-race")

    async def raising_create(db, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("duplicate key"))

    find_create_request_orig = ledger_crud.find_create_request

    async def racing_find(session, user_id, request_id):
        if request_id == "req-race" and not racing_find.seen:
            racing_find.seen = True
            return None  # 竞态窗口：查不到
        return await find_create_request_orig(session, user_id, request_id)

    racing_find.seen = False

    monkeypatch.setattr(ledger_crud, "find_create_request", racing_find)
    monkeypatch.setattr(ledger_crud, "create_ledger_row", raising_create)

    body = LedgerCreateIn(name="我们家", copyMonths=["2026-01"], clientRequestId="req-race")
    ledger, copied_records, _ = await ledger_service.create_ledger(db, 1, body)
    assert ledger.id == existing.id
    assert copied_records == 0  # 幂等路径回读既有账本的复制记录数（预插入账本无复制记录）


@pytest.mark.asyncio
async def test_statistics_and_budget_are_ledger_scoped(db):
    await _seed_users(db)
    await _seed_categories(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    db.add_all([
        Record(id=1, user_id=1, ledger_id=None, category_id=1, type=0,
               amount=Decimal("100.00"), date=date(2026, 1, 1), status=1),
        Record(id=2, user_id=1, ledger_id=ledger.id, category_id=1, type=0,
               amount=Decimal("20.00"), date=date(2026, 1, 1), status=1),
        Record(id=3, user_id=2, ledger_id=ledger.id, category_id=1, type=0,
               amount=Decimal("30.00"), date=date(2026, 1, 2), status=1),
    ])
    await db.commit()

    personal = await statistics_service.monthly_summary(db, 1, 2026, 1)
    family = await statistics_service.monthly_summary(db, 1, 2026, 1, ledger.id)
    assert personal["totalExpense"] == Decimal("100.00")
    assert family["totalExpense"] == Decimal("50.00")

    view = await budget_service.upsert_budget(
        db, 1,
        BudgetUpsertIn(year=2026, month=1, totalAmount=40,
                       items=[BudgetItemIn(categoryId=1, amount=40)]),
        ledger.id,
    )
    assert view["totalSpent"] == Decimal("50.00")
    assert view["totalLevel"] == 2


@pytest.mark.asyncio
async def test_owner_transfer_leave_and_dissolve_keep_records(db):
    await _seed_users(db)
    await _seed_categories(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    db.add(LedgerMember(ledger_id=ledger.id, user_id=2, role=3, status=1))
    db.add(Record(id=1, user_id=2, ledger_id=ledger.id, category_id=1, type=0,
                  amount=Decimal("10.00"), date=date(2026, 1, 1), status=1))
    await db.commit()

    owner_scope = await resolve_ledger_scope(db, 1, ledger.id)
    await ledger_service.transfer_owner(db, owner_scope, LedgerTransferIn(targetUserId=2))
    old_owner = await ledger_crud.get_membership(db, ledger.id, 1)
    new_owner = await ledger_crud.get_membership(db, ledger.id, 2)
    assert old_owner.role == 2 and new_owner.role == 1

    old_owner_scope = await resolve_ledger_scope(db, 1, ledger.id)
    await ledger_service.leave_ledger(db, old_owner_scope)
    new_owner_scope = await resolve_ledger_scope(db, 2, ledger.id)
    await ledger_service.dissolve_ledger(db, new_owner_scope)

    rec = (await db.execute(select(Record).where(Record.id == 1))).scalar_one()
    assert rec.ledger_id == ledger.id and rec.status == 1
    with pytest.raises(HTTPException):
        await resolve_ledger_scope(db, 2, ledger.id)


@pytest.mark.asyncio
async def test_admin_delete_user_preserves_shared_records(db):
    await _seed_users(db)
    await _seed_categories(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    db.add(LedgerMember(ledger_id=ledger.id, user_id=2, role=3, status=1))
    db.add(Record(id=1, user_id=2, ledger_id=ledger.id, category_id=1, type=0,
                  amount=Decimal("10.00"), date=date(2026, 1, 1), status=1))
    await db.commit()

    await admin_crud.delete_user_cascade(db, 2)
    rec = (await db.execute(select(Record).where(Record.id == 1))).scalar_one()
    assert rec.user_id is None and rec.ledger_id == ledger.id

    with pytest.raises(HTTPException) as exc:
        await admin_crud.delete_user_cascade(db, 1)
    assert exc.value.status_code == 400




@pytest.mark.asyncio
async def test_family_budget_survives_two_ledgers_same_period(db):
    """同月为两个家庭账本各设预算不得撞 uk_budget_user_period。

    budgets 表同时挂着 uk_budget_user_period(user_id, year, month) 与
    uk_budget_ledger_period(ledger_id, year, month)；家庭行若写入创建人
    user_id，旧键会先于新键撞唯一约束。复现路径：用户加入 L1、L2 两个家庭，
    同月分别设预算；修复口径是家庭行 user_id 留 NULL（SQL/MySQL 唯一索引
    均不约束多 NULL），个人路径不受影响。
    """
    await _seed_users(db)
    await _seed_categories(db)
    l1, _, _ = await ledger_service.create_ledger(db, 1, LedgerCreateIn(name="L1"))
    l2, _, _ = await ledger_service.create_ledger(db, 1, LedgerCreateIn(name="L2"))

    body = BudgetUpsertIn(
        year=2026, month=1, totalAmount=100,
        items=[BudgetItemIn(categoryId=1, amount=100)],
    )
    view1 = await budget_service.upsert_budget(db, 1, body, l1.id)
    view2 = await budget_service.upsert_budget(db, 1, body, l2.id)
    assert view1["totalAmount"] == Decimal("100.00")
    assert view2["totalAmount"] == Decimal("100.00")

    rows = (await db.execute(select(Budget))).scalars().all()
    assert {r.ledger_id for r in rows} == {l1.id, l2.id}
    assert all(r.user_id is None for r in rows)


@pytest.mark.asyncio
async def test_family_ai_context_uses_family_aggregate(db):
    await _seed_users(db)
    await _seed_categories(db)
    ledger, _, _ = await ledger_service.create_ledger(
        db, 1, LedgerCreateIn(name="我们家")
    )
    today = date.today().replace(day=1)
    db.add_all([
        Record(id=1, user_id=1, ledger_id=None, category_id=1, type=0,
               amount=Decimal("100.00"), date=today, status=1),
        Record(id=2, user_id=1, ledger_id=ledger.id, category_id=1, type=0,
               amount=Decimal("20.00"), date=today, status=1),
    ])
    await db.commit()

    ctx = await ai_context.build_user_context(db, 1, ledger.id)
    assert ctx["total_expense"] == 20.0
    block = await ai_context.build_finance_block(db, 1, ledger.id)
    assert "家庭账本" in block
