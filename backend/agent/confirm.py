"""确认令牌 —— 签发、原子消费、结果回放。

确认只执行 ``payload_json`` 里已定稿的工具入参，**不再调用 LLM**：
两次模型调用可能给出不同金额，这正是要避免的不一致。
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent.schemas import RiskLevel
from config.settings import AGENT_CONFIRM_TTL_SECONDS
from models.agent import AgentConfirmation


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class ConsumeResult:
    confirmation: AgentConfirmation | None
    replayed: bool


async def issue(
    db: AsyncSession,
    *,
    run_id: str,
    risk: RiskLevel | str,
    payload: dict[str, Any],
    ttl_seconds: int | None = None,
) -> tuple[str, AgentConfirmation]:
    token = secrets.token_urlsafe(24)
    expires = datetime.now() + timedelta(seconds=ttl_seconds or AGENT_CONFIRM_TTL_SECONDS)
    # RiskLevel 是 str 的子类：不能用 isinstance(risk, str) 判断，
    # 否则 str(RiskLevel.AMOUNT) 会得到 "RiskLevel.AMOUNT" 而不是 "amount"。
    risk_value = risk.value if isinstance(risk, RiskLevel) else str(risk)
    conf = AgentConfirmation(
        token_hash=_hash(token),
        run_id=run_id,
        risk_level=risk_value,
        payload_json=payload,
        expires_at=expires,
    )
    db.add(conf)
    await db.commit()
    await db.refresh(conf)
    return token, conf


async def peek(db: AsyncSession, token: str) -> AgentConfirmation | None:
    """只读查看令牌（不消费）。管理助手确认前先校验存在/未消费/未过期，
    避免先改任务再发现令牌已过期。"""
    return (
        await db.execute(
            select(AgentConfirmation).where(
                AgentConfirmation.token_hash == _hash(token)
            )
        )
    ).scalar_one_or_none()


async def consume(db: AsyncSession, token: str) -> ConsumeResult:
    """原子消费：只有 consumed_at IS NULL 且未过期的那次能成功。

    令牌不存在 → (None, False)；已消费 → (row, True)，由调用方回放 result_json；
    过期未消费 → (row, False)，调用方按 NOT_FOUND 处理。
    """
    token_hash = _hash(token)
    now = datetime.now()
    result = await db.execute(
        update(AgentConfirmation)
        .where(
            AgentConfirmation.token_hash == token_hash,
            AgentConfirmation.consumed_at.is_(None),
            AgentConfirmation.expires_at > now,
        )
        .values(consumed_at=now)
    )
    await db.commit()

    row = (
        await db.execute(
            select(AgentConfirmation).where(AgentConfirmation.token_hash == token_hash)
        )
    ).scalar_one_or_none()

    if row is None:
        return ConsumeResult(None, False)
    return ConsumeResult(row, replayed=row.consumed_at is not None and result.rowcount != 1)


async def save_result(db: AsyncSession, confirmation_id: int, result: Any) -> None:
    await db.execute(
        update(AgentConfirmation)
        .where(AgentConfirmation.id == confirmation_id)
        .values(result_json=result)
    )
    await db.commit()