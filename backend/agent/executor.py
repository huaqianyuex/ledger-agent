"""工具执行器 —— Schema 校验、超时、异常映射、审计落库。

工具自己负责业务校验与事务；执行器只负责"按登记信息调用"和"把结果变成
可审计的一步"。LLM 永远不会直接触达数据库。
"""

from __future__ import annotations

import asyncio
import logging
import time

from fastapi import HTTPException
from pydantic import ValidationError

from agent import store
from agent.registry import get_tool
from agent.schemas import RunContext, ToolErrorCode, ToolResult

logger = logging.getLogger(__name__)


def _map_http_error(exc: HTTPException) -> ToolResult:
    status = int(getattr(exc, "status_code", 500) or 500)
    message = str(getattr(exc, "detail", "") or "操作失败")
    if status in (400, 422):
        code = ToolErrorCode.INVALID_ARGUMENT
    elif status == 403:
        code = ToolErrorCode.FORBIDDEN
    elif status == 404:
        code = ToolErrorCode.NOT_FOUND
    elif status == 409:
        code = ToolErrorCode.CONFLICT
    else:
        code = ToolErrorCode.INTERNAL
    return ToolResult.failure(code, message, http_status=status)


async def execute(
    ctx: RunContext,
    tool_name: str,
    raw_args: object,
    *,
    record: bool = True,
) -> ToolResult:
    """调用工具并记一步审计；任何异常都转成 ToolResult，不向上抛。"""
    if not ctx.can_call_tool():
        return ToolResult.failure(
            ToolErrorCode.LIMIT_EXCEEDED, "本次任务工具调用次数已达上限"
        )
    spec = get_tool(tool_name)

    try:
        args = (
            raw_args
            if isinstance(raw_args, spec.input_model)
            else spec.input_model.model_validate(raw_args)
        )
    except ValidationError as exc:
        return ToolResult.failure(
            ToolErrorCode.INVALID_ARGUMENT,
            f"参数校验失败：{exc.errors()[0].get('msg', 'invalid')}"[:200],
        )

    ctx.tool_calls += 1
    started = time.perf_counter()
    result: ToolResult
    try:
        result = await asyncio.wait_for(
            spec.func(ctx, args), timeout=spec.timeout_ms / 1000
        )
        if not isinstance(result, ToolResult):
            result = ToolResult.success(result)
    except asyncio.TimeoutError:
        result = ToolResult.failure(
            ToolErrorCode.INTERNAL, "工具执行超时，请稍后重试", retryable=False
        )
    except HTTPException as exc:
        result = _map_http_error(exc)
    except Exception:
        logger.exception("agent tool failed: %s run=%s", tool_name, ctx.run_id)
        result = ToolResult.failure(ToolErrorCode.INTERNAL, "工具执行失败")

    duration_ms = int((time.perf_counter() - started) * 1000)
    result.meta.setdefault("duration_ms", duration_ms)
    result.meta.setdefault("source", "db")

    if record:
        seq = await store.next_seq(ctx.db, ctx.run_id)
        ctx.seq = seq
        await store.add_step(
            ctx.db,
            run_id=ctx.run_id,
            seq=seq,
            tool=tool_name,
            args=args.model_dump(by_alias=True),
            result=result.model_dump(mode="json"),
            ok=result.ok,
            error_code=result.error.code.value if result.error else None,
            duration_ms=duration_ms,
        )
    return result