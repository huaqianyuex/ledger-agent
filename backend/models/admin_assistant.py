"""管理助手模型 — 批量任务 / 明细 / 审计 / 模板 / 权限 / 封禁记录

设计口径（对应规划 §3.3）：

- 审计表不建 ``users`` 外键：管理员被删除时仍要保留“谁在何时做了什么”；
- ``admin_tasks.status`` 是任务状态机唯一真源，明细状态只描述单个目标；
- 邮箱只存脱敏值与哈希，明文只在发信瞬间从 ``users.email`` 读取；
- ``user_bans`` 保证同一用户至多一条 ``status=1`` 记录（service 层保证，
  MySQL 没有部分唯一索引）。
"""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    CHAR,
    DateTime,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, IdMixin, TimestampMixin


class AdminTask(Base, IdMixin, TimestampMixin):
    """一次批量操作任务"""

    __tablename__ = "admin_tasks"

    __table_args__ = (
        UniqueConstraint("task_id", name="uk_admin_task_id"),
        UniqueConstraint("idempotency_key", name="uk_admin_task_idem"),
        Index("idx_admin_task_pick", "status", "next_retry_at"),
        Index("idx_admin_task_admin_time", "admin_id", "created_at"),
        Index("idx_admin_task_action_time", "action", "created_at"),
    )

    task_id: Mapped[str] = mapped_column(String(40), nullable=False, comment="对外任务 ID：at_{ms}_{rand}")
    admin_id: Mapped[int] = mapped_column(BigInteger, nullable=False, comment="发起管理员 ID（不建外键）")
    admin_username: Mapped[str] = mapped_column(String(50), nullable=False, comment="发起人用户名快照")
    action: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="email_send/user_ban/user_unban"
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="draft",
        comment="draft/awaiting_confirm/queued/running/cancel_requested/cancelled/succeeded/partial/failed/expired",
    )
    params_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, comment="冻结参数")
    content_snapshot: Mapped[str | None] = mapped_column(Text, comment="冻结的邮件主题/正文模板")
    preview_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, comment="预览摘要（脱敏）")
    preview_hash: Mapped[str | None] = mapped_column(CHAR(64), comment="预览哈希")
    risk_level: Mapped[str] = mapped_column(String(16), nullable=False, default="admin_low")
    target_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cancelled_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="任务级恢复/重试轮次")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, comment="worker 租约到期")
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, comment="任务级退避重试时间")
    idempotency_key: Mapped[str | None] = mapped_column(String(64), comment="确认幂等键")
    retry_of_task_id: Mapped[str | None] = mapped_column(String(40), comment="重试/补偿来源任务")
    error_code: Mapped[str | None] = mapped_column(String(40))
    error_message: Mapped[str | None] = mapped_column(String(500))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    def __repr__(self) -> str:
        return f"<AdminTask(task_id='{self.task_id}', action='{self.action}', status='{self.status}')>"


class AdminTaskItem(Base, IdMixin, TimestampMixin):
    """批量任务里的单个目标"""

    __tablename__ = "admin_task_items"

    __table_args__ = (
        UniqueConstraint("task_id", "user_id", name="uk_admin_item"),
        UniqueConstraint("dedup_key", name="uk_admin_item_dedup"),
        Index("idx_admin_item_task_status", "task_id", "status"),
        Index("idx_admin_item_user_time", "user_id", "created_at"),
    )

    task_id: Mapped[str] = mapped_column(String(40), nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    username_snapshot: Mapped[str | None] = mapped_column(String(50))
    recipient_masked: Mapped[str | None] = mapped_column(String(120), comment="脱敏邮箱")
    recipient_hash: Mapped[str | None] = mapped_column(String(64), comment="邮箱哈希")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending",
        comment="pending/success/failed/skipped/cancelled",
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(40))
    error_message: Mapped[str | None] = mapped_column(String(500))
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    dedup_key: Mapped[str | None] = mapped_column(String(160), comment="同日同模板同用户去重键")
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)

    def __repr__(self) -> str:
        return f"<AdminTaskItem(task_id='{self.task_id}', user_id={self.user_id}, status='{self.status}')>"


class AdminOperationLog(Base, IdMixin):
    """管理助手操作日志 — append-only，不提供修改/删除接口"""

    __tablename__ = "admin_operation_logs"

    __table_args__ = (
        Index("idx_admin_log_task", "task_id", "id"),
        Index("idx_admin_log_admin_time", "admin_id", "created_at"),
        Index("idx_admin_log_action_time", "action", "created_at"),
    )

    task_id: Mapped[str | None] = mapped_column(String(40))
    admin_id: Mapped[int | None] = mapped_column(BigInteger, comment="系统动作为 NULL")
    admin_username: Mapped[str | None] = mapped_column(String(50))
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    phase: Mapped[str] = mapped_column(String(24), nullable=False)
    target_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    detail_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(255))
    request_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<AdminOperationLog(action='{self.action}', phase='{self.phase}')>"


class AdminEmailTemplate(Base, IdMixin, TimestampMixin):
    """邮件模板 — 固定模板 + 白名单变量，不允许自由正文"""

    __tablename__ = "admin_email_templates"

    __table_args__ = (
        UniqueConstraint("template_key", name="uk_admin_template_key"),
        Index("idx_admin_template_status", "status"),
    )

    template_key: Mapped[str] = mapped_column(String(64), nullable=False, comment="唯一 slug")
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    variables_json: Mapped[list[Any] | None] = mapped_column(JSON, comment="允许变量列表")
    is_system: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, comment="1启用 0停用")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[int | None] = mapped_column(BigInteger)
    updated_by: Mapped[int | None] = mapped_column(BigInteger)

    def __repr__(self) -> str:
        return f"<AdminEmailTemplate(key='{self.template_key}', status={self.status})>"


class AdminPermission(Base, IdMixin):
    """管理员工具级权限"""

    __tablename__ = "admin_permissions"

    __table_args__ = (
        UniqueConstraint("admin_id", "permission_key", name="uk_admin_permission"),
        Index("idx_admin_permission_admin", "admin_id"),
    )

    admin_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    permission_key: Mapped[str] = mapped_column(String(64), nullable=False)
    granted_by: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<AdminPermission(admin_id={self.admin_id}, key='{self.permission_key}')>"


class UserBan(Base, IdMixin, TimestampMixin):
    """封禁记录 — 支持临时封禁与自动解封"""

    __tablename__ = "user_bans"

    __table_args__ = (
        Index("idx_user_ban_user_status", "user_id", "status"),
        Index("idx_user_ban_status_expire", "status", "expires_at"),
    )

    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    task_id: Mapped[str | None] = mapped_column(String(40))
    reason: Mapped[str | None] = mapped_column(String(200))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, comment="NULL=永久")
    status: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=1,
        comment="1生效 2手动解封 3到期解封 4被新封禁覆盖",
    )
    created_by: Mapped[int | None] = mapped_column(BigInteger)
    lifted_at: Mapped[datetime | None] = mapped_column(DateTime)
    lifted_by: Mapped[int | None] = mapped_column(BigInteger)

    def __repr__(self) -> str:
        return f"<UserBan(user_id={self.user_id}, status={self.status})>"


class AdminUploadBatch(Base):
    """上传名单临时批次 — 30 分钟有效，避免把上千 ID 塞进对话消息"""

    __tablename__ = "admin_upload_batches"

    __table_args__ = (
        Index("idx_admin_upload_expire", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, comment="up_{ms}_{rand}")
    admin_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<AdminUploadBatch(id='{self.id}', admin_id={self.admin_id})>"
