"""Agent 审计存储 —— run / step / confirmation 的读写与脱敏。

脱敏口径：所有字符串先过 ``ai.security.sanitize`` 并截断到 500 字；
金额、record_id、分类 ID 保留（对账依据）。哈希基于**脱敏后的规范 JSON**，
保证同一入参可复现，又不会把 PII 写进审计表。
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ai import security
from models.agent import AgentRun, AgentStep


def clean_json(value: Any, _depth: int = 0) -> Any:
    """递归脱敏 + 截断，保证可 JSON 序列化。"""
    if _depth > 6:
        return "…"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return security.sanitize(value)[:500]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): clean_json(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [clean_json(v, _depth + 1) for v in value]
    return security.sanitize(str(value))[:500]


def canonical_hash(value: Any) -> str:
    payload = json.dumps(clean_json(value), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def create_run(
    db: AsyncSession,
    *,
    run_id: str,
    user_id: int,
    channel: str,
    session_id: str | None,
    ledger_id: int | None,
    client_msg_id: str | None,
    expires_at: datetime | None,
) -> AgentRun:
    run = AgentRun(
        run_id=run_id,
        user_id=user_id,
        channel=channel,
        session_id=session_id,
        ledger_id=ledger_id,
        client_msg_id=client_msg_id,
        status="received",
        expires_at=expires_at,
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return run


async def get_run(db: AsyncSession, run_id: str) -> AgentRun | None:
    result = await db.execute(select(AgentRun).where(AgentRun.run_id == run_id))
    return result.scalar_one_or_none()


async def find_by_client_msg(db: AsyncSession, user_id: int, client_msg_id: str) -> AgentRun | None:
    result = await db.execute(
        select(AgentRun).where(
            AgentRun.user_id == user_id,
            AgentRun.client_msg_id == client_msg_id,
        )
    )
    return result.scalar_one_or_none()


async def update_run(db: AsyncSession, run_id: str, **values: Any) -> None:
    if "slots_json" in values:
        values["slots_json"] = clean_json(values["slots_json"])
    if "plan_json" in values:
        values["plan_json"] = clean_json(values["plan_json"])
    if "response" in values and values["response"] is not None:
        values["response"] = str(values["response"])[:4000]
    await db.execute(update(AgentRun).where(AgentRun.run_id == run_id).values(**values))
    await db.commit()


async def release_client_msg(db: AsyncSession, run_id: str) -> None:
    """释放幂等键：失败/过期后允许同 clientMsgId 重试。"""
    await db.execute(
        update(AgentRun).where(AgentRun.run_id == run_id).values(client_msg_id=None)
    )
    await db.commit()


async def add_step(
    db: AsyncSession,
    *,
    run_id: str,
    seq: int,
    tool: str,
    args: Any,
    result: Any,
    ok: bool,
    error_code: str | None = None,
    duration_ms: int | None = None,
) -> AgentStep:
    clean_args = clean_json(args)
    clean_result = clean_json(result)
    step = AgentStep(
        run_id=run_id,
        seq=seq,
        tool=tool,
        args_json=clean_args,
        args_hash=canonical_hash(clean_args),
        result_json=clean_result,
        result_hash=canonical_hash(clean_result),
        ok=1 if ok else 0,
        error_code=error_code,
        duration_ms=duration_ms,
    )
    db.add(step)
    await db.commit()
    await db.refresh(step)
    return step


async def next_seq(db: AsyncSession, run_id: str) -> int:
    """下一个审计步序号 —— 以库里已有的最大值为准，避免新 RunContext 从 1 重记。

    确认端点会为同一个 run 新建 RunContext；如果仍从 0 计数，
    第二次写入就会撞 uk_agent_step(run_id, seq)。
    """
    result = await db.execute(
        select(func.max(AgentStep.seq)).where(AgentStep.run_id == run_id)
    )
    return int(result.scalar_one_or_none() or 0) + 1


async def find_successful_step(db: AsyncSession, run_id: str, tool: str) -> AgentStep | None:
    result = await db.execute(
        select(AgentStep).where(
            AgentStep.run_id == run_id,
            AgentStep.tool == tool,
            AgentStep.ok == 1,
        )
    )
    return result.scalars().first()


async def recent_created_records(
    db: AsyncSession, user_id: int, session_id: str | None, limit: int = 5
) -> list[dict]:
    """本会话最近成功写入的记录（用于「刚才那笔」指代消解）。"""
    if not session_id:
        return []
    result = await db.execute(
        select(AgentStep.result_json)
        .join(AgentRun, AgentRun.run_id == AgentStep.run_id)
        .where(
            AgentRun.user_id == user_id,
            AgentRun.session_id == session_id,
            AgentStep.tool == "ledger.create_transactions",
            AgentStep.ok == 1,
        )
        .order_by(AgentStep.id.desc())
        .limit(limit)
    )
    created: list[dict] = []
    for payload in result.scalars().all():
        data = (payload or {}).get("data") or {}
        for item in data.get("created") or []:
            if isinstance(item, dict) and item.get("id") is not None:
                created.append(item)
    return created[:limit]


async def list_runs(
    db: AsyncSession,
    *,
    page: int = 1,
    size: int = 20,
    user_id: int | None = None,
    channel: str | None = None,
) -> dict:
    """管理端分页视图（只读）：不含入参/结果明文，只给运行摘要。"""
    conditions = []
    if user_id is not None:
        conditions.append(AgentRun.user_id == user_id)
    if channel:
        conditions.append(AgentRun.channel == channel)

    total = (
        await db.execute(select(func.count(AgentRun.id)).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(AgentRun)
            .where(*conditions)
            .order_by(AgentRun.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
    ).scalars().all()
    items = [
        {
            "runId": r.run_id,
            "userId": r.user_id,
            "channel": r.channel,
            "intent": r.intent,
            "status": r.status,
            "errorCode": r.error_code,
            "responseLength": len(r.response or ""),
            "tokensIn": r.tokens_in,
            "tokensOut": r.tokens_out,
            "createdAt": r.created_at.isoformat() if r.created_at else None,
            "finishedAt": r.finished_at.isoformat() if r.finished_at else None,
        }
        for r in rows
    ]
    return {"items": items, "total": int(total)}


async def list_steps(
    db: AsyncSession, run_id: str, *, page: int = 1, size: int = 50
) -> dict:
    total = (
        await db.execute(
            select(func.count(AgentStep.id)).where(AgentStep.run_id == run_id)
        )
    ).scalar_one()
    rows = (
        await db.execute(
            select(AgentStep)
            .where(AgentStep.run_id == run_id)
            .order_by(AgentStep.seq.asc())
            .offset((page - 1) * size)
            .limit(size)
        )
    ).scalars().all()
    items = [
        {
            "seq": s.seq,
            "tool": s.tool,
            "ok": bool(s.ok),
            "errorCode": s.error_code,
            "durationMs": s.duration_ms,
            "argsHash": s.args_hash,
            "resultHash": s.result_hash,
            "createdAt": s.created_at.isoformat() if s.created_at else None,
        }
        for s in rows
    ]
    return {"items": items, "total": int(total)}


async def expire_stale(db: AsyncSession, now: datetime) -> int:
    result = await db.execute(
        update(AgentRun)
        .where(
            AgentRun.status.in_(["clarifying", "awaiting_confirm", "planned", "executing"]),
            AgentRun.expires_at.is_not(None),
            AgentRun.expires_at < now,
        )
        .values(status="expired", client_msg_id=None, finished_at=now)
    )
    await db.commit()
    return int(result.rowcount or 0)