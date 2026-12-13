"""家庭共享账本应用服务 — 创建、邀请审批、成员、转让、退出与解散。"""

import hashlib
import re
import secrets
from datetime import date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import (
    FAMILY_LEDGER_COPY_MAX_MONTHS,
    FAMILY_LEDGER_COPY_MAX_RECORDS,
    FAMILY_LEDGER_ENABLED,
    FAMILY_LEDGER_INVITE_TTL_SECONDS,
    FAMILY_LEDGER_MAX_MEMBERS,
)
from crud import ledger as ledger_crud
from crud import user as user_crud
from models.category import Category
from models.ledger import LedgerInvite
from models.record import Record
from schemas.ledger import (
    LedgerCreateIn,
    LedgerInviteAcceptIn,
    LedgerMemberRoleIn,
    LedgerTransferIn,
    LedgerUpdateIn,
)
from services.ledger_scope import LedgerScope, require_manager, require_owner
from utils.throttle import make_sliding_rate_limiter

_MONTH_RE = re.compile(r"^(19|20)\d{2}-(0[1-9]|1[0-2])$")
_INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
# 邀请限流走工厂：REDIS_URL 配置后多 worker 共享计数（Redis 滑动窗口），
# 否则进程内滑动窗口（单 worker 口径，行为不变）。
invite_create_rate_limiter = make_sliding_rate_limiter(max_calls=10, window=60)
invite_accept_rate_limiter = make_sliding_rate_limiter(max_calls=5, window=60)


def _ensure_enabled() -> None:
    if not FAMILY_LEDGER_ENABLED:
        raise HTTPException(status_code=404, detail="家庭账本功能未启用")


def _month_range(month: str) -> tuple[date, date]:
    year, mon = (int(x) for x in month.split("-"))
    start = date(year, mon, 1)
    end = date(year + 1, 1, 1) if mon == 12 else date(year, mon + 1, 1)
    return start, end


def _invite_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _new_invite_code() -> str:
    return "".join(secrets.choice(_INVITE_ALPHABET) for _ in range(8))


async def _create_invite_row_with_retry(
    db: AsyncSession,
    *,
    ledger_id: int,
    created_by: int,
    max_attempts: int = 5,
) -> tuple[LedgerInvite, str]:
    """发码插入 + code_hash 碰撞重试：撞 uk_ledger_invite_code 时换新码重来。

    邀请码为 8 位 31 字符字母表（排除易混 0/O/1/I），单次生成碰撞概率约
    1.2e-12；但账本长期运行、多家庭并发发码下，累计碰撞并非不可能（审查
    口径约 1e-10）。碰撞时 flush 抛 IntegrityError：回滚半成品邀请行、
    换码重试，绝不以未捕获 500 收场；连续 max_attempts 次仍撞（概率趋近于
    零）才返回 409，由路由转成正常错误信封。
    """
    for attempt in range(1, max_attempts + 1):
        code = _new_invite_code()
        try:
            invite = await ledger_crud.create_invite_row(
                db,
                ledger_id=ledger_id,
                code_hash=_invite_hash(code),
                code_prefix=code[:4],
                created_by=created_by,
                expires_at=datetime.now() + timedelta(seconds=FAMILY_LEDGER_INVITE_TTL_SECONDS),
            )
            return invite, code
        except IntegrityError:
            await db.rollback()  # 丢弃本次半成品邀请行，会话回到可用状态
            if attempt == max_attempts:
                raise HTTPException(
                    status_code=409, detail="邀请码生成冲突，请稍后重试",
                )
    raise HTTPException(status_code=409, detail="邀请码生成冲突，请稍后重试")


