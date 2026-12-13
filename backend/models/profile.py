"""用户财务画像模型 — 对应 user_financial_profile 表（方案 §4.1，M2 新增）

口径（见 `scripts/migrate_profile_rag.sql` §1）：
- 新表沿用 IdMixin/TimestampMixin（BIGINT 自增主键 + DATETIME），**不**沿用
  sessions/messages 的「业务字符串 ID + BIGINT 毫秒」口径（旧 Express 契约
  不扩散到新表）；
- `status`：0 生成中（兼单飞锁）/ 1 生效 / 2 失败 / 3 已归档；生效画像 =
  `user_id + status=1` 按 id DESC 取 1 条（读路径见 crud/profile.py）；
- `stats_snapshot`：JSON，金额一律**字符串 Decimal**（「禁 float 存钱」铁律
  延伸到 JSON）；结构见 services/profile.py::build_stats_snapshot；
- 审计三版本：title_rule_version（称号规则）/ caliber_version（统计口径）/
  prompt_version（生成 prompt）各自独立版本化，用于解释「为什么两次画像
  不一样」；`version` 是画像自身的刷新版本，每次生成 +1。

`uk(user_id, version)` 是并发刷新的单飞兜底：两个并发刷新算出同一个
next_version 时，后插者撞唯一键，由调用方转成「正在生成中」。
"""

from datetime import date, datetime

from sqlalchemy import JSON, BigInteger, Date, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from models.base import Base, IdMixin, TimestampMixin


class UserFinancialProfile(Base, IdMixin, TimestampMixin):
    """用户财务画像表"""
    __tablename__ = "user_financial_profile"

    __table_args__ = (
        UniqueConstraint("user_id", "version", name="uk_profile_user_version"),
        Index("idx_profile_user_status", "user_id", "status"),
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="归属用户 ID",
    )
    period_start: Mapped[date] = mapped_column(Date, nullable=False, comment="统计窗口起点（含）")
    period_end: Mapped[date] = mapped_column(Date, nullable=False, comment="统计窗口终点（含，=生成日）")
    recorded_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                                comment="窗口内记账自然日数")
    record_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                               comment="窗口内记录笔数（status=1）")
    stats_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False,
                                                  comment="系统计算快照（金额为字符串 Decimal）")
    title_code: Mapped[str] = mapped_column(String(32), nullable=False,
                                             comment="称号规则代码，如 foodie/saver/balanced")
    title_label: Mapped[str] = mapped_column(String(32), nullable=False,
                                              comment="称号展示文案，如 吃喝大户")
    title_rule_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1,
                                                     comment="称号规则版本")
    risk_level: Mapped[str] = mapped_column(String(8), nullable=False, default="一般",
                                             comment="低/一般/高")
    highlights: Mapped[list | None] = mapped_column(JSON, nullable=True,
                                                     comment="亮点/风险事实条目（规则产出，LLM 不产数字）")
    description: Mapped[str | None] = mapped_column(String(500), nullable=True,
                                                     comment="LLM 叙述（落库前已 sanitize）")
    description_source: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                                     comment="0=模板兜底 1=LLM 生成")
    model: Mapped[str | None] = mapped_column(String(64), nullable=True,
                                               comment="生成描述用的模型（审计）")
    generated_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                               comment="0=定时 1=用户手动 2=管理员")
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                         comment="0生成中(单飞锁) 1生效 2失败 3已归档")
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                              comment="失败重试次数")
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True,
                                                            comment="下次重试时间（指数退避；置死为 NULL）")
    last_error: Mapped[str | None] = mapped_column(String(255), nullable=True,
                                                    comment="最近一次失败原因")
    caliber_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1,
                                                  comment="统计口径版本")
    prompt_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1,
                                                 comment="生成 prompt 版本")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1,
                                          comment="画像版本，每次刷新 +1")

    def __repr__(self) -> str:
        return (f"<UserFinancialProfile(id={self.id}, user_id={self.user_id}, "
                f"version={self.version}, status={self.status}, title='{self.title_label}')>")
