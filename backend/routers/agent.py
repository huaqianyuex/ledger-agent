"""Agent 路由 — /api/agent/run（SSE）与 /api/agent/confirm。

与既有 /api/ai/* 的裸 JSON 契约不同：新端点用 SSE 事件 + 标准信封。
配额在开流前判定（429），流内失败以 error 事件返回；确认不重新调 LLM。
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from agent import composer, confirm as confirm_service, orchestrator, store
from agent.executor import execute
from agent.schemas import AgentRunIn, ConfirmIn, RunContext, RunStatus, UndoIn
from config.db_config import AsyncSessionLocal, get_db
from config.settings import AGENT_ENABLED, MEMBERSHIP_PLANS
from crud import ai as ai_crud
from crud import membership as membership_crud
from services.ledger_scope import personal_scope, resolve_ledger_scope
from services.quota import quota_gate
from utils import ai_concurrency
from utils.auth import get_current_regular_user
from utils.response import success_response

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agent", tags=["agent"])


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


def _receipt(tool: str, data: dict | None) -> str:
    data = data or {}
    if tool == "ledger.create_transactions":
        return composer.record_receipt(
            data.get("created") or [], data.get("duplicates") or []
        )
    if tool == "ledger.update_transaction":
        after = data.get("after") or {}
        return f"已修改记录 #{after.get('id')}，当前金额 {after.get('amount')} 元。"
    if tool == "ledger.delete_transaction":
        return f"已删除记录 #{data.get('deletedId')}，7 天内可恢复。"
    if tool == "ledger.restore_transaction":
        return f"记录 #{data.get('recordId')} 已恢复。"
    if tool == "budget.upsert_monthly":
        return f"预算已保存：本月 {data.get('total')} 元。"
    return "操作已完成。"


@router.post("/run", summary="Agent 对话入口（SSE）")
async def run_agent(
    body: AgentRunIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    if not AGENT_ENABLED:
        return JSONResponse(
            status_code=503,
            content={"code": 503, "message": "Agent 功能未启用", "data": None},
        )

    plan = MEMBERSHIP_PLANS[await membership_crud.get_tier(db, user_id)]
    release = await ai_concurrency.try_acquire(user_id, plan["concurrency"])
    if release is None:
        return JSONResponse(
            status_code=429,
            content={
                "code": 429,
                "message": "您的对话并发已达上限，请等待当前请求完成",
                "data": {"code": "CONCURRENCY_LIMIT"},
            },
        )

    quota_error = await quota_gate(db, user_id, "chat", plan=plan)
    if quota_error:
        release()
        return JSONResponse(status_code=429, content={**quota_error, "data": quota_error})

    async def event_gen():
        try:
            # 流式响应开始后 get_db 的会话会被关闭，这里为生成器单独建会话
            async with AsyncSessionLocal() as gen_db:
                async for event in orchestrator.run_agent(gen_db, user_id, body):
                    yield _sse(event)
        except Exception:
            logger.exception("agent run failed, user_id=%s", user_id)
            yield _sse(
                {"type": "error", "code": "INTERNAL", "message": "AI 助手暂不可用，请稍后重试"}
            )
        finally:
            release()

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/undo", summary="撤销删除/修改（undoToken）")
async def undo_operation(
    body: UndoIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """按 undoToken 回滚：删除 7 天内、修改 5 分钟内；审计单独记一条 run。"""
    run_id = ai_crud.new_id("r")
    await store.create_run(
        db, run_id=run_id, user_id=user_id, channel="undo", session_id=None,
        ledger_id=None, client_msg_id=None, expires_at=None,
    )
    ctx = RunContext(
        db=db,
        user_id=user_id,
        run_id=run_id,
        session_id=None,
        channel="undo",
        scope=personal_scope(user_id),
        today=date.today(),
        idempotency_key=f"{run_id}:undo",
    )
    result = await execute(ctx, "ledger.restore_transaction", {"undoToken": body.token})
    if not result.ok:
        await store.update_run(db, run_id, status=RunStatus.FAILED.value, error_code=result.error.code.value)
        raise HTTPException(status_code=400, detail=result.error.message)

    message = _receipt("ledger.restore_transaction", result.data)
    await store.update_run(db, run_id, status=RunStatus.DONE.value, response=message, finished_at=datetime.now())
    return success_response(data={"result": result.data, "message": message})


@router.post("/confirm", summary="确认已定稿的写操作")
async def confirm_operation(
    body: ConfirmIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    consumed = await confirm_service.consume(db, body.token)
    confirmation = consumed.confirmation
    if confirmation is None:
        raise HTTPException(status_code=404, detail="确认已失效，请重新发起")

    # 重复点击：直接回放第一次的结果，不重复写库
    if confirmation.result_json:
        return success_response(
            data={
                "runId": confirmation.run_id,
                "result": confirmation.result_json,
                "replayed": True,
            }
        )

    if confirmation.consumed_at is None:
        raise HTTPException(status_code=410, detail="确认已过期，请重新发起")
    if consumed.replayed:
        raise HTTPException(status_code=409, detail="确认正在处理中，请稍后")

    run = await store.get_run(db, confirmation.run_id)
    if run is None or run.user_id != user_id:
        raise HTTPException(status_code=404, detail="任务不存在")
    if run.status == RunStatus.DONE.value and run.response:
        return success_response(
            data={"runId": run.run_id, "result": None, "message": run.response, "replayed": True}
        )

    try:
        scope = await resolve_ledger_scope(db, user_id, run.ledger_id)
    except HTTPException:
        raise HTTPException(status_code=403, detail="无权访问该账本")

    ctx = RunContext(
        db=db,
        user_id=user_id,
        run_id=run.run_id,
        session_id=run.session_id,
        channel=run.channel,
        scope=scope,
        today=date.today(),
        idempotency_key=f"{run.run_id}:confirm",
    )

    payload = confirmation.payload_json or {}
    tool = payload.get("tool")
    args = payload.get("args") or {}
    if not tool:
        raise HTTPException(status_code=400, detail="确认内容不完整")

    # 确认卡编辑过的金额：按 items[].index 回写到定稿 payload，再执行
    items = args.get("items") if isinstance(args, dict) else None
    if isinstance(items, list) and body.overrides:
        for override in body.overrides:
            item = next((i for i in items if i.get("index") == override.get("index")), None)
            if item is not None and override.get("amount") is not None:
                item["amount"] = str(override["amount"])
        payload["args"] = args

    result = await execute(ctx, tool, args)
    if not result.ok:
        raise HTTPException(
            status_code=400,
            detail=result.error.message if result.error else "执行失败",
        )

    message = _receipt(tool, result.data)
    await store.update_run(
        db,
        run.run_id,
        status=RunStatus.DONE.value,
        response=message,
        finished_at=datetime.now(),
    )
    await confirm_service.save_result(db, confirmation.id, result.model_dump(mode="json"))

    return success_response(
        data={
            "runId": run.run_id,
            "result": result.data,
            "message": message,
            "replayed": False,
        }
    )