async def create_ledger(db: AsyncSession, user_id: int, data: LedgerCreateIn):
    _ensure_enabled()
    existing = await ledger_crud.find_create_request(db, user_id, data.client_request_id)
    if existing is not None:
        copied_records = (await db.execute(
            select(func.count(Record.id)).where(
                Record.ledger_id == existing.id,
                Record.copied_from_record_id.is_not(None),
            )
        )).scalar_one()
        return existing, int(copied_records), 0

    months = list(dict.fromkeys(data.copy_months or []))
    if len(months) > FAMILY_LEDGER_COPY_MAX_MONTHS:
        raise HTTPException(status_code=400, detail="复制月份过多，请缩小范围")
    for month in months:
        if not _MONTH_RE.fullmatch(month):
            raise HTTPException(status_code=400, detail="复制月份格式应为 yyyy-MM")

    user = await user_crud.get_user_by_id(db, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="用户不存在")
    creator_snapshot = user.nickname or user.username

    try:
        ledger = await ledger_crud.create_ledger_row(
            db,
            name=data.name,
            owner_id=user_id,
            created_by=user_id,
            create_request_id=data.client_request_id,
        )
        await ledger_crud.create_member_row(db, ledger_id=ledger.id, user_id=user_id, role=1)

        copied_record_count = 0
        copied_category_count = 0
        if months:
            ranges = [_month_range(m) for m in months]
            conditions = [or_(*[
                (Record.date >= start) & (Record.date < end)
                for start, end in ranges
            ])]
            records = list((await db.execute(
                select(Record).where(
                    Record.user_id == user_id,
                    Record.ledger_id.is_(None),
                    Record.status == 1,
                    *conditions,
                ).order_by(Record.date.asc(), Record.id.asc())
            )).scalars())
            if len(records) > FAMILY_LEDGER_COPY_MAX_RECORDS:
                raise HTTPException(status_code=400, detail="复制记录过多，请缩小月份范围")

            used_category_ids = {r.category_id for r in records}
            personal_categories: list[Category] = []
            if used_category_ids:
                personal_categories = list((await db.execute(
                    select(Category).where(
                        Category.id.in_(used_category_ids),
                        Category.user_id == user_id,
                        Category.ledger_id.is_(None),
                    )
                )).scalars())

            category_map: dict[int, int] = {}
            for cat in personal_categories:
                cloned = Category(
                    user_id=user_id,
                    ledger_id=ledger.id,
                    creator_name_snapshot=creator_snapshot,
                    name=cat.name,
                    type=cat.type,
                    icon=cat.icon,
                    sort_order=cat.sort_order,
                    status=cat.status,
                )
                db.add(cloned)
                await db.flush()
                category_map[cat.id] = cloned.id
                copied_category_count += 1

            for src in records:
                db.add(Record(
                    user_id=user_id,
                    ledger_id=ledger.id,
                    copied_from_record_id=src.id,
                    creator_name_snapshot=creator_snapshot,
                    category_id=category_map.get(src.category_id, src.category_id),
                    type=src.type,
                    amount=src.amount,
                    date=src.date,
                    remark=src.remark,
                    status=1,
                ))
                copied_record_count += 1

        await ledger_crud.add_audit(
            db,
            ledger_id=ledger.id,
            actor_id=user_id,
            action="LEDGER_CREATE",
            target_type="ledger",
            target_id=ledger.id,
            detail={"copyMonths": months, "copiedRecordCount": copied_record_count},
        )
        await db.commit()
        await db.refresh(ledger)
        return ledger, copied_record_count, copied_category_count
    except IntegrityError:
        # 并发携带相同 client_request_id：唯一键冲突说明已有同请求账本，
        # 回滚半成品后按幂等路径返回既有结果。
        await db.rollback()
        existing = await ledger_crud.find_create_request(db, user_id, data.client_request_id)
        if existing is None:
            raise
        copied_records = (await db.execute(
            select(func.count(Record.id)).where(
                Record.ledger_id == existing.id,
                Record.copied_from_record_id.is_not(None),
            )
        )).scalar_one()
        return existing, int(copied_records), 0
    except Exception:
        await db.rollback()
        raise


async def list_ledgers(db: AsyncSession, user_id: int) -> list[dict]:
    items = [{
        "id": 0,
        "name": "个人账本",
        "type": "personal",
        "role": 1,
        "ownerId": user_id,
        "status": 1,
    }]
    for ledger, role in await ledger_crud.list_user_ledgers(db, user_id):
        items.append({
            "id": ledger.id,
            "name": ledger.name,
            "type": "family",
            "role": role,
            "ownerId": ledger.owner_id,
            "status": ledger.status,
        })
    return items


async def get_ledger_detail(db: AsyncSession, scope: LedgerScope) -> dict:
    ledger = await ledger_crud.get_ledger(db, scope.ledger_id)
    if ledger is None:
        raise HTTPException(status_code=404, detail="账本不存在")
    return {
        "id": ledger.id,
        "name": ledger.name,
        "ownerId": ledger.owner_id,
        "role": scope.role,
        "status": ledger.status,
        "memberCount": await ledger_crud.count_active_members(db, ledger.id),
        "createdAt": ledger.created_at,
    }


