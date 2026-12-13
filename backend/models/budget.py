"""预算管理模型 — 对应 budgets / budget_items / budget_alert_logs 表

口径（见 `scripts/migrate_budget.sql`）：
- 每用户每月一条预算主表行：uk(user_id, year, month)，POST 走 UPSERT（恢复/更新），
  不存在物理删除，删除一律软删 status=0（对齐 records 的软删口径）；
- `total_amount=0` 表示「仅分类预算、不设总额」，总额级进度/预警不参与计算；
- 明细表每预算每分类一行，保存时全量同步（集合外的行软删）；
- 预警留痕表 `item_id=0` 表示总额级（MySQL 唯一索引不约束 NULL，用 0 占位
  才能让 uk_alert_dedup 生效）；
- 金额一律 Decimal（Numeric(10,2)），禁 float 存钱。
"""

from decimal import Decimal

from sqlalchemy import (
    BigInteger, ForeignKey, Index, Integer, Numeric, SmallInteger, String,
)
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, IdMixin, TimestampMixin


class Budget(Base, IdMixin, TimestampMixin):
    """月度预算主表"""
    __tablename__ = "budgets"

    __table_args__ = (
        Index("uk_budget_user_period", "user_id", "year", "month", unique=True),
        Index("uk_budget_ledger_period", "ledger_id", "year", "month", unique=True),
        Index("idx_budget_user_status", "user_id", "status"),
        Index("idx_budget_ledger_status", "ledger_id", "status"),
    )

    user_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="创建人 ID；个人账本必填，家庭创建人删号后置 NULL",
    )
    ledger_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("ledgers.id", ondelete="RESTRICT"),
        nullable=True,
        comment="家庭账本 ID；NULL 表示个人账本",
    )
    creator_name_snapshot: Mapped[str | None] = mapped_column(
        String(50), nullable=True, comment="创建人昵称/用户名快照"
    )
    year: Mapped[int] = mapped_column(SmallInteger, nullable=False, comment="预算年份")
    month: Mapped[int] = mapped_column(SmallInteger, nullable=False, comment="预算月份 1-12")
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), default=0, nullable=False,
        comment="月度总预算；0=仅分类预算",
    )
    note: Mapped[str | None] = mapped_column(String(200), comment="备注")
    status: Mapped[int] = mapped_column(
        Integer, default=1, nullable=False, comment="状态: 0删除 1正常",
    )

    def __repr__(self) -> str:
        return (
            f"<Budget(id={self.id}, user_id={self.user_id}, "
            f"{self.year}-{self.month:02d}, total={self.total_amount})>"
        )


class BudgetItem(Base, IdMixin, TimestampMixin):
    """分类预算明细表"""
    __tablename__ = "budget_items"

    __table_args__ = (
        Index("uk_budget_item_pos", "budget_id", "category_id", unique=True),
        Index("idx_budget_item_budget", "budget_id", "status"),
    )

    budget_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("budgets.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属预算 ID",
    )
    category_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("categories.id", ondelete="RESTRICT"),
        nullable=False,
        comment="分类 ID（仅支出分类）",
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, comment="分类限额")
    # 软删由父行级联语义表达（保存时全量同步），但仍保留独立 status 便于对账
    status: Mapped[int] = mapped_column(
        Integer, default=1, nullable=False, comment="状态: 0删除 1正常"
    )

    def __repr__(self) -> str:
        return f"<BudgetItem(id={self.id}, budget_id={self.budget_id}, amount={self.amount})>"


class BudgetAlertLog(Base, IdMixin, TimestampMixin):
    """预算预警留痕表（P1 预警中心数据源；P0 建表不写入）"""
    __tablename__ = "budget_alert_logs"

    __table_args__ = (
        Index("uk_alert_dedup", "budget_id", "item_id", "alert_level", "user_id", unique=True),
        Index("idx_alert_user_read", "user_id", "read_status"),
        Index("idx_alert_budget", "budget_id"),
        Index("idx_alert_ledger_user", "ledger_id", "user_id", "read_status"),
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="预警接收人 ID；家庭预算按成员分别生成",
    )
    ledger_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("ledgers.id", ondelete="RESTRICT"),
        nullable=True,
        comment="家庭账本 ID；NULL 表示个人预算",
    )
    budget_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("budgets.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属预算 ID",
    )
    item_id: Mapped[int] = mapped_column(
        BigInteger, default=0, nullable=False,
        comment="分类预算行 ID；0=总额级",
    )
    alert_level: Mapped[int] = mapped_column(
        SmallInteger, nullable=False,
        comment="1接近超支(>=80%) 2已超支(>=100%)",
    )
    spent_amount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), default=0, nullable=False, comment="触发时已支出金额（快照）"
    )
    budget_amount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), default=0, nullable=False, comment="触发时限额（快照）"
    )
    message: Mapped[str] = mapped_column(String(200), nullable=False, comment="展示文案")
    read_status: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, comment="0未读 1已读"
    )

    def __repr__(self) -> str:
        return (
            f"<BudgetAlertLog(id={self.id}, budget_id={self.budget_id}, "
            f"item_id={self.item_id}, level={self.alert_level})>"
        )
