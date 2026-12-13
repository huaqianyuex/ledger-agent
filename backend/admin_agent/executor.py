"""管理工具执行器 —— Schema 校验、权限、超时、异常映射、审计落库。"""

from __future__ import annotations

import asyncio
import logging
import time

from fastapi import HTTPException
from pydantic import ValidationError

from admin_agent.registry import get_tool
from admin_agent.schemas import AdminRunContext, AdminToolErrorCode, AdminToolResult
from agent import store

logger = logging.getLogger(__name__)


async def execute(
    ctx: AdminRunContext,
    tool_name: str,
    raw_args: object,
    *,
    record: bool = True,
) -> AdminToolResult:
    if not ctx.can_call_tool():
        return AdminToolResult.failure(
            AdminToolErrorCode.LIMIT_EXCEEDED, "本次任务工具调用次数已达上限"
        )
    try:
        spec = get_tool(tool_name)
    except KeyError:
        return AdminToolResult.failure(AdminToolErrorCode.INVALID_ARGUMENT, "工具不存在")

    if spec.permission and spec.permission not in ctx.permissions:
        return AdminToolResult.failure(
            AdminToolErrorCode.PERMISSION_DENIED, "缺少该操作的权限"
        )

    try:
        args = (
            raw_args
            if isinstance(raw_args, spec.input_model)
            else spec.input_model.model_validate(raw_args)
        )
    except ValidationError as exc:
        return AdminToolResult.failure(
            AdminToolErrorCode.INVALID_ARGUMENT,
            f"参数校验失败：{exc.errors()[0].get('msg', 'invalid')}"[:200],
        )

    ctx.tool_calls += 1
    started = time.perf_counter()
    try:
        result = await asyncio.wait_for(
            spec.func(ctx, args), timeout=spec.timeout_ms / 1000
        )
        if not isinstance(result, AdminToolResult):
            result = AdminToolResult.success(result)
    except asyncio.TimeoutError:
        result = AdminToolResult.failure(AdminToolErrorCode.INTERNAL, "工具执行超时")
    except HTTPException as exc:
        code = (
            AdminToolErrorCode.PERMISSION_DENIED
            if exc.status_code == 403
            else AdminToolErrorCode.NOT_FOUND
            if exc.status_code == 404
            else AdminToolErrorCode.INVALID_ARGUMENT
        )
        result = AdminToolResult.failure(code, str(exc.detail or "操作失败"))
    except Exception:
        logger.exception("admin tool failed: %s run=%s", tool_name, ctx.run_id)
        result = AdminToolResult.failure(AdminToolErrorCode.INTERNAL, "工具执行失败")

    duration_ms = int((time.perf_counter() - started) * 1000)
    result.meta.setdefault("duration_ms", duration_ms)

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
