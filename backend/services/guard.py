"""LLM 端点的统一护栏 — 取套餐 → 占并发槽 → 扣配额 → 归还

原先这套三连在 chat / chat_stream / analyze×2 / amend 五处各写一遍，
释放时机与超额响应形态各不相同，历史上出过两次真实故障：

- **P1-4**：``_quota_gate`` 抛错（如 DB 抖动）时 ``release()`` 不执行，
  该用户的并发槽永久泄漏，重启前一直返回 ``CONCURRENCY_LIMIT``；
- **先扣额度后占槽**：并发满时用户既没拿到结果，又被计费一次。

现在收成一个上下文管理器：进入时占槽 + 扣额度，退出（含异常路径）自动归还。

⚠️ ``chat_stream`` 不使用本模块：它的并发槽必须活到 SSE 流结束，
而 ``async with`` 会在路由函数 return ``StreamingResponse`` 时立即退出，
槽位提前释放等于没限流。该端点的释放逻辑见其 ``event_gen`` 的 finally。

⚠️ 超额用异常表达，响应形态由调用方决定：
- chat / analyze 是 ``JSONResponse(429)``；
- amend 是 ``FlowAbort(JSONResponse)`` / ``FlowAbort(error_body)``。
本模块不替调用方决定 HTTP 状态码。
"""

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import MEMBERSHIP_PLANS
from crud import membership as membership_crud
from services.quota import quota_gate
from utils import ai_concurrency

DEFAULT_CONCURRENCY_MSG = "您的 AI 并发已达上限，请等待当前请求完成"


class ConcurrencyLimited(Exception):
    """该用户的并发槽已占满。调用方据此构造 429 / SSE error / FlowAbort。"""

    def __init__(self, limit: int, message: str = DEFAULT_CONCURRENCY_MSG):
        super().__init__(message)
        self.limit = limit
        self.message = message


class QuotaExceeded(Exception):
    """当日额度用完。``error`` 即 quota_gate 的返回值（含 error/code/used/limit）。"""

    def __init__(self, error: dict):
        super().__init__(error.get("error", "quota exceeded"))
        self.error = error


@asynccontextmanager
async def llm_guard(
    db: AsyncSession,
    user_id: int,
    kind: str,
    *,
    concurrency_msg: str = DEFAULT_CONCURRENCY_MSG,
) -> AsyncIterator[dict]:
    """占用一个 LLM 资源位，``yield`` 出当前用户的套餐（plan）。

    用法::

        try:
            async with llm_guard(db, user_id, "chat") as plan:
                ...
        except ConcurrencyLimited as e:
            return JSONResponse(status_code=429, content={...})
        except QuotaExceeded as e:
            return JSONResponse(status_code=429, content=e.error)

    顺序不可颠倒：先占槽、后扣额度。反序会在并发已满时白扣一次配额。
    ``quota_gate`` 抛出的非业务异常照常向上冒，``finally`` 仍会归还槽位。
    """
    plan = MEMBERSHIP_PLANS[await membership_crud.get_tier(db, user_id)]

    release = await ai_concurrency.try_acquire(user_id, plan["concurrency"])
    if release is None:
        raise ConcurrencyLimited(plan["concurrency"], concurrency_msg)

    try:
        error = await quota_gate(db, user_id, kind, plan=plan)
        if error:
            raise QuotaExceeded(error)
        yield plan
    finally:
        release()


def concurrency_body(message: str = DEFAULT_CONCURRENCY_MSG) -> dict[str, Any]:
    """429 裸 JSON 体（与 quota_gate 的超额体同构，前端按 code 分支）"""
    return {"error": message, "code": "CONCURRENCY_LIMIT"}