async def update_ledger(db: AsyncSession, scope: LedgerScope, data: LedgerUpdateIn) -> None:
    require_manager(scope)
    ledger = await ledger_crud.get_ledger(db, scope.ledger_id, for_update=True)
    if ledger is None or ledger.status != 1:
        raise HTTPException(status_code=404, detail="账本不存在")
    ledger.name = data.name
    await ledger_crud.add_audit(
        db, ledger_id=ledger.id, actor_id=scope.user_id,
        action="LEDGER_RENAME", target_type="ledger", target_id=ledger.id,
        detail={"name": data.name},
    )
    await db.commit()


async def list_members(db: AsyncSession, scope: LedgerScope) -> list[dict]:
    rows = await ledger_crud.list_members(db, scope.ledger_id)
    return [{
        "userId": member.user_id,
        "username": user.username,
        "nickname": user.nickname,
        "avatar": user.avatar,
        "role": member.role,
        "status": member.status,
        "joinedAt": member.joined_at,
    } for member, user in rows]


async def change_member_role(
    db: AsyncSession, scope: LedgerScope, target_user_id: int, data: LedgerMemberRoleIn
) -> None:
    require_owner(scope)
    member = await ledger_crud.get_membership(db, scope.ledger_id, target_user_id, for_update=True)
    if member is None or member.status != 1 or member.role == 1:
        raise HTTPException(status_code=404, detail="成员不存在")
    member.role = data.role
    await ledger_crud.add_audit(
        db, ledger_id=scope.ledger_id, actor_id=scope.user_id,
        action="MEMBER_ROLE_CHANGE", target_type="user", target_id=target_user_id,
        detail={"role": data.role},
    )
    await db.commit()


async def remove_member(db: AsyncSession, scope: LedgerScope, target_user_id: int) -> None:
    require_manager(scope)
    member = await ledger_crud.get_membership(db, scope.ledger_id, target_user_id, for_update=True)
    if member is None or member.status != 1 or member.role == 1:
        raise HTTPException(status_code=404, detail="成员不存在")
    member.status = 0
    member.left_at = datetime.now()
    await ledger_crud.add_audit(
        db, ledger_id=scope.ledger_id, actor_id=scope.user_id,
        action="MEMBER_REMOVE", target_type="user", target_id=target_user_id,
    )
    await db.commit()


async def create_invite(db: AsyncSession, scope: LedgerScope) -> tuple[object, str]:
    require_manager(scope)
    ok, retry_after = invite_create_rate_limiter.allow(f"ledger-invite:{scope.user_id}")
    if not ok:
        raise HTTPException(status_code=429, detail=f"创建邀请太频繁，请 {retry_after} 秒后再试")
    ledger = await ledger_crud.get_ledger(db, scope.ledger_id, for_update=True)
    if ledger is None or ledger.status != 1:
        raise HTTPException(status_code=404, detail="账本不存在")
    # 成员上限预检：上限只在 accept/approve 时才拒，不预检等于先发出注定
    # 被拒的邀请码（用户拿码加入时才收到 400，体验差且浪费限流配额）。
    if await ledger_crud.count_active_members(db, ledger.id) >= FAMILY_LEDGER_MAX_MEMBERS:
        raise HTTPException(status_code=400, detail="家庭成员数已达上限")
    # 主键快照：_create_invite_row_with_retry 内部碰撞时会 rollback，rollback
    # 会 expire 先前加载的 ledger 实例——回滚后再读 ledger.id 会触发同步惰性
    # 加载（MissingGreenlet），故先取快照。
    ledger_id = ledger.id
    invite, code = await _create_invite_row_with_retry(db, ledger_id=ledger_id, created_by=scope.user_id)
    await ledger_crud.add_audit(
        db, ledger_id=ledger_id, actor_id=scope.user_id,
        action="INVITE_CREATE", target_type="invite", target_id=invite.id,
    )
    await db.commit()
    await db.refresh(invite)
    return invite, code


async def list_invites(db: AsyncSession, scope: LedgerScope) -> list[object]:
    require_manager(scope)
    return await ledger_crud.list_invites(db, scope.ledger_id)


