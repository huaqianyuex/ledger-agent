"""资金留痕与行锁加固（P0-3 / P0-4）回归

两个不变量：
1. **审计留痕不能被删号带走**：`recharge_orders` / `recharge_audit_logs` 对 users 是
   `ON DELETE CASCADE`，删用户会把「钱收过」的订单与审计一起删除。故
   `crud.admin.delete_user_cascade` 在物理删除前先做资金闸门：存在 已支付/待审批
   订单 → 400 且一条 DELETE 都不执行；只有未支付/已关闭等无资金订单时才放行。
2. **懒关闭的查询必须有索引兜底**：`_close_expired_orders` 在读路径上跑
   `WHERE status=? AND expires_at<=NOW() FOR UPDATE`，缺索引会退化成全表扫描 +
   全表行锁。此处断言模型声明了对应的两条索引（纯元数据断言，不需要真库）。
"""

import pytest
from fastapi import HTTPException

from crud import admin as admin_crud
from crud.recharge import STATUS_PAID, STATUS_PENDING_REVIEW
from models.recharge import RechargeOrder


class _ScalarResult:
    """最小结果桩：只实现 delete_user_cascade 用到的 scalar_one()"""

    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value


class _RowcountResult:
    """最小结果桩：DELETE 的 rowcount"""

    def __init__(self, rowcount: int = 1):
        self.rowcount = rowcount


class RecordingDB:
    """假 AsyncSession：首条查询返回预置的资金订单数，其余记为 DELETE 并全部记录 SQL"""

    def __init__(self, blocking_orders: int):
        self.blocking_orders = blocking_orders
        self.statements: list[str] = []
        self.committed = False
        self.orm_deleted: list[object] = []

    async def execute(self, stmt):
        text = str(stmt)
        self.statements.append(text)
        if len(self.statements) == 1:          # 资金闸门查询
            return _ScalarResult(self.blocking_orders)
        if len(self.statements) == 2:          # 家庭 Owner 闸门查询
            return _ScalarResult(0)
        return _RowcountResult(1)              # DELETE / UPDATE

    async def delete(self, obj):
        """ORM 级删除（本项目 crud 走 Core delete，记录以防未来改写路径）"""
        self.orm_deleted.append(obj)

    async def commit(self):
        self.committed = True

    @property
    def delete_statements(self) -> list[str]:
        return [s for s in self.statements if s.lower().lstrip().startswith("delete")]


class TestDeleteUserFundGate:
    @pytest.mark.asyncio
    async def test_blocks_delete_when_paid_order_exists(self):
        """有已支付订单 → 400，且一条 DELETE 都没发、事务未提交（留痕必须保住）"""
        db = RecordingDB(blocking_orders=1)
        with pytest.raises(HTTPException) as exc:
            await admin_crud.delete_user_cascade(db, user_id=7)
        assert exc.value.status_code == 400
        assert "已支付或待审批订单" in exc.value.detail
        assert db.delete_statements == [], f"不应执行任何 DELETE，实际：{db.delete_statements}"
        assert db.orm_deleted == []
        assert db.committed is False, "拦截路径不应提交事务"

    @pytest.mark.asyncio
    async def test_gate_query_counts_paid_and_pending_review(self):
        """闸门查询落在 recharge_orders 的 status 上（常量口径与模型注释一致）"""
        db = RecordingDB(blocking_orders=0)
        await admin_crud.delete_user_cascade(db, user_id=7)
        gate_sql = db.statements[0].lower()
        assert "recharge_orders" in gate_sql and "status" in gate_sql
        # 常量数值是 DDL/模型注释的契约：1=待审批（钱已收待放行） 2=已支付（已入账）
        assert (STATUS_PENDING_REVIEW, STATUS_PAID) == (1, 2)

    @pytest.mark.asyncio
    async def test_allows_delete_when_no_paid_order(self):
        """只有未支付/已关闭订单（闸门计数为 0）→ 正常按 子表→主表 顺序删除并提交"""
        db = RecordingDB(blocking_orders=0)
        await admin_crud.delete_user_cascade(db, user_id=7)
        delete_sql = " | ".join(db.delete_statements).lower()
        assert db.delete_statements, "闸门放行后必须执行删除"
        assert "records" in delete_sql and "categories" in delete_sql and "users" in delete_sql
        assert db.committed is True


class TestRechargeOrderIndexes:
    def test_status_and_expiry_indexes_declared(self):
        """_close_expired_orders 的两条过滤路径都要有索引，否则行锁随表体积放大"""
        indexes = {idx.name: [c.name for c in idx.columns] for idx in RechargeOrder.__table__.indexes}
        assert "idx_recharge_user_status" in indexes, f"实际索引：{sorted(indexes)}"
        assert indexes["idx_recharge_user_status"] == ["user_id", "status"]
        assert "idx_recharge_status_expires" in indexes, f"实际索引：{sorted(indexes)}"
        assert indexes["idx_recharge_status_expires"] == ["status", "expires_at"]
