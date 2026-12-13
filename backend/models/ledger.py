"""家庭共享账本模型 — ledgers / ledger_members / ledger_invites / ledger_audit_logs

口径：
- 个人账本不建主表行，业务表 ``ledger_id IS NULL`` 即个人账本；
- 家庭账本成员关系与邀请审批全部落 MySQL，不使用进程内状态；
- Owner 转让、退出、解散均保留共享业务数据，账本解散采用软删；
- 邀请码只保存 SHA-256 哈希，完整邀请码仅在创建时返回一次。
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    CHAR,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, IdMixin, TimestampMixin


class Ledger(Base, IdMixin, TimestampMixin):
    """家庭账本主表"""

    __tablename__ = "ledgers"
    __table_args__ = (
        UniqueConstraint("created_by", "create_request_id", name="uk_ledger_create_request"),
        Index("idx_ledger_owner_status", "owner_id", "status"),
    )

    name: Mapped[str] = mapped_column(String(50), nullable=False, comment="家庭账本名称")
    owner_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        comment="当前 Owner；转让时更新，Owner 删号前须先转让或解散",
    )
    status: Mapped[int] = mapped_column(Integer, default=1, nullable=False, comment="1生效 0已解散")
    created_by: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="创建人；删号后置 NULL",
    )
    create_request_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="创建幂等键；NULL 表示未启用"
    )

    def __repr__(self) -> str:
        return f"<Ledger(id={self.id}, name='{self.name}', owner_id={self.owner_id})>"


class LedgerMember(Base, IdMixin):
    """家庭成员关系表"""

    __tablename__ = "ledger_members"
    __table_args__ = (
        UniqueConstraint("ledger_id", "user_id", name="uk_ledger_member"),
        Index("idx_ledger_member_user_status", "user_id", "status"),
    )

    ledger_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("ledgers.id", ondelete="CASCADE"),
        nullable=False,
        comment="家庭账本 ID",
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="成员用户 ID",
    )
    role: Mapped[int] = mapped_column(Integer, default=3, nullable=False, comment="1 Owner 2管理员 3成员")
    status: Mapped[int] = mapped_column(Integer, default=1, nullable=False, comment="1有效 0已退出/移除")
    joined_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="加入时间"
    )
    left_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="退出时间")

    def __repr__(self) -> str:
        return f"<LedgerMember(ledger_id={self.ledger_id}, user_id={self.user_id}, role={self.role})>"


class LedgerInvite(Base, IdMixin):
    """家庭邀请码与审批记录表"""

    __tablename__ = "ledger_invites"
    __table_args__ = (
        UniqueConstraint("code_hash", name="uk_ledger_invite_code"),
        Index("idx_ledger_invite_pending", "ledger_id", "status", "expires_at"),
    )

    ledger_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("ledgers.id", ondelete="CASCADE"),
        nullable=False,
        comment="目标家庭账本 ID",
    )
    code_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False, comment="邀请码 SHA-256")
    code_prefix: Mapped[str] = mapped_column(String(8), nullable=False, comment="邀请码展示前缀")
    created_by: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="邀请发起人",
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="过期时间")
    status: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False,
        comment="0有效 1待审批 2已使用 3已撤销 4已过期 5已拒绝",
    )
    used_by: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="提交申请的用户",
    )
    approved_by: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="审批人",
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="审批时间")

    def __repr__(self) -> str:
        return f"<LedgerInvite(id={self.id}, ledger_id={self.ledger_id}, status={self.status})>"


class LedgerAuditLog(Base, IdMixin):
    """家庭账本审计日志（只追加）"""

    __tablename__ = "ledger_audit_logs"
    __table_args__ = (
        Index("idx_ledger_audit_ledger_time", "ledger_id", "created_at"),
    )

    ledger_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("ledgers.id", ondelete="CASCADE"),
        nullable=False,
        comment="家庭账本 ID",
    )
    actor_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="操作人；删号后置 NULL",
    )
    action: Mapped[str] = mapped_column(String(40), nullable=False, comment="操作动作")
    target_type: Mapped[str | None] = mapped_column(String(20), nullable=True, comment="操作对象类型")
    target_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="操作对象 ID")
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="结构化详情")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="操作时间"
    )
