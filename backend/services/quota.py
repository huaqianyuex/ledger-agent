"""会员配额闸门 — 路由层与 service 层共用

原先定义在 routers/ai.py。bookkeeping 的编排搬到 services/ 后仍要扣配额，
而 service 不能反向 import 路由层（会形成循环依赖），故单列于此。
函数体与原先逐字一致，5 个 LLM 端点共用同一口径，勿在各处自行比较 expires_at。
"""

from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import MEMBERSHIP_PLANS
from crud import membership as membership_crud

# AI 模块是裸 JSON 契约：超额用 error dict 直返，不抛 HTTPException
# （抛异常会被全局处理器包成 {code,message,data} 信封，破坏前端解析）。
_KIND_LABEL = {"chat": "AI 对话", "analyze": "AI 分析", "bookkeeping": "AI 智能记账"}


async def quota_gate(db: AsyncSession, user_id: int, kind: str,
                     plan: dict | None = None) -> dict | None:
    """配额闸门：通过则当日用量 +1 并返回 None；超额返回错误体（含 code）。

    用 consume_quota（单语句原子「校验 + 自增」）：先 check 再 incr 的两步写法在并发下
    会放行一批超额请求（配额形同虚设）。
    计数时机 = 实际触发 LLM 之前；LLM 调用失败不回滚（防刷量优先，行业惯例）。
    幂等/去重短路未触达 LLM 的请求不应调用本闸门（如 bookkeeping 的 duplicate 分支）。
    等级判定只走 membership_crud.get_tier 单一入口。
    plan 可由调用方传入（已算过 tier 时避免重复查询）。

    例外：bookkeeping 的 dryRun=true 预览**不走本闸门**——它只解析不入账，若也扣一次
    daily_bookkeeping，「预览→确认」确认框流程会让一次记账扣 2 次额度；预览改走
    services/bookkeeping.py 的 bookkeeping_preview_rate_limiter。
    """
    if plan is None:
        tier = await membership_crud.get_tier(db, user_id)
        plan = MEMBERSHIP_PLANS[tier]
    ok, used, limit = await membership_crud.consume_quota(db, user_id, plan, kind)
    if not ok:
        return {
            "error": f"今日{_KIND_LABEL[kind]}次数已用完（{used}/{limit}），升级会员解锁更多额度",
            "code": "QUOTA_EXCEEDED",
            "used": used,
            "limit": limit,
        }
    return None