async def regenerate_invite(
    db: AsyncSession, scope: LedgerScope, invite_id: int
) -> tuple[object, str]:
    """重新生成邀请码：旧码立即失效，返回新完整邀请码。"""
    require_manager(scope)
    ok, retry_after = invite_create_rate_limiter.allow(f"ledger-invite:{scope.user_id}")
    if not ok:
        raise HTTPException(status_code=429, detail=f"操作太频繁，请 {retry_after} 秒后再试")
    ledger = await ledger_crud.get_ledger(db, scope.ledger_id, for_update=True)
    old_invite = await ledger_crud.get_invite_by_id(db, invite_id, for_update=True)
    if ledger is None or ledger.status != 1:
        raise HTTPException(status_code=404, detail="账本不存在")
    if old_invite is None or old_invite.ledger_id != ledger.id:
        raise HTTPException(status_code=404, detail="邀请不存在")
    if old_invite.status == 2:
        raise HTTPException(status_code=400, detail="已使用的邀请码不能重新生成")
    # 成员上限预检：口径同 create_invite——达上限时新码同样注定被拒，
    # 不预检等于白白作废一个仍可用的旧码。
    if await ledger_crud.count_active_members(db, ledger.id) >= FAMILY_LEDGER_MAX_MEMBERS:
        raise HTTPException(status_code=400, detail="家庭成员数已达上限")

    # 主键快照（口径同 create_invite）：重试内部 rollback 会 expire
    # ledger / old_invite，回滚后读属性会触发同步惰性加载。
    ledger_id = ledger.id
    old_invite_id = old_invite.id
    # 先落新码（碰撞重试在 _create_invite_row_with_retry 内部），成功后再作废旧码：
    # 重试失败时旧码仍可用，不会把家庭锁死在「新旧皆无码」状态。
    invite, code = await _create_invite_row_with_retry(db, ledger_id=ledger_id, created_by=scope.user_id)
    old_invite.status = 3
    await ledger_crud.add_audit(
        db, ledger_id=ledger_id, actor_id=scope.user_id,
        action="INVITE_REGENERATE", target_type="invite", target_id=invite.id,
        detail={"oldInviteId": old_invite_id},
    )
    await db.commit()
    await db.refresh(invite)
    return invite, code


async def accept_invite(db: AsyncSession, user_id: int, data: LedgerInviteAcceptIn) -> object:
    _ensure_enabled()
    ok, retry_after = invite_accept_rate_limiter.allow(f"ledger-invite-accept:{user_id}")
    if not ok:
        raise HTTPException(status_code=429, detail=f"提交太频繁，请 {retry_after} 秒后再试")
    invite = await ledger_crud.get_invite_by_hash(db, _invite_hash(data.code), for_update=True)
    now = datetime.now()
    if invite is None or invite.status != 0 or invite.expires_at <= now:
        raise HTTPException(status_code=400, detail="邀请码无效或已过期")
    applicant = await user_crud.get_user_by_id(db, user_id)
    if applicant is None or applicant.status != 1:
        raise HTTPException(status_code=400, detail="用户不可用，无法加入家庭")
    ledger = await ledger_crud.get_ledger(db, invite.ledger_id, for_update=True)
    if ledger is None or ledger.status != 1:
        raise HTTPException(status_code=400, detail="邀请码无效或已过期")
    member = await ledger_crud.get_membership(db, ledger.id, user_id, for_update=True)
    if member is not None and member.status == 1:
        raise HTTPException(status_code=400, detail="你已是该家庭成员")
    if await ledger_crud.count_active_members(db, ledger.id) >= FAMILY_LEDGER_MAX_MEMBERS:
        raise HTTPException(status_code=400, detail="家庭成员数已达上限")
    invite.status = 1
    invite.used_by = user_id
    await ledger_crud.add_audit(
        db, ledger_id=ledger.id, actor_id=user_id,
        action="INVITE_ACCEPT", target_type="invite", target_id=invite.id,
    )
    await db.commit()
    await db.refresh(invite)
    return invite


async def list_my_invites(db: AsyncSession, user_id: int) -> list[object]:
    return list((await db.execute(
        select(LedgerInvite).where(LedgerInvite.used_by == user_id)
        .order_by(LedgerInvite.id.desc())
    )).scalars())


