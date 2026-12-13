"""家庭账本数据访问层。

写函数只 flush，不单独 commit；由 service 统一收口事务，保证创建家庭、
邀请审批、Owner 转让等操作的原子性。
"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.ledger import Ledger, LedgerAuditLog, LedgerInvite, LedgerMember
from models.user import User


async def get_ledger(db: AsyncSession, ledger_id: int, *, for_update: bool = False) -> Ledger | None:
    stmt = select(Ledger).where(Ledger.id == ledger_id)
    if for_update:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def find_create_request(
    db: AsyncSession, user_id: int, request_id: str | None
) -> Ledger | None:
    if not request_id:
        return None
    return (await db.execute(
        select(Ledger).where(
            Ledger.created_by == user_id,
            Ledger.create_request_id == request_id,
        )
    )).scalar_one_or_none()


async def create_ledger_row(
    db: AsyncSession,
    *,
    name: str,
    owner_id: int,
    created_by: int,
    create_request_id: str | None,
) -> Ledger:
    row = Ledger(
        name=name,
        owner_id=owner_id,
        created_by=created_by,
        create_request_id=create_request_id,
        status=1,
    )
    db.add(row)
    await db.flush()
    return row


async def create_member_row(
    db: AsyncSession,
    *,
    ledger_id: int,
    user_id: int,
    role: int,
    status: int = 1,
) -> LedgerMember:
    row = LedgerMember(ledger_id=ledger_id, user_id=user_id, role=role, status=status)
    db.add(row)
    await db.flush()
    return row


async def get_membership(
    db: AsyncSession,
    ledger_id: int,
    user_id: int,
    *,
    for_update: bool = False,
) -> LedgerMember | None:
    stmt = select(LedgerMember).where(
        LedgerMember.ledger_id == ledger_id,
        LedgerMember.user_id == user_id,
    )
    if for_update:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def list_user_ledgers(db: AsyncSession, user_id: int) -> list[tuple[Ledger, int]]:
    """当前用户加入且仍生效的家庭账本，返回 (Ledger, role)。"""
    rows = (await db.execute(
        select(Ledger, LedgerMember.role)
        .join(LedgerMember, LedgerMember.ledger_id == Ledger.id)
        .where(
            LedgerMember.user_id == user_id,
            LedgerMember.status == 1,
            Ledger.status == 1,
        )
        .order_by(Ledger.id.desc())
    )).all()
    return [(row[0], row[1]) for row in rows]


async def list_members(db: AsyncSession, ledger_id: int) -> list[tuple[LedgerMember, User]]:
    rows = (await db.execute(
        select(LedgerMember, User)
        .join(User, User.id == LedgerMember.user_id)
        .where(LedgerMember.ledger_id == ledger_id)
        .order_by(LedgerMember.role.asc(), LedgerMember.joined_at.asc(), LedgerMember.id.asc())
    )).all()
    return [(row[0], row[1]) for row in rows]


async def count_active_members(db: AsyncSession, ledger_id: int) -> int:
    return (await db.execute(
        select(func.count(LedgerMember.id)).where(
            LedgerMember.ledger_id == ledger_id,
            LedgerMember.status == 1,
        )
    )).scalar_one()


async def create_invite_row(
    db: AsyncSession,
    *,
    ledger_id: int,
    code_hash: str,
    code_prefix: str,
    created_by: int,
    expires_at,
) -> LedgerInvite:
    row = LedgerInvite(
        ledger_id=ledger_id,
        code_hash=code_hash,
        code_prefix=code_prefix,
        created_by=created_by,
        expires_at=expires_at,
        status=0,
    )
    db.add(row)
    await db.flush()
    return row


async def get_invite_by_id(
    db: AsyncSession, invite_id: int, *, for_update: bool = False
) -> LedgerInvite | None:
    stmt = select(LedgerInvite).where(LedgerInvite.id == invite_id)
    if for_update:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def get_invite_by_hash(
    db: AsyncSession, code_hash: str, *, for_update: bool = False
) -> LedgerInvite | None:
    stmt = select(LedgerInvite).where(LedgerInvite.code_hash == code_hash)
    if for_update:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def list_invites(db: AsyncSession, ledger_id: int) -> list[LedgerInvite]:
    return list((await db.execute(
        select(LedgerInvite)
        .where(LedgerInvite.ledger_id == ledger_id)
        .order_by(LedgerInvite.id.desc())
    )).scalars())


async def add_audit(
    db: AsyncSession,
    *,
    ledger_id: int,
    actor_id: int | None,
    action: str,
    target_type: str | None = None,
    target_id: int | None = None,
    detail: dict | None = None,
) -> None:
    db.add(LedgerAuditLog(
        ledger_id=ledger_id,
        actor_id=actor_id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail=detail,
    ))
