"""充值自动记账测试（需求：会员充值到账即生成支出账单）

两层覆盖：
1. 单元级（sqlite 真库）：_auto_record_expense 的分类自动创建 / remark 防重；
2. 集成级（sqlite + monkeypatch 会员延期）：完整支付链路的两条入账路径——
   低风险直入账与「待审批 → 管理员放行」，断言账单恰在钱到账时生成一次。

会员延期（_extend_membership_stmt）是 MySQL 专用 UPSERT（DATE_ADD/NOW），
SQLite 无法执行，故集成用例 monkeypatch 为 no-op——被测对象是自动记账，
不是延期本身（延期语义由 test_membership.py 覆盖）。
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from crud import membership as membership_crud
from crud import recharge as recharge_crud
from models.base import Base
from models.category import Category
from models.record import Record
from models.recharge import RechargeAuditLog, RechargeOrder
from utils.recharge_security import PaymentEvent


@pytest_asyncio.fixture()
async def db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    # _daily_paid_total 用了 MySQL 的 curdate()：给 SQLite 注册等价函数（DB 时钟口径）
    from sqlalchemy import event

    @event.listens_for(engine.sync_engine, "connect")
    def _register_mysql_fns(dbapi_conn, _):
        dbapi_conn.create_function("curdate", 0, lambda: date.today().isoformat())

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[
            Record.__table__, Category.__table__,
            RechargeOrder.__table__, RechargeAuditLog.__table__,
        ])
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _noop(db_, user_id, days):
        return None

    monkeypatch.setattr(membership_crud, "extend_membership_for_recharge", _noop)
    async with maker() as session:
        yield session
    await engine.dispose()


async def _order(db, order_no="RCH20261121001", amount="25.00", status=0):
    row = RechargeOrder(
        order_no=order_no, user_id=1, plan_id="monthly", plan_name="月卡",
        days=30, amount=Decimal(amount), status=status,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db.add(row)
    await db.commit()
    return row


async def _records(db):
    result = await db.execute(select(Record).order_by(Record.id))
    return list(result.scalars())


class TestAutoRecordUnit:
    @pytest.mark.asyncio
    async def test_creates_category_and_record(self, db):
        """无「会员服务」分类时自动创建系统预设分类，并生成支出账单"""
        order = await _order(db)
        record_id = await recharge_crud._auto_record_expense(db, order)
        assert record_id is not None

        record = (await _records(db))[0]
        assert record.type == 0 and record.amount == Decimal("25.00")
        assert record.remark == f"会员充值（订单 {order.order_no}）"
        assert record.date == date.today() and record.status == 1

        cats = (await db.execute(
            select(Category).where(Category.name == "会员服务")
        )).scalars().all()
        assert len(cats) == 1
        assert cats[0].type == 0 and cats[0].user_id is None   # 系统预设支出分类

    @pytest.mark.asyncio
    async def test_reuses_existing_category(self, db):
        """分类已存在：复用而不是再建一个同名分类"""
        db.add(Category(id=1, user_id=None, name="会员服务", type=0, sort_order=90, status=1))
        await db.commit()
        order = await _order(db)
        await recharge_crud._auto_record_expense(db, order)

        cats = (await db.execute(
            select(Category).where(Category.name == "会员服务")
        )).scalars().all()
        assert len(cats) == 1

    @pytest.mark.asyncio
    async def test_dedup_same_order(self, db):
        """同订单重复记账（回调重放/放行重试）：第二次跳过，账单仍只有一条"""
        order = await _order(db)
        first = await recharge_crud._auto_record_expense(db, order)
        second = await recharge_crud._auto_record_expense(db, order)
        assert first is not None and second is None
        assert len(await _records(db)) == 1


class TestPaymentFlowIntegration:
    """完整链路：账单恰在「钱到账」时生成一次（待审批路径在放行时才生成）"""

    async def _apply(self, db, order, amount=None):
        event = PaymentEvent(order_no=order.order_no,
                             amount=str(order.amount), status="success")
        return await recharge_crud.apply_payment_callback(db, event, ip=None)

    async def _count_by_order(self, db, order_no):
        return len([r for r in await _records(db)
                    if r.remark == f"会员充值（订单 {order_no}）"])

    @pytest.mark.asyncio
    async def test_low_risk_payment_records_once(self, db, monkeypatch):
        """低风险直入账：1 条账单；重复回调幂等应答且不重复记账"""
        monkeypatch.setattr(recharge_crud, "RECHARGE_MANUAL_REVIEW_AMOUNT", "99999")
        monkeypatch.setattr(recharge_crud, "RECHARGE_DAILY_REVIEW_AMOUNT", "99999")
        order = await _order(db)

        ok, msg, row = await self._apply(db, order)
        assert ok and row.status == recharge_crud.STATUS_PAID
        assert await self._count_by_order(db, order.order_no) == 1

        # 重复回调：终态幂等应答，不再记账
        ok2, msg2, row2 = await self._apply(db, order)
        assert ok2 and row2.status == recharge_crud.STATUS_PAID
        assert await self._count_by_order(db, order.order_no) == 1

    @pytest.mark.asyncio
    async def test_pending_review_records_on_approve_only(self, db, monkeypatch):
        """大额风控拦截：支付成功但不记账；管理员放行时才生成账单"""
        monkeypatch.setattr(recharge_crud, "RECHARGE_MANUAL_REVIEW_AMOUNT", "1")
        monkeypatch.setattr(recharge_crud, "RECHARGE_DAILY_REVIEW_AMOUNT", "99999")
        order = await _order(db)

        ok, msg, row = await self._apply(db, order)
        assert ok and row.status == recharge_crud.STATUS_PENDING_REVIEW
        assert await self._count_by_order(db, order.order_no) == 0   # 钱未放行，不记

        ok2, msg2 = await recharge_crud.approve_order(db, row.id, admin_id=9, note=None, ip=None)
        assert ok2
        assert await self._count_by_order(db, order.order_no) == 1   # 放行即记账

        # 放行重试被状态机挡住（仅待审批可通过），不会二次记账
        ok3, _ = await recharge_crud.approve_order(db, row.id, admin_id=9, note=None, ip=None)
        assert not ok3
        assert await self._count_by_order(db, order.order_no) == 1

    @pytest.mark.asyncio
    async def test_reject_never_records(self, db, monkeypatch):
        """拒绝放行：不产生账单"""
        monkeypatch.setattr(recharge_crud, "RECHARGE_MANUAL_REVIEW_AMOUNT", "1")
        monkeypatch.setattr(recharge_crud, "RECHARGE_DAILY_REVIEW_AMOUNT", "99999")
        order = await _order(db)
        _, _, row = await self._apply(db, order)

        ok, _ = await recharge_crud.reject_order(db, row.id, admin_id=9, reason="演示拒绝", ip=None)
        assert ok
        assert await self._count_by_order(db, order.order_no) == 0
