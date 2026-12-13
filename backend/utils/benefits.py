"""权益矩阵出参映射 — 服务端权益数值的**唯一** camelCase 出口

为什么单独成模块（P1-12）：
`_benefits()` 原本是 `routers/membership.py` 的私有函数，`routers/recharge.py`
却 `from routers.membership import _benefits`——路由模块互相导入私有符号，
既是隐式耦合（membership 路由一改就被充值路由连带打挂），也让「路由层只做
HTTP 语义映射」的分层约定被打破。权益映射是**出参口径**，与 HTTP 无关，
落在 utils 共享层最合适：两个路由都依赖它，而它不依赖任何路由。

口径：
数值全部取自 `config.settings.MEMBERSHIP_PLANS`（本函数只做键名映射，不硬编码
任何额度）；键名与 10-实现骨架.md §7.1 响应示例一致（前端按 dailyChat /
premiumModel 读取，勿泄漏 `_` 键）。
"""


def benefits(plan: dict) -> dict:
    """权益矩阵转 camelCase 下发（前端权益表按此渲染，禁止硬编码额度）。

    Args:
        plan: `MEMBERSHIP_PLANS[tier]` 原始字典（snake_case 键，数值单位为次/并发数）。

    Returns:
        camelCase 键的权益字典，可直接进响应体。
    """
    return {
        "dailyChat": plan["daily_chat"],
        "concurrency": plan["concurrency"],
        "dailyAnalyze": plan["daily_analyze"],
        "dailyBookkeeping": plan["daily_bookkeeping"],
        "premiumModel": plan["premium_model"],
    }
