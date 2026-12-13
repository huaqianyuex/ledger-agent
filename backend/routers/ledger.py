"""家庭共享账本路由 — /api/ledgers"""

from fastapi import APIRouter, Depends, Path
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from schemas.ledger import (
    LedgerCreateIn,
    LedgerCreateOut,
    LedgerInviteAcceptIn,
    LedgerInviteOut,
    LedgerMemberRoleIn,
    LedgerTransferIn,
    LedgerUpdateIn,
)
from services import ledger as ledger_service
from services.ledger_scope import resolve_ledger_scope
from utils.auth import get_current_regular_user
from utils.response import success_response

router = APIRouter(prefix="/api/ledgers", tags=["ledger"])


def _invite_out(invite) -> dict:
    return LedgerInviteOut.model_validate(invite).model_dump(by_alias=True)


@router.post("")
async def create_ledger(
    data: LedgerCreateIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    ledger, copied_records, copied_categories = await ledger_service.create_ledger(db, user_id, data)
    out = LedgerCreateOut(
        id=ledger.id,
        name=ledger.name,
        role=1,
        copiedRecordCount=copied_records,
        copiedCategoryCount=copied_categories,
    )
    return success_response(message="创建成功", data=out)


@router.get("")
async def list_ledgers(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    return success_response(data=await ledger_service.list_ledgers(db, user_id))


@router.get("/invites/mine")
async def list_my_invites(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    return success_response(data=[_invite_out(x) for x in await ledger_service.list_my_invites(db, user_id)])


@router.post("/invites/accept")
async def accept_invite(
    data: LedgerInviteAcceptIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    invite = await ledger_service.accept_invite(db, user_id, data)
    return success_response(message="已提交，等待家庭管理员审批", data=_invite_out(invite))


@router.get("/{ledger_id}")
async def get_ledger(
    ledger_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    return success_response(data=await ledger_service.get_ledger_detail(db, scope))


@router.patch("/{ledger_id}")
async def update_ledger(
    data: LedgerUpdateIn,
    ledger_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    await ledger_service.update_ledger(db, scope, data)
    return success_response(message="更新成功")


@router.post("/{ledger_id}/transfer")
async def transfer_owner(
    data: LedgerTransferIn,
    ledger_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    await ledger_service.transfer_owner(db, scope, data)
    return success_response(message="Owner 转让成功")


@router.post("/{ledger_id}/leave")
async def leave_ledger(
    ledger_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    await ledger_service.leave_ledger(db, scope)
    return success_response(message="已退出家庭")


@router.post("/{ledger_id}/dissolve")
async def dissolve_ledger(
    ledger_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    await ledger_service.dissolve_ledger(db, scope)
    return success_response(message="家庭已解散")


@router.get("/{ledger_id}/members")
async def list_members(
    ledger_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    return success_response(data=await ledger_service.list_members(db, scope))


@router.patch("/{ledger_id}/members/{member_user_id}")
async def change_member_role(
    data: LedgerMemberRoleIn,
    ledger_id: int = Path(..., ge=1),
    member_user_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    await ledger_service.change_member_role(db, scope, member_user_id, data)
    return success_response(message="成员角色已更新")


@router.delete("/{ledger_id}/members/{member_user_id}")
async def remove_member(
    ledger_id: int = Path(..., ge=1),
    member_user_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    await ledger_service.remove_member(db, scope, member_user_id)
    return success_response(message="成员已移除")


@router.get("/{ledger_id}/invites")
async def list_invites(
    ledger_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    return success_response(data=[_invite_out(x) for x in await ledger_service.list_invites(db, scope)])


@router.post("/{ledger_id}/invites")
async def create_invite(
    ledger_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    invite, code = await ledger_service.create_invite(db, scope)
    payload = _invite_out(invite)
    payload["code"] = code
    return success_response(message="邀请码创建成功", data=payload)


@router.post("/{ledger_id}/invites/{invite_id}/regenerate")
async def regenerate_invite(
    ledger_id: int = Path(..., ge=1),
    invite_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    invite, code = await ledger_service.regenerate_invite(db, scope, invite_id)
    payload = _invite_out(invite)
    payload["code"] = code
    return success_response(message="邀请码已重新生成，旧邀请码已失效", data=payload)


@router.post("/{ledger_id}/invites/{invite_id}/approve")
async def approve_invite(
    ledger_id: int = Path(..., ge=1),
    invite_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    await ledger_service.approve_invite(db, scope, invite_id)
    return success_response(message="已通过申请")


@router.post("/{ledger_id}/invites/{invite_id}/reject")
async def reject_invite(
    ledger_id: int = Path(..., ge=1),
    invite_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    await ledger_service.reject_invite(db, scope, invite_id)
    return success_response(message="已拒绝申请")


@router.post("/{ledger_id}/invites/{invite_id}/revoke")
async def revoke_invite(
    ledger_id: int = Path(..., ge=1),
    invite_id: int = Path(..., ge=1),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    scope = await resolve_ledger_scope(db, user_id, ledger_id)
    await ledger_service.revoke_invite(db, scope, invite_id)
    return success_response(message="邀请已撤销")