async def _act_invite(
    db: AsyncSession,
    scope: LedgerScope,
    invite_id: int,
    *,
    approve: bool,
    revoke: bool = False,
) -> None:
    require_manager(scope)
    # 按 ID 查询，避免把 code_hash 当作邀请 ID。
    invite = (await db.execute(
        select(LedgerInvite).where(LedgerInvite.id == invite_id).with_for_update()
    )).scalar_one_or_none()
    if invite is None or invite.ledger_id != scope.ledger_id:
        raise HTTPException(status_code=404, detail="邀请不存在")
    if invite.status == 1 and approve:
        if invite.expires_at <= datetime.now():
            raise HTTPException(status_code=400, detail="邀请已过期")
        if await ledger_crud.count_active_members(db, scope.ledger_id) >= FAMILY_LEDGER_MAX_MEMBERS:
            raise HTTPException(status_code=400, detail="家庭成员数已达上限")
        approvee = await user_crud.get_user_by_id(db, invite.used_by)
        if approvee is None or approvee.status != 1:
            raise HTTPException(status_code=400, detail="申请用户不可用，无法加入家庭")
        member = await ledger_crud.get_membership(db, scope.ledger_id, invite.used_by, for_update=True)
        if member is None:
            await ledger_crud.create_member_row(
                db, ledger_id=scope.ledger_id, user_id=invite.used_by, role=3
            )
        else:
            member.role = 3
            member.status = 1
            member.left_at = None
            await db.flush()
        invite.status = 2
        invite.approved_by = scope.user_id
        invite.approved_at = datetime.now()
        action = "INVITE_APPROVE"
    elif invite.status in (0, 1) and not approve:
        if revoke:
            invite.status = 3
            action = "INVITE_REVOKE"
        else:
            invite.status = 5 if invite.status == 1 else 3
            action = "INVITE_REJECT" if invite.status == 5 else "INVITE_REVOKE"
    else:
        raise HTTPException(status_code=400, detail="邀请当前状态不可操作")
    await ledger_crud.add_audit(
        db, ledger_id=scope.ledger_id, actor_id=scope.user_id,
        action=action, target_type="invite", target_id=invite.id,
    )
    await db.commit()


async def approve_invite(db: AsyncSession, scope: LedgerScope, invite_id: int) -> None:
    await _act_invite(db, scope, invite_id, approve=True)


async def reject_invite(db: AsyncSession, scope: LedgerScope, invite_id: int) -> None:
    await _act_invite(db, scope, invite_id, approve=False)


async def revoke_invite(db: AsyncSession, scope: LedgerScope, invite_id: int) -> None:
    """撤销邀请：复用 _act_invite 的状态机，避免两处逻辑漂移。"""
    await _act_invite(db, scope, invite_id, approve=False, revoke=True)


async def transfer_owner(db: AsyncSession, scope: LedgerScope, data: LedgerTransferIn) -> None:
    require_owner(scope)
    if data.target_user_id == scope.user_id:
        raise HTTPException(status_code=400, detail="不能转让给自己")
    ledger = await ledger_crud.get_ledger(db, scope.ledger_id, for_update=True)
    target = await ledger_crud.get_membership(db, scope.ledger_id, data.target_user_id, for_update=True)
    current = await ledger_crud.get_membership(db, scope.ledger_id, scope.user_id, for_update=True)
    if ledger is None or ledger.status != 1 or target is None or target.status != 1 or current is None:
        raise HTTPException(status_code=404, detail="目标成员不存在")
    ledger.owner_id = target.user_id
    target.role = 1
    current.role = 2
    await ledger_crud.add_audit(
        db, ledger_id=ledger.id, actor_id=scope.user_id,
        action="OWNER_TRANSFER", target_type="user", target_id=target.user_id,
    )
    await db.commit()


async def leave_ledger(db: AsyncSession, scope: LedgerScope) -> None:
    if scope.is_owner:
        raise HTTPException(status_code=409, detail="Owner 须先转让或解散家庭")
    member = await ledger_crud.get_membership(db, scope.ledger_id, scope.user_id, for_update=True)
    if member is None or member.status != 1:
        raise HTTPException(status_code=404, detail="成员不存在")
    member.status = 0
    member.left_at = datetime.now()
    await ledger_crud.add_audit(
        db, ledger_id=scope.ledger_id, actor_id=scope.user_id, action="MEMBER_LEAVE"
    )
    await db.commit()


async def dissolve_ledger(db: AsyncSession, scope: LedgerScope) -> None:
    require_owner(scope)
    ledger = await ledger_crud.get_ledger(db, scope.ledger_id, for_update=True)
    if ledger is None or ledger.status != 1:
        raise HTTPException(status_code=404, detail="账本不存在")
    ledger.status = 0
    members = await ledger_crud.list_members(db, ledger.id)
    for member, _ in members:
        if member.status == 1:
            member.status = 0
            member.left_at = datetime.now()
    await ledger_crud.add_audit(
        db, ledger_id=ledger.id, actor_id=scope.user_id,
        action="LEDGER_DISSOLVE", target_type="ledger", target_id=ledger.id,
    )
    await db.commit()
