"""统一账本作用域解析与权限判断。

所有用户侧业务接口在进入 service 前先解析 LedgerScope，避免某个 CRUD 漏加
ledger_id 过滤造成跨账本数据泄露。
"""

from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import FAMILY_LEDGER_ENABLED
from crud import ledger as ledger_crud


@dataclass(frozen=True)
class LedgerScope:
    user_id: int
    ledger_id: int | None
    role: int
    ledger_name: str | None = None

    @property
    def is_family(self) -> bool:
        return self.ledger_id is not None

    @property
    def is_owner(self) -> bool:
        return self.role == 1

    @property
    def is_manager(self) -> bool:
        return self.role in (1, 2)

    @property
    def scope_key(self) -> str:
        return f"family:{self.ledger_id}" if self.ledger_id is not None else f"personal:{self.user_id}"


def personal_scope(user_id: int) -> LedgerScope:
    return LedgerScope(user_id=user_id, ledger_id=None, role=1, ledger_name="个人账本")


async def resolve_ledger_scope(
    db: AsyncSession,
    user_id: int,
    ledger_id: int | None = None,
) -> LedgerScope:
    """ledger_id 缺省/0 为个人账本；非 NULL 时校验有效家庭成员身份。"""
    if ledger_id is None or ledger_id == 0:
        return personal_scope(user_id)
    if not FAMILY_LEDGER_ENABLED:
        raise HTTPException(status_code=404, detail="账本不存在")

    ledger = await ledger_crud.get_ledger(db, ledger_id)
    member = await ledger_crud.get_membership(db, ledger_id, user_id)
    if (
        ledger is None
        or ledger.status != 1
        or member is None
        or member.status != 1
    ):
        # 不区分不存在、已解散、非成员，避免枚举家庭账本。
        raise HTTPException(status_code=404, detail="账本不存在")
    return LedgerScope(
        user_id=user_id,
        ledger_id=ledger.id,
        role=member.role,
        ledger_name=ledger.name,
    )


def require_manager(scope: LedgerScope) -> None:
    if not scope.is_manager:
        raise HTTPException(status_code=403, detail="无权执行该操作")


def require_owner(scope: LedgerScope) -> None:
    if not scope.is_owner:
        raise HTTPException(status_code=403, detail="仅账本 Owner 可执行该操作")


def can_view_record(scope: LedgerScope, record) -> bool:
    record_ledger_id = getattr(record, "ledger_id", None)
    if scope.is_family:
        return record_ledger_id == scope.ledger_id and record.status == 1
    return (
        record_ledger_id is None
        and record.user_id == scope.user_id
        and record.status == 1
    )


def can_write_record(scope: LedgerScope, record) -> bool:
    if not can_view_record(scope, record):
        return False
    if scope.is_family and scope.is_owner:
        return True
    return record.user_id == scope.user_id
