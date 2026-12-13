"""Agent 编排相关模型 — 对应 agent_runs / agent_steps / agent_confirmations

三张表只服务于"审计与确认"，**不存账本事实**：金额、分类、预算仍以
records / budgets 为准。设计口径见 docs/记账系统Agent化转型方案.md §6.3。

注意：
- ``agent_runs.client_msg_id`` 允许 NULL（MySQL 唯一索引对多行 NULL 不冲突），
  与 ai_bookkeeping_logs 的强幂等口径一致；失败/过期时置 NULL 释放幂等键。
- ``agent_steps`` / ``agent_confirmations`` 的 run_id 不建外键：两者的保留期
  比 agent_runs 短，允许先于 run 归档。
- ``args_json`` / ``result_json`` 落库前必须脱敏（见 agent/store.py），
  手机号/卡号/身份证不得进入审计表。
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CHAR,
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, IdMixin, TimestampMixin


class AgentRun(Base, IdMixin, TimestampMixin):
    """一次 Agent 运行（一个用户请求对应一行）"""

    __tablename__ = "agent_runs"

    __table_args__ = (
        UniqueConstraint("run_id", name="uk_agent_run"),
        UniqueConstraint("user_id", "client_msg_id", name="uk_agent_client_msg"),
        Index("idx_agent_user_time", "user_id", "created_at"),
        Index("idx_agent_status_expire", "status", "expires_at"),
    )

    run_id: Mapped[str] = mapped_column(String(40), nullable=False, comment="对外 run ID：r_{毫秒}_{随机}")
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="发起用户 ID",
    )
    channel: Mapped[str] = mapped_column(
        String(16), default="web", server_default="web", nullable=False,
        comment="渠道：web/wechat_mp/h5",
    )
    session_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("sessions.id", ondelete="SET NULL"),
        comment="关联 AI 会话；会话清理后保留运行记录",
    )
    ledger_id: Mapped[int | None] = mapped_column(
        BigInteger, comment="家庭账本 ID；NULL=个人账本"
    )
    client_msg_id: Mapped[str | None] = mapped_column(
        String(64), comment="客户端幂等键；NULL 表示不启用强幂等"
    )
    intent: Mapped[str | None] = mapped_column(String(20), comment="识别出的意图")
    intent_confidence: Mapped[Decimal | None] = mapped_column(
        Numeric(3, 2), comment="意图置信度 0~1"
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False,
        comment="received/routed/clarifying/planned/executing/awaiting_confirm/verified/composed/done/failed/expired/cancelled",
    )
    slots_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, comment="槽位快照")
    plan_json: Mapped[list[Any] | None] = mapped_column(JSON, comment="计划步骤名")
    response: Mapped[str | None] = mapped_column(Text, comment="最终回复文本（幂等回放用）")
    tokens_in: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(40), comment="失败错误码")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, comment="追问/确认过期时间")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    def __repr__(self) -> str:
        return f"<AgentRun(run_id='{self.run_id}', status='{self.status}')>"


class AgentStep(Base, IdMixin):
    """一次工具调用（审计 + 重放依据）"""

    __tablename__ = "agent_steps"

    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uk_agent_step"),
        Index("idx_agent_step_run", "run_id"),
    )

    run_id: Mapped[str] = mapped_column(String(40), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, comment="同一次 run 内递增")
    tool: Mapped[str] = mapped_column(String(64), nullable=False)
    args_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, comment="脱敏后的入参")
    args_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False, comment="SHA256(规范 JSON)")
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, comment="脱敏后的结果")
    result_hash: Mapped[str | None] = mapped_column(CHAR(64))
    ok: Mapped[int] = mapped_column(SmallInteger, default=0, nullable=False, comment="1成功 0失败")
    error_code: Mapped[str | None] = mapped_column(String(40))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<AgentStep(run_id='{self.run_id}', seq={self.seq}, tool='{self.tool}')>"


class AgentConfirmation(Base, IdMixin):
    """待确认操作 — payload 已定稿，确认时不再调用 LLM"""

    __tablename__ = "agent_confirmations"

    __table_args__ = (
        UniqueConstraint("token_hash", name="uk_agent_confirm"),
        Index("idx_agent_confirm_run", "run_id"),
        Index("idx_agent_confirm_expire", "expires_at"),
    )

    token_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False, comment="SHA256(token)")
    run_id: Mapped[str] = mapped_column(String(40), nullable=False)
    risk_level: Mapped[str] = mapped_column(
        String(16), nullable=False,
        comment="history/amount/amount_hard/batch/confidence/backdate/budget_down",
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, comment="已定稿的工具入参")
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, comment="确认执行结果（幂等回放）")
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<AgentConfirmation(run_id='{self.run_id}', risk='{self.risk_level}')>"


class AgentUndoToken(Base, IdMixin):
    """撤销令牌 —— 删除 7 天 / 修改 5 分钟内可回滚。

    ``snapshot_json`` 保存操作前快照（修改）或记录摘要（删除），
    恢复时按快照回写，**不依赖 LLM**，也不允许跨用户使用。
    """

    __tablename__ = "agent_undo_tokens"

    __table_args__ = (
        UniqueConstraint("token_hash", name="uk_agent_undo"),
        Index("idx_agent_undo_user", "user_id", "expires_at"),
    )

    token_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    record_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="delete=恢复软删 / update=回写修改前原值"
    )
    snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<AgentUndoToken(record_id={self.record_id}, action='{self.action}')>"