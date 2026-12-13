"""撤销令牌 —— 删除 7 天 / 修改 5 分钟内可回滚。

恢复动作完全由服务端按 ``snapshot_json`` 执行，不调用 LLM；
令牌一次性消费，过期即失效，且只能由签发时的用户使用。
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.agent import AgentUndoToken

DELETE_TTL = timedelta(days=7)
UPDATE_TTL = timedelta(seconds=300)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class UndoConsume:
    token: AgentUndoToken | None
    expired: bool
    replayed: bool


async def issue(
    db: AsyncSession,
    *,
    user_id: int,
    record_id: int,
    action: str,
    snapshot: dict[str, Any],
    ttl: timedelta = DELETE_TTL,
) -> tuple[str, AgentUndoToken]:
    token = secrets.token_urlsafe(24)
    expires = datetime.now() + ttl
    row = AgentUndoToken(
        token_hash=_hash(token),
        user_id=user_id,
        record_id=record_id,
        action=action,
        snapshot_json=snapshot,
        expires_at=expires,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return token, row


async def consume(db: AsyncSession, token: str) -> UndoConsume:
    """消耗撤销令牌；过期未消费返回 (row, expired=True)，已消费返回 replayed。"""
    token_hash = _hash(token)
    row = (
        await db.execute(select(AgentUndoToken).where(AgentUndoToken.token_hash == token_hash))
    ).scalar_one_or_none()
    if row is None:
        return UndoConsume(None, False, False)

    now = datetime.now()
    if row.consumed_at is not None:
        return UndoConsume(row, False, True)
    if row.expires_at <= now:
        return UndoConsume(row, True, False)

    await db.execute(
        update(AgentUndoToken)
        .where(AgentUndoToken.id == row.id, AgentUndoToken.consumed_at.is_(None))
        .values(consumed_at=now)
    )
    await db.commit()
    return UndoConsume(row, False, False)