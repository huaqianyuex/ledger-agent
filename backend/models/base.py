"""SQLAlchemy 声明式基类 + 公共 mixin

所有 ORM 模型继承 Base + IdMixin + TimestampMixin 即可获得 id、created_at、updated_at。
统一 Base 优于参考项目每个文件各自声明 Base 的做法。
"""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Integer, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """声明式基类"""
    pass


class IdMixin:
    """自增主键 mixin

    BigInteger 加 SQLite variant：SQLite 只有 ``INTEGER PRIMARY KEY`` 才自增，
    裸 BIGINT 主键插入时会报 NOT NULL constraint failed: id。生产建表走
    sql/init_mysql.sql 与迁移脚本（MySQL 侧仍是 BIGINT，不受影响）；此 variant
    仅让 ``create_all`` 出来的 SQLite 测试库（aiosqlite 内存库）支持自增，
    否则 crud 级测试被迫像 test_outbox_lease.py 那样逐行显式传 id。
    """
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
        comment="主键 ID",
    )


class TimestampMixin:
    """时间戳 mixin — 自动填充 created_at / updated_at"""
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        comment="创建时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        comment="更新时间",
    )
